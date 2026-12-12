"""感知层：provider 注册与合并。"""

from __future__ import annotations

from .base import Aggregator, Perception, Provider
from .flow import FlowProvider
from .freespace import FreeSpaceProvider
from .horizon import HorizonProvider

__all__ = [
    "Aggregator",
    "Perception",
    "Provider",
    "FlowProvider",
    "HorizonProvider",
    "FreeSpaceProvider",
    "build_aggregator",
]


def build_aggregator(vision_cfg, probe=None) -> Aggregator:
    """按配置注册 provider；缺 opencv 时抛 ImportError 由上层降级。"""
    agg = Aggregator()
    providers_cfg = getattr(vision_cfg, "providers", {}) or {}

    if (providers_cfg.get("flow") or {}).get("enabled", True):
        agg.register(FlowProvider(rate_hz=vision_cfg.fps,
                                  width=vision_cfg.width,
                                  height=vision_cfg.height,
                                  probe=probe))
    if (providers_cfg.get("horizon") or {}).get("enabled", True):
        agg.register(HorizonProvider(rate_hz=max(1.0, vision_cfg.fps * 0.66),
                                     width=160, height=90,
                                     vfov_deg=vision_cfg.vfov_deg))
    if (providers_cfg.get("freespace") or {}).get("enabled", True):
        agg.register(FreeSpaceProvider(rate_hz=vision_cfg.fps,
                                       width=vision_cfg.width,
                                       height=vision_cfg.height))
    return agg
