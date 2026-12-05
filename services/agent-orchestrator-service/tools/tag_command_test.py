"""标签化指令解析自检（离线，纯函数）。

覆盖：每种指令一个标签、块内带/不带协议前缀、<tool name=…>、多行参数、
未闭合/未知标签兜底、<text> 包裹、行首旧写法兼容。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
ORCH = ROOT / "services" / "agent-orchestrator-service" / "app"
sys.path.insert(0, str(ORCH.parent))

from app import syntax_parser as sp  # noqa: E402

CHECKS = 0
FAILED = 0


def check(label: str, condition: bool) -> None:
    global CHECKS, FAILED
    CHECKS += 1
    if condition:
        print(f"  ok    {label}")
    else:
        FAILED += 1
        print(f"  FAIL  {label}")


def main() -> int:
    f = sp.promote_tagged_commands

    check("<tool> 直接写参数", f("<tool>image-gen|猫</tool>").strip() == "工具调用:image-gen|猫")
    check("<tool> 带协议前缀", f("<tool>工具调用:image-gen|猫</tool>").strip() == "工具调用:image-gen|猫")
    check("<tool name=…>", f('<tool name="image-gen">猫|1024</tool>').strip() == "工具调用:image-gen|猫|1024")
    check("<dialog>", f("<dialog>lilith|你好</dialog>").strip() == "对话:lilith|你好")
    check("<ask>", f("<ask>要问什么</ask>").strip() == "询问:要问什么")
    check("<switch>", f("<switch>lilith</switch>").strip() == "切换:lilith")
    check("<mode>", f("<mode>sol</mode>").strip() == "模式:sol")
    check("<timer>", f("<timer>提醒|明天九点</timer>").strip() == "定时任务:提醒|明天九点")

    out = f("前文<tool>web-search|天气</tool>后文")
    check("正文保留 + 指令追加", "前文后文" in out and "工具调用:web-search|天气" in out)

    check("多行参数压成一行", f("<tool>多行\n参数</tool>").strip() == "工具调用:多行 参数")
    check("<text> 剥标签留正文", f("<text>你好</text>").strip() == "你好")
    check("未闭合标签当正文", f("<tool>没闭") == "<tool>没闭")
    check("未知标签当正文", f("<foo>x</foo>") == "<foo>x</foo>")
    check("行首旧写法不变", "工具调用:web-search|天气" in f("工具调用:web-search|天气"))
    check(
        "多个块按顺序",
        f("<dialog>a|1</dialog><tool>t|x</tool>").strip() == "对话:a|1\n工具调用:t|x",
    )

    # ── 私密块 <silent>：发送视图剥离，未闭合当正文 ──
    v = sp.strip_silent_blocks
    check("silent 块被剥离", v("好呀~<silent>其实不想去</silent>明天见") == "好呀~明天见")
    check("silent 独占时为空", v("<silent>内心</silent>") == "")
    check("未闭合 silent 当正文", v("未闭合<silent>内容") == "未闭合<silent>内容")
    check("aside 别名", v("<aside>注</aside>正文") == "正文")
    check("多块都剥", v("多块<silent>a</silent>中间<silent>b</silent>尾") == "多块中间尾")

    if FAILED:
        print(f"\n{FAILED}/{CHECKS} FAILED")
        return 1
    print(f"\nALL PASS ({CHECKS} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
