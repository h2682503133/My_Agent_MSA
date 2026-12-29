#!/usr/bin/env python
"""邀请自动同意自测：不联网、不碰真实账号（用假 Transport）。

覆盖：TOTP 标准向量、无 2FA 登录、有 2FA 登录、通知解析、只同意指定类型、
去重、accept 失败回退 PUT。

用法：
    python tools/invites_selftest.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pilot.vrcapi import InvitePoller, totp  # noqa: E402

PASS = 0
FAIL = 0
FAILED: list[str] = []


def check(name: str, cond: bool, detail="") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        FAILED.append(name)
        print(f"  FAIL {name}   {detail!r}")


class FakeTransport:
    """按 (method, path) 返回预置响应，并记录调用顺序。"""

    def __init__(self, script: dict) -> None:
        self.script = script
        self.calls: list[tuple] = []

    def request(self, method: str, path: str, body=None, basic: str = ""):
        self.calls.append((method, path, body, bool(basic)))
        key = (method, path.split("?")[0])
        # 不带 Basic 的请求（session 探测）可以先命中 "noauth" 变体
        if not basic:
            resp = self.script.get(key + ("noauth",), self.script.get(key))
        else:
            resp = self.script.get(key)
        if resp is None:
            return 404, {"error": "not_found"}
        if callable(resp):
            return resp(method, path, body)
        return resp


def test_totp() -> None:
    print("[A] TOTP（RFC 6238 标准向量）")
    # 密钥 = ASCII "12345678901234567890"，base32 编码
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    check("T=59 时为 94287082", totp(secret, at=59, digits=8) == "94287082", totp(secret, at=59, digits=8))
    check("T=1111111109 时为 07081804",
          totp(secret, at=1111111109, digits=8) == "07081804", totp(secret, at=1111111109, digits=8))


def test_login() -> None:
    print("[B] 登录")
    body = {"displayName": "AI", "id": "usr_ai"}

    t = FakeTransport({
        ("GET", "/auth/user", "noauth"): (401, {}),     # 没有缓存 session
        ("GET", "/auth/user"): (200, body),             # 带 Basic 才过
    })
    p = InvitePoller(transport=t)
    ok = p.login({"user": "ai", "password": "pw"})
    check("无 2FA 直接登录成功", ok and p.logged_in and p.user["displayName"] == "AI", p.last_error)
    check("先试缓存 session，失败后用 Basic 认证",
          t.calls[0][3] is False and any(c[3] for c in t.calls), t.calls)

    t2 = FakeTransport({
        ("GET", "/auth/user"): (200, {"requiresTwoFactorAuth": ["totp"]}),
        ("POST", "/auth/twofactorauth/totp/verify"): (200, body),
    })
    p2 = InvitePoller(transport=t2)
    ok2 = p2.login({"user": "ai", "password": "pw", "totp": "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"})
    check("有 TOTP 密钥时自动算码并登录", ok2 and p2.logged_in, p2.last_error)
    check("验证码是 6 位数字",
          isinstance(t2.calls[-1][2].get("code"), str) and len(t2.calls[-1][2]["code"]) == 6,
          t2.calls[-1][2])

    p3 = InvitePoller(transport=FakeTransport({
        ("GET", "/auth/user"): (200, {"requiresTwoFactorAuth": ["totp"]})}))
    check("要 2FA 又没密钥 → 明确要求手动码",
          p3.login({"user": "ai", "password": "pw"}) is False
          and p3.last_error == "need_2fa_code", p3.last_error)

    p4 = InvitePoller(transport=FakeTransport({}))
    check("没有凭据 → 明确失败", p4.login({}) is False and p4.last_error == "no_credentials",
          p4.last_error)


def test_manual_code() -> None:
    print("[B2] 手动 30 秒码 + session 缓存")
    body = {"displayName": "AI", "id": "usr_ai"}

    class CachedTransport(FakeTransport):
        def __init__(self, script):
            super().__init__(script)
            self.saved = 0

        def save_cookies(self):
            self.saved += 1
            return 3

    t = CachedTransport({
        ("GET", "/auth/user"): (200, {"requiresTwoFactorAuth": ["totp"]}),
        ("POST", "/auth/twofactorauth/totp/verify"): (200, body),
    })
    p = InvitePoller(transport=t)
    ok = p.login({"user": "ai", "password": "pw"})          # 没有密钥
    check("先要求手动码", ok is False and p.last_error == "need_2fa_code", p.last_error)
    check("status 暴露 need_2fa_code", p.status()["need_2fa_code"] is True)

    ok2 = p.submit_code("123456")
    check("用 App 的 6 位码登录成功", ok2 and p.logged_in, p.last_error)
    check("登录成功会缓存 session",
          t.saved == 1 and p.status()["need_2fa_code"] is False, (t.saved, p.status()))

    check("乱码格式被拒", p.submit_code("abc") is False and p.last_error == "bad_code")

    # 有缓存 session 时：不需要再给凭据
    t2 = CachedTransport({("GET", "/auth/user"): (200, body)})
    p2 = InvitePoller(transport=t2)
    check("有缓存 session 就直接登录", p2.login({}) is True and p2.logged_in, p2.last_error)


def test_notifications() -> None:
    print("[C] 通知与同意")
    notes = [
        {"id": "notif_inv", "type": "invite", "senderUserId": "usr_owner",
         "details": {"worldId": "wrld_x", "instanceId": "123"}},
        {"id": "notif_req", "type": "requestInvite", "senderUserId": "usr_owner"},
        {"id": "notif_friend", "type": "friendRequest", "senderUserId": "usr_stranger"},
    ]
    calls = {"invite": 0, "friend": 0}

    def fake_invite(method, path, body):
        calls["invite"] += 1
        return (200, {})

    def fake_friend(method, path, body):
        calls["friend"] += 1
        return (200, {})

    # 新接口：GET /auth/user/notifications；requestInvite 用 POST /invite/{sender} 同意；
    # friendRequest 用 PUT /auth/user/notifications/{id}/accept 同意。
    t = FakeTransport({
        ("GET", "/auth/user/notifications"): (200, notes),
        ("POST", "/invite/usr_owner"): fake_invite,
        ("PUT", "/auth/user/notifications/notif_friend/accept"): fake_friend,
    })
    p = InvitePoller(transport=t, instance_provider=lambda: "wrld_x:123")
    n = p.poll_once()
    check("默认同意 requestInvite（invite 无接受入口只记录）",
          n == 1 and calls["invite"] == 1, (n, p.last_accepted, p.last_error))
    check("好友申请不动（交给人）",
          all(x["type"] != "friendRequest" for x in p.last_accepted), p.last_accepted)
    check("重复轮询不重复同意", p.poll_once() == 0, p.accepted)

    # 允许同意好友申请时也能同意
    t2 = FakeTransport({
        ("GET", "/auth/user/notifications"): (200, [notes[2]]),
        ("PUT", "/auth/user/notifications/notif_friend/accept"): fake_friend,
    })
    p2 = InvitePoller(transport=t2, accept_kinds=("friendRequest",))
    check("显式允许时能同意好友申请", p2.poll_once() == 1 and calls["friend"] == 1,
          p2.last_accepted)

    # 只同意主人的 requestInvite
    t_owner = FakeTransport({
        ("GET", "/auth/user/notifications"): (200, [notes[1]]),
        ("POST", "/invite/usr_owner"): fake_invite,
    })
    p_owner = InvitePoller(transport=t_owner, owner_only=True,
                           owner_resolver=lambda: ("owner", "usr_owner"),
                           instance_provider=lambda: "wrld_x:123")
    check("主人 requestInvite 同意", p_owner.poll_once() == 1, p_owner.last_error)

    t_stranger = FakeTransport({
        ("GET", "/auth/user/notifications"): (
            200, [{"id": "n2", "type": "requestInvite", "senderUserId": "usr_other"}]),
    })
    p_stranger = InvitePoller(transport=t_stranger, owner_only=True,
                              owner_resolver=lambda: ("owner", "usr_owner"),
                              instance_provider=lambda: "wrld_x:123")
    check("非主人 requestInvite 忽略", p_stranger.poll_once() == 0, p_stranger.last_accepted)

    # 同意失败：不计数、记错误、不标记 seen（下一轮会重试）
    t4 = FakeTransport({
        ("GET", "/auth/user/notifications"): (200, [notes[1]]),
        ("POST", "/invite/usr_owner"): (404, {}),
    })
    p4 = InvitePoller(transport=t4, instance_provider=lambda: "wrld_x:123")
    check("同意失败 → 不计数、记错误",
          p4.poll_once() == 0 and p4.accepted == 0 and "invite_failed" in p4.last_error,
          p4.last_error)


def test_status() -> None:
    print("[D] 状态")
    p = InvitePoller(transport=FakeTransport({}))
    p.user = {"displayName": "AI"}
    p.logged_in = True
    s = p.status()
    check("status 暴露登录态与用户", s["logged_in"] and s["user"] == "AI", s)
    check("status 暴露同意类型", s["accept_kinds"] == ["invite", "requestInvite"], s)


def main() -> int:
    print("邀请自动同意自测（离线）\n")
    test_totp()
    test_login()
    test_manual_code()
    test_notifications()
    test_status()
    print(f"\n通过 {PASS}，失败 {FAIL}")
    if FAILED:
        print("失败项：" + " / ".join(FAILED))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
