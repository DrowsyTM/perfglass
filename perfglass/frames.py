"""Separate display-change and application-present timelines per swapchain."""

from collections import Counter, defaultdict
from collections.abc import Iterable
from contextlib import ExitStack
from dataclasses import dataclass, field
from math import ceil, isfinite
from typing import Literal

from .presentmon import QPC_HZ, Recorder, install_presentmon, qpc
from .processes import Processes

__all__ = ['FrameCapture', 'FrameMode', 'STAGE_FIELDS', 'install_presentmon']

FrameMode = Literal['display', 'present']

_MAX_ROWS = 350_000
_MAX_CHAINS = 64
_REPORT_CHAINS = 8
_HITCH_MS = 50
_BUDGET_TOLERANCE_MS = 0.001
# PresentMon writes MsUntilDisplayed to four decimal places in milliseconds.
_CONTINUITY_TOLERANCE_MS = 0.001

STAGE_FIELDS = ('MsBetweenPresents', 'MsUntilDisplayed', 'MsCPUBusy', 'MsCPUWait',
                'MsGPUBusy', 'MsGPUWait', 'MsRenderPresentLatency', 'PresentMode', 'FrameType')


@dataclass(slots=True)
class _Streaks:
    count: int = 0
    duration: float = 0
    current: int = 0
    longest: int = 0

    def add(self, gap: float) -> None:
        self.count += 1
        self.duration += gap
        self.current += 1
        if self.current > self.longest:
            self.longest = self.current


@dataclass(slots=True)
class _Chain:
    intervals: list[tuple[float, float]] = field(default_factory=list)
    stages: list[tuple] = field(default_factory=list)
    types: Counter = field(default_factory=Counter)
    modes: Counter = field(default_factory=Counter)
    sync: Counter = field(default_factory=Counter)
    tearing: Counter = field(default_factory=Counter)
    timing_na_rows: int | None = 0
    out_of_order: bool = False

    def limitations(self) -> list[str]:
        notes = []
        if len(self.intervals) < 100:
            notes.append('fewer_than_100_intervals')
        if self.timing_na_rows is None:
            notes.append('timing_na_chain_limit')
        elif self.timing_na_rows:
            notes.append('timing_na_in_trace')
        if len(self.modes) > 1:
            notes.append('present_mode_changed')
        if len(self.sync.keys() - {'-1', 'Unknown'}) > 1:
            notes.append('sync_interval_changed')
        if '-1' in self.sync or 'Unknown' in self.sync:
            notes.append('sync_interval_unknown')
        if '0' in self.tearing and '1' in self.tearing:
            notes.append('tearing_permission_changed')
        if '1' in self.tearing:
            notes.append('partial_frames_possible')
        if self.types.keys() & {'Generated', 'Repeated', 'Intel XeSS-FG', 'AMD AFMF'}:
            notes.append('generated_or_repeated_frames')
        return notes

    def report(self, address: str, window_ms: float, target_fps: float | None, budget_tolerance_ms: float) -> dict:
        n = len(self.intervals)
        if self.out_of_order:
            # Keep the two streams aligned even for equal display timestamps.
            if self.stages:
                order = sorted(range(n), key=lambda i: self.intervals[i][0])
                self.stages = [self.stages[i] for i in order]
                self.intervals = [self.intervals[i] for i in order]
                del order
            else:
                self.intervals.sort(key=lambda event: event[0])

        return {
            'swapchain': address, **self.timing(window_ms, target_fps, budget_tolerance_ms),
            'timing_na_rows': self.timing_na_rows, 'frame_types': dict(self.types),
            'present_modes': dict(self.modes), 'sync_intervals': dict(self.sync),
            'allows_tearing': dict(self.tearing), 'limitations': self.limitations(),
        }

    def timing(self, window_ms: float, target_fps: float | None, budget_tolerance_ms: float) -> dict:
        n = len(self.intervals)
        budget = 1000 / target_fps if target_fps else None
        hitches, misses = _Streaks(), _Streaks()
        first = self.intervals[0][0] - self.intervals[0][1]
        last = first
        discontinuities = 0
        worst = worst_end = worst_index = 0
        gaps = []
        for index, (end, gap) in enumerate(self.intervals):
            if abs(end - gap - last) > _CONTINUITY_TOLERANCE_MS:
                discontinuities += 1
                hitches.current = misses.current = 0
            last = end
            if gap > worst:
                worst, worst_end, worst_index = gap, end, index
            if gap >= _HITCH_MS:
                hitches.add(gap)
            else:
                hitches.current = 0
            if budget is not None and gap > budget + budget_tolerance_ms:
                misses.add(gap)
            else:
                misses.current = 0
            gaps.append(gap)

        duration = sum(gaps)
        gaps.sort()
        low = None
        if n >= 100:
            tail = (n + 99) // 100
            low = round(1000 * tail / sum(gaps[i] for i in range(-tail, 0)), 2)

        def percentile(p: float) -> float:
            return round(gaps[ceil(p * n) - 1], 4)

        report = {
            'intervals': n, 'worst_index': worst_index,
            'p50_ms': percentile(.50), 'p95_ms': percentile(.95), 'p99_ms': percentile(.99),
            'max_ms': round(worst, 4), 'worst_end_ms': round(worst_end, 4),
            'mean_fps': round(1000 * n / duration, 2), 'one_percent_low_fps': low,
            'hitches': hitches.count, 'hitch_rate_pct': round(100 * hitches.count / n, 3),
            'observed_ms': round(duration, 4), 'hitches_per_s': round(1000 * hitches.count / duration, 4),
            'hitch_time_pct': round(100 * hitches.duration / duration, 3),
            'longest_hitch_streak': hitches.longest,
            'first_start_ms': round(first, 4), 'last_end_ms': round(last, 4),
            'coverage_pct': None if discontinuities else round(100 * duration / window_ms, 2),
            'discontinuities': discontinuities,
        }
        if budget is not None:
            report.update(target_fps=target_fps, budget_ms=round(budget, 6),
                          over_budget=misses.count, over_budget_pct=round(100 * misses.count / n, 3),
                          over_budget_time_pct=round(100 * misses.duration / duration, 3),
                          longest_over_budget_streak=misses.longest)
        return report


