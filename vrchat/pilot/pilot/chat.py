"""聊天输入框读取（从 admin-panel 的 C# 实现移植）。

布局（VRChat 桌面端，按 `Y` 打开，实际截图确认）：

    ┌──────────────────────────────┐
    │            聊天内容           │  ← 标题（居中，小号白字）
    │ ┌──────────────────────────┐ │
    │ │ 看得见吗?                 │ │  ← 输入区（青色边框）
    │ │                   5 / 144 │ │  ← 计数器（右下）
    │ └──────────────────────────┘ │  ▶ 发送
    └──────────────────────────────┘

所以流程是：截窗口底部 → OCR 找标题 → 在标题与计数器之间取文字带 → 放大重识别。

**实测坑（都踩过）**：
· 标题 `聊天内容` 会被认成 `鹽 天 内 容`（"聊"字错 + 字间插空格），
  严格匹配会直接把面板判成"没打开" → 用字符命中数兜底；
· 计数器 `5 / 144` 常被拆成 `5` 和 `144` 两行、或只剩一个数字 →
  退一步认「纯数字且靠右」的行；
· 找不到计数器时要给文字带一个**上界**，否则会把整屏下半部分都 OCR 进去；
· 整幅原图直接放大 3× 太慢，按带宽自适应（宽了就降到 2×）。
"""

from __future__ import annotations

import re

import cv2
import numpy as np

from . import ocr

HEADER = re.compile(r"聊天内容|(^|\s)Chat(\s|$)", re.IGNORECASE)
COUNTER = re.compile(r"(\d{1,3})\s*[/／]\s*(\d{1,3})")
MAX_CHARS = 144

# 标题里出现任意 2 个就算命中（OCR 常错 1 个字）
_HEADER_CHARS = set("聊天内容")
# 面板整体在窗口中间，横向裁掉两侧的 3D 画面，减少噪声与 OCR 面积
_TRIM_LEFT = 0.12
_TRIM_RIGHT = 0.88
# 没有计数器时，文字带最多往下延伸 crop 高度的这个比例
_BAND_RATIO = 0.28


def _strip_spaces(text: str) -> str:
    # VRChat 中文在 OCR 里常带空格（"聊 天 内 容"），比较前先去掉
    return re.sub(r"\s+", "", text)


def _is_header_text(text: str) -> bool:
    flat = _strip_spaces(text)
    if HEADER.search(text) or "聊天内容" in flat:
        return True
    hits = sum(1 for ch in _HEADER_CHARS if ch in flat)
    return hits >= 2 and len(flat) <= 12


def _parse_counter(text: str) -> int:
    """解析 "x / y" 计数器，取已输入字数；认不出返回 -1。"""
    compact = _strip_spaces(text).replace("／", "/")
    m = re.search(r"(\d{1,3})/(\d{1,3})", compact)
    if m:
        return int(m.group(1))
    m = COUNTER.search(text)
    if m:
        return int(m.group(1))
    # 只有孤零零一个数字（计数器被拆行）时，仅当它不是 0 才采信
    if compact.isdigit() and len(compact) <= 3 and int(compact) > 0:
        return int(compact)
    return -1


def _looks_like_counter(line, width: int) -> bool:
    flat = _strip_spaces(line.text).replace("／", "/")
    if COUNTER.search(line.text) or "/" in flat:
        return True
    # 计数器在面板右下：纯数字 + 明显靠右
    return flat.isdigit() and len(flat) <= 4 and line.x > width * 0.45


def _pick_best(drafts: list[str], expected: int) -> str:
    candidates = [d for d in drafts if d]
    if not candidates:
        return ""
    if expected > 0:
        return min(candidates, key=lambda d: abs(len(_strip_spaces(d)) - expected))
    return max(candidates, key=len)


def _tidy(text: str) -> str:
    """OCR 会在中文字之间插空格（"看 得 见 吗"），中文语境内把它们去掉。"""
    cjk = re.findall(r"[\u4e00-\u9fff]", text)
    if len(cjk) >= 2:
        text = re.sub(r"(?<=[\u4e00-\u9fff])[ \t]+(?=[\u4e00-\u9fff])", "", text)
        text = re.sub(r"[ \t]+([，。！？、；：）」』】])", r"\1", text)
        text = re.sub(r"([（「『【])[ \t]+", r"\1", text)
    return text.strip()


def _clean(text: str) -> str:
    """去掉贴边的计数器残余与关闭按钮符号，并收拾中文空格。"""
    text = re.sub(r"\s*\d{1,3}\s*[/／]\s*\d{1,3}\s*$", "", text)
    text = re.sub(r"[×✕✖]\s*$", "", text)
    return _tidy(text)


def read_chat(frame_bgr: np.ndarray) -> dict:
    """返回 {found, text, expected, error, lines}。"""
    height, width = frame_bgr.shape[0], frame_bgr.shape[1]
    top = int(height * 0.55)
    bottom_part = frame_bgr[top:, :]

    lines = ocr.recognize(bottom_part, "zh-Hans-CN")
    if not lines:
        return {"found": False, "text": "", "expected": -1,
                "error": "no_text_found", "lines": []}

    header = next((l for l in lines if _is_header_text(l.text)), None)
    if header is None:
        return {"found": False, "text": "", "expected": -1,
                "error": "chat_box_closed", "lines": [l.text for l in lines]}

    below = [l for l in lines if l.y >= header.bottom - 2]
    counter = next((l for l in below if _looks_like_counter(l, width)), None)

    band_top = min(bottom_part.shape[0], header.bottom + 2)
    if counter is not None and counter.y - band_top >= 15:
        band_bottom = counter.y
    else:
        # 没有可信计数器：给一个上界，别把整屏下半部分都吞进来
        span = max(90, int(bottom_part.shape[0] * _BAND_RATIO))
        band_bottom = min(bottom_part.shape[0], band_top + span)

    if band_bottom - band_top < 15:
        return {"found": False, "text": "", "expected": -1,
                "error": "input_area_clipped", "lines": [l.text for l in lines]}

    x0 = int(width * _TRIM_LEFT)
    x1 = int(width * _TRIM_RIGHT)
    band = bottom_part[band_top:band_bottom, x0:x1]
    if band.size == 0:
        return {"found": False, "text": "", "expected": -1,
                "error": "input_area_clipped", "lines": [l.text for l in lines]}

    expected = _parse_counter(counter.text) if counter is not None else -1
    # 自适应放大：带子本来就宽时降到 2×，否则 OCR 又慢又容易糊
    scale = 3 if band.shape[1] <= 1200 else 2
    scaled = cv2.resize(band, (band.shape[1] * scale, band.shape[0] * scale),
                        interpolation=cv2.INTER_CUBIC)

    drafts: list[str] = []
    for tag in ("zh-Hans-CN", "en-US"):
        parts = [l.text for l in ocr.recognize(scaled, tag)]
        drafts.append("".join(parts).strip())

    text = _clean(_pick_best(drafts, expected))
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
