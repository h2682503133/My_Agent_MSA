"""两步式 VRChat 登录：绕开"VR 客户端无法点击/输入"的限制。

背景（都是实测结论，别再踩）：
  · VR 模式下 SetForegroundWindow 拿不到前台，键盘注入进不去 → 无法在 VR 里登录
  · 必须 `--no-vr` 强制桌面模式；注意：SteamVR 在跑时**不加 --no-vr 会自己进 VR**，
    那样点击/输入全部无效（看起来像"点了没反应"）
  · 文字不能用 SendInput/unicode（中文系统 IME 会吞掉），要用 PostMessage WM_CHAR
  · 鼠标坐标要按**窗口左上角**做相对计算：SetCursorPos(winX + x - 2, winY + y - 9)
  · 每次点击后要等 ≥1.0s（UI 有入场动画，急着点会点到空白）

为什么要分两步：
  验证码是 30 秒一换，而"启动 → 填表 → 到验证码界面"要 20~28 秒（冷启动更慢），
  提前拿码会过期。所以：
    第一步 prepare → 停在验证码界面等你
    第二步 code    → 现取的码，2 秒内输入

用法：
    python tools/vr_login.py status                  # 看当前停在哪个界面（并存一张截图）
    python tools/vr_login.py prepare                 # 启动并填表，停在验证码界面
    python tools/vr_login.py code 123456             # 输入验证码并提交
    python tools/vr_login.py code 123456 --vr        # 提交后关掉桌面实例、切回 VR 模式
    python tools/vr_login.py cancel                  # 关掉当前实例
"""

from __future__ import annotations

import argparse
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

from pilot import win32  # noqa: E402

user32 = ctypes.WinDLL("user32", use_last_error=True)
WM_CHAR = 0x0102

# ── 界面坐标（1123x649 客户区，实测标定）──────────────────────
BTN_EMAIL_PWD = (566, 420)     # 登录首页的「Email and Password」
FLD_USER = (560, 321)          # 用户名输入框
FLD_PASS = (560, 377)          # 密码输入框
BTN_LOGIN = (560, 439)         # 「登录」
FLD_CODE = (570, 357)          # 验证码输入框
BTN_VERIFY = (570, 417)        # 「验证」

# 窗口左上角 → 客户区内的目标点：实测需要 (x-2, y-9) 的修正
DX, DY = -2, -9

SHOT_DIR = Path(os.environ.get("TEMP", ".")) / "pilot-test"
VRC_EXE = r"D:\DuanKou\Game\SteamLibrary\steamapps\common\VRChat\launch.exe"


# ── 基础操作 ────────────────────────────────────────────────
def vrc_pid() -> int:
    r = subprocess.run(
        ["powershell", "-NoProfile", "-Command", "(Get-Process VRChat -EA 0|Select-Object -First 1).Id"],
        capture_output=True, text=True,
    )
    out = r.stdout.strip()
    return int(out) if out else 0


def require_window():
    pid = vrc_pid()
    if not pid:
        raise SystemExit("VRChat 没在运行。先跑 `vr_login.py prepare`。")
    win32.ensure_dpi_aware()
    w = win32.pick_window(pid)
    if not w or w.width < 300:
        raise SystemExit("找不到 VRChat 窗口（还在加载？）")
    return w


def window_origin(w) -> tuple[int, int]:
    rc = wt.RECT()
    user32.GetWindowRect(wt.HWND(w.hwnd), ctypes.byref(rc))
    return rc.left, rc.top


def click(w, gx: int, gy: int, wait: float = 1.1) -> None:
    ox, oy = window_origin(w)
    user32.SetCursorPos(ox + gx + DX, oy + gy + DY)
    time.sleep(0.25)
    user32.mouse_event(0x0002, 0, 0, 0, 0)
    time.sleep(0.10)
    user32.mouse_event(0x0004, 0, 0, 0, 0)
    time.sleep(wait)


def type_text(w, text: str) -> None:
    """WM_CHAR 注入：SendInput 会被中文 IME 吞掉，这里直接走窗口消息。"""
    for ch in text:
        user32.PostMessageW(wt.HWND(w.hwnd), WM_CHAR, ord(ch), 1)
        time.sleep(0.012)


def snap(w, name: str):
    import cv2
    import numpy as np

    raw = win32.capture_bgra(w.hwnd, w.width, w.height)
    img = np.frombuffer(raw, dtype=np.uint8).reshape(w.height, w.width, 4)[:, :, :3]
    SHOT_DIR.mkdir(parents=True, exist_ok=True)
    path = SHOT_DIR / name
    cv2.imwrite(str(path), img)
    return img, path


def panel_darkness(img) -> float:
    """登录面板是一块深色卡片；用深色像素占比判断它还在不在。"""
    import numpy as np

    reg = img[230:480, 440:700].astype(np.int16)
    dark = (reg.mean(axis=2) < 45).mean()
    return float(dark)


def read_osc_port() -> str:
    try:
        cfg = json.loads((ROOT / "pilot.json").read_text(encoding="utf-8-sig"))
        port = int(cfg.get("osc", {}).get("port", 9010))
    except Exception:
        port = 9010
    return f"--osc={port}:127.0.0.1:{port + 1}"


