"""动图/视频抽帧拼图（storyboard）冒烟测试。

本地（无 ffmpeg）会跳过视频用例；镜像内（含 ffmpeg/Pillow）全量跑。
运行：python tools/storyboard_test.py
"""

import base64
import io
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SERVICE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVICE_DIR))

from app import storyboard as sb  # noqa: E402

FAILURES = []
CHECKS = 0


def check(name, condition, extra=""):
    global CHECKS
    CHECKS += 1
    if not condition:
        FAILURES.append(name)
        print(f"  FAIL  {name} {extra}")
    else:
        print(f"  ok    {name}")


def _decode_png(data_url: str):
    from PIL import Image

    header, _, b64 = data_url.partition(",")
    assert header.startswith("data:image/png"), header[:40]
    return Image.open(io.BytesIO(base64.b64decode(b64)))


def _make_gif(n_frames: int = 6) -> bytes:
    from PIL import Image

    frames = []
    for i in range(n_frames):
        im = Image.new("RGB", (80, 60), (i * 40 % 255, 100, 200 - i * 20))
        frames.append(im)
    buf = io.BytesIO()
    frames[0].save(
        buf, format="GIF", save_all=True, append_images=frames[1:], duration=100, loop=0
    )
    return buf.getvalue()


print("=== GIF ===")
gif_data = _make_gif(6)
gif_url = "data:image/gif;base64," + base64.b64encode(gif_data).decode("ascii")
sheet, note = sb.gif_storyboard(gif_url)
check("6 帧动图 → 拼图 data URL", sheet.startswith("data:image/png;base64,"), repr(sheet[:40]))
check("note 含帧数", "6 帧" in note and "3x2" in note, note)
if sheet:
    im = _decode_png(sheet)
    check("2x3 拼图尺寸", im.size == (sb.CELL_W * sb.GRID_COLS, sb.CELL_H * sb.GRID_ROWS), im.size)

# 非 GIF 图片不处理
png_buf = io.BytesIO()
from PIL import Image as _Image  # noqa: E402

_Image.new("RGB", (20, 20), (1, 2, 3)).save(png_buf, format="PNG")
png_url = "data:image/png;base64," + base64.b64encode(png_buf.getvalue()).decode("ascii")
check("普通图片跳过", sb.gif_storyboard(png_url) == ("", ""), repr(sb.gif_storyboard(png_url)))

# 静态 GIF 不算动图
static_buf = io.BytesIO()
_Image.new("RGB", (10, 10), (1, 2, 3)).save(static_buf, format="GIF")
static_url = "data:image/gif;base64," + base64.b64encode(static_buf.getvalue()).decode("ascii")
check("静态 GIF 跳过", sb.gif_storyboard(static_url) == ("", ""), repr(sb.gif_storyboard(static_url)))

# 超过大小上限：不抛异常，返回说明
big_sheet, big_note = sb.gif_storyboard(gif_url, max_bytes=10)
check("过大动图不抛异常、返回说明", big_sheet == "" and "过大" in big_note, f"{big_sheet!r} {big_note!r}")

print("\n=== 视频 ===")
check("超限视频不抛异常、返回说明", sb.video_storyboard(b"x", max_bytes=1)[0] == "", repr(sb.video_storyboard(b"x", max_bytes=1)))
bad_sheet, bad_note = sb.video_storyboard(b"not a video")
check("坏视频不抛异常、返回说明", bad_sheet == "" and bool(bad_note), f"{bad_sheet!r} {bad_note!r}")

if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
    print("  SKIP  本机无 ffmpeg/ffprobe，跳过视频抽帧用例（镜像内会跑）")
else:
    with tempfile.TemporaryDirectory() as td:
        mp4 = str(Path(td) / "t.mp4")
        proc = subprocess.run(
            [
                "ffmpeg", "-v", "error", "-f", "lavfi",
                "-i", "testsrc=duration=3:size=160x120:rate=5",
                "-pix_fmt", "yuv420p", "-y", mp4,
            ],
            capture_output=True, text=True, timeout=60,
        )
        check("生成测试视频", proc.returncode == 0 and Path(mp4).is_file(), proc.stderr[:120])
        data = Path(mp4).read_bytes() if Path(mp4).is_file() else b""
        v_sheet, v_note = sb.video_storyboard(data)
        check("视频 → 拼图 data URL", v_sheet.startswith("data:image/png;base64,"), repr(v_sheet[:40]))
        check("视频 note 含帧数与 3x2", "6 帧" in v_note and "3x2" in v_note, v_note)
        if v_sheet:
            vim = _decode_png(v_sheet)
            check("视频拼图尺寸 2x3", vim.size == (sb.CELL_W * sb.GRID_COLS, sb.CELL_H * sb.GRID_ROWS), vim.size)

print(f"\n{'ALL OK' if not FAILURES else 'FAILED'} — {CHECKS} checks")
if FAILURES:
    print("failures:", FAILURES)
    raise SystemExit(1)
