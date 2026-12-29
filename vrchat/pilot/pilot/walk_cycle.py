"""程序化走路循环（FBT 下让腿真的在迈步）。

不依赖 Kimodo：以 stand 姿态为锚点，用正弦相位叠加：
- 双脚前后交替（脚抬起时 y 抬高）
- 膝盖跟随同侧脚、髋部上下轻微起伏
- 双手反向摆动（ControllerSink）
由 ActionRunner.start_walk()/stop_walk() 启停；stop 后调用方会恢复当前姿态。
"""

from __future__ import annotations

import math
import threading
import time


def build_walk_state(base: dict, phase: float, *, stride: float = 0.12,
                     lift: float = 0.065, scale: float = 1.0) -> dict:
    """根据 stand 状态和相位(弧度)生成一帧走路姿态（未乘 scale 的原始坐标）。"""
    out = {
        "hmd": dict(base.get("hmd") or {}),
        "trackers": {str(k): list(v) for k, v in (base.get("trackers") or {}).items()},
        "rotations": {str(k): list(v) for k, v in (base.get("rotations") or {}).items()},
        "controllers": {side: dict(conf) for side, conf in (base.get("controllers") or {}).items()},
    }
    s = math.sin(phase)
    c2 = math.cos(2.0 * phase)
    # 0=髋 1=左脚 2=右脚 3=胸 4=左膝 5=右膝 6=左肘 7=右肘
    def move(idx: str, dx=0.0, dy=0.0, dz=0.0):
        if idx in out["trackers"]:
            p = out["trackers"][idx]
            p[0] += dx
            p[1] += dy
            p[2] += dz

    sway = s * stride
    # 脚：左脚相位为正时向前(-z)，右脚相反；向前摆时抬起
    move("1", dz=-sway, dy=lift * max(0.0, s))
    move("2", dz=+sway, dy=lift * max(0.0, -s))
    # 膝盖跟随脚，幅度略小
    move("4", dz=-sway * 0.55, dy=0.015 * max(0.0, s))
    move("5", dz=+sway * 0.55, dy=0.015 * max(0.0, -s))
    # 髋部上下/左右微动，胸随髋
    move("0", dy=0.018 * c2, dx=0.008 * s)
    move("3", dy=0.012 * c2, dx=0.005 * s)
    # 手臂反向摆动
    for side, sign in (("left", -1.0), ("right", 1.0)):
        conf = out["controllers"].get(side)
        if conf and conf.get("pos"):
            conf["pos"] = list(conf["pos"])
            conf["pos"][2] += sign * stride * 0.9 * s
            conf["pos"][1] += 0.02 * c2
    # 头部随步伐轻微起伏
    hmd = out["hmd"]
    if hmd.get("pos"):
        hmd["pos"] = list(hmd["pos"])
        hmd["pos"][1] += 0.012 * c2
    return out


class WalkCycle:
    def __init__(self, poses, controllers, stand_state: dict, *, scale: float = 1.0,
                 rate_hz: float = 30.0, cycle_hz: float = 1.4, stride: float = 0.12,
                 on_log=None) -> None:
        self.poses = poses
        self.controllers = controllers
        self.base = stand_state
        self.scale = max(0.5, min(2.0, float(scale or 1.0)))
        self.rate_hz = max(5.0, float(rate_hz or 30.0))
        self.cycle_hz = max(0.2, float(cycle_hz or 1.4))
        self.stride = max(0.0, float(stride or 0.0))
        self._log = on_log
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.frames = 0

    def start(self) -> bool:
        if self._thread and self._thread.is_alive():
            return True
        if self.poses is None:
            return False
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="walk", daemon=True)
        self._thread.start()
        self._say("[walk] 开始走路循环")
        return True

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None

    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def _apply(self, state: dict) -> None:
        k = self.scale
        hmd = state.get("hmd") or {}
        pos = hmd.get("pos")
        self.poses.set_hmd(pos=None if pos is None else [float(v) * k for v in pos],
                           yaw=hmd.get("yaw"), pitch=hmd.get("pitch"), roll=hmd.get("roll"))
        trackers = state.get("trackers") or {}
        rots = state.get("rotations") or {}
        if trackers:
            self.poses.set_trackers(
                {int(i): tuple(float(v) * k for v in xyz) for i, xyz in trackers.items()},
                {int(i): tuple(v) for i, v in rots.items()},
            )
        if self.controllers is not None:
            for side, conf in (state.get("controllers") or {}).items():
                try:
                    self.controllers.set_pose(side, [float(v) * k for v in (conf.get("pos") or [])],
                                              conf.get("yaw"), conf.get("pitch"), conf.get("roll"))
                except Exception:  # noqa: BLE001
                    pass

    def _loop(self) -> None:
        interval = 1.0 / self.rate_hz
        t0 = time.perf_counter()
        while not self._stop.is_set():
            elapsed = time.perf_counter() - t0
            phase = 2.0 * math.pi * self.cycle_hz * elapsed
            try:
                self._apply(build_walk_state(self.base, phase, stride=self.stride))
                self.frames += 1
            except Exception as exc:  # noqa: BLE001
                self._say(f"[walk] 异常：{exc}")
                break
            delta = interval - ((time.perf_counter() - t0) % interval)
            if delta > 0:
                self._stop.wait(delta)

    def _say(self, line: str) -> None:
        if self._log:
            self._log(line)
