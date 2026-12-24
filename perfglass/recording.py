"""Bounded recordings: hold only a compact timeline plus the current process table."""

import os
import time
from collections import Counter
from concurrent.futures import Future
from contextlib import ExitStack
from datetime import UTC, datetime
from threading import Event, Lock
from uuid import uuid4

from . import __version__
from .adapters import adapter_catalog
from .analysis import descendants, summarize, target_metrics
from .attribution import Attribution
from .environment import conditions, foreground_pid
from .frames import STAGE_FIELDS, FrameCapture, FrameMode
from .hardware import Hardware
from .history import History, timeline_page
from .io_devices import device_highlights
from .sampling import Workloads


def _metrics(sample: dict, gpu: dict) -> dict:
    cpu, memory = sample['cpu'], sample['memory']
    result = {'cpu_pct': cpu['busy_pct'], 'busiest_logical_pct': cpu['busiest_logical_pct']}
    for key in ('ram_available_mib', 'commit_free_mib', 'commit_used_pct', 'kernel_paged_mib',
                'kernel_nonpaged_mib', 'system_handles', 'system_processes', 'system_threads'):
        result[key] = memory[key]
    for section in ('windows', 'network'):
        result.update({k: v for k, v in sample[section].items() if isinstance(v, (int, float))})
    for adapter in gpu['adapters']:
        for key in ('gpu_engine_pct', 'gpu_dedicated_mib', 'gpu_shared_mib'):
            if key in adapter:
                result[f"{adapter['adapter']}.{key}"] = adapter[key]
    for device in sample['nvidia']['gpus']:
        if not device.get('uuid'):
            continue
        for key in ('busy_pct', 'vram_free_mib', 'temperature_c', 'power_w', 'core_mhz'):
            result[f"nv{device['index']}_{key}"] = device[key]
    for source, data in sample['cpu_sensors'].items():
        for reading in data['readings']:
            # Leave multiple reporting domains distinct, including identically labeled packages.
            sensor = reading.get('aggregation') or f"{reading['sensor_index']}.{reading['reading_id']}"
            result[f"{source}.{sensor}.{reading['metric']}_{reading['unit']}"] = reading['value']
    return result


def _leader(rows: dict[int, dict], key: str) -> dict | None:
    leader = max(rows.values(), key=lambda row: row.get(key) or 0, default=None)
    if not leader or not leader.get(key):
        return None
    return {'pid': leader['pid'], 'created': leader['created'], 'name': leader['name'], key: round(leader[key], 3)}


def _unavailable(sample: dict, gpu: dict) -> dict:
    sources = {**sample['cpu_sensors'], 'windows': sample['windows'], 'cpu': sample['cpu'],
               'network': sample['network'], 'gpu_windows': gpu, 'nvidia': sample['nvidia']}
    for name in ('disks', 'interfaces'):
        if name in sample:
            sources[name] = sample[name]
    for device in sample['nvidia']['gpus']:
        sources[f"nv{device['index']}"] = device
    return {source: {k: data[k] for k in ('status', 'errors', 'reason', 'engine_churn') if k in data}
            for source, data in sources.items() if data.get('status', 'ok') != 'ok'}


