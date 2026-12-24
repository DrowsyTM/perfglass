"""Non-identifying context for comparing workloads on this machine."""

import ctypes as ct
import sys
from uuid import UUID

import pywintypes
import win32api
import win32gui
import win32process

_power_scheme = ct.WinDLL('powrprof', winmode=0x800).PowerGetActiveScheme
_power_scheme.argtypes = (ct.c_void_p, ct.POINTER(ct.c_void_p))
_free = ct.WinDLL('kernel32').LocalFree
_free.argtypes = (ct.c_void_p,)
_free.restype = ct.c_void_p


def _power_plan() -> str:
    address = ct.c_void_p()
    code = _power_scheme(None, ct.byref(address))
    if code:
        return f'unavailable (Windows error {code})'
    try:
        return str(UUID(bytes_le=ct.string_at(address, 16)))
    finally:
        _free(address)


def conditions() -> dict:
    displays = []
    try:
        for monitor, _, _ in win32api.EnumDisplayMonitors():
            device = win32api.GetMonitorInfo(int(monitor))['Device']
            mode = win32api.EnumDisplaySettings(device, -1)
            displays.append(f'{device}: {mode.PelsWidth}x{mode.PelsHeight}@{mode.DisplayFrequency}')
    except pywintypes.error as exc:
        displays = [f'unavailable: {exc}']
    try:
        power = win32api.GetSystemPowerStatus()
    except pywintypes.error as exc:
        line = f'unavailable: {exc}'
    else:
        line = {0: 'battery', 1: 'AC'}.get(power['ACLineStatus'], 'unknown')
    return {'windows_build': sys.getwindowsversion().build, 'displays': sorted(displays),
            'power_plan': _power_plan(), 'ac_line': line}


def foreground_pid() -> int | None:
    window = win32gui.GetForegroundWindow()
    if not window:
        return None
    try:
        return win32process.GetWindowThreadProcessId(window)[1] or None
    except pywintypes.error as exc:
        if exc.winerror == 1400:  # Window disappeared between calls.
            return None
        raise
