"""出站回复标记 [[noreply]] / [[split]] 的冒烟测试（纯函数）。

运行：python tools/outbound_markers_test.py
"""

import sys
from pathlib import Path

SERVICE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVICE_DIR))

from app.outbound_markers import MAX_SEGMENTS, parse_reply  # noqa: E402

FAILURES = []
CHECKS = 0


def check(name, condition, extra=""):
    global CHECKS
    CHECKS += 1
    if not condition:
        FAILURES.append(name)
        print(f"  FAIL  {name} {extra}")
    else:
        print(f"  ok    {name}")


print("=== 普通文本 ===")
check("无标记原样一段", parse_reply("你好世界") == (False, ["你好世界"]), repr(parse_reply("你好世界")))
check("空文本无附件 → 无段", parse_reply("") == (False, []), repr(parse_reply("")))
check("空白文本无附件 → 无段", parse_reply("   ") == (False, []), repr(parse_reply("   ")))

print("\n=== [[noreply]] ===")
check("只有标记 → 静默", parse_reply("[[noreply]]") == (True, []), repr(parse_reply("[[noreply]]")))
check("标记混在正文 → 整条静默", parse_reply("前面 [[noreply]] 后面") == (True, []), repr(parse_reply("前面 [[noreply]] 后面")))
check("带空格/大小写也识别", parse_reply("[[ Noreply ]]") == (True, []), repr(parse_reply("[[ Noreply ]]")))
check("有附件但静默 → 仍整条不发", parse_reply("[[noreply]]", has_attachment=True) == (True, []), repr(parse_reply("[[noreply]]", has_attachment=True)))

print("\n=== [[split]] ===")
check("两段", parse_reply("第一句[[split]]第二句") == (False, ["第一句", "第二句"]), repr(parse_reply("第一句[[split]]第二句")))
check("三段", parse_reply("a[[split]]b[[split]]c") == (False, ["a", "b", "c"]), repr(parse_reply("a[[split]]b[[split]]c")))
check("段首尾空白被 trim、空段丢弃", parse_reply(" a [[split]]  [[split]] c ") == (False, ["a", "c"]), repr(parse_reply(" a [[split]]  [[split]] c ")))
check("大小写/空格变体", parse_reply("a[[ Split ]]b") == (False, ["a", "b"]), repr(parse_reply("a[[ Split ]]b")))
check("只有标记无附件 → 无段", parse_reply("[[split]]") == (False, []), repr(parse_reply("[[split]]")))
check("只有标记但有附件 → 一个空段带附件", parse_reply("[[split]]", has_attachment=True) == (False, [""]), repr(parse_reply("[[split]]", has_attachment=True)))

print("\n=== 超过 5 段并进最后一段 ===")
many = "[[split]]".join(f"段{i}" for i in range(1, 8))
suppress, parts = parse_reply(many)
check("最多 5 段", len(parts) == MAX_SEGMENTS, repr(parts))
check("前 4 段原样", parts[:4] == ["段1", "段2", "段3", "段4"], repr(parts))
check("其余并进第 5 段", parts[4] == "段5\n段6\n段7", repr(parts))

print("\n=== 幂等 / 组合 ===")
once = parse_reply("甲[[split]]乙")
check("解析结果无残留标记", all("[[" not in p for p in once[1]), repr(once))

print(f"\n{'ALL OK' if not FAILURES else 'FAILED'} — {CHECKS} checks")
if FAILURES:
    print("failures:", FAILURES)
    raise SystemExit(1)
