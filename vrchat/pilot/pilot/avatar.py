"""把 avatar 身高锁在一个固定值。

**为什么需要**：VRChat 每次启动都会把身高恢复成**模型原生高度**（例如 1.27），
而 AI 侧是自动启动 VR、没人能去拉滑杆。实测（2026-12-13）可以纯 OSC 控制：

    OSCQuery  /avatar/eyeheight   ACCESS=3（可读写），TYPE=f
    写 /avatar/eyeheight 1.70     → 读回 1.7     立即生效
    写 /avatar/eyeheight 1.45     → 读回 1.45
    写 /avatar/eyeheight 1.68     → 读回 1.68

所以做法是：**周期性读一次当前身高，和目标差超过阈值就写回去**。
这样既能修掉"启动回到 1.27"，也能在换 avatar 之后自动补一次。

前置：OSCQuery 必须在这个实例上可用（抢到 OSC 端口的那只才有完整树）。
"""
from __future__ import annotations

import threading
import time

from . import osc, win32

DEFAULT_INTERVAL = 5.0
DEFAULT_TOLERANCE = 0.02


def discover_query_port(pid: int, timeout: float = 0.5) -> int:
    """在某个 VRChat 进程的监听端口里找 OSCQuery。

    探测用 `/avatar/eyeheight` 而不是 `AngularY`：后者在当前 avatar 上可能不存在，
    会让"OSCQuery 明明开着却探测失败"（踩过）。
    """
    for port in win32.list_listen_ports(pid):
        if port <= 0:
            continue
        if osc.read_node("/avatar/eyeheight", port=port, timeout=timeout) is not None:
            return port
        # 兜底：根节点没有 VALUE，只能按"是不是 OSCQuery 节点树"判断
        if osc.oscquery_ok(port, timeout=timeout):
            return port
    return 0


class AvatarHeightKeeper:
    """周期性把 `/avatar/eyeheight` 拉回目标值。"""

    def __init__(self, *, target: float, osc_host: str = "127.0.0.1",
                 osc_port: int = 9000, interval: float = DEFAULT_INTERVAL,
                 tolerance: float = DEFAULT_TOLERANCE,
                 pid_getter=None, discover=None, reader=None, sender=None,
                 on_log=None) -> None:
        self.target = float(target)
        self.osc_host = osc_host
        self.osc_port = int(osc_port)
        self.interval = max(1.0, float(interval))
        self.tolerance = max(0.001, float(tolerance))
        self._pid_getter = pid_getter or (lambda: win32.find_osc_owner_pid(self.osc_port))
        self._discover = discover or discover_query_port
        self._reader = reader or (lambda port: osc.read_node("/avatar/eyeheight", port=port))
        self._sender = sender or self._osc_send
        self._log = on_log

        self.query_port = 0
        self.current = 0.0
        self.applied = 0
        self.polls = 0
        self.errors = 0
        self.last_error = ""
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ── 生命周期 ─────────────────────────────────────────────

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="avatar-height", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None

    # ── 单次 ─────────────────────────────────────────────────

    def apply_once(self) -> dict:
        """读一次 → 需要就写。返回本轮结果。"""
        self.polls += 1
        if not self.query_port:
            pid = int(self._pid_getter() or 0)
            if not pid:
                return self._done("no_instance")
            self.query_port = int(self._discover(pid) or 0)
            if not self.query_port:
                return self._done("no_oscquery")

        value = self._reader(self.query_port)
        if value is None:
            # 端口可能还在（VRChat 正在加载、/avatar 节点还没建）：
            # 只有端口本身不通了才重新发现，否则每轮都白跑一次端口扫描
            if not osc.oscquery_ok(self.query_port):
                self.query_port = 0
            return self._done("read_failed")

        self.current = float(value)
        if abs(self.current - self.target) <= self.tolerance:
            return self._done("in_sync")
        self._sender(self.target)
        self.applied += 1
        if self._log:
            self._log(f"[avatar] 身高 {self.current:.3f} → {self.target:.3f}")
        # 立刻回读一次，确认真的生效（读回值变了不代表画面变了，但至少确认通道）
        again = self._reader(self.query_port)
        if again is not None:
            self.current = float(again)
        return self._done("applied")

    def status(self) -> dict:
        return {
            "target": self.target,
            "current": round(self.current, 4),
            "query_port": self.query_port,
            "interval": self.interval,
            "tolerance": self.tolerance,
            "polls": self.polls,
            "applied": self.applied,
            "errors": self.errors,
            "last_error": self.last_error,
            "running": bool(self._thread and self._thread.is_alive()),
        }

    # ── 内部 ─────────────────────────────────────────────────

    def _osc_send(self, value: float) -> None:
        osc.send("/avatar/eyeheight", float(value), host=self.osc_host, port=self.osc_port)

    def _done(self, reason: str) -> dict:
        if reason in ("no_instance", "no_oscquery", "read_failed"):
            self.errors += 1
            self.last_error = reason
        else:
            self.last_error = ""
        return {"ok": reason not in ("no_instance", "no_oscquery", "read_failed"),
                "reason": reason, "target": self.target,
                "current": round(self.current, 4),
                "query_port": self.query_port}

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.apply_once()
            except Exception as exc:  # noqa: BLE001
                self.errors += 1
                self.last_error = f"{type(exc).__name__}: {exc}"
            self._stop.wait(self.interval)
