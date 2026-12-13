"""从集群 `vrchat-service` 拉取 AI 回复，剥掉帧块后喂给 chatbox（pull 侧）。

**为什么是 pull**
pilot 在 Windows 宿主、集群在 pod：宿主 → 集群是**出站**方向，天然可达；
反向（集群 POST 到宿主 `:5401`）需要额外的 NodePort + socat 发布端口，目前没有。

**服务端契约**（`services/vrchat-service`，2026-12 与集群侧核对过）

    GET {base}/replies?after=<seq>
    → {"replies": [{
          "seq": 1797101234567,        int，毫秒时间戳，单调递增，服务重启不归零
          "event_id": "...",           调度器事件 id，可能为空
          "type": "assistant_message", 另一个取值是 "task_waiting_user"
          "text": "原始正文（含 ⟦vrc:…⟧，未剥离）",
          "images": [], "session_id": "...", "at": 1797101234.567
       }, ...]}

三条必须遵守的细节：
1. **一定要带 `?after=`**：不带游标是「取走即消费」模式，会推进服务端游标并删除条目，
   和别的消费者抢数据；带 `after` 是只读查询。
2. 服务端是 `deque(maxlen=200)`，**取走即删、无时间窗、无分页**——
   所以轮询间隔必须短于「200 条回复的生成时间」，否则会丢。
3. `text` 是**原始正文，帧块没剥**（服务侧是发 chatbox 前才剥）。pilot 必须自己剥，
   否则用户会在聊天框里看到 `⟦vrc:慢慢坐起来|1.8⟧`。

游标是**持久化**的（写 `cursor_path`）：因为 `after` 查询不消费，重启后若从 0 开始
会把服务端残留的 200 条全部重播一遍。
"""

from __future__ import annotations

import json
import threading
import time
import urllib.request
from pathlib import Path

from . import blocks

# 默认只把真正的助手回复送进 chatbox
DEFAULT_TYPES = ("assistant_message",)

# 事件 id 去重窗口（服务端 seq 正常时用不到，作为兜底）
_EVENT_MEMORY = 200


def _as_int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def normalize(raw) -> list[dict]:
    """把 /replies 的返回统一成条目列表（兼容裸 list 与单个对象）。"""
    if isinstance(raw, dict):
        for key in ("replies", "items", "messages", "data", "list"):
            value = raw.get(key)
            if isinstance(value, list):
                return [it for it in value if isinstance(it, dict) or isinstance(it, str)]
        if extract_text(raw):
            return [raw]
        return []
    if isinstance(raw, list):
        return [it for it in raw if isinstance(it, dict) or isinstance(it, str)]
    return []


