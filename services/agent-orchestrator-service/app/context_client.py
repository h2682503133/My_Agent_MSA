import sys
from pathlib import Path

import grpc

from app import config

# AppendTurnRequest.metadata 键：声明 "assistant 正文首部已带真实发言者"（多 agent 扇出写入用）。
# ⚠️ 必须与 openviking-context-service 的 viking_store.AUTHOR_IN_CONTENT_KEY 完全一致：
# 两边一旦漂移，扇出写入会被存储层再补一次 `<收件人>: ` 前缀，而读取侧只取最外层 →
# 每个收件人都把别人的话当成自己说的。tools/prompt_plan_fanout_smoke_test.py 有比对。
AUTHOR_IN_CONTENT_KEY = "author_in_content"
from app.local_context import append as local_append
from app.local_context import search as local_search
from app.logger import debug_log

# profile 单条由 context-service 打这个前缀（见 openviking-context-service/app/memory_assembly.PROFILE_MARKER）。
# 两边必须一致：编排层据此把它从【长期记忆】里拆出来，放到历史免责框之上。
PROFILE_MARKER = "【用户画像】"

GENERATED_DIR = Path(__file__).parent / "generated"
if str(GENERATED_DIR) not in sys.path:
    sys.path.insert(0, str(GENERATED_DIR))

try:
    import openviking_context_pb2
    import openviking_context_pb2_grpc
except ImportError:
    openviking_context_pb2 = None
    openviking_context_pb2_grpc = None


# 记忆类型 → 注入头里的中文标签；空/未知 → 退回【长期记忆】。
_MEMORY_TYPE_LABELS = {
    "events": "事件",
    "event": "事件",
    "preferences": "偏好",
    "preference": "偏好",
    "entities": "实体",
    "entity": "实体",
    "experiences": "经验",
    "experience": "经验",
    "profile": "画像",
    "identity": "身份",
    "soul": "设定",
}


def memory_header(memory_type: str) -> str:
    """【长期记忆-事件】这类注入头；类型未知时退回【长期记忆】。"""
    label = _MEMORY_TYPE_LABELS.get(str(memory_type or "").strip().lower(), "")
    return f"【长期记忆-{label}】" if label else "【长期记忆】"



