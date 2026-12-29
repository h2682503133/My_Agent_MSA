"""骨骼动画 → VRChat OSC trackers 播放器（S1）。

数据格式（.npz）：
    positions : (T, J, 3) float32   世界坐标，单位米
    rotations : (T, J, 3) float32   可选，欧拉角（度）
    joints    : (J,) str            关节名（与 retarget 表对应）

VRChat 侧的地址：
    /tracking/trackers/{n}/position   (x, y, z) 米
    /tracking/trackers/{n}/rotation   (x, y, z) 度

注意：tracker 编号 → 身体部位的角色由 VRChat 里配置决定，默认按常见约定：
    1=hip 2=chest 3=left_foot 4=right_foot 5=left_knee 6=right_knee 7=left_elbow 8=right_elbow
如果对不上，用 --map 传一个 json 覆盖。
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

DEFAULT_MAP = {
    "hip": 1,
    "chest": 2,
    "left_foot": 3,
    "right_foot": 4,
    "left_knee": 5,
    "right_knee": 6,
    "left_elbow": 7,
    "right_elbow": 8,
}

# 常见的关节名别名（SOMA / SMPL / Mixamo 风格都尽量兼容）
ALIASES = {
    "hip": ("hip", "pelvis", "hips", "Hips"),
    "chest": ("chest", "spine2", "spine3", "Spine2", "Chest"),
    "left_foot": ("left_foot", "l_foot", "foot_l", "LeftFoot", "left_ankle"),
    "right_foot": ("right_foot", "r_foot", "foot_r", "RightFoot", "right_ankle"),
    "left_knee": ("left_knee", "l_knee", "knee_l", "LeftLeg", "left_shin"),
    "right_knee": ("right_knee", "r_knee", "knee_r", "RightLeg", "right_shin"),
    "left_elbow": ("left_elbow", "l_elbow", "elbow_l", "LeftForeArm"),
    "right_elbow": ("right_elbow", "r_elbow", "elbow_r", "RightForeArm"),
    "left_hand": ("left_hand", "LeftHand", "hand_l"),
    "right_hand": ("right_hand", "RightHand", "hand_r"),
}


@dataclass
class Motion:
    positions: np.ndarray                 # (T, J, 3)
    rotations: np.ndarray | None = None   # (T, J, 3) 度
    joints: list[str] = field(default_factory=list)
    quats: np.ndarray | None = None       # (T, J, 4) 四元数 (w,x,y,z)

    @property
    def frames(self) -> int:
        return int(self.positions.shape[0])

    def index_of(self, role: str) -> int | None:
        names = [j.strip() for j in self.joints]
        for alias in ALIASES.get(role, (role,)):
            if alias in names:
                return names.index(alias)
            # 大小写不敏感
            for i, n in enumerate(names):
                if n.lower() == alias.lower():
                    return i
        return None


def load_motion(path: str | Path) -> Motion:
    p = Path(path)
    if p.suffix.lower() == ".npz":
        data = np.load(p, allow_pickle=False)
        positions = np.asarray(data["positions"], dtype=np.float32)
        rotations = np.asarray(data["rotations"], dtype=np.float32) if "rotations" in data else None
        quats = np.asarray(data["quats"], dtype=np.float32) if "quats" in data else None
        joints = [str(x) for x in data["joints"]] if "joints" in data else []
    elif p.suffix.lower() == ".json":
        raw = json.loads(p.read_text(encoding="utf-8"))
        positions = np.asarray(raw["positions"], dtype=np.float32)
        rotations = np.asarray(raw["rotations"], dtype=np.float32) if raw.get("rotations") else None
        quats = np.asarray(raw["quats"], dtype=np.float32) if raw.get("quats") else None
        joints = [str(x) for x in raw.get("joints", [])]
    else:
        raise ValueError(f"不支持的格式: {p.suffix}（用 .npz 或 .json）")

    if positions.ndim != 3 or positions.shape[2] != 3:
        raise ValueError(f"positions 形状应为 (T, J, 3)，实际 {positions.shape}")
    return Motion(positions=positions, rotations=rotations, joints=joints, quats=quats)


def quat_to_euler(q) -> tuple[float, float, float]:
    """四元数 (w,x,y,z) → (yaw, pitch, roll) 度，顺序 Y→X→Z（与 pose_sink.euler_to_quat 一致）。"""
    w, x, y, z = (float(v) for v in q)
    n = (w * w + x * x + y * y + z * z) ** 0.5
    if n <= 0:
        return (0.0, 0.0, 0.0)
    w, x, y, z = w / n, x / n, y / n, z / n
    # R = Ry(yaw) Rx(pitch) Rz(roll)
    r02 = 2.0 * (x * z + w * y)
    r12 = 2.0 * (y * z - w * x)
    r22 = 1.0 - 2.0 * (x * x + y * y)
    r10 = 2.0 * (x * y + w * z)
    r11 = 1.0 - 2.0 * (x * x + z * z)
    pitch = math.asin(max(-1.0, min(1.0, -r12)))
    yaw = math.atan2(r02, r22)
    roll = math.atan2(r10, r11)
    return (math.degrees(yaw), math.degrees(pitch), math.degrees(roll))


def build_tracker_frames(motion: Motion, tracker_map: dict[str, int] | None = None,
                         root_offset=(0.0, 0.0, 0.0)) -> dict[int, np.ndarray]:
    """把骨骼轨迹压成 {tracker_index: (T, 3) 位置}，缺失的角色跳过。"""
    mapping = tracker_map or DEFAULT_MAP
    out: dict[int, np.ndarray] = {}
    for role, idx in mapping.items():
        j = motion.index_of(role)
        if j is None:
            continue
        out[int(idx)] = motion.positions[:, j, :] + np.asarray(root_offset, dtype=np.float32)
    return out


def play(
    motion: Motion,
    fps: float = 60.0,
    loop: bool = False,
    host: str = "127.0.0.1",
    port: int = 9000,
    tracker_map: dict[str, int] | None = None,
    root_offset=(0.0, 0.0, 0.0),
    send_rotation: bool = True,
) -> int:
    """按 fps 推 tracker 数据；返回发送的帧数。"""
    from . import osc

    # 安全闸门：tracking 未显式开启时，绝不发送 /tracking/*（避免影响 VRChat 姿态）
    import os as _os

    if _os.environ.get("VRC_PILOT_ALLOW_TRACKING", "") not in {"1", "true", "yes"}:
        raise RuntimeError(
            "tracking 输出已禁用（pilot.json 的 tracking.enabled=false）；"
            "确认要驱动 FBT 时再临时开启 VRC_PILOT_ALLOW_TRACKING=1"
        )

    frames = build_tracker_frames(motion, tracker_map, root_offset)
    if not frames:
        raise ValueError("没有可用的 tracker（检查 joints 名与 retarget 表）")

    mapping = tracker_map or DEFAULT_MAP
    rot_index: dict[int, int] = {}
    for role, idx in mapping.items():
        j = motion.index_of(role)
        if j is not None and motion.rotations is not None:
            rot_index[int(idx)] = j

    interval = 1.0 / max(1.0, fps)
    start = time.perf_counter()
    frame_no = 0
    while True:
        for i in range(motion.frames):
            for idx, traj in frames.items():
                x, y, z = (float(v) for v in traj[i])
                osc.send(f"/tracking/trackers/{idx}/position", x, y, z, host=host, port=port)
                if send_rotation and idx in rot_index:
                    rx, ry, rz = (float(v) for v in motion.rotations[i, rot_index[idx]])
                    osc.send(f"/tracking/trackers/{idx}/rotation", rx, ry, rz, host=host, port=port)
            frame_no += 1
            target = start + frame_no * interval
            now = time.perf_counter()
            if target > now:
                time.sleep(target - now)
        if not loop:
            break
    return frame_no


def stop(host: str = "127.0.0.1", port: int = 9000, count: int = 8) -> None:
    """停止：把 tracker 的位置归零（VRChat 会退回默认 IK）。"""
    from . import osc

    for idx in range(1, count + 1):
        osc.send(f"/tracking/trackers/{idx}/position", 0.0, 0.0, 0.0, host=host, port=port)
