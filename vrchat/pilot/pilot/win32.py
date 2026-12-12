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


def list_vrchat_windows() -> list[WindowInfo]:
    """枚举所有带窗口的 VRChat 进程。"""
    result: list[WindowInfo] = []

    WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def _cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return True
        title = _window_title(hwnd)
        if "vrc" not in title.lower():
            return True
        rc = wt.RECT()
        if not user32.GetClientRect(hwnd, ctypes.byref(rc)):
            return True
        w, h = rc.right - rc.left, rc.bottom - rc.top
        if w <= 0 or h <= 0:
            return True
        result.append(WindowInfo(pid=int(pid.value), hwnd=int(hwnd), width=w, height=h, title=title))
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
