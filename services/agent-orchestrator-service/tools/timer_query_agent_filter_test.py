"""定时任务 query 按 agent_id 过滤的测试（纯本地）。"""

import sys
import types
from pathlib import Path

SERVICE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVICE_DIR))
for _name in ("timer_task_pb2", "timer_task_pb2_grpc"):
    sys.modules.setdefault(_name, types.ModuleType(_name))

from app.agent_runtime import filter_timer_tasks_by_agent  # noqa: E402
from app.syntax_parser import parse_syntax  # noqa: E402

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


class FakeTask:
    def __init__(self, text):
        self.text = text
        self.tool_log = []
        self.main_log = []
        self.frames = []
        self.output = None

    def consume_temp_dialog_output(self):
        return self.text

    def consume_temp_dialog_input(self):
        return None

    def begin_work_episode(self):
        pass

    def push_context(self, agent, stack_content, kind="unknown", request=""):
        self.frames.append((kind, request))

    def set_temp_dialog_output(self, value):
        self.output = value


class FakeAgent:
    def set_default_agent(self, *a, **k):
        pass


print("=== 解析：类型|agent_id|用户id ===")
task = FakeTask("定时任务:query|main|2195239690|||")
parse_syntax(FakeAgent(), task)
res = task.output or {}
t = res.get("timer_task") if isinstance(res, dict) else None
check("识别为 query", bool(t) and t.get("task_type") == "query", repr(t))
check("agent_id=main", bool(t) and t.get("agent_id") == "main", repr(t))
check("content=2195239690", bool(t) and t.get("content") == "2195239690", repr(t))

print("\n=== 按 agent_id 过滤 ===")
tasks = [
    {"task_id": "t1", "agent_id": "main", "content": "main 的"},
    {"task_id": "t2", "agent_id": "astra", "content": "圣诞节"},
    {"task_id": "t3", "agent_id": "lilith", "content": "lilith 的"},
    {"task_id": "t4", "content": "无 agent_id"},
]
main_only = filter_timer_tasks_by_agent(tasks, "main")
check("main 只剩自己的任务", [x["task_id"] for x in main_only] == ["t1"], repr(main_only))
astra_only = filter_timer_tasks_by_agent(tasks, "astra")
check("astra 只剩圣诞节", [x["task_id"] for x in astra_only] == ["t2"], repr(astra_only))
check("空 agent_id 不过滤", len(filter_timer_tasks_by_agent(tasks, "")) == 4)
check("无匹配返回空", filter_timer_tasks_by_agent(tasks, "nobody") == [])

print(f"\n{'ALL OK' if not FAILURES else 'FAILED'} — {CHECKS} checks")
if FAILURES:
    print("failures:", FAILURES)
    raise SystemExit(1)
