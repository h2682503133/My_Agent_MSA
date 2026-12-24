"""同一对端「对话:」不压栈的冒烟测试（纯本地）。

背景：A→B、B→A 双方都用「对话:」来回时，每轮都 push 一层 dialog 帧，栈越堆越深。
规则：目标 == 栈顶帧的 from（上次跟当前 agent 说话/调用它的对象）时，不压栈，
      当作文本输出，交给主循环弹栈返给 calling agent（等价于直接回复）。
"""

import sys
import types
from pathlib import Path

SERVICE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVICE_DIR))

for _name in ("timer_task_pb2", "timer_task_pb2_grpc"):
    sys.modules.setdefault(_name, types.ModuleType(_name))

from app.agent_runtime import AgentRuntime  # noqa: E402
from app.task_runtime import RuntimeUser, TaskRuntime  # noqa: E402
from app import agent_runtime as _ar  # noqa: E402

_ar.debug_log = lambda *a, **k: None
_ar.chat_log = lambda *a, **k: None

FAILURES = []
CHECKS = 0


def check(name, cond, extra=""):
    global CHECKS
    CHECKS += 1
    if not cond:
        FAILURES.append(name)
        print(f"  FAIL  {name} {extra}")
    else:
        print(f"  ok    {name}")


def fake_agent(agent_id):
    return types.SimpleNamespace(
        id=agent_id,
        session_id="s1",
        user_id="u1",
        _is_user_agent_id=lambda target, task: AgentRuntime._is_user_agent_id(target, task),
    )


def make_task():
    return TaskRuntime(
        task_id="t1", user=RuntimeUser(id="u1", session_id="s1"), content="hi", channel="web"
    )


main_agent = fake_agent("main")
lilith = fake_agent("lilith")


def push_dialog_from(task, caller):
    task.push_context(caller, "【已发送给对方】\nhi", kind="dialog")
    task.agent_context[-1]["dispatch"] = "hi"


print("=== 同一对端：不压栈，当作文本返回 ===")
task = make_task()
push_dialog_from(task, main_agent)
task.target = lilith
depth_before = len(task.agent_context)
task.set_temp_dialog_input("hello back")
AgentRuntime.call_agent(lilith, "main", task, None)
check("栈长不变", len(task.agent_context) == depth_before, f"{depth_before} -> {len(task.agent_context)}")
check("temp_dialog_output = 内容", task.consume_temp_dialog_output() == "hello back",
      repr(task.temp_dialog_output))
check("temp_dialog_input 已消费", task.temp_dialog_input is None)
check("target 仍是当前说话者（等主循环弹栈）", task.target is lilith, repr(task.target))

ctx = task.pop_context()
check("弹栈回到调用方 main", ctx.get("from") is main_agent and ctx.get("kind") == "dialog")
task.target = ctx.get("from")

print("\n=== 目标不同：照旧压栈并调用目标 ===")
sent = []


def fake_target(agent_id):
    return types.SimpleNamespace(
        id=agent_id,
        send=lambda task, emit: sent.append((agent_id, task.temp_dialog_input)),
    )


_orig_get_agent = AgentRuntime.get_agent
AgentRuntime.get_agent = staticmethod(lambda agent_id, session_id, user_id="default": fake_target(agent_id))
try:
    task2 = make_task()
    push_dialog_from(task2, main_agent)
    task2.target = lilith
    task2.set_temp_dialog_input("yo alice")
    before = len(task2.agent_context)
    AgentRuntime.call_agent(lilith, "alice", task2, None)
    check("栈长 +1", len(task2.agent_context) == before + 1)
    check("新帧 from=当前说话者", task2.agent_context[-1]["from"] is lilith
          and task2.agent_context[-1]["kind"] == "dialog")
    check("调用了目标 send", len(sent) == 1 and sent[0][0] == "alice", repr(sent))
    check("传给目标的内容带说话者前缀", "</lilith>" not in (sent[0][1] or "") and "yo alice" in (sent[0][1] or ""),
          repr(sent[0][1][:80] if sent else ""))
    check("target 指向目标", getattr(task2.target, "id", "") == "alice")

    print("\n=== 顶层（栈底用户帧）不同对端：照旧压栈 ===")
    task3 = make_task()
    task3.target = main_agent
    task3.set_temp_dialog_input("to alice")
    before3 = len(task3.agent_context)
    AgentRuntime.call_agent(main_agent, "alice", task3, None)
    check("栈底用户帧不是目标对象 → 压栈", len(task3.agent_context) == before3 + 1)
finally:
    AgentRuntime.get_agent = _orig_get_agent

print("\n=== 来回多轮：栈深不再增长 ===")
task4 = make_task()
max_depth = len(task4.agent_context)
_orig_get_agent2 = AgentRuntime.get_agent
AgentRuntime.get_agent = staticmethod(lambda agent_id, session_id, user_id="default": fake_target(agent_id))
try:
    for r in range(3):
        # main -> lilith
        task4.target = main_agent
        task4.set_temp_dialog_input(f"question {r}")
        AgentRuntime.call_agent(main_agent, "lilith", task4, None)
        max_depth = max(max_depth, len(task4.agent_context))
        # lilith 回 main：同一对端，不压栈
        task4.target = lilith
        task4.set_temp_dialog_input(f"answer {r}")
        AgentRuntime.call_agent(lilith, "main", task4, None)
        max_depth = max(max_depth, len(task4.agent_context))
        out = task4.consume_temp_dialog_output()
        ctx = task4.pop_context()
        task4.target = ctx.get("from")
        check(f"第 {r + 1} 轮 lilith 回答原样返回", out == f"answer {r}", repr(out))
        check(f"第 {r + 1} 轮弹栈回到 main", getattr(task4.target, "id", "") == "main")
finally:
    AgentRuntime.get_agent = _orig_get_agent2

check("最大栈深只有 2（用户帧 + 1 层对话帧）", max_depth == 2, f"max_depth={max_depth}")

print(f"\n{'ALL OK' if not FAILURES else 'FAILED'} — {CHECKS} checks")
if FAILURES:
    print("failures:", FAILURES)
    raise SystemExit(1)
