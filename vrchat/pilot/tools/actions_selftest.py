#!/usr/bin/env python
"""动作执行器自测：不需要 VRChat、不需要 SteamVR、不写真实姿态。

四组：
  A. resolve  —— 动作文本 → 姿态 / 动作文件 / 头部转动 / 认不出
  B. 姿态      —— 从 states.json 应用 HMD + 8 tracker + 双手
  C. 头部      —— 点头/摇头做完要回正，转身不回正
  D. 队列      —— 串行执行、认不出的不入队、动作播完回到当前姿态

用法：
    python tools/actions_selftest.py
"""

from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pilot.actions import ActionRunner, resolve  # noqa: E402
from pilot.blocks import Segment  # noqa: E402

PASS = 0
FAIL = 0
FAILED: list[str] = []


def check(name: str, cond: bool, detail="") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        FAILED.append(name)
        print(f"  FAIL {name}   {detail!r}")


class FakePoses:
    """记录 PoseSink 收到的调用。"""

    def __init__(self) -> None:
        self.hmd: list[dict] = []
        self.trackers: list[dict] = []
        self.nudges: list[dict] = []

    def set_hmd(self, pos=None, yaw=None, pitch=None, roll=None) -> dict:
        self.hmd.append({"pos": pos, "yaw": yaw, "pitch": pitch, "roll": roll})
        return {}

    def set_trackers(self, positions=None, rotations=None) -> dict:
        self.trackers.append({"positions": dict(positions or {}), "rotations": dict(rotations or {})})
        return {}

    def nudge_hmd(self, yaw=0.0, pitch=0.0, roll=0.0) -> dict:
        self.nudges.append({"yaw": yaw, "pitch": pitch, "roll": roll})
        return {}


class FakeControllers:
    def __init__(self) -> None:
        self.poses: list[tuple] = []

    def set_pose(self, hand, pos=None, yaw=None, pitch=None, roll=None) -> dict:
        self.poses.append((hand, tuple(pos or ()), yaw))
        return {}


def make_tiny_motion(directory: Path, name: str = "kimodo_wave.npz") -> Path:
    """6 帧的假动作，关节名走 motion.ALIASES 能认的写法。"""
    joints = ["Hips", "Chest", "LeftFoot", "RightFoot", "LeftLeg", "RightLeg",
              "LeftForeArm", "RightForeArm"]
    frames = 6
    positions = np.zeros((frames, len(joints), 3), dtype=np.float32)
    for i in range(frames):
        positions[i, 0, 1] = 0.95              # 髋高
        positions[i, 1, 1] = 1.35              # 胸
        positions[i, 1, 0] = 0.02 * i          # 胸左右摆，制造变化
        positions[i, 2, 1] = 0.08
        positions[i, 3, 1] = 0.08
        positions[i, 4, 1] = 0.45
        positions[i, 5, 1] = 0.45
        positions[i, 6, 1] = 1.20
        positions[i, 7, 1] = 1.20
    path = directory / name
    np.savez(path, positions=positions, joints=np.array(joints))
    return path


# ── A. resolve ───────────────────────────────────────────────

def test_resolve() -> None:
    print("[A] resolve")
    cases = [
        ("慢慢坐起来", "posture", "sit"),
        ("坐椅子", "posture", "sit_chair"),
        ("蹲下", "posture", "crouch"),
        ("跪下", "posture", "kneel"),
        ("躺下", "posture", "lie"),
        ("站起来", "posture", "stand"),
        ("挥手", "motion", "kimodo_wave.npz"),
        ("招手", "motion", "kimodo_wave.npz"),
        ("点头", "head", None),
        ("抬头", "head", None),
        ("歪头", "head", None),
    ]
    for action, kind, target in cases:
        spec = resolve(action)
        ok = spec["kind"] == kind and (target is None or spec.get("target") == target)
        check(f"{action} → {kind}", ok, spec)

    check("点头会回正", resolve("点头")["revert"] is True)
    turn = resolve("转身", degrees=90)
    check("转身用段落角度且不回正",
          turn["axis"] == "yaw" and turn["value"] == 90 and turn["revert"] is False, turn)
    turn2 = resolve("面向")
    check("没给角度时转向默认 90°", turn2["value"] == 90, turn2)
    check("认不出的动作标 unsupported", resolve("走两步")["kind"] == "unsupported",
          resolve("走两步"))


