"""Inspect disjoint phases of a saved recording without resampling or imputing data."""

from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterable
from math import isfinite
from operator import itemgetter

from .analysis import summarize
from .frames import window_timing

_LEADERS = {'cpu': 'cpu_pct', 'gpu': 'gpu_engine_pct', 'io': 'io_mib_s', 'private': 'private_mib'}
_END = itemgetter('elapsed_ms')


def _phase(points: list[dict], start: float, end: float, duration: float, metrics: list[str] | None) -> dict:
    if not (isfinite(start) and isfinite(end) and 0 <= start < end <= duration):
        raise ValueError(f'Choose finite bounds 0 <= start_ms < end_ms <= {duration} ms')
    # A process sample covers (previous endpoint, endpoint]. The first begins at the run origin.
    first = bisect_left(points, start, key=_END) + 1 if start else 0
    stop = bisect_right(points, end, key=_END)
    times, samples, widths = [], [], []
    issues = Counter()
    peaks, workers = {}, {}
    for index in range(first, stop):
        point = points[index]
        times.append(point['elapsed_ms'])
        widths.append(times[-1] - (points[index - 1]['elapsed_ms'] if index else 0))
        values = point['values']
        samples.append(values if metrics is None else {k: values[k] for k in metrics if k in values})
        issues.update(point.get('source_issues', ()))
        for key, leaders in (('background', peaks), ('workers', workers)):
            for kind, row in (point.get(key) or {}).items():
                field = _LEADERS[kind]
                if row and (kind not in leaders or row[field] > leaders[kind][field]):
                    leaders[kind] = {**row, 'elapsed_ms': point['elapsed_ms']}
    result = {'start_ms': start, 'end_ms': end, 'samples': len(times), 'source_issues': dict(issues),
              'background_peaks': peaks, 'worker_peaks': workers, 'sample_coverage_pct': 0,
              'metrics': summarize(samples, times, weights=widths)}
    if times:
        actual = points[first - 1]['elapsed_ms'] if first else 0
        result.update(first_offset=first, last_offset=stop - 1, sample_start_ms=actual,
                      sample_end_ms=times[-1], sample_coverage_pct=round(100 * (times[-1] - actual) / (end - start), 2))
    return result


def _frame_phases(phases: list[dict], report: dict, chain: dict, chunks: Iterable[tuple[int, list]]) -> None:
    frames = report['frames']
    events: list[list[tuple[float, float]]] = [[] for _ in phases]
    worst = [(0., 0)] * len(phases)
    full_issues = chain.get('issues', frames['issues'])
    local_flags = {'coverage_below_90_pct', f"{frames['mode']}_discontinuities"}
    for phase in phases:
        phase['frames'] = {'mode': frames['mode'], 'swapchain': chain['swapchain'], 'intervals': 0,
                           'crossing_intervals': 0, 'trace_status': frames['status'],
                           'chain_limitations': chain.get('limitations', []), 'chain_issues': full_issues,
                           'issues': [s for s in full_issues if s not in local_flags], 'status': 'unavailable'}
    # Sorted by end, not start: a long gap in the next chunk can straddle a boundary.
    last = max(p['end_ms'] for p in phases)
    for base, rows in chunks:
        if chain.get('discontinuities') == 0 and round(rows[0][0] - rows[0][1], 4) >= last:
            break
        for i, phase in enumerate(phases):
            start, end = phase['start_ms'], phase['end_ms']
            result = phase['frames']
            lo = bisect_right(rows, start, key=itemgetter(0))
            for j in range(lo, len(rows)):
                finish, gap = rows[j][0], rows[j][1]
                begin = round(finish - gap, 4)
                if begin >= end:
                    if chain.get('discontinuities') == 0:
                        break
                    continue
                if begin < start or finish > end:
                    result['crossing_intervals'] += 1
                    if gap > result.get('worst_crossing', {}).get('duration_ms', 0):
                        result['worst_crossing'] = {'index': base + j, 'start_ms': begin, 'end_ms': finish,
                                                    'duration_ms': gap}
                    continue
                if gap > worst[i][0]:
                    worst[i] = gap, base + j
                events[i].append((finish, gap))
    for i, phase in enumerate(phases):
        result = phase['frames']
        issues = result['issues']
        if result.get('worst_crossing', {}).get('duration_ms', 0) >= frames.get('hitch_threshold_ms', 50):
            issues.append('hitch_crosses_window_boundary')
        if not events[i]:
            issues.append('no_complete_intervals_in_window')
            continue
        result.update(window_timing(events[i], phase['end_ms'] - phase['start_ms'], report.get('target_fps'),
                                    report.get('budget_tolerance_ms') or 0))
        result['worst_index'] = worst[i][1]
        if result['intervals'] < 100:
            result['limitations'] = ['fewer_than_100_intervals']
        if result['discontinuities']:
            issues.append('window_discontinuities')
        elif result['coverage_pct'] < 90:
            issues.append('window_coverage_below_90_pct')
        result['status'] = 'partial' if issues else 'ok'


def inspect_windows(report: dict, points: list[dict], start: float, end: float,
                    before: float | None, until: float | None, metrics: list[str] | None,
                    selected: dict | None, chunks: Iterable[tuple[int, list]]) -> dict:
    if metrics is not None and (not metrics or not report['metrics'].keys() >= set(metrics)):
        raise ValueError('Choose metric names from the recording summary')
    duration = max(round(report['elapsed_s'] * 1000, 4), points[-1]['elapsed_ms'] if points else 0)
    window = _phase(points, start, end, duration, metrics)
    phases = [window]
    if before is not None or until is not None:
        if before is None or until is None or not (until <= start or end <= before):
            raise ValueError('Supply both baseline bounds and choose non-overlapping windows')
        phases.append(_phase(points, before, until, duration, metrics))
    if report.get('markers'):
        for phase in phases:
            phase['markers'] = [m for m in report['markers'] if phase['start_ms'] <= m['elapsed_ms'] < phase['end_ms']]
    if selected:
        _frame_phases(phases, report, selected, chunks)
    elif report['frames']:
        for phase in phases:
            phase['frames'] = {'status': 'unavailable', 'issues': report['frames']['issues'], 'intervals': 0,
                               'mode': report['frames']['mode'], 'reason': 'No retained frame intervals'}
    if any(not p['samples'] and not p.get('frames', {}).get('intervals')
           and not p.get('frames', {}).get('crossing_intervals') for p in phases):
        raise ValueError('No complete samples or frame intervals in a window; widen the bounds')
    result = {'id': report['id'], 'window': window, 'warnings': report['warnings'], 'end_reason': report['end_reason'],
              'scope': 'Means weighted by complete sample duration; other sensors can be skewed. '
                       'Boundary frames excluded from stats, reported separately. '
                       'Background peaks are sampled leaders outside the target tree, not causal findings.'}
    if len(phases) == 2:
        baseline = result['baseline'] = phases[1]
        deltas, omitted = {}, []
        names = metrics if metrics is not None else sorted(window['metrics'].keys() | baseline['metrics'].keys())
        for name in names:
            if all(p['sample_coverage_pct'] >= 80 and p['metrics'].get(name, {}).get('count') == p['samples']
                   for p in phases):
                deltas[name] = round(window['metrics'][name]['mean'] - baseline['metrics'][name]['mean'], 3)
            else:
                omitted.append(name)
        result.update(mean_deltas=deltas, omitted=omitted,
                      interpretation='Window minus baseline. Requires >=80% time coverage and all selected readings. '
                                     'Phases are not independent runs.')
    return result
