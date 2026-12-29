#!/usr/bin/env python
"""对运行中的 pilot 采样 /vision 指标，用于 P2/P3 真机校准。

用法（pilot 已启动、VRChat 世界已加载）：
    python tools/vision_calibrate.py --seconds 6
    python tools/vision_calibrate.py --drive turn --seconds 6
    python tools/vision_calibrate.py --drive forward --seconds 8
    python tools/vision_calibrate.py --host 127.0.0.1 --port 5401 --drive all

输出：ttc / lateral_bias / pitch_deg / free（left,center,right）的采样数、
min/median/max；pitch 与 bias 的抖动（std/|mean|，即相对抖动）。
"""

from __future__ import annotations

import argparse
import json
import statistics
import threading
import time
import urllib.request

DEFAULT_BASE = "http://127.0.0.1:5401"


def _get(base: str, path: str, timeout: float = 4.0):
    with urllib.request.urlopen(base + path, timeout=timeout) as r:
        return json.loads(r.read())


def _post(base: str, path: str, obj: dict, timeout: float = 10.0):
    data = json.dumps(obj).encode("utf-8")
    req = urllib.request.Request(base + path, data=data,
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _drive(base: str, mode: str) -> None:
    if mode in ("turn", "all"):
        _post(base, "/axis", {"axis": "input/LookHorizontal", "value": 1.0, "seconds": 0.8})
        _post(base, "/axis", {"axis": "input/LookHorizontal", "value": -1.0, "seconds": 0.8})
    if mode in ("forward", "all"):
        _post(base, "/axis", {"axis": "input/Vertical", "value": 1.0, "seconds": 1.2})


def _stats(values):
    if not values:
        return None
    return {
        "n": len(values),
        "min": round(min(values), 3),
        "median": round(statistics.median(values), 3),
        "max": round(max(values), 3),
    }


def _jitter(values):
    if len(values) < 2:
        return None
    mean = statistics.fmean(values)
    if abs(mean) < 1e-9:
        return None
    return round(statistics.pstdev(values) / abs(mean), 3)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=5401)
    ap.add_argument("--seconds", type=float, default=6.0)
    ap.add_argument("--rate", type=float, default=10.0)
    ap.add_argument("--drive", choices=("none", "turn", "forward", "all"), default="none",
                    help="顺便驱动 pilot /axis 制造运动（默认只采样）")
    args = ap.parse_args()
    base = f"http://{args.host}:{args.port}"

    try:
        _get(base, "/health")
    except Exception as exc:  # noqa: BLE001
        print(f"pilot 不可达 {base}: {exc}")
        return 2

    samples: list[dict] = []
    stop = threading.Event()

    def poll():
        interval = 1.0 / max(1.0, args.rate)
        while not stop.is_set():
            try:
                p = _get(base, "/vision").get("perception") or {}
                if "ts" in p:
                    samples.append(p)
            except Exception:
                pass
            stop.wait(interval)

    th = threading.Thread(target=poll, daemon=True)
    th.start()
    if args.drive != "none":
        _drive(base, args.drive)
    remain = args.seconds - (3.4 if args.drive == "all" else 2.0 if args.drive != "none" else 0.0)
    if remain > 0:
        time.sleep(remain)
    else:
        time.sleep(max(0.2, 0.2 * args.seconds))
    stop.set()
    th.join(timeout=1.0)

    ttcs = [s["ttc"] for s in samples if s.get("ttc") is not None]
    biases = [float(s.get("lateral_bias", 0.0)) for s in samples]
    pitches = [float(s["pitch_deg"]) for s in samples if s.get("pitch_deg") is not None]
    frees = [s.get("free") or {} for s in samples]

    print(f"samples={len(samples)}  ttc_n={len(ttcs)}  pitch_n={len(pitches)}")
    print("ttc   :", _stats(ttcs))
    print("bias  :", _stats(biases), " jitter:", _jitter(biases))
    print("pitch :", _stats(pitches), " jitter:", _jitter(pitches))
    for side in ("left", "center", "right"):
        vals = [float(f.get(side)) for f in frees if f.get(side) is not None]
        print(f"free.{side:6s}:", _stats(vals))

    # 简单判定：运动驱动时应该有 TTC 或 bias 响应
    ok = bool(samples)
    if args.drive == "forward":
        ok = ok and len(ttcs) > 0
    if args.drive == "turn":
        ok = ok and bool(biases) and (max(biases) - min(biases)) > 0.05
    print("RESULT:", "OK" if ok else "PARTIAL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
