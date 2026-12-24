"""Verified standalone PresentMon binary and independent, bounded ETW session."""

import ctypes as ct
import hashlib
import msvcrt
import os
import stat
import subprocess
import tempfile
import time
from contextlib import ExitStack, contextmanager
from ctypes import wintypes as wt
from pathlib import Path
from uuid import uuid4

from .paths import data_directory

_BINARY = 'PresentMon-2.6.1-x64.exe'
_SHA256 = '809c339627136cb618b1c702a330045614d90bed42a9a4c74f0d817d8142845a'
_URL = f'https://github.com/GameTechDev/PresentMon/releases/download/v2.6.1/{_BINARY}'

_kernel = ct.WinDLL('kernel32', use_last_error=True)
_kernel.CreateFileW.argtypes = (wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE)
_kernel.CreateFileW.restype = wt.HANDLE
_kernel.CloseHandle.argtypes = (wt.HANDLE,)


@contextmanager
def _pin(path: Path, *, directory: bool = False):
    # CreateProcess takes a name. Deny renaming any path component and
    # deny write sharing on the executable until after process creation.
    share = 3 if directory else 1
    handle = _kernel.CreateFileW(str(path), 0x80000000, share, None, 3, 0x02200000, None)
    if handle == wt.HANDLE(-1).value:
        raise ct.WinError(ct.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except OSError:
        _kernel.CloseHandle(handle)
        raise
    try:
        if os.fstat(fd).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError(f'Refusing reparse point in PresentMon cache: {path}')
        yield fd
    finally:
        os.close(fd)


def _publish(path: Path) -> None:
    from urllib.request import urlopen

    with urlopen(_URL, timeout=30) as response:
        payload = response.read(2 * 1024 * 1024)
    if hashlib.sha256(payload).hexdigest() != _SHA256:
        raise RuntimeError(f'PresentMon source does not match the pinned SHA-256 of {_BINARY}.')
    tmp = path.with_name(f'.{uuid4().hex}.tmp')
    try:
        with tmp.open('xb') as out:
            out.write(payload)
        try:
            tmp.rename(path)  # atomic, never replaces an existing file on Windows
        except FileExistsError:
            pass  # verify the concurrent winner below
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def _verified(*, install: bool = False):
    path = data_directory() / _BINARY
    with ExitStack() as pins:
        try:
            for directory in reversed(path.parents[:-1]):
                if install and directory == path.parent:
                    directory.mkdir(exist_ok=True)
                pins.enter_context(_pin(directory, directory=True))
            if install and not path.exists(follow_symlinks=False):
                _publish(path)
            fd = pins.enter_context(_pin(path))
        except FileNotFoundError as exc:
            raise FileNotFoundError('PresentMon missing. Run `perfglass install-presentmon` first.') from exc
        with open(fd, 'rb', closefd=False) as source:
            if hashlib.file_digest(source, 'sha256').hexdigest() != _SHA256:
                raise RuntimeError(f'Refusing {path}: SHA-256 mismatch. Move it aside before reinstalling.')
        yield path


def install_presentmon() -> Path:
    """Install the pinned official release on explicit request only."""
    with _verified(install=True) as path:
        return path


def qpc() -> int:
    value = ct.c_int64()
    _kernel.QueryPerformanceCounter(ct.byref(value))
    return value.value


_frequency = ct.c_int64()
_kernel.QueryPerformanceFrequency(ct.byref(_frequency))
QPC_HZ = _frequency.value


class _Properties(ct.Structure):
    """EVENT_TRACE_PROPERTIES with inline logger name (Windows x64)."""

    _fields_ = [
        ('size', wt.ULONG), ('rest_of_wnode', ct.c_byte * 44),
        ('buffer_size_through_free_buffers', wt.ULONG * 10),
        ('events_lost', wt.ULONG), ('buffers_written', wt.ULONG),
        ('log_buffers_lost', wt.ULONG), ('realtime_buffers_lost', wt.ULONG),
        ('logger_thread', wt.HANDLE), ('file_offset', wt.ULONG),
        ('name_offset', wt.ULONG), ('name', ct.c_wchar * 1024),
    ]


_control = ct.WinDLL('advapi32').ControlTraceW
_control.argtypes = (ct.c_uint64, wt.LPCWSTR, ct.POINTER(_Properties), wt.ULONG)
_control.restype = wt.ULONG
_QUERY, _STOP, _FLUSH = 0, 1, 3


def _etw(name: str, action: int) -> dict | None:
    props = _Properties(size=ct.sizeof(_Properties), name_offset=_Properties.name.offset)
    status = _control(0, name, ct.byref(props), action)
    if status in (4201, 2402):  # not found, or already stopping
        return None
    if status == 5:
        raise PermissionError('PresentMon ETW access denied. Check Performance Log Users membership.')
    if status:
        raise ct.WinError(status)
    return {'events': props.events_lost, 'buffers': props.log_buffers_lost + props.realtime_buffers_lost}


class Recorder:
    def __init__(self, stack: ExitStack, pid: int, seconds: int, *, display: bool):
        self.name = 'perfglass-' + uuid4().hex
        # With real files (not pipes) the console writes UTF-16. Windows
        # deletes these on last close, including when the parent disappears.
        self.csv = stack.enter_context(tempfile.TemporaryFile('w+', encoding='utf-16'))
        self.log = stack.enter_context(tempfile.TemporaryFile('w+', encoding='utf-16'))
        with _verified() as exe:
            if _etw(self.name, _QUERY) is not None:
                raise RuntimeError('PresentMon ETW session name already in use.')
            self.process = subprocess.Popen(
                [str(exe), '--session_name', self.name, '--process_id', str(pid),
                 '--timed', str(seconds + 3), '--terminate_after_timed', '--terminate_on_proc_exit',
                 '--output_stdout', '--no_console_stats', '--qpc_time',
                 '--no_track_input', *(['--track_frame_type'] if display else ['--no_track_display', '--no_track_gpu'])],
                stdin=subprocess.DEVNULL,
                stdout=self.csv, stderr=self.log, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self.closed = False
            stack.callback(self.close)
        deadline = time.monotonic() + 2
        while _etw(self.name, _QUERY) is None:
            if self.process.poll() is not None:
                self.diagnostics()
                return  # target may have exited before the first session query
            if time.monotonic() >= deadline:
                raise TimeoutError('PresentMon ETW session did not start within two seconds.')
            time.sleep(0.02)

    def diagnostics(self) -> tuple[str, ...]:
        self.log.seek(0)
        log = self.log.read(4096)
        if 'access denied' in log.lower():
            raise PermissionError('PresentMon ETW access denied. Check Performance Log Users membership.')
        if self.process.returncode:
            raise RuntimeError(f'PresentMon exited with code {self.process.returncode}: {log.strip()}')
        # The routine SeDebugPrivilege warning affects name filtering and
        # process-exit detection, neither used for attribution here.
        if 'overflowed present events' in log:
            return ('presentmon_overflow',)
        if any(s.startswith(('warning:', 'error:')) and
               not s.startswith('warning: PresentMon requires elevated privilege') for s in log.splitlines()):
            return ('presentmon_warning',)
        return ()

    def finish(self) -> dict | None:
        # Allow a successor display and pending ETW buffers to resolve the
        # last interval, without extending the measurement window.
        if self.process.poll() is None:
            time.sleep(0.12)
            _etw(self.name, _FLUSH)
            time.sleep(0.1)
        self.close()
        self.csv.seek(0)
        return self.loss

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            # Exit 6 = startup failed (possibly an existing session). Never
            # stop someone else's trace, even on a failed start.
            self.loss = None if self.process.poll() == 6 else _etw(self.name, _STOP)
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError('PresentMon did not exit after stopping its trace.') from exc
        finally:
            if self.process.poll() is None:
                try:
                    self.process.kill()  # only our PresentMon child
                    self.process.wait(timeout=2)
                finally:
                    _etw(self.name, _STOP)  # startup raced shutdown or recorder hung
