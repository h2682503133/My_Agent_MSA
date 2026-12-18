"""
OpenViking context adapter for My_Agent_MSA.

Matches original My_Agent/core/Agent/Agent.py semantics:
- full_session_id = f"{agent_id}_{session_id}", e.g. main_web_h268 (session_id = web_h268)
- user_id is the real OpenViking user identity
- use official HTTP session APIs directly:
    get_session(session_id, auto_create=True)
    add_message(session_id, role, content=..., role_id=...)
    get_session_context(session_id, token_budget=...)
    commit_session(session_id)
"""

import asyncio
import inspect
import json as _json
import re
import threading
import urllib.request
import urllib.error
from typing import Any

from app import config
from app.logger import debug_log, log
from app import memory_assembly as assembly
from app import session_recall
from app.text_utils import clean_text, format_assistant_content
from app.world_info import search_world_info as _world_info_search

# AppendTurnRequest.metadata 键：调用方声明「assistant 正文首部已带真实发言者」。
# 多 agent 扇出写入时 agent_id 是**收件人**（要拿去拼 session key），真实发言者由调用方
# 写在正文首部；此时不能再无条件补前缀，否则正文会变成 `<收件人>: <发言者>: …`，
# 而读取侧（history_speaker）只取最外层前缀 → 每个收件人都把别人的话当成自己说的。
AUTHOR_IN_CONTENT_KEY = "author_in_content"

# ── SDK 版本兼容（0.4.x 用关键字参数，0.5.x 挪进了 Options 对象）──────────
def _sdk_options(name: str, **kwargs):
    """构造 0.5.x 的 Options 对象；SDK 里没有这个类就返回 None（退回旧的关键字参数写法）。"""
    for module in ("openviking_sdk.options", "openviking.options"):
        try:
            import importlib

            cls = getattr(importlib.import_module(module), name, None)
        except Exception:  # noqa: BLE001
            cls = None
        if cls is None:
            continue
        try:
            return cls(**kwargs)
        except Exception as exc:  # noqa: BLE001
            debug_log(f"[sdk] 构造 {name} 失败（退回旧写法）: {exc}")
            return None
    return None


def _create_session_options(policy: dict):
    return _sdk_options("CreateSessionOptions", memory_policy=policy)


def _find_options(threshold: float):
    if threshold and threshold > 0:
        return _sdk_options("FindOptions", score_threshold=float(threshold))
    return None


def _search_options(threshold: float):
    if threshold and threshold > 0:
        return _sdk_options("SearchOptions", score_threshold=float(threshold))
    return None


# peer_id 只允许这些字符（OpenViking 的 identifier 规则：单段、不能带 /）
_PEER_ID_RE = re.compile(r"^[a-zA-Z0-9_.@-]+$")


def peer_id_for_agent(agent_id: str, mode: str = "") -> str:
    """本轮消息的 peer_id。

    - 记忆空间是用户级，所以"对端"就是当时交互的 agent/角色 → 取 agent_id；
    - `OPENVIKING_PEER_ID_MODE=off` 可整体关掉（不传，回到改造前行为）；
    - agent_id 为空或含非法字符（OpenViking 只接受 [A-Za-z0-9_.@-]）→ 返回 ""，宁可不传也不让写入失败。
    """
    resolved_mode = str(mode or config.OPENVIKING_PEER_ID_MODE or "").strip().lower()
    if resolved_mode in {"off", "none", "false", "0"}:
        return ""
    value = str(agent_id or "").strip()
    if not value or value in {".", ".."} or value.count("@") > 1 or not _PEER_ID_RE.match(value):
        debug_log(f"[peer_id] agent_id={agent_id!r} 不能作为 peer_id，跳过")
        return ""
    return value


# 超时后被放弃但仍在后台跑的召回任务（要留引用，否则可能被回收）
_BACKGROUND_TASKS: set = set()


def _truthy(value) -> bool:
    """宽容布尔解析（与项目其他地方同口径）。缺失 / 无法识别 → False。"""
    return str(value or "").strip().lower() in ("true", "1", "yes", "on", "是", "开")


