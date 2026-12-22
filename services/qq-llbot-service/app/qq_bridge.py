"""
QQ LLBot 桥接：通过 Satori 协议收发 QQ 消息。

参考旧架构 core/gateway/qq_bridge.py 实现，适配微服务架构：
- 接收 QQ 消息 → 调用 scheduler.CreateTask(channel="qq")
- 订阅 scheduler 事件 → 收到 assistant_message → 推送回 QQ

群聊支持：
- 私聊消息直接下发；
- 群聊消息仅在被明确 @ 机器人时才下发（@全体 不触发）；
- 会话以会话 key 区分：私聊为 qq_{user_id}，群聊为 qq_g_{channel_id}，
  保证不同群的上下文互不干扰，回复也发回原群。
"""
import asyncio
import base64
import json
import mimetypes
import re
from collections import deque
from pathlib import Path
from typing import Callable, Awaitable
from urllib.parse import urlparse, urlunparse

import aiohttp
from satori.client import App, WebsocketsInfo, Account
from satori.const import EventType
from satori.event import MessageEvent
from satori.element import At, Text, Image, File, Audio, Video

from satori.model import ChannelType

from app import config
from app.session_target import parse_session_target as _parse_session_target

# QQ 系统表情表：QSid → 中文名（微笑/捂脸/…）。
# 表从 LLBot 自带的 face_config.sysface 提取（见 app/face_names.json），
# Satori 的 <face id="..."/> 只带 id，不带名字，所以在这里补。
try:
    with open(Path(__file__).with_name("face_names.json"), "r", encoding="utf-8") as _fh:
        _FACE_NAMES: dict[str, str] = json.load(_fh)
except Exception:  # 表缺失也不能影响收消息
    _FACE_NAMES = {}


def _session_key(event: MessageEvent) -> tuple[str, bool]:
    """返回 (会话 key, 是否群聊)。

    私聊: qq_{user_id}
    群聊: qq_g_{channel_id}
    """
    if event.channel.type == ChannelType.DIRECT:
        return f"qq_{event.user.id}", False
    return f"qq_g_{event.channel.id}", True


def parse_session_target(session_id: str) -> tuple[str, str] | None:
    """把固定的会话 id 解析成推送目标：("private", QQ号) / ("group", 群号)。

    实现在 `app/session_target.py`（纯函数、不依赖 satori，便于单测）；这里重新导出，
    保持 `from app.qq_bridge import parse_session_target` 可用。
    """
    return _parse_session_target(session_id)


def _extract_element_id(elem, attrs: dict) -> str:
    """从元素上取 id。

    不同来源的元素形状不一样（typed 类、通用 Element、客户端解析的原始对象），
    attrs 里不一定有 `id`；兜底从对象属性、以及未渲染的标签文本里抠，
    避免退化成没有信息量的 `[表情]`。
    """
    for key in ("id", "face_id", "faceId", "emoji_id", "emojiId"):
        value = (attrs or {}).get(key)
        if value not in (None, ""):
            return str(value).strip()

    for attr in ("id", "face_id", "faceId", "emoji_id", "emojiId", "index", "faceIndex"):
        value = getattr(elem, attr, None)
        if value not in (None, ""):
            return str(value).strip()

    # 最后兜底：通用 Element 的 str() 是 `<face id="264" .../>` 这种标签
    try:
        match = re.search(r'\bid\s*=\s*"([^"]+)"', str(elem))
        if match:
            return match.group(1).strip()
    except Exception:
        pass
    return ""

_HTML_IMG_RE = re.compile(r"<img\b[^>]*?src\s*=\s*[\"']?([^\"'\s>]+)[\"']?[^>]*>", re.IGNORECASE)


def _html_img_srcs(text: str) -> list[str]:
    """从纯文本里抠出内嵌的 <img src="…">（QQ 图文消息/合并转发的常见形态）。"""
    if not text or "<img" not in text.lower():
        return []
    return [src for src in _HTML_IMG_RE.findall(text) if src]


def _strip_html_img(text: str) -> str:
    """去掉内嵌 <img> 标签，避免把 HTML 当正文喂给模型。"""
    if not text or "<img" not in text.lower():
        return text or ""
    return _HTML_IMG_RE.sub("", text).strip()



