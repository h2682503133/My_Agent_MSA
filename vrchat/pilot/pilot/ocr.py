"""Windows.Media.Ocr 封装（与 admin-panel 同一引擎，准确率一致）。

注意：WinRT 的 OCR 引擎绑定创建它的事件循环，**不能**每次 asyncio.run() 新建循环复用，
否则会静默返回 0 行。这里用一个常驻线程 + 常驻事件循环。
"""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass

import numpy as np

_lock = threading.Lock()
_loop: asyncio.AbstractEventLoop | None = None
_loop_thread: threading.Thread | None = None
_engines: dict[str, object] = {}


@dataclass
class OcrLine:
    text: str
    x: int
    y: int
    width: int
    height: int

    @property
    def bottom(self) -> int:
        return self.y + self.height


def _ensure_loop() -> asyncio.AbstractEventLoop:
    global _loop, _loop_thread
    with _lock:
        if _loop is not None and _loop.is_running():
            return _loop
        loop = asyncio.new_event_loop()

        def _runner() -> None:
            asyncio.set_event_loop(loop)
            loop.run_forever()

        t = threading.Thread(target=_runner, name="ocr-loop", daemon=True)
        t.start()
        _loop, _loop_thread = loop, t
        return loop


def _get_engine(tag: str):
    key = tag
    if key in _engines:
        return _engines[key]
    from winsdk.windows.globalization import Language
    from winsdk.windows.media.ocr import OcrEngine

    engine = OcrEngine.try_create_from_language(Language(tag))
    _engines[key] = engine
    return engine


def _to_software_bitmap(bgr: np.ndarray):
    from winsdk.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
    from winsdk.windows.security.cryptography import CryptographicBuffer

    bgra = np.dstack([bgr, np.full(bgr.shape[:2], 255, np.uint8)]).copy()
    height, width = bgra.shape[:2]
    buf = CryptographicBuffer.create_from_byte_array(bgra.tobytes())
    return SoftwareBitmap.create_copy_from_buffer(
        buf, BitmapPixelFormat.BGRA8, width, height, BitmapAlphaMode.PREMULTIPLIED,
    )


async def _recognize(bgr: np.ndarray, tag: str) -> list[OcrLine]:
    engine = _get_engine(tag)
    if engine is None:
        return []
    bitmap = _to_software_bitmap(bgr)
    result = await engine.recognize_async(bitmap)
    lines: list[OcrLine] = []
    for line in result.lines:
        xs, ys, x2, y2 = [], [], [], []
        for word in line.words:
            rect = word.bounding_rect
            xs.append(rect.x)
            ys.append(rect.y)
            x2.append(rect.x + rect.width)
            y2.append(rect.y + rect.height)
        if not xs:
            continue
        lines.append(OcrLine(
            text=line.text,
            x=int(min(xs)),
            y=int(min(ys)),
            width=int(max(x2) - min(xs)),
            height=int(max(y2) - min(ys)),
        ))
    return lines


def recognize(bgr: np.ndarray, tag: str = "zh-Hans-CN", timeout: float = 10.0) -> list[OcrLine]:
    """同步接口：在常驻循环里跑一次 OCR。"""
    loop = _ensure_loop()
    future = asyncio.run_coroutine_threadsafe(_recognize(bgr, tag), loop)
    return future.result(timeout=timeout)


def upscale(bgr: np.ndarray, scale: float) -> np.ndarray:
    if scale <= 1.0:
        return bgr
    import cv2

    h, w = bgr.shape[:2]
    return cv2.resize(bgr, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_CUBIC)
