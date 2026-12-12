"""把 Kimodo 的一次生成结果（位置 + 全局旋转）更新到 states.json 的单个状态。

生成：
    python -m kimodo.scripts.generate "prompt..." --duration 5 --output out\\x.npz
更新：
    python tools/kimodo_state_rot.py out\\x.npz lie
    python tools/kimodo_state_rot.py out\\x.npz sit_chair --frame 120

旋转约定：Kimodo 世界旋转 R → OpenVR：R' = M·R·M，M = diag(-1, 1, -1)（x 镜像 + z 翻转），
再转成四元数 (w, x, y, z) 发给 tracker。
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
STATES = ROOT / "poses" / "states.json"

SOMA30_MAP = [0, 1, 2, 3, 4, 5, 6, 8, 9, 10, 11, 12, 13, 14, 18, 28,
              39, 40, 41, 42, 46, 56, 67, 68, 69, 70, 72, 73, 74, 75]
NAMES30 = [
    'Hips', 'Spine1', 'Spine2', 'Chest', 'Neck1', 'Neck2', 'Head', 'Jaw',
    'LeftEye', 'RightEye', 'LeftShoulder', 'LeftArm', 'LeftForeArm', 'LeftHand',
    'LeftHandThumbEnd', 'LeftHandMiddleEnd',
    'RightShoulder', 'RightArm', 'RightForeArm', 'RightHand',
    'RightHandThumbEnd', 'RightHandMiddleEnd',
    'LeftLeg', 'LeftShin', 'LeftFoot', 'LeftToeBase',
    'RightLeg', 'RightShin', 'RightFoot', 'RightToeBase',
]
IDX30 = {n: i for i, n in enumerate(NAMES30)}

# tracker 编号 -> 关节名（与 states.json 的 _roles 对应）
TRACKER_JOINTS = {
    0: 'Hips',
    1: 'LeftFoot',
    2: 'RightFoot',
    3: 'Chest',
    4: 'LeftShin',
    5: 'RightShin',
    6: 'LeftForeArm',
    7: 'RightForeArm',
}

M = np.diag([-1.0, 1.0, -1.0])


def mat_to_quat(r: np.ndarray) -> list[float]:
    """3x3 旋转矩阵 → 四元数 (w, x, y, z)。"""
    t = np.trace(r)
    if t > 0:
        s = np.sqrt(t + 1.0) * 2
        w = 0.25 * s
        x = (r[2, 1] - r[1, 2]) / s
        y = (r[0, 2] - r[2, 0]) / s
        z = (r[1, 0] - r[0, 1]) / s
    elif r[0, 0] > r[1, 1] and r[0, 0] > r[2, 2]:
        s = np.sqrt(1.0 + r[0, 0] - r[1, 1] - r[2, 2]) * 2
        w = (r[2, 1] - r[1, 2]) / s
        x = 0.25 * s
        y = (r[0, 1] + r[1, 0]) / s
        z = (r[0, 2] + r[2, 0]) / s
    elif r[1, 1] > r[2, 2]:
        s = np.sqrt(1.0 + r[1, 1] - r[0, 0] - r[2, 2]) * 2
        w = (r[0, 2] - r[2, 0]) / s
        x = (r[0, 1] + r[1, 0]) / s
        y = 0.25 * s
        z = (r[1, 2] + r[2, 1]) / s
    else:
        s = np.sqrt(1.0 + r[2, 2] - r[0, 0] - r[1, 1]) * 2
        w = (r[1, 0] - r[0, 1]) / s
        x = (r[0, 2] + r[2, 0]) / s
        y = (r[1, 2] + r[2, 1]) / s
        z = 0.25 * s
    q = np.array([w, x, y, z], dtype=np.float64)
    q /= np.linalg.norm(q)
    if q[0] < 0:
        q = -q
    return [round(float(v), 6) for v in q]


def convert(joints: np.ndarray, rots: np.ndarray) -> dict:
    p = joints.astype(np.float64).copy()
    p[:, 0] *= -1.0       # x 镜像
    p[:, 2] *= -1.0       # 朝 -z

    def pos(name: str):
        return [round(float(v), 3) for v in p[IDX30[name]]]

    trackers = {str(i): pos(j) for i, j in TRACKER_JOINTS.items()}
    rotations = {}
    for i, j in TRACKER_JOINTS.items():
        r = rots[IDX30[j]]
        rotations[str(i)] = mat_to_quat(M @ r @ M)

    head = p[IDX30['Head']]
    lh = p[IDX30['LeftHand']]
    rh = p[IDX30['RightHand']]

    def hand(pt):
        return {
            'pos': [round(float(pt[0]), 3), round(float(pt[1] - 0.06), 3), round(float(pt[2]), 3)],
            'yaw': 0.0, 'pitch': -80.0, 'roll': 0.0,
        }

    return {
        'hmd': {
            'pos': [round(float(head[0]), 3), round(float(head[1]), 3), round(float(head[2]), 3)],
            'yaw': 0.0, 'pitch': -8.0, 'roll': 0.0,
        },
        'trackers': trackers,
        'rotations': rotations,
        'controllers': {'left': hand(lh), 'right': hand(rh)},
    }


def pick_frame(joints_all: np.ndarray, rots_all: np.ndarray, hint: str) -> tuple[int, dict]:
    best, best_score, best_info = 0, 1e9, {}
    for i in range(joints_all.shape[0]):
        j = joints_all[i]
        hip_y = j[IDX30['Hips']][1]
        feet_y = (j[IDX30['LeftFoot']][1] + j[IDX30['RightFoot']][1]) / 2
        head_y = j[IDX30['Head']][1]
        span = float(np.ptp(j[:, 0]) + np.ptp(j[:, 2]))
        score = abs(min(feet_y, 0.0)) * 10
        if hint == 'lie':
            score += abs(hip_y - 0.12) * 5 + abs(head_y - 0.15) * 5
        elif hint in ('sit', 'sit_chair'):
            score += abs(hip_y - (0.13 if hint == 'sit' else 0.55)) * 5
        elif hint == 'kneel':
            score += abs(hip_y - 0.28) * 5
        else:
            score += abs(hip_y - 0.95) * 5
        if score < best_score:
            best, best_score = i, score
            best_info = {'hip_y': round(float(hip_y), 3), 'feet_y': round(float(feet_y), 3), 'head_y': round(float(head_y), 3)}
    return best, best_info


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('npz')
    ap.add_argument('state')
    ap.add_argument('--frame', type=int, default=-1)
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args()

    data = np.load(args.npz, allow_pickle=True)
    pj = data['posed_joints'][:, SOMA30_MAP, :]
    gr = data['global_rot_mats'][:, SOMA30_MAP, :, :]

    if args.frame >= 0:
        frame = args.frame
        info = {}
    else:
        frame, info = pick_frame(pj, gr, args.state)
    state = convert(pj[frame], gr[frame])
    print(f'  frame {frame} -> hip={state["trackers"]["0"]} hmd={state["hmd"]["pos"]}')
    if info:
        print(f'  {info}')

    if args.dry_run:
        return 0

    doc = json.loads(STATES.read_text(encoding='utf-8'))
    backup = STATES.with_suffix('.json.bak')
    shutil.copyfile(STATES, backup)
    old = doc['states'].get(args.state, {})
    doc['states'][args.state] = {'label': old.get('label', args.state), **state}
    STATES.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'  已更新 {args.state}（含 {len(state["rotations"])} 个旋转）')
    return 0


if __name__ == '__main__':
    sys.exit(main())