def _patch_satori_file_compat() -> None:
    """llbot 9.x 的 <file id/title/size> 没有 src，satori-python 的 File 解析会抛
    TypeError（缺 src）。这里在 Element.unpack 上兜底：目标是 File 且缺 src 时
    合成 `fileid:<id>`，并把原始 attrs 暂存到对象上供 _extract_files 使用。
    """
    try:
        from satori import element as _element

        file_cls = _element.File
        if getattr(file_cls, "_llbot_compat", False):
            return
        raw_unpack = _element.Element.__dict__.get("unpack")
        if raw_unpack is None:
            return
        func = raw_unpack.__func__

        def _unpack(cls, attrs):
            raw = dict(attrs or {})
            is_file = cls is file_cls
            if is_file and not str(raw.get("src", "") or ""):
                file_id = str(raw.get("id") or raw.get("file_id") or raw.get("fileId") or "")
                raw["src"] = f"fileid:{file_id}" if file_id else "fileid:"
            obj = func(cls, raw)
            if is_file:
                try:
                    obj._llbot_attrs = dict(attrs or {})
                except Exception:  # noqa: BLE001
                    pass
            return obj

        _element.Element.unpack = classmethod(_unpack)
        file_cls._llbot_compat = True
    except Exception:  # noqa: BLE001
        pass


_patch_satori_file_compat()






def _element_kind(elem) -> str:
    kind = str(getattr(elem, "type", "") or "").strip().lower()
    if not kind:
        # 有些元素（如 quote）没有 type 属性，退回标签名
        kind = str(getattr(elem, "tag", "") or "").strip().lower()
    if not kind:
        kind = elem.__class__.__name__.lower()
    if ":" in kind:
        kind = kind.rsplit(":", 1)[1]
    return kind


def _quote_id(elem) -> str:
    attrs = getattr(elem, "attrs", None) or {}
    for key in ("id", "quote_id", "quoteId"):
        value = attrs.get(key)
        if value:
            return str(value)
    return str(getattr(elem, "id", "") or "")


def _quote_preview(elem, limit: int | None = None) -> str:
    """把引用里的原文压成一行：只留文字，图片/文件/表情全部丢掉。"""
    parts: list[str] = []

    def walk(node) -> None:
        kind = _element_kind(node)
        if kind in ("image", "img", "file", "audio", "video", "sharp", "face", "mface", "marketface", "emoji"):
            return
        children = getattr(node, "children", None) or []
        if children:
            for child in children:
                walk(child)
            return
        text = _strip_html_img(str(node))
        if text:
            parts.append(text)

    walk(elem)
    text = re.sub(r"\s+", " ", "".join(parts)).strip()
    return text[:limit] if limit else text


def _render_element(elem) -> str:
    # 资源类元素（图片/文件等）由 _extract_images/_extract_files 单独处理，
    # 正文里不能出现它们的 XML（否则模型会看到 <file src="fileid:...">）。
    if isinstance(elem, (Image, File)):
        return ""

    """把 Satori 消息元素渲染成给模型看的纯文本。

    为什么不能直接用 `str(elem)`：
    satori 的 `ELEMENT_TYPE_MAP` 只认识 text/at/emoji/sharp/image/audio/video/file/author，
    QQ 原生表情 `<face id="264" type="2" platform="llonebot"/>` 会被解析成通用
    `Element(type="face")`，而它的 `__str__` 会把元素 **dumps 回 XML 原文** ——
    于是提示词和历史里就多了一段形如 `<face id="264" .../>` 的标签，
    模型容易把它当成标签/指令，长期污染上下文。
    """
    if isinstance(elem, Text):
        # 图文消息的图片可能就在文本里（<img src="…">），正文只留文字
        return _strip_html_img(str(elem))

    kind = _element_kind(elem)
    if kind in ("", "text"):
        # satori 有两种表示：typed 的 Text 类，以及解析器产出的通用
        # Element(type="text")。后者的 str() 就是正文（没有标签）。
        # 但 QQ 的图文消息会把图片塞成正文里的 `<img src="…">`：
        # 这里只留文字，图片由 _extract_images 单独抽（见下）。
        return _strip_html_img(str(elem))
    attrs = getattr(elem, "attrs", {}) or {}

    if kind in ("face", "mface", "marketface", "emoji"):
        fid = _extract_element_id(elem, attrs)
        if not fid:
            return "[表情]"
        if kind == "emoji":
            # satori 的 emoji 元素 id 是 Unicode 码点（如 128512 = 😀）
            try:
                return chr(int(fid))
            except Exception:
                return "[表情]"
        name = _FACE_NAMES.get(fid, "")
        return f"[表情:{name}]" if name else f"[表情:{fid}]"
    if kind in ("at",):
        # @ 目标（通常是机器人自己）不喂给模型，避免"被点名的错觉"
        name = str(attrs.get("name") or "").strip()
        if not name or name in ("all", "全体成员"):
            return ""
        return f"@{name}"
    if kind in ("quote", "reply"):
        return _quote_preview(elem)
    if kind in ("image", "img", "file", "audio", "video", "sharp"):
        return ""   # 这些走 images / files 专用通道
    if kind in ("ark", "json", "lightapp", "card"):
        # 卡片类（B站分享等）由插件自行解析并回复，不再作为正文进集群
        return ""
    if kind in ("forward", "multimsg", "mutilmsg", "json", "ark", "lightapp"):
        # 合并转发 / 卡片：satori 不给节点内容，只能留标记（模型据此知道"这里有一段被转发的历史"）
        return "[转发内容]"
    return f"[{kind}]" if kind else ""


