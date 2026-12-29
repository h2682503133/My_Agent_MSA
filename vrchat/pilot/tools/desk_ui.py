"""桌面端 UI 坐标工具（归一化，和窗口尺寸无关）。

为什么要有它：
  VRChat 的窗口尺寸会变（pilot 会 resize 到 1600x900；VR 那只存过 1123x649）。
  如果把像素坐标写死，一换尺寸就全部错位。这里统一用**归一化坐标**（0~1），
  任何尺寸下都按比例换算，菜单和登录界面共用同一套。

坐标口径（实测踩坑，别改）：
  目标像素 = 窗口客户区左上角 + (u*W, v*H) - (10, 40)
  那 (10,40) 是 VRChat 自己的鼠标映射偏移（客户区原点 vs 它认为的原点），
  实测：点 (690,339) 命中"显示分享浮标"开关，(694,206) 命中设置面板右上按钮。

用法：
    python tools/desk_ui.py shot                    # 截图到 %TEMP%\pilot-test\desk_shot.jpg
    python tools/desk_ui.py menu                    # 用 OSC 开关主菜单
    python tools/desk_ui.py click 0.500 0.500       # 按归一化坐标点击
    python tools/desk_ui.py wheel 0.500 0.500 -8    # 在该点滚轮（负=向下）
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pilot import win32, osc  # noqa: E402

user32 = ctypes.WinDLL("user32", use_last_error=True)
SHOT = Path(os.environ.get("TEMP", ".")) / "pilot-test" / "desk_shot.jpg"

# VRChat 的鼠标映射修正（客户区像素 → 实际要放的光标位置）
MOUSE_DX, MOUSE_DY = -10, -40


def vrc_window(pid: int = 0):
    """选 VRChat 窗口：优先选监听 VRC_OSC_PORT 的那个进程（9010=AI侧，9000=主人的）。

    两只 VRChat 同时跑时，按端口认进程才不会切错号。
    """
    if not pid:
        port = int(os.environ.get("VRC_OSC_PORT") or 9010)
        try:
            pid = win32.find_osc_owner_pid(port) or 0
        except Exception:
            pid = 0
    if not pid:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(Get-Process VRChat -EA 0|Select-Object -First 1).Id"],
            capture_output=True, text=True,
        )
        raw = r.stdout.strip()
        pid = int(raw) if raw.isdigit() else 0
    if not pid:
        raise SystemExit("VRChat 没在运行")
    win32.ensure_dpi_aware()
    w = win32.pick_window(int(pid))
    if not w or w.width < 300:
        raise SystemExit("找不到 VRChat 窗口")
    return w


def client_origin(w) -> tuple[int, int]:
    pt = wt.POINT(0, 0)
    user32.ClientToScreen(wt.HWND(w.hwnd), ctypes.byref(pt))
    return pt.x, pt.y


def to_screen(w, u: float, v: float) -> tuple[int, int]:
    """归一化 (u,v) → 屏幕坐标。"""
    ox, oy = client_origin(w)
    return int(ox + u * w.width + MOUSE_DX), int(oy + v * w.height + MOUSE_DY)


def click(w, u: float, v: float, wait: float = 1.2) -> None:
    x, y = to_screen(w, u, v)
    user32.SetCursorPos(x, y)
    time.sleep(0.25)
    user32.mouse_event(0x0002, 0, 0, 0, 0)
    time.sleep(0.10)
    user32.mouse_event(0x0004, 0, 0, 0, 0)
    time.sleep(wait)


def wheel(w, u: float, v: float, ticks: int = -5) -> None:
    x, y = to_screen(w, u, v)
    user32.SetCursorPos(x, y)
    time.sleep(0.2)
    for _ in range(abs(ticks)):
        user32.mouse_event(0x0800, 0, 0, -120 if ticks < 0 else 120, 0)
        time.sleep(0.08)


def shot(w=None, path: Path | None = None) -> Path:
    import cv2
    import numpy as np

    w = w or vrc_window()
    raw = win32.capture_bgra(w.hwnd, w.width, w.height)
    img = np.frombuffer(raw, dtype=np.uint8).reshape(w.height, w.width, 4)[:, :, :3]
    p = path or SHOT
    p.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(p), img)
    return p


def menu(port: int = 0) -> None:
    """用 OSC 开关主菜单（桌面模式和 VR 都有效）。

    端口优先级：参数 > 环境变量 VRC_OSC_PORT > 9010。
    桌面实例默认监听 9000（不带 --osc 启动时），AI 实例才是 9010。
    """
    port = int(port or os.environ.get("VRC_OSC_PORT") or 9010)
    osc.send("/input/QuickMenuToggleRight", 1, host="127.0.0.1", port=port)
    time.sleep(0.5)
    osc.send("/input/QuickMenuToggleRight", 0, host="127.0.0.1", port=port)
    time.sleep(1.8)


def main() -> int:
    a = sys.argv[1:]
    if not a:
        print(__doc__)
        return 1
    cmd = a[0]
    w = vrc_window()
    print(f"窗口 {w.width}x{w.height}  比例 {w.width / w.height:.3f}")
    if cmd == "shot":
        print("saved", shot(w))
    elif cmd == "menu":
        menu()
        print("saved", shot(w))
    elif cmd == "click":
        click(w, float(a[1]), float(a[2]))
        print("saved", shot(w))
    elif cmd == "wheel":
        wheel(w, float(a[1]), float(a[2]), int(a[3]) if len(a) > 3 else -5)
        print("saved", shot(w))
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
