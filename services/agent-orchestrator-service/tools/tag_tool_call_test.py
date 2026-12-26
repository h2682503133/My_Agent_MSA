"""通用 XML 工具标签（<工具名>参数</工具名>）兼容测试（纯本地）。

运行：python tools/tag_tool_call_test.py
"""

import sys
from pathlib import Path

SERVICE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVICE_DIR))

from app.syntax_parser import (  # noqa: E402
    _find_priority_shell_call,
    parse_syntax,
    promote_tagged_commands,
)

FAILURES = []
CHECKS = 0
TOOLS = {"shell", "fetch", "file-write"}


def check(name, cond, extra=""):
    global CHECKS
    CHECKS += 1
    if not cond:
        FAILURES.append(name)
        print(f"  FAIL  {name} {extra}")
    else:
        print(f"  ok    {name}")


print("=== <工具名>参数</工具名> ===")
src = '<shell>mkdir -p "凌伊的随手记" && pwd && ls -la</shell>'
out = promote_tagged_commands(src, known_tools=TOOLS)
check("shell 标签 → 工具调用协议行",
      out == '工具调用:shell|mkdir -p "凌伊的随手记" && pwd && ls -la', repr(out))

mixed = promote_tagged_commands("好的，我来做。\n" + src, known_tools=TOOLS)
check("保留说明正文 + 追加协议行",
      mixed == '好的，我来做。\n\n工具调用:shell|mkdir -p "凌伊的随手记" && pwd && ls -la', repr(mixed))

check("多行参数保留换行",
      promote_tagged_commands("<shell>cd /tmp\npwd</shell>", known_tools=TOOLS)
      == "工具调用:shell|cd /tmp\npwd")

line, call = _find_priority_shell_call(
    promote_tagged_commands("<shell>cd /tmp\npwd</shell>", known_tools=TOOLS)
)
check("多行 shell 能被优先解析", call is not None and "pwd" in call["args"][0], repr(call))

print("\n=== 只认工具名，普通标签不误伤 ===")
div = "<div>hello</div>"
check("非工具标签原样保留", promote_tagged_commands(div, known_tools=TOOLS) == div,
      repr(promote_tagged_commands(div, known_tools=TOOLS)))
check("未闭合工具标签不动", promote_tagged_commands("<shell>ls -la", known_tools=TOOLS) == "<shell>ls -la")
check("空标签不动", promote_tagged_commands("<shell></shell>", known_tools=TOOLS) == "<shell></shell>")

print("\n=== 原有标签协议不回归 ===")
check("dialog 标签", promote_tagged_commands("<dialog>alice|你好</dialog>", known_tools=TOOLS) == "对话:alice|你好",
      repr(promote_tagged_commands("<dialog>alice|你好</dialog>", known_tools=TOOLS)))
check("tool name= 属性", promote_tagged_commands('<tool name="fetch">https://x</tool>', known_tools=TOOLS)
      == "工具调用:fetch|https://x")
check("text 标签只剥外壳", promote_tagged_commands("<text>只是正文</text>", known_tools=TOOLS) == "只是正文")


class FakeTask:
    def __init__(self, text):
        self.text = text
        self.tool_log = []
        self.main_log = []
        self.frames = []
        self.output = None

    def consume_temp_dialog_output(self):
        return self.text

    def begin_work_episode(self):
        pass

    def push_context(self, agent, stack_content, kind="unknown", request=""):
        self.frames.append({"from": agent, "kind": kind, "request": request})

    def set_temp_dialog_output(self, value):
        self.output = value

    def consume_temp_dialog_input(self):
        return None


class FakeAgent:
    def set_default_agent(self, *a, **k):
        pass


print("\n=== 集成：parse_syntax 识别标签并进入工具调用 ===")
task = FakeTask(src)
parse_syntax(FakeAgent(), task)
result = task.output or {}
tool_call = result.get("tool_call") if isinstance(result, dict) else None
check("解析出 tool_call=shell", bool(tool_call) and tool_call.get("tool") == "shell", repr(tool_call))
check("命令原样作为 args[0]",
      bool(tool_call) and tool_call["args"][0] == 'mkdir -p "凌伊的随手记" && pwd && ls -la',
      repr(tool_call["args"] if tool_call else None))
check("tool_log 记录调用", any("调用工具:shell|" in x for x in task.tool_log), repr(task.tool_log))
check("压入 tool 帧", any(f["kind"] == "tool" for f in task.frames), repr(task.frames))

print(f"\n{'ALL OK' if not FAILURES else 'FAILED'} — {CHECKS} checks")
if FAILURES:
    print("failures:", FAILURES)
    raise SystemExit(1)
