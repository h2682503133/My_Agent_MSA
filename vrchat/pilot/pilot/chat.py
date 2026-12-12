"""聊天输入框读取（从 admin-panel 的 C# 实现移植）。

思路与面板一致：
  只截窗口底部 45% → OCR 找「聊天内容」标题 → 在标题与右下角计数器之间取文字带
  → 放大 3× 分别用中文/英文引擎识别 → 按计数器长度挑最像的一版。
"""

from __future__ import annotations

import re

import cv2
import numpy as np

from . import ocr

HEADER = re.compile(r"聊天内容|(^|\s)Chat(\s|$)", re.IGNORECASE)
COUNTER = re.compile(r"(\d+)\s*/\s*(\d+)")
MAX_CHARS = 140


def _strip_spaces(text: str) -> str:
    # VRChat 中文在 OCR 里常带空格（"聊 天 内 容"），比较前先去掉
    return re.sub(r"\s+", "", text)


def _is_header_text(text: str) -> bool:
    return bool(HEADER.search(text)) or "聊天内容" in _strip_spaces(text)


def _parse_counter(text: str) -> int:
    """解析 "x / y" 计数器。

    OCR 常见误差：数字被空格拆开（"1 0 / 144"）、尾部多出光标符号（"144 0"）。
    这里先去掉空格，再用限长匹配，取第一个合理数字。
    """
    compact = _strip_spaces(text)
    m = re.search(r"(\d{1,3})/(\d{1,3})", compact)
    if m:
        return int(m.group(1))
    m = COUNTER.search(text)
    return int(m.group(1)) if m else -1


def _pick_best(drafts: list[str], expected: int) -> str:
    candidates = [d for d in drafts if d]
    if not candidates:
        return ""
    if expected > 0:
        return min(candidates, key=lambda d: abs(len(_strip_spaces(d)) - expected))
    return max(candidates, key=len)


def read_chat(frame_bgr: np.ndarray) -> dict:
    """返回 {found, text, expected, error, lines}。"""
    height = frame_bgr.shape[0]
    bottom_part = frame_bgr[int(height * 0.55):, :]

    lines = ocr.recognize(bottom_part, "zh-Hans-CN")
    if not lines:
        return {"found": False, "text": "", "expected": -1,
                "error": "no_text_found", "lines": []}

    header = next((l for l in lines if _is_header_text(l.text)), None)
    if header is None:
        return {"found": False, "text": "", "expected": -1,
                "error": "chat_box_closed", "lines": [l.text for l in lines]}

    below = [l for l in lines if l.y >= header.bottom]
    counter = next((l for l in below if COUNTER.search(l.text) or "/" in l.text), None)
    band_bottom = counter.y if counter else bottom_part.shape[0]
    band_top = min(bottom_part.shape[0], header.bottom + 2)

    if band_bottom - band_top < 15:
        return {"found": False, "text": "", "expected": -1,
                "error": "input_area_clipped", "lines": [l.text for l in lines]}

    band = bottom_part[band_top:band_bottom - 2, : int(bottom_part.shape[1] * 0.8)]
    if band.size == 0:
        return {"found": False, "text": "", "expected": -1,
                "error": "input_area_clipped", "lines": [l.text for l in lines]}

    expected = _parse_counter(counter.text) if counter else -1
    scaled = cv2.resize(band, (band.shape[1] * 3, band.shape[0] * 3),
                        interpolation=cv2.INTER_CUBIC)

    drafts: list[str] = []
    for tag in ("zh-Hans-CN", "en-US"):
        parts = [l.text for l in ocr.recognize(scaled, tag)]
        drafts.append("".join(parts).strip())

    text = _pick_best(drafts, expected)
    if _is_header_text(text):
        text = ""
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS]

    return {
        "found": True,
        "text": text,
        "expected": expected,
        "error": "",
        "lines": [l.text for l in lines],
    }
