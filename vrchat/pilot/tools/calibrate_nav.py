"""菜单导航辅助：调整模拟手柄姿态并截图，用于 VRChat 菜单点击。

用法：
    python calibrate_nav.py pose --yaw 20 --pitch -10 --x 0.25 --y 1.2 --z 0.3
    python calibrate_nav.py press --button trigger_btn --seconds 0.2
    python calibrate_nav.py shot -o Temp/nav.png
    python calibrate_nav.py seq     # 一键：多个姿态各截一张，用来标定屏幕上手柄位置与姿态的关系
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import sys
import time
import urllib.request

import cv2
import numpy as np

sys.path.insert(0, "vrchat/pilot")
from pilot import win32  # noqa: E402

BASE = "http://127.0.0.1:5401"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

win32.ensure_dpi_aware()
user32 = ctypes.WinDLL("user32")
WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)


def post(path: str, payload: dict) -> dict:
    req = urllib.request.Request(BASE + path, json.dumps(payload).encode(), {"Content-Type": "application/json"})
    with OPENER.open(req, timeout=5) as r:
        return json.load(r)


def find_headset() -> int | None:
    hits: list[int] = []

    def cb(h, _):
        if not user32.IsWindowVisible(h):
            return True
        n = user32.GetWindowTextLengthW(h)
        b = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(h, b, n + 1)
        if b.value.strip() == "Headset Window":
            hits.append(h)
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return hits[0] if hits else None


def shot(path: str) -> bool:
    hwnd = find_headset()
    if not hwnd:
        print("找不到 Headset Window")
        return False
    rc = wt.RECT()
    user32.GetClientRect(hwnd, ctypes.byref(rc))
    w, h = rc.right - rc.left, rc.bottom - rc.top
    raw = win32.capture_bgra(hwnd, w, h)
    if not raw:
        return False
    frame = np.frombuffer(raw, dtype=np.uint8).reshape(h, w, 4)[:, :, :3]
    cv2.imwrite(path, frame)
    print(f"截图 {path}  {frame.shape}  mean={frame.mean():.1f}")
    return True


def menu_open(threshold: int = 6) -> bool:
    """粗略判断 VRChat 菜单是否打开：数画面里的纯白方块（头像格子）。"""
    hwnd = find_headset()
    if not hwnd:
        return False
    rc = wt.RECT()
    user32.GetClientRect(hwnd, ctypes.byref(rc))
    w, h = rc.right - rc.left, rc.bottom - rc.top
    raw = win32.capture_bgra(hwnd, w, h)
    if not raw:
        return False
    frame = np.frombuffer(raw, dtype=np.uint8).reshape(h, w, 4)[:, :, :3]
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    white = (gray > 235).astype(np.uint8)
    # 连通域，统计接近正方形且面积适中的白块
    n, labels, stats, _ = cv2.connectedComponentsWithStats(white, 8)
    count = 0
    for i in range(1, n):
        x, y, ww, hh, area = stats[i]
        if area < 4000 or area > 200000:
            continue
        ratio = ww / max(1, hh)
        if 0.6 < ratio < 1.7:
            count += 1
    return count >= threshold


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["pose", "press", "shot", "seq", "state", "toggle"])
    ap.add_argument("--yaw", type=float)
    ap.add_argument("--pitch", type=float)
    ap.add_argument("--x", type=float)
    ap.add_argument("--y", type=float)
    ap.add_argument("--z", type=float)
    ap.add_argument("--button", default="trigger_btn")
    ap.add_argument("--seconds", type=float, default=0.2)
    ap.add_argument("-o", "--out", default="Temp/nav.png")
    ns = ap.parse_args()

    if ns.action == "pose":
        payload = {}
        if ns.yaw is not None:
            payload["yaw"] = ns.yaw
        if ns.pitch is not None:
            payload["pitch"] = ns.pitch
        if None not in (ns.x, ns.y, ns.z):
            payload["pos"] = [ns.x, ns.y, ns.z]
        st = post("/controller/pose", {"hand": "right", **payload})
        print("手柄:", st["hands"]["right"])
    elif ns.action == "press":
        post("/controller/press", {"hand": "right", "button": ns.button, "seconds": ns.seconds})
        print("按键:", ns.button)
        time.sleep(ns.seconds + 0.3)
    elif ns.action == "shot":
        shot(ns.out)
    elif ns.action == "state":
        print("菜单状态:", "open" if menu_open() else "closed")
    elif ns.action == "toggle":
        before = menu_open()
        post("/controller/press", {"hand": "right", "button": "system", "seconds": 0.2})
        time.sleep(1.5)
        after = menu_open()
        print(f"按 system: {before} -> {after}")
    elif ns.action == "seq":
        for i, (yaw, pitch) in enumerate([(0, -20), (20, -20), (-20, -20), (0, 10), (0, -40)]):
            post("/controller/pose", {"hand": "right", "yaw": yaw, "pitch": pitch})
            time.sleep(0.8)
            shot(f"Temp/nav-{i}-yaw{yaw}-pitch{pitch}.png")
    return 0


if __name__ == "__main__":
    sys.exit(main())
