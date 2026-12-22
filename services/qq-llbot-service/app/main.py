"""
qq-llbot-service 入口。

启动流程：
1. 初始化 Satori QQ 桥接
2. 连接 task-scheduler-service 订阅事件流
3. QQ 消息 → CreateTask → scheduler → orchestrator → 事件回流 → 推送 QQ

文件收发：
- 收：QQ 消息中的 File 元素下载后保存到用户工作空间
      /app/workspace/users/<user_id>/，并在 content 中附路径说明，
      agent 可用 file-read 等工具读取。
- 发：保持现有 image 方式（agent 工具产出 asset_url → assistant_message 的
      images 字段 → QQ 以 Image 元素推送），暂不引入独立文件事件。
"""
import asyncio
import re
from pathlib import Path

from app import config
from app.outbound_markers import parse_reply
from app.qq_bridge import QQBridge
from app.scheduler_client import SchedulerClient


def _safe_workspace_segment(user_id: str) -> str:
    """把 user_id 转成安全目录名，与 orchestrator/tool-runtime 的规则保持一致。"""
    raw = str(user_id or "default").strip()
    if not raw:
        raw = "default"
    safe = re.sub(r"[^0-9A-Za-z_.@-]+", "_", raw)
    safe = safe.strip("._") or "default"
    if safe in {".", ".."}:
        safe = "default"
    return safe


async def _save_files(user_id: str, files: list[tuple[str, bytes]]) -> list[str]:
    """把收到的文件写入用户工作空间，返回给 agent 的路径说明列表。

    文件名为 qq_bridge 清洗后的 basename，路径统一为
    /app/workspace/users/<safe_user_id>/<name>（与 tool-runtime 一致）。
    """
    notes: list[str] = []
    if not files:
        return notes
    safe_user = _safe_workspace_segment(user_id)
    user_dir = config.WORKSPACE_DIR / "users" / safe_user / "uploads" / "files"
    try:
        user_dir.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        print(f"[qq-llbot] 无法创建用户工作空间 {user_dir}: {exc}", flush=True)
        return notes

    for name, data in files:
        try:
            dest = user_dir / name
            dest.write_bytes(data)
            rel = f"uploads/files/{name}"
            notes.append(
                f"[已收到文件] {name}（{len(data)} bytes），工作区路径：{rel}（直接用 file-read 读）"
            )
            print(f"[qq-llbot] 已保存文件 {dest} ({len(data)} bytes)", flush=True)
        except Exception as exc:
            print(f"[qq-llbot] 保存文件失败 {name}: {exc}", flush=True)
    return notes


# 转发记录里的图片附件行，形如：
#   [附件1] 类型:图片 文件名:xxx.jpg 尺寸:1280x5672 大小:429.9KB URL:https://multimedia.nt.qq.com.cn/download?...
# 这些 URL 带 rkey/fileid，模型手抄极易掉字符（实测 400），所以收消息时就下载成图片、
# 并把正文里的长 URL 抹掉，别留给模型复制。
_ATTACH_IMG_RE = re.compile(
    r"\[附件\d+\][^\n]*?类型\s*[:：]\s*图片[^\n]*?URL\s*[:：]\s*(\S+)"
)
_QQ_MEDIA_URL_RE = re.compile(r"https?://multimedia\.nt\.qq\.com\.cn/\S+")


async def _pull_attachment_images(bridge, content: str) -> tuple[str, list[str]]:
    """把正文里"附件N 类型:图片 ... URL:…"的图下载成 data URL，并抹掉长 URL。

    返回 (新正文, 图片列表)。下载失败则原样保留（至少模型知道有图）。
    """
    urls = _ATTACH_IMG_RE.findall(content or "")
    if not urls:
        if _QQ_MEDIA_URL_RE.search(content or ""):
            return _QQ_MEDIA_URL_RE.sub("[图片链接已移除]", content), []
        return content, []

    resolved = [u for u in await bridge.resolve_images(urls) if u]
    if not resolved:
        # 下载失败：把长链接换成占位符，别让模型去手抄（抄了必 400）
        return _QQ_MEDIA_URL_RE.sub("[图片链接不可用]", content), []

    counter = {"n": 0}

    def _drop(match: re.Match) -> str:
        if counter["n"] >= len(resolved):
            return match.group(0)
        counter["n"] += 1
        text = match.group(0)
        url = match.group(1)
        return text.replace(url, "[已作为图片加载]")

    new_content = _ATTACH_IMG_RE.sub(_drop, content)
    new_content = _QQ_MEDIA_URL_RE.sub("[图片链接已移除]", new_content)
    return new_content, resolved



def _append_media_note(content: str, note: str) -> str:
    note = str(note or "").strip()
    if not note:
        return content
    return (content + "\n" if content else "") + f"[{note}]"


