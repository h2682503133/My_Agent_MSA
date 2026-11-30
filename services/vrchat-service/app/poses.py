"""姿态对照表（config/vrc/poses.json）：加载、按关键词匹配、枚举。

关键词约定：`keywords[0]` 是「组意词」（椅子/趴下/坐地/侧卧…），
解析器靠它判断“这段文字像不像姿态”，匹配时要求所有关键词都出现（顺序无关）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app import config

_cache: dict[str, Any] = {"mtime": None, "data": {}, "path": None}


def _load() -> dict:
    path = config.poses_path()
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {}
    if _cache["mtime"] == mtime and _cache["path"] == str(path):
        return _cache["data"]
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    _cache.update({"mtime": mtime, "data": data, "path": str(path)})
    return data


def _avatar_block(avatar_id: str) -> dict:
    data = _load()
    avatars = data.get("avatars") or {}
    if avatar_id and avatar_id in avatars:
        return avatars[avatar_id] or {}
    # 没指定 / 没命中时用第一个（单机单人场景）
    return next(iter(avatars.values()), {}) or {}


def poses(avatar_id: str = "") -> dict[str, dict]:
    return (_avatar_block(avatar_id).get("poses") or {})


def stand_id(avatar_id: str = "") -> int:
    info = _avatar_block(avatar_id)
    stand = info.get("stand") or []
    if stand:
        return int(stand[0])
    data = _load()
    return int((data.get("default") or {}).get("stand_id", config.STAND_ID))


def sit_id(avatar_id: str = "") -> int:
    data = _load()
    return int((data.get("default") or {}).get("sit_id", config.SIT_ID))


def group_words(avatar_id: str = "") -> set[str]:
    """所有“组意词”（各姿势槽 0 的同义词）合集，供解析器判断“像不像姿态”。"""
    words: set[str] = set()
    for spec in poses(avatar_id).values():
        if not isinstance(spec, dict):
            continue
        slots = _slots(spec)
        if slots:
            words.update(slots[0])
    return words


def _slots(spec: dict) -> list[list[str]]:
    """把 keywords 归一成“槽位”：一个槽 = 若干同义词（OR），槽与槽之间是 AND。

    兼容两种写法：
      ["椅子", "并腿"]                  → [["椅子"], ["并腿"]]
      [["椅子","凳子"], ["并腿","并拢"]]  → 原样
    """
    raw = spec.get("keywords") or []
    slots: list[list[str]] = []
    for item in raw:
        if isinstance(item, (list, tuple)):
            alts = [str(x) for x in item if x]
            if alts:
                slots.append(alts)
        else:
            if item:
                slots.append([str(item)])
    return slots


def _pose_slots(avatar_id: str = "") -> dict[str, list[list[str]]]:
    out: dict[str, list[list[str]]] = {}
    for pid, spec in poses(avatar_id).items():
        if isinstance(spec, dict):
            slots = _slots(spec)
            if slots:
                out[str(pid)] = slots
    return out


# 分组优先级：椅子系最先，避免被「坐地」系的“坐”吞掉
_GROUP_PRIORITY = ["椅子"]
_CHAIR_WORDS = {"椅子", "凳", "凳子"}


def match(text: str, avatar_id: str = "") -> tuple[str, dict] | None:
    """槽位匹配（AND-of-OR）：每个槽至少命中一个同义词，所有槽都命中才算匹配。

    选择顺序：
      1. 先看「椅子」系（槽 0 命中椅子类词）——避免被坐地系抢走；
      2. 再看其它命中项：槽数多的优先（更具体），并列取编号最小的。
    """
    target = (text or "").strip()
    if not target:
        return None

    slots_by_pose = _pose_slots(avatar_id)
    hits: list[tuple[str, list[list[str]], bool]] = []
    for pid, slots in slots_by_pose.items():
        if all(any(alt in target for alt in slot) for slot in slots):
            is_chair = any(alt in target for alt in slots[0] if alt in _CHAIR_WORDS)
            hits.append((pid, slots, is_chair))
    if not hits:
        return None

    hits.sort(key=lambda h: (0 if h[2] else 1, -len(h[1]), int(h[0])))
    pid = hits[0][0]
    return pid, poses(avatar_id)[pid]





def supports_radial(pid: str, avatar_id: str = "") -> bool:
    spec = poses(avatar_id).get(str(pid)) or {}
    return bool(spec.get("radial"))


def is_chair(pid: int | str | None, avatar_id: str = "") -> bool:
    if pid is None:
        return False
    spec = poses(avatar_id).get(str(pid)) or {}
    return "椅子" in str(spec.get("name", ""))