def window_timing(intervals: list[tuple[float, float]], window_ms: float,
                  target_fps: float | None, tolerance_ms: float) -> dict:
    """Compute the same timing statistics for a nonempty, ordered slice of one chain."""
    return _Chain(intervals=intervals).timing(window_ms, target_fps, tolerance_ms)


def _stage_ms(row: list[str], column: int | None) -> float | None:
    if column is None or row[column] == 'NA':
        return None
    try:
        value = float(row[column])
    except ValueError:
        return None
    return value if isfinite(value) and value >= 0 else None


def _summarize(csv: Iterable[str], *, pid: int, start_qpc: int, hz: int, window_ms: float,
               loss: dict | None, warnings: tuple[str, ...] = (), mode: FrameMode = 'display',
               target_fps: float | None = None, budget_tolerance_ms: float = _BUDGET_TOLERANCE_MS,
               output: dict[str, list[tuple[float, float]]] | None = None,
               stages: dict[str, list[tuple]] | None = None) -> dict:
    chains = defaultdict(_Chain)
    issues = list(warnings)
    if loss is None:
        issues.append('etw_loss_unknown')
    elif any(loss.values()):
        issues.append('etw_loss')

    # Reuse the small vocabulary of mode/type strings across all retained rows.
    labels: dict[str, str] = {}

    def label(row: list[str], column: int | None) -> str | None:
        if column is None or row[column] in ('', 'NA'):
            return None
        text = row[column]
        if len(text) > 64 or (len(labels) >= 64 and text not in labels):
            return 'Unknown'
        return labels.setdefault(text, text)

    rows_read = 0
    excluded = dict(invalid=0, timing_na=0, outside_window=0, chain_limit=0, omitted_chain=0)
    lines = iter(csv)
    names = next(lines, '').rstrip().split(',')
    header = {name: i for i, name in enumerate(names) if name}
    display = mode == 'display'
    interval_name = 'MsBetweenDisplayChange' if display else 'MsBetweenPresents'
    timing_na = {interval_name: 0}
    if display:
        timing_na['MsUntilDisplayed'] = 0
    # Missing timing can occur for chains that never display. Keep those
    # counts separately so they cannot displace chains with usable intervals.
    na_counts = Counter()
    na_limited = False
    identity = ('ProcessID', 'SwapChainAddress', 'TimeInQPC')
    if header and not header.keys() >= set(identity).union(timing_na):
        issues.append('missing_timing_columns')
    elif header:
        target = str(pid)
        process, swap, present = (header[key] for key in identity)
        interval = header[interval_name]
        delay_idx = header['MsUntilDisplayed'] if display else None
        sync_idx = header.get('SyncInterval')
        tearing_idx = header.get('AllowsTearing') if display else None
        present_idx, _, cpu_busy, cpu_wait, gpu_busy, gpu_wait, latency, mode_idx, kind_idx = map(header.get, STAGE_FIELDS)
        for line in lines:
            if rows_read == _MAX_ROWS:
                issues.append('row_limit')
                break
            rows_read += 1
            # PresentMon does not quote commas in the first column (exe name).
            row = line.rstrip().rsplit(',', len(names) - 1)
            if len(row) != len(names) or not 1 <= len(row[swap]) <= 18:
                excluded['invalid'] += 1
                continue
            if row[process] != target:
                raise RuntimeError('Unexpected PresentMon process ID')
            address = row[swap]
            missing_gap = row[interval] == 'NA'
            missing_delay = delay_idx is not None and row[delay_idx] == 'NA'
            if missing_gap or missing_delay:
                excluded['timing_na'] += 1
                if missing_gap:
                    timing_na[interval_name] += 1
                if missing_delay:
                    timing_na['MsUntilDisplayed'] += 1
                if address in na_counts or len(na_counts) < _MAX_CHAINS:
                    na_counts[address] += 1
                else:
                    na_limited = True
                continue
            try:
                gap = float(row[interval])
                end = (int(row[present]) - start_qpc) * 1000 / hz
                delay = float(row[delay_idx]) if delay_idx is not None else 0
                end += delay
            except (ValueError, OverflowError):
                excluded['invalid'] += 1
                continue
            if not (isfinite(end) and isfinite(gap) and gap > 0) or (display and delay <= 0):
                excluded['invalid'] += 1
                continue
            if end > window_ms or end < gap:
                excluded['outside_window'] += 1
                continue
            if address not in chains and len(chains) >= _MAX_CHAINS:
                excluded['chain_limit'] += 1
                continue
            chain = chains[address]
            if chain.intervals and end < chain.intervals[-1][0]:
                chain.out_of_order = True
            chain.intervals.append((end, gap))
            if sync := label(row, sync_idx):
                chain.sync[sync] += 1
            if display:
                if tearing := label(row, tearing_idx):
                    chain.tearing[tearing] += 1
                if presentation := label(row, mode_idx):
                    chain.modes[presentation] += 1
                if kind := label(row, kind_idx):
                    chain.types[kind] += 1
                if stages is not None:
                    chain.stages.append((_stage_ms(row, present_idx), delay,
                                         _stage_ms(row, cpu_busy), _stage_ms(row, cpu_wait),
                                         _stage_ms(row, gpu_busy), _stage_ms(row, gpu_wait),
                                         _stage_ms(row, latency), presentation, kind))

    ranked = sorted(chains, key=lambda name: len(chains[name].intervals), reverse=True)
    excluded['omitted_chain'] = sum(len(chains[name].intervals) for name in ranked[_REPORT_CHAINS:])
    reports = []
    for address in ranked[:_REPORT_CHAINS]:
        chain = chains[address]
        chain.timing_na_rows = na_counts.get(address, None if na_limited else 0)
        reports.append(chain.report(address, window_ms, target_fps, budget_tolerance_ms))
        if output is not None:
            output[address] = chain.intervals
        if stages is not None and display:
            stages[address] = chain.stages
    if excluded['chain_limit']:
        issues.append('chain_limit')
    if excluded['invalid']:
        issues.append('invalid_rows')
    shared_issues = issues.copy()
    for report in reports:
        chain_issues = shared_issues.copy()
        if report['discontinuities']:
            chain_issues.append(f'{mode}_discontinuities')
        elif report['coverage_pct'] < 90:
            chain_issues.append('coverage_below_90_pct')
        report.update(issues=chain_issues, status='partial' if chain_issues else 'ok')
        issues.extend(issue for issue in chain_issues if issue not in issues)
    if not reports:
        if not rows_read and 'missing_timing_columns' not in issues:
            issues.append('no_trace_rows')
        issues.append(f'no_{mode}_intervals')
    report = {
        'status': 'unavailable' if not reports else 'partial' if issues else 'ok',
        'pid': pid, 'window_ms': round(window_ms, 4), 'issues': issues,
        'mode': mode,
        'metric': ('Displayed changes, including generated/repeated frames; not native render FPS. '
                   'Application labels can include uninstrumented or repeated frames.'
                   if display else 'Application presents, including undisplayed submissions; not display FPS.'),
        'hitch_threshold_ms': _HITCH_MS, 'etw_loss': loss, 'invalid_rows': excluded['invalid'],
        'rows_read': rows_read, 'excluded_rows': excluded, 'timing_na': timing_na,
        'row_scope': 'Trace rows including setup/drain. Timing NA counts by column can overlap; not a drop count.',
        'one_percent_low_definition': '1000 / mean ms of slowest ceil(n/100) intervals; null below 100 intervals.',
        'time_pct_basis': 'Full durations of qualifying intervals / sum of accepted interval durations.',
        'target_fps': target_fps, 'budget_tolerance_ms': budget_tolerance_ms,
        'chains': reports, 'chains_omitted': len(ranked) - len(reports),
    }
    if not reports:
        report['next_step'] = ('Check that this PID is the active renderer and keep rendering during capture. '
                               'Try a longer capture for sparse updates.')
        if display:
            report['next_step'] += " Use frames='present' to measure submissions separately, not display FPS."
    if display:
        report['stage_scope'] = ('Ending row only; intervening submissions can lack display timing. '
                                 'Stage zeros can mean unavailable. Sync interval is requested, not effective.')
    return report


