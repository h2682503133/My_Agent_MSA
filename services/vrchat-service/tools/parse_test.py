"""vrchat-service 解析自检（不需要 gRPC / VRChat）。

覆盖：动作词解析、姿态名解析、幅度、椅子+8 关系字段、群组词过滤。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import actionspec, poses  # noqa: E402

FAILS: list[str] = []
CHECKS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    if cond:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name}  {detail}")
        FAILS.append(name)


def parse(text: str) -> dict:
    return actionspec.parse_reply(text)


def one(text: str):
    acts = parse(text)["actions"]
    return acts[0] if acts else None


print("== 动作 ==")
a = one("⟦vrc:前进|2⟧")
check("前进 2 秒", a and a["name"] == "move" and a["args"]["seconds"] == 2.0, str(a))
check("转向 90", one("⟦vrc:转|90⟧")["args"]["degrees"] == 90.0)
check("跳", one("⟦vrc:跳⟧")["name"] == "jump")
check("停", one("⟦vrc:停⟧")["name"] == "stop")
check("关节转 → 忽略", one("⟦vrc:关节转⟧") is None)
check("停在前方 → 忽略", one("⟦vrc:停在前方⟧") is None)

print("== 表情 ==")
check("动作 3", one("⟦vrc:动作|3⟧")["args"]["index"] == 3)
check("动作停", one("⟦vrc:动作|停⟧")["args"]["index"] == 0)

print("== 姿态（关键词）==")
check("组意词非空", len(poses.group_words()) > 0, str(poses.group_words()))
hit = poses.match("坐椅子开腿")
check("坐椅子开腿 命中 253", hit is not None and hit[0] == "253", str(hit))
pri = poses.match("侧坐 椅子")
check("椅子优先于侧坐", pri is not None and pri[0] in ("249", "251", "252", "253", "227"), str(pri))
hit2 = poses.match("侧卧")
check("侧卧 命中 235/243", hit2 is not None and hit2[1]["name"] == "侧卧", str(hit2))
check("侧卧可调幅=否", not poses.supports_radial("235") and not poses.supports_radial("243"))
check("趴下 撑 命中 240", (poses.match("趴下 撑") or ("", {}))[0] in ("240", "234"))
check("无组意词不命中", poses.match("我坐这儿") is None)
check("椅子判定", poses.is_chair(253) and not poses.is_chair(236))
check("radial 标记", poses.supports_radial("253") and not poses.supports_radial("251"))

print("== 姿态（解析层）==")
p = one("⟦vrc:坐椅子开腿⟧")
check("解析出 pose+id", p is not None and p["name"] == "pose" and p["args"].get("id") == 253, str(p))
p2 = one("⟦vrc:半躺 张腿|0.8⟧")
check("解析幅度", p2["args"].get("radial") == 0.8, str(p2))
check("站立", one("⟦vrc:站立⟧")["name"] == "stand")

print("== 正文清理 ==")
res = parse("⟦vrc:跳⟧好的，我跳一下")
check("去掉动作框", res["text"] == "好的，我跳一下", res["text"])


print("== 有序条目（多块切分）==")
seq = actionspec.parse_sequence("先说。⟦vrc:跳⟧中间⟦vrc:挥手⟧结尾")
kinds = [i["kind"] for i in seq["items"]]
check("条目顺序 message/actions 交替", kinds == ["message", "actions", "message", "actions", "message"], str(kinds))
check("空文本不产生条目", [i["kind"] for i in actionspec.parse_sequence("⟦vrc:跳⟧")["items"]] == ["actions"])
seq2 = actionspec.parse_sequence("⟦vrc:坐在椅子上并着腿，然后挥手⟧")
check("一个块内多动作合并为一条", len(seq2["items"]) == 1 and len(seq2["items"][0]["actions"]) >= 2, str(seq2))


print("== 站立（放宽）==")
check("站起来 → stand", (one("⟦vrc:站起来⟧") or {}).get("name") == "stand")
check("直起身子 → stand", (one("⟦vrc:直起身子⟧") or {}).get("name") == "stand")
check("蹲下仍是 pose", (one("⟦vrc:蹲下⟧") or {}).get("name") == "pose")

print(f"\n{CHECKS} checks, {len(FAILS)} failed")
if FAILS:
    print("FAILED:", FAILS)
    raise SystemExit(1)
print("ALL OK")
