"""正文动作表达式解析（渠道侧，不依赖 orchestrator）。

框定：⟦vrc:…⟧（也兼容 【vrc:…】）

设计目标（用户要求）：模型写的是**自然语言**，解析端要"尽量匹配"而不是"只认精确词表"。
一个 ⟦⟧ 块最多产出一个动作（对应"一段一个动作"的习惯），块内可以夹带大量描写。

匹配规则：
  1) 整块扫描动作词（不要求出现在开头），按"动词权重"取最高分的一个；
  2) 否定抑制：方向词前 4 字内有 没有/没/别/不 → 不算；
  3) 落位抑制：`停在一步远`／`停在对方面前` 这类表示位置的，不算 stop；
  4) 光杆"转"抑制：只认 转身/转过身/转过来/转向/扭头/转头（避免"关节转"误触发）；
  5) 量词换算：半步 0.25s、三步 1.5s、X 米 ≈ X 秒、X 寸 0.3s，clamp 0.2–3s；
  6) 未命中 → 静默忽略（该块当作旁白，不产生动作）；
  7) 一个块可以产出多个动作：例如「坐在椅子上把腿再张开一点」= 切姿态 + 调幅度。

返回：
    {"text": 去掉 ⟦vrc:…⟧ 后的正文, "actions": [...], "unknown": [...], "matched": [...]}
"""

from __future__ import annotations

import re

def _pose_groups() -> set[str]:
    """姿态“组意词”来自 poses.json 的 keywords[0]；取不到时为空集合。"""
    try:
        from app import poses as _poses
        return _poses.group_words()
    except Exception:  # noqa: BLE001
        return set()


_POSE_GROUPS: set[str] = set()

_FRAME = re.compile(r"⟦\s*vrc\s*[:：]\s*(.*?)⟧", re.DOTALL)
_FRAME_ALT = re.compile(r"【\s*vrc\s*[:：]\s*(.*?)】", re.DOTALL)
_FRAME_BRACKET = re.compile(r"\[\s*vrc\s*[:：]\s*(.*?)\]", re.DOTALL)

NEG = re.compile(r"(没有|没|别|不|尚未|未曾|甭)")
STOP_PLACE = re.compile(r"停(在|于)(?!原地|这|那|此处|这儿|那儿)")

# (动作, 权重, 正则)
# 表情词表（GoGoLoco 轮盘 1–8）：1 挥手 / 2 鼓掌 / 3 指 / 4 欢呼 / 5 跳舞 / 6 后空翻 / 7 难过 / 8 倒地
EMOTE_MAP = {
    "挥手": 1, "招手": 1, "摆手": 1,
    "鼓掌": 2, "拍手": 2, "鼓掌": 2,
    "指": 3, "指一指": 3, "指着": 3,
    "欢呼": 4, "庆祝": 4, "万岁": 4,
    "跳舞": 5, "舞蹈": 5, "跳个舞": 5,
    "后空翻": 6, "空翻": 6,
    "难过": 7, "伤心": 7, "委屈": 7,
    "倒地": 8, "躺倒": 8, "装死": 8,
}

_VERBS = [
    ("forward", 5, re.compile(r"(往前走|往前迈|向前走|向前迈|走上前|走过去|走向|走近|靠近|迈步|迈了|走在|往前|前进)")),
    ("back", 5, re.compile(r"(往后退|后退|退后|倒退|退开)")),
    ("left", 4, re.compile(r"(左移|往左走|向左走)")),
    ("right", 4, re.compile(r"(右移|往右走|向右走)")),
    ("turn", 5, re.compile(r"(转身|转过身|转过来|转向|扭头|转头|回过身|转(?=\s*-?\s*\d))")),
    ("jump", 5, re.compile(r"(跳起来|跳一下|纵身|蹦|跳(?!舞))")),
    ("emote", 6, re.compile(r"(挥手|招手|摆手|鼓掌|拍手|指着|指一指|欢呼|庆祝|万岁|跳舞|舞蹈|跳个舞|后空翻|空翻|难过|伤心|委屈|倒地|躺倒|装死)")),
    ("stop", 3, re.compile(r"(停下|停步|停住|站住|别动|不要动|不动了|停在原地|停(?=$|[\s,，。]))")),
]

# 预设动作只接受显式编号（每个模型的编号含义不同，不写死名字）：
#   ⟦vrc:动作|3⟧  → VRCEmote = 3
#   ⟦vrc:动作|停⟧ / ⟦vrc:动作|0⟧ → VRCEmote = 0（关闭，开关式参数必须显式关）

