#!/usr/bin/env python
"""走路步态 + 自动行走联动自检（不需要 VRChat）。"""

from __future__ import annotations

import json
import math
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pilot import osc  # noqa: E402
from pilot.actions import ActionRunner, resolve  # noqa: E402
from pilot.autopilot import Autopilot  # noqa: E402
from pilot.walk_cycle import WalkCycle, build_walk_state  # noqa: E402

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


class FakePoses:
    def __init__(self):
        self.hmd = None
        self.trackers = {}
        self.rots = None
        self.calls = 0

    def set_hmd(self, pos=None, yaw=None, pitch=None, roll=None):
        self.hmd = (pos, yaw, pitch, roll)
        return {}

    def set_trackers(self, positions=None, rotations=None):
        self.trackers = dict(positions or {})
        self.rots = rotations
        self.calls += 1
        return {}


class FakeControllers:
    def __init__(self):
        self.hands = {}
        self.calls = 0

    def set_pose(self, side, pos=None, yaw=None, pitch=None, roll=None):
        self.hands[side] = (pos, yaw, pitch, roll)
        self.calls += 1
        return {}


states = json.loads((ROOT / "poses" / "states.json").read_text(encoding="utf-8"))["states"]
base = states["stand"]

print("=== 动作解析：走路关键词 ===")
check("「走路」→ kind=walk", resolve("走路", 0.0).get("kind") == "walk", resolve("走路", 0.0))
check("「散步」→ kind=walk", resolve("散步", 0.0).get("kind") == "walk", resolve("散步", 0.0))
check("「站」仍是 posture", resolve("站", 0.0).get("kind") == "posture", resolve("站", 0.0))

print("=== 状态转移表：6 状态预生成 30 段 ===")
cache_runner = ActionRunner(poses=FakePoses(), controllers=FakeControllers(),
                            states_path=ROOT / "poses" / "states.json",
                            motions_dir=ROOT / "motions", transition_seconds=0.2)
check("预生成 30 段（6×5）", len(cache_runner._transitions) == 30,
      len(cache_runner._transitions))
check("stand→lie 缓存多帧", len(cache_runner._transitions.get(("stand", "lie"), [])) == 6,
      len(cache_runner._transitions.get(("stand", "lie"), [])))
check("status 暴露 transition_cache",
      cache_runner.status().get("transition_cache") == 30,
      cache_runner.status().get("transition_cache"))

print("=== 姿态过渡：四元数长度正确且归一化 ===")
mid = ActionRunner._blend_states(base, states["lie"], 0.5)
rots = mid.get("rotations") or {}
check("过渡保留 4 元旋转", bool(rots) and all(len(q) == 4 for q in rots.values()),
      {k: len(v) for k, v in rots.items()})
check("过渡四元数归一化", all(abs(sum(v * v for v in q) ** 0.5 - 1.0) < 1e-6
                            for q in rots.values()), rots)
mid_pos = mid["hmd"]["pos"][1]
check("HMD 高度在中点", abs(mid_pos - (base["hmd"]["pos"][1]
      + states["lie"]["hmd"]["pos"][1]) / 2.0) < 1e-6, mid_pos)

print("=== build_walk_state：左右脚反相 + 抬脚 + 手臂反摆 ===")
s0 = build_walk_state(base, 0.0)
sp = build_walk_state(base, math.pi / 2)
sm = build_walk_state(base, -math.pi / 2)
lf0, rf0 = base["trackers"]["1"], base["trackers"]["2"]
lfp, rfp = sp["trackers"]["1"], sp["trackers"]["2"]
lfm, rfm = sm["trackers"]["1"], sm["trackers"]["2"]
check("前半步左脚向前(-z)", lfp[2] < lf0[2], (lfp, lf0))
check("前半步右脚向后(+z)", rfp[2] > rf0[2], (rfp, rf0))
check("反相：后半步方向相反", lfm[2] > lf0[2] and rfm[2] < rf0[2], (lfm, rfm))
check("摆动脚抬起（只有前摆的脚抬，支撑脚贴地）",
      lfp[1] > lf0[1] and rfp[1] <= rf0[1] + 1e-6 and rfm[1] > rf0[1], (lfp, rfp, rfm))
