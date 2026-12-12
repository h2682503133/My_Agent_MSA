"""解析 AI 回复里的 ⟦vrc:动作|参数⟧ 帧块，并分派到执行通道。

格式（来自 main 的真实输出）：
    ⟦vrc:慢慢坐起来|1.8⟧      第二字段 = 秒
    ⟦vrc:转|90⟧               第二字段 = 角度
    ⟦vrc:抬头看你|1.2⟧

支持的括号：⟦⟧、【】、[]
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# ⟦vrc:动作|参数⟧ / 【vrc:…】 / [vrc:…]
BLOCK_RE = re.compile(r'[⟦【\[]\s*vrc\s*[:：]\s*(.*?)\s*[⟧】\]]', re.S)

# 参数是"角度"的动作
ANGLE_ACTIONS = ('转', '转身', '旋转', '面向', '朝向', '转向', '腰转')

# 但只要动作里含这些位移词，参数就一定是"秒"（如"转身走开|3.0"）
LOCOMOTION_HINTS = ('走', '跑', '迈', '退', '前进', '靠近', '离开', '跳过', '绕')

# 走 Kimodo 的整身动作（涉及腿/位移/大幅躯干）
KIMODO_HINTS = (
    '走', '跑', '跳', '坐', '站', '躺', '蹲', '爬', '舞', '鞠躬', '伸懒腰',
    '跨', '迈', '退', '前进', '后退', '踱步', '扭', '弯腰', '跪下',
)

# 直接控制通道（头/手/小幅躯干）
DIRECT_HINTS = (
    '抬头', '低头', '看', '视线', '点头', '摇头', '歪头', '侧头', '眨',
    '挥手', '招手', '伸手', '蹭', '摸', '拍', '握', '指', '比心', '抱',
    '耸肩', '吸气', '呼气', '放松', '绷紧', '挺胸', '含胸',
)

DEFAULT_SECONDS = 1.5
DEFAULT_ANGLE = 90.0
MIN_SECONDS, MAX_SECONDS = 0.8, 8.0

# 固定状态（poses/states.json 里的键）
# (关键词, 目标状态) —— 只声明「段末要到哪个状态」，初态由引擎内部缓存
# 顺序：长短语优先，避免"坐起来"被"坐"抢走
STATE_RULES = [
    # 椅子类优先：只要出现坐具，就是 sit_chair（髋高 0.45，不是坐地 0.12）
    ('椅子', 'sit_chair'),
    ('椅上', 'sit_chair'),
    ('凳', 'sit_chair'),
    ('沙发', 'sit_chair'),
    ('座位', 'sit_chair'),
    ('坐上', 'sit_chair'),
    ('坐起来', 'sit'),
    ('坐起', 'sit'),
    ('起床', 'sit'),
    ('坐下去', 'sit'),
    ('坐下来', 'sit'),
    ('坐地', 'sit'),
    ('坐下', 'sit'),
    ('坐', 'sit'),
    ('躺下', 'lie'),
    ('躺倒', 'lie'),
    ('趴下', 'lie'),
    ('站起来', 'stand'),
    ('起身', 'stand'),
    ('蹲下', 'crouch'),
    ('蹲着', 'crouch'),
    ('跪下', 'kneel'),
    ('跪着', 'kneel'),
    ('蹲', 'crouch'),
    ('跪', 'kneel'),
    ('躺', 'lie'),
    ('趴', 'lie'),
    ('站', 'stand'),
]


@dataclass
class Segment:
    raw: str                 # 原始块文本
    action: str              # 动作描述
    param: float             # 秒 或 角度（按 kind 解释）
    kind: str                # 'seconds' | 'degrees'
    channel: str             # 'kimodo' | 'direct'
    index: int = 0
    frames: int = 0          # 30fps 下的帧数（仅 seconds 有效）
    start_state: str = 'stand'
    end_state: str = 'stand'
    k_index: int = -1        # Kimodo 段在队列里的编号（K0/K1…），-1 表示非 Kimodo

    @property
    def seconds(self) -> float:
        return self.param if self.kind == 'seconds' else MIN_SECONDS

    @property
    def degrees(self) -> float:
        return self.param if self.kind == 'degrees' else 0.0

    def describe(self) -> str:
        unit = 's' if self.kind == 'seconds' else '°'
        return f'#{self.index} {self.action:<12} {self.param:>5.1f}{unit:<2} {self.channel:<7} ({self.frames} 帧)'


def _parse_param(text: str, is_angle: bool) -> tuple[float, str]:
    """把 '1.8' / '90°' / '1.5s' / '' 解析成数值 + 单位类型。"""
    if text is None:
        return (DEFAULT_ANGLE if is_angle else DEFAULT_SECONDS), ('degrees' if is_angle else 'seconds')
    t = text.strip()
    if not t:
        return (DEFAULT_ANGLE if is_angle else DEFAULT_SECONDS), ('degrees' if is_angle else 'seconds')

    is_deg_marked = t.endswith('°') or t.endswith('度')
    is_sec_marked = t.endswith('s') or t.endswith('S') or t.endswith('秒')
    num = re.findall(r'-?\d+(?:\.\d+)?', t)
    value = float(num[0]) if num else (DEFAULT_ANGLE if is_angle else DEFAULT_SECONDS)

    if is_deg_marked:
        return value, 'degrees'
    if is_sec_marked:
        return value, 'seconds'
    return value, ('degrees' if is_angle else 'seconds')


def _classify(action: str) -> str:
    # 整身/位移优先：「转身走开」归 Kimodo，不归角度
    if any(k in action for k in KIMODO_HINTS):
        return 'kimodo'
    if any(k in action for k in ANGLE_ACTIONS):
        return 'angle-action'
    if any(k in action for k in DIRECT_HINTS):
        return 'direct'
    # 没命中：短动作默认直接控制
    return 'direct'


def parse_reply(text: str) -> tuple[list[Segment], str]:
    """返回 (段列表, 去掉帧块后的台词)。"""
    segments: list[Segment] = []
    for i, m in enumerate(BLOCK_RE.finditer(text)):
        body = m.group(1).strip()
        if not body:
            continue
        if '|' in body or '｜' in body:
            parts = re.split(r'[|｜]', body, maxsplit=1)
            action, param_text = parts[0], parts[1]
        else:
            action, param_text = body, ''

        action = action.strip()
        has_loc = any(k in action for k in LOCOMOTION_HINTS)
        is_angle = any(k in action for k in ANGLE_ACTIONS) and not has_loc
        value, kind = _parse_param(param_text, is_angle)

        if kind == 'seconds':
            value = max(MIN_SECONDS, min(MAX_SECONDS, value))

        channel = _classify(action)
        if channel == 'angle-action':
            channel = 'direct'   # 转身/面向：直接控制 yaw，不需要 Kimodo

        seg = Segment(raw=m.group(0), action=action, param=value, kind=kind,
                      channel=channel, index=i)
        if kind == 'seconds':
            seg.frames = int(round(value * 30))
        segments.append(seg)

    lines = text
    for m in BLOCK_RE.finditer(text):
        lines = lines.replace(m.group(0), '')
    lines = re.sub(r'\n{3,}', '\n\n', lines).strip()

    warnings = assign_states(segments)
    for w in warnings:
        print('[warn]', w)
    return segments, lines


# 禁止直接切换的状态对：坐地 <-> 坐椅 没有合理过渡，必须先站起再坐
FORBIDDEN_TRANSITIONS = {
    ('sit', 'sit_chair'),
    ('sit_chair', 'sit'),
}


def assign_states(segments: list[Segment], initial: str = 'stand') -> list[str]:
    """按顺序推演每个段落的起止状态，并给 Kimodo 段编号 K0/K1/…

    只改终态：初态永远取引擎内部缓存的当前状态。
    返回警告列表（例如发生了被禁止的状态切换）。
    """
    warnings: list[str] = []
    current = initial
    k = 0
    for seg in segments:
        target = None
        for kw, to_state in STATE_RULES:
            if kw in seg.action:
                target = to_state
                break
        seg.start_state = current          # 初态只取引擎内部缓存
        if target:
            if (current, target) in FORBIDDEN_TRANSITIONS:
                warnings.append(
                    f'禁止直接切换 {current} -> {target}（动作: {seg.action}），已忽略该状态变化')
                target = None                  # 状态保持不变
            else:
                current = target
        seg.end_state = current
        if seg.channel == 'kimodo':
            seg.k_index = k
            k += 1
    return warnings


def main() -> int:
    import sys

    samples = [
        '叮——早安,主人 ♡\n\n⟦vrc:慢慢坐起来|1.8⟧\n⟦vrc:抬头看你|1.2⟧',
        '⟦vrc:转|90⟧ 好的，我转过去。',
        '⟦vrc:向左看|1.5⟧',
        '⟦vrc:挥手|2.0⟧ 再见啦 ⟦vrc:转身走开|3.0⟧',
        '【vrc:点头|0.9】嗯嗯',
        '[vrc:蹭手|1.3]',
    ]
    if len(sys.argv) > 1 and sys.argv[1] == '--stdin':
        samples = [sys.stdin.read()]

    for s in samples:
        segs, speech = parse_reply(s)
        print('=' * 70)
        print('输入:', s.replace('\n', ' ⏎ ')[:70])
        print('台词:', speech.replace('\n', ' ⏎ ')[:70])
        if not segs:
            print('  (无动作段)')
        for seg in segs:
            print('  ' + seg.describe())
        if segs:
            print('  总计: %.2f s / %d 帧' % (
                sum(x.seconds for x in segs), sum(x.frames for x in segs)))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
