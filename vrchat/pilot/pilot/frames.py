"""抓帧循环：单次捕获，多用途复用。

- 每一帧都进 vision（内部再降采样到 320×180）；
- 每 push_every_n 帧才编码并推给 vrchat-service（供 AI image-view）；
- 抓图放在独立线程，vision 永远取“最新一帧”，过期帧直接丢。
"""

from __future__ import annotations

import threading
import time
import urllib.request

import cv2
import numpy as np

from . import win32


class FrameSource:
    def __init__(self, cfg, *, pid: int | None = None,
                 allow_resize: bool | None = None,
                 auto_detect: bool = True,
                 pid_resolver=None,
                 name: str = "ai") -> None:
        self.cfg = cfg
        self.name = name
        self._lock = threading.Lock()
        self._latest_bgr: np.ndarray | None = None
        self._latest_jpeg: bytes | None = None
        self._latest_ts: float = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # 推送解耦：抓帧线程只登记待推帧，独立线程做缩放/JPEG/HTTP；慢时自动丢旧帧
        self._push_frame: np.ndarray | None = None
        self._push_event = threading.Event()
        self._push_thread: threading.Thread | None = None
        self.push_drops = 0
        self.push_ms = 0.0

        self.pid = int(cfg.capture.pid if pid is None else (pid or 0))
        # 主人那只绝不能改窗口尺寸（会动用户的窗口），所以允许按实例关掉
        self.allow_resize = (int(cfg.capture.resize_width or 0) > 0) if allow_resize is None else bool(allow_resize)
        self.auto_detect = bool(auto_detect)
        self.pid_resolver = pid_resolver
        # 只有 AI 那只的画面才推给渠道；主人的窗口不推（否则 AI 会看到主人的视角）
        self.push_enabled = bool(cfg.channel.push_enabled) and name == "ai"

        self.window: win32.WindowInfo | None = None
        self.last_error = ""
        self.capture_ms = 0.0
        self.frames = 0
        self.pushed = 0
        self.push_error = ""
        self._original_size: tuple[int, int] | None = None
        self.resized = False
        self._next_resolve_ts = 0.0

    # ── 生命周期 ─────────────────────────────────────────────

    def start(self) -> None:
        win32.ensure_dpi_aware()
        self._thread = threading.Thread(target=self._loop, name="capture", daemon=True)
        self._thread.start()
        if self.push_enabled:
            self._push_thread = threading.Thread(target=self._push_loop, name="push", daemon=True)
            self._push_thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._push_event.set()
        if self._thread:
            self._thread.join(timeout=2.0)
        if self._push_thread:
            self._push_thread.join(timeout=2.0)
            self._push_thread = None
        if self.resized and self._original_size and self.cfg.capture.resize_restore:
            win = self.window
            if win is not None:
                win32.resize_client(win.hwnd, *self._original_size)
                self.resized = False
                self._clear_resize_state()

    # ── 对外 ─────────────────────────────────────────────────

    def latest(self) -> tuple[np.ndarray | None, float]:
        with self._lock:
            return self._latest_bgr, self._latest_ts

    def latest_jpeg(self) -> bytes | None:
        with self._lock:
            return self._latest_jpeg

    def jpeg(self, quality: int = 75) -> bytes | None:
        """取一帧 JPEG：有缓存就用缓存，没有（比如不推帧的主人帧源）就现编码。"""
        with self._lock:
            cached = self._latest_jpeg
            frame = self._latest_bgr
        if cached:
            return cached
        if frame is None:
            return None
        ok, buf = cv2.imencode(".jpg", frame,
                               [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
        return buf.tobytes() if ok else None

    def status(self) -> dict:
        win = self.window
        return {
            "name": self.name,
            "pid": self.pid,
            "auto_detect": self.auto_detect,
            "allow_resize": self.allow_resize,
            "window": None if win is None else {
                "pid": win.pid, "width": win.width, "height": win.height, "title": win.title,
            },
            "frames": self.frames,
            "pushed": self.pushed,
            "capture_ms": round(self.capture_ms, 2),
            "push_ms": round(self.push_ms, 2),
            "push_drops": self.push_drops,
            "last_error": self.last_error,
            "push_error": self.push_error,
            "fps": self.cfg.capture.fps,
        }

    # ── 内部 ─────────────────────────────────────────────────

    def _save_resize_state(self, width: int, height: int) -> None:
        """记录原始尺寸：进程被强杀时，下次可用 --restore-window 还原。"""
        path = (self.cfg.capture.resize_state or "").strip()
        if not path:
            return
        try:
            import json
            from pathlib import Path

            Path(path).write_text(
                json.dumps({"pid": self.pid, "width": int(width), "height": int(height)}),
                encoding="utf-8",
            )
        except Exception:
            pass

    def _clear_resize_state(self) -> None:
        path = (self.cfg.capture.resize_state or "").strip()
        if not path:
            return
        try:
            from pathlib import Path

            Path(path).unlink(missing_ok=True)
        except Exception:
            pass

    def _resolve_window(self) -> bool:
        pid = self.pid
        if not pid and self.auto_detect:
            pid = win32.find_osc_owner_pid(self.cfg.osc.port)
            if pid:
                self.pid = pid
        # 注意：pid=0 时不能调 pick_window(0)，它的语义是"随便取第一个窗口"，
        # 那会让主人帧源抓到 AI 的窗口。没 pid 就是没绑定。
        window = win32.pick_window(self.pid) if self.pid else None
        # 主人那只的 pid 会随实例重启变化：找不到时用 resolver 重新认一次（限流，别每帧都查）
        if window is None and self.pid_resolver is not None:
            now = time.monotonic()
            if now >= self._next_resolve_ts:
                self._next_resolve_ts = now + 3.0
                fresh = int(self.pid_resolver() or 0)
                if fresh and fresh != self.pid:
                    self.pid = pid = fresh
                    window = win32.pick_window(pid)
        if window is None:
            self.last_error = (
                f"pid_not_found: {self.pid}" if self.pid
                else "no_vrchat_window（没有窗口，也没检测到 OSC 端口持有者）"
            )
            self.window = None
            return False
        self.window = window
        self.last_error = ""

        target_w = int(self.cfg.capture.resize_width or 0)
        target_h = int(self.cfg.capture.resize_height or 0)
        if self.allow_resize and target_w > 0 and target_h > 0 and not self.resized:
            if abs(window.width - target_w) > 32 or abs(window.height - target_h) > 32:
                self._original_size = (window.width, window.height)
                if win32.resize_client(window.hwnd, target_w, target_h):
                    self._save_resize_state(window.width, window.height)
                    import time as _t
                    _t.sleep(0.8)
                    renewed = win32.pick_window(self.pid)
                    if renewed is not None:
                        self.window = renewed
                    self.resized = True
        return True

    def _loop(self) -> None:
        interval = 1.0 / max(1.0, self.cfg.capture.fps)
        n = 0
        while not self._stop.is_set():
            t0 = time.perf_counter()

            current = win32.pick_window(self.pid) if self.pid else None
            if current is None:
                if not self._resolve_window():
                    time.sleep(1.0)
                    continue
                current = self.window
            elif (self.window is None
                  or current.width != self.window.width
                  or current.height != self.window.height
                  or current.hwnd != self.window.hwnd):
                # 窗口被 resize / 换了句柄：必须刷新，否则按旧尺寸抓会截错区域
                self.window = current

            win = self.window
            if win is None:
                time.sleep(1.0)
                continue
            raw = win32.capture_bgra(win.hwnd, win.width, win.height)
            if raw is None or win32.is_mostly_black(raw):
                self.last_error = "capture_failed_or_black"
                time.sleep(0.3)
                self._resolve_window()
                continue

            frame = np.frombuffer(raw, dtype=np.uint8).reshape(win.height, win.width, 4)
            bgr = frame[:, :, :3].copy()
            ts = time.time()

            with self._lock:
                self._latest_bgr = bgr
                self._latest_ts = ts
            self.frames += 1
            self.capture_ms = (time.perf_counter() - t0) * 1000
            self.last_error = ""

            n += 1
            if self.push_enabled and n % max(1, self.cfg.capture.push_every_n) == 0:
                # 只登记最新一帧，编码/HTTP 交给 push 线程（慢时丢过期帧）
                with self._lock:
                    if self._push_frame is not None:
                        self.push_drops += 1
                    self._push_frame = bgr
                self._push_event.set()

            elapsed = time.perf_counter() - t0
            if elapsed < interval:
                time.sleep(interval - elapsed)

    def _push_loop(self) -> None:
        """独立的推送线程：永远推最新登记的帧，旧的直接覆盖丢弃。"""
        while not self._stop.is_set():
            if not self._push_event.wait(timeout=0.5):
                continue
            self._push_event.clear()
            if self._stop.is_set():
                break
            with self._lock:
                frame = self._push_frame
                self._push_frame = None
            if frame is None:
                continue
            t0 = time.perf_counter()
            self._push(frame)
            self.push_ms = (time.perf_counter() - t0) * 1000.0

    def _push(self, bgr: np.ndarray) -> None:
        try:
            h, w = bgr.shape[:2]
            target_w = max(320, int(self.cfg.capture.push_width))
            if w > target_w:
                scale = target_w / w
                bgr = cv2.resize(bgr, (target_w, int(h * scale)), interpolation=cv2.INTER_AREA)
            ok, buf = cv2.imencode(
                ".jpg", bgr,
                [int(cv2.IMWRITE_JPEG_QUALITY), int(self.cfg.capture.push_quality)],
            )
            if not ok:
                self.push_error = "jpeg_encode_failed"
                return
            jpeg = buf.tobytes()
            with self._lock:
                self._latest_jpeg = jpeg

            req = urllib.request.Request(
                self.cfg.channel.base + "/shot",
                data=jpeg,
                headers={"Content-Type": "image/jpeg"},
                method="POST",
            )
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=3) as resp:
                resp.read()
            self.pushed += 1
            self.push_error = ""
        except Exception as exc:  # noqa: BLE001
            self.push_error = str(exc)
