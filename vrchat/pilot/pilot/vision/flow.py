"""光流 provider：稠密光流 → 发散度(TTC) + 横向偏差。

无需训练，纯几何：
  - divergence > 0  → 场景在放大 → 正在逼近障碍 → TTC ≈ 1/div
  - 左右两半平均水平位移之差 → 横向偏差（走廊居中用）
"""

from __future__ import annotations

import cv2
import numpy as np


class FlowProvider:
    name = "flow"

    def __init__(self, rate_hz: float = 15.0, width: int = 320, height: int = 180,
                 probe=None) -> None:
        self.rate_hz = rate_hz
        self.width = width
        self.height = height
        self._prev: np.ndarray | None = None
        self._dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_FAST)
        # probe() -> (速度 m/s, 角速度 °/s)：用来判断“是真的在动”还是场景噪声
        self._probe = probe
        self._noise = 0.0
        self._last_probe = 0.0
        # 有 probe 时按真实速度判断是否在动；离线（没有 probe）时按画面自己判断
        self._moving = probe is None

    @staticmethod
    def _to_gray(frame) -> np.ndarray:
        return cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)

    def update(self, frame, ts: float) -> dict:
        small = cv2.resize(frame, (self.width, self.height), interpolation=cv2.INTER_AREA)
        gray = self._to_gray(small)

        if self._prev is None:
            self._prev = gray
            return {}

        flow = self._dis.calc(self._prev, gray, None)
        self._prev = gray

        h, w = gray.shape[:2]
        # 只看中央区域：避开顶部 UI 图标、底部自己的手、左右边缘
        y0, y1 = int(h * 0.28), int(h * 0.80)
        x0, x1 = int(w * 0.22), int(w * 0.78)
        roi = flow[y0:y1, x0:x1]

        du = cv2.Sobel(roi[..., 0], cv2.CV_32F, 1, 0, ksize=3) / 8.0
        dv = cv2.Sobel(roi[..., 1], cv2.CV_32F, 0, 1, ksize=3) / 8.0
        div_field = du + dv

        # 分成 4×4 块：只有“多数块都在扩张”才算真的在逼近，
        # 单个粒子/烛光只会让一两块乱跳。
        gh, gw = div_field.shape
        cells = []
        for gy in range(4):
            for gx in range(4):
                block = div_field[gy * gh // 4:(gy + 1) * gh // 4,
                                  gx * gw // 4:(gx + 1) * gw // 4]
                if block.size:
                    cells.append(float(np.median(block)))

        positive = [c for c in cells if c > 0.001]
        divergence = float(np.median(positive)) if positive else 0.0
        mean_flow = float(np.mean(np.abs(flow)))

        # 每秒探一次速度：静止时把当前发散度当噪声基线，避免“站着也报 TTC”。
        # 探测不可用（桌面模式/OSCQuery 没有 avatar 节点）时退化为纯画面运动判断。
        now = ts
        if self._probe is not None and now - self._last_probe > 1.0:
            self._last_probe = now
            try:
                speed, angular = self._probe()
                if speed is None and angular is None:
                    self._moving = mean_flow > 0.05
                else:
                    self._moving = speed > 0.05 or abs(angular) > 2.0
            except Exception:
                self._moving = mean_flow > 0.05
        elif self._probe is None:
            self._moving = mean_flow > 0.05
        if not self._moving:
            self._noise = 0.9 * self._noise + 0.1 * divergence

        ttc = None
        effective = divergence - self._noise
        min_pos = max(2, int(len(cells) * 0.15))
        if (self._moving and len(cells) >= 8
                and len(positive) >= min_pos
                and effective > max(0.0015, self._noise)):
            ttc = round(min(999.0, 1.0 / (effective * max(1.0, self.rate_hz))), 2)

        # TTC 做中值平滑，抑制单帧抖动；一旦静止就清空历史，
        # 否则上次移动留下的 TTC 会永久残留，autopilot 停一次就再也起不来。
        history = getattr(self, "_ttc_hist", [])
        if not self._moving:
            history = []
        elif ttc is not None:
            history.append(ttc)
            history = history[-5:]
        self._ttc_hist = history
        if history:
            ttc = round(float(np.median(history)), 2)
        else:
            ttc = None

        half = w // 2
        u = flow[..., 0]
        left = float(np.median(u[y0:y1, x0:half]))
        right = float(np.median(u[y0:y1, half:x1]))
        bias = (left - right) / max(1.0, w * 0.02)
        bias = float(np.clip(bias, -1.0, 1.0))

        prev_bias = getattr(self, "_bias", 0.0)
        bias = round(0.7 * prev_bias + 0.3 * bias, 3)
        self._bias = bias

        return {"ttc": ttc, "lateral_bias": round(bias, 3)}