# ── 子命令 ──────────────────────────────────────────────────
def cmd_status() -> int:
    w = require_window()
    img, path = snap(w, "vr_login_status.jpg")
    d = panel_darkness(img)
    state = "登录面板在（不是验证码界面）" if d > 0.35 else "面板已消失（可能已登录/进入世界）"
    print(f"窗口 {w.width}x{w.height}  hwnd={w.hwnd}")
    print(f"深色占比 {d:.2f} → {state}")
    print(f"截图：{path}")
    return 0


def cmd_prepare() -> int:
    if vrc_pid():
        print("已有 VRChat 在运行，先 cancel 或手动关闭。")
        return 1

    t0 = time.time()
    print("1) 以桌面模式启动（--no-vr，否则 SteamVR 在跑时会自己进 VR）…")
    subprocess.Popen([VRC_EXE, "--no-vr", read_osc_port()])

    w = None
    while time.time() - t0 < 150:
        pid = vrc_pid()
        if pid:
            win32.ensure_dpi_aware()
            w = win32.pick_window(pid)
            if w and w.width > 300:
                break
        time.sleep(0.5)
    if not w:
        print("窗口没等到，启动失败。")
        return 1
    print(f"   窗口就绪（{time.time() - t0:.1f}s）")

    # 等登录面板绘制出来
    while time.time() - t0 < 150:
        img, _ = snap(w, "_probe.jpg")
        if panel_darkness(img) > 0.35:
            break
        time.sleep(0.5)
    print(f"   登录面板可见（{time.time() - t0:.1f}s）")
    time.sleep(1.0)

    print("2) 点「Email and Password」…")
    click(w, *BTN_EMAIL_PWD, wait=1.4)

    print("3) 填账号密码（WM_CHAR）…")
    click(w, *FLD_USER)
    type_text(w, os.environ.get("VRC_USER", "3559594073@qq.com"))
    click(w, *FLD_PASS)
    type_text(w, os.environ.get("VRC_PASS", ""))
    if not os.environ.get("VRC_PASS"):
        print("   ⚠ 没有设置 VRC_PASS 环境变量，密码框是空的")

    print("4) 点「登录」，等待验证码界面…")
    click(w, *BTN_LOGIN)
    time.sleep(6)
    img, path = snap(w, "vr_login_2fa.jpg")
    print(f"\n完成：{time.time() - t0:.1f}s 到达（预期）验证码界面")
    print(f"截图：{path}")
    print("\n现在把 6 位验证码发给我：")
    print("    python tools\\vr_login.py code <6位码> --vr")
    return 0


def cmd_code(code: str, switch_vr: bool) -> int:
    code = "".join(ch for ch in code if ch.isdigit())
    if len(code) != 6:
        print(f"验证码应为 6 位数字，收到：{code!r}")
        return 1

    w = require_window()
    print(f"1) 输入验证码 {code} …")
    click(w, *FLD_CODE)
    type_text(w, code)
    time.sleep(0.4)

    print("2) 提交…")
    click(w, *BTN_VERIFY, wait=1.0)

    print("3) 等待登录结果…")
    ok = False
    for _ in range(20):
        time.sleep(1.5)
        img, path = snap(w, "vr_login_result.jpg")
        if panel_darkness(img) < 0.20:
            ok = True
            break
    print(f"   登录{'成功' if ok else '未见成功'}（截图 {path}）")
    if not ok:
        print("   验证码可能已过期或输错，重新跑 code 再试一次即可（VRChat 允许重试）。")
        return 2

    if not switch_vr:
        print("\n已登录。需要 VR 时：关闭本实例后跑")
        print("    launch.exe --vr " + read_osc_port())
        return 0

    print("4) 切回 VR：关闭桌面实例（优雅退出，让客户端保存登录态）…")
    pid = vrc_pid()
    subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         f"$p=Get-Process -Id {pid} -EA 0; if($p){{$p.CloseMainWindow()|Out-Null}}"],
        capture_output=True,
    )
    for _ in range(20):
        if not vrc_pid():
            break
        time.sleep(1.5)
    if vrc_pid():
        print("   桌面实例没退出，等它自己写完配置后手动关")
        return 3

    print("5) 以 VR 模式启动…")
    subprocess.Popen([VRC_EXE, "--vr", read_osc_port()])
    for _ in range(60):
        if vrc_pid():
            break
        time.sleep(1)
    print(f"   VR 实例 pid={vrc_pid()}（应会自动登录，无需再输码）")
    return 0


def cmd_cancel() -> int:
    pid = vrc_pid()
    if not pid:
        print("VRChat 没在运行")
        return 0
    subprocess.run(["powershell", "-NoProfile", "-Command",
                    "Get-Process VRChat -EA 0 | Stop-Process -Force"], capture_output=True)
    print(f"已结束 pid={pid}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="VRChat 两步式登录（桌面模式绕开 VR 无法输入）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="查看当前界面状态")
    sub.add_parser("prepare", help="启动并填表，停在验证码界面")
    p_code = sub.add_parser("code", help="输入验证码并提交")
    p_code.add_argument("code", help="6 位数字验证码")
    p_code.add_argument("--vr", action="store_true", help="登录成功后关闭桌面实例并切回 VR")
    sub.add_parser("cancel", help="关闭 VRChat")

    ns = ap.parse_args()
    if ns.cmd == "status":
        return cmd_status()
    if ns.cmd == "prepare":
        return cmd_prepare()
    if ns.cmd == "code":
        return cmd_code(ns.code, ns.vr)
    return cmd_cancel()


if __name__ == "__main__":
    sys.exit(main())
