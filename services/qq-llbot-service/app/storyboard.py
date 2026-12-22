"""动图 / 视频抽帧拼图（llbot 侧，第二期）。

规则（2026-12-23 定稿）：
- 最多 6 帧，拼成一张 3 列 x 2 行（2 行 3 列）的拼图，输出 PNG data URL；
- 源文件 <= 20MB；视频只看前 30 秒；
- 动图用 Pillow 解码（GIF8 判断），视频用 ffmpeg/ffprobe 抽帧；
- 任何失败都返回 ("", 说明) 不抛异常 —— 调用方照发消息，绝不被抽帧阻塞。

输出交给调用方：(sheet_data_url, note)
  - sheet_data_url 为空 = 没抽成（note 写原因；调用方保留原图或只加说明文字）
"""

from __future__ import annotations

import base64
import io
import shutil
import subprocess
import tempfile
from pathlib import Path

MAX_FRAMES = 6
GRID_COLS = 3
GRID_ROWS = 2
MAX_SOURCE_BYTES = 20 * 1024 * 1024
MAX_VIDEO_SECONDS = 30.0

# 拼图里每个格子的尺寸（4:3），帧按比例缩放后用黑底居中放进去
CELL_W = 320
CELL_H = 240
BG = (18, 18, 18)


def _even_indices(total: int, k: int) -> list[int]:
    """从 total 个帧里均匀取 <=k 个下标（去重、升序）。"""
    if total <= 0:
        return []
    if total <= k:
        return list(range(total))
    if k <= 1:
        return [0]
    return sorted({round(i * (total - 1) / (k - 1)) for i in range(k)})


def _to_rgb(image):
    """统一成 RGB（带透明通道的贴到深色底上，避免变白/黑块）。"""
    try:
        from PIL import Image

        if getattr(image, "mode", "") in ("RGBA", "LA") or (
            getattr(image, "mode", "") == "P" and "transparency" in (getattr(image, "info", {}) or {})
        ):
            rgba = image.convert("RGBA")
            bg = Image.new("RGB", rgba.size, BG)
            bg.paste(rgba, mask=rgba.split()[-1])
            return bg
        return image.convert("RGB")
    except Exception:  # noqa: BLE001
        return image.convert("RGB")


def make_sheet(frames, *, max_frames: int = MAX_FRAMES) -> str:
    """把若干帧拼成 3x2 拼图，返回 PNG data URL；无帧返回 ""。"""
    if not frames:
        return ""
    from PIL import Image

    picked = list(frames)[:max_frames]
    sheet = Image.new("RGB", (CELL_W * GRID_COLS, CELL_H * GRID_ROWS), BG)
    for idx, frame in enumerate(picked):
        try:
            cell = _to_rgb(frame)
            cell.thumbnail((CELL_W, CELL_H), Image.Resampling.LANCZOS)
            x = (idx % GRID_COLS) * CELL_W + (CELL_W - cell.width) // 2
            y = (idx // GRID_COLS) * CELL_H + (CELL_H - cell.height) // 2
            sheet.paste(cell, (x, y))
        except Exception:  # noqa: BLE001
            continue
    buf = io.BytesIO()
    sheet.save(buf, format="PNG", optimize=True)
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def gif_storyboard(data_url: str, *, max_bytes: int = MAX_SOURCE_BYTES) -> tuple[str, str]:
    """动图（GIF）→ 拼图。非动图/非 GIF 返回 ("", "")；失败返回 ("", 原因)。"""
    raw = str(data_url or "")
    if not raw.startswith("data:"):
        return "", ""
    header, _, b64 = raw.partition(",")
    # 大多数图片直接跳过：既不是 image/gif，base64 前缀也不是 GIF8（"GIF8" 的 base64 以 R0lGOD 开头）
    if "image/gif" not in header.lower() and not b64[:12].upper().startswith("R0lGOD"):
        return "", ""
    try:
        data = base64.b64decode(b64)
    except Exception as exc:  # noqa: BLE001
        return "", f"动图解码失败（{type(exc).__name__}）"
    if not data.startswith(b"GIF8"):
        return "", ""
    if len(data) > max_bytes:
        return "", f"动图过大（{len(data) // (1024 * 1024)}MB > {max_bytes // (1024 * 1024)}MB），未抽帧"
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as im:
            n_frames = int(getattr(im, "n_frames", 1) or 1)
            if n_frames <= 1:
                return "", ""
            frames = []
            for idx in _even_indices(n_frames, MAX_FRAMES):
                im.seek(idx)
                frames.append(im.convert("RGB").copy())
        sheet = make_sheet(frames)
        if not sheet:
            return "", "动图抽帧失败（没有可用帧）"
        return sheet, f"动图已抽 {len(frames)} 帧拼图（{GRID_COLS}x{GRID_ROWS}）"
    except Exception as exc:  # noqa: BLE001
        return "", f"动图抽帧失败（{type(exc).__name__}）"


def _probe_duration(ffprobe: str, src: str) -> float:
    proc = subprocess.run(
        [
            ffprobe, "-v", "error", "-show_entries", "format=duration",
            "-of", "default=nw=1:nk=1", src,
        ],
        capture_output=True, text=True, timeout=15,
    )
    if proc.returncode != 0:
        raise ValueError((proc.stderr or "").strip()[:120] or "ffprobe failed")
    return float((proc.stdout or "0").strip() or 0)


def video_storyboard(
    data: bytes,
    *,
    max_bytes: int = MAX_SOURCE_BYTES,
    max_seconds: float = MAX_VIDEO_SECONDS,
) -> tuple[str, str]:
    """视频 → 拼图。失败返回 ("", 原因)，绝不抛异常。"""
    if not data:
        return "", "视频下载失败"
    if len(data) > max_bytes:
        return "", f"视频过大（{len(data) // (1024 * 1024)}MB > {max_bytes // (1024 * 1024)}MB），未抽帧"
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        return "", "ffmpeg 不可用，未抽帧"
    try:
        with tempfile.TemporaryDirectory(prefix="qq-video-") as td:
            src = str(Path(td) / "video")
            Path(src).write_bytes(data)
            try:
                duration = _probe_duration(ffprobe, src)
            except Exception as exc:  # noqa: BLE001
                return "", f"视频识别失败（{type(exc).__name__}）"
            if duration <= 0:
                return "", "视频时长为 0，未抽帧"
            window = min(float(duration), float(max_seconds))
            k = MAX_FRAMES
            stamps = [window * (i + 0.5) / k for i in range(k)]
            frames = []
            from PIL import Image

            for idx, ts in enumerate(stamps):
                out = str(Path(td) / f"frame_{idx}.png")
                try:
                    proc = subprocess.run(
                        [
                            ffmpeg, "-v", "error", "-ss", f"{ts:.3f}", "-i", src,
                            "-frames:v", "1", "-y", out,
                        ],
                        capture_output=True, text=True, timeout=20,
                    )
                except Exception:  # noqa: BLE001
                    continue
                if proc.returncode != 0 or not Path(out).is_file():
                    continue
                try:
                    with Image.open(out) as im:
                        frames.append(im.convert("RGB").copy())
                except Exception:  # noqa: BLE001
                    continue
            if not frames:
                return "", "视频抽帧失败（没有可用帧）"
            sheet = make_sheet(frames)
            if not sheet:
                return "", "视频抽帧失败（拼图失败）"
            return sheet, f"视频已抽 {len(frames)} 帧拼图（{GRID_COLS}x{GRID_ROWS}，前{int(window)}s）"
    except Exception as exc:  # noqa: BLE001
        return "", f"视频抽帧失败（{type(exc).__name__}）"
