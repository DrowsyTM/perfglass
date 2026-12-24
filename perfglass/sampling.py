"""Collect fresh interval snapshots; attribute GPU data only across stable identities."""

import time
from contextlib import ExitStack
from datetime import UTC, datetime

from .adapters import adapter_catalog, annotate_adapters
from .analysis import Sort, process_view
from .environment import conditions, foreground_pid
from .gpu_counters import GpuCounters
from .hardware import Hardware, volumes
from .processes import Processes


def snapshot(details: bool = False) -> dict:
    with ExitStack() as stack:
        hardware = Hardware(stack, devices=details)
        gpu = GpuCounters(stack)
        hardware.prime()
        time.sleep(.5)
        result = hardware.read(details)
        result['gpu_windows'], _ = gpu.read()
    if hardware.cleanup_issues:
        result['warnings'] = hardware.cleanup_issues
    catalog = adapter_catalog()
    annotate_adapters(result['gpu_windows'], catalog)
    if details:
        result['adapter_catalog'] = catalog
    result['volumes'] = volumes()
    result['environment'] = conditions()
    return result


class Workloads:
    def __init__(self, stack: ExitStack, thread_pid: int | None = None):
        self.processes = Processes(thread_pid=thread_pid)
        self.gpu = GpuCounters(stack)

    def read(self) -> tuple[dict, dict[int, dict]]:
        before = self.processes.identities
        info, activity = self.gpu.read()
        rows = self.processes.read()
        for pid, telemetry in activity.items():
            if pid in rows and before.get(pid) == self.processes.identities[pid] and rows[pid]['created'] != '0':
                rows[pid].update(telemetry)
        return info, rows


def processes(sort_by: Sort = 'cpu', name: str | None = None, pid: int | None = None,
              tree: bool = False, offset: int = 0, limit: int = 10, threads: bool = False,
              window_ms: int = 500, *, pids: list[int] | None = None) -> dict:
    if type(window_ms) is not int or not 500 <= window_ms <= 10000:
        raise ValueError('window_ms must be an integer from 500 to 10000')
    if (tree or threads) and pid is None:
        raise ValueError('tree and threads require a root pid')
    if pids is not None:
        if pid is not None or name is not None:
            raise ValueError('Choose pids for a comparison, not pid or name as well')
        if not 2 <= len(pids) <= 10 or len(set(pids)) != len(pids):
            raise ValueError('Compare 2–10 distinct PIDs')
        if offset or limit < len(pids):
            raise ValueError('Omit pagination to compare all requested PIDs together')
    targets = pids if pids is not None else (pid,) if pid is not None else ()
    with ExitStack() as stack:
        start = time.perf_counter()
        workloads = Workloads(stack, pid if threads else None)
        initial = {p: workloads.processes.identities.get(p) for p in targets}

        def check_targets():
            for p, identity in initial.items():
                if not identity or not identity[1] or workloads.processes.identities.get(p) != identity:
                    raise ValueError(f'PID {p} missing, unidentified or reused during sample')

        # PDH setup can take hundreds of ms. Align CPU/I/O with the warmed GPU query.
        workloads.read()
        check_targets()
        time.sleep(window_ms / 1000)
        gpu, rows = workloads.read()
        check_targets()
        elapsed = time.perf_counter() - start
    if pids is not None:
        rows = {p: rows[p] for p in pids}
    view = process_view(rows, sort_by, name, pid, tree, offset, limit)
    if threads:
        view['thread_usage'] = workloads.processes.thread_usage
    annotate_adapters(gpu, adapter_catalog())
    return {'observed_at': datetime.now(UTC).isoformat(timespec='milliseconds'),
            'window_ms': workloads.processes.window_ms, 'logical_count': workloads.processes.logical_count,
            'sort_by': sort_by, **view, 'gpu_windows': gpu, 'collection_ms': round(elapsed * 1000),
            'foreground_pid': foreground_pid()}
