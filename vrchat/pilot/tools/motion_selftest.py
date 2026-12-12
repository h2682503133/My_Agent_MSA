#!/usr/bin/env python
"""S1 数据链自检：骨骼 → tracker → OSC（用假接收端验证地址/数值/时序）。

    python tools/motion_selftest.py
"""

from __future__ import annotations

import socket
import sys
import threading
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pilot import motion  # noqa: E402

PORT = 9101


def decode_osc_addr(data: bytes) -> str:
    end = data.find(b"\x00")
    return data[:end].decode("utf-8", "ignore")


def decode_floats(data: bytes) -> list[float]:
    # 跳过 address 和 type tag 两段字符串，剩下的按 float32 解析
    i = data.find(b"\x00")
    addr_end = i + (4 - i % 4)
    tag_end = data.find(b"\x00", addr_end)
    payload_start = tag_end + (4 - tag_end % 4)
    payload = data[payload_start:]
    return [float(x) for x in np.frombuffer(payload, dtype=">f4")]


def main() -> int:
    recv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    recv.bind(("127.0.0.1", PORT))
    recv.settimeout(0.2)
    packets: list[tuple[str, list[float]]] = []
    stop = threading.Event()

    def listen() -> None:
        while not stop.is_set():
            try:
                data, _ = recv.recvfrom(4096)
                packets.append((decode_osc_addr(data), decode_floats(data)))
            except socket.timeout:
                continue

    t = threading.Thread(target=listen, daemon=True)
    t.start()

    # 造 1 秒 30fps 的动作
    data = np.zeros((30, len(motion.DEFAULT_MAP), 3), dtype=np.float32)
    joints = list(motion.DEFAULT_MAP.keys())
    for i in range(30):
        data[i, :, 1] = 0.9 + i * 0.001     # 缓慢升高，便于验证数值连续
    m = motion.Motion(positions=data, rotations=np.zeros_like(data), joints=joints)

    t0 = time.perf_counter()
    frames = motion.play(m, fps=30, loop=False, host="127.0.0.1", port=PORT)
    elapsed = time.perf_counter() - t0
    time.sleep(0.3)
    stop.set()

    print(f"播放 {frames} 帧，耗时 {elapsed*1000:.0f} ms（理论 1000 ms）")
    print(f"收到 {len(packets)} 个包（理论 {frames*len(joints)*2} 个：位置+旋转）")

    assert frames == 30, "帧数不对"
    assert 900 <= elapsed * 1000 <= 1200, f"时序偏差过大: {elapsed*1000:.0f} ms"

    addrs = {a for a, _ in packets}
    for idx in motion.DEFAULT_MAP.values():
        assert f"/tracking/trackers/{idx}/position" in addrs, f"缺 tracker {idx} position"
        assert f"/tracking/trackers/{idx}/rotation" in addrs, f"缺 tracker {idx} rotation"

    # 取 hip 的第一帧和最后一帧，验证数值确实在变
    hip = [v for a, v in packets if a == "/tracking/trackers/1/position"]
    assert hip, "没收到 hip 位置"
    print(f"hip 首帧={hip[0]}  末帧={hip[-1]}")
    assert hip[-1][1] > hip[0][1], "数值没有变化"

    print("\nS1 数据链 OK：地址正确、按 30fps 推送、数值连续")
    return 0


if __name__ == "__main__":
    sys.exit(main())
