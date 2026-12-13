"""桌面端两步式切号 + 登录（归一化坐标，窗口尺寸无关）。

链路（全部实测，2026-12-13）：
    登出：OSC 开菜单 → 齿轮 → 放大 → 切换账号 → 确定
    登录：Email and Password → 填账号密码 → 登录 → 验证码 → 验证

为什么要"两步"：
    验证码 30 秒一换，而"启动 → 填表 → 到验证码界面"要 20~30 秒。
    所以第一步停在验证码界面，第二步现取码再输入。

坐标口径：
    desk_ui.py 的归一化坐标（0~1），内部按窗口尺寸缩放，1600x900 / 1123x649 通用。

用法：
    python tools/desk_switch.py logout              # 登出到登录界面
    python tools/desk_switch.py prepare             # 登出 + 填表，停在验证码界面
    python tools/desk_switch.py code 123456         # 输入验证码
    python tools/desk_switch.py shot                # 只截图
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import desk_ui  # noqa: E402

user32 = ctypes.WinDLL("user32", use_last_error=True)
WM_CHAR = 0x0102

# ── 归一化坐标（1600x900 下实测）────────────────────────────
GEAR = (0.609, 0.900)          # Quick Menu 齿轮
EXPAND = (0.618, 0.308)        # 设置面板右上"放大"
SWITCH_ACCT = (0.265, 0.241)   # 侧边栏「切换账号」
CONFIRM_LOGOUT = (0.423, 0.604)  # 弹窗「确定」
BTN_EMAIL_PWD = (0.504, 0.633)   # 登录页「Email and Password」
FLD_USER = (0.504, 0.480)
CLEAR_USER = (0.5875, 0.480)     # 用户名框右侧 ✕
FLD_PASS = (0.504, 0.570)
BTN_LOGIN = (0.504, 0.658)
FLD_CODE = (0.504, 0.544)        # 验证码输入框（实测 1600x900）
BTN_VERIFY = (0.504, 0.630)      # 「验证」


def type_into(w, text: str) -> None:
    """WM_CHAR 注入：只有可见字符能进 Unity，控制键无效。"""
    for ch in text:
        user32.PostMessageW(wt.HWND(w.hwnd), WM_CHAR, ord(ch), 1)
        time.sleep(0.012)


def press_enter() -> None:
    """用 SendInput 发真 Enter —— 这是唯一能把焦点从用户名切到密码框的办法。

    Tab / 退格 / PostMessage(WM_KEYDOWN) 全部无效（Unity 走 Raw Input），
    只有 SendInput 的 Enter 被接受（实测 accepted=1）。
    结构体必须是 40 字节（64 位），否则 SendInput 静默失败。
    """
    class _K(ctypes.Structure):
        _fields_ = [("vk", wt.WORD), ("scan", wt.WORD), ("flags", wt.DWORD),
                    ("time", wt.DWORD), ("extra", ctypes.c_size_t)]

    class _M(ctypes.Structure):
        _fields_ = [("x", wt.LONG), ("y", wt.LONG), ("data", wt.DWORD),
                    ("flags", wt.DWORD), ("time", wt.DWORD), ("extra", ctypes.c_size_t)]

    class _U(ctypes.Union):
        _fields_ = [("k", _K), ("m", _M)]

    class _I(ctypes.Structure):
        _fields_ = [("kind", wt.DWORD), ("value", _U)]

    for flags in (8, 10):   # KEYDOWN, KEYUP
        ev = _I(1, _U(k=_K(0, 0x1C, flags, 0, 0)))
        user32.SendInput(1, ctypes.byref(ev), ctypes.sizeof(_I))
        time.sleep(0.07)


def logout(w) -> None:
    print("1) 开菜单")
    desk_ui.menu()
    print("2) 齿轮")
    desk_ui.click(w, *GEAR, wait=1.4)
    print("3) 放大")
    desk_ui.click(w, *EXPAND, wait=1.4)
    print("4) 切换账号")
    desk_ui.click(w, *SWITCH_ACCT, wait=1.4)
    print("5) 确定退出登录")
    desk_ui.click(w, *CONFIRM_LOGOUT, wait=5.0)


def prepare(w, user: str, password: str) -> None:
    logout(w)
    print("6) Email and Password")
    desk_ui.click(w, *BTN_EMAIL_PWD, wait=1.6)
    print("7) 清空 + 填账号")
    desk_ui.click(w, *CLEAR_USER, wait=0.8)
    desk_ui.click(w, *FLD_USER, wait=0.9)
    type_into(w, user)
    print("8) Enter 切到密码框")
    press_enter()
    time.sleep(0.5)
    print("9) 填密码")
    type_into(w, password)
    print("10) Enter 提交")
    press_enter()
    time.sleep(6.0)
    print("   截图:", desk_ui.shot(w))
    print("\n现在停在（预期）验证码界面。下一步：")
    print("    python tools\\desk_switch.py code <6位码>")


def login_ok(timeout: float = 90.0) -> bool:
    """轮询 VRChat 日志，判断是否真的登录成功（进了游戏）。"""
    logdir = Path(os.environ["USERPROFILE"]) / "AppData/LocalLow/VRChat/VRChat"
    start = time.time()
    while time.time() - start < timeout:
        logs = sorted(logdir.glob("output_log_*.txt"), key=lambda p: p.stat().st_mtime, reverse=True)
        if logs:
            try:
                txt = logs[0].read_text(encoding="utf-8", errors="ignore")
            except OSError:
                txt = ""
            if "post login checks" in txt or "OnPlayerJoined" in txt:
                return True
        time.sleep(2.0)
    return False


def wait_continue(msg: str) -> None:
    """阻塞等人在 cmd 里按回车 —— 验证码那步由人完成，脚本只负责等。"""
    try:
        input(msg)
    except EOFError:
        pass


def finish(w=None, go_vr: bool = True, auto: bool = False) -> None:
    """停在验证码界面 → 等人输完 → 确认登录 → 切 VR。

    auto=True 时不阻塞等回车，直接轮询日志直到登录成功（适合后台跑）。
    """
    if auto:
        print("=" * 60)
        print("请在 VRChat 窗口手动输入 6 位验证码并提交")
        print("我会自动检测登录成功，然后关桌面、起 VR（最多等 5 分钟）")
        print("=" * 60)
        ok = login_ok(timeout=300.0)
    else:
        print("=" * 60)
        print("现在请在 VRChat 窗口里手动输入 6 位验证码并提交")
        print("完成后回到这个窗口按回车，我会确认登录并切到 VR")
        print("=" * 60)
        wait_continue("完成验证码后按回车继续…")
        ok = login_ok(timeout=15.0)

    w = w or desk_ui.vrc_window()
    if ok:
        print("✅ 已登录进入游戏")
    else:
        print("⚠ 没检测到登录成功，请确认画面")
        if not auto:
            wait_continue("按回车继续（或 Ctrl+C 退出）")
    if go_vr:
        switch_to_vr()


def switch_to_vr() -> None:
    """关掉桌面实例，起 VR 端。"""
    import subprocess

    print("→ 关闭桌面实例（优雅退出，让客户端写完状态）")
    subprocess.run(["powershell", "-NoProfile", "-Command",
                    "Get-Process VRChat -EA 0 | ForEach-Object { $_.CloseMainWindow() | Out-Null }"],
                   capture_output=True)
    for _ in range(20):
        if not subprocess.run(["powershell", "-NoProfile", "-Command",
                               "(Get-Process VRChat -EA 0 | Measure-Object).Count"],
                              capture_output=True, text=True).stdout.strip() not in ("0", ""):
            time.sleep(1.5)
        else:
            break
    subprocess.run(["powershell", "-NoProfile", "-Command",
                    "Get-Process VRChat -EA 0 | Stop-Process -Force"], capture_output=True)
    time.sleep(4)

    exe = r"D:\DuanKou\Game\SteamLibrary\steamapps\common\VRChat\launch.exe"
    print("→ 启动 VR 端（--vr --osc=9010）")
    subprocess.Popen([exe, "--vr", "--osc=9010:127.0.0.1:9011"])
    for _ in range(90):
        r = subprocess.run(["powershell", "-NoProfile", "-Command",
                            "(Get-Process VRChat -EA 0|Select-Object -First 1).Id"],
                           capture_output=True, text=True).stdout.strip()
        if r and int(r) != 0:
            print(f"✅ VR 端已启动 pid={r}")
            return
        time.sleep(2)
    print("⚠ VR 端启动超时，请检查")


def code(w, digits: str, go_vr: bool = False) -> None:
    digits = "".join(c for c in digits if c.isdigit())
    if len(digits) != 6:
        print(f"验证码应为 6 位，收到 {digits!r}")
        return
    print("1) 点验证码框")
    desk_ui.click(w, *FLD_CODE, wait=0.9)
    print("2) 输入", digits)
    type_into(w, digits)
    time.sleep(0.4)
    print("3) Enter 提交")
    press_enter()
    time.sleep(1.2)

    print("4) 等待登录结果…")
    ok = login_ok()
    if ok:
        print("✅ 登录成功，已进入游戏")
    else:
        print("❌ 未见登录成功（验证码可能过期），重跑 code 再试")
        print("   截图:", desk_ui.shot(w))
        return
    if go_vr:
        switch_to_vr()
    else:
        print("（要切 VR 就加 --vr）")


def main() -> int:
    a = sys.argv[1:]
    if not a:
        print(__doc__)
        return 1
    w = desk_ui.vrc_window()
    print(f"窗口 {w.width}x{w.height}")
    cmd = a[0]
    if cmd == "shot":
        print(desk_ui.shot(w))
    elif cmd == "logout":
        logout(w)
        print(desk_ui.shot(w))
    elif cmd == "prepare":
        user = os.environ.get("VRC_USER", "3559594073@qq.com")
        pwd = os.environ.get("VRC_PASS", "")
        if not pwd:
            print("需要设置环境变量 VRC_PASS（密码）")
            return 1
        prepare(w, user, pwd)
    elif cmd == "code":
        code(w, a[1], go_vr="--vr" in a[2:])
    elif cmd == "finish":
        finish(w, go_vr="--no-vr" not in a[1:], auto="--auto" in a[1:])
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
