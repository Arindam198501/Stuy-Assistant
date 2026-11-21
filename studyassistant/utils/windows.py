"""List open app windows and find where one sits on screen (Windows only).

Used by the "record one window" option. We record the window's *area of the
screen* (a desktop region) rather than grabbing the window by its title:
ffmpeg's title capture gives black frames for GPU-accelerated apps such as
Chrome, Edge, Teams and Zoom, which are exactly the apps classes run in.

Trade-off: keep the window where it is and on top while recording. If it is
moved or covered, what is now in that area of the screen is what's recorded.

On macOS/Linux every function returns an empty/None result, so the UI simply
offers "Full desktop" only.
"""
from __future__ import annotations

import os
import sys
import time
from typing import Optional

IS_WINDOWS = sys.platform.startswith("win")

if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _dwmapi = ctypes.WinDLL("dwmapi")

    _EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    _user32.EnumWindows.argtypes = [_EnumProc, wintypes.LPARAM]
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.GetWindowLongW.restype = ctypes.c_long
    _user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    _user32.GetWindow.restype = wintypes.HWND
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    _user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
    _dwmapi.DwmGetWindowAttribute.argtypes = [
        wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]

    _GWL_EXSTYLE = -20
    _WS_EX_TOOLWINDOW = 0x00000080
    _GW_OWNER = 4
    _SW_RESTORE = 9
    _DWMWA_EXTENDED_FRAME_BOUNDS = 9
    _DWMWA_CLOAKED = 14
    _SM_XVIRTUALSCREEN, _SM_YVIRTUALSCREEN = 76, 77
    _SM_CXVIRTUALSCREEN, _SM_CYVIRTUALSCREEN = 78, 79


def _title(hwnd) -> str:
    n = _user32.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 1)
    _user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value.strip()


def _is_cloaked(hwnd) -> bool:
    """Hidden UWP/background windows report visible but are 'cloaked'."""
    val = wintypes.DWORD(0)
    res = _dwmapi.DwmGetWindowAttribute(
        hwnd, _DWMWA_CLOAKED, ctypes.byref(val), ctypes.sizeof(val))
    return res == 0 and val.value != 0


def _is_app_window(hwnd) -> bool:
    if not _user32.IsWindowVisible(hwnd) or _is_cloaked(hwnd):
        return False
    if _user32.GetWindow(hwnd, _GW_OWNER):
        return False  # dialogs / popups owned by another window
    if _user32.GetWindowLongW(hwnd, _GWL_EXSTYLE) & _WS_EX_TOOLWINDOW:
        return False  # tool windows, tray helpers, overlays
    pid = wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if pid.value == os.getpid():
        return False  # Study Assistant itself + its recording indicator
    title = _title(hwnd)
    return bool(title) and title not in ("Program Manager", "Windows Input Experience")


def _enum() -> list[tuple[int, str]]:
    """(hwnd, title) for every recordable app window, front-most first."""
    if not IS_WINDOWS:
        return []
    found: list[tuple[int, str]] = []

    def cb(hwnd, _lparam):
        try:
            if _is_app_window(hwnd):
                found.append((hwnd, _title(hwnd)))
        except Exception:
            pass
        return True

    _user32.EnumWindows(_EnumProc(cb), 0)
    return found


def list_windows() -> list[str]:
    """Titles of open app windows (front-most first, duplicates removed)."""
    seen: set[str] = set()
    out: list[str] = []
    for _hwnd, title in _enum():
        if title not in seen:
            seen.add(title)
            out.append(title)
    return out


def _find(title: str):
    """Exact title match first, then case-insensitive 'contains' either way
    (browser titles change as tabs change, e.g. '... - Google Chrome')."""
    wins = _enum()
    for hwnd, t in wins:
        if t == title:
            return hwnd
    low = title.lower()
    for hwnd, t in wins:
        if low and (low in t.lower() or t.lower() in low):
            return hwnd
    return None


def window_region(title: str, *, bring_to_front: bool = True) -> Optional[dict]:
    """On-screen rectangle of the window called ``title`` as a capture region
    ({x, y, width, height}, physical pixels, even sizes for H.264), or None if
    no such window is open. Restores it if minimised and brings it to front.
    """
    if not IS_WINDOWS or not title:
        return None
    hwnd = _find(title)
    if not hwnd:
        return None
    if bring_to_front:
        if _user32.IsIconic(hwnd):
            _user32.ShowWindow(hwnd, _SW_RESTORE)
            time.sleep(0.5)  # let the restore animation finish
        _user32.SetForegroundWindow(hwnd)  # best effort; Windows may refuse
        time.sleep(0.2)

    rect = wintypes.RECT()
    # Extended frame bounds = the visible window, without the invisible
    # resize borders (GetWindowRect includes ~8px of them on Windows 10/11).
    res = _dwmapi.DwmGetWindowAttribute(
        hwnd, _DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect), ctypes.sizeof(rect))
    if res != 0:
        _user32.GetWindowRect(hwnd, ctypes.byref(rect))

    # Clamp to the virtual desktop (all monitors), e.g. a maximised window's
    # edges or a window partly dragged off-screen.
    vx = _user32.GetSystemMetrics(_SM_XVIRTUALSCREEN)
    vy = _user32.GetSystemMetrics(_SM_YVIRTUALSCREEN)
    vw = _user32.GetSystemMetrics(_SM_CXVIRTUALSCREEN)
    vh = _user32.GetSystemMetrics(_SM_CYVIRTUALSCREEN)
    left, top = max(rect.left, vx), max(rect.top, vy)
    right, bottom = min(rect.right, vx + vw), min(rect.bottom, vy + vh)
    width, height = right - left, bottom - top
    width -= width % 2   # libx264 + yuv420p need even dimensions
    height -= height % 2
    if width < 64 or height < 64:
        return None
    return {"x": left, "y": top, "width": width, "height": height}


_WDA_NONE = 0x00
_WDA_EXCLUDEFROMCAPTURE = 0x11  # Windows 10 version 2004 and later


def exclude_from_capture(widget, exclude: bool = True) -> bool:
    """Keep a Qt top-level window visible on screen but out of every screen
    capture (our ffmpeg recording and the OCR screenshots), so the app and its
    recording indicator never cover the meeting in the video.

    Returns False where unsupported (not Windows, or Windows older than
    10 v2004); the window is then simply recorded like before.
    """
    if not IS_WINDOWS:
        return False
    try:
        hwnd = int(widget.winId())
        ok = _user32.SetWindowDisplayAffinity(
            hwnd, _WDA_EXCLUDEFROMCAPTURE if exclude else _WDA_NONE)
        return bool(ok)
    except Exception:
        return False
