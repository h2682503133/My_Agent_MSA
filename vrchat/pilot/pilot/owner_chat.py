"""主人输入框读取（OCR）→ 提交给 AI 渠道。

**为什么是另一只实例**
按 `docs/VRChat渠道设计.md` §3.1 / §7.2 的分工，截图和文字识别**不覆盖**：

```
截图 / 视觉 / 推帧  →  AI 那只实例（持有 OSC 9000，由 --osc 之外的默认端口占住）
文字识别（OCR）     →  主人那只实例（没有 OSC，用键鼠手动操作）
```

主人实例**没有 OSC**，所以不能按端口反查（`find_osc_owner_pid` 拿不到它），
只能用 `win32.resolve_owner_pid()` 的**排除法**：所有 VRChat 窗口的 pid − AI pid。

**触发规则**（主人在 `Y` 输入框里打字）
输入框里的字会一个字一个字出现，直接提交会把半句话发出去，所以：

```
文字变化              → 重新计时（settling）
文字不再变 ≥3 秒 且长度够 → 视为"说完了" → POST /submit
文本在已投递历史里       → 跳过（同一句话不会投第二次，清空重打也不会）
```

去重是**历史式**的（最近 N 条，见 `dedupe_history`），不是"和上一次比"：
输入框在提交后文字不会消失，靠"和上一次比"挡不住 OCR 偶发丢帧导致的重复投递。
"""

from __future__ import annotations

import json
import threading
import time
import urllib.request

from . import chat as chat_mod

DEFAULT_INTERVAL = 1.5
DEFAULT_STABLE_SECONDS = 3.0

# 输入框里闪烁的光标会被 OCR 认成这些字符，导致文字"每帧都在变"
_CURSOR_CHARS = "丨|¦│┃"

# 全角/半角标点统一：OCR 会把「？」认成「?」，不该因此重新计时或重复投递
_PUNCT_MAP = str.maketrans({
    "？": "?", "！": "!", "，": ",", "。": ".", "：": ":",
    "；": ";", "（": "(", "）": ")", "、": ",", "～": "~",
    "「": '"', "」": '"', "『": '"', "』": '"',
})


def _strip_cursor(text: str) -> str:
    """只去掉首尾的光标残影，保留正文里的标点与空格（提交给 AI 用）。"""
    return (text or "").strip().strip(_CURSOR_CHARS).strip()


def _normalize(text: str) -> str:
    """比较用的规范形态：去空白、去光标残影、全角标点统一。

    **不做模糊匹配**：早期版本允许"等长只差一个字"当抖动，结果把
    「句子一」和「句子二」判成同一句（自测抓到的）。中文一个字就是一个词，
    差一个字必须算真变化。
    """
    flat = "".join((text or "").split())
    flat = flat.strip(_CURSOR_CHARS)
    return flat.translate(_PUNCT_MAP)


def _post_json(url: str, payload: dict, timeout: float = 8.0) -> dict:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    with opener.open(req, timeout=timeout) as resp:
        return json.load(resp)


