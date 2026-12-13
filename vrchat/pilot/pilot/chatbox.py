"""VRChat chatbox 输出：把文本发进 VRChat 的聊天框（OSC `/chatbox/*`）。

**为什么放在 pilot**
P4 迁移完成后 `admin-panel` 的 OSC 实现已删除；集群 `vrchat-service` 虽然实现了
chatbox（`bridge.py`，144 字截断 + 1.5 s 限流），但它在 pod 内、`VRC_HOST` 默认
`127.0.0.1`，UDP 到不了宿主机的 VRChat。pilot 本身就在 Windows 上、已经持有
`osc.send()`，因此由它承担**宿主侧唯一出口**。

**VRChat 侧契约**
    /chatbox/typing    bool                  「正在输入」指示
    /chatbox/input     string, bool, bool    文本 / 立即发送 / 通知音

限制（沿用渠道文档的实测值）：
    · 单条 ≤ 144 字符，超出必须拆成多条；
    · 两条 chatbox 之间至少 1.5 s，否则 VRChat 会吞掉前一条。

**行为约定**
· 拆分是字符级、CJK 感知：优先在句末标点/空格处断，绝不切坏 UTF-8；
· 多条串行发送，队列满时**明确报错**而不是静默丢弃；
· 只有真正 `sendto` 成功才计 `sent`，异常写进 `last_error`，不假装成功。
"""

from __future__ import annotations

import queue
import re
import threading
import time
from dataclasses import dataclass

from . import osc

CHATBOX_MAX_CHARS = 144
MIN_INTERVAL_S = 1.5

# CJK 字符（用于判断拼接时要不要加空格）
_CJK_RE = re.compile(r"[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff00-\uffef]")

# 句子结束符：优先在这里断开
_SENT_END = "。！？!?…；;"
# 次级断点（逗号类）
_SOFT_END = "，、,：:"


def _is_cjk(ch: str) -> bool:
    return bool(_CJK_RE.match(ch))


def _smart_join(left: str, right: str) -> str:
    """拼接两段文本：两边都是中日韩字符时不加空格。"""
    if not left:
        return right
    if not right:
        return left
    if _is_cjk(left[-1]) or _is_cjk(right[0]):
        return left + right
    return left + " " + right


def _best_cut(text: str, max_chars: int) -> int:
    """在 [max*0.6, max] 区间里挑一个最好的断点，返回切分下标。"""
    low = max(1, int(max_chars * 0.6))
    window = text[low:max_chars]
    # 1) 句末标点（尽量靠后，但不要把标点留在上一句外面）
    for i in range(len(window) - 1, -1, -1):
        if window[i] in _SENT_END:
            return low + i + 1
    # 2) 空格（拉丁文本）
    idx = max(text.rfind(" ", low, max_chars), text.rfind("\u3000", low, max_chars))
    if idx > 0:
        return idx
    # 3) 逗号类
    for i in range(len(window) - 1, -1, -1):
        if window[i] in _SOFT_END:
            return low + i + 1
    # 4) 硬断（没有标点的长串，比如 URL / 连续英文）
    return max_chars


def _wrap_line(line: str, max_chars: int) -> list[str]:
    """把一行超长文本切成若干段，每段 ≤ max_chars。"""
    if len(line) <= max_chars:
        return [line]
    out: list[str] = []
    rest = line
    while len(rest) > max_chars:
        cut = _best_cut(rest, max_chars)
        piece = rest[:cut].strip()
        if piece:
            out.append(piece)
        rest = rest[cut:].strip()
    if rest:
        out.append(rest)
    return out


def split_message(text: str, max_chars: int = CHATBOX_MAX_CHARS,
                  merge_lines: bool = True) -> list[str]:
    """把任意文本拆成若干条 ≤ max_chars 的 chatbox 消息。

    merge_lines=True 时会把相邻的短行贪心地合并（减少发送条数，避免用户只看到最后一条）。
    """
    if not text:
        return []
    max_chars = max(8, int(max_chars))
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [ln.strip() for ln in normalized.split("\n")]
    lines = [ln for ln in lines if ln]

    chunks: list[str] = []
    for line in lines:
        chunks.extend(_wrap_line(line, max_chars))

    if not merge_lines:
        return chunks

    merged: list[str] = []
    for chunk in chunks:
        if merged:
            candidate = _smart_join(merged[-1], chunk)
            if len(candidate) <= max_chars:
                merged[-1] = candidate
                continue
        merged.append(chunk)
    return merged


