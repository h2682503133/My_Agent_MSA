"""VRChat 渠道适配：把 Windows 侧提交的消息送进 orchestrator，并把回复排进队列。

设计：
- `POST /submit` 由 admin-panel 调用（HTTP），这里转成 scheduler 的 CreateTask；
- 后台线程订阅 `vrchat` 渠道事件，把 assistant 消息放进内存队列；
- admin-panel 用 `GET /replies?after=<seq>` 拉取并送进 VRChat（chatbox + 动作）。

会话 key 与 QQ 共用还是独立，由调用方传 session_id 决定（admin-panel 里可配）。
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from collections import deque

from app import config

_seq = 0
_owned: set[str] = set()   # 本服务提交过的会话
_seen: set[str] = set()    # 已入队的事件 id（去重）
_consumed = 0              # 已被客户端取走的 seq（取走即消费，重启不重放）
_lock = threading.RLock()
_replies: deque[dict] = deque(maxlen=200)

_started = False
_start_lock = threading.RLock()


def _next_seq() -> int:
    """按毫秒时间戳递增：服务重启后 seq 不会归零，客户端的 after 游标继续有效。"""
    global _seq
    with _lock:
        now = int(time.time() * 1000)
        _seq = now if now > _seq else _seq + 1
        return _seq


def resolve_session_id(mode: str, user_id: str, suffix: str = "") -> str:
    """按配置决定会话 key。

    shared      → qq_<user_id>      （和 QQ 私聊共用同一份上下文）
    independent → vrchat_<suffix>   （独立会话，suffix 默认用 user_id）
    """
    mode = (mode or config.SESSION_MODE or "independent").strip().lower()
    uid = (user_id or config.DEFAULT_USER_ID or "").strip()
    if mode == "shared":
        return f"qq_{uid}" if uid else ""
    tail = (suffix or uid or "default").strip()
    return f"vrchat_{tail}"


def default_identity() -> dict:
    return {
        "channel": config.CHANNEL,
        "session_mode": config.SESSION_MODE,
        "user_id": config.DEFAULT_USER_ID,
        "agent_id": config.AGENT_ID,
        "session_id": resolve_session_id(config.SESSION_MODE, config.DEFAULT_USER_ID),
        "scheduler_target": config.SCHEDULER_TARGET,
    }


def submit(text: str, *, session_mode: str = "", user_id: str = "", agent_id: str = "",
           session_id: str = "", images: list[str] | None = None,
           client_message_id: str = "", scheduler_target: str = "") -> dict:
    """提交一条用户消息（同步 gRPC，调用方在自己的线程里等）。"""
    target = (scheduler_target or config.SCHEDULER_TARGET).strip()
    if not target:
        return {"ok": False, "error": "scheduler_target_not_configured"}
    try:
        from app import scheduler_client
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"scheduler_client_unavailable: {exc}"}

    uid = (user_id or config.DEFAULT_USER_ID).strip()
    sid = session_id.strip() or resolve_session_id(session_mode or config.SESSION_MODE, uid)
    aid = (agent_id or config.AGENT_ID).strip()

    client = scheduler_client.SchedulerClient(target)
    result = client.create_task(
        user_id=uid,
        content=text,
        channel=config.CHANNEL,
        session_id=sid,
        agent_id=aid,
        client_message_id=client_message_id or f"vrc-{int(time.time() * 1000)}",
        images=images,
    )
    with _lock:
        _owned.add(sid)
    result.update({"session_id": sid, "user_id": uid, "agent_id": aid})
    return result


def _session_accepted(session_id: str) -> bool:
    """只接受**本服务提交过**的会话事件。

    调度器在其它渠道投递失败时会跨渠道转投（把 QQ 的事件也送到 vrchat 订阅者），
    光看 channel 字段挡不住，所以以“我们提交时用过的 session”为准：
      - independent：vrchat_*  —— 提交时自动登记
      - shared     ：qq_<QQ号>  —— 提交时自动登记（和 QQ 共用同一个会话）
    未登记的会话一律丢弃。
    """
    sid = str(session_id or "")
    if not sid:
        return False
    with _lock:
        if sid in _owned:
            return True
    # 服务刚重启、还没提交过任何消息时，放行本渠道前缀，避免启动瞬间丢回复
    return sid.startswith("vrchat_")


def _push(event) -> None:
    text = getattr(event, "text", "") or ""
    # 调度器给 assistant_message 加了 <agent_id>: 前缀（非 direct_send 时）；
    # VRChat chatbox 不需要这个前缀，按配置的 agent_id 去掉。
    _agent = (config.AGENT_ID or "").strip()
    if _agent and text.startswith(_agent + ":"):
        text = text[len(_agent) + 1:].lstrip()
    event_type = getattr(event, "type", "") or getattr(event, "event_type", "") or ""
    if not text:
        return
    if event_type not in ("assistant_message", "task_waiting_user"):
        return
    event_id = str(getattr(event, "event_id", "") or "")
    if event_id:
        with _lock:
            if event_id in _seen:
                return          # 调度器重投导致的重复事件
            _seen.add(event_id)
            if len(_seen) > 500:
                _seen.pop()
    with _lock:
        _replies.append({
            "seq": _next_seq(),
            "event_id": getattr(event, "event_id", ""),
            "type": event_type,
            "text": text,
            "images": list(getattr(event, "images", []) or []),
            "session_id": getattr(event, "session_id", "") or "",
            "at": time.time(),
        })


def _run_subscriber() -> None:
    try:
        from app import scheduler_client
    except Exception as exc:  # noqa: BLE001
        print(f"[vrchat] subscriber disabled (no grpc): {exc}", flush=True)
        return

    client = scheduler_client.SchedulerClient(config.SCHEDULER_TARGET)
    while True:
        try:
            for event in client.subscribe_events(
                subscriber_id=config.SUBSCRIBER_ID,
                channels=[config.CHANNEL],
                priority=int(config.SUBSCRIBER_PRIORITY),
            ):
                _push(event)
                event_id = getattr(event, "event_id", "") or ""
                if event_id:
                    client.ack_event(config.SUBSCRIBER_ID, event_id, ok=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[vrchat] subscriber loop error: {exc}", flush=True)
        time.sleep(3)


def start_subscriber() -> None:
    """启动事件订阅（幂等）。没有 grpc 或没配 target 时安静跳过。"""
    global _started
    if not config.SCHEDULER_TARGET:
        print("[vrchat] no scheduler target, subscriber skipped", flush=True)
        return
    with _start_lock:
        if _started:
            return
        _started = True
    threading.Thread(target=_run_subscriber, daemon=True, name="vrchat-subscriber").start()


def drain_replies(after: int | None = None) -> list[dict]:
    """取回复。

    after=None（默认）→ 取走即消费：返回未消费的条目并推进服务端游标，
                        客户端重启/重连都不会重放已播过的内容；
    after=N          → 兼容旧行为（按客户端游标取，不推进服务端游标），
                        仅用于调试。
    """
    global _consumed
    with _lock:
        if after is not None:
            return [r for r in _replies if r["seq"] > int(after or 0)]
        items = [r for r in _replies if r["seq"] > _consumed]
        if items:
            _consumed = items[-1]["seq"]
            # 直接移出队列：即使服务重启，也不会把这些已经播过的再放一遍
            taken = {r["seq"] for r in items}
            kept = [r for r in _replies if r["seq"] not in taken]
            _replies.clear()
            _replies.extend(kept)
        return items
