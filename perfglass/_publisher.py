"""Short-lived, read-only views of Windows sensor publishers."""

import ctypes as ct
import struct
import sys
import time
from contextlib import ExitStack
from ctypes.wintypes import BOOL, DWORD, HANDLE, LPCWSTR


FLT_MAX = float.fromhex('0x1.fffffep127')  # MAHM's finite unavailable sentinel


if sys.platform == 'win32':
    _kernel = ct.WinDLL('kernel32', use_last_error=True)
    _kernel.OpenMutexW.argtypes = _kernel.OpenFileMappingW.argtypes = (DWORD, BOOL, LPCWSTR)
    _kernel.OpenMutexW.restype = _kernel.OpenFileMappingW.restype = HANDLE
    _kernel.WaitForSingleObject.argtypes = (HANDLE, DWORD)
    _kernel.WaitForSingleObject.restype = DWORD
    _kernel.ReleaseMutex.argtypes = _kernel.CloseHandle.argtypes = (HANDLE,)
    _kernel.MapViewOfFile.argtypes = (HANDLE, DWORD, DWORD, DWORD, ct.c_size_t)
    _kernel.MapViewOfFile.restype = ct.c_void_p
    _kernel.UnmapViewOfFile.argtypes = (ct.c_void_p,)
    _kernel.VirtualQuery.argtypes = (ct.c_void_p, ct.c_void_p, ct.c_size_t)
    _kernel.VirtualQuery.restype = ct.c_size_t


def unavailable(reason: str, **fields) -> dict:
    return {'status': 'unavailable', 'reason': reason, 'readings': [], **fields}


def read_publisher(name: str, header: struct.Struct, extent, decode, *, mutex_name=None) -> dict:
    """Copy the declared extent under the publisher's mutex, if provided."""
    if sys.platform != 'win32' or ct.sizeof(ct.c_void_p) != 8:
        return unavailable(f'{name} requires 64-bit Windows')
    with ExitStack() as cleanup:
        if mutex_name:
            # SYNCHRONIZE | MUTEX_MODIFY_STATE (needed for ReleaseMutex).
            mutex = _kernel.OpenMutexW(0x100001, False, mutex_name)
            if not mutex:
                return unavailable(f'{mutex_name} unavailable (WinError {ct.get_last_error()})')
            cleanup.callback(_kernel.CloseHandle, mutex)
            wait = _kernel.WaitForSingleObject(mutex, 5)
            if wait not in (0, 0x80):
                return unavailable(f'{mutex_name} busy' if wait == 258 else f'{mutex_name} wait failed')
            cleanup.callback(_kernel.ReleaseMutex, mutex)
            if wait == 0x80:
                return unavailable(f'{mutex_name} abandoned')

        file_map_read = 4
        handle = _kernel.OpenFileMappingW(file_map_read, False, name)
        if not handle:
            return unavailable(f'{name} unavailable (WinError {ct.get_last_error()})')
        cleanup.callback(_kernel.CloseHandle, handle)
        view = _kernel.MapViewOfFile(handle, file_map_read, 0, 0, 0)
        if not view:
            return unavailable(f'Cannot map {name} (WinError {ct.get_last_error()})')
        cleanup.callback(_kernel.UnmapViewOfFile, view)

        # MEMORY_BASIC_INFORMATION on x64. Only touch the first committed,
        # read-only region; the publisher's section lengths are not trusted.
        info = ct.create_string_buffer(48)
        if _kernel.VirtualQuery(view, info, 48) != 48:
            return unavailable(f'Cannot determine {name} view bounds')
        size, state, protect = struct.unpack_from('<QII', info, 24)
        if state != 0x1000 or protect != 0x02 or size < header.size:
            return unavailable(f'Unreadable {name} view')
        before = ct.string_at(view, header.size)
        length = extent(header.unpack(before))
        if not header.size <= length <= min(size, 16 * 1024 * 1024):
            return unavailable(f'{name} exceeds view bounds or 16 MiB snapshot limit')
        data = ct.string_at(view, length)
        # MAHM publishes no mutex. Reject observable poll or layout changes.
        if not mutex_name and (not data.startswith(before) or ct.string_at(view, header.size) != before):
            return unavailable(f'{name} changed during snapshot')
    return decode(data, time.time())