class OwnerChatPoller:
    """轮询主人窗口的输入框，稳定后提交给 `/submit`。"""

    def __init__(self, *, frames, base: str, submit_path: str = "/submit",
                 interval: float = DEFAULT_INTERVAL,
                 stable_seconds: float = DEFAULT_STABLE_SECONDS,
                 min_chars: int = 2,
                 submit_enabled: bool = True,
                 timeout: float = 8.0,
                 dedupe_history: int = 5,
                 bind_reason: str = "",
                 reader=None,
                 submitter=None,
                 log=None) -> None:
        self.frames = frames
        self.bind_reason = bind_reason
        self.base = base.rstrip("/")
        self.submit_path = submit_path if submit_path.startswith("/") else "/" + submit_path
        self.interval = max(0.3, float(interval))
        self.stable_seconds = max(0.0, float(stable_seconds))
        self.min_chars = max(1, int(min_chars))
        self.dedupe_history = max(1, int(dedupe_history))
        self.submit_enabled = bool(submit_enabled)
        self.timeout = float(timeout)
        self._reader = reader or self._read_frame
        self._submitter = submitter or self._submit_http
        self._log = log

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        self._last_key = ""        # 比较用的规范形态
        self._last_raw = ""        # 实际提交的原文
        self._stable_since = 0.0
        self._submitted: list[tuple[str, str]] = []   # (key, raw) 已投递历史
        self._had_text = False

        self.polls = 0
        self.submitted = 0
        self.errors = 0
        self.last_read = ""
        self.last_reason = ""
        self.last_error = ""
        self.last_submit_result: dict = {}

    # ── 生命周期 ─────────────────────────────────────────────

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="owner-chat", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None

    # ── 对外 ─────────────────────────────────────────────────

    def status(self) -> dict:
        win = getattr(self.frames, "window", None)
        pid = getattr(self.frames, "pid", 0)
        reason = self.bind_reason
        if pid and not reason.startswith(("exclude_ai", "explicit")):
            # 启动时没认出来、后来重试接上的：如实说明，别让旧原因误导
            reason = f"{reason} → 后绑定成功"
        return {
            "enabled": True,
            "running": bool(self._thread and self._thread.is_alive()),
            "pid": pid,
            "bind_reason": reason,
            "window": None if win is None else {
                "width": win.width, "height": win.height, "title": win.title,
            },
            "capture_error": getattr(self.frames, "last_error", ""),
            "interval": self.interval,
            "stable_seconds": self.stable_seconds,
            "min_chars": self.min_chars,
            "dedupe_history": self.dedupe_history,
            "submit_enabled": self.submit_enabled,
            "polls": self.polls,
            "submitted": self.submitted,
            "errors": self.errors,
            "last_read": self.last_read,
            "last_submitted": self._submitted[-1][1] if self._submitted else "",
            "submitted_recent": [raw for _key, raw in self._submitted[-5:]],
            "last_reason": self.last_reason,
            "last_error": self.last_error,
            "last_submit_result": self.last_submit_result,
        }

    def poll_once(self) -> dict:
        """跑一轮：读 → 判稳 → 提交。返回本轮判定结果。"""
        self.polls += 1
        try:
            result = self._reader()
        except Exception as exc:  # noqa: BLE001
            return self._done("read_failed", error=f"{type(exc).__name__}: {exc}")

        text = (result.get("text") or "").strip()
        self.last_read = text
        now = time.monotonic()

        if not text:
            self._had_text = False
            self._last_key = ""
            self._last_raw = ""
            self._stable_since = 0.0
            return self._done(result.get("error") or "empty", text="")

        self._had_text = True
        key = _normalize(text)
        if not key:
            return self._done("empty", text="")
        if key != self._last_key:
            self._last_key = key
            self._last_raw = _strip_cursor(text)
            self._stable_since = now
            return self._done("settling", text=self._last_raw)
        # 文字没有实质变化：沿用原文提交（光标残影已被归一化剥掉）
        text = self._last_raw

        if len(text) < self.min_chars:
            return self._done("too_short", text=text)

        waited = now - self._stable_since
        if waited < self.stable_seconds:
            return self._done("waiting_stable", text=text, extra={"waited": round(waited, 2)})

        if self._is_duplicate(key):
            return self._done("duplicate", text=text)

        if not self.submit_enabled:
            return self._done("submit_disabled", text=text)

        try:
            payload = self._submitter(text)
        except Exception as exc:  # noqa: BLE001
            return self._done("submit_failed", text=text, error=f"{type(exc).__name__}: {exc}")

        self.last_submit_result = payload if isinstance(payload, dict) else {}
        if self.last_submit_result.get("ok"):
            self._remember(key, text)
            self.submitted += 1
            if self._log:
                self._log(f"[owner] 提交给 AI：{text[:40]}")
            return self._done("submitted", text=text, extra={"task_id": self.last_submit_result.get("task_id", "")})

        return self._done("submit_rejected", text=text,
                          error=str(self.last_submit_result.get("error") or "unknown"))

    # ── 内部 ─────────────────────────────────────────────────

    def _remember(self, key: str, raw: str) -> None:
        self._submitted.append((key, raw))
        if len(self._submitted) > self.dedupe_history:
            del self._submitted[: len(self._submitted) - self.dedupe_history]

    def _is_duplicate(self, key: str) -> bool:
        """已投递过的内容不再投（按规范形态精确比对）。"""
        return any(key == prev for prev, _raw in self._submitted)

    def _done(self, reason: str, *, text: str = "", error: str = "", extra: dict | None = None) -> dict:
        self.last_reason = reason
        if error:
            self.errors += 1
            self.last_error = error
        out = {"ok": not error, "reason": reason, "text": text,
               "submitted": reason == "submitted"}
        if error:
            out["error"] = error
        if extra:
            out.update(extra)
        return out

    def _read_frame(self) -> dict:
        frame, _ts = self.frames.latest()
        if frame is None:
            return {"found": False, "text": "", "error": "no_frame"}
        return chat_mod.read_chat(frame)

    def _submit_http(self, text: str) -> dict:
        return _post_json(f"{self.base}{self.submit_path}", {"text": text}, self.timeout)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception as exc:  # noqa: BLE001
                self.errors += 1
                self.last_error = f"{type(exc).__name__}: {exc}"
            self._stop.wait(self.interval)
