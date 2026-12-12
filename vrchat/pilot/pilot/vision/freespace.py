"""自由空间 provider：画面下 1/3 分左中右，用边缘密度估计“能不能往那边走”。

比光流更便宜、更稳的兜底信号：走廊地面通常平坦少边缘，墙/家具边缘密集。
"""

from __future__ import annotations

import cv2
import numpy as np


class FreeSpaceProvider:
    name = "freespace"

    def __init__(self, rate_hz: float = 15.0, width: int = 320, height: int = 180,
                 density_scale: float = 0.06) -> None:
        self.rate_hz = rate_hz
        self.width = width
        self.height = height
        self.density_scale = density_scale

    def update(self, frame, ts: float) -> dict:
        small = cv2.resize(frame, (self.width, self.height), interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        edges = cv2.Canny(gray, 50, 150)

        top = int(self.height * 2 / 3)          # 只看下面 1/3
        band = edges[top:, :]
        if band.size == 0:
            return {}

        third = self.width // 3
        names = ("left", "center", "right")
        densities: dict[str, float] = {}
        for idx, name in enumerate(names):
            part = band[:, idx * third:(idx + 1) * third]
            densities[name] = float(np.count_nonzero(part)) / max(1, part.size)

        peak = max(densities.values()) if densities else 0.0
        free: dict[str, float] = {}
        for name, d in densities.items():
            # 绝对分：密度低于参考值就算可走
            absolute = float(np.clip(1.0 - d / self.density_scale, 0.0, 1.0))
            # 相对分：本帧内三块互相比（纹理密集场景下仍能区分哪边更空）
            relative = float(np.clip(1.0 - d / peak, 0.0, 1.0)) if peak > 1e-4 else 1.0
            free[name] = round(0.4 * absolute + 0.6 * relative, 3)

        prev = getattr(self, "_free", {})
        free = {
            k: round(0.7 * prev.get(k, v) + 0.3 * v, 3) if k in prev else v
            for k, v in free.items()
        }
        self._free = free
        return {"free": free}
