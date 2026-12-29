"""一条命令完成 VRChat FBT 校准（AI 侧 VR）。

为什么需要它：
  VRChat 每次启动都回到 3 点 IK（官方 IK 2.0 行为），必须手动点一次「校准」
  才会启用 8 点全身追踪。校准数据本身是持久的，只有"启用动作"按会话。

已验证的流程（2026-12-13，1600x900 与 1123x649 都成立）：
  1. jitter=0，摆 T-pose 作基准
  2. OSC 开菜单
  3. 头低 15°（pitch -23），让底部按钮行进画面
  4. 右手移到瞄准位 (0.07,1.28,-0.38) yaw142 pitch-18 roll90 —— 手必须靠近菜单，
     离太远激光不出现也不交互（这是最贵的一课）
  5. 按扳机点「校准」
  6. 立刻切回 T-pose（VRChat 用这个姿态采样）
  7. 双手扳机同时按 = 校准确认手势
  8. 读 TrackingType：3=未启用，6=已启用

注意顺序：**不能保持 T-pose 去点校准**——手在体侧够不到按钮。
必须"先点、后立刻切 T-pose"。

用法：
    python tools/vr_calibrate.py              # 校准一次并验证
    python tools/vr_calibrate.py --retries 4  # 失败重试
    python tools/vr_calibrate.py --keep-menu  # 结束后不恢复头部/抖动
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pilot import osc  # noqa: E402

BASE = "http://127.0.0.1:5401"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
OSC_PORT = 9010

# 瞄准用的姿态（实测能命中「校准」按钮）
AIM_HAND = dict(hand="right", pos=[0.07, 1.28, -0.38], yaw=142.0, pitch=-18.0, roll=90.0)
AIM_HMD = dict(pos=[0.0, 1.6, 0.0], yaw=0.0, pitch=-23.0, roll=0.0)


def post(path: str, body: dict) -> dict:
    req = urllib.request.Request(
        BASE + path, data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with OPENER.open(req, timeout=8) as r:
        return json.loads(r.read())


def get(path: str) -> dict:
    with OPENER.open(BASE + path, timeout=8) as r:
        return json.loads(r.read())


def capture():
    import cv2
    import numpy as np

    with OPENER.open(BASE + "/capture", timeout=10) as r:
        data = r.read()
    return cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)


def menu_open(img) -> bool:
    """主菜单面板是一块深色卡片；用深色占比判断是否打开。

    区域按画面比例取，兼容 1123x649 / 1600x900 / 1280x720。
    """
    h, w = img.shape[:2]
    reg = img[int(h * 0.17):int(h * 0.70), int(w * 0.32):int(w * 0.68)]
    return float(reg.mean()) < 70


def tracking_type() -> list | None:
    try:
        port = get("/avatar")["keeper"]["query_port"]
        if not port:
            return None
        with OPENER.open(f"http://127.0.0.1:{port}/avatar/parameters/TrackingType", timeout=6) as r:
            return json.loads(r.read()).get("VALUE")
    except Exception:
        return None


def apply_tpose() -> None:
    t = json.loads((ROOT / "poses" / "tpose.json").read_text(encoding="utf-8-sig"))
    post("/pose/trackers", {"positions": t["trackers"],
                            "rotations": {str(i): [1, 0, 0, 0] for i in range(8)}})
    for hand, c in t["controllers"].items():
        post("/controller/pose", {"hand": hand, "pos": c["pos"], "yaw": c["yaw"],
                                  "pitch": c["pitch"], "roll": c["roll"]})
    post("/pose/hmd", {"pos": t["hmd"]["pos"], "yaw": t["hmd"]["yaw"],
                       "pitch": t["hmd"]["pitch"], "roll": t["hmd"]["roll"]})


def open_menu(timeout: float = 12.0) -> bool:
    start = time.time()
    while time.time() - start < timeout:
        if menu_open(capture()):
            return True
        osc.send("/input/QuickMenuToggleRight", 1, host="127.0.0.1", port=OSC_PORT)
        time.sleep(0.5)
        osc.send("/input/QuickMenuToggleRight", 0, host="127.0.0.1", port=OSC_PORT)
        time.sleep(2.0)
    return menu_open(capture())


def both_triggers(value: float) -> None:
    for hand in ("left", "right"):
        post("/controller/trigger", {"hand": hand, "value": value})


def calibrate_once() -> bool:
    # 注意顺序：低头 / 开菜单 / 点校准 都要在 **摆 T-pose 之前**。
    # 因为 T-pose 里 HMD pitch 是 -12（平视），一摆上去头就抬了，菜单也跟着抬出去。
    print("→ 低头 15° + 开菜单（在摆 T-pose 之前）")
    post("/pose/hmd", AIM_HMD)
    time.sleep(0.8)
    if not open_menu():
        print("  ✗ 菜单没打开")
        return False

    print("→ 右手移到瞄准位")
    post("/controller/pose", AIM_HAND)
    time.sleep(1.3)

    print("→ 点「校准」")
    post("/controller/press", {"hand": "right", "button": "trigger_btn", "seconds": 0.2})

    print("→ 立刻摆 T-pose（校准采样用）")
    time.sleep(0.4)
    apply_tpose()
    time.sleep(0.8)

    print("→ 双手扳机同时按（确认手势）")
    both_triggers(1.0)
    time.sleep(0.4)
    both_triggers(0.0)
    time.sleep(2.5)

    tt = tracking_type()
    ok = bool(tt) and 6 in tt
    print(f"  TrackingType = {tt}  {'✓ 已启用' if ok else '✗ 未启用'}")
    return ok


def restore() -> None:
    post("/pose/jitter", {"scale": 1.0})
    post("/pose/hmd", {"pos": [0.0, 1.6, 0.0], "yaw": 0.0, "pitch": -8.0, "roll": 0.0})


def main() -> int:
    ap = argparse.ArgumentParser(description="VRChat FBT 一键校准")
    ap.add_argument("--retries", type=int, default=3)
    ap.add_argument("--keep-menu", action="store_true", help="结束后不恢复头部/抖动")
    ns = ap.parse_args()

    try:
        h = get("/health")
    except Exception:
        print("✗ pilot 没在跑（127.0.0.1:5401）")
        return 1
    print(f"pilot capture pid = {h['capture']['pid']}")

    post("/pose/jitter", {"scale": 0.0})
    ok = False
    for i in range(max(1, ns.retries)):
        print(f"\n=== 第 {i + 1}/{ns.retries} 次校准 ===")
        if calibrate_once():
            ok = True
            break
        print("  重试…")
        time.sleep(1.0)

    if not ns.keep_menu:
        restore()
    print("\n✅ 校准完成，FBT 已启用" if ok else "\n❌ 校准失败，检查菜单是否可见/手是否靠近菜单")
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
