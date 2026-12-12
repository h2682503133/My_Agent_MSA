"""GlassVR 控制器输出：每帧发送 位置/旋转/按键。

协议（HTC Vive 手柄，tag 'ive'）：
    pos: b'pos' + <3d>
    rot: b'rot' + <4d>  (w,x,y,z)
    ive: b'ive' + <6?3d>  system,grip,select,trigger_btn,touch_btn,touch_cap,
                          trigger,touch_x,touch_y

右手默认端口 9001，左手 9002（GlassVR 设置里可改）。
"""

from __future__ import annotations

import math
import socket
import struct
import threading
import time
from dataclasses import dataclass, field

POS_PACKER = struct.Struct("<3s3d")
ROT_PACKER = struct.Struct("<3s4d")
VIVE_PACKER = struct.Struct("<3s6?3d")
ITC_PACKER = struct.Struct("<3s8?4d")
IDX_PACKER = struct.Struct("<3s12?8d")


def _quat_yaw_pitch(yaw_deg: float, pitch_deg: float = 0.0, roll_deg: float = 0.0):
    d = math.pi / 180.0
    hy, hp, hr = yaw_deg * d / 2, pitch_deg * d / 2, roll_deg * d / 2
    cy, sy = math.cos(hy), math.sin(hy)
    cp, sp = math.cos(hp), math.sin(hp)
    cr, sr = math.cos(hr), math.sin(hr)

    def mul(a, b):
        aw, ax, ay, az = a
        bw, bx, by, bz = b
        return (
            aw * bw - ax * bx - ay * by - az * bz,
            aw * bx + ax * bw + ay * bz - az * by,
            aw * by - ax * bz + ay * bw + az * bx,
            aw * bz + ax * by - ay * bx + az * bw,
        )

    return mul(mul((cy, 0.0, sy, 0.0), (cp, sp, 0.0, 0.0)), (cr, 0.0, 0.0, sr))


@dataclass
class HandState:
    pos: tuple[float, float, float] = (0.25, 1.20, 0.30)
    yaw: float = 0.0
    pitch: float = -20.0
    roll: float = 0.0
    buttons: dict[str, float] = field(default_factory=lambda: {
        # vive 风格
        "system": 0.0, "grip": 0.0, "select": 0.0, "trigger_btn": 0.0,
        "touch_btn": 0.0, "touch_cap": 0.0, "trigger": 0.0,
        # touch 风格（a_x = X/A，b_y = Y/B）
        "a_x": 0.0, "a_x_cap": 0.0, "b_y": 0.0, "b_y_cap": 0.0,
        "trigger_cap": 0.0, "joy_btn": 0.0, "joy_cap": 0.0,
    })


