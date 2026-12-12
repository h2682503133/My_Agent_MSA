"""把 Kimodo 生成的 .npz 动作转成 pilot 能播的格式（8 点 tracker 轨迹）。

Kimodo 的 npz 里带 `posed_joints`（世界坐标，米），是 SOMA30 骨架。
我们只取 8 个关节对到 tracker：

    0 髋    = Hips
    1 左脚  = LeftFoot
    2 右脚  = RightFoot
    3 胸    = Chest
    4 左膝  = LeftShin（SOMA 里 LeftShin 就是膝关节）
    5 右膝  = RightShin
    6 左肘  = LeftForeArm（SOMA 里 LeftForeArm 就是肘关节）
    7 右肘  = RightForeArm

用法：
    python kimodo_to_pilot.py out.npz -o motions/kimodo_wave.npz
    python kimodo_to_pilot.py out.npz -o motions/kimodo_wave.npz --ground
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np

ROLE_JOINTS = [
    ("hip", "Hips"),
    ("left_foot", "LeftFoot"),
    ("right_foot", "RightFoot"),
    ("chest", "Chest"),
    ("left_knee", "LeftShin"),
    ("right_knee", "RightShin"),
    ("left_elbow", "LeftForeArm"),
    ("right_elbow", "RightForeArm"),
]

# 若 npz 里没有关节名，用 SOMA30 的标准顺序（见 kimodo/skeleton/definitions.py）
SOMA30_ORDER = [
    "Hips", "Spine1", "Spine2", "Chest", "Neck1", "Neck2", "Head", "Jaw",
    "LeftEye", "RightEye", "LeftShoulder", "LeftArm", "LeftForeArm", "LeftHand",
    "LeftHandThumbEnd", "LeftHandMiddleEnd",
    "RightShoulder", "RightArm", "RightForeArm", "RightHand",
    "RightHandThumbEnd", "RightHandMiddleEnd",
    "LeftLeg", "LeftShin", "LeftFoot", "LeftToeBase",
    "RightLeg", "RightShin", "RightFoot", "RightToeBase",
]



SOMA77_ORDER = [
    'Hips', 'Spine1', 'Spine2', 'Chest', 'Neck1', 'Neck2', 'Head', 'HeadEnd', 'Jaw',
    'LeftEye', 'RightEye', 'LeftShoulder', 'LeftArm', 'LeftForeArm', 'LeftHand',
    'LeftHandThumb1', 'LeftHandThumb2', 'LeftHandThumb3', 'LeftHandThumbEnd',
    'LeftHandIndex1', 'LeftHandIndex2', 'LeftHandIndex3', 'LeftHandIndex4', 'LeftHandIndexEnd',
    'LeftHandMiddle1', 'LeftHandMiddle2', 'LeftHandMiddle3', 'LeftHandMiddle4', 'LeftHandMiddleEnd',
    'LeftHandRing1', 'LeftHandRing2', 'LeftHandRing3', 'LeftHandRing4', 'LeftHandRingEnd',
    'LeftHandPinky1', 'LeftHandPinky2', 'LeftHandPinky3', 'LeftHandPinky4', 'LeftHandPinkyEnd',
    'RightShoulder', 'RightArm', 'RightForeArm', 'RightHand',
    'RightHandThumb1', 'RightHandThumb2', 'RightHandThumb3', 'RightHandThumbEnd',
    'RightHandIndex1', 'RightHandIndex2', 'RightHandIndex3', 'RightHandIndex4', 'RightHandIndexEnd',
    'RightHandMiddle1', 'RightHandMiddle2', 'RightHandMiddle3', 'RightHandMiddle4', 'RightHandMiddleEnd',
    'RightHandRing1', 'RightHandRing2', 'RightHandRing3', 'RightHandRing4', 'RightHandRingEnd',
    'RightHandPinky1', 'RightHandPinky2', 'RightHandPinky3', 'RightHandPinky4', 'RightHandPinkyEnd',
    'LeftLeg', 'LeftShin', 'LeftFoot', 'LeftToeBase', 'LeftToeEnd',
    'RightLeg', 'RightShin', 'RightFoot', 'RightToeBase', 'RightToeEnd',
]

def load_kimodo_npz(path: Path) -> tuple[np.ndarray, list[str] | None]:
    data = np.load(path, allow_pickle=False)
    keys = list(data.keys())
    print(f"  npz keys: {keys}")

    joints = None
    for k in ("joint_names", "joints", "bone_names"):
        if k in data:
            joints = [str(x) for x in data[k]]
            break

    pts = None
    for k in ("posed_joints", "joint_positions", "positions"):
        if k in data:
            pts = np.asarray(data[k], dtype=np.float32)
            break
    if pts is None:
        raise SystemExit(f"找不到关节坐标数组（已有: {keys}）")

    pts = np.squeeze(pts)  # 去掉可能的 batch 维
    if pts.ndim != 3 or pts.shape[-1] != 3:
        raise SystemExit(f"关节坐标形状异常: {pts.shape}")
    return pts, joints


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("src", help="Kimodo 输出的 .npz")
    ap.add_argument("-o", "--out", required=True, help="输出的 .npz（pilot 格式）")
    ap.add_argument("--ground", action="store_true",
                    help="把最低点对齐到地面（脚底 y=0）")
    ap.add_argument("--scale", type=float, default=1.0, help="整体缩放")
    ap.add_argument("--no-mirror-x", action="store_true",
                    help="不翻转 x（Kimodo 的 +x 是角色左侧，OpenVR 的 +x 是右侧，默认翻转）")
    ap.add_argument("--flip-z", action="store_true",
                    help="翻转 z（Kimodo 朝 +z，OpenVR 朝 -z；默认不翻，播出来方向反了再加这个）")
    ns = ap.parse_args()

    pts, joints = load_kimodo_npz(Path(ns.src))
    n_frames, n_joints = pts.shape[0], pts.shape[1]
    print(f"  帧数 {n_frames}, 关节数 {n_joints}")

    if joints:
        names = joints
    elif n_joints == 77:
        names = SOMA77_ORDER
    elif n_joints == 30:
        names = SOMA30_ORDER
    else:
        raise SystemExit(f"未知骨架规模: {n_joints} 关节，请显式提供关节名")
    if len(names) != n_joints:
        print(f"  警告: 关节名数量({len(names)})与数据({n_joints})不一致，按前 {n_joints} 个处理")
        names = (names + [f"J{i}" for i in range(n_joints)])[:n_joints]

    idx = {name: i for i, name in enumerate(names)}
    missing = [j for _, j in ROLE_JOINTS if j not in idx]
    if missing:
        raise SystemExit(f"缺少关节: {missing}（可用: {names}）")

    out_pos = np.zeros((n_frames, len(ROLE_JOINTS), 3), dtype=np.float32)
    for k, (role, jname) in enumerate(ROLE_JOINTS):
        out_pos[:, k, :] = pts[:, idx[jname], :] * ns.scale

    if not ns.no_mirror_x:
        out_pos[:, :, 0] *= -1.0
        print("  坐标: x 已镜像（Kimodo 左侧 -> OpenVR 右侧）")
    if ns.flip_z:
        out_pos[:, :, 2] *= -1.0
        print("  坐标: z 已翻转（朝 +z -> 朝 -z）")

    if ns.ground:
        floor = float(out_pos[:, :, 1].min())
        out_pos[:, :, 1] -= floor
        print(f"  地面校正: 下移 {floor:.3f} m")

    out_path = Path(ns.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    np.savez(
        out_path,
        positions=out_pos,
        joints=np.array([r for r, _ in ROLE_JOINTS]),
        fps=np.array([30.0], dtype=np.float32),
    )
    print(f"  已写出 {out_path}  （{n_frames} 帧 × {len(ROLE_JOINTS)} 点）")
    print("  下一句: python tools/motion_to_pilot.py " + str(out_path) + " --fps 30 --loops 3")
    return 0


if __name__ == "__main__":
    sys.exit(main())
