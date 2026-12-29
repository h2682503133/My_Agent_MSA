"""从本地 VRChat 日志里识别账号 / 当前位置（避免把主人 ID 写死）。

为什么要它：
  · API `/auth/user` 有 friends，但没有可靠的 `location`；
    `POST /invite/{userId}` 又必须带当前 instanceId。
  · 主人 ID 也应该是「动态识别」而不是写死在配置里：
    主人那只 VRChat 占 `osc.owner_port`（默认 9000），
    它的日志里有 `post login checks for h268 (usr_...)`。

进程 → 日志：按进程启动时间匹配 `output_log_YYYY-MM-DD_HH-MM-SS.txt`
（VRChat 启动后几秒才写日志，所以文件名时间通常比进程启动晚 1~15 秒）。
"""

from __future__ import annotations

import datetime as _dt
import os
import re
import subprocess
from pathlib import Path

LOG_DIR = Path(os.environ.get("USERPROFILE", "")) / "AppData/LocalLow/VRChat/VRChat"

_RE_LOGIN = re.compile(r"post login checks for (.+?) \((usr_[0-9a-fA-F\-]+)\)")
_RE_DEST = re.compile(r"Destination set:\s*(\S+)")


def _process_start(pid: int) -> _dt.datetime | None:
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-Process -Id {pid} -EA 0).StartTime.ToString('yyyy-MM-dd HH:mm:ss')"],
            capture_output=True, text=True, timeout=8,
        )
        s = r.stdout.strip()
        if s:
            return _dt.datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
    except Exception:  # noqa: BLE001
        pass
    return None


def log_for_pid(pid: int, log_dir: Path | str | None = None) -> Path | None:
    """进程 → 它的 output_log 文件（按启动时间匹配，取最近的）。"""
    if not pid:
        return None
    d = Path(log_dir or LOG_DIR)
    if not d.is_dir():
        return None
    st = _process_start(pid)
    if st is None:
        return None
    best: tuple[Path, float] | None = None
    for f in d.glob("output_log_*.txt"):
        try:
            ts = _dt.datetime.strptime(f.stem[len("output_log_"):], "%Y-%m-%d_%H-%M-%S")
        except ValueError:
            continue
        delta = abs((ts - st).total_seconds())
        if delta <= 180 and (best is None or delta < best[1]):
            best = (f, delta)
    return best[0] if best else None


def _tail(path: Path, limit: int = 2_000_000) -> str:
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as fh:
            try:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - limit))
            except OSError:
                fh.seek(0)
            return fh.read()
    except OSError:
        return ""


def account_for_pid(pid: int) -> tuple[str, str]:
    """返回 (displayName, userId)；读不到返回 ("","")。"""
    path = log_for_pid(pid)
    if not path:
        return "", ""
    matches = _RE_LOGIN.findall(_tail(path))
    return matches[-1] if matches else ("", "")


def location_for_pid(pid: int) -> str:
    """返回当前实例串（wrld_...:xxxx~private(...)~region(xx)）；读不到返回 ""。"""
    path = log_for_pid(pid)
    if not path:
        return ""
    matches = _RE_DEST.findall(_tail(path))
    return matches[-1] if matches else ""


def owner_account(owner_port: int = 9000) -> tuple[str, str]:
    """从占 owner_port 的那只 VRChat 认出主人账号。"""
    try:
        from . import win32

        pid = win32.find_osc_owner_pid(int(owner_port or 0))
    except Exception:  # noqa: BLE001
        pid = 0
    if not pid:
        return "", ""
    return account_for_pid(pid)