class FrameCapture:
    """Start a trace on entry; call begin_window immediately before sampling."""

    report: dict

    def __init__(self, pid: int, seconds: int, mode: FrameMode, processes: Processes, *,
                 target_fps: float | None = None, budget_tolerance_ms: float = _BUDGET_TOLERANCE_MS):
        self.processes = processes
        self.mode: FrameMode = mode
        if type(pid) is not int or not 1 <= pid <= 0xFFFFFFFF:
            raise ValueError('A positive Windows process ID is required.')
        if type(seconds) is not int or not 2 <= seconds <= 300:
            raise ValueError('Frame capture requires 2–300 whole seconds.')
        if target_fps is not None and not 1 <= target_fps <= 1000:
            raise ValueError('target_fps must be from 1 to 1000.')
        self.budget_tolerance_ms = budget_tolerance_ms
        self.pid = pid
        self.seconds = seconds
        self.target_fps = target_fps
        self.intervals: dict[str, list[tuple[float, float]]] = {}
        self.stages: dict[str, list[tuple]] = {}

    def __enter__(self):
        self._target = self.processes.identities[self.pid]
        with ExitStack() as stack:
            self._trace = Recorder(stack, self.pid, self.seconds, display=self.mode == 'display')
            self.recorder_pid = self._trace.process.pid
            self._stack = stack.pop_all()
        return self

    def begin_window(self) -> int:
        """Return the shared QPC origin for frame endpoints and sampler offsets."""
        self._start = qpc()
        return self._start

    def __exit__(self, exc_type, exc, traceback):
        with self._stack:
            if exc_type is not None:
                return
            elapsed = qpc() - self._start
            requested = self.seconds * QPC_HZ
            loss = self._trace.finish()
            # Check FILETIME after draining even for elevated processes we cannot open.
            self.processes.read()
            if self.processes.identities.get(self.pid) != self._target:
                self.report = {'status': 'unavailable', 'issues': ['target_exited_or_reused'],
                               'chains': [], 'pid': self.pid, 'mode': self.mode, 'etw_loss': loss,
                               'target_fps': self.target_fps, 'start_qpc': self._start, 'qpc_hz': QPC_HZ}
                return
            warnings = self._trace.diagnostics()
            if elapsed < requested:
                warnings += ('capture_ended_early',)
            self.report = _summarize(
                self._trace.csv, pid=self.pid, start_qpc=self._start, hz=QPC_HZ, mode=self.mode,
                window_ms=1000 * min(requested, elapsed) / QPC_HZ, loss=loss, warnings=warnings,
                target_fps=self.target_fps, budget_tolerance_ms=self.budget_tolerance_ms,
                output=self.intervals, stages=self.stages,
            )
            self.report.update(requested_ms=self.seconds * 1000, start_qpc=self._start, qpc_hz=QPC_HZ)
