#!/usr/bin/env python
"""向 VRChat 窗口发送按键（SendInput + 强制前台，适用于 VR 镜像窗口）。

    python tools/send_key.py --key esc
    python tools/send_key.py --key esc --pid 23384 --repeat 2
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pilot import win32  # noqa: E402

user32 = ctypes.WinDLL("user32", use_last_error=True)

INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002

VK = {
    "esc": 0x1B, "escape": 0x1B,
    "tab": 0x09, "return": 0x0D, "space": 0x20,
    "y": 0x59, "enter": 0x0D,
}


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wt.WORD),
        ("wScan", wt.WORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.POINTER(wt.ULONG)),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("u", _INPUTUNION)]


def force_foreground(hwnd: int) -> None:
    """绕过前台锁：AttachThreadInput 到目标线程再 SetForegroundWindow。"""
    fg = user32.GetForegroundWindow()
    cur_thread = ctypes.windll.kernel32.GetCurrentThreadId()
    fg_thread = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    tgt_thread = user32.GetWindowThreadProcessId(hwnd, None)
    try:
        if fg_thread:
            user32.AttachThreadInput(cur_thread, fg_thread, True)
        user32.AttachThreadInput(cur_thread, tgt_thread, True)
        user32.SetForegroundWindow(hwnd)
        user32.SetFocus(hwnd)
    finally:
        if fg_thread:
            user32.AttachThreadInput(cur_thread, fg_thread, False)
        user32.AttachThreadInput(cur_thread, tgt_thread, False)


def click_at(x: int, y: int) -> None:
    """真实鼠标点击：能激活窗口（SendInput 键盘抢不到前台时用这个）。"""
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.15)
    user32.mouse_event(0x0002, 0, 0, 0, 0)   # left down
    time.sleep(0.05)
    user32.mouse_event(0x0004, 0, 0, 0, 0)   # left up


def send_key(vk: int) -> None:
    down = INPUT(type=INPUT_KEYBOARD, u=_INPUTUNION(ki=KEYBDINPUT(vk, 0, 0, 0, None)))
    up = INPUT(type=INPUT_KEYBOARD,
               u=_INPUTUNION(ki=KEYBDINPUT(vk, 0, KEYEVENTF_KEYUP, 0, None)))
    user32.SendInput(1, ctypes.byref(down), ctypes.sizeof(INPUT))
    time.sleep(0.06)
    user32.SendInput(1, ctypes.byref(up), ctypes.sizeof(INPUT))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--key", default="esc")
    ap.add_argument("--pid", type=int, default=0)
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--click-first", action="store_true", help="先鼠标点一下窗口激活")
    args = ap.parse_args()

    vk = VK.get(args.key.lower())
    if vk is None:
        print(f"不支持的键: {args.key}（可用: {', '.join(VK)}）")
        return 1

    win32.ensure_dpi_aware()
    pid = args.pid or win32.find_osc_owner_pid(9000)
    win = win32.pick_window(pid) if pid else None
    if win is None:
        print(f"找不到窗口 pid={pid}")
        return 1

    if args.click_first:
        # 点窗口左上角内侧（空白区），只为激活，不会点到菜单按钮
        rc = wt.RECT()
        user32.GetWindowRect(wt.HWND(win.hwnd), ctypes.byref(rc))
        click_at(rc.left + 12, rc.top + 40)
        time.sleep(0.4)

    force_foreground(win.hwnd)
    time.sleep(0.3)
    for _ in range(max(1, args.repeat)):
        send_key(vk)
        time.sleep(0.35)
    print(f"已向 pid={pid} 发送 {args.key} ×{args.repeat}（前台={user32.GetForegroundWindow() == win.hwnd}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
