"""vrchat-service 配置（环境变量）。"""

from __future__ import annotations

import os
from pathlib import Path


def _env(name: str, default: str) -> str:
    return (os.environ.get(name) or default).strip()


def _repo_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "config").is_dir():
            return parent
    return here.parents[2]


# gRPC
GRPC_LISTEN = _env("VRCHAT_GRPC_LISTEN", "0.0.0.0:5300")
HTTP_LISTEN = _env("VRCHAT_HTTP_LISTEN", "0.0.0.0:5301")
SERVICE_VERSION = "1.0.0"

# 姿态表：容器内默认 /service/config/vrc/poses.json；本机开发时回退到仓库 config/
POSES_PATH = Path(_env("VRCHAT_POSES_PATH", "")) if _env("VRCHAT_POSES_PATH", "") else None


def _service_file() -> dict:
    """可选：config/vrc/service.json 覆盖环境变量（本机开发用，避免每次设 env）。"""
    try:
        import json
        path = _repo_root() / "config" / "vrc" / "service.json"
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001
        pass
    return {}


def poses_path() -> Path:
    if POSES_PATH:
        return POSES_PATH
    local = Path("/service/config/vrc/poses.json")
    if local.exists():
        return local
    return _repo_root() / "config" / "vrc" / "poses.json"


# 默认编号
SIT_ID = int(_env("VRCHAT_SIT_ID", "250"))
STAND_ID = int(_env("VRCHAT_STAND_ID", "254"))
# ── 渠道（提交给 orchestrator）──────────────────────────────────────────────
CHANNEL = _env("VRCHAT_CHANNEL", "vrchat")
SESSION_MODE = _env("VRCHAT_SESSION_MODE", "independent")   # shared | independent
DEFAULT_USER_ID = _env("VRCHAT_USER_ID", "owner")
AGENT_ID = _env("VRCHAT_AGENT_ID", "")
SCHEDULER_TARGET = _env("SCHEDULER_TARGET", "") or str(_service_file().get("schedulerTarget") or "")
SUBSCRIBER_ID = _env("VRCHAT_SUBSCRIBER_ID", "vrchat-1")
SUBSCRIBER_PRIORITY = int(_env("VRCHAT_SUBSCRIBER_PRIORITY", "80"))
