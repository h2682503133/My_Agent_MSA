"""用 Kimodo 的一次生成结果更新 states.json 里的单个状态。

生成：
    python -m kimodo.scripts.generate "prompt..." --duration 5 --output out\\x.npz
更新（自动挑选"脚在地面、膝盖高于脚"的那一帧）：
    python tools/kimodo_state_update.py out\\x.npz crouch
    python tools/kimodo_state_update.py out\\x.npz kneel --frame 120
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
TOOLS = Path(__file__).resolve().parent

# 77 -> 30 关节映射（SOMA）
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
IDX = {n: i for i, n in enumerate(NAMES30)}

sys.path.insert(0, str(TOOLS))
from kimodo_states_to_tracker import convert  # noqa: E402


def score_frame(joints: np.ndarray) -> tuple[float, dict]:
    """给每一帧打分：脚要贴地，膝盖要明显高于脚（不是盘腿），髋要低。"""
    feet_y = (joints[IDX['LeftFoot']][1] + joints[IDX['RightFoot']][1]) / 2
    toe_y = (joints[IDX['LeftToeBase']][1] + joints[IDX['RightToeBase']][1]) / 2
    knee_y = (joints[IDX['LeftShin']][1] + joints[IDX['RightShin']][1]) / 2
    hip_y = joints[IDX['Hips']][1]

    ground = abs(min(feet_y, toe_y))          # 越低越好
    knee_above = max(0.0, 0.15 - (knee_y - feet_y))  # 膝盖要高于脚 15cm
    hip_pen = abs(hip_y - 0.45) * 2           # 髋高期望 0.45 上下
    return ground * 10 + knee_above * 10 + hip_pen, {
        'feet_y': round(float(feet_y), 3), 'toe_y': round(float(toe_y), 3),
        'knee_y': round(float(knee_y), 3), 'hip_y': round(float(hip_y), 3),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('npz')
    ap.add_argument('state')
    ap.add_argument('--frame', type=int, default=-1, help='指定帧；默认自动挑选')
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args()

    data = np.load(args.npz, allow_pickle=True)
    pj = data['posed_joints']                     # (frames, 77, 3)
    joints_all = pj[:, SOMA30_MAP, :]             # (frames, 30, 3)

    if args.frame >= 0:
        best = args.frame
        info = {}
    else:
        scores = [(score_frame(joints_all[i])[0], i, score_frame(joints_all[i])[1])
                  for i in range(joints_all.shape[0])]
        scores.sort()
        best = scores[0][1]
        info = scores[0][2]
        print('  候选前 5 帧：')
        for s, i, meta in scores[:5]:
            print(f'    frame {i:3d} score={s:.3f} {meta}')

    joints = joints_all[best]
    state = convert(joints)
    print(f'  选中 frame {best} -> hip={state["trackers"]["0"]} hmd={state["hmd"]["pos"]}')
    if info:
        print(f'  （{info}）')

    if args.dry_run:
        return 0

    doc = json.loads(STATES.read_text(encoding='utf-8'))
    backup = STATES.with_suffix('.json.bak')
    shutil.copyfile(STATES, backup)
    old = doc['states'].get(args.state, {})
    doc['states'][args.state] = {'label': old.get('label', args.state), **state}
    if '_comment' in doc:
        doc['_comment'] = doc['_comment'].split('（源:')[0]
    STATES.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'  已更新 {args.state}（备份 {backup.name}）')
    return 0


if __name__ == '__main__':
    sys.exit(main())
