import re
import sys
from pathlib import Path

import grpc

from app import config
from app.logger import debug_log

GENERATED_DIR = Path(__file__).parent / "generated"
if str(GENERATED_DIR) not in sys.path:
    sys.path.insert(0, str(GENERATED_DIR))

try:
    import tool_runtime_pb2
    import tool_runtime_pb2_grpc
except ImportError:
    tool_runtime_pb2 = None
    tool_runtime_pb2_grpc = None


def _safe_workspace_segment(value: str | None, default: str = "default") -> str:
    """
    把 user_id 转成安全目录名，避免 /、\\、.. 等路径逃逸。
    """
    raw = str(value or default).strip()
    if not raw:
        raw = default

    safe = re.sub(r"[^0-9A-Za-z_.@-]+", "_", raw)
    safe = safe.strip("._") or default

    if safe in {".", ".."}:
        safe = default

    return safe


class ToolRuntimeClient:
    def __init__(self, target: str = ""):
        self._stub = None
        self.target = str(target or "").strip() or config.TOOL_RUNTIME_TARGET

    def _get_stub(self):
        if self._stub is None:
            channel = grpc.insecure_channel(self.target)
            self._stub = tool_runtime_pb2_grpc.ToolRuntimeStub(channel)
        return self._stub

    def _build_user_workspace_dir(self, user_id: str | None) -> str:
        """
        用户长期工作空间规则：

            /app/workspace/users/<user_id>

        不再使用：

            /app/workspace/tasks/<task_id>
        """
        safe_user_id = _safe_workspace_segment(user_id)
        return str(config.WORKSPACE_DIR / "users" / safe_user_id)

    def execute_tool(
        self,
        task_id: str,
        tool_name: str,
        args: list[str],
        user_id: str = "default",
        session_id: str = "",
        agent_id: str = "",
        process_max_items: int = 0,
        process_max_chars: int = 0,
        mode: str = "",
        timeout_seconds: int = 0,
    ):
        """流式执行工具。

        逐个 yield 事件 dict：
          - {"event_type": "message", "text": ...}     执行过程中的即时文本
          - {"event_type": "image", "text": ..., "artifact": {...}} 执行过程中的即时图片
          - {"event_type": "done", "output": ..., "artifacts": [...], "error": ...} 最终结果
        """
        if tool_runtime_pb2 is None:
            raise RuntimeError("tool_runtime protobuf is not generated")

        workspace_dir = self._build_user_workspace_dir(user_id)
        timeout_s = int(timeout_seconds or config.TOOL_TIMEOUT_SECONDS or 120)

        try:
            request = tool_runtime_pb2.ExecuteToolRequest(
                task_id=task_id,
                tool_name=tool_name,
                skill_name=tool_name,
                args=args,
                kwargs={
                    "user_id": str(user_id or "default"),
                "mode": str(mode or ""),
                    "session_id": str(session_id or ""),
                    "agent_id": str(agent_id or ""),
                    "workspace_scope": "user",
                    # 0 = 不限制；非 0 时由 tool-runtime 的 process-* 强制执行
                    "process_max_items": str(int(process_max_items or 0)),
                    "process_max_chars": str(int(process_max_chars or 0)),
                },
                workspace_dir=workspace_dir,
                timeout_seconds=timeout_s,
            )
            stream = self._get_stub().ExecuteTool(
                request,
                timeout=timeout_s + 10,
            )
            for event in stream:
                artifact = None
                if event.HasField("artifact"):
                    artifact = {
                        "type": event.artifact.type,
                        "local_path": event.artifact.local_path,
                        "asset_url": event.artifact.asset_url,
                    }
                yield {

                    "event_type": event.event_type or "done",
                    "text": event.text,
                    "to": event.target,
                    "artifact": artifact,
                    "output": event.output,
                    "artifacts": [
                        {
                            "type": a.type,
                            "local_path": a.local_path,
                            "asset_url": a.asset_url,
                        }
                        for a in event.artifacts
                    ],
                    "logs": event.logs,
                    "error": event.error,
                }
        except Exception as exc:
            debug_log(f"ExecuteTool failed: {exc}")
            yield {
                "event_type": "done",
                "text": "",
                "artifact": None,
                "output": "",
                "artifacts": [],
                "logs": "",
                "error": str(exc),
            }
