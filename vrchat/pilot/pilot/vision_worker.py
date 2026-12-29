"""后台视觉循环：抓帧线程只管抓帧，视觉按自己的频率取「最新一帧」算。

P5 解耦：
- main 不再等到 HTTP /vision 才跑 cv2；
- 每帧只处理一次（帧时间戳相同直接跳过），HTTP 来的慢请求不会积压旧帧；
- 结果缓存在 worker.latest()，/vision 直接读缓存；/vision/step 才强制重算。
"""

from __future__ import annotations

import threading
import time


class VisionWorker:
    def __init__(self, frames, aggregator, *, fps: float = 15.0, on_log=None) -> None:
        self.frames = frames
        self.aggregator = aggregator
        self.fps = max(1.0, float(fps or 15.0))
        self._log = on_log
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.last_frame_ts = 0.0
        self.last_run_ts = 0.0
        self.frames_seen = 0
        self.skipped = 0
        self.errors = 0
        self.last_error = ""
        self.last_ms = 0.0

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="vision", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None

    def latest(self) -> dict:
        with self._lock:
            return self.aggregator.perception.as_dict()

    def status(self) -> dict:
        with self._lock:
            return {
                "running": bool(self._thread and self._thread.is_alive()),
                "fps": self.fps,
                "frames_seen": self.frames_seen,
                "skipped": self.skipped,
                "errors": self.errors,
                "last_error": self.last_error,
                "last_ms": round(self.last_ms, 2),
                "last_frame_ts": self.last_frame_ts,
                "timings": dict(self.aggregator.timings),
                "provider_errors": dict(self.aggregator.errors),
            }

    def step(self, force: bool = False) -> dict | None:
        """取最新帧跑一次。force=False 且帧没更新时跳过（返回缓存）。"""
        frame, ts = self.frames.latest()
        if frame is None:
            with self._lock:
                self.last_error = "no_frame"
            return None
        with self._lock:
            if not force and ts and ts == self.last_frame_ts:
                self.skipped += 1
                return self.aggregator.perception.as_dict()
            t0 = time.perf_counter()
            try:
                perception = self.aggregator.step(frame)
                self.last_ms = (time.perf_counter() - t0) * 1000.0
                self.frames_seen += 1
                self.last_frame_ts = ts
                self.last_run_ts = time.time()
                self.last_error = ""
                return perception.as_dict()
            except Exception as exc:  # noqa: BLE001
                self.errors += 1
                self.last_error = f"{type(exc).__name__}: {exc}"
                return None

    def _loop(self) -> None:
        interval = 1.0 / self.fps
        while not self._stop.is_set():
            t0 = time.perf_counter()
            self.step(force=False)
            elapsed = time.perf_counter() - t0
            if elapsed < interval:
                self._stop.wait(interval - elapsed)
