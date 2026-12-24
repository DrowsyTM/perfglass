"""Whole-device NVIDIA telemetry from NVML, independent of process attribution."""

import ctypes as ct
import os
from contextlib import ExitStack

import pynvml as nv

_MIB = 1 << 20
_REASONS = {
    nv.nvmlClocksEventReasonGpuIdle: 'idle',
    nv.nvmlClocksEventReasonApplicationsClocksSetting: 'application_clocks',
    nv.nvmlClocksEventReasonSwPowerCap: 'power_cap',
    nv.nvmlClocksEventReasonHwSlowdown: 'hardware_slowdown',
    nv.nvmlClocksEventReasonSyncBoost: 'sync_boost',
    nv.nvmlClocksEventReasonSwThermalSlowdown: 'software_thermal',
    nv.nvmlClocksEventReasonHwThermalSlowdown: 'hardware_thermal',
    nv.nvmlClocksEventReasonHwPowerBrakeSlowdown: 'power_brake',
    nv.nvmlClocksEventReasonDisplayClockSetting: 'display_clocks',
}


def _trusted_paths() -> bool:
    # The pinned Python binding loads both primary and fallback DLLs via the environment.
    shell = ct.WinDLL('shell32', winmode=0x800)
    folder = ct.create_unicode_buffer(260)
    for key, default, csidl in (('WINDIR', 'C:/Windows', 0x24), ('ProgramFiles', 'C:/Program Files', 0x26)):
        if shell.SHGetFolderPathW(None, csidl, None, 0, folder) != 0:
            return False
        if os.path.normcase(os.getenv(key, default)) != os.path.normcase(folder.value):
            return False
    return True


def _gpu(index: int) -> dict:
    try:
        handle = nv.nvmlDeviceGetHandleByIndex(index)
    except nv.NVMLError as exc:
        return {'index': index, 'status': 'unavailable', 'reason': str(exc)}
    errors = {}

    def query(field, getter, *args):
        try:
            return getter(handle, *args)
        except nv.NVMLError as exc:
            errors[field] = str(exc)
            return None

    util = query('busy_pct', nv.nvmlDeviceGetUtilizationRates)
    memory = query('vram', nv.nvmlDeviceGetMemoryInfo)
    power = query('power_w', nv.nvmlDeviceGetPowerUsage)
    limit = query('power_limit_w', nv.nvmlDeviceGetEnforcedPowerLimit)
    reasons = query('clock_events', nv.nvmlDeviceGetCurrentClocksEventReasons)
    events = None
    if reasons is not None:
        events = [label for bit, label in _REASONS.items() if reasons & bit]
        if unknown := reasons & ~nv.nvmlClocksEventReasonAll:
            events.append(hex(unknown))
    gpu = {
        'index': index, 'name': query('name', nv.nvmlDeviceGetName),
        'vram_free_mib': round(int(memory.free) / _MIB, 2) if memory else None,
        'vram_total_mib': round(int(memory.total) / _MIB, 2) if memory else None,
        'vram_used_mib': round(int(memory.used) / _MIB, 2) if memory else None,
        'uuid': query('uuid', nv.nvmlDeviceGetUUID),
        'busy_pct': util.gpu if util is not None else None,
        'core_mhz': query('core_mhz', nv.nvmlDeviceGetClockInfo, nv.NVML_CLOCK_GRAPHICS),
        'memory_mhz': query('memory_mhz', nv.nvmlDeviceGetClockInfo, nv.NVML_CLOCK_MEM),
        'temperature_c': query('temperature_c', nv.nvmlDeviceGetTemperatureV, nv.NVML_TEMPERATURE_GPU),
        'power_w': power / 1000 if power is not None else None,
        'power_limit_w': limit / 1000 if limit is not None else None,
        'clock_events': events,
        'status': 'partial' if errors else 'ok',
    }
    if errors:
        gpu['errors'] = errors
    return gpu


class Nvidia:
    def __init__(self, stack: ExitStack, cleanup_issues: list[str]):
        self.error = None
        if not _trusted_paths():
            self.error = 'Untrusted NVML DLL path'
            return
        try:
            nv.nvmlInit()
            stack.callback(self._shutdown, cleanup_issues)
            self.driver = nv.nvmlSystemGetDriverVersion()
            self.count = nv.nvmlDeviceGetCount()
            if not self.count:
                self.error = 'No NVIDIA adapters'
        except nv.NVMLError as exc:
            self.error = str(exc)

    @staticmethod
    def _shutdown(issues: list[str]) -> None:
        try:
            nv.nvmlShutdown()
        except nv.NVMLError as exc:
            issues.append(f'NVML shutdown failed: {exc}')

    def read(self) -> dict:
        if self.error:
            return {'status': 'unavailable', 'reason': self.error, 'gpus': []}
        gpus = [_gpu(index) for index in range(self.count)]
        status = 'ok' if all(g['status'] == 'ok' for g in gpus) else 'partial'
        return {'status': status, 'driver': self.driver, 'gpus': gpus}
