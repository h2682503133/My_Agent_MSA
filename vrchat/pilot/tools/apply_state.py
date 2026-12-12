"""把 poses/states.json 里的某个状态推给正在运行的 pilot。

用法：
    python tools/apply_state.py sit                  # 应用坐姿，保持到 Ctrl+C
    python tools/apply_state.py sit --hold 5         # 保持 5 秒后自动断开保持
    python tools/apply_state.py sit_chair --url http://127.0.0.1:5401

原理：每 100 ms 重发一次 HMD + 8 个 tracker 的位姿。
（pilot 的 PoseSink 以 60 Hz 输出，重发是为了让 SteamVR 不进入待机。）
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATES = ROOT / "poses" / "states.json"

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def post(url: str, payload: dict) -> dict:
    req = urllib.request.Request(
        url, json.dumps(payload).encode("utf-8"),
        {"Content-Type": "application/json"})
    with OPENER.open(req, timeout=5) as r:
        return json.load(r)


def load_state(name: str) -> dict:
    data = json.loads(STATES.read_text(encoding="utf-8"))
    states = data.get("states", data)
    if name not in states:
        raise SystemExit(f"没有这个状态: {name}（可选: {', '.join(states)}）")
    return states[name]


def apply_once(base: str, state: dict) -> None:
    hmd = state["hmd"]
    post(base + "/pose/hmd", {
        "pos": hmd["pos"],
        "yaw": hmd.get("yaw", 0.0),
        "pitch": hmd.get("pitch", 0.0),
        "roll": hmd.get("roll", 0.0),
    })
    payload = {"positions": {str(k): v for k, v in state["trackers"].items()}}
    rots = state.get("rotations") or {}
    if rots:
        payload["rotations"] = {str(k): v for k, v in rots.items()}
    post(base + "/pose/trackers", payload)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("state", help="状态名：stand/sit/sit_chair/crouch/kneel/lie")
    ap.add_argument("--url", default="http://127.0.0.1:5401")
    ap.add_argument("--hold", type=float, default=0.0,
                    help="保持秒数；0 表示一直发到 Ctrl+C")
    ap.add_argument("--interval", type=float, default=0.1)
    args = ap.parse_args()

    base = args.url.rstrip("/")
    state = load_state(args.state)
    print(f"[state] {args.state} ({state.get('label', '')}) -> {base}")

    deadline = time.time() + args.hold if args.hold > 0 else None
    try:
        while True:
            apply_once(base, state)
            if deadline is not None and time.time() >= deadline:
                break
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\n[state] 停止推送（pilot 会保持最后一次位姿）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