class ContextClient:
    def __init__(self):
        self._stub = None

    @staticmethod
    def backend_enabled() -> bool:
        """是否启用 openviking-context 服务（目标为空 = 只用本地记忆）。"""
        return bool(str(getattr(config, "OPENVIKING_CONTEXT_TARGET", "") or "").strip())

    def _get_stub(self):
        if not self.backend_enabled():
            raise RuntimeError("openviking-context 未启用（OPENVIKING_CONTEXT_TARGET 为空）")
        if self._stub is None:
            channel = grpc.insecure_channel(config.OPENVIKING_CONTEXT_TARGET)
            self._stub = openviking_context_pb2_grpc.OpenVikingContextStub(channel)
        return self._stub

    def search_context(
        self,
        user_id: str,
        session_id: str,
        query: str,
        agent_id: str = "main",
        top_k: int = 8,
        max_tokens: int = 3000,
        max_messages: int = 6,
        commit_limit: int = 0,
    ):
        if openviking_context_pb2 is None or not self.backend_enabled():
            # 本地记忆模式：直接用本地窗口 + 长期摘要，不打 gRPC
            return local_search(
                user_id=user_id,
                session_id=session_id,
                agent_id=agent_id or "main",
            )

        try:
            request = openviking_context_pb2.SearchContextRequest(
                user_id=user_id,
                session_id=session_id,
                agent_id=agent_id or "main",
                query=query,
                top_k=top_k,
                max_tokens=max_tokens,
                max_messages=max_messages,
                commit_limit=commit_limit,
            )
            response = self._get_stub().SearchContext(
                request,
                timeout=config.CONTEXT_TIMEOUT_SECONDS,
            )

            if getattr(response, "error", ""):
                debug_log(f"SearchContext returned error: {response.error}")

            messages = []
            if response.session_summary:
                messages.append({
                    "role": "system",
                    "content": f"【会话摘要】\n{response.session_summary}",
                })
            for memory in response.memories:
                content = memory.content or ""
                # profile 已由 context-service 打上【用户画像】标记：
                # 它会被放到历史免责框**之上**（当系统设定），所以这里不再套【长期记忆】前缀。
                if content.startswith(PROFILE_MARKER):
                    messages.append({"role": "system", "content": content})
                else:
                    messages.append({
                        "role": "system",
                        "content": f"{memory_header(getattr(memory, 'memory_type', ''))}{content}",
                    })
            for msg in response.recent_messages:
                messages.append({
                    "role": msg.role,
                    "content": msg.content,
                    "created_at": getattr(msg, "created_at", "") or "",
                })
            return messages
        except Exception as exc:
            debug_log(f"SearchContext failed: {exc}")
            # openviking-context-service 未部署或不可用：降级为本地维护的最近对话上下文
            local_messages = local_search(
                user_id=user_id,
                session_id=session_id,
                agent_id=agent_id or "main",
            )
            if local_messages:
                return local_messages
            # 本地也无历史时，注入提示让模型感知长期记忆不可用
            return [{
                "role": "system",
                "content": "【系统提示】当前使用本地记忆（无 OpenViking）：本次对话没有历史记录；"
                           "长期记忆会按轮数自动压缩保存。",
            }]

    def search_world_info(
        self,
        user_id: str,
        agent_id: str = "main",
        query: str = "",
        recent_messages=None,
        max_tokens: int = 1500,
        max_entries: int = 20,
    ):
        """世界书检索（openviking-context-service SearchWorldInfo）。

        失败静默降级返回 []（世界书不可用时不影响主流程）。
        """
        if openviking_context_pb2 is None:
            return []
        try:
            request = openviking_context_pb2.SearchWorldInfoRequest(
                user_id=user_id,
                agent_id=agent_id or "main",
                query=query or "",
                recent_messages=list(recent_messages or []),
                max_tokens=int(max_tokens or 0),
                max_entries=int(max_entries or 0),
            )
            response = self._get_stub().SearchWorldInfo(
                request,
                timeout=config.CONTEXT_TIMEOUT_SECONDS,
            )
            if getattr(response, "error", ""):
                debug_log(f"SearchWorldInfo returned error: {response.error}")
                return []
            hits = []
            for hit in response.hits:
                hits.append({
                    "entry_id": hit.entry_id,
                    "keys": list(hit.keys),
                    "content": hit.content,
                    "priority": hit.priority,
                    "constant": hit.constant,
                    "token_count": hit.token_count,
                })
            return hits
        except Exception as exc:
            debug_log(f"SearchWorldInfo failed: {exc}")
            return []

    def append_turn(
        self,
        user_id: str,
        session_id: str,
        task_id: str,
        user_message: str,
        assistant_message: str,
        agent_id: str = "main",
        tool_summaries=None,
        commit_limit: int = 0,
        max_messages: int = 6,
        metadata=None,
        notes=None,
    ):
        if openviking_context_pb2 is None or not self.backend_enabled():
            return local_append(
                user_id=user_id,
                session_id=session_id,
                agent_id=agent_id or "main",
                user_message=user_message,
                assistant_message=assistant_message,
                commit_limit=commit_limit,
                max_messages=max_messages,
            )

        try:
            request = openviking_context_pb2.AppendTurnRequest(
                user_id=user_id,
                session_id=session_id,
                agent_id=agent_id or "main",
                task_id=task_id,
                user_message=user_message,
                assistant_message=assistant_message,
                tool_summaries=tool_summaries or [],
                # metadata 透传（多 agent 扇出时用 author_in_content 声明"正文首部已带真实发言者"）
                metadata=dict(metadata or {}),
                commit_limit=commit_limit,
                max_messages=max_messages,
                notes=list(notes or []),
            )
            response = self._get_stub().AppendTurn(request, timeout=config.CONTEXT_TIMEOUT_SECONDS)
            if not response.ok:
                debug_log(f"AppendTurn returned ok=false: {response.error}")
            return bool(response.ok)
        except Exception as exc:
            debug_log(f"AppendTurn failed: {exc}")
            # 降级：写入本地维护的最近对话上下文（openviking-context-service 不可用时）
            local_append(
                user_id=user_id,
                session_id=session_id,
                agent_id=agent_id or "main",
                user_message=user_message,
                assistant_message=assistant_message,
                commit_limit=commit_limit,
                max_messages=max_messages,
            )
            return False
