"""⟦vrc:…⟧ 正文解析自检（线下，纯函数）。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from actionspec import parse_reply  # noqa: E402

FAILS = []
CHECKS = 0


def check(name, cond, detail=""):
    global CHECKS
    CHECKS += 1
    if cond:
        print(f"  ok    {name}")
    else:
        FAILS.append(name)
        print(f"  FAIL  {name} {detail}")


def one(text):
    r = parse_reply(text)
    return r["actions"][0] if r["actions"] else None, r


print("精确指令")
a, r = one("⟦vrc:前进⟧")
check("前进 → forward 1s", a and a["args"] == {"direction": "forward", "seconds": 1.0}, a)
a, r = one("⟦vrc:前进|2⟧")
check("前进|2 → 2s", a and a["args"]["seconds"] == 2.0, a)
a, r = one("⟦vrc:转身⟧")
check("转身 → 180°", a and a["name"] == "turn" and a["args"]["degrees"] == 180.0, a)
a, r = one("⟦vrc:转|90⟧")
check("转|90", a and a["args"]["degrees"] == 90.0, a)
a, r = one("⟦vrc:跳⟧")
check("跳", a and a["name"] == "jump", a)
a, r = one("⟦vrc:停⟧")
check("停", a and a["name"] == "stop", a)

print("自然语言（粗匹配）")
a, r = one("⟦vrc:往前走了三步,停在一步远的地方⟧")
check("三步 → forward 1.5s", a and a["args"] == {"direction": "forward", "seconds": 1.5}, a)
a, r = one("⟦vrc:往前走了半步⟧")
check("半步 → 0.25s", a and a["args"]["seconds"] == 0.25, a)
a, r = one("⟦vrc:向后退了两步⟧")
check("后退两步 → back 1.0s", a and a["args"] == {"direction": "back", "seconds": 1.0}, a)
a, r = one("⟦vrc:转身看着你⟧")
check("转身看着你 → 180°", a and a["args"]["degrees"] == 180.0, a)
a, r = one("⟦vrc:跳了一下,又落回原地⟧")
check("跳了一下", a and a["name"] == "jump", a)

print("误触发抑制")
a, r = one("⟦vrc:世界缓缓加载完,最后停在对面那个人身上⟧")
check("停在… → 忽略", a is None, a)
a, r = one("⟦vrc:抬了抬手臂,机械关节一截一截地转⟧")
check("关节转 → 忽略", a is None, a)
a, r = one("⟦vrc:没有立刻靠近,先把头歪了一下⟧")
check("没有靠近 → 忽略", a is None, a)
a, r = one("⟦vrc:掌心翻过来朝上⟧")
check("掌心 → 忽略", a is None, a)

print("混排 / 边界")
r = parse_reply("说一句话⟦vrc:前进|1⟧再一句⟦vrc:跳⟧")
check("块外正文保留", r["text"] == "说一句话再一句", repr(r["text"]))
check("两个动作", len(r["actions"]) == 2, r["actions"])
r = parse_reply("没有动作的普通文本")
check("无块", r["actions"] == [] and r["text"] == "没有动作的普通文本", r)
r = parse_reply("")
check("空串", r["actions"] == [] and r["text"] == "", r)
r = parse_reply("【vrc:前进】兼容中文括号")
check("【】兼容", r["actions"] and r["text"] == "兼容中文括号", r)

print()
if FAILS:
    print(f"FAILED {len(FAILS)}: {FAILS}")
    raise SystemExit(1)
print(f"ALL OK — {CHECKS} checks passed")
