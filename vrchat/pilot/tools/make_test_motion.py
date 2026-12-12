#!/usr/bin/env python
"""生成一段测试用骨骼动画（站立轻微摇摆），用于验证 tracker 数据链。

    python tools/make_test_motion.py            # 写出 .npz
    python tools/make_test_motion.py --walk     # 加一段“往前走”
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

JOINTS = [
    "hip", "chest",
    "left_foot", "right_foot",
    "left_knee", "right_knee",
    "left_elbow", "right_elbow",
]


def build(seconds: float = 2.0, fps: float = 60.0, walk: bool = False) -> dict:
    n = int(seconds * fps)
    t = np.arange(n) / fps

    pos = np.zeros((n, len(JOINTS), 3), dtype=np.float32)
    rot = np.zeros_like(pos)

    sway = 0.02 * np.sin(2 * np.pi * 0.4 * t)      # 轻微左右摆
    bob = 0.01 * np.sin(2 * np.pi * 0.8 * t)       # 轻微起伏
    forward = 0.6 * t if walk else np.zeros_like(t)  # 往前走 0.6 m/s

    idx = {name: i for i, name in enumerate(JOINTS)}

    # 髋（世界坐标，米）
    pos[:, idx["hip"], 0] = sway
    pos[:, idx["hip"], 1] = 0.95 + bob
    pos[:, idx["hip"], 2] = forward

    # 胸
    pos[:, idx["chest"], 0] = sway * 0.8
    pos[:, idx["chest"], 1] = 1.35 + bob
    pos[:, idx["chest"], 2] = forward

    # 双脚（走路时交替前后摆）
    for side, phase in (("left_foot", 0.0), ("right_foot", np.pi)):
        swing = 0.15 * np.sin(2 * np.pi * 1.2 * t + phase) if walk else np.zeros_like(t)
        pos[:, idx[side], 0] = sway + (-0.12 if side == "left_foot" else 0.12)
        pos[:, idx[side], 1] = 0.08 + np.abs(swing) * 0.3
        pos[:, idx[side], 2] = forward + swing

    # 双膝（脚与髋的中点略前）
    for side, foot in (("left_knee", "left_foot"), ("right_knee", "right_foot")):
        pos[:, idx[side], :] = (pos[:, idx["hip"], :] + pos[:, idx[foot], :]) / 2.0
        pos[:, idx[side], 2] += 0.05

    # 双肘（在胸两侧）
    for side, sx in (("left_elbow", -0.2), ("right_elbow", 0.2)):
        pos[:, idx[side], 0] = sway * 0.8 + sx
        pos[:, idx[side], 1] = 1.25 + bob
        pos[:, idx[side], 2] = forward + 0.1

    return {"positions": pos, "rotations": rot, "joints": np.array(JOINTS)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=2.0)
    ap.add_argument("--fps", type=float, default=60.0)
    ap.add_argument("--walk", action="store_true")
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    data = build(args.seconds, args.fps, args.walk)
    name = args.out or (str(ROOT / "motions" / ("walk.npz" if args.walk else "sway.npz")))
    Path(name).parent.mkdir(parents=True, exist_ok=True)
    np.savez(name, **data)
    print(f"已写出 {name}  帧数={data['positions'].shape[0]}  关节={len(JOINTS)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
