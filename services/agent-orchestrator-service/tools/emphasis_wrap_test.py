"""markdown 强调符包裹协议指令（**工具调用:…**）的解析自检（离线，纯函数）。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
ORCH = ROOT / "services" / "agent-orchestrator-service" / "app"
sys.path.insert(0, str(ORCH.parent))

from app import syntax_parser as sp  # noqa: E402

FAILS: list[str] = []
CHECKS = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global CHECKS
    CHECKS += 1
    if cond:
        print(f"  ok    {name}")
    else:
        FAILS.append(name)
        print(f"  FAIL  {name} {extra}")


def tool_of(text: str) -> str | None:
    norm = sp._normalize_text(text)
    got = sp._find_command_block(norm, "工具调用")
    if got is None:
        got = sp._find_command_inline(norm, "工具调用")
    return got


def dialog_of(text: str) -> str | None:
    norm = sp._normalize_text(text)
    return sp._find_command_block(norm, "对话")


def main() -> int:
    print("整条指令被 ** 包裹")
    check("**工具调用:x|y|z**", tool_of("**工具调用:web-search|关键词|10**") == "web-search|关键词|10",
          str(tool_of("**工具调用:web-search|关键词|10**")))
    check("**对话:t|c**", dialog_of("**对话:target|内容**") == "target|内容",
          str(dialog_of("**对话:target|内容**")))

    print("只包裹协议名")
    check("**工具调用**:x", tool_of("**工具调用**:image-gen|一只猫|1024x1024") == "image-gen|一只猫|1024x1024",
          str(tool_of("**工具调用**:image-gen|一只猫|1024x1024")))

    print("其它强调符")
    check("__对话__", dialog_of("__对话:target|内容__") == "target|内容")
    check("*工具调用*", tool_of("*工具调用:file-read|a.txt*") == "file-read|a.txt")

    print("指令前有说明文字")
    got = tool_of("好的，我先查一下。**工具调用:web-search|关键词|10**")
    check("inline 命中且参数干净", got == "web-search|关键词|10", str(got))

    print("包裹后还跟正文")
    got = tool_of("**工具调用:web-search|关键词|10** 然后再回复")
    check("参数在 ** 处截断", got == "web-search|关键词|10", str(got))

    print("正文里的成对粗体不该被截断")
    got = dialog_of("对话:target|**重要**内容")
    check("**重要**内容 保留", got == "target|**重要**内容", str(got))

    print("plain 写法不受影响")
    check("无包裹", tool_of("工具调用:web-search|关键词|10") == "web-search|关键词|10")
    check("shell 无包裹", tool_of("工具调用:shell|ls -la") == "shell|ls -la")

    print()
    if FAILS:
        print(f"FAILED {len(FAILS)}/{CHECKS}: {FAILS}")
        return 1
    # 文本化工具调用包裹：<toolcall> / <tool> / <function_call> 等变体
    check(
        "<toolcall> 包裹能提升成协议行",
        "工具调用:web-search|天气" in sp.promote_tool_call_blocks("<toolcall>web-search|天气</toolcall>"),
    )
    check(
        "<tool> 包裹能提升成协议行",
        "工具调用:web-search|天气" in sp.promote_tool_call_blocks("<tool>web-search|天气</tool>"),
    )
    check(
        "块内已带协议名不重复拼接",
        "工具调用:image-gen|猫" in sp.promote_tool_call_blocks("<toolcall>工具调用:image-gen|猫</toolcall>"),
    )
    print(f"ALL PASS ({CHECKS} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