check("手臂反向摆动", sp["controllers"]["left"]["pos"][2] < base["controllers"]["left"]["pos"][2]
      and sp["controllers"]["right"]["pos"][2] > base["controllers"]["right"]["pos"][2],
      sp["controllers"])

print("\n=== WalkCycle / ActionRunner：开启播步态，关闭恢复姿态 ===")
poses, ctrls = FakePoses(), FakeControllers()
w = WalkCycle(poses, ctrls, base, rate_hz=60, cycle_hz=2.0)
check("WalkCycle.start 成功", w.start() is True)
time.sleep(0.2)
check("WalkCycle 推了多帧", poses.calls > 3 and ctrls.calls > 3, (poses.calls, ctrls.calls))
w.stop()
check("WalkCycle.stop 停线程", w.running() is False)

runner = ActionRunner(poses=poses, controllers=ctrls, states_path=ROOT / "poses" / "states.json",
                      motions_dir=ROOT / "motions", walk_enabled=True, transition_seconds=0)
runner.apply_posture("stand")
check("start_walk 开启", runner.set_walking(True) is True and runner.walk_running() is True)
before = poses.calls
time.sleep(0.15)
check("走路中持续推帧", poses.calls > before)
check("set_walking(False) 停止并恢复",
      runner.set_walking(False) is True and runner.walk_running() is False)
check("恢复的是当前姿态 stand",
      runner.current_posture == "stand" and poses.trackers.get(1) is not None, poses.trackers.get(1))

print("\n=== Autopilot 前进 → on_move(True)；关闭 → on_move(False) ===")
moves = []
_orig_send = osc.send
osc.send = lambda addr, *a, **k: None
try:
    class Cfg:
        enabled = False
        tick_hz = 30.0
        ttc_stop = 1.2
        lateral_turn = 0.3
        free_forward = 0.6
        forward_speed = 0.6
        turn_speed = 0.5
        turn_sign = 1.0
        stale_seconds = 0.8
    ap = Autopilot(cfg=Cfg(), perception_provider=lambda: {
        "ts": time.time(), "ttc": 10.0, "lateral_bias": 0.0, "free": {"center": 0.9}},
        on_move=lambda moving: moves.append(moving))
    ap.start()
    ap.set_enabled(True)
    time.sleep(0.2)
    check("前进触发 on_move(True)", moves and moves[-1] is True, moves)
    ap.set_enabled(False)
    check("关闭触发 on_move(False)", moves and moves[-1] is False, moves)
    ap.stop()

    # 连续原地转向超时 → 自动停（防止在纹理/开阔场景里一直转圈）
    class CfgTurn(Cfg):
        max_turn_seconds = 0.25
    ap2 = Autopilot(cfg=CfgTurn(), perception_provider=lambda: {
        "ts": time.time(), "ttc": None, "lateral_bias": 0.0,
        "free": {"left": 0.9, "center": 0.0, "right": 0.1}})
    ap2.start()
    ap2.set_enabled(True)
    time.sleep(0.2)
    st = ap2.status()
    check("转向中状态为 turn_free", st.get("action") == "turn_free", st)
    time.sleep(0.35)
    st = ap2.status()
    check("连续转向超时后自动停并锁住",
          st.get("action") == "stop"
          and ("turn_timeout" in str(st.get("reason"))
               or "turn_locked" in str(st.get("reason"))),
          (st.get("action"), st.get("reason")))
    ap2.stop()
finally:
    osc.send = _orig_send

print()
if FAILS:
    print(f"FAILED {len(FAILS)}: {FAILS}")
    raise SystemExit(1)
print(f"ALL OK — {CHECKS} checks passed")