_TURN_DEG = re.compile(r"(?:转身|转过来|转过身|转过)\s*(?:了)?\s*(-?\d+(?:\.\d+)?)\s*度?")
_NUM = re.compile(r"(\d+(?:\.\d+)?|[一二两三四五六七八九十半]+)")
_QTY = re.compile(r"(\d+(?:\.\d+)?|[一二两三四五六七八九十半]+)\s*(步|米|寸|厘米)")
_CN = {"半": 0.5, "一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
       "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _to_number(token: str) -> float | None:
    token = token.strip()
    if not token:
        return None
    if token in _CN:
        # 组合数字（十一、二十三）
        total = 0
        for ch in token:
            if ch == "十":
                total = (total or 1) * 10
            else:
                total += _CN.get(ch, 0)
        return float(total or _CN.get(token, 1))
    try:
        return float(token)
    except ValueError:
        return None


def _duration_from(block: str, direction_ups: float = 0.5) -> float | None:
    m = _QTY.search(block)
    if not m:
        return None
    n = _to_number(m.group(1))
    if n is None:
        return None
    unit = m.group(2)
    # 标定：走路速度实测 2.0 m/s（VelocityMagnitude 恒定），一步 ≈ 1 米
    SPEED_MPS = 2.0
    if unit == "步":
        return max(0.2, min(3.0, direction_ups * n))
    if unit in ("米",):
        return max(0.2, min(3.0, n / SPEED_MPS))
    if unit in ("寸", "厘米"):
        return max(0.2, min(3.0, (n / 100.0) / SPEED_MPS))
    return None


_BARE_NUM = re.compile(r"(?:^|[\s|])(\d+(?:\.\d+)?)(?=$|[\s|])")
_SIGNED_NUM = re.compile(r"(?<![\d.])(-?\d+(?:\.\d+)?)")


def _normalize(block: str) -> str:
    text = block.strip()
    text = text.replace("|", " ")
    return text


def _match_block(block: str) -> dict | None:
    text = _normalize(block)
    if not text:
        return None

    # 姿态：⟦vrc:姿态|0.79⟧（Go/PoseRadial 连续量）/ ⟦vrc:坐⟧ / ⟦vrc:站立⟧
    m_pose = re.match(r"^姿态\s*[| ]?\s*(\d+(?:\.\d+)?)\s*$", text)
    if m_pose:
        return {"name": "pose", "args": {"value": float(m_pose.group(1))}}
    m_sit = re.match(r"^(?:坐|坐下|坐着)\s*[| ]?\s*(\d+(?:\.\d+)?)?\s*$", text)
    if m_sit:
        args = {}
        if m_sit.group(1) is not None:
            args["value"] = float(m_sit.group(1))
        return {"name": "pose", "args": args}
    # 站立：不再要求整块就是这几个字，“站起来/直起身/站好”这类句式都认
    STAND_RE = r"(站立|站起(?:来)?|起身|起立|站直|站好|直起身|挺直身子|重新站起|起开)"
    if re.search(STAND_RE, text):
        return {"name": "stand", "args": {}}

    # 显式编号：⟦vrc:动作 5⟧ / ⟦vrc:emote|5⟧ / ⟦vrc:动作|停⟧
    m_explicit = re.match(r"^(?:动作|emote)\s*(\d+)\s*$", text)
    if m_explicit:
        return {"name": "emote", "args": {"index": max(0, min(8, int(m_explicit.group(1))))}}
    if re.match(r"^(?:动作|emote)\s*(?:停|关|关闭|结束|取消)\s*$", text):
        return {"name": "emote", "args": {"index": 0}}

    # 先用显式数字（转 45 度、转 90）
    best = None
    for name, weight, pat in _VERBS:
        for m in pat.finditer(text):
            left = text[max(0, m.start() - 4):m.start()]
            if NEG.search(left):
                continue
            if name == "stop" and STOP_PLACE.search(text):
                continue
            if name == "turn" and m.group(0) == "转" and not re.match(r"\s*-?\s*\d", text[m.end():]):
                continue  # 光杆"转"不认（但 "转 90" 要认）
            cand = (weight, name, m.start(), m.group(0))
            if best is None or cand[0] > best[0]:
                best = cand
            break  # 同一动作只取第一次命中
    # 视野：抬头/低头/左看/右看（与“转身”区分：这里只说看的方向）
    LOOK_WORDS = {
        # 抬头：头往上 / 视线朝上
        "抬头": "up", "抬起头": "up", "仰头": "up", "仰起头": "up", "仰视": "up",
        "抬头看": "up", "向上看": "up", "往上看": "up", "看向上方": "up", "看上方": "up",
        "看天": "up", "望天": "up", "看天花板": "up", "看上头": "up",
        "抬起来": "up", "往上抬": "up", "抬高一点": "up", "头抬高": "up",
        # 低头：头往下 / 视线朝下（不含眼神、眼帘这类表情词）
        "低头": "down", "低下头": "down", "垂下头": "down", "垂头": "down", "垂首": "down",
        "俯首": "down", "俯视": "down", "低头看": "down", "向下看": "down", "往下看": "down",
        "看向下方": "down", "看下方": "down", "看地": "down", "看脚下": "down", "看地板": "down",
        "低下去": "down", "往下低": "down", "压低一点": "down", "头压低": "down",
        "埋下头": "down", "埋着头": "down", "脸朝下": "down", "低下头去": "down",
        # 左右
        "左看": "left", "向左看": "left", "看向左边": "left", "看左边": "left", "瞥向左边": "left",
        "右看": "right", "向右看": "right", "看向右边": "right", "看右边": "right", "瞥向右边": "right",
    }
    # 动词式表达（低下去 / 抬起来 …）必须句子里同时有“头”，避免误判
    NEED_HEAD = {
        "低下去", "往下低", "往下低一点", "压低一点", "头压低",
        "埋下头", "埋着头", "低下头去", "脸朝下",
        "抬起来", "往上抬", "抬高一点", "头抬高",
    }
    hit_word = None
    for w in sorted(LOOK_WORDS, key=len, reverse=True):
        if w not in text:
            continue
        if w in NEED_HEAD and "头" not in text:
            continue
        hit_word = w
        break
    if hit_word:
        direction = LOOK_WORDS[hit_word]
        # 俯仰/偏航同速：实测 216°/s（转身 AngularY 实测 216，抬头 350ms 从顶回平视 ≈ 80°）
        LOOK_DEG_PER_SEC = 216.0
        FRAME = 1 / 60.0
        m = _BARE_NUM.search(text)
        degrees = float(m.group(1)) if m else 0.0
        if degrees > 0:
            secs = degrees / LOOK_DEG_PER_SEC
            frames = max(1, int(round(secs / FRAME)))
            args = {"direction": direction, "seconds": round(frames * FRAME, 3), "degrees": degrees}
        else:
            args = {"direction": direction, "seconds": 0.05}   # 默认一小步 ≈ 11°
        look_act = {"name": "look", "args": args}
    else:
        look_act = None

    # 幅度调整：腿再张开一点 / 把腿并拢一些 / 腿张开到 0.8
    # 注意：它和“切姿态”不冲突，可以同时成立（先切姿势，再调幅度）。
    adjust = None
    m_leg = re.match(r"^.*?(?:把|将)?(?:双|两)?腿.*?(张开|分开|打开|岔开|并拢|合拢|收紧|并上).*$", text)
    if m_leg:
        verb = m_leg.group(1)
        opening = verb in ("张开", "分开", "打开", "岔开")
        m_abs = re.search(r"(?:到|成)\s*(\d+(?:\.\d+)?)", text)
        if m_abs:
            val = max(0.0, min(1.0, float(m_abs.group(1))))
            adjust = {"name": "pose_adjust", "args": {"absolute": val}}
        else:
            step = 0.1
            if re.search(r"(很大|大幅|再大些|大一点|多一些)", text):
                step = 0.2
            elif re.search(r"(一点|稍微|些许|一点点|微微|小幅度)", text):
                step = 0.05
            adjust = {"name": "pose_adjust", "args": {"delta": step if opening else -step}}

    # 姿态：整块当作描述，用 poses.json 的槽位表匹配（槽=同义词 OR，槽间 AND）
    body = text.strip()
    m_amp = re.match(r"^(.+?)\s(\d+(?:\.\d+)?)$", body)
    name_part = m_amp.group(1).strip() if m_amp else body
    pose_act = None
    if name_part:
        try:
            from app import poses as _poses
            hit = _poses.match(name_part)
        except Exception:  # noqa: BLE001
            hit = None
        if hit:
            pid, spec = hit
            args = {"id": int(pid), "name": spec.get("name", "")}
            if m_amp and spec.get("radial"):
                args["radial"] = float(m_amp.group(2))
            pose_act = {"name": "pose", "args": args}

    if best is None:
        parts = [a for a in (pose_act, adjust, look_act) if a]
        if len(parts) > 1:
            return parts
        return parts[0] if parts else None

    _, name, start, word = best

    if name == "emote":
        idx = EMOTE_MAP.get(word)
        if idx is None:
            for k, v in EMOTE_MAP.items():
                if k in text:
                    idx = v
                    break
        if idx is None:
            m = re.search(r"(?:动作|emote)\s*(\d+)", text)
            idx = int(m.group(1)) if m else None
        if idx is None:
            parts = [a for a in (pose_act, adjust, look_act) if a]
            return parts if parts else None
        emote_act = {"name": "emote", "args": {"index": max(0, min(8, idx))}}
        # 表情与“切姿态 / 调幅度”并列：都产出，按 姿态 → 幅度 → 表情 的顺序执行
        parts = [a for a in (pose_act, adjust, look_act, emote_act) if a]
        return parts if len(parts) > 1 else emote_act

    if name == "turn":
        deg = None
        m = _TURN_DEG.search(text)
        if m:
            deg = float(m.group(1))
        if deg is None:
            n = _SIGNED_NUM.search(text)
            if n:
                deg = float(n.group(1))
        if deg is None:
            n = _BARE_NUM.search(text)
            if n:
                deg = float(n.group(1))
        if deg is None:
            deg = 180.0 if word in ("转身", "转过身", "转过来", "回过身") else 90.0
        deg = max(-180.0, min(180.0, deg))
        if "左" in text and deg > 0:
            deg = -deg
        verb_act = {"name": "turn", "args": {"degrees": deg}}
        parts = [a for a in (pose_act, adjust, look_act, verb_act) if a]
        return parts if len(parts) > 1 else verb_act

    if name == "jump":
        verb_act = {"name": "jump", "args": {}}
        parts = [a for a in (pose_act, adjust, look_act, verb_act) if a]
        return parts if len(parts) > 1 else verb_act

    if name == "stop":
        return {"name": "stop", "args": {}}

    # forward / back / left / right
    direction = {"forward": "forward", "back": "back", "left": "left", "right": "right"}[name]
    secs = _duration_from(text)
    if secs is None:
        m = _BARE_NUM.search(text)
        if m:
            secs = max(0.2, min(3.0, float(m.group(1))))
    if secs is None:
        secs = 1.0
    verb_act = {"name": "move", "args": {"direction": direction, "seconds": secs}}
    parts = [a for a in (pose_act, adjust, look_act, verb_act) if a]
    return parts if len(parts) > 1 else verb_act


def parse_reply(text: str) -> dict:
    """去掉 ⟦⟧ 块并解析其中的动作。未被识别的块当作旁白丢弃。"""
    raw = str(text or "")
    spans: list[tuple[int, int]] = []
    actions: list[dict] = []
    unknown: list[str] = []
    matched: list[dict] = []

    for pattern in (_FRAME, _FRAME_ALT, _FRAME_BRACKET):
        for m in pattern.finditer(raw):
            spans.append(m.span())
            block = m.group(1)
            act = _match_block(block)
            if isinstance(act, list):
                actions.extend(act)
                matched.append({"block": block.strip()[:40], "action": act})
            elif act:
                actions.append(act)
                matched.append({"block": block.strip()[:40], "action": act})
            else:
                unknown.append(block.strip()[:40])

    if spans:
        spans.sort()
        merged: list[tuple[int, int]] = []
        for s, e in spans:
            if merged and s <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
            else:
                merged.append((s, e))
        clean, last = [], 0
        for s, e in merged:
            clean.append(raw[last:s])
            last = e
        clean.append(raw[last:])
        clean_text = "".join(clean)
    else:
        clean_text = raw

    clean_text = re.sub(r"[ \t]{2,}", " ", clean_text)
    clean_text = re.sub(r"\n{3,}", "\n\n", clean_text).strip()

    return {"text": clean_text, "actions": actions, "unknown": unknown, "matched": matched}

def parse_sequence(text: str) -> dict:
    """把整段回复按 ⟦vrc:…⟧ 块切成**有序条目**。

    规则（与用户约定）：
      - 块之间的文本 → 一条 message（去空白后为空则不产生条目）；
      - 每个块内的动作 → 一条 actions（块内多个动作按姿态/幅度/视野/行动/表情顺序执行）；
      - 条目顺序即原顺序，发送时条目之间固定间隔（默认 3 秒）。

    返回：
        {"items": [{"kind": "message", "text": "..."} |
                   {"kind": "actions", "actions": [...]}], "unknown": [...]}
    """
    raw = str(text or "")
    spans: list[tuple[int, int, str]] = []
    for pattern in (_FRAME, _FRAME_ALT, _FRAME_BRACKET):
        for m in pattern.finditer(raw):
            spans.append((m.start(), m.end(), m.group(1)))
    spans.sort(key=lambda x: x[0])

    items: list[dict] = []
    unknown: list[str] = []
    cursor = 0
    for start, end, block in spans:
        chunk = raw[cursor:start]
        if chunk.strip():
            items.append({"kind": "message", "text": chunk.strip()})
        cursor = end
        act = _match_block(block)
        actions = act if isinstance(act, list) else ([act] if act else [])
        if actions:
            items.append({"kind": "actions", "actions": actions})
        elif block.strip():
            unknown.append(block.strip()[:40])
    tail = raw[cursor:]
    if tail.strip():
        items.append({"kind": "message", "text": tail.strip()})
    return {"items": items, "unknown": unknown}
