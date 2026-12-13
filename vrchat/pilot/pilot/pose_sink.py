"""GlassVR 姿态输出口：常驻线程按 60Hz 发送 HMD 与 tracker 的姿态。

为什么常驻：GlassVR 的 UDP 输入是"持续流"，停发后值可能保持或回默认，
所以这里维护一份当前状态、每帧重发。

协议（GlassVR）：
    pos: b'pos' + <3d>  (x, y, z)
    rot: b'rot' + <4d>  (w, x, y, z)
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


def euler_to_quat(yaw_deg: float, pitch_deg: float = 0.0, roll_deg: float = 0.0):
    """yaw 绕 Y、pitch 绕 X、roll 绕 Z（顺序 Y→X→Z），返回 (w, x, y, z)。"""
    d = math.pi / 180.0
    hy, hp, hr = yaw_deg * d / 2, pitch_deg * d / 2, roll_deg * d / 2

    # q = q_yaw * q_pitch * q_roll
    cy, sy = math.cos(hy), math.sin(hy)
    cp, sp = math.cos(hp), math.sin(hp)
    cr, sr = math.cos(hr), math.sin(hr)

    qy = (cy, 0.0, sy, 0.0)      # w, x, y, z
    qp = (cp, sp, 0.0, 0.0)
    qr = (cr, 0.0, 0.0, sr)

    def mul(a, b):
        aw, ax, ay, az = a
        bw, bx, by, bz = b
        return (
            aw * bw - ax * bx - ay * by - az * bz,
            aw * bx + ax * bw + ay * bz - az * by,
            aw * by - ax * bz + ay * bw + az * bx,
            aw * bz + ax * by - ay * bx + az * bw,
        )

    return mul(mul(qy, qp), qr)


@dataclass
class HmdState:
    pos: tuple[float, float, float] = (0.0, 1.6, 0.0)
    yaw: float = 0.0
    pitch: float = 0.0
    roll: float = 0.0


@dataclass
class TrackerState:
    rotations: dict[int, tuple[float, float, float, float]] = field(default_factory=dict)
    positions: dict[int, tuple[float, float, float]] = field(default_factory=lambda: {
        0: (0.00, 0.95, 0.00),   # hip
        1: (-0.12, 0.08, 0.00),  # left foot
        2: (0.12, 0.08, 0.00),   # right foot
    })


class PoseSink:
    """常驻 60Hz 发送线程。"""

    def __init__(self, host: str = "127.0.0.1", hmd_port: int = 9100,
                 tracker_ports: list[int] | None = None, rate_hz: float = 60.0) -> None:
        self.host = host
        self.hmd_port = int(hmd_port)
        self.tracker_ports = list(tracker_ports or [])
        self.rate_hz = rate_hz
        self.hmd = HmdState()
        self.trackers = TrackerState()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._sent = 0
        self.jitter_scale = 1.0
        # 只发 HMD、不发 tracker：用于验证"VRChat 是否优先用 SteamVR tracker、
        # 把 OSC tracker 晾在一边"。关掉之后 VRChat 应该改吃 OSC tracker。
        self.trackers_enabled = True

    # ── 生命周期 ────────────────────────────────────────────
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="pose-sink", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1.0)
            self._thread = None

    # ── 控制接口 ────────────────────────────────────────────
    def set_hmd(self, pos=None, yaw=None, pitch=None, roll=None) -> dict:
        if pos is not None:
            self.hmd.pos = (float(pos[0]), float(pos[1]), float(pos[2]))
        if yaw is not None:
            self.hmd.yaw = float(yaw)
        if pitch is not None:
            self.hmd.pitch = float(pitch)
        if roll is not None:
            self.hmd.roll = float(roll)
        return self.status()

    def nudge_hmd(self, yaw=0.0, pitch=0.0, roll=0.0) -> dict:
        """相对转动（度）。"""
        self.hmd.yaw = (self.hmd.yaw + float(yaw) + 180.0) % 360.0 - 180.0
        self.hmd.pitch = max(-85.0, min(85.0, self.hmd.pitch + float(pitch)))
        self.hmd.roll = (self.hmd.roll + float(roll) + 180.0) % 360.0 - 180.0
        return self.status()

    def set_trackers(self, positions=None, rotations=None) -> dict:
        for idx, pos in (positions or {}).items():
            self.trackers.positions[int(idx)] = (float(pos[0]), float(pos[1]), float(pos[2]))
        for idx, q in (rotations or {}).items():
            w, x, y, z = (float(v) for v in q)
            self.trackers.rotations[int(idx)] = (w, x, y, z)
        return self.status()

    def set_jitter(self, scale: float) -> dict:
        self.jitter_scale = max(0.0, min(1.0, float(scale)))
        return self.status()

    def set_trackers_enabled(self, enabled: bool) -> dict:
        self.trackers_enabled = bool(enabled)
        return self.status()

    def status(self) -> dict:
        return {
            "hmd": {
                "pos": list(self.hmd.pos),
                "yaw": round(self.hmd.yaw, 2),
                "pitch": round(self.hmd.pitch, 2),
                "roll": round(self.hmd.roll, 2),
            },
            "trackers": {str(k): list(v) for k, v in self.trackers.positions.items()},
            "tracker_rot": {str(k): list(v) for k, v in self.trackers.rotations.items()},
            "rate_hz": self.rate_hz,
            "jitter_scale": self.jitter_scale,
            "trackers_enabled": self.trackers_enabled,
            "sent": self._sent,
            "running": bool(self._thread and self._thread.is_alive()),
        }

    # ── 内部 ────────────────────────────────────────────────
    def _loop(self) -> None:
        interval = 1.0 / max(1.0, self.rate_hz)
        t_start = time.perf_counter()
        while not self._stop.is_set():
            t0 = time.perf_counter()
            # 微抖：模拟真人头部微动，避免 SteamVR 判定 idle 进入待机
            t = t0 - t_start
            js = self.jitter_scale
            jx = js * (math.sin(t * 1.7) * 0.012 + math.sin(t * 5.3) * 0.004)
            jy = js * (math.sin(t * 2.1 + 1.0) * 0.010 + math.sin(t * 6.1) * 0.003)
            jz = js * (math.sin(t * 1.3 + 2.0) * 0.012 + math.sin(t * 4.7) * 0.004)
            jyaw = js * math.sin(t * 0.9) * 0.5
            jpitch = js * math.sin(t * 1.1 + 0.7) * 0.4
            w, x, y, z = euler_to_quat(self.hmd.yaw + jyaw, self.hmd.pitch + jpitch, self.hmd.roll)
            px, py, pz = self.hmd.pos[0] + jx, self.hmd.pos[1] + jy, self.hmd.pos[2] + jz
            self._sock.sendto(POS_PACKER.pack(b"pos", px, py, pz), (self.host, self.hmd_port))
            self._sock.sendto(ROT_PACKER.pack(b"rot", w, x, y, z), (self.host, self.hmd_port))
            self._sent += 1

            for i, port in enumerate(self.tracker_ports):
                if not self.trackers_enabled:
                    break
                pos = self.trackers.positions.get(i)
                if pos is None:
                    continue
                # 微动：避免 SteamVR 把不动的追踪器判为待机
                tj = 0.004
                jx = math.sin(t * 1.9 + i) * tj + math.sin(t * 5.7 + i) * tj * 0.4
                jy = math.sin(t * 2.3 + i * 2) * tj + math.sin(t * 6.3 + i) * tj * 0.4
                jz = math.sin(t * 1.5 + i * 3) * tj + math.sin(t * 4.9 + i) * tj * 0.4
                self._sock.sendto(POS_PACKER.pack(b"pos", pos[0] + jx, pos[1] + jy, pos[2] + jz), (self.host, port))
                q = self.trackers.rotations.get(i, (1.0, 0.0, 0.0, 0.0))
                self._sock.sendto(ROT_PACKER.pack(b"rot", q[0], q[1], q[2], q[3]), (self.host, port))

            dt = time.perf_counter() - t0
            if dt < interval:
                time.sleep(interval - dt)
