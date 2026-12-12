#!/usr/bin/env python
"""感知层合成场景自检（不需要 VRChat）。

    python tools/selftest.py

验证三件事（方向性，不是精度）：
  1. 静态画面 → 不报 TTC；
  2. 画面前推（放大）→ TTC 变成有限值，且加速前进时更小；
  3. 地平线上下移动 → pitch 正负随之变化。
"""

from __future__ import annotations

import sys
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pilot.vision import FlowProvider, HorizonProvider  # noqa: E402


def zoom_scene(scale: float = 1.0, horizon_y: float = 0.5) -> np.ndarray:
    h, w = 360, 640
    base = np.zeros((h, w, 3), np.uint8)
    split = int(h * horizon_y)
    base[:split] = (60, 55, 50)
    base[split:] = (95, 95, 95)
    rng = np.random.default_rng(7)
    for _ in range(400):
        x, y = int(rng.integers(0, w)), int(rng.integers(0, h))
        cv2.circle(base, (x, y), int(rng.integers(2, 6)), (200, 200, 200), -1)
    cv2.line(base, (0, split), (w, split), (230, 230, 230), 3)
    m = cv2.getRotationMatrix2D((w / 2, h / 2), 0, scale)
    return cv2.warpAffine(base, m, (w, h))


def main() -> int:
    flow = FlowProvider(rate_hz=15, width=320, height=180)
    horizon = HorizonProvider(rate_hz=10, width=160, height=90, vfov_deg=60.0)

    flow.update(zoom_scene(1.0), 0.0)
    static = flow.update(zoom_scene(1.0), 0.1)
    print("静态          :", static)
    assert static.get("ttc") is None, "静态画面不该报 TTC"

    for i, z in enumerate([1.02, 1.04, 1.06, 1.08, 1.10]):
        moving = flow.update(zoom_scene(z), 0.2 + i * 0.07)
    print("缓慢前推      :", moving)
    assert moving.get("ttc") is not None, "前推应该有 TTC"

    for i, z in enumerate([1.0, 1.10, 1.20, 1.30, 1.40]):
        fast = flow.update(zoom_scene(z), 1.0 + i * 0.07)
    print("快速前推      :", fast)
    assert fast["ttc"] < moving["ttc"], "推得更快，TTC 应该更小"

    for hy, expect in ((0.5, 0), (0.62, +1), (0.38, -1)):
        got = horizon.update(zoom_scene(1.0, hy), 2.0)
        print(f"地平线 y={hy}  :", got)
        pitch = got.get("pitch_deg")
        assert pitch is not None, "应该能检测到地平线"
        if expect:
            assert pitch * expect > 0, f"地平线 y={hy} 时 pitch 符号不对"

    print("\nOK：感知方向性自检通过（精度需用真实画面校准）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