async def _apply_storyboards(
    bridge, content: str, images: list[str], video_urls: list[str] | None
) -> tuple[str, list[str]]:
    """动图/视频抽帧（第二期）：失败只加说明，绝不影响消息下发。"""
    from app import storyboard as _sb

    # 动图：GIF data URL → 拼图替换；失败保留原图
    new_images: list[str] = []
    for img in images:
        try:
            sheet, note = await asyncio.to_thread(_sb.gif_storyboard, img)
        except Exception as exc:  # noqa: BLE001
            sheet, note = "", f"动图抽帧失败（{type(exc).__name__}）"
        if sheet:
            new_images.append(sheet)
            print(f"[qq-llbot] 动图抽帧成功: {note} sheet_len={len(sheet)}", flush=True)
        else:
            new_images.append(img)
        if note:
            content = _append_media_note(content, note)
            if not sheet:
                print(f"[qq-llbot] 动图未抽帧（保留原图）: {note}", flush=True)
    images = new_images

    # 视频：下载（≤20MB、只看前 30s）→ 抽帧拼图 → 追加进 images
    for url in video_urls or []:
        try:
            data = await bridge.download_media(
                str(url), max_bytes=_sb.MAX_SOURCE_BYTES, timeout=60
            )
            sheet, note = await asyncio.to_thread(_sb.video_storyboard, data)
        except Exception as exc:  # noqa: BLE001
            sheet, note = "", f"视频抽帧失败（{type(exc).__name__}）"
        if sheet:
            images.append(sheet)
            print(f"[qq-llbot] 视频抽帧成功: {note} sheet_len={len(sheet)}", flush=True)
        else:
            print(f"[qq-llbot] 视频未抽帧: {note}", flush=True)
        if note:
            content = _append_media_note(content, note)
    return content, images


