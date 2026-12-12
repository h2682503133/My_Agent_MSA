"""vrc-hmd 控制端：往共享内存写 HMD 姿态。

用法（命令行）：
    python control.py status
    python control.py set yaw 30          # 累加偏航（度）
    python control.py set pitch -10
    python control.py pos 0 1.6 0
    python control.py reset

被其它程序调用（例如 vrc-pilot）时用 set_pose()/nudge()。

共享内存布局必须与 driver/shared_pose.h 一致：
    uint32 seq; float px,py,pz; float qx,qy,qz,qw; uint32 connected; uint32 pad
共 40 字节。
"""

from __future__ import annotations

import argparse
import math
import mmap
import struct
import sys
import time

SHM_NAME = "vrc_hmd_pose_v1"
SHM_SIZE = 40
FMT = "<I3f4fII"          # seq, pos(3), quat(4), connected, pad
DEFAULT_POS = (0.0, 1.6, 0.0)


def open_shm() -> mmap.mmap:
    """连接驱动创建的共享内存（不存在时创建，驱动会连同一个名字）。"""
    return mmap.mmap(-1, SHM_SIZE, tagname=SHM_NAME)


def _read(mm: mmap.mmap):
    mm.seek(0)
    seq, px, py, pz, qx, qy, qz, qw, connected, _pad = struct.unpack(FMT, mm.read(SHM_SIZE))
    return dict(seq=seq, pos=(px, py, pz), quat=(qx, qy, qz, qw), connected=connected)


def _write(mm: mmap.mmap, pos, quat, connected=1) -> None:
    seq = (int(time.time() * 1000) & 0xFFFFFFFF)
    mm.seek(0)
    mm.write(struct.pack(FMT, seq, pos[0], pos[1], pos[2],
                         quat[0], quat[1], quat[2], quat[3], connected, 0))


def euler_to_quat(yaw_deg: float, pitch_deg: float = 0.0, roll_deg: float = 0.0):
    """Y-X-Z 顺序（与常用约定一致）：返回 (x, y, z, w)。"""
    d2r = math.pi / 180.0
    yaw, pitch, roll = yaw_deg * d2r, pitch_deg * d2r, roll_deg * d2r
    cy, sy = math.cos(yaw / 2), math.sin(yaw / 2)
    cp, sp = math.cos(pitch / 2), math.sin(pitch / 2)
    cr, sr = math.cos(roll / 2), math.sin(roll / 2)
    x = sr * cp * cy - cr * sp * sy
    y = cr * sp * cy + sr * cp * sy
    z = cr * cp * sy - sr * sp * cy
    w = cr * cp * cy + sr * sp * sy
    return (x, y, z, w)


def quat_to_euler(q):
    x, y, z, w = q
    sinr = 2 * (w * x + y * z)
    cosr = 1 - 2 * (x * x + y * y)
    roll = math.atan2(sinr, cosr)
    sinp = max(-1.0, min(1.0, 2 * (w * y - z * x)))
    pitch = math.asin(sinp)
    siny = 2 * (w * z + x * y)
    cosy = 1 - 2 * (y * y + z * z)
    yaw = math.atan2(siny, cosy)
    return (math.degrees(yaw), math.degrees(pitch), math.degrees(roll))


def set_pose(pos=DEFAULT_POS, yaw=0.0, pitch=0.0, roll=0.0, mm=None) -> dict:
    own = mm is None
    mm = mm or open_shm()
    try:
        _write(mm, pos, euler_to_quat(yaw, pitch, roll))
        return dict(pos=pos, yaw=yaw, pitch=pitch, roll=roll)
    finally:
        if own:
            mm.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["status", "set", "pos", "reset"])
    ap.add_argument("args", nargs="*")
    ns = ap.parse_args()

    mm = open_shm()
    try:
        cur = _read(mm)
        yaw, pitch, roll = quat_to_euler(cur["quat"])
        pos = cur["pos"]

        if ns.action == "status":
            print("connected=%d pos=(%.2f, %.2f, %.2f) yaw=%.1f pitch=%.1f roll=%.1f"
                  % (cur["connected"], pos[0], pos[1], pos[2], yaw, pitch, roll))
        elif ns.action == "set":
            axis, value = ns.args[0], float(ns.args[1])
            if axis == "yaw":
                yaw += value
            elif axis == "pitch":
                pitch += value
            elif axis == "roll":
                roll += value
            else:
                print("未知轴:", axis)
                return 1
            _write(mm, pos, euler_to_quat(yaw, pitch, roll))
            print("yaw=%.1f pitch=%.1f roll=%.1f" % (yaw, pitch, roll))
        elif ns.action == "pos":
            pos = tuple(float(x) for x in ns.args[:3])
            _write(mm, pos, euler_to_quat(yaw, pitch, roll))
            print("pos=", pos)
        elif ns.action == "reset":
            _write(mm, DEFAULT_POS, euler_to_quat(0, 0, 0))
            print("已重置")
    finally:
        mm.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
