"""P3 保守视觉闭环（默认关闭）。

只做三件事，且全部走 VRChat 的 /input/* 轴（按住语义，必须显式发 0）：
    TTC 小          → 停（Vertical=0）
    横向偏差大      → 原地小转（LookHorizontal=±turn_speed）
    中央自由空间够  → 前进（Vertical=forward_speed）

安全约束：
- 默认 enabled=false，必须显式 POST /autopilot {"enabled":true} 才动；
- 感知过期（stale_seconds）或没有感知 → 立即停；
- 关闭/异常/退出时一定把 Vertical 与 LookHorizontal 归零；
- 仅发轴值，不做跳/蹲等复杂动作，避免与动作执行器抢控制。
"""

from __future__ import annotations

import threading
import time


def _get(cfg, name, default):
    return getattr(cfg, name, default)


def decide(perception: dict | None, cfg, now: float | None = None) -> dict:
    """纯函数：输入 Perception(dict) → 输出轴值 + 动作名。"""
    now = time.time() if now is None else float(now)
    if not perception:
        return {"vertical": 0.0, "look": 0.0, "action": "stop", "reason": "no_perception"}

    ts = float(perception.get("ts") or 0.0)
    stale = float(_get(cfg, "stale_seconds", 0.8))
    if ts <= 0.0 or (now - ts) > stale:
        return {"vertical": 0.0, "look": 0.0, "action": "stop", "reason": "stale_perception"}

    ttc = perception.get("ttc")
    ttc_stop = float(_get(cfg, "ttc_stop", 1.2))
    if ttc is not None and float(ttc) < ttc_stop:
        return {"vertical": 0.0, "look": 0.0, "action": "stop", "reason": f"ttc={float(ttc):.2f}"}

    bias = float(perception.get("lateral_bias") or 0.0)
    lateral_turn = float(_get(cfg, "lateral_turn", 0.3))
    turn_speed = float(_get(cfg, "turn_speed", 0.5))
    turn_sign = float(_get(cfg, "turn_sign", 1.0))
    if bias > lateral_turn:
        return {"vertical": 0.0, "look": turn_speed * turn_sign,
                "action": "turn_right", "reason": f"bias={bias:+.2f}"}
    if bias < -lateral_turn:
        return {"vertical": 0.0, "look": -turn_speed * turn_sign,
                "action": "turn_left", "reason": f"bias={bias:+.2f}"}

    free = perception.get("free") or {}
    free_forward = float(_get(cfg, "free_forward", 0.45))
    center = float(free.get("center") or 0.0)
    if center >= free_forward:
        return {"vertical": float(_get(cfg, "forward_speed", 0.6)), "look": 0.0,
                "action": "forward", "reason": f"free.center={center:.2f}"}

    # 中央不通但侧边明显更空：原地转向更空的一侧
    left = float(free.get("left") or 0.0)
    right = float(free.get("right") or 0.0)
    if max(left, right) >= free_forward:
        sign = 1.0 if right > left else -1.0
        return {"vertical": 0.0, "look": sign * turn_speed * turn_sign,
                "action": "turn_free", "reason": f"free L={left:.2f} R={right:.2f}"}

    return {"vertical": 0.0, "look": 0.0, "action": "stop",
            "reason": f"free.center={center:.2f}<{free_forward:.2f}"}


