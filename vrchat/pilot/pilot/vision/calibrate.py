"""焦距标定：用"自己移动已知距离"作为标尺反解 f。

做法：同一个目标（木桩）的脚底像素 v1、v2，两次观察间隔已知位移 delta_m。
      对候选 f 用同一套射线数学算距离 d1(f)、d2(f)，二分搜索使 d1 - d2 = delta_m。
不需要知道木桩的真实距离。
"""

from __future__ import annotations

import math

from .measure import Camera, pixel_to_ground


def _with_focal(cam: Camera, focal: float) -> Camera:
    vfov = 2.0 * math.degrees(math.atan((cam.height / 2.0) / max(1e-6, focal)))
    return Camera(
        width=cam.width,
        height=cam.height,
        vfov_deg=vfov,
        pos=cam.pos,
        yaw_deg=cam.yaw_deg,
        pitch_deg=cam.pitch_deg,
        roll_deg=cam.roll_deg,
        floor_y=cam.floor_y,
    )


def solve_focal(cam: Camera, u: float, v1: float, v2: float, delta_m: float,
                lo: float = 200.0, hi: float = 6000.0, iters: int = 60) -> dict:
    """反解焦距。返回 {focal_px, vfov_deg, d1_m, d2_m, err_m}。"""

    def diff(focal: float) -> tuple[float, float, float]:
        c = _with_focal(cam, focal)
        r1 = pixel_to_ground(c, u, v1)
        r2 = pixel_to_ground(c, u, v2)
        if r1 is None or r2 is None:
            return float('inf'), 0.0, 0.0
        return (r1["distance_m"] - r2["distance_m"]) - delta_m, r1["distance_m"], r2["distance_m"]

    # d(f) 随 f 单调增，差值也单调，二分即可
    a, b = lo, hi
    best = None
    for _ in range(iters):
        mid = (a + b) / 2.0
        err, d1, d2 = diff(mid)
        best = (mid, err, d1, d2)
        if abs(err) < 1e-3:
            break
        if err > 0:
            b = mid
        else:
            a = mid

    if best is None:
        raise RuntimeError('标定失败：射线没有落在地面上')

    focal, err, d1, d2 = best
    return {
        "focal_px": round(focal, 1),
        "vfov_deg": round(2.0 * math.degrees(math.atan((cam.height / 2.0) / focal)), 2),
        "d1_m": round(d1, 3),
        "d2_m": round(d2, 3),
        "err_m": round(err, 4),
    }

def solve_focal_from_distance(cam, u: float, v: float, distance_m: float,
                              lo: float = 200.0, hi: float = 6000.0, iters: int = 60) -> dict:
    """已知目标真实距离时反解焦距（用控制器触碰目标即可拿到真值）。"""
    a, b = lo, hi
    best = None
    for _ in range(iters):
        mid = (a + b) / 2.0
        c = _with_focal(cam, mid)
        r = pixel_to_ground(c, u, v)
        if r is None:
            b = mid
            continue
        d = r['distance_m']
        best = (mid, d)
        if abs(d - distance_m) < 1e-3:
            break
        if d > distance_m:
            a = mid
        else:
            b = mid
    if best is None:
        raise RuntimeError('标定失败：射线没落到地面')
    focal, d = best
    return {
        'focal_px': round(focal, 1),
        'vfov_deg': round(2.0 * math.degrees(math.atan((cam.height / 2.0) / focal)), 2),
        'measured_m': round(d, 3),
        'target_m': round(distance_m, 3),
        'err_m': round(d - distance_m, 4),
    }
