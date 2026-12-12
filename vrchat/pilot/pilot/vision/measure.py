"""把画面里的一个像素（通常是目标与地面接触点）反算成世界坐标。

原理：从相机中心过该像素发一条射线，与地面平面 y=0 求交。
相机姿态直接取 pilot 里 HMD 的 pos/yaw/pitch/roll。

不需要深度相机、不需要 ML；前提是目标能看到脚底、地面基本水平。
"""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass
class Camera:
    width: int
    height: int
    vfov_deg: float
    pos: tuple[float, float, float]   # HMD 世界坐标（米）
    yaw_deg: float                    # 0 = 朝 -z
    pitch_deg: float                  # 负 = 低头
    roll_deg: float = 0.0
    floor_y: float = 0.0              # 地面高度

    @property
    def focal(self) -> float:
        """焦距（像素），由垂直 FOV 与画面高度得出。"""
        return (self.height / 2.0) / math.tan(math.radians(self.vfov_deg) / 2.0)


def _rotate(vec, yaw_deg: float, pitch_deg: float, roll_deg: float):
    """绕 Y(yaw) → X(pitch) → Z(roll) 旋转向量（右手系）。"""
    x, y, z = vec
    cy, sy = math.cos(math.radians(yaw_deg)), math.sin(math.radians(yaw_deg))
    cp, sp = math.cos(math.radians(pitch_deg)), math.sin(math.radians(pitch_deg))
    cr, sr = math.cos(math.radians(roll_deg)), math.sin(math.radians(roll_deg))

    # roll (Z)
    x, y = x * cr - y * sr, x * sr + y * cr
    # pitch (X)
    y, z = y * cp - z * sp, y * sp + z * cp
    # yaw (Y)
    x, z = x * cy + z * sy, -x * sy + z * cy
    return (x, y, z)


def pixel_to_ground(cam: Camera, u: float, v: float) -> dict | None:
    """像素 (u,v) → 地面交点。返回世界坐标与相对相机的距离；射线朝上时返回 None。"""
    f = cam.focal
    # 相机坐标系：+x 右，+y 上，-z 前
    x_c = (u - cam.width / 2.0) / f
    y_c = (cam.height / 2.0 - v) / f
    z_c = -1.0
    norm = math.sqrt(x_c * x_c + y_c * y_c + z_c * z_c)
    d_cam = (x_c / norm, y_c / norm, z_c / norm)

    d_world = _rotate(d_cam, cam.yaw_deg, cam.pitch_deg, cam.roll_deg)
    if abs(d_world[1]) < 1e-6:
        return None
    above = cam.pos[1] - cam.floor_y
    if d_world[1] >= 0:
        return None                      # 射线朝上，打不到地面
    t = -above / d_world[1]              # 沿射线到地面的参数
    if t <= 0:
        return None

    wx = cam.pos[0] + d_world[0] * t
    wy = cam.pos[1] + d_world[1] * t
    wz = cam.pos[2] + d_world[2] * t

    dx, dz = wx - cam.pos[0], wz - cam.pos[2]
    return {
        "world": [round(wx, 3), round(wy, 3), round(wz, 3)],
        "distance_m": round(math.hypot(dx, dz), 3),
        "forward_m": round(-dz * math.cos(math.radians(cam.yaw_deg)) + dx * math.sin(math.radians(cam.yaw_deg)), 3),
        "lateral_m": round(dx * math.cos(math.radians(cam.yaw_deg)) + dz * math.sin(math.radians(cam.yaw_deg)), 3),
        "ray_len": round(t, 3),
    }


def measure_bbox_bottom(cam: Camera, bbox) -> dict | None:
    """用目标框底边中点当作与地面接触点来测距。bbox = (x1,y1,x2,y2)。"""
    x1, y1, x2, y2 = bbox
    u = (x1 + x2) / 2.0
    v = float(y2)
    return pixel_to_ground(cam, u, v)
