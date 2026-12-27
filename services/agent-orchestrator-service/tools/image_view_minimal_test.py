"""image-view 最小视觉调用 + tool frame 栈帧测试（纯本地）。

要求：
- image-view 内部的最小视觉调用只发「注意方向 + 图片」，
  不注入人设/系统提示词/历史/记忆/其它上下文
- 结果作为普通 tool result，经 tool 栈帧回到发起调用的 agent，
  由该 agent 接着产出回复（栈帧行为对齐普通工具调用）
- 用户自带图片的视觉路由维持原状
"""

import sys
import types
from pathlib import Path

SERVICE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVICE_DIR))

for _name in ("timer_task_pb2", "timer_task_pb2_grpc"):
    sys.modules.setdefault(_name, types.ModuleType(_name))

from app.agent_runtime import AgentRuntime  # noqa: E402
from app.syntax_parser import parse_syntax  # noqa: E402
from app.task_runtime import RuntimeUser, TaskRuntime  # noqa: E402
from app import agent_runtime as _ar  # noqa: E402

_ar.debug_log = lambda *a, **k: None
_ar.chat_log = lambda *a, **k: None
_ar.tool_permissions.check = lambda *a, **k: (True, "")

FAILURES = []
CHECKS = 0
IMAGE = "data:image/png;base64,AAA"


def check(name, cond, extra=""):
    global CHECKS
    CHECKS += 1
    if not cond:
        FAILURES.append(name)
        print(f"  FAIL  {name} {extra}")
    else:
        print(f"  ok    {name}")


class FakeToolClient:
    target = "short"

    def __init__(self, events):
        self.events = events

    def execute_tool(self, **kwargs):
        yield from self.events


class FakeModelClient:
    def __init__(self, text="图里有一只鹈鹕"):
        self.calls = []
        self.text = text

    def chat_completion(self, **kwargs):
        self.calls.append(kwargs)
        return {"text": self.text}


class FakeSelf:
    def __init__(self, events, model_client, agent_id="main"):
        self.id = agent_id
        self.user_id = "u1"
        self.session_id = "s1"
        self.config = {}
        self.tool_client = FakeToolClient(events)
        self.long_tool_client = None
        self._prompt_parts = types.SimpleNamespace(process_max_items=0, process_max_chars=0)
        self.model_client = model_client
        self._emitted = []
        self._image_view_describe = types.MethodType(AgentRuntime._image_view_describe, self)

    def current_mode(self):
        return "default"

    def build_event(self, task, event_type, **kwargs):
        return {"type": event_type, **kwargs}

    def effective_config(self):
        return {
            "model_profile": "dsv4f-agent",
            "image_model_profile": "default-main-vision",
            "temperature": 0.6,
            "max_tokens": 512,
        }

    def set_default_agent(self, *a, **k):
        pass


DEFAULT_EVENTS = [
    {"event_type": "model_image", "text": "已载入图片",
     "artifact": {"asset_url": IMAGE, "local_path": "a.png"}},
    {"event_type": "done", "output": "已载入图片：a.png。", "error": ""},
]


def make_task(text=None):
    task = TaskRuntime(task_id="t1", user=RuntimeUser(id="u1", session_id="s1"), content="hi", channel="web")
    if text is not None:
        task.set_temp_dialog_output(text)
    return task


print("=== 最小视觉调用：只发注意方向 + 图片 ===")
task = make_task({"tool": "image-view", "args": ["uploads/a.png", "看我的姿态"], "kwargs": {}})
fake = FakeSelf(DEFAULT_EVENTS, FakeModelClient())
emitted = []
AgentRuntime._run_tool(fake, task, emitted.append)
calls = fake.model_client.calls
check("视觉模型调用 1 次", len(calls) == 1, str(len(calls)))
call = calls[0] if calls else {}
check("走 image_model_profile", call.get("model_profile") == "default-main-vision", repr(call.get("model_profile")))
msgs = call.get("messages") or []
check("messages 只有 1 条 user", len(msgs) == 1 and msgs[0].get("role") == "user", repr(msgs))
check("没有 system 消息", all(m.get("role") != "system" for m in msgs))
check("content 只含注意方向", msgs and msgs[0].get("content") == "看我的姿态",
      repr(msgs[0].get("content") if msgs else None))
