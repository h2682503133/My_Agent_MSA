"""image-view 最小返回测试（纯本地）。

要求：调用 image-view 时，返回给调用方 agent 的这次模型调用只包含
「注意方向 + 图片」；不注入人设、系统提示词、历史、记忆等任何附加内容；
仍走工具压栈（tool result）回程；用户自带图片的视觉路由维持原状。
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
    def __init__(self, events, model_client):
        self.id = "main"
        self.user_id = "u1"
        self.session_id = "s1"
        self.config = {}
        self.tool_client = FakeToolClient(events)
        self.long_tool_client = None
        self._prompt_parts = types.SimpleNamespace(process_max_items=0, process_max_chars=0)
        self.model_client = model_client
        self._extract_raw_model_text = AgentRuntime._extract_raw_model_text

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
            "native_tools": True,
        }

    def refresh_system_prompt(self):
        pass

    def set_default_agent(self, *a, **k):
        pass

    def _emit_user_message(self, *a, **k):
        pass

    def _emit_raw_model_fallback(self, *a, **k):
        pass


DEFAULT_EVENTS = [
    {"event_type": "model_image", "text": "已载入图片",
     "artifact": {"asset_url": IMAGE, "local_path": "a.png"}},
    {"event_type": "done", "output": "已载入图片：a.png。", "error": ""},
]


def run_tool(args, events=None, hint_kwargs=None):
    task = TaskRuntime(task_id="t1", user=RuntimeUser(id="u1", session_id="s1"), content="hi", channel="web")
    task.set_temp_dialog_output({"tool": "image-view", "args": args, "kwargs": hint_kwargs or {}})
    fake = FakeSelf(events if events is not None else DEFAULT_EVENTS, FakeModelClient())
    emitted = []
    AgentRuntime._run_tool(fake, task, emitted.append)
    return task, fake, emitted


print("=== _run_tool：image-view 只登记返回标记，不直接调模型 ===")
task, fake, emitted = run_tool(["uploads/a.png", "看我的姿态"])
check("不直接调模型", len(fake.model_client.calls) == 0)
ret = task.metadata.get("_image_view_return") or {}
check("记录注意方向", ret.get("hint") == "看我的姿态", repr(ret))
check("记录图片", ret.get("image") == IMAGE)
check("不挂 temp_dialog_images", task.temp_dialog_images == [], repr(task.temp_dialog_images))
check("不置 _vision_explicit", "_vision_explicit" not in task.metadata, repr(task.metadata))
check("工具结果文本=注意方向", task.consume_temp_dialog_output() == "看我的姿态",
      repr(task.consume_temp_dialog_output()))
check("tool_log 记录结果", any("结果:看我的姿态" in x for x in task.tool_log), repr(task.tool_log))
check("未向用户发消息/图片", len(emitted) == 1 and emitted[0]["type"] == "assistant_intermediate", repr(emitted))

print("\n=== send()：tool result 回程只发「注意方向 + 图片」 ===")
agent = FakeSelf(DEFAULT_EVENTS, FakeModelClient("图里有一只鹈鹕"))
task2 = TaskRuntime(task_id="t1", user=RuntimeUser(id="u1", session_id="s1"), content="hi", channel="web")
task2.metadata["_image_view_return"] = {"hint": "看我的姿态", "image": IMAGE}
task2.images = ["data:image/png;base64,USER_IMAGE"]
task2.set_temp_dialog_input("【收到返回】\n已载入图片：a.png。（这行不应进入模型）")
emitted2 = []
AgentRuntime.send(agent, task2, emitted2.append)
calls = agent.model_client.calls
check("模型调用 1 次", len(calls) == 1, str(len(calls)))
call = calls[0] if calls else {}
check("走视觉模型", call.get("model_profile") == "default-main-vision", repr(call.get("model_profile")))
msgs = call.get("messages") or []
check("仅 1 条 user 消息", len(msgs) == 1 and msgs[0].get("role") == "user", repr(msgs))
check("没有 system/历史/工具结果文本",
      all(m.get("role") != "system" for m in msgs)
      and all("这行不应进入模型" not in str(m.get("content")) for m in msgs))
check("content 只有注意方向", msgs and msgs[0].get("content") == "看我的姿态", repr(msgs))
check("图片只有本次 image-view 那张（不带用户历史图）",
      msgs and msgs[0].get("images") == [IMAGE], repr(msgs[0].get("images") if msgs else None))
params = call.get("params") or {}
check("不带 tools", "tools" not in params and "tool_choice" not in params, repr(params))
check("标记已消费", "_image_view_return" not in task2.metadata, repr(task2.metadata))
check("模型输出成为 agent 回复", task2.consume_temp_dialog_output() == "图里有一只鹈鹕",
      repr(task2.consume_temp_dialog_output()))

print("\n=== 无注意方向：content 为空，仍只有图片 ===")
agent3 = FakeSelf(DEFAULT_EVENTS, FakeModelClient("ok"))
task3 = TaskRuntime(task_id="t1", user=RuntimeUser(id="u1", session_id="s1"), content="hi", channel="web")
task3.metadata["_image_view_return"] = {"hint": "", "image": IMAGE}
AgentRuntime.send(agent3, task3, lambda e: None)
m3 = agent3.model_client.calls[0]["messages"]
check("content 为空", m3[0]["content"] == "", repr(m3[0]["content"]))
check("图片仍带上", m3[0]["images"] == [IMAGE])

print("\n=== 工具失败：不登记最小返回，保留原错误 ===")
err_events = [{"event_type": "done", "output": "", "error": "文件不存在"}]
task4, _, _ = run_tool(["no-such.png", "看看"], events=err_events)
check("没有返回标记", "_image_view_return" not in task4.metadata, repr(task4.metadata))
check("返回工具执行失败", task4.consume_temp_dialog_output() == "工具执行失败：文件不存在",
      repr(task4.consume_temp_dialog_output()))

print(f"\n{'ALL OK' if not FAILURES else 'FAILED'} — {CHECKS} checks")
if FAILURES:
    print("failures:", FAILURES)
    raise SystemExit(1)