class Autopilot:
    def __init__(self, *, cfg, perception_provider, osc_host: str = "127.0.0.1",
                 osc_port: int = 9010, on_move=None, on_log=None) -> None:
        self.cfg = cfg
        self.provider = perception_provider
        self.osc_host = osc_host
        self.osc_port = int(osc_port)
        self._log = on_log
        self._on_move = on_move
        self._moving_gait = False
        self._lock = threading.Lock()
        self._enabled = bool(_get(cfg, "enabled", False))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._vertical = 0.0
        self._look = 0.0
        self.last_action = "stop"
        self.last_reason = "disabled"
        self.last_decision: dict = {}
        self.ticks = 0
        self.last_error = ""
        self._last_sent = (None, None)
        self._turn_started: float | None = None
        self._turn_locked = False   # 连续转向超时后锁住，直到真的能前进或重新开启

    # ── 对外 ─────────────────────────────────────────────────

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def set_enabled(self, enabled: bool) -> dict:
        enabled = bool(enabled)
        with self._lock:
            changed = enabled != self._enabled
            self._enabled = enabled
        if enabled:
            self.last_error = ""
            self._say("[autopilot] ON（TTC→停 / 横向→转 / freespace→前进）")
        else:
            self.release()
            self._say("[autopilot] OFF（轴已归零）")
        if not enabled:
            self._notify_move(False)
            self._turn_started = None
            self._turn_locked = False
            self.last_action = "stop"
            self.last_reason = "disabled"
        elif changed:
            self.last_action = "waiting"
            self.last_reason = "enabled"
        return self.status()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="autopilot", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._notify_move(False)
        self.release()
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None

    def release(self) -> None:
        """把两个轴显式归零（VRChat 是按住语义）。"""
        try:
            from . import osc

            osc.send("/input/Vertical", 0.0, host=self.osc_host, port=self.osc_port)
            osc.send("/input/LookHorizontal", 0.0, host=self.osc_host, port=self.osc_port)
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)
        self._vertical = 0.0
        self._look = 0.0
        self._last_sent = (None, None)
        with self._lock:
            self._last_sent = (None, None)

    def status(self) -> dict:
        with self._lock:
            enabled = self._enabled
        return {
            "enabled": enabled,
            "running": bool(self._thread and self._thread.is_alive()),
            "action": self.last_action,
            "reason": self.last_reason,
            "axes": {"Vertical": round(self._vertical, 3),
                     "LookHorizontal": round(self._look, 3)},
            "ticks": self.ticks,
            "last_error": self.last_error,
            "tick_hz": float(_get(self.cfg, "tick_hz", 10.0)),
            "thresholds": {
                "ttc_stop": float(_get(self.cfg, "ttc_stop", 1.2)),
                "lateral_turn": float(_get(self.cfg, "lateral_turn", 0.3)),
                "free_forward": float(_get(self.cfg, "free_forward", 0.45)),
                "forward_speed": float(_get(self.cfg, "forward_speed", 0.6)),
                "turn_speed": float(_get(self.cfg, "turn_speed", 0.5)),
                "turn_sign": float(_get(self.cfg, "turn_sign", 1.0)),
                "stale_seconds": float(_get(self.cfg, "stale_seconds", 0.8)),
                "max_turn_seconds": float(_get(self.cfg, "max_turn_seconds", 2.5)),
            },
        }

    # ── 内部 ─────────────────────────────────────────────────

    def _loop(self) -> None:
        while not self._stop.is_set():
            ticks_hz = max(1.0, float(_get(self.cfg, "tick_hz", 10.0)))
            interval = 1.0 / ticks_hz
            t0 = time.perf_counter()
            if self.enabled:
                try:
                    perception = self.provider() if callable(self.provider) else None
                    d = decide(perception, self.cfg)
                    self._apply(d)
                except Exception as exc:  # noqa: BLE001
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    self._apply({"vertical": 0.0, "look": 0.0,
                                 "action": "stop", "reason": "exception"})
            elapsed = time.perf_counter() - t0
            if elapsed < interval:
                self._stop.wait(interval - elapsed)

    def _apply(self, decision: dict) -> None:
        # 连续原地转向限时：自由空间启发式在纹理/开阔场景里可能一直"还有更空的一边"，
        # 不设上限会原地转圈；超时直接停车，等人/下次感知再判断。
        action = str(decision.get("action") or "stop")
        max_turn = float(_get(self.cfg, "max_turn_seconds", 2.5))
        if action in ("turn_right", "turn_left", "turn_free"):
            now = time.time()
            if self._turn_locked:
                decision = {"vertical": 0.0, "look": 0.0, "action": "stop",
                            "reason": "turn_locked"}
            elif self._turn_started is None:
                self._turn_started = now
            elif max_turn > 0 and now - self._turn_started > max_turn:
                decision = {"vertical": 0.0, "look": 0.0, "action": "stop",
                            "reason": f"turn_timeout>{max_turn:.1f}s"}
                self._turn_started = None
                self._turn_locked = True
        else:
            self._turn_started = None
            if action == "forward":
                self._turn_locked = False
        vertical = float(decision.get("vertical", 0.0) or 0.0)
        look = float(decision.get("look", 0.0) or 0.0)
        self.ticks += 1
        self.last_action = str(decision.get("action") or "stop")
        self.last_reason = str(decision.get("reason") or "")
        self.last_decision = decision
        # 仅在真正前进时让 ActionRunner 播走路步态（转向/停止不播）
        self._notify_move(vertical > 0.05)
        try:
            from . import osc

            osc.send("/input/Vertical", vertical, host=self.osc_host, port=self.osc_port)
            osc.send("/input/LookHorizontal", look, host=self.osc_host, port=self.osc_port)
            self._vertical = vertical
            self._look = look
            self.last_error = ""
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)
            self.release()

    def _notify_move(self, moving: bool) -> None:
        if moving == self._moving_gait:
            return
        if callable(self._on_move):
            try:
                ok = self._on_move(bool(moving))
                # 开始走路时若动作队列正忙，回调会返回 False；不要记成已切换，下一 tick 重试
                if moving and ok is False:
                    return
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"on_move_failed: {exc}"
                if moving:
                    return
        self._moving_gait = moving

    def _say(self, line: str) -> None:
        if self._log:
            self._log(line)
