"""⟦vrc:动作|参数⟧ 的执行器：把 `blocks.Segment` 变成真实的 avatar 姿态。

**为什么需要它**：`replies.py` 之前只解析不执行（日志里写着"暂只记录不执行"），
而 P4 迁移后 admin-panel / vrchat-service 侧的执行路径也断了 —— 于是 AI 说
`⟦vrc:挥手⟧`，画面一动不动。这就是"动作链路没了"。

**走哪条路**：全部经 `PoseSink`（GlassVR 的 UDP 9100 / 9201-9208 / 9001-9002）。
不走 VRChat 的 `/tracking/trackers/*` OSC —— 那条在桌面模式下会被静默忽略
（`docs/VRChat视觉闭环方案.md` §14 实测过），而 GlassVR 这条路是现在真正接通的。

三类动作：

```
posture  坐 / 站 / 蹲 / 跪 / 躺   →  poses/states.json 的 6 个固定状态（含 HMD+8 tracker+双手）
motion   挥手 / 招手 / 摇摆        →  motions/*.npz 连续帧，逐帧喂 PoseSink，播完回到当前姿态
head     点头 / 摇头 / 抬头 / 低头 / 歪头 / 转身  →  PoseSink.nudge_hmd（度）
```

**串行执行**：一次只跑一个，避免两段动作抢 tracker。队列里的段按顺序播。
**认不出的动作不执行**（只记日志）—— 宁可不动，也不要乱动。
"""

from __future__ import annotations

import json
import queue
import threading
import time
from pathlib import Path

from . import motion as motion_mod

ROOT = Path(__file__).resolve().parents[1]
STATES_PATH = ROOT / "poses" / "states.json"
MOTIONS_DIR = ROOT / "motions"

# states.json 的 tracker 索引（_roles）：0=Waist 1=LFoot 2=RFoot 3=Chest
#                                 4=LKnee 5=RKnee 6=LElbow 7=RElbow
POSE_INDEX = {
    "hip": 0, "left_foot": 1, "right_foot": 2, "chest": 3,
    "left_knee": 4, "right_knee": 5, "left_elbow": 6, "right_elbow": 7,
}

# 顺序敏感：椅子类必须先判，否则「坐椅子」会被「坐」抢走
POSTURE_RULES: list[tuple[tuple[str, ...], str]] = [
    (("椅子", "椅上", "凳", "沙发", "座位", "坐上"), "sit_chair"),
    (("坐", "盘腿"), "sit"),
    (("蹲",), "crouch"),
    (("跪",), "kneel"),
    (("躺", "趴", "卧"), "lie"),
    (("站", "起身", "起立", "站起来"), "stand"),
]

MOTION_RULES: list[tuple[tuple[str, ...], str]] = [
    (("挥手", "招手", "打招呼", "拜拜", "再见"), "kimodo_wave.npz"),
    (("摇", "摆动", "晃"), "sway.npz"),
]

# (关键词, 轴, 度数) —— 度数>0 表示"正向"，执行后除"转身"外都会回正
HEAD_RULES: list[tuple[tuple[str, ...], str, float]] = [
    (("点头",), "pitch", 12.0),
    (("摇头",), "yaw", 18.0),
    (("抬头", "仰头"), "pitch", -12.0),
    (("低头",), "pitch", 12.0),
    (("歪头", "侧头"), "roll", 12.0),
]

TURN_KEYWORDS = ("转身", "转向", "面向", "朝向", "转")


def resolve(action: str, degrees: float = 0.0) -> dict:
    """把动作文本解析成可执行规格。认不出返回 kind='unsupported'。"""
    text = (action or "").strip()
    if not text:
        return {"kind": "unsupported", "target": "", "reason": "empty"}

    for keywords, state in POSTURE_RULES:
        if any(k in text for k in keywords):
            return {"kind": "posture", "target": state}

    for keywords, filename in MOTION_RULES:
        if any(k in text for k in keywords):
            return {"kind": "motion", "target": filename}

    for keywords, axis, degrees_value in HEAD_RULES:
        if any(k in text for k in keywords):
            return {"kind": "head", "axis": axis, "value": degrees_value, "revert": True}

    if any(k in text for k in TURN_KEYWORDS):
        # 转身/面向：按段里的角度转，转完**不回正**（那正是目的）
        yaw = degrees if abs(degrees) > 1.0 else 90.0
        return {"kind": "head", "axis": "yaw", "value": yaw, "revert": False}

    return {"kind": "unsupported", "target": text, "reason": "no_rule"}