def _run_coro_sync(coro):
    """Run an async call from sync gRPC code without reusing event-loop clients."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    box = {"result": None, "error": None}

    def runner():
        try:
            box["result"] = asyncio.run(coro)
        except Exception as exc:
            box["error"] = exc

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    thread.join()
    if box["error"] is not None:
        raise box["error"]
    return box["result"]


class OpenVikingServerBackend:
    def __init__(self, url: str, api_key: str = "", account: str = "", account_mode: str = "fixed", root_api_key: str = ""):
        self.url = (url or "").rstrip("/")
        self.api_key = api_key or ""
        self.root_api_key = root_api_key or ""
        self.account = account or "my-agent"
        self.account_mode = account_mode or "fixed"
        self._user_api_keys: dict[str, str] = {}  # user_id -> per-user API key cache
    def _resolve_account(self, user_id: str) -> str:
        """所有用户共用同一个 OpenViking Account，靠 per-user API key 隔离。"""
        return self.account

    def _http_request(self, method: str, path: str, api_key: str, body: dict | None = None) -> dict:
        """同步 HTTP 请求 OpenViking REST API。"""
        url = f"{self.url}{path}"
        data = _json.dumps(body).encode("utf-8") if body else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("X-API-Key", api_key)
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return _json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body_text = e.read().decode("utf-8", errors="replace") if e.fp else ""
            raise RuntimeError(f"OpenViking HTTP {e.code}: {body_text}")

    def _ensure_openviking_user(self, user_id: str) -> str:
        """确保 OpenViking 中存在该用户，返回其 per-user API key。
        
        用 root_api_key 在 account 下创建用户，返回 user_key。
        如果用户已存在（409），尝试从缓存返回。
        """
        if not self.root_api_key:
            raise RuntimeError(
                "OPENVIKING_ROOT_API_KEY is required to create users. "
                "Set it via env or secret file."
            )

        account = self._resolve_account(user_id)
        debug_log(f"[user-create] creating OpenViking user {user_id} in account {account}")
        try:
            result = self._http_request(
                "POST",
                f"/api/v1/admin/accounts/{account}/users",
                self.root_api_key,
                {"user_id": user_id, "role": "user"},
            )
        except RuntimeError as e:
            error_msg = str(e)
            if "409" in error_msg or "already exists" in error_msg.lower():
                # 用户已存在：**只取 key，绝不删用户**。
                # 删 OpenViking 用户会连 `user/<uid>/` 整棵子树（memories + sessions）
                # 一起清空 —— 曾经就是这样把用户记忆删光的，见本文件顶部注释。
                existing = self._fetch_existing_user_key(user_id, account)
                lookup_state = "ok" if existing else ""
                if not existing:
                    lookup_state, existing = self._lookup_key_in_user_service(user_id)
                if existing:
                    self._user_api_keys[user_id] = existing
                    self._store_key_to_user_service(user_id, existing)
                    log(f"[user-create] user {user_id} exists, reused existing key (no delete)")
                    return existing
                # 到这里：拿不到 key。**无论是"确实没有"还是"user-service 暂时不可用"，都不删用户。**
                if lookup_state == "unavailable":
                    log(
                        f"[user-create] user-service 暂不可用（超时/连接失败），"
                        f"保守处理：保留 {user_id} 的数据，本轮降级为共享 key"
                    )
                    raise RuntimeError(
                        f"OpenViking user {user_id} exists; key lookup temporarily unavailable"
                    )
                log(
                    f"[user-create] user {user_id} exists but user-service has no stored key; "
                    "keeping user data intact and falling back to shared key"
                )
                raise RuntimeError(
                    f"OpenViking user {user_id} already exists but its key is unavailable"
                )
            else:
                raise

        user_key = (result.get("result", {}) or {}).get("user_key", "") or result.get("user_key", "") or result.get("api_key", "") or ""
        if user_key:
            self._user_api_keys[user_id] = user_key
            self._store_key_to_user_service(user_id, user_key)
            log(f"[user-create] OpenViking user {user_id} created, key cached")
        else:
            log(f"[user-create] OpenViking user {user_id} created but no key in response: {result}")

        return user_key

    def _fetch_existing_user_key(self, user_id: str, account: str) -> str:
        """从 OpenViking admin 用户列表里取已有用户的 api_key（无损、权威）。

        admin 接口会返回每个用户的 api_key（已验证），所以 409 时完全不需要删用户再重建。
        任何异常都返回空串，由调用方降级处理。
        """
        try:
            result = self._http_request(
                "GET", f"/api/v1/admin/accounts/{account}/users", self.root_api_key
            )
            for item in result.get("result") or []:
                if str(item.get("user_id") or "") == str(user_id) and item.get("api_key"):
                    return str(item["api_key"])
        except Exception as exc:  # noqa: BLE001
            log(f"[user-create] admin 用户列表查询失败（{user_id}）: {exc}")
        return ""

    def _lookup_key_in_user_service(self, user_id: str) -> tuple[str, str]:
        """向 user-service 查 key，返回 (状态, key)。

        状态：
          ok          —— 拿到了 key
          missing     —— 服务明确表示"没有这个 key"（HTTP 404 / ok=false）
          unavailable —— 连不上/超时/5xx：**只是暂时不可用，不代表没有 key**
        """
        user_svc_url = getattr(config, "USER_SERVICE_URL", "")
        if not user_svc_url:
            return "unavailable", ""
        import urllib.error as _ue
        import urllib.request as _ur

        url = f"{user_svc_url}/openviking_key/{user_id}"
        try:
            req = _ur.Request(url, method="GET")
            with _ur.urlopen(req, timeout=5) as resp:
                data = _json.loads(resp.read().decode("utf-8"))
                key = str(data.get("api_key") or "")
                if data.get("ok") and key:
                    return "ok", key
                return "missing", ""
        except _ue.HTTPError as exc:
            if exc.code == 404:
                return "missing", ""
            log(f"[user-create] user-service 查询 {user_id} 返回 HTTP {exc.code}（按暂不可用处理）")
            return "unavailable", ""
        except Exception as exc:  # noqa: BLE001
            # 连接被拒 / 超时 / DNS：user-service 正在重启或过载 —— 绝不能当成"没有 key"
            log(f"[user-create] user-service 查询 {user_id} 失败（按暂不可用处理）: {exc}")
            return "unavailable", ""

    def _fetch_key_from_user_service(self, user_id: str) -> str | None:
        """兼容旧调用点：只返回 key（拿不到返回 None）。新代码用 _lookup_key_in_user_service。"""
        return self._lookup_key_in_user_service(user_id)[1] or None

    def _store_key_to_user_service(self, user_id: str, api_key: str) -> bool:
        """将 API key 存储到 user-service（失败要可见：静默失败会导致下次查不到 key）。

        不带 key 本体进日志；失败重试一次，最终失败只记日志、不抛（存储不是关键路径）。
        """
        user_svc_url = getattr(config, "USER_SERVICE_URL", "")
        if not user_svc_url:
            log("[user-create] 未配置 USER_SERVICE_URL，key 只能留在内存缓存里")
            return False
        import urllib.request as _ur

        url = f"{user_svc_url}/openviking_key/{user_id}"
        body = _json.dumps({"api_key": api_key}).encode("utf-8")
        for attempt in (1, 2):
            try:
                req = _ur.Request(url, data=body, method="POST")
                req.add_header("Content-Type", "application/json")
                with _ur.urlopen(req, timeout=5) as resp:
                    resp.read()
                return True
            except Exception as exc:  # noqa: BLE001
                if attempt == 2:
                    log(
                        f"[user-create] 保存 {user_id} 的 key 到 user-service 失败"
                        f"（重试 1 次后仍失败）: {exc}"
                    )
        return False

    def _resolve_user_token(self, user_id: str) -> str:
        """获取 per-user token（用于 X-OpenViking-User-Key header）。"""
        if user_id == "system":
            return ""
        cached = self._user_api_keys.get(user_id)
        if cached:
            return cached
        if self.root_api_key:
            try:
                return self._ensure_openviking_user(user_id)
            except Exception as exc:
                log(f"[user-create] failed to create user {user_id}: {exc}")
        return ""

    def _resolve_api_key(self, user_id: str) -> str:
        """API Key：system → agent-service key（技能文档等系统操作），其他 → per-user key。"""
        if user_id == "system":
            return self.api_key or self.root_api_key

        cached = self._user_api_keys.get(user_id)
        if cached:
            return cached
        if self.root_api_key:
            try:
                key = self._ensure_openviking_user(user_id)
                if key:
                    return key
            except Exception as exc:
                log(f"[user-create] failed to create user {user_id}: {exc}")
        return self.api_key


    async def _maybe_await(self, value):
        if inspect.isawaitable(value):
            return await value
        return value

    def _client_kwargs(self, client_cls, user_id: str, agent_id: str, api_key: str = "") -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        resolved_key = api_key or self.api_key

        try:
            params = inspect.signature(client_cls).parameters
        except Exception:
            params = {}

        has_var_keyword = any(
            param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
        )

        if "url" in params:
            kwargs["url"] = self.url
        elif "base_url" in params:
            kwargs["base_url"] = self.url
        elif "endpoint" in params:
            kwargs["endpoint"] = self.url
        else:
            # openviking >=0.4 uses *args/**kwargs; always pass url
            kwargs["url"] = self.url
            kwargs["api_key"] = resolved_key

        if resolved_key:
            for key_name in ("api_key", "root_api_key", "token", "auth_token"):
                if key_name in params:
                    kwargs[key_name] = resolved_key
                    break

        account = self._resolve_account(user_id)
        if account:
            kwargs["account"] = account
            kwargs["account_id"] = account

        if user_id:
            kwargs["user_id"] = user_id
            kwargs["user"] = user_id

        if agent_id:
            kwargs["agent_id"] = agent_id
            kwargs["agent"] = agent_id

        if not has_var_keyword:
            # 只传构造函数接受的参数，避免 TypeError 导致 key/身份丢失
            kwargs = {key: value for key, value in kwargs.items() if key in params}

        return kwargs

    async def _new_client(self, user_id: str, agent_id: str):
        if not self.url:
            raise RuntimeError("OPENVIKING_SERVER_URL is empty")

        import openviking as ov

        client_cls = getattr(ov, "AsyncHTTPClient", None)
        if client_cls is None:
            raise RuntimeError("openviking.AsyncHTTPClient is not available")

        resolved_key = self._resolve_api_key(user_id)
        user_token = self._resolve_user_token(user_id)
        debug_log(f"[client] user_id={user_id} key={resolved_key[:30]}... token={user_token[:30] if user_token else 'NONE'}...")
        try:
            client = client_cls(**self._client_kwargs(client_cls, user_id=user_id, agent_id=agent_id, api_key=resolved_key))
        except TypeError:
            client = client_cls(self.url)

        self._apply_headers(client, user_id=user_id, agent_id=agent_id, api_key=resolved_key, user_token=user_token)

        initialize = getattr(client, "initialize", None)
        if initialize is not None:
            await self._maybe_await(initialize())

        # initialize() creates _http; patch it too for root-key mode.
        self._apply_headers(client, user_id=user_id, agent_id=agent_id, api_key=resolved_key, user_token=user_token)
        return client

    def _apply_headers(self, client, user_id: str, agent_id: str, api_key: str = "", user_token: str = "") -> None:
        account = self._resolve_account(user_id)
        resolved_key = api_key or self.api_key
        for attr, value in (
            ("api_key", resolved_key),
            ("_api_key", resolved_key),
            ("account", account),
            ("account_id", account),
            ("_account", account),
            ("user_id", user_id),
            ("user", user_id),
            ("_user_id", user_id),
            ("agent_id", agent_id),
            ("agent", agent_id),
            ("_actor_peer_id", agent_id),
        ):
            if value and hasattr(client, attr):
                try:
                    setattr(client, attr, value)
                except Exception:
                    pass

        extra_headers = {}
        if resolved_key:
            extra_headers["X-API-Key"] = resolved_key
            extra_headers["Authorization"] = f"Bearer {resolved_key}"
            extra_headers["X-OpenViking-API-Key"] = resolved_key
        if account:
            extra_headers["X-OpenViking-Account"] = account
        if user_id:
            extra_headers["X-OpenViking-User"] = user_id
        if agent_id:
            extra_headers["X-OpenViking-Agent"] = agent_id

        for holder in (
            client,
            getattr(client, "_http", None),
            getattr(client, "client", None),
            getattr(client, "_client", None),
            getattr(client, "http_client", None),
            getattr(client, "_http_client", None),
        ):
            headers = getattr(holder, "headers", None) if holder is not None else None
            if headers is None:
                continue
            try:
                for key, value in extra_headers.items():
                    headers[key] = value
            except Exception:
                pass

    async def _close_client(self, client) -> None:
        for name in ("aclose", "close"):
            method = getattr(client, name, None)
            if method is None:
                continue
            try:
                await self._maybe_await(method())
                return
            except Exception:
                return

    async def ping(self, user_id: str = "system", agent_id: str = "system") -> bool:
        """探活：必须真的发出一次请求。

        早先这里在 SDK 没有 health/list_sessions 时直接 `return True`，
        等于没连也报"连上了"——服务日志出现过
        `OpenViking server backend connected: http://…svc.cluster.local:1933`，
        而那台机器根本解析不了集群内 DNS。现改为退回原始 HTTP /health，
        连不上就抛异常，由 __init__ 走显式降级日志。
        """
        client = await self._new_client(user_id=user_id, agent_id=agent_id)
        try:
            if hasattr(client, "health"):
                await self._maybe_await(client.health())
                return True
            if hasattr(client, "list_sessions"):
                await self._maybe_await(client.list_sessions())
                return True
        finally:
            await self._close_client(client)

        key = self.api_key or self.root_api_key

        def _probe() -> bool:
            self._http_request("GET", "/health", key)
            return True

        return await asyncio.to_thread(_probe)

    async def ensure_session(self, client, full_session_id: str) -> dict[str, Any]:
        """确保会话存在。

        新会话按 `config.memory_policy()` 建（默认：不生成 Working Memory、抽取类型收窄）；
        **存量会话不动**（OpenViking 的 policy 只在建会话时绑定，没有改接口）。
        """
        get_session = getattr(client, "get_session", None)
        if get_session is None:
            raise RuntimeError("OpenViking HTTP client has no get_session API")

        policy = config.memory_policy()
        if policy:
            existing = await self._get_session_quiet(client, full_session_id)
            if existing:
                return existing
            created = await self._create_session_with_policy(client, full_session_id, policy)
            if created is not None:
                return created

        try:
            result = await self._maybe_await(get_session(session_id=full_session_id, auto_create=True))
        except TypeError:
            result = await self._maybe_await(get_session(full_session_id, auto_create=True))

        debug_log(f"OpenViking get_session auto_create ok: {full_session_id}")
        return result or {}

    async def _get_session_quiet(self, client, full_session_id: str) -> dict[str, Any] | None:
        """查会话；不存在（404/异常）返回 None，不当成错误。"""
        get_session = getattr(client, "get_session", None)
        if get_session is None:
            return None
        try:
            result = await self._maybe_await(get_session(session_id=full_session_id))
        except TypeError:
            try:
                result = await self._maybe_await(get_session(full_session_id))
            except Exception as exc:  # noqa: BLE001
                debug_log(f"get_session 失败（按不存在处理）: {exc}")
                return None
        except Exception as exc:  # noqa: BLE001
            debug_log(f"get_session 失败（按不存在处理）: {exc}")
            return None
        return result if isinstance(result, dict) and result else None

    async def _create_session_with_policy(
        self, client, full_session_id: str, policy: dict
    ) -> dict[str, Any] | None:
        """按 memory_policy 建会话；SDK 不支持时返回 None，由调用方退回 auto_create。

        0.5.x 把 memory_policy 挪进了 CreateSessionOptions，0.4.x 是关键字参数 —— 两种都试。
        """
        create = getattr(client, "create_session", None)
        if create is None:
            debug_log("OpenViking client 没有 create_session，退回 auto_create（不带策略）")
            return None
        options = _create_session_options(policy)
        attempts = []
        if options is not None:
            attempts.append(("options", lambda: create(session_id=full_session_id, options=options)))
        attempts.append(("kwargs", lambda: create(session_id=full_session_id, memory_policy=policy)))
        attempts.append(("positional", lambda: create(full_session_id, memory_policy=policy)))
        created = None
        for style, call in attempts:
            try:
                created = await self._maybe_await(call())
                break
            except TypeError as exc:
                debug_log(f"create_session({style}) 不可用，换下一种: {exc}")
            except Exception as exc:  # noqa: BLE001
                debug_log(f"create_session({style}) 失败: {exc}")
                return None
        if created is None:
            return None
        debug_log(
            f"新建 OpenViking 会话 {full_session_id}，memory_policy="
            f"wm={policy.get('working_memory')} types={policy.get('memory_types')}"
        )
        return created if isinstance(created, dict) else {}

    async def _try_read_resident(self, read, uri: str) -> str:
        """读一个常驻文件；不存在/异常返回空串。"""
        try:
            content = await self._maybe_await(read(uri))
        except Exception as exc:  # noqa: BLE001
            debug_log(f"[resident] 读 {uri} 失败: {exc}")
            return ""
        return str(content or "").strip()

    async def _fetch_resident_memories(self, client, user_id: str, peer: str = "") -> list:
        """读常驻记忆（profile / identity / soul），带三级兼容查找。

        OpenViking 0.5.x 把记忆写在 `peers/<agent>/memories/`，而老数据在
        `user/<uid>/memories/`。这里**不改主路径**，只是读不到时逐级兜底：

          1. viking://user/<uid>/memories/<name>            （旧布局，优先）
          2. viking://user/<uid>/peers/<peer>/memories/<name>（当前 agent 自己的）
          （只认当前 peer：profile.md 的语义跟着 peer 走 —— main 的是用户画像，
            lilith 的是角色人设，跨 peer 兜底会把别的 agent 的人设当画像注入）
        """
        allowed = getattr(config, "RESIDENT_PROFILE_AGENTS", None)
        if allowed and peer and peer not in allowed:
            debug_log(f"[resident] agent={peer} 不在画像注入名单 {sorted(allowed)}，跳过")
            return []

        read = getattr(client, "read", None) or getattr(client, "read_raw", None)
        if read is None:
            debug_log("client 没有 read API，跳过常驻记忆")
            return []

        items: list = []
        for name, memory_type in config.RESIDENT_MEMORY_FILES:
            text = ""
            used = ""

            # 1) 旧位置（用户根）
            uri = f"viking://user/{user_id}/memories/{name}"
            text = await self._try_read_resident(read, uri)
            if text:
                used = uri

            # 2) 当前 peer
            if not text and peer:
                uri = f"viking://user/{user_id}/peers/{peer}/memories/{name}"
                text = await self._try_read_resident(read, uri)
                if text:
                    used = uri

            if not text:
                glob = getattr(client, "glob", None)
                if glob is not None:
                    try:
                        result = await self._maybe_await(glob(
                            pattern=f"**/memories/{name}",
                            uri=f"viking://user/{user_id}/peers",
                        ))
                        matches = result.get("matches") if isinstance(result, dict) else result
                        for match in list(matches or [])[:5]:
                            candidate = match if isinstance(match, str) else str(match)
                            text = await self._try_read_resident(read, candidate)
                            if text:
                                used = candidate
                                break
                    except Exception as exc:  # noqa: BLE001
                        debug_log(f"[resident] glob 兜底失败: {exc}")

            if not text:
                debug_log(f"[resident] {name} 三级都没读到（user={user_id} peer={peer}）")
                continue

            items.append(assembly.MemoryItem(
                content=text,
                score=0.0,
                memory_type=memory_type,
                source="resident",
                uri=used,
                level="content",
            ))
            debug_log(f"[resident] {name} 命中 {len(text)} 字 <- {used}")
        return items

    async def _call_find(self, find_method, *, query: str, target_uri: str, limit: int, threshold: float):
        """find 调用：0.5.x 用 FindOptions，0.4.x 用 score_threshold 关键字，最后退回无阈值。"""
        options = _find_options(threshold)
        if options is not None:
            try:
                return await self._maybe_await(
                    find_method(query=query, target_uri=target_uri, limit=limit, options=options)
                )
            except TypeError as exc:
                debug_log(f"find(options) 不可用: {exc}")
        if threshold and threshold > 0:
            try:
                return await self._maybe_await(
                    find_method(query=query, target_uri=target_uri, limit=limit, score_threshold=threshold)
                )
            except TypeError as exc:
                debug_log(f"find(score_threshold) 不可用: {exc}")
        return await self._maybe_await(find_method(query=query, target_uri=target_uri, limit=limit))

    async def _call_search(self, search_method, *, query: str, session_id: str, limit: int, threshold: float):
        """search 调用：与 _call_find 同样的三级降级。"""
        options = _search_options(threshold)
        if options is not None:
            try:
                return await self._maybe_await(
                    search_method(query=query, session_id=session_id, limit=limit, options=options)
                )
            except TypeError as exc:
                debug_log(f"search(options) 不可用: {exc}")
        if threshold and threshold > 0:
            try:
                return await self._maybe_await(
                    search_method(query=query, session_id=session_id, limit=limit, score_threshold=threshold)
                )
            except TypeError as exc:
                debug_log(f"search(score_threshold) 不可用: {exc}")
        return await self._maybe_await(search_method(query=query, session_id=session_id, limit=limit))

    async def _commit_with_options(self, commit_session, *, session_id: str, keep_recent_count: int) -> None:
        """commit 调用，逐级降级（各版本签名不同）：

        - 0.5.x（pip 客户端）：`keep_recent_count` 是 keyword-only，WM 开关是直接 kwarg
          `enable_working_memory` —— 顺手关掉 WM，**老会话也能止血**；
        - 0.4.x：只有 `keep_recent_count`；
        - 更老：只有 `session_id`。
        """
        attempts = (
            lambda: commit_session(
                session_id=session_id,
                keep_recent_count=keep_recent_count,
                enable_working_memory=config.OPENVIKING_WM_ENABLED,
            ),
            lambda: commit_session(session_id=session_id, keep_recent_count=keep_recent_count),
            lambda: commit_session(session_id=session_id),
        )
        for index, call in enumerate(attempts):
            try:
                await self._maybe_await(call())
                return
            except TypeError as exc:
                debug_log(f"commit_session 第 {index + 1} 种写法不可用: {exc}")
                continue
            except Exception as exc:  # noqa: BLE001
                debug_log(f"commit_session 第 {index + 1} 种写法失败: {exc}")
                raise

    def _clean_content(self, content: str) -> str:
        return clean_text(re.sub(r"</?think>", "", str(content or "")).strip())

    def _extract_parts_text(self, item: Any) -> str:
        if item is None:
            return ""
        if isinstance(item, str):
            return item
        if isinstance(item, dict):
            if "text" in item:
                return str(item.get("text") or "")
            if "content" in item:
                return str(item.get("content") or "")
            if "parts" in item and item.get("parts"):
                return self._extract_parts_text(item["parts"][0])
            return ""
        if hasattr(item, "text"):
            return str(getattr(item, "text") or "")
        if hasattr(item, "content"):
            return str(getattr(item, "content") or "")
        if hasattr(item, "parts") and getattr(item, "parts"):
            return self._extract_parts_text(getattr(item, "parts")[0])
        return ""

    def _message_to_role_content(self, msg: Any) -> tuple[str, str]:
        if isinstance(msg, dict):
            role = str(msg.get("role", ""))
            if msg.get("parts"):
                content = self._extract_parts_text(msg["parts"][0])
            else:
                content = str(msg.get("content") or msg.get("text") or "")
        else:
            role = str(getattr(msg, "role", ""))
            if getattr(msg, "parts", None):
                content = self._extract_parts_text(getattr(msg, "parts")[0])
            else:
                content = str(getattr(msg, "content", "") or getattr(msg, "text", ""))
        return role, self._clean_content(content)

    def _hit_to_content(self, hit: dict[str, Any]) -> str:
        for key in ("abstract", "overview", "content", "text"):
            value = str(hit.get(key) or "").strip()
            if value:
                return value
        return ""

    @staticmethod
    def _message_created_at(msg: Any) -> str:
        """取消息写入时间（ISO8601 字符串）。老数据可能没有，返回空串。"""
        if not isinstance(msg, dict):
            return str(getattr(msg, "created_at", "") or "")
        for key in ("created_at", "createdAt", "created", "ts", "timestamp"):
            value = msg.get(key)
            if value:
                return str(value)
        return ""

    def _messages_from_context(
        self,
        ctx: dict[str, Any],
        max_messages: int,
    ) -> tuple[str, list[dict[str, Any]], list[dict[str, str]]]:
        session_summary = ""
        memories: list[dict[str, Any]] = []
        messages: list[dict[str, str]] = []

        latest_summary = str(
            ctx.get("latest_archive_overview", "") or ctx.get("session_summary", "") or ""
        ).strip()
        if latest_summary:
            session_summary = latest_summary

        for arc in ctx.get("pre_archive_abstracts", []) or ctx.get("memories", []) or []:
            if not isinstance(arc, dict):
                continue
            content = str(arc.get("abstract", "") or arc.get("content", "") or "").strip()
            if content:
                memories.append({
                    "memory_id": arc.get("id", "") or arc.get("memory_id", ""),
                    "content": content,
                    "score": float(arc.get("score", 0.0) or 0.0),
                    "token_count": int(arc.get("token_count", 0) or 0),
                })

        candidates = []
        for key in ("current_messages", "messages", "recent_messages"):
            vals = ctx.get(key)
            if vals:
                candidates = list(vals)
                break

        if max_messages and len(candidates) > max_messages * 2:
            candidates = candidates[-max_messages * 2:]

        for msg in candidates:
            try:
                role, content = self._message_to_role_content(msg)
                if content and "智能体返回：" not in content:
                    messages.append({
                        "role": role,
                        "content": content,
                        "created_at": self._message_created_at(msg),
                    })
            except Exception:
                continue

        return session_summary, memories, messages

    async def search_context(
        self,
        user_id: str,
        agent_id: str,
        full_session_id: str,
        query: str,
        max_messages: int,
        max_tokens: int,
        commit_limit: int,
        top_k: int = 8,
    ) -> dict[str, Any]:
        client = await self._new_client(user_id=user_id, agent_id=agent_id)
        try:
            await self.ensure_session(client, full_session_id)

            get_session_context = getattr(client, "get_session_context", None)
            if get_session_context is None:
                raise RuntimeError("OpenViking HTTP client has no get_session_context API")

            try:
                ctx = await self._maybe_await(get_session_context(
                    session_id=full_session_id,
                    token_budget=max_tokens or config.DEFAULT_TOKEN_BUDGET,
                ))
            except TypeError:
                ctx = await self._maybe_await(get_session_context(
                    full_session_id,
                    token_budget=max_tokens or config.DEFAULT_TOKEN_BUDGET,
                ))

            session_summary, archive_memories, messages = self._messages_from_context(
                ctx or {},
                max_messages or config.DEFAULT_MAX_MESSAGES,
            )

            # 先起召回任务（读 jsonl + embedding），让它与下面的 find/search 并发跑；
            # find/search 的兜底路径会调一次大模型做意图分析（1-2s），正好盖住 embedding 耗时。
            recall_task = None
            if query and config.SESSION_RECALL_ENABLED:
                try:
                    recall_task = asyncio.create_task(session_recall.recall(
                        client,
                        user_id=user_id,
                        full_session_id=full_session_id,
                        window_messages=list(messages),
                        query=query,
                        top_k=config.SESSION_RECALL_TOP_K,
                        min_score=config.SESSION_RECALL_MIN_SCORE,
                        max_messages=config.SESSION_RECALL_MAX_MESSAGES,
                        maybe_await=self._maybe_await,
                    ))
                except Exception as exc:
                    debug_log(f"session recall task failed to start (non-fatal): {exc}")

            # Semantic search for query-relevant memories：
            # 主路径 find（纯向量，无 LLM，target_uri 限定本会话）；session 内无结果时
            # 才用 search 做全库兜底（内部 IntentAnalyzer 会调一次大模型做意图分析，低频）
            # 命中只收集成 MemoryItem，挑选/排序/裁剪统一交给 memory_assembly。
            hit_items: list[assembly.MemoryItem] = []
            if query and top_k > 0:
                try:
                    session_threshold = config.CONTEXT_SIMILARITY_THRESHOLD
                    global_threshold = config.GLOBAL_SIMILARITY_THRESHOLD
                    hits: list[dict[str, Any]] = []
                    find_method = getattr(client, "find", None)
                    # 1) 纯向量 find，覆盖三个目标（以前只查 session → peer 记忆永远看不到）：
                    #    session：本会话上下文
                    #    用户根：user 级 memories（含 experiences/profile 等）
                    #    peer 目录：peers/<peer>/memories（preferences/entities/events…）
                    #    写记忆时 OPENVIKING_PEER_ID_MODE=agent → 新记忆都落在 peer 下。
                    find_targets: list[str] = [
                        f"viking://user/{user_id}/sessions/{full_session_id}",
                        f"viking://user/{user_id}",
                    ]
                    peer_id = peer_id_for_agent(agent_id, config.OPENVIKING_PEER_ID_MODE)
                    if peer_id and config.OPENVIKING_PEER_ENABLED:
                        find_targets.append(
                            f"viking://user/{user_id}/peers/{peer_id}/memories"
                        )
                    seen_hit_keys: set[str] = set()
                    if find_method is not None:
                        for target_uri in find_targets:
                            try:
                                find_result = await self._call_find(
                                    find_method,
                                    query=query,
                                    target_uri=target_uri,
                                    limit=top_k,
                                    threshold=session_threshold,
                                )
                            except Exception as exc:  # noqa: BLE001
                                debug_log(
                                    f"find 失败（{target_uri}）: {exc}"
                                )
                                continue
                            if not isinstance(find_result, dict):
                                continue
                            for hit in find_result.get("memories", []) or []:
                                if not isinstance(hit, dict):
                                    continue
                                key = str(hit.get("uri") or hit.get("id") or "")
                                if key and key in seen_hit_keys:
                                    continue
                                if key:
                                    seen_hit_keys.add(key)
                                hits.append(hit)

                    # 2) 三处都无结果 → 全库 search 兜底（带 session 上下文的意图分析，
                    #    检索全库，严格阈值；低频触发。依赖大模型+embedding，可能失败）
                    if not hits:
                        search_method = getattr(client, "search", None)
                        if search_method is not None:
                            search_result = await self._call_search(
                                search_method,
                                query=query,
                                session_id=full_session_id,
                                limit=top_k,
                                threshold=global_threshold,
                            )
                            if isinstance(search_result, dict):
                                hits = list(search_result.get("memories", []) or [])

                    # 3) 本地防御性再过滤（覆盖未传阈值成功的降级路径）
                    for hit in hits:
                        if not isinstance(hit, dict):
                            continue
                        score = float(hit.get("score", 0.0) or 0.0)
                        if session_threshold > 0 and score < session_threshold:
                            continue
                        item = assembly.from_hit(hit, source="session")
                        if item is not None:
                            hit_items.append(item)
                except Exception as exc:
                    debug_log(f"semantic search failed (non-fatal): {exc}")

            # 4) 未 commit 会话内容的向量召回：补上"窗口外、还没进长期记忆"的盲区
            #    （messages.jsonl 不被 OpenViking 建索引，所以在本地用 embedding 算余弦）
            if recall_task is not None:
                try:
                    for hit in await _await_session_recall(recall_task):
                        item = assembly.from_hit(hit, source="recall") if isinstance(hit, dict) else None
                        if item is not None:
                            hit_items.append(item)
                except Exception as exc:
                    debug_log(f"session recall failed (non-fatal): {exc}")

            # 归档摘要也算候选（来源 archive，优先级最高）
            # 常驻记忆（profile/identity/soul）**直接按 URI 读**：
            # 它们是"设定级"信息，不能靠向量排序碰运气——session 作用域的 find 根本扫不到
            # （profile.md 在 user 根目录），全库 search 又只在 session 无命中时才跑。
            resident_items = await self._fetch_resident_memories(client, user_id, agent_id)
            candidates = (
                assembly.from_hits(archive_memories, source="archive")
                + resident_items
                + hit_items
            )

            # 兜底：全部被裁掉时保底输出最近一条消息（score=-1 标记，不参与排序）
            fallback = None
            if messages:
                fallback = assembly.MemoryItem(
                    content=str(messages[-1].get("content", "") or ""),
                    score=-1.0,
                    source="window",
                )

            assembled = assembly.assemble(
                candidates,
                max_items=config.MAX_MEMORY_HITS,
                max_chars=config.MEMORY_ASSEMBLY_MAX_CHARS,
                max_item_chars=config.MEMORY_ITEM_MAX_CHARS,
                drop_dead_statuses=config.MEMORY_DROP_DEAD_STATUSES,
                per_type_limit=config.memory_per_type_limits(),
                fallback=fallback,
            )
            if assembled.dropped:
                debug_log(
                    f"[assembly] selected={len(assembled.selected)} by_type={assembled.by_type} "
                    f"dropped={assembled.drop_reasons}"
                )

            return {
                "session_summary": session_summary,
                "memories": assembled.payloads(),
                "recent_messages": messages,
                "error": "",
            }
        finally:
            await self._close_client(client)

    def _extract_message_count(self, session_info: Any) -> int:
        if not isinstance(session_info, dict):
            return 0
        for candidate in (
            session_info,
            session_info.get("meta") or {},
            session_info.get("metadata") or {},
            session_info.get("session") or {},
            session_info.get("result") or {},
        ):
            if not isinstance(candidate, dict):
                continue
            for key in ("message_count", "total_message_count", "messages_count"):
                try:
                    value = int(candidate.get(key, 0) or 0)
                except Exception:
                    value = 0
                if value:
                    return value
            messages = candidate.get("messages")
            if isinstance(messages, list):
                return len(messages)
        return 0

    async def _add_message_compat(
        self,
        add_message,
        session_id: str,
        role: str,
        content: str,
        role_id: str = "",
        peer_id: str = "",
    ) -> None:
        """
        Compatibility wrapper for OpenViking HTTP client versions where
        add_message() may not accept role_id / peer_id.

        peer_id：对话对端。记忆空间是用户级时，对端就是"当时在跟哪个 agent/角色说话"，
        所以这里取 agent_id（比不传更准：不传的消息不参与 peers/* 抽取）。
        """
        try:
            params = inspect.signature(add_message).parameters
        except Exception:
            params = {}

        kwargs = {
            "session_id": session_id,
            "role": role,
            "content": content,
        }
        optional: dict[str, str] = {}
        if role_id and (not params or "role_id" in params):
            optional["role_id"] = role_id
        if peer_id and (not params or "peer_id" in params):
            optional["peer_id"] = peer_id

        if optional:
            try:
                await self._maybe_await(add_message(**{**kwargs, **optional}))
                return
            except TypeError:
                pass

        await self._maybe_await(add_message(**kwargs))

    async def append_turn(
        self,
        user_id: str,
        agent_id: str,
        raw_session_id: str,
        full_session_id: str,
        user_message: str,
        assistant_message: str,
        tool_summaries: list[str],
        commit_limit: int,
        max_messages: int = 0,
        metadata: dict[str, str] | None = None,
        notes: list[str] | None = None,
    ) -> tuple[bool, str]:
        client = await self._new_client(user_id=user_id, agent_id=agent_id)
        try:
            await self.ensure_session(client, full_session_id)

            add_message = getattr(client, "add_message", None)
            if add_message is None:
                raise RuntimeError("OpenViking HTTP client has no add_message API")

            # 对话对端：用户级记忆空间下就是"当时在跟哪个 agent/角色说话"。
            # 不传 peer_id 的消息不参与 peers/* 抽取（OpenViking 只从带 peer_id 的消息取），
            # 所以这里显式带上 agent_id，提高 peers 记忆的覆盖率与相关性。
            peer_id = peer_id_for_agent(agent_id)

            # ── 群聊转场去重 + 说话人前缀（存储层新逻辑）──
            # 1) 读本 session 最后一条 assistant：本轮 user 若包含其内容（子串），
            #    判定为 agent→agent 转发（外部调度把上轮角色回复原样作为本轮输入），
            #    user 段跳过不重复存储（内容已在共享历史里）
            # 2) assistant 段存储时拼 `<agent_id>: ` 前缀，历史自包含说话人，
            #    前端/上下文读取即可显示"谁说的"
            last_assistant = ""
            try:
                get_ctx = getattr(client, "get_session_context", None)
                if get_ctx is not None:
                    ctx = await self._maybe_await(get_ctx(
                        session_id=full_session_id,
                        token_budget=4000,
                    ))
                    for key in ("messages", "current_messages"):
                        msgs = (ctx or {}).get(key) or []
                        for m in reversed(msgs):
                            role, content = self._message_to_role_content(m)
                            if role == "assistant" and str(content).strip():
                                last_assistant = str(content)
                                break
                        if last_assistant:
                            break
            except Exception:
                last_assistant = ""

            def _strip_tag(text: str) -> str:
                # 去掉开头的 <xxx>: 或 <xxx> 前缀（如 <lilith>: 或 <web_h268>）
                # 注意：这里比 AUTHOR_PREFIX_RE 宽松（冒号可选、名字不限长），因为它只服务
                # 下面的「转场输入」子串比对；**归属判定请用 format_assistant_content**，
                # 不要把两者统一，宽口径会把 <web_h268> 这种纯标签也当成说话人。
                m = re.match(r"^\s*<[^>]*>:?\s*", str(text or ""))
                return str(text)[m.end():] if m else str(text)

            norm_last = _strip_tag(last_assistant)
            norm_user = _strip_tag(user_message)
            is_forward = bool(norm_last) and norm_last in norm_user

            if not str(user_message or "").strip():
                pass
            elif is_forward:
                debug_log(f"[grp-forward] {full_session_id} 检测到转场输入（上轮 assistant 子串），跳过 user 段")
            else:
                # user 消息直接原样存储（<真实发言者>: 前缀已由 VikingStore 门面拼好，
                # 群共享时 user_id 是群账号，但内容前缀保留真实发言者，QQ 群多人可区分）
                await self._add_message_compat(
                    add_message,
                    session_id=full_session_id,
                    role="user",
                    content=user_message,
                    role_id=user_id,
                    peer_id=peer_id,
                )

            # 单条记录（如智能体间对话记录）：原样写入，位置在 user 之后、最终回复之前
            for note in notes or []:
                if str(note or "").strip():
                    await self._add_message_compat(
                        add_message,
                        session_id=full_session_id,
                        role="assistant",
                        content=str(note),
                        role_id=agent_id or "main",
                        peer_id=peer_id,
                    )

            # assistant 段归属：**以文本内容为准**（见 text_utils.format_assistant_content）
            # - 正文首部已带 `<名字>:`（调用方在群聊 / 多 agent 扇出时写入的真实发言者）
            #   → 原样存储，不再补前缀
            # - 否则补 `<agent_id>: `（私聊等场景的旧行为，与改造前一致）
            # role_id 始终记真实产出者 agent_id，与正文前缀解耦。
            if str(assistant_message or "").strip():
                await self._add_message_compat(
                    add_message,
                    session_id=full_session_id,
                    role="assistant",
                    content=format_assistant_content(
                        assistant_message,
                        agent_id,
                        authoritative_prefix=_truthy(
                            (metadata or {}).get(AUTHOR_IN_CONTENT_KEY)
                        ),
                    ),
                    role_id=agent_id or "main",
                    peer_id=peer_id,
                )


            for summary in tool_summaries or []:
                if summary:
                    await self._add_message_compat(
                        add_message,
                        session_id=full_session_id,
                        role="assistant",
                        content=f"工具摘要：{summary}",
                        role_id=agent_id or "main",
                        peer_id=peer_id,
                    )

            if commit_limit:
                try:
                    session_info = await self.ensure_session(client, full_session_id)
                    message_count = self._extract_message_count(session_info)
                    # commit 时保留最近 max_messages 条（与 search_context 读取窗口对齐，
                    # 默认取 DEFAULT_MAX_MESSAGES），只归档更早的消息：
                    # 判定只看“可归档条数”（总条数 - 保留条数），保证保留的最近消息
                    # 不会被凑数提前 commit，commit 本身也 keep_recent_count 兜底不吞。
                    keep = int(max_messages or 0) or config.DEFAULT_MAX_MESSAGES
                    if message_count - keep > commit_limit:
                        commit_session = getattr(client, "commit_session", None)
                        if commit_session is not None:
                            debug_log(
                                f"[session-commit] {full_session_id} 提交 {message_count - keep} 条记录"
                                f"（保留最近 {keep} 条）"
                            )
                            await self._commit_with_options(
                                commit_session,
                                session_id=full_session_id,
                                keep_recent_count=keep,
                            )
                except Exception as exc:
                    debug_log(f"commit check failed: {exc}")

            debug_log(f"server append_turn user={user_id} session={full_session_id}")
            return True, ""
        except Exception as exc:
            return False, str(exc)
        finally:
            await self._close_client(client)


    # ── Skill methods ──────────────────────────────────────────────

    async def add_skill_document(
        self, skill_name: str, version: str, content: str, source_path: str
    ) -> tuple[bool, str, str]:
        client = await self._new_client(user_id="system", agent_id="skills")
        try:
            add_skill = getattr(client, "add_skill", None)
            if add_skill is None:
                raise RuntimeError("OpenViking HTTP client has no add_skill API")
            result = await self._maybe_await(add_skill(source_path or content, wait=True))
            uri = result.get("uri", "") if isinstance(result, dict) else ""
            return True, uri, ""
        except Exception as exc:
            return False, "", str(exc)
        finally:
            await self._close_client(client)

    async def list_skill_docs(self) -> tuple[list[str], str]:
        client = await self._new_client(user_id="system", agent_id="skills")
        try:
            list_skills = getattr(client, "list_skills", None)
            if list_skills is None:
                raise RuntimeError("OpenViking HTTP client has no list_skills API")
            result = await self._maybe_await(list_skills())
            skills = result.get("skills", []) if isinstance(result, dict) else []
            names = []
            for s in skills:
                if isinstance(s, dict):
                    names.append(s.get("name", s.get("skill_name", "")))
                elif isinstance(s, str):
                    names.append(s)
            return names, ""
        except Exception as exc:
            return [], str(exc)
        finally:
            await self._close_client(client)

    async def read_skill_doc(self, skill_name: str, doc_type: str) -> tuple[bool, str, str]:
        client = await self._new_client(user_id="system", agent_id="skills")
        try:
            get_skill = getattr(client, "get_skill", None)
            if get_skill is None:
                raise RuntimeError("OpenViking HTTP client has no get_skill API")
            skill = await self._maybe_await(get_skill(skill_name, include_content=True, include_files=True))
            if not isinstance(skill, dict):
                return False, "", f"unexpected skill response type: {type(skill)}"
            if doc_type == "abstract":
                content = skill.get("abstract", "") or ""
            elif doc_type == "overview":
                content = skill.get("overview", "") or ""
            elif doc_type == "manual":
                files = skill.get("files", [])
                if isinstance(files, list):
                    for f in files:
                        if isinstance(f, dict) and f.get("name", "").upper() == "SKILL.MD":
                            content = f.get("content", "") or ""
                            break
                    else:
                        content = skill.get("content", "") or ""
                else:
                    content = skill.get("content", "") or ""
            else:
                content = skill.get("content", "") or ""
            return True, content, ""
        except Exception as exc:
            return False, "", str(exc)
        finally:
            await self._close_client(client)

    async def find_viking(
        self,
        user_id: str,
        agent_id: str,
        full_session_id: str,
        query: str,
        scope: str = "session",
        top_k: int = 8,
    ) -> dict[str, Any]:
        """主动检索已 commit 的语料（memory/resource/skill）。

        与 search_context 的区别：不组装会话上下文、不做 session recall —— 只跑一次
        `client.find()`，让它能被工具直接调用。
        """
        query = (query or "").strip()
        if not query:
            return {"hits": [], "target_uri": "", "error": "query 不能为空"}

        scope = (scope or "session").strip().lower()
        if scope in {"user", "all", "global"}:
            target_uri = f"viking://user/{user_id}"
        else:
            scope = "session"
            target_uri = f"viking://user/{user_id}/sessions/{full_session_id}"

        client = await self._new_client(user_id=user_id, agent_id=agent_id)
        try:
            find_method = getattr(client, "find", None)
            if find_method is None:
                return {"hits": [], "target_uri": target_uri, "error": "client has no find API"}
            threshold = (
                config.GLOBAL_SIMILARITY_THRESHOLD
                if scope != "session"
                else config.CONTEXT_SIMILARITY_THRESHOLD
            )
            result = await self._call_find(
                find_method,
                query=query,
                target_uri=target_uri,
                limit=max(int(top_k or 8), 1),
                threshold=threshold,
            )

            raw_hits = list((result or {}).get("memories", []) or []) if isinstance(result, dict) else []
            hits: list[dict[str, Any]] = []
            for hit in raw_hits:
                if not isinstance(hit, dict):
                    continue
                content = self._hit_to_content(hit)
                if not content:
                    continue
                hits.append({
                    "memory_id": str(hit.get("id") or hit.get("memory_id") or hit.get("uri") or ""),
                    "content": content,
                    "score": float(hit.get("score", 0.0) or 0.0),
                    "token_count": int(hit.get("token_count", 0) or 0),
                })
            return {"hits": hits, "target_uri": target_uri, "error": ""}
        except Exception as exc:  # noqa: BLE001
            return {"hits": [], "target_uri": target_uri, "error": str(exc)}
        finally:
            await self._close_client(client)

    async def search_skill_docs(
        self, query: str, skill_names: list[str], top_k: int, max_tokens: int
    ) -> tuple[list[dict], str]:
        client = await self._new_client(user_id="system", agent_id="skills")
        try:
            find_skills = getattr(client, "find_skills", None)
            if find_skills is None:
                raise RuntimeError("OpenViking HTTP client has no find_skills API")
            result = await self._maybe_await(find_skills(query, limit=top_k))
            hits_raw = result.get("hits", []) if isinstance(result, dict) else []
            hits = []
            for h in hits_raw:
                if isinstance(h, dict):
                    hits.append({
                        "skill_name": h.get("skill_name", h.get("name", "")),
                        "doc_id": h.get("doc_id", h.get("uri", "")),
                        "chunk_id": h.get("chunk_id", ""),
                        "version": h.get("version", ""),
                        "title": h.get("title", ""),
                        "content": h.get("content", h.get("text", "")),
                        "token_count": int(h.get("token_count", 0) or 0),
                        "score": float(h.get("score", 0.0) or 0.0),
                    })
            return hits, ""
        except Exception as exc:
            return [], str(exc)
        finally:
            await self._close_client(client)

async def _await_session_recall(task) -> list[dict[str, Any]]:
    """等召回结果；超时只放弃本次命中 —— 任务继续在后台跑，把向量缓存热起来。"""
    timeout = config.SESSION_RECALL_TOTAL_TIMEOUT_SECONDS
    done, _pending = await asyncio.wait({task}, timeout=timeout)
    if not done:
        _BACKGROUND_TASKS.add(task)
        task.add_done_callback(_BACKGROUND_TASKS.discard)
        debug_log(f"session recall: 超过 {timeout:g}s 未完成，本轮跳过（后台继续预热）")
        return []
    try:
        return list(task.result() or [])
    except Exception as exc:
        debug_log(f"session recall failed (non-fatal): {exc}")
        return []

class VikingStore:
    def __init__(self):
        self.mode = "mock" if config.MOCK_VIKING else config.OPENVIKING_BACKEND
        self.file_fallback = bool(config.OPENVIKING_FILE_FALLBACK)
        self.server = None

        config.VIKING_DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.file_context_path = config.VIKING_DATA_DIR / "file_context_store.json"

        if self.mode == "mock":
            log("OpenViking mock mode enabled")
            return

        if self.mode == "file":
            log(f"OpenViking file context mode enabled: {self.file_context_path}")
            return

        if self.mode == "server":
            self.server = OpenVikingServerBackend(
                config.OPENVIKING_SERVER_URL,
                config.OPENVIKING_API_KEY,
                config.OPENVIKING_ACCOUNT,
                config.OPENVIKING_ACCOUNT_MODE,
                config.OPENVIKING_ROOT_API_KEY,
            )
            try:
                _run_coro_sync(self.server.ping(user_id="system", agent_id="system"))
                log(f"OpenViking server backend connected: {config.OPENVIKING_SERVER_URL}")
            except Exception as exc:
                log(f"OpenViking server init failed: {exc}")
                if self.file_fallback:
                    self.mode = "file"
                    log(f"fallback to file context mode: {self.file_context_path}")
                else:
                    self.mode = "mock"
                    log(
                    "!!! 退化为 mock 模式：记忆不会写入、也不会检索 !!! "
                    "（检查 OPENVIKING_SERVER_URL / api_key，或设置 OPENVIKING_FILE_FALLBACK=true 走文件")
            return

        log(f"Unknown OPENVIKING_BACKEND={self.mode}, fallback to file context")
        self.mode = "file"

    def full_session_id(self, agent_id: str, session_id: str) -> str:
        # 群聊共享：session_id 以 grp_（多角色群聊）或 qq_g_（QQ 群）开头 →
        # 所有 agent 共用同一历史（不拼 agent 前缀），群内多 agent 内容共享。
        s = str(session_id)
        if s.startswith("grp_") or s.startswith("qq_g_"):
            return s
        return f"{agent_id}_{session_id}"

    def _storage_user_id(self, user_id: str, session_id: str) -> str:
        """存储层 user 映射：群共享 session（grp_/qq_g_）统一挂到"群账号"名下，
        否则 openviking 的 session URI（viking://user/{user}/sessions/{sid}）按 user 隔离，
        同群不同成员的消息会各自成独立 session（同名但事实上隔离）。
        群账号 = session_id 本身（如 qq_g_1065434062），所有群成员消息读写同一处。"""
        s = str(session_id)
        if s.startswith("grp_") or s.startswith("qq_g_"):
            return s
        return str(user_id or "default")

    def _mock_context(self) -> dict[str, Any]:
        return {
            "session_summary": "",
            "memories": [],
            "recent_messages": [
                {"role": "system", "content": "MOCK_VIKING=true：当前未连接真实 OpenViking，上下文为空。"}
            ],
            "error": "",
        }

    def find_viking_sync(
        self,
        user_id: str,
        agent_id: str,
        session_id: str,
        query: str,
        scope: str = "session",
        top_k: int = 8,
    ) -> dict[str, Any]:
        """主动检索已 commit 语料（按 mode 分派，与 search_context 一致）。"""
        if self.mode == "mock":
            return {"hits": [], "target_uri": "", "error": ""}
        if self.mode != "server" or self.server is None:
            return {"hits": [], "target_uri": "", "error": f"openviking 后端未连接（mode={self.mode}）"}
        try:
            # 群共享：user 映射为群账号；agent 缺省 main
            return _run_coro_sync(self.server.find_viking(
                user_id=self._storage_user_id(user_id, session_id),
                agent_id=agent_id or "main",
                full_session_id=self.full_session_id(agent_id or "main", session_id),
                query=query,
                scope=scope,
                top_k=top_k,
            ))
        except Exception as exc:  # noqa: BLE001
            debug_log(f"server find_viking failed: {exc}")
            return {"hits": [], "target_uri": "", "error": str(exc)}

    def search_context(
        self,
        user_id: str,
        session_id: str,
        agent_id: str,
        query: str,
        max_messages: int,
        max_tokens: int,
        commit_limit: int,
        top_k: int = 8,
    ) -> dict[str, Any]:
        full_id = self.full_session_id(agent_id, session_id)

        if self.mode == "mock":
            return self._mock_context()

        if self.mode == "server":
            try:
                # 群共享：存储 user 映射为群账号（统一历史），发言者身份在消息内容前缀体现
                return _run_coro_sync(self.server.search_context(
                    user_id=self._storage_user_id(user_id, session_id),
                    agent_id=agent_id or "main",
                    full_session_id=full_id,
                    query=query,
                    max_messages=max_messages,
                    max_tokens=max_tokens,
                    commit_limit=commit_limit,
                    top_k=top_k,
                ))
            except Exception as exc:
                debug_log(f"server search_context failed: {exc}")
                if not self.file_fallback:
                    return {"session_summary": "", "memories": [], "recent_messages": [], "error": str(exc)}

        return {"session_summary": "", "memories": [], "recent_messages": [], "error": ""}

    def append_turn(
        self,
        user_id: str,
        session_id: str,
        agent_id: str,
        task_id: str,
        user_message: str,
        assistant_message: str,
        tool_summaries: list[str],
        commit_limit: int,
        max_messages: int = 0,
        metadata: dict[str, str] | None = None,
        notes: list[str] | None = None,
    ) -> tuple[bool, str]:
        full_id = self.full_session_id(agent_id, session_id)

        if self.mode == "mock":
            debug_log(f"mock append_turn user={user_id} session={full_id} task={task_id}")
            return True, ""

        if self.mode == "server":
            # 群共享：存储 user 映射为群账号（session_id 作为 openviking 的 user，统一历史）；
            # 发言者前缀 <真实user_id>: 由本门面拼进 user_message（不走额外字段）
            ok, error = _run_coro_sync(self.server.append_turn(
                user_id=self._storage_user_id(user_id, session_id),
                agent_id=agent_id or "main",
                raw_session_id=session_id,
                full_session_id=full_id,
                user_message=(
                    f"<{str((metadata or {}).get('user_speaker_id') or user_id).strip() or user_id}>: {user_message}"
                    if str(user_message or "").strip()
                    else ""
                ),
                assistant_message=assistant_message,
                tool_summaries=tool_summaries,
                commit_limit=commit_limit,
                max_messages=max_messages,
                metadata=metadata,
                notes=notes or [],
            ))
            if not ok:
                debug_log(f"server append_turn failed: {error}")
            return ok, error

        return False, "file backend disabled"

    def add_skill_document(self, skill_name: str, version: str, content: str, source_path: str) -> tuple[bool, str, str]:
        if self.mode == "mock":
            return True, "", ""
        if self.mode == "server":
            return _run_coro_sync(self.server.add_skill_document(
                skill_name=skill_name, version=version, content=content, source_path=source_path
            ))
        return False, "", "file backend disabled"

    def list_skill_docs(self, simple: bool = True) -> tuple[list[str], str]:
        if self.mode == "mock":
            return [], ""
        if self.mode == "server":
            return _run_coro_sync(self.server.list_skill_docs())
        return [], ""

    def read_skill_doc(self, skill_name: str, doc_type: str) -> tuple[bool, str, str]:
        if self.mode == "mock":
            return True, "", ""
        if self.mode == "server":
            return _run_coro_sync(self.server.read_skill_doc(
                skill_name=skill_name, doc_type=doc_type
            ))
        return False, "", "file backend disabled"

    def search_skill_docs(self, query: str, skill_names: list[str], top_k: int, max_tokens: int) -> tuple[list[dict[str, Any]], str]:
        if self.mode == "mock":
            return [], ""
        if self.mode == "server":
            return _run_coro_sync(self.server.search_skill_docs(
                query=query, skill_names=skill_names, top_k=top_k, max_tokens=max_tokens
            ))
        return [], ""

    def search_world_info(
        self,
        user_id: str,
        agent_id: str,
        query: str,
        recent_messages: list[str],
        max_tokens: int = 0,
        max_entries: int = 0,
    ) -> dict:
        """世界书检索：纯本地文件 + 关键词匹配，与后端模式无关。"""
        return _world_info_search(
            user_id=user_id,
            agent_id=agent_id,
            query=query,
            recent_messages=recent_messages,
            max_tokens=max_tokens,
            max_entries=max_entries,
        )


store = VikingStore()
