#!/usr/bin/env python
"""视觉后台循环 + 保守闭环自检（不需要 VRChat）。"""

from __future__ import annotations

import sys
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pilot import osc  # noqa: E402
from pilot.autopilot import Autopilot, decide  # noqa: E402
from pilot.vision_worker import VisionWorker  # noqa: E402

FAILS = []
CHECKS = 0


def check(name, cond, extra=""):
    global CHECKS
    CHECKS += 1
    if cond:
        print(f"  ok    {name}")
    else:
        FAILS.append(name)
        print(f"  FAIL  {name} {extra}")


class FakeFrames:
    def __init__(self):
        self.frame = object()
        self.ts = 1.0
        self.n = 0

    def latest(self):
        return self.frame, self.ts


class FakePerception:
    def __init__(self, d):
        self.d = d

    def as_dict(self):
        return dict(self.d)


class FakeAggregator:
    def __init__(self):
        self.steps = 0
        self.perception = FakePerception({"ts": 0.0, "ttc": None, "lateral_bias": 0.0, "free": {}})
        self.timings = {}
        self.errors = {}

    def step(self, frame):
        self.steps += 1
        self.perception = FakePerception({"ts": 1.0 + self.steps, "ttc": None,
                                          "lateral_bias": 0.0, "free": {"center": 0.8}})
        return self.perception


print("=== VisionWorker：抓帧与视觉解耦 / 同帧跳过 / 缓存 ===")
fr = FakeFrames()
agg = FakeAggregator()
w = VisionWorker(fr, agg, fps=15)
r1 = w.step()
check("第一次处理", agg.steps == 1 and r1 is not None)
r2 = w.step()
check("同帧跳过", agg.steps == 1 and w.skipped == 1)
fr.ts = 2.0
r3 = w.step()
check("新帧处理", agg.steps == 2)
fr.ts = 2.0
r4 = w.step(force=True)
check("force 强制重算", agg.steps == 3)
check("latest 返回缓存", w.latest().get("ts") == 1.0 + agg.steps, repr(w.latest()))
check("状态含 frames_seen", w.status().get("frames_seen") == 3, repr(w.status()))

print("\n=== decide：保守规则 ===")
cfg = types.SimpleNamespace(ttc_stop=1.2, lateral_turn=0.3, free_forward=0.6,
                            forward_speed=0.6, turn_speed=0.5, turn_sign=1.0,
                            stale_seconds=0.8, enabled=False, tick_hz=10.0)
now = 100.0
check("无感知 → 停", decide(None, cfg, now)["action"] == "stop")
check("过期 → 停", decide({"ts": 90.0, "free": {"center": 1}}, cfg, now)["reason"] == "stale_perception")
d = decide({"ts": now, "ttc": 0.8, "lateral_bias": 0.9, "free": {"center": 1}}, cfg, now)
check("TTC 小优先停（压过转向）", d["action"] == "stop" and d["vertical"] == 0, repr(d))
d = decide({"ts": now, "ttc": 5.0, "lateral_bias": 0.5, "free": {"center": 1}}, cfg, now)
check("右偏 → 向右小转", d["action"] == "turn_right" and d["look"] > 0, repr(d))
d = decide({"ts": now, "ttc": 5.0, "lateral_bias": -0.5, "free": {"center": 1}}, cfg, now)
check("左偏 → 向左小转", d["action"] == "turn_left" and d["look"] < 0, repr(d))
d = decide({"ts": now, "ttc": 5.0, "lateral_bias": 0.0, "free": {"center": 0.7}}, cfg, now)
check("中央自由 → 前进", d["action"] == "forward" and d["vertical"] == 0.6, repr(d))
d = decide({"ts": now, "ttc": 5.0, "lateral_bias": 0.0,
            "free": {"left": 0.2, "center": 0.2, "right": 0.9}}, cfg, now)
check("中央堵但右边空 → 右转", d["action"] == "turn_free" and d["look"] > 0, repr(d))
d = decide({"ts": now, "ttc": 5.0, "lateral_bias": 0.0,
            "free": {"left": 0.1, "center": 0.1, "right": 0.1}}, cfg, now)
check("全堵 → 停", d["action"] == "stop" and d["vertical"] == 0, repr(d))

print("\n=== Autopilot：默认关 / 开启发轴 / 关闭归零 ===")
sent = []
_orig_send = osc.send
osc.send = lambda addr, *args, **kwargs: sent.append((addr, args))
try:
    ap = Autopilot(cfg=cfg, perception_provider=lambda: {
        "ts": time.time(), "ttc": 5.0, "lateral_bias": 0.0, "free": {"center": 0.9}})
    check("默认关闭", ap.enabled is False)
    ap.start()
    time.sleep(0.15)
    check("关闭时不发轴", not any(a in ("/input/Vertical", "/input/LookHorizontal")
                                   for a, _ in sent), repr(sent))
    ap.set_enabled(True)
    time.sleep(0.3)
    vert = [a for a, _ in sent if a == "/input/Vertical" and _[0] != 0.0]
    check("开启后发前进轴", bool(vert), repr(sent[-10:]))
    check("状态为 forward", ap.status().get("action") == "forward", repr(ap.status()))
    ap.set_enabled(False)
    check("关闭后立即归零",
          sent[-2:] == [("/input/Vertical", (0.0,)), ("/input/LookHorizontal", (0.0,))],
          repr(sent[-4:]))
    ap.stop()
finally:
    osc.send = _orig_send

print()
if FAILS:
    print(f"FAILED {len(FAILS)}: {FAILS}")
    raise SystemExit(1)
print(f"ALL OK — {CHECKS} checks passed")