check("images 只有这张图", msgs and msgs[0].get("images") == [IMAGE])
params = call.get("params") or {}
check("不带 tools", "tools" not in params and "tool_choice" not in params, repr(params))
check("不挂后续轮次图片", task.temp_dialog_images == [], repr(task.temp_dialog_images))
check("不置 _vision_explicit", "_vision_explicit" not in task.metadata, repr(task.metadata))
check("无特殊 send 标记", "_image_view_return" not in task.metadata, repr(task.metadata))
check("工具结果 = 视觉描述", task.consume_temp_dialog_output() == "图里有一只鹈鹕",
      repr(task.consume_temp_dialog_output()))
check("tool_log 记录视觉描述", any("结果:图里有一只鹈鹕" in x for x in task.tool_log), repr(task.tool_log))
check("未向用户发图事件", all(e.get("type") == "assistant_intermediate" for e in emitted), repr(emitted))

print("\n=== tool frame：压栈后结果回到发起调用的 agent ===")
task2 = make_task("工具调用:image-view|uploads/a.png|看我的姿态")
caller = FakeSelf(DEFAULT_EVENTS, FakeModelClient(), agent_id="lilith")
parse_syntax(caller, task2)
check("parse_syntax 压入 tool 帧（来自调用者）",
      len(task2.agent_context) == 2
      and task2.agent_context[-1].get("kind") == "tool"
      and task2.agent_context[-1].get("from") is caller,
      repr(task2.agent_context[-1].get("kind")))
parsed = task2.consume_temp_dialog_output()
tool_call = parsed.get("tool_call") if isinstance(parsed, dict) else None
check("解析出 image-view 工具调用", isinstance(tool_call, dict) and tool_call.get("tool") == "image-view",
      repr(parsed))
task2.set_temp_dialog_output(tool_call)
AgentRuntime._run_tool(caller, task2, lambda e: None)
check("_run_tool 不弹栈（帧仍在栈顶等主循环弹）",
      len(task2.agent_context) == 2 and task2.agent_context[-1].get("from") is caller,
      f"len={len(task2.agent_context)} kind={task2.agent_context[-1].get('kind')}")
ctx = task2.pop_context()
check("弹栈回到发起调用的 agent", ctx.get("from") is caller and ctx.get("kind") == "tool")
task2.target = ctx.get("from")
check("工具结果经帧回到调用者", task2.consume_temp_dialog_output() == "图里有一只鹈鹕",
      repr(task2.consume_temp_dialog_output()))

print("\n=== 无注意方向：content 为空，仍只有图片 ===")
task3 = make_task({"tool": "image-view", "args": ["uploads/a.png"], "kwargs": {}})
fake3 = FakeSelf(DEFAULT_EVENTS, FakeModelClient("ok"))
AgentRuntime._run_tool(fake3, task3, lambda e: None)
m3 = fake3.model_client.calls[0]["messages"]
check("content 为空", m3[0]["content"] == "", repr(m3[0]["content"]))
check("图片仍带上", m3[0]["images"] == [IMAGE])

print("\n=== 视觉调用失败：作为工具结果返回，不崩溃 ===")
class BoomModel(FakeModelClient):
    def chat_completion(self, **kwargs):
        raise RuntimeError("boom")

task4 = make_task({"tool": "image-view", "args": ["uploads/a.png", "看看"], "kwargs": {}})
fake4 = FakeSelf(DEFAULT_EVENTS, BoomModel())
AgentRuntime._run_tool(fake4, task4, lambda e: None)
out4 = task4.consume_temp_dialog_output()
check("返回图片查看失败", str(out4).startswith("图片查看失败：boom"), repr(out4))

print("\n=== 工具本身失败：不调视觉模型，保留原错误 ===")
class NoCallModel(FakeModelClient):
    def chat_completion(self, **kwargs):
        self.calls.append(kwargs)
        raise AssertionError("should not call model")

err_events = [{"event_type": "done", "output": "", "error": "文件不存在"}]
task5 = make_task({"tool": "image-view", "args": ["no-such.png", "看看"], "kwargs": {}})
fake5 = FakeSelf(err_events, NoCallModel())
AgentRuntime._run_tool(fake5, task5, lambda e: None)
check("不调视觉模型", len(fake5.model_client.calls) == 0)
check("返回工具执行失败", task5.consume_temp_dialog_output() == "工具执行失败：文件不存在",
      repr(task5.consume_temp_dialog_output()))

print(f"\n{'ALL OK' if not FAILURES else 'FAILED'} — {CHECKS} checks")
if FAILURES:
    print("failures:", FAILURES)
    raise SystemExit(1)
