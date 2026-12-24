"""Interval CPU activity, commit headroom, storage and optional device telemetry."""

import ctypes as ct
import time
import winreg
from contextlib import ExitStack
from datetime import UTC, datetime

import psutil
import pywintypes
import win32pdh as pdh

from .afterburner import read_afterburner
from .hwinfo import read_hwinfo
from .io_devices import Devices
from .nvidia import Nvidia

_MIB = 1 << 20


class _PerformanceInfo(ct.Structure):
    _fields_ = [('cb', ct.c_ulong)] + [(name, ct.c_size_t) for name in (
        'commit', 'limit', 'peak', 'total', 'available', 'cache', 'kernel',
        'paged', 'nonpaged', 'page_size',
    )] + [('handles', ct.c_ulong), ('processes', ct.c_ulong), ('threads', ct.c_ulong)]


_performance = ct.WinDLL('kernel32', use_last_error=True).K32GetPerformanceInfo
_performance.argtypes = (ct.POINTER(_PerformanceInfo), ct.c_ulong)


def _memory() -> dict:
    info = _PerformanceInfo()
    if not _performance(ct.byref(info), ct.sizeof(info)):
        raise ct.WinError(ct.get_last_error())
    scale = info.page_size / _MIB
    return {
        'ram_total_mib': round(info.total * scale, 1),
        'ram_available_mib': round(info.available * scale, 1),
        'commit_mib': round(info.commit * scale, 1),
        'commit_limit_mib': round(info.limit * scale, 1),
        'commit_free_mib': round((info.limit - info.commit) * scale, 1),
        'commit_used_pct': round(info.commit * 100 / info.limit, 2),
        'kernel_paged_mib': round(info.paged * scale, 1),
        'kernel_nonpaged_mib': round(info.nonpaged * scale, 1),
        'system_handles': info.handles,
        'system_processes': info.processes,
        'system_threads': info.threads,
    }


def volumes() -> list[dict]:
    result = []
    for part in psutil.disk_partitions():
        if 'fixed' not in part.opts:
            continue
        try:
            disk = psutil.disk_usage(part.mountpoint)
        except OSError as exc:
            result.append({'drive': part.device, 'status': 'unavailable', 'reason': str(exc)})
        else:
            result.append({'drive': part.device, 'free_gib': round(disk.free / 2**30, 2),
                           'total_gib': round(disk.total / 2**30, 2)})
    return result


def cpu_activity(before, after, elapsed: float, details: bool) -> dict:
    # Parked logical CPUs can report unchanged idle ticks for a whole window
    # and catch up later. Use elapsed capacity, not per-CPU idle deltas, as denominator.
    activity = []
    busy = 0.0
    if elapsed > 0 and len(before) == len(after):
        for a, b in zip(before, after):
            # psutil subtracts two floating point times for Windows kernel work.
            # Recover the original 100 ns precision before detecting a reset.
            user, system = round(b.user - a.user, 7), round(b.system - a.system, 7)
            if min(user, system) < 0:
                break
            busy += user + system
            pct = min(100, 100 * (user + system) / elapsed)
            activity.append(round(pct, 2) if user + system or b.idle > a.idle else None)
    peak = max((x for x in activity if x is not None), default=None)
    if peak is None or len(activity) != len(after):
        return {'busy_pct': None, 'busiest_logical_pct': None, 'status': 'unavailable',
                'reason': 'Invalid CPU time deltas or topology change'}
    result = {'busy_pct': round(min(100, 100 * busy / (elapsed * len(activity))), 2),
              'busiest_logical_pct': peak, 'busiest_logical_index': activity.index(peak)}
    if None in activity:
        result['logical_without_ticks'] = activity.count(None)
    if details:
        result['logical_busy_pct'] = activity
    return result


_COUNTERS = {
    'pages_in_s': (r'\Memory\Pages Input/sec', 1),
    'pages_out_s': (r'\Memory\Pages Output/sec', 1),
    'processor_queue': (r'\System\Processor Queue Length', 1),
    'dpc_pct': (r'\Processor Information(_Total)\% DPC Time', 1),
    'interrupt_pct': (r'\Processor Information(_Total)\% Interrupt Time', 1),
    'disk_read_mib_s': (r'\PhysicalDisk(_Total)\Disk Read Bytes/sec', 1 / _MIB),
    'disk_write_mib_s': (r'\PhysicalDisk(_Total)\Disk Write Bytes/sec', 1 / _MIB),
    'disk_queue': (r'\PhysicalDisk(_Total)\Current Disk Queue Length', 1),
    'disk_transfers_s': (r'\PhysicalDisk(_Total)\Disk Transfers/sec', 1),
    'disk_ms_per_transfer': (r'\PhysicalDisk(_Total)\Avg. Disk sec/Transfer', 1000),
    'cpu_performance_pct_nominal': (r'\Processor Information(_Total)\% Processor Performance', 1),
}


