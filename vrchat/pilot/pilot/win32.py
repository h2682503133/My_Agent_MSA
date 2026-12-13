"""Win32 相关：DPI 声明、窗口枚举、PrintWindow 抓帧、OSC 端口持有者识别。

只用 ctypes，不依赖 pywin32。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
from dataclasses import dataclass

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
iphlpapi = ctypes.WinDLL("iphlpapi", use_last_error=True)

PW_RENDERFULLCONTENT = 0x00000002
SRCCOPY = 0x00CC0020
DIB_RGB_COLORS = 0

_dpi_done = False


def ensure_dpi_aware() -> bool:
    """必须在创建窗口/取尺寸之前调用，否则 GetClientRect 返回逻辑像素。"""
    global _dpi_done
    if _dpi_done:
        return True
    try:
        # -4 = PER_MONITOR_AWARE_V2
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            _dpi_done = True
            return True
    except Exception:
        pass
    try:
        if user32.SetProcessDPIAware():
            _dpi_done = True
            return True
    except Exception:
        pass
    return False


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD),
        ("biWidth", wt.LONG),
        ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD),
        ("biBitCount", wt.WORD),
        ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD),
        ("biXPelsPerMeter", wt.LONG),
        ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD),
        ("biClrImportant", wt.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


class MIB_UDPROW_OWNER_PID(ctypes.Structure):
    _fields_ = [
        ("dwLocalAddr", wt.DWORD),
        ("dwLocalPort", wt.DWORD),
        ("dwOwningPid", wt.DWORD),
    ]


@dataclass
class WindowInfo:
    pid: int
    hwnd: int
    width: int
    height: int
    title: str


def _owner_pid_via_netstat(port: int) -> int:
    """用 netstat 解析 UDP 端口持有者。

    iphlpapi 的 UDP 表分 IPv4/IPv6 两张（行结构还不同），双栈绑定时容易漏；
    这里直接用 netstat 文本，跨语言环境也能解析，且只在启动/重连时调用。
    """
    import re
    import subprocess

    try:
        out = subprocess.run(
            ["netstat", "-ano", "-p", "UDP"],
            capture_output=True, text=True, timeout=5,
            encoding="utf-8", errors="ignore",
        ).stdout
    except Exception:
        return 0

    pattern = re.compile(r":(\d+)\s+\S+\s+(\d+)\s*$")
    for line in out.splitlines():
        m = pattern.search(line.strip())
        if not m:
            continue
        if int(m.group(1)) == int(port):
            return int(m.group(2))
    return 0


def _owner_pid_via_iphlpapi(port: int) -> int:
    try:
        size = ctypes.c_ulong(0)
        iphlpapi.GetExtendedUdpTable(None, ctypes.byref(size), False, 2, 1, 0)
        if size.value <= 0:
            return 0
        buf = ctypes.create_string_buffer(size.value)
        ret = iphlpapi.GetExtendedUdpTable(buf, ctypes.byref(size), False, 2, 1, 0)
        if ret != 0:
            return 0
        count = ctypes.cast(buf, ctypes.POINTER(ctypes.c_int))[0]
        row_size = ctypes.sizeof(MIB_UDPROW_OWNER_PID)
        base = ctypes.addressof(buf) + 4
        for i in range(count):
            row = MIB_UDPROW_OWNER_PID.from_address(base + i * row_size)
            local_port = ((row.dwLocalPort & 0xFF) << 8) | ((row.dwLocalPort >> 8) & 0xFF)
            if local_port == port and row.dwOwningPid:
                return int(row.dwOwningPid)
    except Exception:
        return 0
    return 0


def find_osc_owner_pid(port: int = 9000) -> int:
    """谁在监听这个 UDP 端口 —— 多开时用来认“AI 那只”VRChat。"""
    pid = _owner_pid_via_netstat(port)
    if pid:
        return pid
    return _owner_pid_via_iphlpapi(port)


def list_listen_ports(pid: int) -> list[int]:
    """某进程正在监听的 TCP 端口（用于找 VRChat 的 OSCQuery HTTP 端口）。"""
    import re
    import subprocess

    if not pid:
        return []
    try:
        out = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True, text=True, timeout=5,
            encoding="utf-8", errors="ignore",
        ).stdout
    except Exception:
        return []

    ports: list[int] = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[-1] != str(pid):
            continue
        if "LISTEN" not in line.upper():
            continue
        m = re.search(r":(\d+)$", parts[1])
        if m:
            ports.append(int(m.group(1)))
    return ports


def _window_title(hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


# ── 进程名（判断"这是不是 VRChat"的权威依据）──────────────────
# 不能用窗口标题：浏览器标签里出现 "vrchat" 就会被误判（实测踩过：
# Edge 标题「限制查看 vrchat 文件夹内容 — DeepSeek Harness」被当成了 VRChat）。

TH32CS_SNAPPROCESS = 0x00000002

# process_exe_names 的缓存：(采样时刻, {pid: exe})
_EXE_CACHE: tuple[float, dict[int, str]] = (0.0, {})


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("cntUsage", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_void_p),
        ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", wt.LONG),
        ("dwFlags", wt.DWORD),
        ("szExeFile", wt.WCHAR * 260),
    ]


def process_exe_names(ttl: float = 2.0) -> dict[int, str]:
    """pid → 可执行文件名（小写）。枚举失败返回空 dict。

    带 2 秒缓存：抓帧循环每帧都要判一次"这是不是 VRChat"，
    每次都拍进程快照太贵（原来按标题判就是因为这个便宜）。
    """
    global _EXE_CACHE
    import time as _time

    now = _time.monotonic()
    cached_at, cached = _EXE_CACHE
    if cached and (now - cached_at) < ttl:
        return cached

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    result: dict[int, str] = {}
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap in (0, None) or snap == ctypes.c_void_p(-1).value:
        return result
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            result[int(entry.th32ProcessID)] = entry.szExeFile.lower()
            ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
    except Exception:
        pass
    finally:
        kernel32.CloseHandle(snap)

    if result:
        _EXE_CACHE = (now, result)
    return result


def is_vrchat_exe(name: str) -> bool:
    return (name or "").lower() in ("vrchat.exe",)


def list_vrchat_windows() -> list[WindowInfo]:
    """枚举所有 VRChat 进程的可见主窗口。

    判定依据是**进程可执行名** `VRChat.exe`，不是窗口标题 —— 标题里带 "vrc"
    的浏览器/终端会被误判（实测 Edge 就中招过）。进程表拿不到时才退回标题匹配。
    """
    result: list[WindowInfo] = []
    exe_names = process_exe_names()
    if not exe_names:
        # 极端情况（进程快照被拒）：退回标题匹配，但只在确实拿不到进程表时
        exe_names = {}

    WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def _cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return True
        exe = exe_names.get(int(pid.value))
        if exe_names:
            if not is_vrchat_exe(exe):
                return True
        else:
            if "vrc" not in _window_title(hwnd).lower():
                return True
        rc = wt.RECT()
        if not user32.GetClientRect(hwnd, ctypes.byref(rc)):
            return True
        w, h = rc.right - rc.left, rc.bottom - rc.top
        if w <= 0 or h <= 0:
            return True
        result.append(WindowInfo(pid=int(pid.value), hwnd=int(hwnd), width=w, height=h,
                                 title=_window_title(hwnd)))
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    return result



def pick_window(pid: int) -> WindowInfo | None:
    """严格绑定：给了 pid 就只认它，找不到返回 None（不做“猜最大窗口”）。"""
    windows = list_vrchat_windows()
    if not windows:
        return None
    if pid:
        for w in windows:
            if w.pid == pid:
                return w
        return None
    return windows[0]


def list_vrchat_pids() -> list[int]:
    """所有「有窗口的」VRChat 进程 pid（去重，按枚举顺序）。"""
    pids: list[int] = []
    for w in list_vrchat_windows():
        if w.pid not in pids:
            pids.append(w.pid)
    return pids


def resolve_owner_pid(explicit: int = 0, ai_port: int = 9000,
                      owner_port: int = 0) -> tuple[int, str]:
    """认「主人那只」VRChat。

    两种认法，优先用精确的：

    1. **双端口（推荐）**：AI 实例用 `--osc=9010:127.0.0.1:9011` 单独占 9010，
       主人用默认 9000。此时 `owner_port=9000` 直接反查到主人，
       **启动顺序随便**，也不用排除法。
    2. **排除法**：主人那只没有 OSC（9000 被 AI 抢走）时，
       只能「所有 VRChat 的 pid − AI 的 pid」。

    返回 (pid, reason)，pid=0 表示认不出来。**永远不猜**：候选多于 1 个就返回 0。
    """
    if explicit:
        return int(explicit), "explicit"

    pids = list_vrchat_pids()

    if owner_port:
        owner = find_osc_owner_pid(owner_port)
        if owner and owner in pids:
            return owner, f"osc_port:{owner_port}"

    # 只有一只时直接判定，不必去查端口（netstat 是子进程，别每秒跑）
    if len(pids) < 2:
        return 0, f"owner_not_running(只有 {len(pids)} 只 VRChat 窗口: {pids})"
    ai_pid = find_osc_owner_pid(ai_port)
    others = [p for p in pids if p != ai_pid]
    if not ai_pid:
        return 0, f"no_ai_pid(port={ai_port} 无持有者, vrchat_pids={pids})"
    if len(others) == 1:
        return others[0], "exclude_ai"
    if not others:
        return 0, "owner_not_running(只有 AI 一只)"
    return 0, "ambiguous(" + ",".join(str(p) for p in others) + ")"


def resize_client(hwnd: int, width: int, height: int) -> bool:
    """把窗口客户区改成指定尺寸（位置不变、不激活，不改用户当前焦点）。"""
    try:
        SWP_NOZORDER, SWP_NOMOVE, SWP_NOACTIVATE = 0x0004, 0x0002, 0x0010
        GWL_STYLE = -16
        style = user32.GetWindowLongW(wt.HWND(hwnd), GWL_STYLE)
        rc = wt.RECT(0, 0, int(width), int(height))
        user32.AdjustWindowRectEx(ctypes.byref(rc), style, False, 0)
        return bool(user32.SetWindowPos(
            wt.HWND(hwnd), None, 0, 0,
            rc.right - rc.left, rc.bottom - rc.top,
            SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE,
        ))
    except Exception:
        return False


def capture_bgra(hwnd: int, width: int, height: int) -> bytes | None:
    """用 PrintWindow 抓窗口客户区（BGRA，自上而下）。"""
    hdc_screen = user32.GetDC(0)
    if not hdc_screen:
        return None
    mem_dc = gdi32.CreateCompatibleDC(hdc_screen)
    if not mem_dc:
        user32.ReleaseDC(0, hdc_screen)
        return None
    bmp = gdi32.CreateCompatibleBitmap(hdc_screen, width, height)
    if not bmp:
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(0, hdc_screen)
        return None

    old = gdi32.SelectObject(mem_dc, bmp)
    ok = user32.PrintWindow(hwnd, mem_dc, PW_RENDERFULLCONTENT)

    info = BITMAPINFO()
    info.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    info.bmiHeader.biWidth = width
    info.bmiHeader.biHeight = -height  # 负数 = 自上而下
    info.bmiHeader.biPlanes = 1
    info.bmiHeader.biBitCount = 32
    info.bmiHeader.biCompression = 0

    buf = ctypes.create_string_buffer(width * height * 4)
    lines = gdi32.GetDIBits(mem_dc, bmp, 0, height, buf, ctypes.byref(info), DIB_RGB_COLORS)

    gdi32.SelectObject(mem_dc, old)
    gdi32.DeleteObject(bmp)
    gdi32.DeleteDC(mem_dc)
    user32.ReleaseDC(0, hdc_screen)

    if not ok or lines == 0:
        return None
    return buf.raw


def is_mostly_black(data: bytes, threshold: int = 6) -> bool:
    """PrintWindow 偶发全黑：采样判断。"""
    if not data:
        return True
    step = max(4, len(data) // 4096 // 4 * 4)
    total = 0
    count = 0
    for i in range(0, len(data) - 4, step):
        b, g, r = data[i], data[i + 1], data[i + 2]
        total += (b + g + r) // 3
        count += 1
    return count > 0 and (total / count) < threshold