# ── B/C. 姿态与头部 ─────────────────────────────────────────

def test_execute(tmpdir: Path) -> None:
    print("[B] 姿态 / [C] 头部")
    poses, ctrls = FakePoses(), FakeControllers()
    runner = ActionRunner(poses=poses, controllers=ctrls, head_seconds=0.02,
                          motions_dir=tmpdir)
    check("states.json 载入 6 个姿态", len(runner.states) == 6, list(runner.states))

    out = runner.run_now("坐下")
    check("坐下执行成功", out["ok"] and out["kind"] == "posture", out)
    check("当前姿态记为 sit", runner.current_posture == "sit", runner.current_posture)
    check("HMD 被写入", len(poses.hmd) == 1 and poses.hmd[0]["pos"] is not None, poses.hmd[:1])
    applied = poses.trackers[-1]["positions"]
    check("8 个 tracker 全部写入", len(applied) == 8, sorted(applied))
    check("tracker 索引是 0..7",
          sorted(applied) == [0, 1, 2, 3, 4, 5, 6, 7], sorted(applied))
    check("双手也写入了", len(ctrls.poses) >= 1, ctrls.poses)

    poses.nudges.clear()
    out = runner.run_now("点头")
    check("点头执行成功", out["ok"] and out["kind"] == "head", out)
    check("点头是 下-回正 两下",
          [n["pitch"] for n in poses.nudges] == [12.0, -12.0], poses.nudges)

    poses.nudges.clear()
    runner.run_now("转身", degrees=45)
    check("转身只转一次、不回正", poses.nudges == [{"yaw": 45.0, "pitch": 0.0, "roll": 0.0}],
          poses.nudges)

    check("认不出的动作同步执行返回失败", runner.run_now("走两步")["ok"] is False)


# ── D. 队列与动作播放 ───────────────────────────────────────

def test_queue(tmpdir: Path) -> None:
    print("[D] 队列 / 动作播放")
    make_tiny_motion(tmpdir)
    poses = FakePoses()
    runner = ActionRunner(poses=poses, motions_dir=tmpdir, head_seconds=0.01)
    runner.start()

    segs = [
        Segment(raw="⟦vrc:坐下|1.5⟧", action="坐下", param=1.5, kind="seconds", channel="direct"),
        Segment(raw="⟦vrc:挥手|2.0⟧", action="挥手", param=2.0, kind="seconds", channel="direct"),
        Segment(raw="⟦vrc:跳|1.0⟧", action="跳", param=1.0, kind="seconds", channel="kimodo"),
        Segment(raw="⟦vrc:点头|1.0⟧", action="点头", param=1.0, kind="seconds", channel="direct"),
    ]
    queued = runner.submit(segs)
    check("3 个可执行、1 个认不出", queued == 3 and runner.unsupported == 1, (queued, runner.unsupported))

    deadline = time.time() + 8
    while time.time() < deadline and runner.done < 3:
        time.sleep(0.05)
    runner.stop()

    check("队列全部执行完", runner.done == 3, runner.done)
    check("串行执行没有异常", runner.errors == 0, runner.last_error)
    check("动作播放确实推了多帧 tracker", len(poses.trackers) >= 8, len(poses.trackers))
    check("播完回到坐下姿态（不会停在最后一帧）",
          runner.current_posture == "sit", runner.current_posture)


def main() -> int:
    print("动作执行器自测（无 VRChat / 无 SteamVR 依赖）\n")
    tmpdir = Path(tempfile.mkdtemp(prefix="actions-"))
    test_resolve()
    test_execute(tmpdir)
    test_queue(tmpdir)
    print(f"\n通过 {PASS}，失败 {FAIL}")
    if FAILED:
        print("失败项：" + " / ".join(FAILED))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