class _Counters:
    """Optional PDH sources. Missing counters do not disable the other instruments."""

    def __init__(self, stack: ExitStack, cleanup_issues: list[str]):
        self.handles = {}
        self.errors = {}
        try:
            self.query = pdh.OpenQuery()
        except pywintypes.error as exc:
            self.errors['query'] = str(exc)
            return
        stack.callback(self._close, cleanup_issues)
        for key, (path, scale) in _COUNTERS.items():
            try:
                self.handles[key] = pdh.AddEnglishCounter(self.query, path), scale
            except pywintypes.error as exc:
                self.errors[key] = str(exc)

    def _close(self, issues: list[str]) -> None:
        try:
            pdh.CloseQuery(self.query)
        except pywintypes.error as exc:
            issues.append(f'PDH close failed: {exc}')

    def prime(self) -> None:
        self.prime_error = self._collect()

    def _collect(self) -> str | None:
        if self.handles:
            try:
                pdh.CollectQueryData(self.query)
            except pywintypes.error as exc:
                return str(exc)
        return None

    def read(self) -> dict:
        previous, self.prime_error = self.prime_error, self._collect()
        result = dict.fromkeys(_COUNTERS)
        if previous or self.prime_error:
            return {**result, 'status': 'unavailable', 'reason': self.prime_error or previous}
        errors = self.errors.copy()
        for key, (handle, scale) in self.handles.items():
            try:
                _, value = pdh.GetFormattedCounterValue(handle, pdh.PDH_FMT_DOUBLE | pdh.PDH_FMT_NOCAP100)
            except pywintypes.error as exc:
                errors[key] = str(exc)
            else:
                result[key] = round(value * scale, 3)
        if not result['disk_transfers_s']:
            # An idle disk has no latency observation, not a 0 ms transfer.
            result['disk_ms_per_transfer'] = None
        if errors:
            status = 'unavailable' if all(value is None for value in result.values()) else 'partial'
            result.update(status=status, errors=errors)
        return result


def _compact(readings: list[dict]) -> list[dict]:
    # Keep explicit package and die readings. For generic and per-core channels
    # report the maximum with its source label, independent of publisher language.
    individual = []
    peaks = {}
    for r in readings:
        if r['metric'] in ('package_temperature', 'package_power', 'die_temperature'):
            individual.append(r)
            continue
        key = r['metric'], r['unit']
        if key not in peaks or r['value'] > peaks[key]['value']:
            peaks[key] = r
    return individual + [{**r, 'aggregation': 'max'} for r in peaks.values()]


def _sensors(details: bool) -> dict:
    sources = {'hwinfo': read_hwinfo(), 'afterburner': read_afterburner()}
    if not details:
        for source in sources.values():
            source['readings'] = _compact(source['readings'])
    return sources


class Hardware:
    def __init__(self, stack: ExitStack, *, devices: bool = False):
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'HARDWARE\DESCRIPTION\System\CentralProcessor\0') as key:
            self.model = winreg.QueryValueEx(key, 'ProcessorNameString')[0].strip()
        self.cleanup_issues: list[str] = []
        self.nvidia = Nvidia(stack, self.cleanup_issues)
        self.counters = _Counters(stack, self.cleanup_issues)
        self.devices = Devices(stack, details=devices)

    def identity(self) -> dict:
        nvidia = self.nvidia.read()
        return {'cpu': self.model, 'logical_count': psutil.cpu_count(), 'ram_mib': _memory()['ram_total_mib'],
                'nvidia_driver': nvidia.get('driver'),
                'nvidia_adapters': {f"nv{d['index']}": [d.get('name'), d.get('uuid')] for d in nvidia['gpus']}}

    def prime(self) -> None:
        self.counters.prime()
        self.devices.prime()
        self.cpus = psutil.cpu_times(percpu=True)
        self.start = time.perf_counter()

    def read(self, details: bool = False) -> dict:
        cpus = psutil.cpu_times(percpu=True)
        now = time.perf_counter()
        elapsed = now - self.start
        cpu = cpu_activity(self.cpus, cpus, elapsed, details)
        cpu.update(model=self.model, logical_count=len(cpus))
        self.cpus, self.start = cpus, now
        return {'observed_at': datetime.now(UTC).isoformat(timespec='milliseconds'),
                'window_ms': round(elapsed * 1000, 2), 'cpu': cpu, 'memory': _memory(),
                'nvidia': self.nvidia.read(), 'windows': self.counters.read(), **self.devices.read(),
                'cpu_sensors': _sensors(details)}