def _strip_at(elements) -> str:
    """把消息元素渲染成给模型看的纯文本。

    有引用时输出两段：
        [引用] 原文…
        [回复] 本次正文…
    """
    quote_texts: list[str] = []
    body_parts: list[str] = []
    for elem in elements:
        if _element_kind(elem) in ("quote", "reply"):
            text = _quote_preview(elem)
            if text:
                quote_texts.append(text)
            continue
        body_parts.append(_render_element(elem))

    body = "".join(body_parts).strip()
    if quote_texts:
        quoted = " ".join(quote_texts).strip()
        return f"[引用] {quoted}\n[回复] {body}" if body else f"[引用] {quoted}"
    return body




# 当前登录账号的 uid（用于判断"引用的是不是 bot 自己发的消息"）
_SELF_UID: str = ""


def _quote_owner_uid(elem) -> str:
    """从 quote id（形如 1|<uid>|<msg_id>）里取被引用消息的发送者 uid。"""
    qid = _quote_id(elem)
    parts = str(qid or "").split("|")
    return parts[1].strip() if len(parts) >= 3 else ""



# bot 自己发送过的消息 id（用于判断引用是不是引用了自己的消息）
_SELF_SENT_IDS: "deque[str]" = deque(maxlen=300)
# 被视为"自己"的说话者前缀（orchestrator 给 bot 消息加的 agent 前缀）
_SELF_SPEAKER_PREFIXES = {"main"}
_SELF_NICK = ""


def _remember_sent_id(message_id: str) -> None:
    mid = str(message_id or "").strip()
    if mid:
        _SELF_SENT_IDS.append(mid)


def _quote_is_self(elem) -> bool:
    """判断这条引用是否引用了 bot 自己的消息。

    两条依据：
      · quote id 命中 bot 自己发过的 message id
      · 引用文本的说话者前缀是自己（如 `main:...`），或等于 bot 昵称
    """
    qid = _quote_id(elem)
    if qid and qid in _SELF_SENT_IDS:
        return True
    preview = _quote_preview(elem, limit=200)
    speaker = ""
    if ":" in preview:
        speaker = preview.split(":", 1)[0].strip()
    if speaker and (speaker in _SELF_SPEAKER_PREFIXES or (_SELF_NICK and speaker == _SELF_NICK)):
        return True
    return False


def _walk_elements(elements):
    """递归遍历元素树（引用/回复里的图片是嵌在 quote 子元素里的）。"""
    for elem in elements or []:
        yield elem
        children = getattr(elem, "children", None) or []
        if children:
            yield from _walk_elements(children)


def _extract_images(elements) -> list[str]:
    """提取消息中的图片 URL。

    两种来源：typed Image 元素、文本里内嵌的 <img src>。
    引用的消息如果是 bot 自己发的，里面的图片不抽取 —— 否则每次引用自己的
    贴图消息都会把图喂给模型触发识图。
    """
    urls: list[str] = []

    def walk(elems):
        for elem in elems or []:
            kind = _element_kind(elem)
            if kind in ("quote", "reply"):
                if _quote_is_self(elem):
                    continue
                walk(getattr(elem, "children", None) or [])
                continue
            if isinstance(elem, Image):
                src = getattr(elem, "src", "") or ""
                if src and src not in urls:
                    urls.append(src)
                continue
            if kind in ("", "text"):
                for src in _html_img_srcs(str(elem)):
                    if src not in urls:
                        urls.append(src)
                continue
            children = getattr(elem, "children", None) or []
            if children:
                walk(children)

    walk(list(elements or []))
    return urls


