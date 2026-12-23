import os
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
BASE_DIR = APP_DIR.parent

ORCHESTRATOR_GRPC_PORT = int(os.getenv("ORCHESTRATOR_GRPC_PORT", "5300"))

OPENVIKING_CONTEXT_TARGET = os.getenv(
    "OPENVIKING_CONTEXT_TARGET",
    "openviking-context-service:5301",
)

MODEL_PROXY_TARGET = os.getenv(
    "MODEL_PROXY_TARGET",
    "model-proxy-service:5302",
)

TOOL_RUNTIME_TARGET = os.getenv(
    "TOOL_RUNTIME_TARGET",
    "tool-runtime-service:5303",
)

# 长工具（dsh/codex/ask-lead）单独部署：走独立 gRPC target / 独立超时，不占短工具 worker
TOOL_RUNTIME_LONG_TARGET = os.getenv(
    "TOOL_RUNTIME_LONG_TARGET",
    "tool-runtime-long.agent.svc.cluster.local:5303",
)
LONG_TOOL_NAMES = {
    item.strip().lower()
    for item in os.getenv("LONG_TOOL_NAMES", "dsh,codex,ask-lead").split(",")
    if item.strip()
}
LONG_TOOL_TIMEOUT_SECONDS = int(os.getenv("LONG_TOOL_TIMEOUT_SECONDS", "3600"))

TIMER_TASK_TARGET = os.getenv(
    "TIMER_TASK_TARGET",
    "timer-task-service.agent.svc.cluster.local:5103",
)

# 运行环境能力档案：部署程序生成，运行期只读（见 app/capabilities.py）
# 目录按三根抽象：容器内 /app/...，单体模式由部署程序指到数据目录
DATA_DIR = Path(os.getenv("DATA_DIR", "/app"))
CAPABILITY_PATH = Path(os.getenv("CAPABILITY_PATH", str(DATA_DIR / "capability.json")))

MAX_AGENT_STEPS = int(os.getenv("MAX_AGENT_STEPS", "30"))
TOOL_TIMEOUT_SECONDS = int(os.getenv("TOOL_TIMEOUT_SECONDS", "120"))
MODEL_TIMEOUT_SECONDS = int(os.getenv("MODEL_TIMEOUT_SECONDS", "300"))
CONTEXT_TIMEOUT_SECONDS = int(os.getenv("CONTEXT_TIMEOUT_SECONDS", "30"))

# 视觉模型路由方式（image_model_profile）：
#   explicit（默认）—— 只有「本轮输入自带图片」或「本轮显式调用 image-view」才切视觉模型；
#                     历史里残留的图片不再让每一轮都走视觉模型。
#   auto            —— 旧行为：上下文里只要有图片就切。
VISION_ROUTE_MODE = os.getenv("VISION_ROUTE_MODE", "explicit").strip().lower()

# no-mock build: orchestrator always calls downstream services.
MOCK_DOWNSTREAM = False

AGENT_CONFIG_PATH = Path(os.getenv("AGENT_CONFIG_PATH", str(BASE_DIR / "config" / "agent_list.json")))
SYSTEM_PROMPT_DIR = Path(os.getenv("SYSTEM_PROMPT_DIR", str(BASE_DIR / "system_prompt")))
# 统一存储前缀：设置了 MYAGENT_STORAGE_ROOT 就按 <root>/workspace 推导，
# 否则退回各路径自己的环境变量/默认值（容器里仍是 /app/workspace）
try:
    from app import storage_paths as _storage
except ImportError:  # pragma: no cover
    import storage_paths as _storage  # type: ignore[no-redef]

WORKSPACE_DIR = _storage.resolve("WORKSPACE_DIR", "workspace", default=str(BASE_DIR / "workspace"))

# 系统杂项设置（dashboard 写入）：当前仅 image_receive_enabled 图像接收开关
SYSTEM_SETTINGS_PATH = Path(
    os.getenv("SYSTEM_SETTINGS_PATH", str(BASE_DIR / "config" / "system_settings.json"))
)

# PROCESS 长期事件记录存储（按 <user_id>/<agent_id>.json 分片）
# 运行期配置目录（NFS：orchestrator/config），reply_images 等运行时数据放这里
CONFIG_DIR = Path(os.getenv("CONFIG_DIR", str(BASE_DIR / "config")))

PROCESS_DIR = Path(os.getenv("PROCESS_DIR", str(BASE_DIR / "config" / "process")))

# ─── 世界书（World Info）──────────────────────────────────────
# 与 PROCESS 同级：/app/config/world_info/（NFS config/orchestrator/config/world_info/）
# - world_info.json：条目（scope 默认当前 agent，无全局）
# - groups.json：agent_id : 群组id 映射（"agent_groups" 字段）
# orchestrator 挂载可写；管理命令（世界书:add 等）与 tool-runtime 的
# worldinfo-* 工具直接原子写这里。
WORLD_INFO_DIR = Path(os.getenv("WORLD_INFO_DIR", str(BASE_DIR / "config" / "world_info")))
WORLD_INFO_PATH = Path(os.getenv("WORLD_INFO_PATH", str(WORLD_INFO_DIR / "world_info.json")))
WORLD_INFO_GROUPS_PATH = Path(os.getenv("WORLD_INFO_GROUPS_PATH", str(WORLD_INFO_DIR / "groups.json")))
# 注入预算（与 search_context 的 max_tokens 互不影响）
WORLD_INFO_MAX_TOKENS = int(os.getenv("WORLD_INFO_MAX_TOKENS", "1500"))
WORLD_INFO_MAX_ENTRIES = int(os.getenv("WORLD_INFO_MAX_ENTRIES", "20"))
# 世界书注入总开关（默认开启）
WORLD_INFO_ENABLED = os.getenv("WORLD_INFO_ENABLED", "true").lower() == "true"

# 智能体间被调用时**不**记录其回合记忆的名单（tool=手，reader=检索器，它们不需要成长记性）
INTER_AGENT_MEMORY_SKIP_AGENTS = {
    item.strip().lower()
    for item in os.getenv("INTER_AGENT_MEMORY_SKIP_AGENTS", "tool,reader").split(",")
    if item.strip()
}
# ─── 步数上限中断时的"收尾摘要" ─────────────────────────────
# 中断不是"丢现场"：把 main_log + tool_log 交给 reader 压缩成
# 已完成 / 关键数据 / 未完成+下一步，作为最终输出，并写进会话历史。
STEP_LIMIT_SUMMARY_ENABLED = os.getenv("STEP_LIMIT_SUMMARY_ENABLED", "true").lower() == "true"
# 交给 reader 的输入上限（字符）：两份日志各条截断后总量再截一次
STEP_LIMIT_SUMMARY_INPUT_CHARS = int(os.getenv("STEP_LIMIT_SUMMARY_INPUT_CHARS", "12000"))
# 每条日志条目截断长度
STEP_LIMIT_SUMMARY_PER_ENTRY_CHARS = int(os.getenv("STEP_LIMIT_SUMMARY_PER_ENTRY_CHARS", "400"))