@dataclass
class ChatboxItem:
    text: str
    immediate: bool = True
    notify: bool = False
    typing_ms: int = 0
    source: str = "manual"


class ChatboxSink:
    """串行发送线程：一次只发一条，条之间保证 min_interval。"""

    def __init__(self, host: str = "127.0.0.1", port: int = 9000, *,
                 max_chars: int = CHATBOX_MAX_CHARS,
                 min_interval: float = MIN_INTERVAL_S,
                 merge_lines: bool = True,
                 typing: bool = True,
                 typing_max_ms: int = 1200,
                 notify: bool = False,
                 queue_max: int = 64,
                 sender=None) -> None:
        self.host = host
        self.port = int(port)
        self.max_chars = int(max_chars)
        self.min_interval = max(0.0, float(min_interval))
        self.merge_lines = bool(merge_lines)
        self.typing = bool(typing)
        self.typing_max_ms = max(0, int(typing_max_ms))
        self.default_notify = bool(notify)

        self._queue: queue.Queue[ChatboxItem] = queue.Queue(maxsize=max(1, int(queue_max)))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

        self.sent = 0
        self.dropped = 0
        self.last_error = ""
        self.last_text = ""
        self.last_sent_ts = 0.0

        self._sender = sender or self._osc_send

    # ── 发送原语 ─────────────────────────────────────────────

    def _osc_send(self, address: str, *args) -> None:
        osc.send(address, *args, host=self.host, port=self.port)

    # ── 生命周期 ─────────────────────────────────────────────

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="chatbox", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None

    # ── 对外 ─────────────────────────────────────────────────

    def send(self, text: str, *, immediate: bool = True, notify: bool | None = None,
             typing: bool | None = None, typing_ms: int | None = None,
             source: str = "manual") -> dict:
        """拆分并入队；返回是否全部入队（不是"已发送"）。"""
        chunks = split_message(text, self.max_chars, self.merge_lines)
        if not chunks:
            return {"ok": False, "error": "empty_text", "queued": 0}

        use_typing = self.typing if typing is None else bool(typing)
        queued = 0
        rejected = 0
        for chunk in chunks:
            item = ChatboxItem(
                text=chunk,
                immediate=bool(immediate),
                notify=self.default_notify if notify is None else bool(notify),
                typing_ms=self._resolve_typing_ms(typing_ms, len(chunk), use_typing),
                source=source,
            )
            try:
                self._queue.put_nowait(item)
                queued += 1
            except queue.Full:
                rejected += 1
        if rejected:
            self.dropped += rejected
            self.last_error = "queue_full"
        return {
            "ok": queued > 0,
            "error": "" if not rejected else "queue_full",
            "queued": queued,
            "rejected": rejected,
            "chunks": chunks,
            "queue_depth": self._queue.qsize(),
        }

    def status(self) -> dict:
        return {
            "osc": f"{self.host}:{self.port}",
            "running": bool(self._thread and self._thread.is_alive()),
            "queue_depth": self._queue.qsize(),
            "sent": self.sent,
            "dropped": self.dropped,
            "max_chars": self.max_chars,
            "min_interval": self.min_interval,
            "merge_lines": self.merge_lines,
            "typing": self.typing,
            "last_text": self.last_text,
            "last_error": self.last_error,
        }

    # ── 内部 ─────────────────────────────────────────────────

    def _resolve_typing_ms(self, explicit: int | None, chars: int, use_typing: bool) -> int:
        if not use_typing:
            return 0
        if explicit is not None:
            return max(0, int(explicit))
        # 按字数估一个"打字"时长：短句别太久，长句别超过上限
        return min(self.typing_max_ms, 250 + 45 * chars)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                item = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                self._deliver(item)
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"send_failed: {exc}"
            finally:
                self._queue.task_done()

    def _deliver(self, item: ChatboxItem) -> None:
        # 限流：与上一条 chatbox 至少隔 min_interval（首条不等）
        if self.last_sent_ts:
            wait = self.min_interval - (time.monotonic() - self.last_sent_ts)
            if wait > 0 and self._stop.wait(wait):
                return

        if item.typing_ms > 0:
            self._sender("/chatbox/typing", True)
            if self._stop.wait(item.typing_ms / 1000.0):
                return

        self._sender("/chatbox/input", item.text, item.immediate, item.notify)
        self.last_sent_ts = time.monotonic()

        if item.typing_ms > 0:
            self._sender("/chatbox/typing", False)

        with self._lock:
            self.sent += 1
            self.last_text = item.text
            self.last_error = ""
