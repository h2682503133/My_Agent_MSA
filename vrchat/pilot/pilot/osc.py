"""OSC 编解码与发送（纯标准库），以及从 OSCQuery 读取 AngularY。"""

from __future__ import annotations

import json
import socket
import struct
import urllib.request

_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)


def _pad(data: bytes) -> bytes:
    rem = len(data) % 4
    return data + (b"\x00" * (4 - rem) if rem else b"")


def _osc_string(text: str) -> bytes:
    return _pad(text.encode("utf-8") + b"\x00")


def encode(address: str, *args) -> bytes:
    tags = ","
    payload = b""
    for arg in args:
        if isinstance(arg, bool):
            tags += "T" if arg else "F"
            continue
        if isinstance(arg, int):
            tags += "i"
            payload += struct.pack(">i", arg)
        elif isinstance(arg, float):
            tags += "f"
            payload += struct.pack(">f", arg)
        elif isinstance(arg, str):
            tags += "s"
            payload += _osc_string(arg)
        else:
            raise TypeError(f"不支持的 OSC 参数类型: {type(arg)!r}")
    return _osc_string(address) + _osc_string(tags) + payload


def send(address: str, *args, host: str = "127.0.0.1", port: int = 9000) -> None:
    _sock.sendto(encode(address, *args), (host, port))


def hold(address: str, value: float, seconds: float, host: str = "127.0.0.1",
         port: int = 9000, interval: float = 0.016) -> float:
    """按住某个轴 value 秒，然后松手。返回实际耗时（秒）。"""
    import time

    t0 = time.perf_counter()
    while time.perf_counter() - t0 < seconds:
        send(address, float(value), host=host, port=port)
        time.sleep(interval)
    send(address, 0.0, host=host, port=port)
    return time.perf_counter() - t0


def discover_query_port(pid: int, timeout: float = 0.4) -> int:
    """VRChat 的 OSCQuery HTTP 端口是动态的：从它监听的 TCP 端口里探出来。"""
    from . import win32

    for port in win32.list_listen_ports(pid):
        if port <= 0:
            continue
        try:
            if read_param("AngularY", port=port, timeout=timeout) is not None:
                return port
        except Exception:
            continue
    return 0


def oscquery_ok(port: int, host: str = "127.0.0.1", timeout: float = 1.5) -> bool:
    """这个端口是不是 OSCQuery（HTTP 200 且返回的是节点树）。

    不能用 read_node("/") 判断：根节点**没有 VALUE 字段**，永远返回 None。
    """
    url = f"http://{host}:{port}/"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as resp:
            if resp.status != 200:
                return False
            head = resp.read(400).decode("utf-8", "replace")
        return "FULL_PATH" in head or "CONTENTS" in head or "DESCRIPTION" in head
    except Exception:
        return False


def read_node(path: str, host: str = "127.0.0.1", port: int = 63931,
              timeout: float = 2.0):
    """读一个 OSCQuery 节点的 VALUE（任意节点，不只是 avatar 参数）。"""
    path = path if path.startswith("/") else "/" + path
    url = f"http://{host}:{port}{path}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as resp:
            data = json.load(resp)
        value = data.get("VALUE")
        return value[0] if isinstance(value, list) and value else None
    except Exception:
        return None


def read_param(name: str, host: str = "127.0.0.1", port: int = 63931,
               timeout: float = 2.0) -> float | None:
    """从 VRChat 的 OSCQuery 读一个 avatar 参数（例如 AngularY）。"""
    url = f"http://{host}:{port}/avatar/parameters/{name}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as resp:
            data = json.load(resp)
        value = (data.get("VALUE") or [None])[0]
        return float(value) if isinstance(value, (int, float)) else None
    except Exception:
        return None
