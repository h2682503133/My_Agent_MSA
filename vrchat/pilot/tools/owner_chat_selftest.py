#!/usr/bin/env python
"""主人输入框（OCR → /submit）自测：不需要 VRChat、不需要集群。

三组：
  A. resolve_owner_pid 的排除法（注入假的窗口/端口持有者）
  B. OwnerChatPoller 的判定（settling / 稳定 / 去重 / 清空后重说 / 拒绝）
  C. FrameSource 的角色差异（owner 绝不推帧，也绝不改窗口尺寸）

用法：
    python tools/owner_chat_selftest.py
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pilot import win32  # noqa: E402
from pilot.frames import FrameSource  # noqa: E402
from pilot.owner_chat import OwnerChatPoller  # noqa: E402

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


# ── A. 排除法 ────────────────────────────────────────────────

class FakeWin32:
    """临时替换 win32 里的两个探测函数。"""

    def __init__(self, pids: list[int], ai_pid: int) -> None:
        self.pids = pids
        self.ai_pid = ai_pid
        self._old = (win32.list_vrchat_pids, win32.find_osc_owner_pid)

    def __enter__(self):
        win32.list_vrchat_pids = lambda: list(self.pids)
        win32.find_osc_owner_pid = lambda port=9000: self.ai_pid
        return self

    def __exit__(self, *exc):
        win32.list_vrchat_pids, win32.find_osc_owner_pid = self._old
        return False


def test_resolve() -> None:
    print("[A] resolve_owner_pid（排除法）")

    with FakeWin32([111, 222], 111):
        pid, reason = win32.resolve_owner_pid()
    check("两只实例 → 排除 AI 得到主人", pid == 222 and reason == "exclude_ai", (pid, reason))

    with FakeWin32([111], 111):
        pid, reason = win32.resolve_owner_pid()
    check("只有一只 → 判定主人没起，不给 pid",
          pid == 0 and reason.startswith("owner_not_running"), (pid, reason))

    with FakeWin32([111, 222, 333], 111):
        pid, reason = win32.resolve_owner_pid()
    check("三只实例 → 不猜，报 ambiguous",
          pid == 0 and reason.startswith("ambiguous"), (pid, reason))

    with FakeWin32([111, 222], 0):
        pid, reason = win32.resolve_owner_pid()
    check("AI 没占端口 → 排除法基准不成立，不给 pid",
          pid == 0 and reason.startswith("no_ai_pid"), (pid, reason))

    with FakeWin32([111, 222], 111):
        pid, reason = win32.resolve_owner_pid(explicit=777)
    check("显式 pid 优先", pid == 777 and reason == "explicit", (pid, reason))


# ── B. 轮询判定 ──────────────────────────────────────────────

class Reader:
    def __init__(self) -> None:
        self.text = ""
        self.error = ""

    def __call__(self) -> dict:
        return {"found": bool(self.text), "text": self.text, "error": self.error}


class FakeFrames:
    pid = 4242
    window = None
    last_error = ""

    def latest(self):
        return (object(), 0.0)


def make_poller(reader, submitter, **kw):
    return OwnerChatPoller(
        frames=FakeFrames(), base="http://127.0.0.1:1", reader=reader,
        submitter=submitter, stable_seconds=0.05, min_chars=2, **kw,
    )


def test_poller() -> None:
    print("[B] OwnerChatPoller 判定")
    reader = Reader()
    sent: list[str] = []

    def submit(text: str) -> dict:
        sent.append(text)
        return {"ok": True, "task_id": "task-x"}

    poller = make_poller(reader, submit)

    reader.text = "你好"
    check("文字刚变化 → settling，不提交",
          poller.poll_once()["reason"] == "settling" and sent == [], sent)

    time.sleep(0.08)
    out = poller.poll_once()
    check("稳定超过阈值 → 提交一次", out["reason"] == "submitted" and sent == ["你好"], (out, sent))
    check("submitted 计数为 1", poller.submitted == 1)

    out = poller.poll_once()
    check("同一句话重复读到 → duplicate", out["reason"] == "duplicate" and len(sent) == 1, out)

    reader.text = ""
    out = poller.poll_once()
    check("输入框清空 → empty", out["reason"] == "empty", out)

    reader.text = "你好"
    poller.poll_once()
    time.sleep(0.08)
    out = poller.poll_once()
    check("清空重打同一句 → 仍然 duplicate（历史去重）",
          out["reason"] == "duplicate" and sent == ["你好"], (out, sent))

    reader.text = "换一句"
    poller.poll_once()
    time.sleep(0.08)
    out = poller.poll_once()
    check("换成新内容 → 正常提交",
          out["reason"] == "submitted" and sent == ["你好", "换一句"], (out, sent))

    reader.text = "你好"
    poller.poll_once()
    time.sleep(0.08)
    out = poller.poll_once()
    check("历史里的旧内容再出现 → duplicate",
          out["reason"] == "duplicate" and sent == ["你好", "换一句"], (out, sent))
    check("已投递历史记住了两条", poller.status()["submitted_recent"] == ["你好", "换一句"],
          poller.status()["submitted_recent"])

    reader.text = "你"
    poller.poll_once()
    time.sleep(0.08)
    out = poller.poll_once()
    check("太短不提交", out["reason"] == "too_short" and len(sent) == 2, out)

    # 提交被服务端拒绝
    reader.text = "被拒绝的话"
    p2 = make_poller(reader, lambda t: {"ok": False, "error": "nope"})
    p2.poll_once()
    time.sleep(0.08)
    out = p2.poll_once()
    check("服务端拒绝 → submit_rejected 且不计数",
          out["reason"] == "submit_rejected" and p2.submitted == 0, (out, p2.submitted))

    # 提交抛异常
    def boom(_t):
        raise TimeoutError("network down")

    reader.text = "会抛异常的话"
    p3 = make_poller(reader, boom)
    p3.poll_once()
    time.sleep(0.08)
    out = p3.poll_once()
    check("提交异常 → submit_failed 且记错误",
          out["reason"] == "submit_failed" and p3.errors >= 1 and "network down" in p3.last_error,
          (out, p3.last_error))

    # 只读模式
    reader.text = "只读模式"
    p4 = make_poller(reader, lambda t: {"ok": True}, submit_enabled=False)
    p4.poll_once()
    time.sleep(0.08)
    out = p4.poll_once()
    check("submit_enabled=False → 只读不提交", out["reason"] == "submit_disabled", out)

    # 光标抖动：OCR 末尾多/少一个光标字符，不该重新计时
    reader.text = "抖动测试丨"
    jitter_sent: list[str] = []
    p6 = make_poller(reader, lambda t: (jitter_sent.append(t) or {"ok": True}))
    out = p6.poll_once()
    check("首次读到（带光标残影）→ settling", out["reason"] == "settling", out)
    reader.text = "抖动测试"          # 光标闪掉了
    out = p6.poll_once()
    check("OCR 抖动不算文字变化", out["reason"] == "waiting_stable", out)
    time.sleep(0.08)
    out = p6.poll_once()
    check("抖动后仍能提交，且提交的是干净文本",
          out["reason"] == "submitted" and jitter_sent == ["抖动测试"], (out, jitter_sent))

    # 没画面
    p5 = make_poller(lambda: {"found": False, "text": "", "error": "no_frame"}, submit)
    out = p5.poll_once()
    check("没帧 → reason 透传 no_frame", out["reason"] == "no_frame", out)


# ── C. FrameSource 角色 ──────────────────────────────────────

def test_roles() -> None:
    print("[C] FrameSource 角色隔离")
    from pilot.config import PilotConfig

    cfg = PilotConfig()
    cfg.capture.resize_width = 1600
    cfg.capture.resize_height = 900
    cfg.channel.push_enabled = True

    ai = FrameSource(cfg, name="ai")
    owner = FrameSource(cfg, name="owner", allow_resize=False, auto_detect=False, pid=123)
    check("AI 帧源会推帧", ai.push_enabled is True)
    check("主人帧源绝不推帧（否则 AI 会看到主人视角）", owner.push_enabled is False)
    check("AI 帧源允许改窗口尺寸", ai.allow_resize is True)
    check("主人帧源绝不改窗口尺寸", owner.allow_resize is False)
    check("主人帧源不按 OSC 端口自动识别", owner.auto_detect is False and owner.pid == 123)


def test_exe_filter() -> None:
    print("[D] 进程名过滤（标题不可信）")

    check("VRChat.exe 认作 VRChat", win32.is_vrchat_exe("VRChat.exe"))
    check("大小写不敏感", win32.is_vrchat_exe("vrchat.EXE"))
    check("浏览器不算 VRChat", not win32.is_vrchat_exe("msedge.exe"))
    check("终端不算 VRChat", not win32.is_vrchat_exe("WindowsTerminal.exe"))
    check("空名不算 VRChat", not win32.is_vrchat_exe(""))

    # 实测反例：Edge 标签页标题里带 "vrchat"，旧实现（按标题）会把它当成 VRChat
    check("标题含 vrchat 的浏览器不应进入全集（改按 exe 名的原因）",
          not win32.is_vrchat_exe("msedge.exe"))

    names = win32.process_exe_names()
    check("能枚举本机进程表", len(names) > 10, len(names))
    own = names.get(__import__("os").getpid())
    check("本进程 exe 名可读", own in ("python.exe", "pythonw.exe"), own)


def test_history_cap() -> None:
    print("[B2] 去重历史上限 = 5（旧的滑出去后可以再投）")
    reader = Reader()
    sent: list[str] = []
    poller = make_poller(reader, lambda t: (sent.append(t) or {"ok": True}))

    words = ["句子一", "句子二", "句子三", "句子四", "句子五", "句子六"]

    def feed(text: str) -> dict:
        reader.text = text
        poller.poll_once()          # settling
        time.sleep(0.07)
        return poller.poll_once()   # 判稳

    for w in words:
        feed(w)
    check("连续 6 句都提交成功", sent == words, sent)
    check("历史只留最近 5 句", poller.status()["submitted_recent"] == words[1:],
          poller.status()["submitted_recent"])

    out = feed("句子一")
    check("最早那句已滑出历史 → 可以再投",
          out["reason"] == "submitted" and sent[-1] == "句子一", (out, sent))

    out = feed("句子六")
    check("仍在历史里的那句 → duplicate",
          out["reason"] == "duplicate", out)


def main() -> int:
    test_resolve()
    test_poller()
    test_history_cap()
    test_roles()
    test_exe_filter()
    print(f"\n通过 {PASS}，失败 {FAIL}")
    if FAILED:
        print("失败项：" + " / ".join(FAILED))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
