"""地平线 provider：Canny + Hough → 地平线 y → 俯仰角。

OSC 读不到相机俯仰角（只有 AngularY 偏航角速度），这条是抬头/低头唯一的反馈源。
约定：地平线在画面中心下方 → 相机在往上抬 → pitch 为正。
"""

from __future__ import annotations

import cv2
import numpy as np


class HorizonProvider:
    name = "horizon"

    def __init__(self, rate_hz: float = 10.0, width: int = 160, height: int = 90,
                 vfov_deg: float = 60.0) -> None:
        self.rate_hz = rate_hz
        self.width = width
        self.height = height
        self.vfov_deg = vfov_deg

    def update(self, frame, ts: float) -> dict:
        small = cv2.resize(frame, (self.width, self.height), interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        gray = cv2.GaussianBlur(gray, (3, 3), 0)
        edges = cv2.Canny(gray, 60, 160)
        # 顶部是菜单图标、底部是自己的手：都遮掉，避免地平线锁死在 UI 上
        edges[: int(self.height * 0.18), :] = 0
        edges[int(self.height * 0.82):, :] = 0

        lines = cv2.HoughLinesP(edges, 1, np.pi / 180, threshold=40,
                                minLineLength=int(self.width * 0.60), maxLineGap=6)
        if lines is None:
            return {}

        best_y = None
        best_len = 0
        for line in lines[:, 0]:
            x1, y1, x2, y2 = map(int, line)
            dx = x2 - x1
            if abs(dx) < 10:
                continue
            slope = (y2 - y1) / dx
            if abs(slope) > 0.27:      # 只认近水平线（约 15°）
                continue
            length = abs(dx)
            if length <= best_len:
                continue
            # 取该线在画面中心 x 处的 y
            cx = self.width / 2
            y_at_center = y1 + slope * (cx - x1)
            best_len = length
            best_y = y_at_center

        if best_y is None:
            return {}

        half = self.height / 2.0
        pitch = (best_y - half) / half * (self.vfov_deg / 2.0)
        pitch = float(np.clip(pitch, -60.0, 60.0))

        # 时间平滑 + 单帧跳变保护（防止在两面墙之间来回锁）
        prev = getattr(self, "_pitch", None)
        if prev is not None and abs(pitch - prev) > 25:
            return {}
        smoothed = pitch if prev is None else 0.7 * prev + 0.3 * pitch
        self._pitch = smoothed
        return {"pitch_deg": round(float(smoothed), 1)}
