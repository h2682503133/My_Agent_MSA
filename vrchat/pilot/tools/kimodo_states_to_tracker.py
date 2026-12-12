"""把 Kimodo 生成的状态姿势（30 关节）映射成 pilot 的 tracker/手柄/HMD 参数。

输入：D:\\DuanKou\\tools\\kimodo\\kimodo_states30.npz
输出：vrchat/pilot/poses/states.json 的 states 段（保留原有 label/备注）

映射：
    髋   = Hips         胸  = Chest
    左脚 = LeftFoot     右脚 = RightFoot
    左膝 = LeftShin     右膝 = RightShin
    左肘 = LeftForeArm  右肘 = RightForeArm
    左手 = LeftHand     右手 = RightHand（转成手柄 pos/pitch）
    HMD  = Head 位置，pitch 固定 -8°

坐标：Kimodo 的 +x 是角色左侧 → 取反成 OpenVR 的 +x（右）；z 取反（Kimodo 朝 +z，OpenVR 朝 -z）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

SOMA30 = [
    'Hips', 'Spine1', 'Spine2', 'Chest', 'Neck1', 'Neck2', 'Head', 'Jaw',
    'LeftEye', 'RightEye', 'LeftShoulder', 'LeftArm', 'LeftForeArm', 'LeftHand',
    'LeftHandThumbEnd', 'LeftHandMiddleEnd',
    'RightShoulder', 'RightArm', 'RightForeArm', 'RightHand',
    'RightHandThumbEnd', 'RightHandMiddleEnd',
    'LeftLeg', 'LeftShin', 'LeftFoot', 'LeftToeBase',
    'RightLeg', 'RightShin', 'RightFoot', 'RightToeBase',
]

IDX = {name: i for i, name in enumerate(SOMA30)}

SRC = Path(r'D:\DuanKou\tools\kimodo\kimodo_states30.npz')
DST = Path(r'E:\github\My_Agent_MSA\windows\vrc-pilot\poses\states.json')

LABELS = {
    'stand': '站立', 'sit': '坐姿（地面）', 'sit_chair': '坐椅子',
    'crouch': '蹲姿', 'kneel': '跪姿', 'lie': '躺姿',
}

# 手部相对手腕的偏移（Kimodo 只有手关节，没有掌心朝向）
HAND_DROP = 0.06


def convert(pos: np.ndarray) -> dict:
    """pos: (30,3) Kimodo 世界坐标 → pilot 参数。"""
    p = pos.astype(np.float64).copy()
    p[:, 0] *= -1.0      # 镜像 x
    p[:, 2] *= -1.0      # 朝 -z

    def at(name: str):
        return [round(float(v), 3) for v in p[IDX[name]]]

    trackers = {
        '0': at('Hips'),
        '1': at('LeftFoot'),
        '2': at('RightFoot'),
        '3': at('Chest'),
        '4': at('LeftShin'),
        '5': at('RightShin'),
        '6': at('LeftForeArm'),
        '7': at('RightForeArm'),
    }
    head = p[IDX['Head']]
    lh = p[IDX['LeftHand']]
    rh = p[IDX['RightHand']]

    def hand(pt):
        return {
            'pos': [round(float(pt[0]), 3), round(float(pt[1] - HAND_DROP), 3), round(float(pt[2]), 3)],
            'yaw': 0.0,
            'pitch': -80.0,
            'roll': 0.0,
        }

    return {
        'hmd': {
            'pos': [round(float(head[0]), 3), round(float(head[1]), 3), round(float(head[2]), 3)],
            'yaw': 0.0,
            'pitch': -8.0,
            'roll': 0.0,
        },
        'trackers': trackers,
        'controllers': {'left': hand(lh), 'right': hand(rh)},
    }


def main() -> int:
    data = np.load(SRC)
    states = {}
    for key in sorted(k[:-4] for k in data.keys() if k.endswith('_pos')):
        states[key] = convert(data[f'{key}_pos'])
        hip = states[key]['trackers']['0']
        print(f'  {key:<10} hip={hip} hmd={states[key]["hmd"]["pos"]}')

    doc = {
        '_comment': 'VRChat FBT 固定状态库（由 Kimodo 生成后自动转换，2026-12-01）',
        '_roles': 'Trk0 Waist, Trk1 LeftFoot, Trk2 RightFoot, Trk3 Chest, Trk4 LeftKnee, Trk5 RightKnee, Trk6 LeftElbow, Trk7 RightElbow',
        '_source': str(SRC),
        'states': {k: {'label': LABELS.get(k, k), **v} for k, v in states.items()},
    }
    DST.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding='utf-8')
    print('已写出', DST)
    return 0


if __name__ == '__main__':
    sys.exit(main())
