"""感知层接口：决策层只认 Perception，字段由各 provider 填。

以后接 YOLO 只需再加一个 provider，决策逻辑不用改。
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol


@dataclass
class Perception:
    ts: float = 0.0
    ttc: float | None = None           # 时间碰撞（秒），越小越危险
    lateral_bias: float = 0.0          # -1 左 … +1 右
    pitch_deg: float | None = None     # 上为正
    free: dict[str, float] = field(default_factory=dict)   # {"left":0.8,...}
    detections: list[dict[str, Any]] = field(default_factory=list)  # 预留：YOLO

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class Provider(Protocol):
    name: str
    rate_hz: float

    def update(self, frame, ts: float) -> dict[str, Any]:
        """frame 是 BGR ndarray；返回要合并进 Perception 的字段。"""


class Aggregator:
    """按各自频率调用 provider，合并结果并记录字段新鲜度。"""

    def __init__(self) -> None:
        self.perception = Perception()
        self.providers: list[Provider] = []
        self._last_run: dict[str, float] = {}
        self.timings: dict[str, float] = {}
        self.errors: dict[str, str] = {}

    def register(self, provider: Provider) -> None:
        self.providers.append(provider)

    def step(self, frame) -> Perception:
        now = time.time()
        merged: dict[str, Any] = {}

        for provider in self.providers:
            interval = 1.0 / max(0.1, provider.rate_hz)
            last = self._last_run.get(provider.name, 0.0)
            if now - last < interval:
                continue
            self._last_run[provider.name] = now
            t0 = time.perf_counter()
            try:
                merged.update(provider.update(frame, now) or {})
                self.errors.pop(provider.name, None)
            except Exception as exc:  # noqa: BLE001
                self.errors[provider.name] = str(exc)
            finally:
                self.timings[provider.name] = round((time.perf_counter() - t0) * 1000, 2)

        for key, value in merged.items():
            setattr(self.perception, key, value)
        self.perception.ts = now
        return self.perception

    def status(self) -> dict[str, Any]:
        return {
            "providers": [{"name": p.name, "rate_hz": p.rate_hz} for p in self.providers],
            "timings_ms": dict(self.timings),
            "errors": dict(self.errors),
        }