class ActionRunner:
    """串行动作队列。所有输出经 PoseSink / ControllerSink。"""

    def __init__(self, *, poses=None, controllers=None,
                 states_path: Path | str = STATES_PATH,
                 motions_dir: Path | str = MOTIONS_DIR,
                 default_posture: str = "stand",
                 head_seconds: float = 0.8,
                 scale: float = 1.0,
                 on_log=None) -> None:
        self.poses = poses
        self.controllers = controllers
        self.states_path = Path(states_path)
        self.motions_dir = Path(motions_dir)
        self.default_posture = default_posture
        self.head_seconds = head_seconds
        # 整体身高缩放：states.json 里的是"标准身材"，乘这个数就能整体变高/变矮
        self.scale = max(0.5, min(2.0, float(scale or 1.0)))
        self._log = on_log

        self._q: queue.Queue = queue.Queue(maxsize=32)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

        self.states: dict[str, dict] = self._load_states()
        self.current_posture = ""
        self.current_spec: dict = {}
        self.done = 0
        self.unsupported = 0
        self.errors = 0
        self.last_error = ""
        self.last_action = ""

    # ── 生命周期 ─────────────────────────────────────────────

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        if self.poses is None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="actions", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3.0)
            self._thread = None

    # ── 对外 ─────────────────────────────────────────────────

    def submit(self, segments) -> int:
        """把若干 Segment 入队，返回实际入队数。"""
        count = 0
        for seg in segments or []:
            action = getattr(seg, "action", str(seg))
            degrees = float(getattr(seg, "degrees", 0.0) or 0.0)
            spec = resolve(action, degrees)
            spec["action"] = action
            spec["seconds"] = float(getattr(seg, "seconds", 0.0) or 0.0)
            if spec["kind"] == "unsupported":
                self.unsupported += 1
                self._say(f"[action] 认不出，跳过：{action}")
                continue
            try:
                self._q.put_nowait(spec)
                count += 1
            except queue.Full:
                self.last_error = "queue_full"
        return count

    def run_now(self, action: str, degrees: float = 0.0) -> dict:
        """同步执行一个动作（调试 / POST /actions/run 用）。"""
        spec = resolve(action, degrees)
        spec["action"] = action
        spec["seconds"] = 0.0
        if spec["kind"] == "unsupported":
            self.unsupported += 1
            return {"ok": False, "error": "unsupported", "action": action}
        self._execute(spec)
        return {"ok": True, **spec}

    def apply_posture(self, name: str) -> dict:
        """直接把某个状态摆上去（启动时用：把 8 个 tracker 一次喂满）。

        PoseSink 自己的默认值只有髋+双脚，胸/膝/肘从来没有数据 ——
        在 VR+FBT 下会让 IK 拿不到躯干和四肢，姿态看起来是歪的。
        """
        if name not in self.states:
            return {"ok": False, "error": f"no_such_state: {name}", "states": list(self.states)}
        self._apply_posture(name)
        return {"ok": True, "posture": name}

    def status(self) -> dict:
        return {
            "enabled": self.poses is not None,
            "running": bool(self._thread and self._thread.is_alive()),
            "queue": self._q.qsize(),
            "current_posture": self.current_posture,
            "scale": self.scale,
            "current": self.current_spec,
            "done": self.done,
            "unsupported": self.unsupported,
            "errors": self.errors,
            "last_action": self.last_action,
            "last_error": self.last_error,
            "states": list(self.states),
            "posture_rules": {s: list(k) for k, s in POSTURE_RULES},
            "motion_rules": {f: list(k) for k, f in MOTION_RULES},
        }

    # ── 执行 ─────────────────────────────────────────────────

    def _execute(self, spec: dict) -> None:
        self.current_spec = spec
        self.last_action = spec.get("action", "")
        kind = spec["kind"]
        if kind == "posture":
            self._apply_posture(spec["target"])
        elif kind == "head":
            self._head(spec)
        elif kind == "motion":
            self._play_motion(spec["target"])
        self.done += 1

    def _apply_posture(self, name: str) -> None:
        state = self.states.get(name)
        if not state:
            self.last_error = f"no_such_state: {name}"
            return
        k = self.scale
        if self.poses is not None:
            hmd = state.get("hmd") or {}
            pos = hmd.get("pos")
            scaled_pos = None if pos is None else [float(v) * k for v in pos]
            self.poses.set_hmd(pos=scaled_pos, yaw=hmd.get("yaw"),
                               pitch=hmd.get("pitch"), roll=hmd.get("roll"))
            trackers = state.get("trackers") or {}
            rotations = state.get("rotations") or {}
            if trackers:
                self.poses.set_trackers(
                    {int(i): tuple(float(v) * k for v in xyz) for i, xyz in trackers.items()},
                    {int(i): tuple(v) for i, v in rotations.items()},
                )
        if self.controllers is not None:
            for side, conf in (state.get("controllers") or {}).items():
                try:
                    self.controllers.set_pose(side, conf.get("pos"), conf.get("yaw"),
                                              conf.get("pitch"), conf.get("roll"))
                except Exception as exc:  # noqa: BLE001
                    self.last_error = f"controller_pose_failed: {exc}"
        with self._lock:
            self.current_posture = name
        self._say(f"[action] 姿态 → {name}")

    def _head(self, spec: dict) -> None:
        axis = spec["axis"]
        value = float(spec["value"])
        self._say(f"[action] {axis} {value:+.0f}°")
        if self.poses is not None:
            self.poses.nudge_hmd(**{axis: value})
        if spec.get("revert", True) and spec.get("seconds", 0) >= 0:
            time.sleep(self.head_seconds)
            if self.poses is not None:
                self.poses.nudge_hmd(**{axis: -value})

    def _play_motion(self, filename: str) -> None:
        path = self.motions_dir / filename
        if not path.is_file():
            self.last_error = f"motion_missing: {path}"
            self._say(f"[action] 找不到动作文件：{path}")
            return
        motion = motion_mod.load_motion(path)
        frames = motion_mod.build_tracker_frames(motion, POSE_INDEX)
        if not frames or self.poses is None:
            self.last_error = "motion_no_trackers"
            return
        total = motion.frames
        self._say(f"[action] 播放 {filename}（{total} 帧，scale={self.scale}）")
        k = self.scale
        t0 = time.perf_counter()
        for i in range(total):
            self.poses.set_trackers({idx: (float(traj[i][0]) * k, float(traj[i][1]) * k,
                                           float(traj[i][2]) * k)
                                     for idx, traj in frames.items()})
            target = t0 + (i + 1) / 30.0
            delta = target - time.perf_counter()
            if delta > 0:
                time.sleep(delta)
            if self._stop.is_set():
                break
        # 播完回到当前姿态（否则 avatar 会停在最后一帧）
        if self.current_posture:
            self._apply_posture(self.current_posture)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                spec = self._q.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                self._execute(spec)
                self.last_error = ""
            except Exception as exc:  # noqa: BLE001
                self.errors += 1
                self.last_error = f"{type(exc).__name__}: {exc}"
            finally:
                self._q.task_done()

    # ── 内部 ─────────────────────────────────────────────────

    def _load_states(self) -> dict[str, dict]:
        try:
            raw = json.loads(self.states_path.read_text(encoding="utf-8-sig"))
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"states_load_failed: {exc}"
            return {}
        states = raw.get("states", raw)
        return {k: v for k, v in states.items() if isinstance(v, dict)}

    def _say(self, line: str) -> None:
        if self._log:
            self._log(line)
