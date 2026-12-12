"""画面里的目标框检测。

现在只有 cv2 自带的 HOG 人形检测器（离线、无需下载模型），够用来找"主人"。
以后要更准可以换成 YOLO ONNX（onnxruntime 已装）。
"""

from __future__ import annotations

import cv2
import numpy as np


class PersonDetector:
    name = "hog-person"

    def __init__(self, scale: float = 1.05, min_w: int = 40, min_h: int = 80) -> None:
        self.hog = cv2.HOGDescriptor()
        self.hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())
        self.scale = scale
        self.min_w = min_w
        self.min_h = min_h

    def detect(self, frame: np.ndarray) -> list[tuple[int, int, int, int]]:
        """返回 [(x1,y1,x2,y2), ...]，按面积从大到小。"""
        if frame is None or frame.size == 0:
            return []
        img = frame
        if img.dtype != np.uint8:
            img = img.astype(np.uint8)
        if img.ndim == 2:
            img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
        elif img.ndim == 3 and img.shape[2] == 4:
            img = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
        img = np.ascontiguousarray(img)

        rects, weights = self.hog.detectMultiScale(
            img, winStride=(4, 4), padding=(8, 8), scale=self.scale)
        out: list[tuple[int, int, int, int]] = []
        for (x, y, w, h) in rects:
            if w < self.min_w or h < self.min_h:
                continue
            out.append((int(x), int(y), int(x + w), int(y + h)))
        out.sort(key=lambda b: (b[2] - b[0]) * (b[3] - b[1]), reverse=True)
        return out


_DETECTOR: PersonDetector | None = None


def get_person_detector() -> PersonDetector:
    global _DETECTOR
    if _DETECTOR is None:
        _DETECTOR = PersonDetector()
    return _DETECTOR
