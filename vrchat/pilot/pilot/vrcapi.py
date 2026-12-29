"""VRChat Web API 最小客户端：登录 / 2FA / 通知轮询 / 同意邀请。

**为什么需要它**：AI 那只跑 VR 时，开菜单要动手柄/射线（`B` 键还映射不上，
见 `docs/GlassVR接入VRChat方案.md` §8）。所以「同意邀请进房」走 Web API ——
同意之后 VRChat 客户端会自己加入实例，完全不用碰 UI。

**凭据不进仓库**，从环境变量读：

    VRC_API_USER   用户名（或邮箱）
    VRC_API_PASS   密码
    VRC_API_TOTP   TOTP 密钥（base32，可选；开了 2FA 就必须给）

也支持本地文件 `vrc_secret.json`（已在 `.gitignore`，内容是上面三个键）。

**已知约束**（踩过的）：
· 必须带正常 User-Agent，否则 `api.vrchat.cloud` 直接 403（docs 里记过这条）；
· 登录成功靠 cookie（`auth`），刷新后要复用，不要每次都重新 Basic 认证；
· 网络层往往需要代理，但本地 127.0.0.1 不能走代理。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.cookiejar
import json
import os
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

API_BASE = "https://api.vrchat.cloud/api/1"
USER_AGENT = "vrc-pilot/0.1 (VRChat OSC bridge)"

# 通知类型 → 是否值得同意
ACCEPTABLE = ("invite", "requestInvite", "friendRequest")


def totp(secret: str, at: float | None = None, digits: int = 6, period: int = 30) -> str:
    """RFC 6238 TOTP（不依赖第三方库）。"""
    key = base64.b32decode(secret.upper().replace(" ", "") + "=" * (-len(secret) % 8))
    counter = int((at if at is not None else time.time()) // period)
    mac = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = mac[-1] & 0x0F
    code = struct.unpack(">I", mac[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(code % (10 ** digits)).zfill(digits)


def load_credentials(secret_path: str = "") -> dict:
    """环境变量优先，其次本地 json。缺一个就返回空 dict（调用方报错）。"""
    out = {
        "user": os.environ.get("VRC_API_USER", "").strip(),
        "password": os.environ.get("VRC_API_PASS", "").strip(),
        "totp": os.environ.get("VRC_API_TOTP", "").strip(),
    }
    if not (out["user"] and out["password"]) and secret_path:
        try:
            raw = json.loads(Path(secret_path).read_text(encoding="utf-8-sig"))
            out = {
                "user": str(raw.get("user") or raw.get("username") or "").strip(),
                "password": str(raw.get("password") or "").strip(),
                "totp": str(raw.get("totp") or raw.get("totp_secret") or "").strip(),
            }
        except FileNotFoundError:
            pass
        except Exception:
            pass
    if not (out["user"] and out["password"]):
        return {}
    return out


class Transport:
    """带 cookie jar 的 HTTP 层（可替换，测试用假实现）。

    `cookie_path` 非空时把登录 session 落到磁盘：VRChat 的 auth cookie 是长期的，
    所以**只需要一次手动 2FA 码**，之后无人值守复用它。
    """

    def __init__(self, timeout: float = 10.0, use_proxy: bool = False,
                 cookie_path: str = "") -> None:
        self.timeout = timeout
        self.cookie_path = cookie_path
        self.jar = http.cookiejar.CookieJar()
        handlers = [urllib.request.HTTPCookieProcessor(self.jar)]
        # 默认绕过系统代理：VRChat API 直连（docs 实测可直连，但必须带 UA）
        handlers.append(urllib.request.ProxyHandler({}))
        self._opener = urllib.request.build_opener(*handlers)
        if cookie_path:
            self.load_cookies()

    # ── session 持久化 ───────────────────────────────────────

    def load_cookies(self) -> int:
        import time as _time

        try:
            raw = json.loads(Path(self.cookie_path).read_text(encoding="utf-8-sig"))
        except Exception:
            return 0
        count = 0
        for item in raw.get("cookies") or []:
            try:
                cookie = http.cookiejar.Cookie(
                    version=0, name=item["name"], value=item["value"],
                    port=None, port_specified=False,
                    domain=item.get("domain") or "api.vrchat.cloud",
                    domain_specified=True, domain_initial_dot=False,
                    path=item.get("path") or "/", path_specified=True,
                    secure=True, expires=item.get("expires"),
                    discard=False, comment=None, comment_url=None,
                    rest={}, rfc2109=False,
                )
                self.jar.set_cookie(cookie)
                count += 1
            except Exception:
                continue
        return count

    def save_cookies(self) -> int:
        if not self.cookie_path:
            return 0
        items = [{"name": c.name, "value": c.value, "domain": c.domain,
                  "path": c.path, "expires": c.expires} for c in self.jar]
        try:
            path = Path(self.cookie_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"cookies": items}, ensure_ascii=False),
                            encoding="utf-8")
        except Exception:
            return 0
        return len(items)

    def request(self, method: str, path: str, body=None, basic: str = "") -> tuple[int, dict]:
        url = path if path.startswith("http") else API_BASE + path
        data = None
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if basic:
            headers["Authorization"] = "Basic " + base64.b64encode(basic.encode("utf-8")).decode("ascii")
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                payload = json.loads(raw) if raw else {}
            except Exception:
                payload = {"raw": raw.decode("utf-8", "replace")[:400]}
            return exc.code, payload


@dataclass
class InvitePoller:
    """轮询通知，自动同意邀请。

    `accept_kinds` 决定同意哪些类型；默认只同意 invite / requestInvite，
    **不动 friendRequest**（加好友是不可逆的社交行为，默认交给人）。
    """
    transport: object = None
    accept_kinds: tuple = ("invite", "requestInvite")
    interval: float = 10.0
    on_log: object = None
    # 自动「同意申请」需要：当前实例串 + 主人是谁（都不写死）
    instance_provider: object = None   # () -> 当前实例串 wrld_xxx:inst~...
    owner_resolver: object = None      # () -> (显示名, usr_id)
    owner_only: bool = True            # 能识别到主人时，只同意主人的 requestInvite
    owner_id: str = ""
    owner_name: str = ""
    instance: str = ""

    user: dict = field(default_factory=dict)
    logged_in: bool = False
    polls: int = 0
    accepted: int = 0
    errors: int = 0
    last_error: str = ""
    last_notifications: list = field(default_factory=list)
    last_accepted: list = field(default_factory=list)
    _creds: dict = field(default_factory=dict)
    _seen: set = field(default_factory=set)
    _pending_creds: dict = field(default_factory=dict)
    _stop: threading.Event = field(default_factory=threading.Event)
    _thread: object = None
    _owner_checked: float = 0.0

    def __post_init__(self) -> None:
        if self.transport is None:
            self.transport = Transport()

    # ── 登录 ─────────────────────────────────────────────────

    def _try_session(self) -> bool:
        """先试已缓存的 cookie —— 有它就不用再登录、更不用再要一次 2FA 码。"""
        status, body = self.transport.request("GET", "/auth/user")
        if status == 200 and isinstance(body, dict) and body.get("id"):
            self._on_login_ok(body)
            self._say("[invite] 用缓存的 session 直接登录成功")
            return True
        return False

    def login(self, creds: dict, code: str = "") -> bool:
        """登录。2FA 两种都支持：
        · 有 TOTP 密钥 → 自己算码；
        · 只有 App 里的 30 秒动态码 → 传 `code`，或随后调 `submit_code()`。
        """
        if not code and self._try_session():
            return True

        if not creds.get("user") or not creds.get("password"):
            self.last_error = "no_credentials"
            return False
        self._pending_creds = dict(creds)
        basic = f"{creds['user']}:{creds['password']}"
        status, body = self.transport.request("GET", "/auth/user", basic=basic)
        if status != 200:
            self.last_error = f"auth_failed:{status}"
            return False

        if isinstance(body, dict) and body.get("requiresTwoFactorAuth"):
            secret = creds.get("totp") or ""
            use = code or (totp(secret) if secret else "")
            if not use:
                # 没有密钥、也没有手动码 —— 等用户给一个
                self.last_error = "need_2fa_code"
                return False
            return self._verify_2fa(use)

        self._on_login_ok(body)
        return True

    def submit_code(self, code: str) -> bool:
        """用用户从验证器里读到的 30 秒动态码完成 2FA。"""
        code = (code or "").strip()
        if not code.isdigit() or not 5 <= len(code) <= 8:
            self.last_error = "bad_code"
            return False
        if not self._pending_creds:
            self.last_error = "no_pending_login"
            return False
        return self._verify_2fa(code)

    def _verify_2fa(self, code: str) -> bool:
        # 注意路径：VRChat 的 2FA 在 /auth/twofactorauth/... 下，少了 /auth 会 404
        status, body = self.transport.request(
            "POST", "/auth/twofactorauth/totp/verify", body={"code": code})
        if status != 200:
            self.last_error = f"totp_failed:{status}"
            return False
        if isinstance(body, dict) and body.get("id"):
            self._on_login_ok(body)
        else:
            # 验证通过但没回用户信息：再查一次
            status, body = self.transport.request("GET", "/auth/user")
            if status != 200:
                self.last_error = f"auth_after_2fa_failed:{status}"
                return False
            self._on_login_ok(body if isinstance(body, dict) else {})
        return True

    def _on_login_ok(self, body: dict) -> None:
        self.user = body if isinstance(body, dict) else {}
        self.logged_in = True
        self.last_error = ""
        self._pending_creds = {}
        saved = getattr(self.transport, "save_cookies", lambda: 0)()
        self._say(f"[invite] 登录成功：{self.user.get('displayName') or self.user.get('id')}"
                  + (f"（已缓存 {saved} 条 cookie）" if saved else ""))

    # ── 通知 ─────────────────────────────────────────────────

    def notifications(self) -> list:
        # 正确路径：/auth/user/notifications（/notifications 是 NotificationV2 体系，
        # 那里查不到老式 invite / requestInvite，而且 /notifications/{id}/accept 会 404）
        status, body = self.transport.request("GET", "/auth/user/notifications")
        if status != 200:
            self.last_error = f"notifications_failed:{status}"
            self.errors += 1
            return []
        items = body if isinstance(body, list) else (body.get("notifications") or [])
        self.last_notifications = [
            {"id": n.get("id"), "type": n.get("type"),
             "sender": (n.get("senderUserId") or ""),
             "senderName": (n.get("senderUsername") or ""),
             "details": n.get("details") or {}}
            for n in items if isinstance(n, dict)
        ]
        return self.last_notifications

    def accept(self, notification_id: str) -> bool:
        """同意好友请求（frq_ 类型的 notificationId）。"""
        if not notification_id:
            return False
        status, body = self.transport.request(
            "PUT", "/auth/user/notifications/" + urllib.parse.quote(str(notification_id)) + "/accept")
        if status not in (200, 201, 204):
            self.last_error = f"accept_failed:{status}"
            self.errors += 1
            return False
        self.accepted += 1
        return True

    # ── 「同意请求加入」─────────────────────────────────────

    def _refresh_owner(self) -> None:
        """识别主人账号（从 9000 端口那只 VRChat 的日志），10 秒内只试一次。"""
        if self.owner_id or not callable(self.owner_resolver):
            return
        now = time.time()
        if now - self._owner_checked < 10.0:
            return
        self._owner_checked = now
        try:
            name, uid = self.owner_resolver()
        except Exception:  # noqa: BLE001
            return
        if uid:
            self.owner_id, self.owner_name = uid, name or ""
            self._say(f"[invite] 主人账号：{name}（{uid}）—— 只自动同意这个人的 requestInvite")

    def _refresh_instance(self) -> str:
        if callable(self.instance_provider):
            try:
                loc = self.instance_provider() or ""
            except Exception:  # noqa: BLE001
                loc = ""
            if loc:
                self.instance = loc
        return self.instance

    def _is_owner(self, sender: str) -> bool:
        if not sender:
            return False
        if not self.owner_id:
            return True   # 还没识别到主人 → 不限制
        return sender == self.owner_id

    def approve_request(self, sender: str) -> bool:
        """同意 requestInvite：把「你当前所在的实例」作为邀请发回给申请者。

        POST /invite/{userId} {"instanceId": "<自己的实例>", "messageSlot": 0}
        —— 这正是游戏内对「请求加入你的房间」点同意所做的事。
        """
        inst = self._refresh_instance()
        if not inst:
            self.last_error = "no_current_instance"
            return False
        status, body = self.transport.request(
            "POST", "/invite/" + urllib.parse.quote(str(sender)),
            body={"instanceId": inst, "messageSlot": 0})
        if status not in (200, 201):
            self.last_error = f"invite_failed:{status}:{str(body)[:160]}"
            self.errors += 1
            return False
        self.accepted += 1
        return True

    def poll_once(self) -> int:
        """跑一轮，返回本轮「同意」的数量。

        · requestInvite（对方请求加入**你的**房间）→ POST /invite/{sender} 带当前实例（= 同意）
        · friendRequest → PUT /auth/user/notifications/{id}/accept（accept_kinds 允许时）
        · invite（对方邀请你去**他的**房间）→ API 没有接受入口（接受 = 客户端加入实例），
          只记录，不标记为已处理
        """
        self.polls += 1
        count = 0
        self._refresh_owner()
        for note in self.notifications():
            nid, kind = note.get("id"), note.get("type")
            if not nid or nid in self._seen:
                continue
            sender = note.get("sender") or ""
            if kind == "requestInvite":
                if "requestInvite" not in self.accept_kinds:
                    self._seen.add(nid)
                    continue
                if not self._is_owner(sender):
                    self._seen.add(nid)
                    self._say(f"[invite] 非主人的 requestInvite，忽略：{sender}")
                    continue
                if self.approve_request(sender):
                    count += 1
                    self._seen.add(nid)
                    self.last_accepted.append({"id": nid, "type": kind, "sender": sender})
                    del self.last_accepted[:-20]
                    self._say(f"[invite] 已同意 requestInvite：{note.get('senderName') or sender}"
                              f" → 已发邀请（{self.instance}）")
                else:
                    # 失败不标记 seen，下一轮重试
                    self._say(f"[invite] 同意 requestInvite 失败：{self.last_error}")
                continue
            self._seen.add(nid)
            if kind == "friendRequest" and "friendRequest" in self.accept_kinds:
                if self.accept(nid):
                    count += 1
                    self.last_accepted.append({"id": nid, "type": kind, "sender": sender})
                    del self.last_accepted[:-20]
                    self._say(f"[invite] 已同意 friendRequest（{nid}）")
            elif kind == "invite":
                self._say(f"[invite] 收到 invite（API 无接受入口，需客户端加入）：{sender}")
        return count

    # ── 线程 ─────────────────────────────────────────────────

    def start(self, creds: dict) -> bool:
        """登录并开始轮询。

        即使还在**等 2FA 码**也把线程跑起来 —— 之后 `submit_code()` 成功，
        下一轮就会自动开始拉通知，不需要重启。
        """
        self._creds = dict(creds or {})
        ok = self.login(creds)
        if not ok and self.last_error != "need_2fa_code":
            return False
        self._start_thread()
        return ok

    def _start_thread(self) -> None:
        if self._thread is not None and getattr(self._thread, "is_alive", lambda: False)():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="invites", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def status(self) -> dict:
        return {
            "logged_in": self.logged_in,
            # 有待完成的登录（凭据已收）就算"等码"，不管上一次尝试的报错是什么
            "need_2fa_code": bool(self._pending_creds) and not self.logged_in,
            "user": self.user.get("displayName") or self.user.get("id") or "",
            "accept_kinds": list(self.accept_kinds),
            "owner_only": self.owner_only,
            "owner_id": self.owner_id,
            "owner_name": self.owner_name,
            "instance": self.instance,
            "interval": self.interval,
            "polls": self.polls,
            "accepted": self.accepted,
            "errors": self.errors,
            "last_error": self.last_error,
            "last_accepted": self.last_accepted[-5:],
            "recent_notifications": self.last_notifications[-5:],
        }

    def _loop(self) -> None:
        while not self._stop.is_set():
            if self.logged_in:
                try:
                    self.poll_once()
                except Exception as exc:  # noqa: BLE001
                    self.errors += 1
                    self.last_error = f"{type(exc).__name__}: {exc}"
            self._stop.wait(self.interval)

    def _say(self, line: str) -> None:
        if callable(self.on_log):
            self.on_log(line)