class Recording:
    """One producer. Publish complete, immutable points for live readers."""

    def __init__(self, history: History, seconds: int | None, interval_ms: int | None, pid: int | None,
                 frames: FrameMode | None, scenario: str | None, *, variant: str = '', target_fps: float | None = None,
                 budget_tolerance_ms: float | None = None, devices: bool | None = None, reference: dict | None = None):
        self.reference = reference
        if reference is not None:
            if any(value is not None for value in
                   (seconds, interval_ms, frames, scenario, target_fps, budget_tolerance_ms, devices)):
                raise ValueError('Repeats inherit acquisition settings. Supply only repeat_from, variant and a fresh pid.')
            if reference['end_reason'] != 'duration' or not reference['samples']:
                raise ValueError('Repeat a completed recording with usable samples')
            if (reference['target'] is None) != (pid is None):
                raise ValueError('Supply a fresh pid for a targeted repeat; omit pid for a system repeat')
            seconds, interval_ms = reference['seconds'], reference['interval_ms']
            frames = reference['frames']['mode'] if reference['frames'] else None
            scenario = reference['scenario']
            devices = reference['environment'].get('devices', False)
            target_fps = reference.get('target_fps')
            budget_tolerance_ms = reference.get('budget_tolerance_ms')
        seconds = 10 if seconds is None else seconds
        interval_ms = 1000 if interval_ms is None else interval_ms
        scenario = scenario or ''
        if not 2 <= seconds <= 3600 or interval_ms not in (500, 1000, 5000, 10000):
            raise ValueError('Use 2–3600 seconds and a 500, 1000, 5000 or 10000 ms interval')
        if seconds > 300 and (frames or interval_ms < 5000):
            raise ValueError('Above 300 seconds use interval_ms 5000 or 10000 without frame capture')
        if seconds * 1000 % interval_ms:
            raise ValueError('Duration must be a whole number of sampling intervals')
        if frames and not pid:
            raise ValueError('Frame capture requires the renderer pid')
        if target_fps is not None and (not frames or not 1 <= target_fps <= 1000):
            raise ValueError('target_fps requires frame capture and a rate between 1 and 1000')
        if budget_tolerance_ms is not None and (target_fps is None or not 0 <= budget_tolerance_ms <= 1000):
            raise ValueError('budget_tolerance_ms requires target_fps and must be between 0 and 1000')
        if len(scenario) > 120 or len(variant) > 64:
            raise ValueError('Use at most 120 characters for scenario and 64 for variant')
        self.history = history
        self.id = uuid4().hex
        self.seconds = seconds
        self.interval_ms = interval_ms
        self.devices = bool(devices)
        self.pid = pid
        self.frames: FrameMode | None = frames
        self.scenario = scenario.strip()
        self.variant = variant.strip()
        self.target_fps = target_fps
        self.tolerance = .001 if budget_tolerance_ms is None else budget_tolerance_ms
        self.ready: Future[dict] = Future()
        self.stop = Event()
        self._lock = Lock()
        self._timeline: list[dict] = []
        self._markers: list[dict] = []
        self._start: float | None = None
        self._end: float | None = None

    def mark(self, label: str) -> dict:
        label = label.strip()
        if not label:
            raise ValueError('Supply a nonblank marker label')
        with self._lock:
            now = time.perf_counter()
            if (self._start is None or self._end is not None or self.stop.is_set()
                    or now >= self._start + self.seconds):
                raise ValueError('Only a running recording can be marked')
            if len(self._markers) >= 64:
                raise ValueError('Recording already has 64 markers')
            marker = {'index': len(self._markers), 'label': label, 'elapsed_ms': round((now - self._start) * 1000, 4)}
            self._markers.append(marker)
            return {'id': self.id, 'marker': marker}

    def progress(self, offset: int, limit: int, at_ms: float | None) -> dict:
        with self._lock:
            if limit or at_ms is not None:
                return timeline_page(self.id, self._timeline, offset, limit, at_ms)
            elapsed = ((self._end or time.perf_counter()) - self._start) if self._start is not None else None
            return {'id': self.id, 'samples': len(self._timeline), 'markers': self._markers.copy(),
                    'elapsed_ms': round(elapsed * 1000, 4) if elapsed is not None else None,
                    'last_sample_ms': self._timeline[-1]['elapsed_ms'] if self._timeline else None}

    def run(self) -> dict:
        timeline = self._timeline
        attribution = Attribution(self.pid)
        members = {}
        issues = {}
        issue_counts = Counter()
        first_issue = {}
        engine_gaps = 0
        warnings = set()
        catalog = adapter_catalog()
        environment = {**conditions(), 'perfglass_version': __version__, 'devices': self.devices,
                       'windows_adapters': catalog['adapters']}
        if catalog['status'] != 'ok':
            warnings.add(f"DXGI catalog {catalog['status']}: {catalog['reason']}")
        reason = 'duration'
        target = identity = None
        with ExitStack() as stack:
            workloads = Workloads(stack, self.pid)
            if self.pid is not None:
                identity = workloads.processes.identities.get(self.pid)
                if not identity or not identity[1]:
                    raise ValueError(f'PID {self.pid} not running or creation time unavailable')
                target = {'pid': self.pid, 'name': identity[0], 'created': str(identity[1])}
                if self.reference and (not identity[0] or
                                       self.reference['target']['name'].casefold() != identity[0].casefold()):
                    raise ValueError('Repeat requires the same target executable name')
            hardware = Hardware(stack, devices=self.devices)
            environment.update(hardware.identity())
            if self.reference:
                prior = self.reference['environment']
                drift = sorted(k for k in environment.keys() | prior.keys()
                               if k not in prior or k not in environment or prior[k] != environment[k])
                if drift:
                    raise ValueError(f'Repeat conditions changed: {", ".join(drift)}. Restore them or start a new baseline.')
            trace = None
            if self.frames and self.pid is not None:
                trace = stack.enter_context(FrameCapture(self.pid, self.seconds, self.frames, workloads.processes,
                                                         target_fps=self.target_fps, budget_tolerance_ms=self.tolerance))
            # Do not charge cold PDH/NVML and ETW startup to the first interval.
            _, initial = workloads.read()
            if self.pid is not None:
                if workloads.processes.identities.get(self.pid) != identity:
                    raise ValueError('Target exited or PID was reused during setup')
                descendants(initial, self.pid, members)
            del initial
            observers = {os.getpid(): 'collector'}
            if trace:
                observers[trace.recorder_pid] = 'presentmon'
            pinned = {pid: workloads.processes.identities[pid] for pid in observers
                      if pid in workloads.processes.identities}
            hardware.prime()
            started_at = datetime.now(UTC).isoformat(timespec='milliseconds')
            start = time.perf_counter()
            if trace:
                # Align the native process sample clock with the frame QPC origin.
                trace.begin_window()
                start = (start + time.perf_counter()) / 2
            last_read = start
            cpu_start = time.process_time()
            interval = self.interval_ms / 1000
            deadline = start + self.seconds
            next_tick = start + interval
            metadata = {'id': self.id, 'started_at': started_at, 'seconds': self.seconds,
                        'interval_ms': self.interval_ms, 'target': target, 'logical_count': workloads.processes.logical_count,
                        'scenario': self.scenario,
                        'variant': self.variant, 'target_fps': self.target_fps,
                        'budget_tolerance_ms': self.tolerance if self.target_fps else None}
            if self.reference:
                metadata['repeat_from'] = self.reference['id']
            if target:
                metadata['tree_scope'] = ('Live descendants linked by observed creation-ordered ancestry. '
                                          'Continuous identities survive parent exit; unseen links can be missed.')
            with self._lock:
                self._start = start
            self.ready.set_result(metadata)
            while True:
                stopping = self.stop.wait(max(0, next_tick - time.perf_counter()))
                tick = time.perf_counter()
                if stopping and tick - last_read < interval / 2:
                    reason = 'stopped'
                    if not timeline:
                        warnings.add('Stopped before the first usable sample window')
                    break
                sample = hardware.read()
                gpu, rows = workloads.read()
                last_read = time.perf_counter()
                sampled_at = workloads.processes.sampled_at
                assert sampled_at is not None
                elapsed_ms = round((sampled_at - start) * 1000, 4)
                values = _metrics(sample, gpu)
                excluded = set()
                for pid, owner in pinned.items():
                    if workloads.processes.identities.get(pid) == owner:
                        excluded.add(pid)
                        for key in ('cpu_pct', 'private_mib'):
                            values[f'{observers[pid]}_{key}'] = rows[pid][key]
                focus = None
                tree = set()
                if self.pid is not None:
                    if workloads.processes.identities.get(self.pid) == identity:
                        tree = descendants(rows, self.pid, members)
                        values.update(target_metrics(rows, self.pid, tree))
                        focus = foreground_pid()
                        if self.frames and focus != self.pid:
                            warnings.add('Renderer PID not foreground at every sample; check background limits or host windows')
                    else:
                        reason = 'target_exited_or_reused'
                        warnings.add('Target exited or PID was reused; final sample is system-only')
                missing = _unavailable(sample, gpu)
                threads = workloads.processes.thread_usage
                if threads and threads['status'] != 'ok':
                    missing['thread_usage'] = {'status': threads['status'], 'reason': threads.get(
                        'reason', 'Thread identity changed or counters incomplete')}
                for source in missing:
                    first_issue.setdefault(source, elapsed_ms)
                if (gpu.get('engine_churn') or gpu['status'] == 'unavailable'
                        or 'engine' in gpu.get('errors', {}) or 'query' in gpu.get('errors', {})):
                    engine_gaps += 1
                issues.update(missing)
                issue_counts.update(missing.keys())
                background = None
                if reason == 'duration':
                    background = attribution.observe(elapsed_ms, rows, tree, observers=excluded,
                                                     process_window_ms=workloads.processes.window_ms)
                point = {'elapsed_ms': elapsed_ms, 'window_ms': sample['window_ms'],
                         'cpu_elapsed_ms': round((hardware.start - start) * 1000, 4),
                         'process_window_ms': workloads.processes.window_ms,
                         'values': {k: round(v, 3) if isinstance(v, float) else v for k, v in values.items()},
                         'background': background, 'source_issues': list(missing),
                         'top_cpu': _leader(rows, 'cpu_pct'), 'top_gpu': _leader(rows, 'gpu_engine_pct')}
                partial_gpu = {a['adapter']: a['gpu_engine_observed_pct'] for a in gpu['adapters']
                               if 'gpu_engine_observed_pct' in a}
                if self.pid is not None and self.pid in tree:
                    if point['values']['target_gpu_engine_pct']:
                        point['target_gpu_engine'] = rows[self.pid]['gpu_engine']
                    elif observed := rows[self.pid].get('gpu_engine_observed_pct'):
                        partial_gpu['target'] = observed
                        point['target_gpu_engine_observed'] = rows[self.pid]['gpu_engine']
                if partial_gpu:
                    point['gpu_engine_observed_pct'] = partial_gpu
                if self.devices:
                    point['devices'] = device_highlights(sample)
                for source, data in sample['cpu_sensors'].items():
                    if data.get('readings'):
                        point[f'{source}_poll_unix_s'] = data['poll_unix_s']
                if self.pid is not None and reason == 'duration':
                    point['target_foreground'] = focus == self.pid if focus else None
                    point['workers'] = attribution.workers
                    assert threads is not None
                    hot = threads['rows']
                    point['thread_usage'] = {**threads, 'rows': hot[:3]}
                    if threads['status'] == 'ok':
                        point['values']['target_context_switches_s'] = threads['context_switches_s']
                        point['values']['target_hottest_thread_pct_one_logical'] = hot[0]['cpu_pct_one_logical'] if hot else 0
                for device in sample['nvidia']['gpus']:
                    events = device.get('clock_events')
                    if events:
                        point[f"nv{device['index']}_clock_events"] = events
                        limits = set(events) - {'idle', 'application_clocks', 'display_clocks'}
                        if limits:
                            warnings.add(f"nv{device['index']} clock limit observed: {', '.join(sorted(limits))}")
                point['collection_ms'] = round((time.perf_counter() - tick) * 1000, 2)
                with self._lock:
                    timeline.append(point)
                if reason != 'duration' or tick >= deadline:
                    break
                if self.stop.is_set():
                    reason = 'stopped'
                    break
                # Skip missed deadlines, never issue multiple back-to-back catch-up reads.
                next_tick = min(deadline, next_tick + interval)
                now = time.perf_counter()
                if next_tick <= now or next_tick - last_read < interval / 2:
                    warnings.add('Sampler missed deadlines; inspect actual sample windows')
                    if deadline - now < interval / 2:
                        break
                    next_tick = min(deadline, now + interval)
            with self._lock:
                self._end = time.perf_counter()
                elapsed = self._end - start
            observer_ms = 1000 * (time.process_time() - cpu_start)
        warnings.update(hardware.cleanup_issues)
        for key, value in conditions().items():
            if environment[key] != value:
                warnings.add(f'{key} changed during capture')
        if any(abs(p[key] - self.interval_ms) > self.interval_ms * .25
               for p in timeline for key in ('window_ms', 'process_window_ms')):
            warnings.add('Uneven sampling windows; check coverage and time resolution')
        frames = trace.report if trace else None
        if frames and trace and trace.stages:
            frames['stage_fields'] = list(STAGE_FIELDS)
        ends = [p['elapsed_ms'] for p in timeline]
        widths = [end - (ends[i - 1] if i else 0) for i, end in enumerate(ends)]
        report = {**metadata, 'end_reason': reason, 'elapsed_s': round(elapsed, 6), 'samples': len(timeline),
                  'sample_span_ms': round(ends[-1] - ends[0], 4) if ends else None,
                  'markers': self._markers, 'mean_basis': 'duration between process sample endpoints from capture start',
                  'environment': environment, 'collector_cpu_ms': round(observer_ms, 2),
                  'max_collection_ms': max((p['collection_ms'] for p in timeline), default=None),
                  'warnings': sorted(warnings), 'source_issues': {
                      k: {**v, 'samples': issue_counts[k], 'first_at_ms': first_issue[k]} for k, v in issues.items()},
                  'metrics': summarize([p['values'] for p in timeline], at_ms=ends, weights=widths),
                  'attribution': attribution.report(), 'frames': frames}
        if engine_gaps:
            report['source_issues']['gpu_windows']['engine_gap_samples'] = engine_gaps
        self.history.save(report, timeline, trace.intervals if trace else None, trace.stages if trace else None)
        return report
