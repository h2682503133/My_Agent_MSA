#!/usr/bin/env python
"""tracker 标定探针：按指定编号/坐标推静态姿态，用于人工确认角色映射。

    python tools/tracker_probe.py --set hip=1,chest=2,lf=3,rf=4 --seconds 5
    python tools/tracker_probe.py --sweep 1 --seconds 3      # 只动 1 号，观察哪块身体动
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pilot import osc  # noqa: E402

# 一个保守的“站立”姿态（世界坐标，米；原点在地面）
POSE = {
    "hip": (0.00, 0.95, 0.00),
    "chest": (0.00, 1.35, 0.02),
    "left_foot": (-0.12, 0.08, 0.00),
    "right_foot": (0.12, 0.08, 0.00),
    "left_knee": (-0.12, 0.50, 0.05),
    "right_knee": (0.12, 0.50, 0.05),
    "left_elbow": (-0.22, 1.20, 0.10),
    "right_elbow": (0.22, 1.20, 0.10),
}

ALIASES = {
    "hip": "hip", "pelvis": "hip",
    "chest": "chest", "spine": "chest",
    "lf": "left_foot", "left_foot": "left_foot",
    "rf": "right_foot", "right_foot": "right_foot",
    "lk": "left_knee", "left_knee": "left_knee",
    "rk": "right_knee", "right_knee": "right_knee",
    "le": "left_elbow", "left_elbow": "left_elbow",
    "re": "right_elbow", "right_elbow": "right_elbow",
}


def parse_set(spec: str) -> dict[int, tuple[float, float, float]]:
    """解析 "hip=1,chest=2" → {1: POSE[hip], 2: POSE[chest]}"""
    out: dict[int, tuple[float, float, float]] = {}
    if not spec:
        return out
    for part in spec.split(","):
        if not part.strip():
            continue
        name, _, idx = part.partition("=")
        role = ALIASES.get(name.strip().lower())
        if role is None:
            raise ValueError(f"未知部位: {name}")
        out[int(idx)] = POSE[role]
    return out


def send_pose(mapping: dict[int, tuple[float, float, float]], seconds: float, fps: float = 30.0,
              offset: tuple[float, float, float] = (0.0, 0.0, 0.0),
              yaw_deg: float = 0.0) -> None:
    import math

    ox, oy, oz = offset
    cos_y, sin_y = math.cos(math.radians(yaw_deg)), math.sin(math.radians(yaw_deg))
    frames = int(max(1, seconds * fps))
    interval = 1.0 / fps
    for _ in range(frames):
        t0 = time.perf_counter()
        for idx, (x, y, z) in mapping.items():
            rx = x * cos_y - z * sin_y + ox
            rz = x * sin_y + z * cos_y + oz
            osc.send(f"/tracking/trackers/{idx}/position", float(rx), float(y + oy), float(rz))
            osc.send(f"/tracking/trackers/{idx}/rotation", 0.0, 0.0, 0.0)
        dt = time.perf_counter() - t0
        if dt < interval:
            time.sleep(interval - dt)


def zero_all() -> None:
    for idx in range(1, 9):
        osc.send(f"/tracking/trackers/{idx}/position", 0.0, 0.0, 0.0)
        osc.send(f"/tracking/trackers/{idx}/rotation", 0.0, 0.0, 0.0)


def main() -> int:
    import os
    if os.environ.get("VRC_PILOT_ALLOW_TRACKING", "") not in {"1", "true", "yes"}:
        print("tracking 输出已禁用；确认要驱动 FBT 时先设置 VRC_PILOT_ALLOW_TRACKING=1")
        return 2

    ap = argparse.ArgumentParser()
    ap.add_argument("--set", default="", help="角色=编号，例如 hip=1,chest=2,lf=3,rf=4")
    ap.add_argument("--sweep", type=int, default=0, help="只让这个编号左右扫动")
    ap.add_argument("--seconds", type=float, default=5.0)
    ap.add_argument("--zero", action="store_true", help="把所有 tracker 归零后退出")
    ap.add_argument("--offset-y", type=float, default=0.0, help="全局 Y 偏移（米）")
    ap.add_argument("--offset-x", type=float, default=0.0)
    ap.add_argument("--offset-z", type=float, default=0.0)
    ap.add_argument("--yaw", type=float, default=0.0, help="整体偏航（度）")
    args = ap.parse_args()

    if args.zero:
        zero_all()
        print("已归零")
        return 0

    if args.sweep:
        idx = args.sweep
        base_y = POSE["hip"][1]
        print(f"扫动 tracker {idx}（左右 ±0.4m，{args.seconds}s）", flush=True)
        steps = int(args.seconds * 30)
        for i in range(steps):
            x = 0.4 * (1 if (i // 15) % 2 == 0 else -1)
            osc.send(f"/tracking/trackers/{idx}/position", x, base_y, 0.0)
            osc.send(f"/tracking/trackers/{idx}/rotation", 0.0, 0.0, 0.0)
            time.sleep(1 / 30)
        zero_all()
        print("完成")
        return 0

    mapping = parse_set(args.set)
    if not mapping:
        print("需要 --set 或 --sweep 或 --zero")
        return 1
    print(f"推送 {sorted(mapping)} 静态姿态 {args.seconds}s", flush=True)
    send_pose(mapping, args.seconds,
              offset=(args.offset_x, args.offset_y, args.offset_z), yaw_deg=args.yaw)
    zero_all()
    print("完成（已归零）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