def _extract_videos(elements) -> list[str]:
    """提取消息中的视频 URL（Satori Video 元素；引用里的跟着 walk，引用自己则跳过）。"""
    urls: list[str] = []

    def walk(elems):
        for elem in elems or []:
            kind = _element_kind(elem)
            if kind in ("quote", "reply"):
                if _quote_is_self(elem):
                    continue
                walk(getattr(elem, "children", None) or [])
                continue
            if isinstance(elem, Video) or kind == "video":
                src = getattr(elem, "src", "") or ""
                if not src:
                    attrs = getattr(elem, "attrs", None) or {}
                    src = str(attrs.get("src", "") or "")
                if src and src not in urls:
                    urls.append(src)
                continue
            children = getattr(elem, "children", None) or []
            if children:
                walk(children)

    walk(list(elements or []))
    return urls


def _extract_files(elements) -> list[tuple[str, str]]:
    """提取消息中的文件元素，返回 [(src, name), ...]。

    llbot 9.x 的 file 元素只有 id/title/size，没有 src；这里把 id 包成
    `fileid:<id>`，下载阶段再用 Satori internal API（files.getFileUrl）换真实地址。
    """
    files = []
    for elem in _walk_elements(list(elements or [])):
        if not isinstance(elem, File):
            continue
        src = getattr(elem, "src", "") or ""
        attrs = getattr(elem, "_llbot_attrs", None) or getattr(elem, "attrs", {}) or {}
        name = getattr(elem, "title", "") or str(attrs.get("title", "") or "")
        if not src:
            file_id = ""
            for key in ("id", "file_id", "fileId"):
                value = attrs.get(key)
                if value not in (None, ""):
                    file_id = str(value)
                    break
            if not file_id:
                file_id = str(getattr(elem, "id", "") or "")
            if file_id:
                src = f"fileid:{file_id}"
        if src:
            files.append((src, name))
    return files


def _safe_basename(name: str) -> str:
    """清洗文件名：只保留 basename，防止路径穿越。"""
    raw = (name or "").replace("\\", "/").strip()
    if not raw:
        return "file"
    base = raw.rsplit("/", 1)[-1]
    base = re.sub(r"[^\w.\u4e00-\u9fff-]+", "_", base)
    base = base.strip("._")
    return base or "file"


def _at_me(account: Account, elements) -> bool:
    """判断消息是否明确 @ 了机器人（@全体/@here 不视为 @ 机器人）。"""
    bot_id = account.self_id
    for elem in elements:
        if not isinstance(elem, At):
            continue
        if elem.id == bot_id:
            return True
    return False


