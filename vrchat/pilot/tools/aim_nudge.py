"""按度数微调右手（默认）朝向/位置，用于人工引导瞄准。

用法：
    python aim_nudge.py --yaw +2 --pitch -1
    python aim_nudge.py --x +0.05 --y +0.02 --z -0.05
    python aim_nudge.py --show
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request

BASE = "http://127.0.0.1:5401"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def call(path: str, payload: dict | None = None) -> dict:
    if payload is None:
        with OPENER.open(BASE + path, timeout=5) as r:
            return json.load(r)
    req = urllib.request.Request(BASE + path, json.dumps(payload).encode(), {"Content-Type": "application/json"})
    with OPENER.open(req, timeout=5) as r:
        return json.load(r)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hand", default="right")
    ap.add_argument("--yaw", type=float, default=0.0)
    ap.add_argument("--pitch", type=float, default=0.0)
    ap.add_argument("--x", type=float, default=0.0)
    ap.add_argument("--y", type=float, default=0.0)
    ap.add_argument("--z", type=float, default=0.0)
    ap.add_argument("--setpos", nargs=3, type=float, metavar=("X", "Y", "Z"))
    ap.add_argument("--show", action="store_true")
    ns = ap.parse_args()

    st = call("/controller")
    h = st["hands"][ns.hand]
    if ns.show:
        print(f"{ns.hand}: pos={h['pos']} yaw={h['yaw']} pitch={h['pitch']}")
        return 0

    pos = None
    if ns.setpos:
        pos = list(ns.setpos)
    elif ns.x or ns.y or ns.z:
        pos = [h["pos"][0] + ns.x, h["pos"][1] + ns.y, h["pos"][2] + ns.z]

    payload = {"hand": ns.hand, "yaw": h["yaw"] + ns.yaw, "pitch": h["pitch"] + ns.pitch}
    if pos:
        payload["pos"] = pos
    out = call("/controller/pose", payload)["hands"][ns.hand]
    print(f"{ns.hand}: pos={out['pos']} yaw={out['yaw']} pitch={out['pitch']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
