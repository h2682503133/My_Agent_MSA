"""虚拟 Xbox 手柄（ViGEmBus）——用来在 VRChat 里操作菜单。

为什么需要它：
  VRChat 的 VR 菜单只能用手柄激光点，而我们的 GlassVR 控制器没有可见激光、
  鼠标在 VR 镜像窗口又不起作用。VRChat 从 2022 年起支持手柄，并提供了
  "摇杆控制的虚拟鼠标光标"，所以只要给它一个虚拟 Xbox 手柄，菜单就能用
  摇杆移动、用 A 键点击 —— 全程不需要真实鼠标。

用法（常驻进程，UDP 控制）：
    python tools/vpad.py            # 创建手柄并监听 127.0.0.1:5410

控制协议（JSON，一行一个 UDP 包）：
    {"lx":1.0,"ly":0.0}     左摇杆 -1..1（VRChat 用它移动虚拟光标）
    {"rx":0.0,"ry":0.0}     右摇杆
    {"a":1} / {"a":0}       A 键按下/松开（光标下的按钮）
    {"b":1}                 B 键
    {"lt":255} / {"rt":255} 扳机
    {"stop":1}              退出
"""

from __future__ import annotations

import json
import socket
import sys
import time

try:
    import vgamepad as vg
except ImportError:
    sys.exit("需要 vgamepad：pip install --index-url https://pypi.org/simple vgamepad")

PORT = 5410


def clamp(v: float) -> float:
    return max(-1.0, min(1.0, float(v)))


def main() -> int:
    pad = vg.VX360Gamepad()
    pad.reset()
    pad.update()
    print("虚拟 Xbox 手柄已创建；监听 127.0.0.1:%d" % PORT, flush=True)

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", PORT))
    sock.settimeout(0.5)

    state = {"lx": 0.0, "ly": 0.0, "rx": 0.0, "ry": 0.0, "a": 0, "b": 0, "x": 0, "y": 0,
             "start": 0, "back": 0, "lt": 0, "rt": 0,
             "du": 0, "dd": 0, "dl": 0, "dr": 0}
    last = time.time()
    while True:
        try:
            data, _ = sock.recvfrom(2048)
        except socket.timeout:
            continue
        try:
            cmd = json.loads(data.decode("utf-8", "replace") or "{}")
        except json.JSONDecodeError:
            continue
        if cmd.get("stop"):
            print("收到 stop，退出", flush=True)
            return 0

        for k in ("lx", "ly", "rx", "ry"):
            if k in cmd:
                state[k] = clamp(cmd[k])
        for k in ("a", "b", "x", "y", "start", "back", "du", "dd", "dl", "dr"):
            if k in cmd:
                state[k] = 1 if cmd[k] else 0
        for k in ("lt", "rt"):
            if k in cmd:
                state[k] = max(0, min(255, int(cmd[k])))

        # vgamepad 的 y 轴向上为正，XInput 的 Y 向上为正，这里保持一致
        pad.left_joystick_float(x_value_float=state["lx"], y_value_float=state["ly"])
        pad.right_joystick_float(x_value_float=state["rx"], y_value_float=state["ry"])
        pad.left_trigger(value=state["lt"])
        pad.right_trigger(value=state["rt"])
        if state["a"]:
            pad.press_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_A)
        else:
            pad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_A)
        if state["b"]:
            pad.press_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_B)
        else:
            pad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_B)
        if state["x"]:
            pad.press_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_X)
        else:
            pad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_X)
        if state["y"]:
            pad.press_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_Y)
        else:
            pad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_Y)
        if state["start"]:
            pad.press_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_START)
        else:
            pad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_START)
        if state["back"]:
            pad.press_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_BACK)
        else:
            pad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_BACK)
        for key, btn in (("du", vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_UP),
                         ("dd", vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_DOWN),
                         ("dl", vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_LEFT),
                         ("dr", vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT)):
            if state[key]:
                pad.press_button(button=btn)
            else:
                pad.release_button(button=btn)
        pad.update()
        last = time.time()
        print("apply " + json.dumps(state), flush=True)


if __name__ == "__main__":
    sys.exit(main())