class QQBridge:
    @staticmethod
    def _make_app() -> App:
        """建一个 Satori App。重建连接时也走这里，参数只有一处。"""
        return App(WebsocketsInfo(
            host=config.SATORI_HOST,
            port=config.SATORI_PORT,
            token=config.SATORI_TOKEN,
        ))

    def __init__(self):
        self._app = self._make_app()
        self._main_loop: asyncio.AbstractEventLoop | None = None
        self._sessions: dict[str, tuple[Account, MessageEvent]] = {}
        self._on_message: Callable[[str, str, str, list[str], list[tuple[str, bytes]], list[str]], Awaitable[None]] | None = None

    def on_qq_message(self, handler: Callable[[str, str, str, list[str], list[tuple[str, bytes]], list[str]], Awaitable[None]]):
        """注册 QQ 消息回调：handler(user_id, content, session_id, image_urls, files, video_urls)
        files 为已下载的 [(文件名, 字节内容), ...]；video_urls 为视频 URL 列表（由回调抽帧）。"""
        self._on_message = handler

    @staticmethod
    def _fix_host(url: str) -> str:
        """把 127.0.0.1/localhost 的图片地址改写为 satori 实际可达地址。"""
        parsed = urlparse(url)
        if parsed.hostname in {"127.0.0.1", "localhost", "0.0.0.0"}:
            port = parsed.port or config.SATORI_PORT
            netloc = f"{config.SATORI_HOST}:{port}"
            url = urlunparse(parsed._replace(netloc=netloc))
        return url

    async def resolve_images(self, urls: list[str]) -> list[str]:
        """把图片 URL 抓取为 base64 data URL，供模型多模态输入使用。"""
        if not urls:
            return []
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            out = []
            for url in urls:
                out.append(await self._resolve_one(session, url))
            return out

    async def download_media(
        self, url: str, max_bytes: int = 0, timeout: int = 60
    ) -> bytes:
        """下载视频/大媒体（流式读、超限即停止），失败返回 b""。"""
        target = self._fix_host(str(url or ""))
        if not target:
            return b""
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
                async with session.get(target) as resp:
                    if resp.status != 200:
                        print(f"[qq-llbot] 媒体下载失败 status={resp.status} url={target[:70]}", flush=True)
                        return b""
                    try:
                        length = int(resp.headers.get("Content-Length") or 0)
                    except ValueError:
                        length = 0
                    if max_bytes and length and length > max_bytes:
                        print(
                            f"[qq-llbot] 媒体过大（Content-Length={length} > {max_bytes}），跳过: {target[:70]}",
                            flush=True,
                        )
                        return b""
                    buf = bytearray()
                    async for chunk in resp.content.iter_chunked(64 * 1024):
                        buf.extend(chunk)
                        if max_bytes and len(buf) > max_bytes:
                            print(
                                f"[qq-llbot] 媒体过大（>{max_bytes}B），已中断下载: {target[:70]}",
                                flush=True,
                            )
                            return b""
                    return bytes(buf)
        except Exception as exc:  # noqa: BLE001
            print(f"[qq-llbot] 媒体下载异常: {target[:70]} {type(exc).__name__}: {str(exc)[:80]}", flush=True)
            return b""

    async def download_files(self, file_specs: list[tuple[str, str]], is_group: bool = False,
                             peer_id: str = "") -> list[tuple[str, bytes]]:
        """下载文件列表，返回 [(清洗后的文件名, 字节内容), ...]。

        超过 MAX_FILE_BYTES 的文件跳过并打印警告。
        """
        if not file_specs:
            return []
        timeout = aiohttp.ClientTimeout(total=60)
        out: list[tuple[str, bytes]] = []
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for src, name in file_specs:
                safe_name = _safe_basename(name)
                if src.startswith("fileid:"):
                    resolved = await self._resolve_file_url(
                        session, src[len("fileid:"):], is_group=is_group, peer_id=peer_id
                    )
                    if not resolved:
                        print(f"[qq-llbot] 文件地址解析失败: {src}", flush=True)
                        continue
                    src = resolved
                target = self._fix_host(src)
                print(f"[qq-llbot] 开始下载 {safe_name}: {target[:70]}", flush=True)
                try:
                    data = await asyncio.wait_for(self._fetch_bytes(session, target), timeout=20)
                except asyncio.TimeoutError:
                    print(f"[qq-llbot] 下载超时(20s): {safe_name}", flush=True)
                    data = b""
                if not data:
                    print(f"[qq-llbot] 文件下载失败: {src}", flush=True)
                    continue
                if len(data) > config.MAX_FILE_BYTES:
                    print(
                        f"[qq-llbot] 文件过大已跳过: {safe_name} {len(data)} > {config.MAX_FILE_BYTES}",
                        flush=True,
                    )
                    continue
                out.append((safe_name, data))
        return out

    async def _self_uid(self, session: aiohttp.ClientSession) -> str:
        """取当前登录账号的 uid（下载私聊文件时 receiverUid 要用自己的 uid）。"""
        cached = getattr(self, "_self_uid_cache", "")
        if cached:
            return cached
        account = self._pick_account()
        # satori-python 的 Account 没有 .id，只有 .self_id（uin）
        uin = str(
            getattr(account, "self_id", "") or getattr(account, "id", "") or ""
        ).strip()
        if not uin:
            return ""
        # 注意：查自己的 uid 必须传数字，传字符串会返回空串
        payload = await self._internal_call(
            session, "users/getUidByUin", int(uin) if uin.isdigit() else uin
        )
        uid = payload if isinstance(payload, str) else str((payload or {}).get("uid") or "")
        print(f"[qq-llbot] self uid lookup: uin={uin!r} payload={payload!r} uid={uid!r}", flush=True)
        if uid:
            self._self_uid_cache = uid
        return uid

    async def _internal_call(self, session: aiohttp.ClientSession, path: str, payload):
        """调 Satori internal API（body 直接是 JSON 值）。"""
        import json as _json

        url = f"http://{config.SATORI_HOST}:{config.SATORI_PORT}/v1/internal/{path}"
        account = self._pick_account()
        headers = {
            "Authorization": f"Bearer {config.SATORI_TOKEN}",
            "Content-Type": "application/json",
            "Satori-Platform": "ntqq",
            "Satori-User-ID": str(
                getattr(account, "self_id", "") or getattr(account, "id", "") or "3559594073"
            ),
        }
        print(f"[qq-llbot] internal -> {path} {str(payload)[:60]}", flush=True)
        try:
            async with session.post(
                url, data=_json.dumps(payload), headers=headers,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status != 200:
                    print(f"[qq-llbot] internal {path} HTTP {resp.status}", flush=True)
                    return None
                text = await resp.text()
                print(f"[qq-llbot] internal <- {path} {resp.status} {text[:80]}", flush=True)
                try:
                    return _json.loads(text)
                except Exception:  # noqa: BLE001
                    return None
        except Exception as exc:  # noqa: BLE001
            print(f"[qq-llbot] internal {path} EXC {type(exc).__name__}: {str(exc)[:100]}", flush=True)
            return None

    async def _ensure_self_uid(self) -> None:
        """确保知道当前账号的 uid（用于判断引用是否来自 bot 自己）。"""
        global _SELF_UID
        if _SELF_UID:
            return
        import aiohttp as _aiohttp

        account = self._pick_account()
        uin = str(getattr(account, "self_id", "") or "").strip()
        if not uin:
            return
        try:
            async with _aiohttp.ClientSession(timeout=_aiohttp.ClientTimeout(total=8)) as session:
                payload = await self._internal_call(
                    session, "users/getUidByUin", int(uin) if uin.isdigit() else uin
                )
                if isinstance(payload, str) and payload:
                    _SELF_UID = payload
                    print(f"[qq-llbot] self uid = {_SELF_UID}", flush=True)
        except Exception:  # noqa: BLE001
            pass

    async def _resolve_file_url(self, session: aiohttp.ClientSession, file_id: str,
                                is_group: bool = False, peer_id: str = "") -> str:
        """把 llbot 的文件 id 换成下载地址。

        getFileUrl(fileUuid, isGroup, receiverUid)：
          - 私聊：receiverUid 必须是**当前账号自己的 uid**（不是发送者）
          - 群聊：receiverUid 是群号（isGroup=true）
        """
        if is_group:
            receiver = str(peer_id or "").strip()
        else:
            receiver = await self._self_uid(session)
        if not receiver:
            print(f"[qq-llbot] 无法确定文件接收者 uid: {file_id}", flush=True)
            return ""
        payload = await self._internal_call(
            session, "files/getFileUrl", [file_id, bool(is_group), receiver]
        )
        resolved = str((payload or {}).get("url") or "")
        if not resolved:
            print(f"[qq-llbot] getFileUrl 返回空 URL: {file_id} {payload}", flush=True)
        return resolved

    def _sync_fetch(self, url: str, timeout: int = 20) -> bytes:
        """阻塞下载（放在线程里跑，避免 aiohttp 挂死拖住事件循环）。"""
        import urllib.request

        print(f"[qq-llbot] sync_fetch connect: {url[:60]}", flush=True)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            print(f"[qq-llbot] sync_fetch status={resp.status}", flush=True)
            data = resp.read()
            print(f"[qq-llbot] sync_fetch read {len(data)} bytes", flush=True)
            return data

    async def _fetch_bytes(self, session, url: str) -> bytes:
        try:
            data = await asyncio.to_thread(self._sync_fetch, url, 20)
            if not data:
                print(f"[qq-llbot] 下载为空: {url[:80]}", flush=True)
            return data
        except Exception as exc:  # noqa: BLE001
            print(f"[qq-llbot] 下载失败: {url[:80]} {type(exc).__name__}: {str(exc)[:80]}", flush=True)
            return b""

    async def _resolve_one(self, session: aiohttp.ClientSession, url: str) -> str:
        try:
            async with session.get(url) as resp:
                if resp.status != 200:
                    print(f"[qq-llbot] 图片下载失败 status={resp.status} url={url}", flush=True)
                    return ""
                data = await resp.read()
                if not data:
                    return ""
                ctype = resp.headers.get("Content-Type", "")
                if not ctype or not ctype.startswith("image/"):
                    ctype = mimetypes.guess_type(url.split("?", 1)[0])[0] or "image/jpeg"
                b64 = base64.b64encode(data).decode("ascii")
                return f"data:{ctype};base64,{b64}"
        except Exception as e:
            print(f"[qq-llbot] 图片下载失败 {url}: {e}", flush=True)
            return ""

    @property
    def app(self) -> App:
        return self._app

    @property
    def sessions(self) -> dict:
        return self._sessions

    def setup_listener(self):
        """注册 Satori 消息监听"""

        @self._app.register_on(EventType.MESSAGE_CREATED)
        async def _on_qq_message(account: Account, event: MessageEvent):
            user_id = event.user.id
            elements = event.message.message
            session_key, is_group = _session_key(event)

            # 群聊：只有被 @ 机器人才继续下发
            if is_group and config.GROUP_AT_REQUIRED and not _at_me(account, elements):
                print(
                    f"[qq-llbot] 群聊消息未@机器人，忽略 user={user_id} group={event.channel.id}",
                    flush=True,
                )
                return

            await self._ensure_self_uid()
            content = _strip_at(elements)
            image_urls = _extract_images(elements)
            video_urls = _extract_videos(elements)
            file_specs = _extract_files(elements)

            # 保存 session，用于后续推送回复
            self._sessions[session_key] = (account, event)

            print(
                f"[qq-llbot] 收到 QQ 消息 user={user_id} session={session_key} "
                f"content={content[:50]}... images={len(image_urls)} videos={len(video_urls)} files={len(file_specs)}",
                flush=True,
            )

            if self._on_message and (content or image_urls or video_urls or file_specs):
                # 下载文件（顺序执行，失败/超大的会跳过）
                peer = str(event.channel.id) if is_group else str(event.user.id)
                files = await self.download_files(file_specs, is_group=is_group, peer_id=peer)

                if file_specs and len(files) < len(file_specs):
                    # 下载失败先重试一次（QQ 的文件链接偶尔会瞬断）
                    await asyncio.sleep(1.0)
                    files = await self.download_files(file_specs, is_group=is_group, peer_id=peer)

                if file_specs and len(files) == 0:
                    # 一个都没下来：不投给模型，直接回用户，避免白白触发一次模型请求
                    names = '、'.join(name or 'file' for _src, name in file_specs)
                    print(f"[qq-llbot] 文件全部下载失败，直接回用户: {names}", flush=True)
                    await self.send(
                        session_key,
                        text=f"[文件接收失败] {names} 下载失败（可能链接已过期），请重新发送",
                    )
                    return

                if file_specs and len(files) < len(file_specs):
                    # 部分失败：投递成功的部分，并提醒模型还缺哪些
                    ok_names = {name for name, _data in files}
                    missing = '、'.join(
                        name or 'file' for _src, name in file_specs if (name or 'file') not in ok_names
                    )
                    content = (content + "\n" if content else "") + f"[部分文件下载失败] {missing}"
                    print(
                        f"[qq-llbot] 部分文件下载失败: 成功 {len(files)}/{len(file_specs)}",
                        flush=True,
                    )

                print(f"[qq-llbot] 投递任务: files={len(files)} content_len={len(content)}", flush=True)
                await self._on_message(user_id, content, session_key, image_urls, files, video_urls)

    async def send(
        self,
        session_id: str,
        text: str = "",
        images: list[str] | None = None,
        files: list[tuple[str, bytes]] | None = None,
        file_paths: list[tuple[str, str]] | None = None,
    ) -> bool:
        """向 QQ 会话（私聊用户/群）推送消息。返回是否**真的送达**。

        发送目标优先用 `_sessions` 里缓存的 event（能带上 `referrer`，表现为引用回复）；
        缓存未命中时**从 session_id 重建目标**（主动推送 / 重启后 / 缓冲补发都走这条）。
        两条路径的差别只有引用回复样式 —— 对定时提醒、离线转投这类本就没有入站消息的
        推送，`referrer=None` 是唯一可能，也是语义正确的。

        返回 bool 是投递确认的前提：调用方据此 ack，调度器才知道该转投还是缓冲。

        images: 图片 URL 列表
        files:  [(文件名, 字节内容), ...] 以 Satori File 元素发送
        """
        msg = []
        if text:
            msg.append(Text(text))

        for url in (images or []):
            try:
                msg.append(Image(src=url))
            except Exception as e:
                print(f"[qq-llbot] 图片加载失败: {url}, {e}", flush=True)

        for name, path in (file_paths or []):
            try:
                # llbot 9.x 只认 file://（它在容器内读文件），所以传绝对路径而不是字节
                msg.append(File.of(path=path, name=name))
            except Exception as e:
                print(f"[qq-llbot] 文件元素构造失败(path): {name}, {e}", flush=True)
                msg.append(Text(f"[文件] {name}"))

        for name, data in (files or []):
            try:
                msg.append(File.of(raw=data, name=name))
            except Exception as e:
                print(f"[qq-llbot] 文件构造失败: {name}, {e}", flush=True)
                # 降级：至少告知文件名，避免静默丢失
                msg.append(Text(f"[文件] {name}"))

        if not msg:
            return False

        # 路径 1：本轮刚收到过消息 → 用缓存 event（保引用回复）
        cached = self._sessions.get(session_id)
        if cached is not None:
            account, event = cached
            try:
                sent = await account.send(event, msg)
                _remember_sent_id(getattr(sent, "id", ""))
                print(f"[qq-llbot] 已推送消息给 {session_id}", flush=True)
                return True
            except Exception as e:
                print(f"[qq-llbot] 推送失败（缓存 event 路径）session={session_id}: {e}", flush=True)
                return False

        # 路径 2：从 session_id 重建目标（主动推送 / 重启后 / 缓冲补发）
        target = parse_session_target(session_id)
        if target is None:
            print(f"[qq-llbot] 无法解析会话目标，放弃推送 session={session_id!r}", flush=True)
            return False

        account = self._pick_account()
        if account is None:
            print(
                f"[qq-llbot] 当前无可用 QQ 账号（Satori 未登录），无法推送 session={session_id}",
                flush=True,
            )
            return False

        kind, target_id = target
        try:
            if kind == "group":
                # 群号就是 channel id
                sent = await account.send_message(target_id, msg)
                _remember_sent_id(getattr(sent, "id", ""))
            else:
                # 私聊：先拿 channel 再发。
                # 注意不能用 send_private_message —— 它内部是 "".join(str(i) for i in message)，
                # 会把元素列表拍平成纯文本，图片/文件语义全丢。
                channel = await account.user_channel_create(user_id=target_id)
                sent = await account.send_message(channel, msg)
                _remember_sent_id(getattr(sent, "id", ""))
            print(f"[qq-llbot] 已推送消息给 {session_id}（重建目标路径）", flush=True)
            return True
        except Exception as e:
            print(f"[qq-llbot] 推送失败（重建目标路径）session={session_id}: {e}", flush=True)
            return False

    def _pick_account(self) -> Account | None:
        """取一个已登录的 Satori 账号（App.accounts 在 WebSocket 登录时就填好了，
        不需要任何用户消息）。优先取 `connected` 已就绪的。"""
        accounts = list(getattr(self._app, "accounts", {}).values())
        for account in accounts:
            connected = getattr(account, "connected", None)
            if connected is not None and connected.is_set():
                return account
        return accounts[0] if accounts else None

    def is_qq_online(self) -> bool:
        """QQ 渠道是否可用（Satori 账号已连接）。"""
        account = self._pick_account()
        if account is None:
            return False
        connected = getattr(account, "connected", None)
        return True if connected is None else connected.is_set()

    def has_account(self) -> bool:
        """启动早期是否已经从 Satori 拿到账号（拿不到就是 llbot 还没登录好）。"""
        return bool(getattr(self._app, "accounts", {}))

    def setup_lifecycle(self, on_online, on_offline=None):
        """注册 Satori 登录状态回调。

        上线 → 通知调度器补发缓冲（原有行为）。
        下线 → 交给调用方**主动退订**调度器事件流：这样调度器会按优先级把可见事件
        交给另一个后端（qqofficial），而不是继续往一个发不出去的通道空投。
        全程不用心跳：Satori 的状态机事件就是边沿。
        """

        @self._app.lifecycle
        async def _on_login_state(account: Account, state):
            try:
                is_online = str(getattr(state, "name", state)).upper().endswith("ONLINE")
            except Exception:
                is_online = False
            if is_online:
                print("[qq-llbot] Satori 已上线，通知调度器补发缓冲", flush=True)
                await on_online()
                return
            print(f"[qq-llbot] Satori 状态变化 -> {state!r}（非在线）", flush=True)
            if on_offline is not None:
                await on_offline()


    async def run(self):
        """启动 Satori 客户端"""
        self._main_loop = asyncio.get_running_loop()
        await self._app.run_async()