async def main():
    bridge = QQBridge()
    scheduler = SchedulerClient(config.SCHEDULER_TARGET)

    # ── QQ 消息 ─→ scheduler ──────────────────────────────
    async def on_qq_message(
        user_id: str,
        content: str,
        session_id: str,
        image_urls: list[str],
        files: list[tuple[str, bytes]],
        video_urls: list[str] | None = None,
    ):
        images = [img for img in await bridge.resolve_images(image_urls) if img]
        if not content and images:
            content = "[图片]"

        # 收到的文件保存到用户工作空间，并在 content 中告知 agent 路径
        file_notes = await _save_files(user_id, files)
        if file_notes:
            content = (content + "\n" if content else "") + "\n".join(file_notes)
        # 转发记录里的图片附件：下载 + 抹掉长 URL（模型手抄必错）
        content, attach_images = await _pull_attachment_images(bridge, content)
        if attach_images:
            images.extend(attach_images)
            print(
                f"[qq-llbot] 附件图片已加载 {len(attach_images)} 张（正文链接已移除）",
                flush=True,
            )
        # 动图/视频抽帧（失败不阻塞，只加说明）
        content, images = await _apply_storyboards(bridge, content, images, video_urls)
        if not content and not images:
            return

        result = await scheduler.create_task(
            user_id=user_id,
            content=content,
            channel="qq",
            session_id=session_id,
            images=images,
        )
        if result["ok"]:
            print(
                f"[qq-llbot] 任务已提交 user={user_id} session={session_id} "
                f"task_id={result['task_id']}",
                flush=True,
            )
        else:
            await bridge.send(session_id, f"提交失败：{result['error']}")

    bridge.on_qq_message(on_qq_message)

    # QQ 恢复在线 → 通知调度器补发它缓冲的可见消息（缓冲的所有者是调度器）
    # 掉线 → 主动退订事件流，让调度器按优先级换到 qqofficial，而不是继续空投。
    # 两者都是**边沿触发**（Satori 状态机 / 连续发送失败），不用心跳。
    online_event = asyncio.Event()
    online_event.set()  # 启动先当作在线；收到下线边沿再清空

    async def on_qq_online():
        online_event.set()
        flushed = await scheduler.flush_buffered(channel="qq")
        if flushed:
            print(f"[qq-llbot] 已请求补发缓冲消息 {flushed} 条", flush=True)

    async def on_qq_offline():
        if online_event.is_set():
            print("[qq-llbot] QQ 掉线：退订调度器事件（让另一个后端接手）", flush=True)
        online_event.clear()

    bridge.setup_lifecycle(on_qq_online, on_qq_offline)
    bridge.setup_listener()

    # ── scheduler 事件 → QQ 推送 ──────────────────────────
    async def event_loop():
        fail_streak = 0
        while True:
            # 掉线期间不订阅：让调度器把可见事件交给另一个后端（qqofficial），
            # 非可见事件照旧丢弃（本来就不进用户通道）。
            if not online_event.is_set():
                print("[qq-llbot] QQ 离线中：已退订调度器事件，等待上线边沿", flush=True)
                await online_event.wait()
                print("[qq-llbot] QQ 已恢复：重新订阅调度器事件", flush=True)
            try:
                async for event in scheduler.subscribe_events(
                    subscriber_id=config.SUBSCRIBER_ID,
                    channels=["qq"],
                    priority=config.SUBSCRIBER_PRIORITY,
                ):
                    event_type = event.get("type", "")
                    event_id = event.get("event_id", "")
                    # 群聊/私聊都按会话路由，私聊时 session_id 即 qq_{user_id}
                    user_id = event.get("user_id", "")
                    session_id = event.get("session_id", "") or f"qq_{user_id}"
                    text = event.get("text", "")
                    images = event.get("images", [])
                    metadata = event.get("metadata", {})

                    # 调度器在需要确认的事件上打 `_ack_required=1`（与它的 is_ack_required 同源），
                    # 消费端只回报结果，不重复实现一遍判定规则。
                    needs_ack = str(metadata.get("_ack_required") or "").strip() == "1"

                    if str(event_type or "").startswith("assistant") or not str(text or "").strip():
                        print(
                            f"[qq-llbot] [event] type={event_type} user={event.get('user_id')} "
                            f"session={session_id} text_len={len(str(text or ''))} "
                            f"visible={metadata.get('visible_to_user')} keys={list(metadata.keys())}",
                            flush=True,
                        )
                    delivered = None  # None = 本条事件无需投递（过程类）
                    if event_type in {"assistant_message", "assistant_intermediate"} and metadata.get("visible_to_user") == "true":
                        # 插件（如 B 站预览）可能已经把内容直接发给用户了，又通过框架补一条空事件；
                        # 空文本 + 无图 + 无文件 = 空标记，只 ack、不投递，避免集群多一条空气泡。
                        empty_marker = (
                            not str(text or "").strip()
                            and not images
                            and not str(metadata.get("file_abs") or "").strip()
                        )
                        if empty_marker:
                            print("[qq-llbot] 跳过空 assistant_message（只 ack）", flush=True)
                            delivered = True
                        send_files: list[tuple[str, bytes]] = []
                        send_paths: list[tuple[str, str]] = []
                        file_abs = str(metadata.get("file_abs") or "").strip()
                        if file_abs:
                            from pathlib import Path as _Path

                            fp = _Path(file_abs)
                            if fp.is_file():
                                send_paths.append(
                                    (str(metadata.get("file_name") or fp.name), str(fp))
                                )
                            else:
                                print(f"[qq-llbot] 待发文件不存在: {file_abs}", flush=True)
                        if not empty_marker:
                            has_attachment = bool(images or send_files or send_paths)
                            suppress, parts = parse_reply(text, has_attachment=has_attachment)
                            if suppress:
                                print("[qq-llbot] [[noreply]] 静默：整条不发送", flush=True)
                                delivered = True
                            elif not parts:
                                delivered = True
                            else:
                                sent_any = False
                                for idx, part in enumerate(parts):
                                    first = idx == 0
                                    ok = await bridge.send(
                                        session_id,
                                        text=part,
                                        images=images if first else [],
                                        files=send_files if first else [],
                                        file_paths=send_paths if first else [],
                                    )
                                    if ok:
                                        sent_any = True
                                    else:
                                        print(
                                            f"[qq-llbot] 第 {idx + 1}/{len(parts)} 段发送失败 session={session_id}",
                                            flush=True,
                                        )
                                delivered = sent_any
                                if len(parts) > 1:
                                    print(
                                        f"[qq-llbot] [[split]] 已按序发送 {len(parts)} 段 session={session_id}",
                                        flush=True,
                                    )
                    elif event_type == "task_waiting_user":
                        delivered = await bridge.send(
                            session_id, text=text or "出现某些问题，询问无法发送，请重新发送", images=[]
                        )
                    elif event_type in {
                        "task_failed",
                        "task_timeout",
                        "task_cancelled",
                        "task_error",
                        "task_finished_with_error",
                    }:
                        message = text or event.get("error") or "任务失败"
                        delivered = await bridge.send(session_id, text=f"任务失败：{message}", images=[])

                    if needs_ack and delivered is not None:
                        # 投递失败 → 交给调度器：按用户渠道优先级转投，全失败再缓冲
                        disposition = await scheduler.ack_event(
                            subscriber_id=config.SUBSCRIBER_ID,
                            event_id=event_id,
                            ok=bool(delivered),
                            error="" if delivered else (
                                "satori offline" if not bridge.is_qq_online() else "send failed"
                            ),
                        )
                        if not delivered:
                            print(
                                f"[qq-llbot] 投递失败已回报 event={event_id} type={event_type} "
                                f"disposition={disposition}",
                                flush=True,
                            )
                            # 连续发送失败 = 疑似掉线边沿：退订，让调度器换后端（不用心跳）
                            #
                            # 但只有「连接层确实在线」时才不计数：
                            # 单条消息推不出去（例如目标用户不存在 / 拿不到用户信息）是**该事件的
                            # 问题**，不代表 QQ 掉线。之前把这种失败也累计，3 条假目标就把自己
                            # 判定成离线并退订，导致「能发不能收」。
                            if not bridge.is_qq_online():
                                fail_streak += 1
                            if fail_streak >= int(config.OFFLINE_SEND_FAILURES or 3):
                                fail_streak = 0
                                await on_qq_offline()
                                break
                        else:
                            fail_streak = 0

                    # Satori 状态机已判定下线 → 立刻退订（下一条事件不该再由本后端接）
                    if not online_event.is_set():
                        break
            except Exception as exc:
                # 订阅流异常（调度器重启/网络抖动）：等一下再重订，别退出整个协程
                print(f"[qq-llbot] 事件订阅中断：{exc}（2s 后重订）", flush=True)
                await asyncio.sleep(2)
                continue

    # ── 并行启动 ──────────────────────────────────────────
    async def _run_bridge_with_retry():
        """启动期 / 运行期等不到 Satori 账号时，退出进程让 k8s 重启，最多 N 次。

        背景：llbot 的 QQ 登录比渠道慢，渠道先连上 satori 时 identify 拿不到账号；
        satori 客户端之后不会自己重新认证，只能整进程重启。
        计数器写在 workspace（PVC）里，10 分钟内有效，避免无限重启刷屏。
        """
        import os
        import time

        counter = Path("/app/workspace/.qq-llbot-satori-retries")
        wait = float(config.SATORI_RECONNECT_DELAY)
        max_attempts = int(config.SATORI_RECONNECT_MAX)

        def read_attempts() -> int:
            try:
                ts, n = counter.read_text(encoding="utf-8").split(",")
                if time.time() - float(ts) > 600:
                    return 0
                return int(n)
            except Exception:
                return 0

        def write_attempts(n: int) -> None:
            try:
                counter.parent.mkdir(parents=True, exist_ok=True)
                counter.write_text(f"{time.time()},{n}", encoding="utf-8")
            except Exception:
                pass

        run_task = asyncio.create_task(bridge.run())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        while loop.time() < deadline:
            await asyncio.sleep(0.5)
            if bridge.has_account():
                break

        if not bridge.has_account():
            attempts = read_attempts() + 1
            if attempts > max_attempts:
                print(
                    f"[qq-llbot] Satori 等不到账号，已连续重启 {max_attempts} 次，放弃重试"
                    f"（账号恢复后重启进程即可）",
                    flush=True,
                )
                # 注意：不能 return —— 主协程结束会让进程退出，k8s 又把容器拉起来，
                # 等于绕过上限无限重启。这里挂着就行，等人工重启。
                await asyncio.Event().wait()
            write_attempts(attempts)
            print(
                f"[qq-llbot] Satori 等不到账号，重启进程重试（第 {attempts}/{max_attempts} 次）",
                flush=True,
            )
            os._exit(1)

        write_attempts(0)
        print("[qq-llbot] Satori 账号已就绪", flush=True)

        missing_since = None
        while not run_task.done():
            await asyncio.sleep(1)
            if run_task.done():
                break
            if bridge.has_account():
                if missing_since is not None:
                    missing_since = None
                    print("[qq-llbot] Satori 账号恢复", flush=True)
                write_attempts(0)
                continue
            if missing_since is None:
                missing_since = loop.time()
                continue
            if loop.time() - missing_since <= wait:
                continue
            attempts = read_attempts() + 1
            if attempts > max_attempts:
                print(
                    f"[qq-llbot] Satori 账号持续缺失，已重启 {max_attempts} 次，放弃重试",
                    flush=True,
                )
                await asyncio.Event().wait()
            write_attempts(attempts)
            print(
                f"[qq-llbot] Satori 账号持续缺失，重启进程重试（第 {attempts}/{max_attempts} 次）",
                flush=True,
            )
            os._exit(1)

        try:
            await run_task
        except Exception as exc:
            print(f"[qq-llbot] Satori 连接中断：{exc}", flush=True)

    await asyncio.gather(
        _run_bridge_with_retry(),
        event_loop(),
    )


if __name__ == "__main__":
    print(f"[qq-llbot] starting... scheduler={config.SCHEDULER_TARGET} satori={config.SATORI_HOST}:{config.SATORI_PORT}", flush=True)
    asyncio.run(main())
