"""与 task-scheduler-service 的 gRPC 客户端（同步版）。

为什么不用 grpc.aio：在部分内核上 aio 的完成队列轮询会撞到
`BlockingIOError: Resource temporarily unavailable`（asyncio 回调里抛出来，
噪音大且偶尔卡住）。这里用同步 stub + 线程，配合 ThreadingHTTPServer 的线程模型足够。
"""

from __future__ import annotations

import os
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Iterator

import grpc

_PROTO_DIR = Path(__file__).resolve().parents[1] / "app" / "generated"
if str(_PROTO_DIR) not in sys.path:
    sys.path.insert(0, str(_PROTO_DIR))

import task_scheduler_pb2  # noqa: E402
import task_scheduler_pb2_grpc  # noqa: E402

MAX_MSG_BYTES = 128 * 1024 * 1024
_OPTIONS = [
    ("grpc.max_send_message_length", MAX_MSG_BYTES),
    ("grpc.max_receive_message_length", MAX_MSG_BYTES),
]


class SchedulerClient:
    def __init__(self, target: str) -> None:
        self.target = target
        self._stub = None
        self._lock = threading.Lock()

    def _get_stub(self):
        with self._lock:
            if self._stub is None:
                chan = grpc.insecure_channel(self.target, options=_OPTIONS)
                self._stub = task_scheduler_pb2_grpc.TaskSchedulerStub(chan)
            return self._stub

    # ── 提交 ────────────────────────────────────────────────
    def create_task(
        self,
        user_id: str,
        content: str,
        channel: str = "vrchat",
        session_id: str = "",
        agent_id: str = "",
        client_message_id: str = "",
        images: list[str] | None = None,
        timeout: float = 10.0,
    ) -> dict:
        sid = session_id or f"{channel}_{user_id}"
        try:
            req = task_scheduler_pb2.CreateTaskRequest(
                user_id=user_id,
                session_id=sid,
                channel=channel,
                content=content,
                client_message_id=client_message_id,
                images=list(images or []),
                agent_id=agent_id,
                delivery_target=task_scheduler_pb2.DeliveryTarget(
                    channel=channel,
                    user_id=user_id,
                    conversation_id=sid,
                    reply_to=client_message_id,
                ),
            )
            resp = self._get_stub().CreateTask(req, timeout=timeout)
            return {
                "ok": bool(resp.ok),
                "task_id": resp.task_id,
                "status": resp.status,
                "waiting": int(resp.waiting),
                "error": resp.error,
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "task_id": "", "status": "error", "waiting": 0, "error": str(exc)}

    # ── 投递确认 ────────────────────────────────────────────
    def ack_event(self, subscriber_id: str, event_id: str, ok: bool = True, error: str = "") -> str:
        try:
            resp = self._get_stub().AckEvent(
                task_scheduler_pb2.AckEventRequest(
                    subscriber_id=subscriber_id, event_id=event_id, ok=ok, error=error,
                ),
                timeout=5,
            )
            return resp.disposition or ("acked" if resp.accepted else "unknown")
        except Exception as exc:  # noqa: BLE001
            print(f"[vrchat] ack failed event={event_id}: {exc}", flush=True)
            return "error"

    def flush_buffered(self, channel: str = "vrchat", user_id: str = "") -> int:
        try:
            resp = self._get_stub().FlushBuffered(
                task_scheduler_pb2.FlushBufferedRequest(user_id=user_id, channel=channel),
                timeout=5,
            )
            return int(resp.flushed or 0)
        except Exception:  # noqa: BLE001
            return 0

    # ── 订阅 ────────────────────────────────────────────────
    def subscribe_events(
        self, subscriber_id: str, channels: list[str], priority: int = 0,
        idle_reconnect: float | None = None,
    ) -> Iterator[object]:
        """阻塞式事件流；掉线或长时间无事件就重连（调度器 pod 重启后不会静默失效）。"""
        idle = float(idle_reconnect or os.getenv("SUBSCRIBE_IDLE_RECONNECT_SECONDS", "600"))
        while True:
            q: queue.Queue = queue.Queue()
            stop = threading.Event()
            call_box: dict = {}

            def reader() -> None:
                try:
                    req = task_scheduler_pb2.SubscribeEventsRequest(
                        subscriber_id=subscriber_id, channels=list(channels),
                        priority=int(priority or 0),
                    )
                    stream = self._get_stub().SubscribeEvents(req)
                    call_box["stream"] = stream
                    for event in stream:
                        q.put(event)
                except Exception as exc:  # noqa: BLE001
                    q.put(exc)
                finally:
                    stop.set()

            reader_thread = threading.Thread(target=reader, daemon=True, name="scheduler-stream")
            reader_thread.start()
            deadline = time.time() + idle
            while True:
                # 服务端订阅有 SUBSCRIBE_MAX_LIFETIME_SECONDS(300s) 上限，到点会主动结束流；
                # reader 线程结束后 stop 置位，这里最多 1 秒就能发现并立即重连，
                # 否则要空等到 idle(600s) 才有动作，中间 300 秒没有订阅者、事件全丢。
                if stop.is_set():
                    print("[vrchat] subscribe stream ended, reconnecting", flush=True)
                    time.sleep(1)
                    break
                try:
                    item = q.get(timeout=1.0)
                except queue.Empty:
                    if time.time() >= deadline:
                        print(f"[vrchat] subscribe idle > {idle:.0f}s, reconnecting", flush=True)
                        break
                    continue
                deadline = time.time() + idle
                if item is None:
                    continue
                if isinstance(item, Exception):
                    print(f"[vrchat] subscribe error: {item}", flush=True)
                    time.sleep(3)
                    break
                yield item

            # 关键：必须 cancel 掉旧的流再重连。
            # 只丢下 reader 线程不管的话，服务端 SubscribeEvents 的 handler 永远不会退出，
            # 每重连一次就漏一个服务端线程，最终把调度器 32 线程池耗光 →
            # 所有 RPC（含 CreateTask）都 DEADLINE_EXCEEDED。
            try:
                stream = call_box.get("stream")
                if stream is not None:
                    stream.cancel()
            except Exception:  # noqa: BLE001
                pass
            reader_thread.join(timeout=2.0)
            del stop