class ControllerSink:
    def __init__(self, host: str = "127.0.0.1", right_port: int = 9001,
                 left_port: int = 9002, rate_hz: float = 60.0,
                 controller_type: str = "vive") -> None:
        self.host = host
        self.ports = {"right": int(right_port), "left": int(left_port)}
        self.rate_hz = rate_hz
        self.controller_type = str(controller_type).lower()
        self.hands = {"right": HandState(), "left": HandState(pos=(-0.25, 1.20, 0.30))}
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._sent = 0

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="controller-sink", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1.0)
            self._thread = None

    # ── 控制接口 ────────────────────────────────────────────
    def set_pose(self, hand: str = "right", pos=None, yaw=None, pitch=None, roll=None) -> dict:
        h = self.hands.get(hand) or self.hands["right"]
        if pos is not None:
            h.pos = (float(pos[0]), float(pos[1]), float(pos[2]))
        if yaw is not None:
            h.yaw = float(yaw)
        if pitch is not None:
            h.pitch = float(pitch)
        if roll is not None:
            h.roll = float(roll)
        return self.status()

    def set_trigger(self, hand: str, value: float) -> dict:
        h = self.hands.get(hand) or self.hands["right"]
        v = max(0.0, min(1.0, float(value)))
        h.buttons["trigger"] = v
        h.buttons["trigger_cap"] = 1.0 if v > 0.01 else 0.0
        return self.status()

    def press(self, hand: str, button: str, seconds: float = 0.15) -> dict:
        h = self.hands.get(hand) or self.hands["right"]
        alias = {"a": "a_x", "x": "a_x", "b": "b_y", "y": "b_y", "menu": "b_y",
                 "trigger_btn": "trigger", "trigger": "trigger"}
        button = alias.get(button, button)
        key = button if button in h.buttons else "trigger_btn"
        h.buttons[key] = 1.0
        if key == "trigger":
            h.buttons["trigger"] = 1.0
            h.buttons["trigger_cap"] = 1.0
        t = threading.Timer(max(0.02, seconds), lambda: self._release(hand, key))
        t.daemon = True
        t.start()
        return self.status()

    def _release(self, hand: str, key: str) -> None:
        h = self.hands.get(hand) or self.hands["right"]
        h.buttons[key] = 0.0
        if key == "trigger":
            h.buttons["trigger"] = 0.0
            h.buttons["trigger_cap"] = 0.0

    def status(self) -> dict:
        return {
            "hands": {
                name: {
                    "pos": [round(v, 3) for v in h.pos],
                    "yaw": round(h.yaw, 1),
                    "pitch": round(h.pitch, 1),
                    "roll": round(h.roll, 1),
                    "buttons": {k: int(v) for k, v in h.buttons.items()},
                }
                for name, h in self.hands.items()
            },
            "ports": dict(self.ports),
            "controller_type": self.controller_type,
            "sent": self._sent,
            "running": bool(self._thread and self._thread.is_alive()),
        }

    # ── 内部 ────────────────────────────────────────────────
    def _loop(self) -> None:
        interval = 1.0 / max(1.0, self.rate_hz)
        while not self._stop.is_set():
            t0 = time.perf_counter()
            for name, h in self.hands.items():
                port = self.ports[name]
                w, x, y, z = _quat_yaw_pitch(h.yaw, h.pitch, h.roll)
                self._sock.sendto(POS_PACKER.pack(b"pos", *h.pos), (self.host, port))
                self._sock.sendto(ROT_PACKER.pack(b"rot", w, x, y, z), (self.host, port))
                b = h.buttons
                if self.controller_type in ("index", "knuckles", "valve"):
                    self._sock.sendto(IDX_PACKER.pack(
                        b"idx",
                        b["a_x"] > 0.5, b["b_y"] > 0.5, b["system"] > 0.5,
                        b["joy_btn"] > 0.5, b["trigger"] > 0.5,
                        b["a_x_cap"] > 0.5, b["b_y_cap"] > 0.5, b["system"] > 0.5,
                        b["joy_cap"] > 0.5, b["trigger_cap"] > 0.5, b["touch_cap"] > 0.5, b["grip"] > 0.5,
                        0.0, 0.0, 0.0, 0.0,
                        b["trigger"], 0.0, b["grip"], b["grip"],
                    ), (self.host, port))
                elif self.controller_type in ("touch", "oculus_touch", "oculus"):
                    self._sock.sendto(ITC_PACKER.pack(
                        b"itc",
                        b["system"] > 0.5,
                        b["a_x"] > 0.5, b["a_x_cap"] > 0.5,
                        b["b_y"] > 0.5, b["b_y_cap"] > 0.5,
                        b["trigger_cap"] > 0.5,
                        b["joy_btn"] > 0.5, b["joy_cap"] > 0.5,
                        b["trigger"], b["grip"], 0.0, 0.0,
                    ), (self.host, port))
                else:
                    self._sock.sendto(VIVE_PACKER.pack(
                        b"ive",
                        b["system"] > 0.5, b["grip"] > 0.5, b["select"] > 0.5,
                        b["trigger_btn"] > 0.5, b["touch_btn"] > 0.5, b["touch_cap"] > 0.5,
                        b["trigger"], 0.0, 0.0,
                    ), (self.host, port))
            self._sent += 1
            dt = time.perf_counter() - t0
            if dt < interval:
                time.sleep(interval - dt)
