"""把动作轨迹（npz/json）连续推给 pilot 的 /pose/trackers。

用途：把 motion.py / Kimodo 生成的动作，实时驱动 GlassVR 的三个 tracker
      （0 = 髋、1 = 左脚、2 = 右脚），从而让 VRChat 里的角色动起来。

用法：
    python motion_to_pilot.py motions/sway.npz --fps 60 --loops 3
    python motion_to_pilot.py motions/sway.npz --fps 30 --hold
    python motion_to_pilot.py motions/sway.npz --dip 0.0     # 调试：每帧打印
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pilot.motion import load_motion  # noqa: E402

BASE = "http://127.0.0.1:5401"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# motion 里的角色名 -> pilot/GlassVR 的 tracker 索引
TRACKER_MAP = {
    "hip": 0,
    "left_foot": 1,
    "right_foot": 2,
    "chest": 3,
    "left_knee": 4,
    "right_knee": 5,
    "left_elbow": 6,
    "right_elbow": 7,
}


def post(path: str, payload: dict) -> dict:
    req = urllib.request.Request(BASE + path, json.dumps(payload).encode(),
                                 {"Content-Type": "application/json"})
    with OPENER.open(req, timeout=5) as r:
        return json.load(r)


def build_frames(motion, offset=(0.0, 0.0, 0.0)) -> dict[int, np.ndarray]:
    out: dict[int, np.ndarray] = {}
    for role, idx in TRACKER_MAP.items():
        j = motion.index_of(role)
        if j is None:
            continue
        out[idx] = motion.positions[:, j, :].astype(np.float32) + np.asarray(offset, dtype=np.float32)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("motion")
    ap.add_argument("--fps", type=float, default=60.0)
    ap.add_argument("--loops", type=int, default=1)
    ap.add_argument("--offset", nargs=3, type=float, default=[0.0, 0.0, 0.0])
    ap.add_argument("--hold", action="store_true", help="播完后保持最后一帧")
    ap.add_argument("--scale", type=float, default=1.0, help="动作幅度倍率（围绕时间均值缩放）")
    ap.add_argument("--verbose", action="store_true")
    ns = ap.parse_args()

    motion = load_motion(ns.motion)
    frames = build_frames(motion, tuple(ns.offset))
    if abs(ns.scale - 1.0) > 1e-6:
        for idx, arr in frames.items():
            mean = arr.mean(axis=0, keepdims=True)
            frames[idx] = (mean + (arr - mean) * ns.scale).astype(np.float32)
    if not frames:
        print("没有可用的 tracker（检查 joints 名称）", file=sys.stderr)
        return 1

    n = motion.frames
    interval = 1.0 / max(1.0, ns.fps)
    print(f"动作 {motion.frames} 帧 / {n / ns.fps:.1f}s，trackers={sorted(frames)}，"
          f"fps={ns.fps}，loops={ns.loops}")

    try:
        for loop in range(max(1, ns.loops)):
            t0 = time.perf_counter()
            for i in range(n):
                payload = {str(idx): [float(f[i][0]), float(f[i][1]), float(f[i][2])]
                           for idx, f in frames.items()}
                post("/pose/trackers", {"positions": payload})
                if ns.verbose and i % 20 == 0:
                    print(f"  loop{loop} frame{i}: {payload}")
                target = t0 + (i + 1) * interval
                sleep = target - time.perf_counter()
                if sleep > 0:
                    time.sleep(sleep)
            print(f"  loop {loop + 1}/{ns.loops} 完成")
    except KeyboardInterrupt:
        print("中断")
        return 130

    if ns.hold:
        last = {idx: f[-1] for idx, f in frames.items()}
        print("保持最后一帧")
        post("/pose/trackers", {"positions": {str(k): [float(v[0]), float(v[1]), float(v[2])] for k, v in last.items()}})

    # 回到直立姿势
    post("/pose/trackers", {"positions": {
        "0": [0.00, 0.94, 0.00], "1": [-0.10, 0.04, 0.00], "2": [0.10, 0.04, 0.00],
        "3": [0.00, 1.20, 0.00], "4": [-0.18, 0.50, 0.00], "5": [0.18, 0.50, 0.00],
        "6": [-0.40, 1.38, 0.00], "7": [0.40, 1.38, 0.00]}})
    print("已回到直立姿势")
    return 0


if __name__ == "__main__":
    sys.exit(main())