def extract_text(item) -> str:
    if isinstance(item, str):
        return item
    for key in ("text", "content", "message", "reply", "assistant_message", "body"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def extract_seq(item) -> int | None:
    if not isinstance(item, dict):
        return None
    for key in ("seq", "sequence", "cursor"):
        seq = _as_int(item.get(key))
        if seq is not None:
            return seq
    # 兜底：at 是 float 秒
    at = item.get("at")
    if isinstance(at, (int, float)):
        return int(float(at) * 1000)
    return None


def extract_type(item) -> str:
    if not isinstance(item, dict):
        return ""
    for key in ("type", "kind", "event"):
        value = item.get(key)
        if isinstance(value, str):
            return value
    return ""


def extract_event_id(item) -> str:
    if not isinstance(item, dict):
        return ""
    for key in ("event_id", "id", "message_id"):
        value = item.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def http_get_json(url: str, timeout: float = 3.0):
    """GET 一个 JSON（绕过系统代理：localhost 不该走代理）。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=timeout) as resp:
        return json.load(resp)


class RepliesPuller:
    """轮询 /replies → 剥帧块 → 台词进 chatbox。"""

    def __init__(self, *, base: str, sink, path: str = "/replies",
                 interval: float = 2.0,
                 types=DEFAULT_TYPES,
                 strip_blocks: bool = True,
                 send_backlog: bool = False,
                 cursor_path: str = "",
                 timeout: float = 3.0,
                 max_batch: int = 50,
                 on_segments=None,
                 fetcher=None,
                 log=None) -> None:
        self.base = base.rstrip("/")
        self.path = path if path.startswith("/") else "/" + path
        self.sink = sink
        self.interval = max(0.2, float(interval))
        self.types = tuple(types or DEFAULT_TYPES)
        self.strip_blocks = bool(strip_blocks)
        self.send_backlog = bool(send_backlog)
        self.timeout = float(timeout)
        self.max_batch = max(1, int(max_batch))
        self._fetcher = fetcher or http_get_json
        self._log = log
        self._on_segments = on_segments

        self.cursor = 0
        self.cursor_path = str(cursor_path or "")
        self._seeded = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._event_ids: list[str] = []

        self.polls = 0
        self.forwarded = 0
        self.skipped_type = 0
        self.skipped_empty = 0
        self.errors = 0
        self.last_error = ""
        self.last_poll = 0.0
        self.last_segments: list[str] = []

        if self.cursor_path:
            self._load_cursor()

    # ── 生命周期 ─────────────────────────────────────────────

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="replies-puller", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None

    # ── 对外 ─────────────────────────────────────────────────

    def poll_once(self) -> int:
        """拉一轮，返回本轮转发的条数。异常上抛，由调用方记录。"""
        raw = self._fetcher(self._url(), self.timeout)
        items = normalize(raw)
        items.sort(key=lambda it: (extract_seq(it) is None, extract_seq(it) or 0))

        first = not self._seeded
        forwarded = 0
        moved = False
        for item in items[: self.max_batch * 4]:
            seq = extract_seq(item)
            if seq is not None and seq <= self.cursor:
                continue
            if seq is not None:
                self.cursor = seq
                moved = True

            if first and not self.send_backlog:
                # 首次启动只登记游标，不把历史回复刷进聊天框
                continue

            event_id = extract_event_id(item)
            if event_id:
                if event_id in self._event_ids:
                    continue
                self._event_ids.append(event_id)
                if len(self._event_ids) > _EVENT_MEMORY:
                    del self._event_ids[: len(self._event_ids) - _EVENT_MEMORY]

            etype = extract_type(item)
            if etype and etype not in self.types:
                self.skipped_type += 1
                continue

            text = extract_text(item)
            if not text.strip():
                self.skipped_empty += 1
                continue

            if forwarded >= self.max_batch:
                self.last_error = "batch_limit_reached"
                break
            if self._handle(text):
                forwarded += 1

        self._seeded = True
        # 游标只要推进就落盘：after 查询不消费，重启后从旧游标会重播
        if self.cursor_path and (moved or first):
            self._save_cursor()
        return forwarded

    def status(self) -> dict:
        return {
            "base": self.base,
            "url": self._url(),
            "running": bool(self._thread and self._thread.is_alive()),
            "cursor": self.cursor,
            "seeded": self._seeded,
            "cursor_path": self.cursor_path,
            "interval": self.interval,
            "types": list(self.types),
            "polls": self.polls,
            "forwarded": self.forwarded,
            "skipped_type": self.skipped_type,
            "skipped_empty": self.skipped_empty,
            "errors": self.errors,
            "last_error": self.last_error,
            "last_poll": round(self.last_poll, 3) if self.last_poll else 0,
            "last_segments": self.last_segments,
        }

    # ── 内部 ─────────────────────────────────────────────────

    def _url(self) -> str:
        return f"{self.base}{self.path}?after={int(self.cursor)}"

    def _handle(self, text: str) -> bool:
        segments = []
        speech = text
        if self.strip_blocks:
            segments, speech = blocks.parse_reply(text)
        if segments:
            self.last_segments = [s.describe() for s in segments]
            if self._on_segments is not None:
                try:
                    queued = self._on_segments(segments)
                    if self._log:
                        self._log(f"[vrc] 动作段 {len(segments)} 个，入队 {queued} 个")
                except Exception as exc:  # noqa: BLE001 —— 动作失败不该影响台词上屏
                    if self._log:
                        self._log(f"[vrc] 动作入队失败：{exc}")
            elif self._log:
                self._log(f"[vrc] 动作段 {len(segments)} 个（没有执行器，只记录）: "
                          + " / ".join(self.last_segments))

        if not speech.strip():
            self.skipped_empty += 1
            return False

        result = self.sink.send(speech, source="replies")
        if result.get("ok"):
            self.forwarded += 1
            if self._log:
                self._log(f"[vrc] chatbox ← {len(result.get('chunks') or [])} 条 / "
                          f"{len(speech)} 字")
            return True
        self.last_error = result.get("error") or "enqueue_failed"
        return False

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
                self.polls += 1
                self.last_poll = time.time()
                if self.last_error == "batch_limit_reached":
                    pass            # 保留提示，下轮清
                else:
                    self.last_error = ""
            except Exception as exc:  # noqa: BLE001
                self.errors += 1
                self.last_error = f"{type(exc).__name__}: {exc}"
            self._stop.wait(self.interval)

    # ── 游标持久化 ───────────────────────────────────────────

    def _load_cursor(self) -> None:
        try:
            raw = json.loads(Path(self.cursor_path).read_text(encoding="utf-8"))
            cursor = _as_int(raw.get("cursor"))
            if cursor:
                self.cursor = cursor
                self._seeded = True
        except FileNotFoundError:
            pass
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"cursor_load_failed: {exc}"

    def _save_cursor(self) -> None:
        try:
            path = Path(self.cursor_path)
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(json.dumps({"cursor": int(self.cursor)}), encoding="utf-8")
            tmp.replace(path)
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"cursor_save_failed: {exc}"
