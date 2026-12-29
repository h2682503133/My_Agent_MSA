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
from .walk_cycle import WalkCycle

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
WALK_KEYWORDS = ("走路", "行走", "散步", "往前走", "前进", "迈步")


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

    if any(k in text for k in WALK_KEYWORDS):
        return {"kind": "walk", "target": "walk", "seconds": 2.0, "revert": True}

    return {"kind": "unsupported", "target": text, "reason": "no_rule"}


class ActionRunner:
    """串行动作队列。所有输出经 PoseSink / ControllerSink。"""

    def __init__(self, *, poses=None, controllers=None,
                 states_path: Path | str = STATES_PATH,
                 motions_dir: Path | str = MOTIONS_DIR,
                 default_posture: str = "stand",
                 head_seconds: float = 0.8,
                 scale: float = 1.0,
                 transition_seconds: float = 0.0,
                 walk_enabled: bool = True,
                 walk_cycle_hz: float = 1.4,
                 walk_stride: float = 0.12,
                 walk_speed: float = 0.6,
                 osc_host: str = "127.0.0.1",
                 osc_port: int = 9010,
                 kimodo=None,
                 on_log=None) -> None:
        self.poses = poses
        self.controllers = controllers
        self.kimodo = kimodo
        self.states_path = Path(states_path)
        self.motions_dir = Path(motions_dir)
        self.default_posture = default_posture
        self.head_seconds = head_seconds
        # 姿态切换过渡时长（0=瞬切；主程序从 pilot.json actions.transition_seconds 传入）
        self.transition_seconds = max(0.0, min(2.0, float(transition_seconds or 0.0)))
        self.walk_enabled = bool(walk_enabled)
        self.walk_cycle_hz = max(0.2, float(walk_cycle_hz or 1.4))
        self.walk_stride = max(0.0, float(walk_stride or 0.12))
        self.walk_speed = max(0.1, min(1.0, float(walk_speed or 0.6)))
        self.osc_host = osc_host
        self.osc_port = int(osc_port or 9010)
        self._walk: WalkCycle | None = None
        # 整体身高缩放：states.json 里的是"标准身材"，乘这个数就能整体变高/变矮
        self.scale = max(0.5, min(2.0, float(scale or 1.0)))
        self._log = on_log

        self._q: queue.Queue = queue.Queue(maxsize=32)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

        self.states: dict[str, dict] = self._load_states()
        # 状态转移表预生成：6 状态 → 30 段固定帧（transition_seconds>0 时启动即算好，播放零计算）
        self._transitions: dict[tuple[str, str], list[dict]] = self._build_transitions()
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

            # 没有现成规则命中、但句子被分到 kimodo 通道 → 交给生成器
            if spec["kind"] == "unsupported" and getattr(seg, "channel", "") == "kimodo":
                if self.kimodo is not None:
                    res = self.kimodo.request(action, spec["seconds"] or 5.0)
                    if res.get("ok"):
                        if res.get("cached"):
                            self._enqueue_motion(action, res["filename"], spec["seconds"])
                        count += 1
                        continue
                    self.last_error = res.get("error", "kimodo_failed")
                # 没有生成器：退回 unsupported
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

    def _enqueue_motion(self, action: str, filename: str, seconds: float = 0.0) -> None:
        spec = {"kind": "motion", "target": filename, "action": action, "seconds": seconds}
        try:
            self._q.put_nowait(spec)
        except queue.Full:
            self.last_error = "queue_full"

    def on_kimodo_ready(self, job: dict) -> None:
        """Kimodo 生成完成回调：把播放 spec 塞回队列（direct 段早已播完）。"""
        self._enqueue_motion(job.get("action", ""), job.get("filename", ""),
                             float(job.get("seconds", 0.0) or 0.0))

    def run_now(self, action: str, degrees: float = 0.0) -> dict:
        """同步执行一个动作（调试 / POST /actions/run 用）。"""
        spec = resolve(action, degrees)
        spec["action"] = action
        spec["seconds"] = 0.0
        if spec["kind"] == "unsupported":
            # 没有现成规则：交给 Kimodo 在线生成（异步，生成完自动播放）
            if self.kimodo is not None:
                res = self.kimodo.request(action, 5.0)
                if res.get("ok"):
                    if res.get("cached"):
                        self._enqueue_motion(action, res["filename"], 5.0)
                    return {"ok": True, "kind": "kimodo", "target": res["filename"],
                            "cached": bool(res.get("cached")), "action": action}
                self.last_error = res.get("error", "kimodo_failed")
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

    def set_walking(self, enabled: bool) -> bool:
        """自动行走时循环播放程序化走路步态；停止时恢复当前姿态。"""
        if not enabled:
            self.stop_walk(restore=True)
            return True
        if not self.walk_enabled or self.poses is None:
            return False
        if self.walk_running():
            return True
        if self._q.qsize() > 0:
            return False
        base = self.states.get("stand") or self.states.get(self.default_posture)
        if not base:
            return False
        if self._walk is None:
            self._walk = WalkCycle(self.poses, self.controllers, base,
                                   scale=self.scale, cycle_hz=self.walk_cycle_hz,
                                   stride=self.walk_stride, on_log=self._say)
        return self._walk.start()

    def stop_walk(self, restore: bool = True) -> None:
        if self._walk is not None:
            self._walk.stop()
        if restore and self.poses is not None:
            state = self.states.get(self.current_posture) or self.states.get(self.default_posture)
            if state:
                self._apply_state(state)

    def walk_running(self) -> bool:
        return bool(self._walk is not None and self._walk.running())

    def status(self) -> dict:
        return {
            "enabled": self.poses is not None,
            "walking": self.walk_running(),
            "transition_seconds": self.transition_seconds,
            "transition_cache": len(self._transitions),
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
            "kimodo": self.kimodo.status() if self.kimodo is not None else None,
            "posture_rules": {s: list(k) for k, s in POSTURE_RULES},
            "motion_rules": {f: list(k) for k, f in MOTION_RULES},
        }

    # ── 执行 ─────────────────────────────────────────────────

    def _execute(self, spec: dict) -> None:
        # 有动作要执行时先停掉走路循环（避免两路同时写 PoseSink）
        if self.walk_running():
            self.stop_walk(restore=False)
        self.current_spec = spec
        self.last_action = spec.get("action", "")
        kind = spec["kind"]
        try:
            if kind == "posture":
                self._apply_posture(spec["target"])
            elif kind == "head":
                self._head(spec)
            elif kind == "motion":
                self._play_motion(spec["target"])
            elif kind == "walk":
                self._walk_for(float(spec.get("seconds") or 2.0))
            self.done += 1
        except Exception as exc:  # noqa: BLE001 —— 动作失败不能让 HTTP/队列线程崩
            self.errors += 1
            self.last_error = f"action_failed: {type(exc).__name__}: {exc}"
            self._say(f"[action] 执行失败：{self.last_error}")

    @staticmethod
    def _blend_states(a: dict, b: dict, t: float) -> dict:
        """两个姿态的线性过渡（位置与角度都按 t∈[0,1] 插值）。"""
        def lerp(x, y):
            if x is None or y is None:
                return y if y is not None else x
            return float(x) + (float(y) - float(x)) * t

        out: dict = {}
        ah, bh = a.get("hmd") or {}, b.get("hmd") or {}
        out["hmd"] = {
            "pos": [lerp(x, y) for x, y in zip(ah.get("pos") or [0, 0, 0], bh.get("pos") or [0, 0, 0])],
            "yaw": lerp(ah.get("yaw", 0.0), bh.get("yaw", 0.0)),
            "pitch": lerp(ah.get("pitch", 0.0), bh.get("pitch", 0.0)),
            "roll": lerp(ah.get("roll", 0.0), bh.get("roll", 0.0)),
        }
        at, bt = a.get("trackers") or {}, b.get("trackers") or {}
        out["trackers"] = {}
        for key in set(at) | set(bt):
            pa, pb = at.get(key) or [0, 0, 0], bt.get(key) or [0, 0, 0]
            out["trackers"][key] = [lerp(x, y) for x, y in zip(pa, pb)]
        ar, br = a.get("rotations") or {}, b.get("rotations") or {}
        out["rotations"] = {}
        for key in set(ar) | set(br):
            ra, rb = ar.get(key), br.get(key)
            qa = list(ra) if isinstance(ra, (list, tuple)) and len(ra) == 4 else None
            qb = list(rb) if isinstance(rb, (list, tuple)) and len(rb) == 4 else None
            if qa is None and qb is None:
                continue
            qa = qa or [1.0, 0.0, 0.0, 0.0]
            qb = qb or [1.0, 0.0, 0.0, 0.0]
            q = [lerp(x, y) for x, y in zip(qa, qb)]
            n = sum(v * v for v in q) ** 0.5
            if n > 0:
                q = [v / n for v in q]
            out["rotations"][key] = q
        ac, bc = a.get("controllers") or {}, b.get("controllers") or {}
        out["controllers"] = {}
        for side in set(ac) | set(bc):
            ca, cb = ac.get(side) or {}, bc.get(side) or {}
            out["controllers"][side] = {
                "pos": [lerp(x, y) for x, y in zip(ca.get("pos") or [0, 0, 0],
                                                   cb.get("pos") or [0, 0, 0])],
                "yaw": lerp(ca.get("yaw", 0.0), cb.get("yaw", 0.0)),
                "pitch": lerp(ca.get("pitch", 0.0), cb.get("pitch", 0.0)),
                "roll": lerp(ca.get("roll", 0.0), cb.get("roll", 0.0)),
            }
        return out

    def _apply_state(self, state: dict, name: str = "") -> None:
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
        if name:
            with self._lock:
                self.current_posture = name

    def _build_transitions(self) -> dict[tuple[str, str], list[dict]]:
        trans = float(getattr(self, "transition_seconds", 0.0) or 0.0)
        if trans <= 0 or not self.states:
            return {}
        steps = max(1, int(round(trans * 30.0)))
        cache: dict[tuple[str, str], list[dict]] = {}
        names = list(self.states)
        for a in names:
            for b in names:
                if a == b:
                    continue
                cache[(a, b)] = [self._blend_states(self.states[a], self.states[b], i / steps)
                                 for i in range(1, steps + 1)]
        return cache

    def _apply_posture(self, name: str) -> None:
        state = self.states.get(name)
        if not state:
            self.last_error = f"no_such_state: {name}"
            return
        prev = self.states.get(self.current_posture) if self.current_posture else None
        trans = float(getattr(self, "transition_seconds", 0.0) or 0.0)
        if prev is not None and self.current_posture != name and trans > 0:
            frames = self._transitions.get((self.current_posture, name))
            if frames is None:
                steps = max(1, int(round(trans * 30.0)))
                frames = [self._blend_states(prev, state, i / steps)
                          for i in range(1, steps + 1)]
            for frame in frames:
                self._apply_state(frame)
                time.sleep(1.0 / 30.0)
        self._apply_state(state, name=name)
        self._say(f"[action] 姿态 → {name}" + (f"（过渡 {trans:.2f}s）" if prev is not None and trans > 0 else ""))

    def _walk_for(self, seconds: float) -> None:
        """显式「走路」动作：步态循环 + /input/Vertical 前进，结束后归零并回姿态。"""
        if not self.walk_enabled or self.poses is None:
            self.last_error = "walk_disabled"
            return
        seconds = max(0.2, min(8.0, float(seconds or 2.0)))
        self._say(f"[action] 走路 {seconds:.1f}s")
        from . import osc

        started = self.set_walking(True)
        if not started:
            self.last_error = "walk_start_failed"
            return
        t0 = time.perf_counter()
        try:
            while time.perf_counter() - t0 < seconds:
                osc.send("/input/Vertical", self.walk_speed,
                         host=self.osc_host, port=self.osc_port)
                time.sleep(0.05)
        finally:
            osc.send("/input/Vertical", 0.0, host=self.osc_host, port=self.osc_port)
            self.stop_walk(restore=True)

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
        # 双手（控制器）也要跟着动画走：之前只播 8 个 tracker，手停在 T-pose
        hand_idx: dict[str, int] = {}
        if self.controllers is not None:
            for side, role in (("left", "left_hand"), ("right", "right_hand")):
                j = motion.index_of(role)
                if j is not None:
                    hand_idx[side] = j
        # tracker 旋转（quats 存在时）
        rot_idx: dict[int, int] = {}
        if motion.quats is not None:
            for role, ti in POSE_INDEX.items():
                j = motion.index_of(role)
                if j is not None:
                    rot_idx[int(ti)] = j
        self._say(f"[action] 播放 {filename}（{total} 帧，scale={self.scale}"
                  f"{'，含双手' if hand_idx else ''}{'，含旋转' if rot_idx else ''}）")
        k = self.scale
        t0 = time.perf_counter()
        for i in range(total):
            rots = {}
            if rot_idx and motion.quats is not None:
                rots = {ti: tuple(float(v) for v in motion.quats[i, j]) for ti, j in rot_idx.items()}
            self.poses.set_trackers({idx: (float(traj[i][0]) * k, float(traj[i][1]) * k,
                                           float(traj[i][2]) * k)
                                     for idx, traj in frames.items()}, rots or None)
            if hand_idx and self.controllers is not None:
                for side, j in hand_idx.items():
                    p = motion.positions[i, j]
                    ypr = motion_mod.quat_to_euler(motion.quats[i, j]) if motion.quats is not None else None
                    if ypr:
                        self.controllers.set_pose(side, [float(p[0]) * k, float(p[1]) * k,
                                                         float(p[2]) * k],
                                                  yaw=ypr[0], pitch=ypr[1], roll=ypr[2])
                    else:
                        self.controllers.set_pose(side, [float(p[0]) * k, float(p[1]) * k,
                                                         float(p[2]) * k])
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
