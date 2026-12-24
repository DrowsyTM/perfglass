"""Rank live activity and compare observed measurements, never causal verdicts."""

from collections import defaultdict
from datetime import datetime, timedelta
from itertools import pairwise
from math import ceil
from statistics import fmean, median
from typing import Literal, get_args

Statistic = Literal['mean', 'min', 'max', 'p95', 'change']
Sort = Literal['cpu', 'private', 'rss', 'read', 'write', 'gpu', 'vram', 'handles', 'pid']
SORT_FIELDS = {'cpu': 'cpu_pct', 'private': 'private_mib', 'rss': 'rss_mib', 'read': 'read_mib_s',
               'write': 'write_mib_s', 'gpu': 'gpu_engine_pct', 'vram': 'gpu_dedicated_mib',
               'handles': 'handles', 'pid': 'pid'}


def descendants(rows: dict[int, dict], root: int, known: dict[int, tuple[str, str]] | None = None) -> set[int]:
    """With recording state, retain proven members only while continuously observed."""
    children = defaultdict(list)
    for child, row in rows.items():
        parent = rows.get(row['parent_pid'])
        # A parent PID can outlive its original owner in a child's record.
        if parent and 0 < int(parent['created']) <= int(row['created']):
            children[parent['pid']].append(child)
    seen = set()
    pending = [root]
    if known is not None:
        pending.extend(pid for pid, (name, created) in known.items()
                       if pid != root and pid in rows and rows[pid]['created'] == created and rows[pid]['name'] == name)
        known.clear()
    while pending:
        pid = pending.pop()
        if pid not in seen:
            seen.add(pid)
            if known is not None:
                known[pid] = rows[pid]['name'], rows[pid]['created']
            pending.extend(children.get(pid, ()))
    return seen


def process_view(rows: dict[int, dict], sort_by: Sort, name: str | None, pid: int | None,
                 tree: bool, offset: int, limit: int) -> dict:
    if tree and pid is None:
        raise ValueError('tree requires a root pid')
    if pid is not None and pid not in rows:
        raise ValueError(f'PID {pid} not running at sample time')
    candidates = rows.values()
    if pid is not None:
        pids = descendants(rows, pid) if tree else (pid,)
        candidates = [rows[n] for n in pids]
    if name:
        needle = name.casefold()
        candidates = [r for r in candidates if needle in r['name'].casefold()]
    field = SORT_FIELDS[sort_by]
    if field == 'pid':
        ordered = sorted(candidates, key=lambda r: r['pid'])
    elif field == 'gpu_engine_pct':
        ordered = sorted(candidates, key=lambda r: (-r.get(field, r.get('gpu_engine_observed_pct', -1)), r['pid']))
    else:
        ordered = sorted(candidates, key=lambda r: (r.get(field) is None, -(r.get(field) or 0), r['pid']))
    page = [{k: round(v, 3) if isinstance(v, float) else v for k, v in row.items()}
            for row in ordered[offset:offset + limit]]
    view = {'matched': len(ordered), 'offset': offset,
            'next_offset': offset + limit if offset + limit < len(ordered) else None, 'rows': page}
    if any('gpu_engine_observed_pct' in r for r in page):
        view['gpu_scope'] = ('gpu_engine_observed_pct ranks only valid counters during engine churn or reset; '
                             'the true busiest engine may be missing.')
    if tree:
        view['tree_scope'] = 'Only live, creation-ordered links. Exited or unidentified parents break ancestry.'
    return view


def _tree_total(rows: dict[int, dict], tree: set[int], field: str) -> float | None:
    total = 0
    for pid in tree:
        value = rows[pid].get(field)
        if value is None:
            return None  # Never count a newly observed worker as idle.
        total += value
    return total


def target_metrics(rows: dict[int, dict], pid: int, tree: set[int]) -> dict:
    row = rows[pid]
    fields = ('cpu_pct', 'rss_mib', 'private_mib', 'read_mib_s', 'write_mib_s', 'gpu_engine_pct',
              'gpu_dedicated_mib', 'gpu_shared_mib', 'threads', 'handles')
    result = {f'target_{key}': row.get(key) for key in fields}
    result['tree_processes'] = len(tree)
    for field in ('private_mib', 'handles', 'threads', 'cpu_pct', 'read_mib_s', 'write_mib_s'):
        result[f'tree_{field}'] = _tree_total(rows, tree, field)
    return result


def summarize(samples: list[dict], at_ms: list[float] | None = None, *, weights: list[float] | None = None) -> dict:
    if at_ms is not None and len(at_ms) != len(samples):
        raise ValueError('Provide one timestamp per sample')
    columns = defaultdict(list)
    durations = defaultdict(list)
    extrema = {}
    for index, sample in enumerate(samples):
        for key, value in sample.items():
            if value is None:
                continue
            column = columns[key]
            if not column:
                extrema[key] = [index, index]
            else:
                low, high = extrema[key]
                if value < samples[low][key]:
                    extrema[key][0] = index
                elif value > samples[high][key]:
                    extrema[key][1] = index
            column.append(value)
            if weights is not None:
                durations[key].append(weights[index])
    summary = {}
    for key, values in columns.items():
        count = len(values)
        low, high = extrema[key]
        mean = fmean(values, weights=durations[key] if weights is not None else None)
        stats = {'mean': round(mean, 3), 'min': samples[low][key], 'max': samples[high][key],
                 'change': round(values[-1] - values[0], 3) if count > 1 else None, 'count': count}
        if at_ms is not None:
            stats.update(min_at_ms=at_ms[low], max_at_ms=at_ms[high])
        if count >= 20:
            values.sort()
            stats['p95'] = values[ceil(count * .95) - 1]
        summary[key] = stats
    return summary


def overview(report: dict) -> dict:
    """Short route from a completed capture to the relevant sample or interval."""
    def select(data, fields):
        return {key: data[key] for key in fields if key in data}

    result = select(report, ('id', 'started_at', 'scenario', 'variant', 'target', 'logical_count', 'elapsed_s',
                             'interval_ms', 'samples', 'end_reason', 'warnings', 'frames', 'markers',
                             'collector_cpu_ms', 'max_collection_ms'))
    result['compact'] = True
    result['source_issues'] = {k: select(v, ('status', 'samples', 'first_at_ms', 'engine_gap_samples'))
                               for k, v in report.get('source_issues', {}).items()}
    metrics = {}
    for key, stats in report['metrics'].items():
        if key in ('ram_available_mib', 'commit_free_mib') or key.endswith('_vram_free_mib'):
            fields = ('min', 'min_at_ms', 'count')
        elif key in ('target_private_mib', 'tree_private_mib', 'tree_processes'):
            fields = ('max', 'max_at_ms', 'change', 'count')
        elif key in ('cpu_pct', 'target_cpu_pct', 'tree_cpu_pct', 'target_hottest_thread_pct_one_logical',
                     'target_gpu_engine_pct') or key.endswith(('_busy_pct', '.gpu_engine_pct')):
            fields = ('mean', 'max', 'max_at_ms', 'count')
        else:
            continue
        metrics[key] = select(stats, fields)
    result.update(metrics=metrics, extra_metrics=len(report['metrics']) - len(metrics))
    if attribution := report.get('attribution'):
        result['attribution'] = select(attribution, ('peaks', 'worker_peaks', 'private_growth',
                                                    'unidentified_process_samples', 'limitations'))
    if frames := report.get('frames'):
        brief = select(frames, ('mode', 'status', 'issues', 'target_fps', 'budget_tolerance_ms', 'chains_omitted',
                                'etw_loss', 'hitch_threshold_ms', 'rows_read', 'next_step'))
        brief['chains'] = [select(chain, ('swapchain', 'status', 'issues', 'limitations', 'intervals', 'coverage_pct',
                                          'mean_fps', 'p50_ms', 'p95_ms', 'p99_ms', 'one_percent_low_fps', 'max_ms',
                                          'worst_index', 'worst_end_ms', 'hitches', 'over_budget_pct'))
                           for chain in frames['chains']]
        result['frames'] = brief
    return result


def _delta(a: float, b: float) -> dict:
    return {'before': a, 'after': b, 'delta': round(b - a, 3),
            'relative_pct': round(100 * (b - a) / a, 2) if a else None}


_FRAME_SETTINGS = ('present_modes', 'frame_types', 'sync_intervals', 'allows_tearing')
_FRAME_FIELDS = ('mean_fps', 'p50_ms', 'p95_ms', 'p99_ms', 'max_ms', 'hitch_rate_pct',
                 'one_percent_low_fps', 'hitches', 'hitches_per_s', 'hitch_time_pct', 'longest_hitch_streak')
_BUDGET_FIELDS = ('over_budget', 'over_budget_pct', 'over_budget_time_pct', 'longest_over_budget_streak')


def _target_name(run: dict) -> str | None:
    target = run['target']
    return None if target is None else target.get('name', '').strip().casefold()


def _differences(runs: list[dict], *, within_group: bool = False) -> dict[str, str]:
    """Compare settings, not process IDs, swapchain addresses or observation counts."""
    first = runs[0]
    changed = {}
    for key in ('scenario', 'seconds', 'interval_ms', 'target_fps', 'budget_tolerance_ms', 'mean_basis'):
        for run in runs:
            if run.get(key) != first.get(key):
                changed[key] = f'Different {key}: {first.get(key)} vs {run.get(key)}'
                break
    if within_group and any(run.get('variant', '') != first.get('variant', '') for run in runs):
        changed['variant'] = 'Different variant labels'
    environments = [run['environment'] for run in runs]
    for key in sorted(set().union(*environments)):
        if any(env.get(key) != environments[0].get(key) for env in environments):
            changed[key] = f'Different {key}'
    if len({_target_name(run) for run in runs}) > 1:
        changed['target'] = 'Different target executable; target and frame deltas withheld'
    if len({(run['frames'] or {}).get('mode') for run in runs}) > 1:
        changed['mode'] = 'Different frame capture modes; frame deltas withheld'
    chains = [frames['chains'][0] for run in runs
              if (frames := run['frames']) and frames['status'] == 'ok' and len(frames['chains']) == 1]
    for key in _FRAME_SETTINGS:
        if len({frozenset(chain.get(key, ())) for chain in chains}) > 1:
            changed[key] = f'Different {key}; frame deltas withheld'
    return changed


def _frame_chains(runs: list[dict], changed: dict, same_target: bool, warnings: list[str]) -> list[dict]:
    if not any(run['frames'] for run in runs):
        return []
    if not same_target or 'mode' in changed or any(key in changed for key in _FRAME_SETTINGS):
        return []
    if 'target_fps' in changed or 'budget_tolerance_ms' in changed:
        warnings.append('Different frame budgets; frame deltas withheld')
        return []
    if any(run['end_reason'] != 'duration' for run in runs):
        warnings.append('Early stop; frame deltas withheld')
        return []
    chains = []
    for run in runs:
        frames = run['frames']
        if not frames or frames['status'] != 'ok' or not frames.get('mode'):
            warnings.append('Frame capture absent or incomplete; no frame comparison')
            return []
        if len(frames['chains']) != 1 or frames.get('chains_omitted'):
            warnings.append('Multiple or ambiguous swapchains; no frame comparison')
            return []
        chain = frames['chains'][0]
        if chain.get('discontinuities') or (chain.get('coverage_pct') or 0) < 90:
            warnings.append('Frame coverage unknown, below 90% or discontinuous; no frame comparison')
            return []
        chains.append(chain)
    if min(chain['intervals'] for chain in chains) < 100:
        warnings.append('Fewer than 100 frame intervals; tail percentiles are unstable')
    if any(len(chains[0].get(key, ())) > 1 for key in _FRAME_SETTINGS):
        warnings.append('Mixed frame types or presentation settings; frame deltas withheld')
        return []
    return chains


def _spread(values: list[float]) -> tuple[float, list[float], float]:
    center = median(values)
    mad = median(abs(x - center) for x in values)
    return center, [min(values), max(values)], round(mad, 5)


def _compare(baseline: list[dict], candidate: list[dict], metrics: list[str] | None = None,
             statistic: str = 'mean') -> dict:
    if statistic not in get_args(Statistic):
        raise ValueError('Choose a summary statistic: mean, min, max, p95 or change')
    runs = baseline + candidate
    repeated = len(runs) > 2
    changed = _differences(runs)
    warnings = []
    if any(not run['scenario'].strip() for run in runs):
        warnings.append('Workload not labeled; verify conditions manually')
    elapsed = [run['elapsed_s'] for run in runs]
    spans = sorted((datetime.fromisoformat(run['started_at']), run['elapsed_s']) for run in runs if run.get('started_at'))
    if any(start + timedelta(seconds=length) > next_start for (start, length), (next_start, _) in pairwise(spans)):
        warnings.append('Captures overlap in time; do not treat them as independent trials')
    if max(elapsed) > min(elapsed) * 1.1:
        changed['elapsed_s'] = 'Measured durations differ by more than 10%'
    if min(elapsed) < 10:
        warnings.append('Short recording (under 10 seconds); transient activity may dominate')
    if min(run['samples'] for run in runs) < 5:
        warnings.append('Fewer than five system samples')
    if repeated:
        if min(len(baseline), len(candidate)) < 3:
            warnings.append('Fewer than three runs in a group; repeat to assess spread')
        if len(baseline) != len(candidate):
            warnings.append('Unequal group sizes; balance the repeats')
    for group, label in ((baseline, 'before'), (candidate, 'after')):
        notes = {}
        for run in group:
            if run['end_reason'] != 'duration':
                notes[run['end_reason']] = None
            for note in run['warnings']:
                notes[note] = None
        warnings.extend(f'{label}: {note}' for note in notes)

    same_target = ('target' not in changed and bool(_target_name(runs[0]))
                   and not any(run['end_reason'] == 'target_exited_or_reused' for run in runs))
    available = set().union(*(run['metrics'] for run in runs))
    if metrics is not None and (not metrics or not available.issuperset(metrics)):
        raise ValueError('Choose metric names from either recording summary')
    keys = sorted(available if metrics is None else set(metrics))
    if not same_target and 'target' not in changed and (
            any(run['target'] is not None or run['frames'] for run in runs)
            or any(key.startswith(('target_', 'tree_')) for key in available)):
        changed['target'] = 'Missing or unknown target executable; target and frame deltas withheld'

    overlap = False

    def difference(values: list[float], reliable: bool) -> dict:
        nonlocal overlap
        if not repeated:
            return _delta(values[0], values[1])
        before, left, left_mad = _spread(values[:len(baseline)])
        after, right, right_mad = _spread(values[len(baseline):])
        intersects = left[0] <= right[1] and right[0] <= left[1]
        overlap |= intersects
        return {**_delta(before, after), 'before_range': left, 'after_range': right,
                'before_mad': left_mad, 'after_mad': right_mad,
                'status': 'separated_ranges' if reliable and not intersects else 'inconclusive'}

    chains = _frame_chains(runs, changed, same_target, warnings)
    # Later caveats are metric-specific. Missing raw counts, for instance,
    # do not change the evidence for a rate or a CPU measurement.
    comparable = not changed and not warnings
    frames = {}
    if chains:
        fields = _FRAME_FIELDS + (_BUDGET_FIELDS if runs[0].get('target_fps') else ())
        exposure = [chain.get('observed_ms', run['elapsed_s'] * 10 * chain['coverage_pct'])
                    for run, chain in zip(runs, chains, strict=True)]
        if max(exposure) > 1.01 * min(exposure):
            warnings.append('Observed frame time differs by over 1%; compare rates, not raw counts')
            fields = tuple(k for k in fields if k not in ('hitches', 'over_budget'))
        for key in fields:
            values = [value for chain in chains if (value := chain.get(key)) is not None]
            if len(values) == len(chains):
                frames[key] = difference(values, comparable)
            elif values:
                warnings.append(f'Incomplete frame metric {key}; delta withheld')

    # These gates affect sampled statistics, not independent frame events.
    counters_comparable = comparable
    if statistic in ('min', 'max', 'p95') and any(
            r['samples'] * r['interval_ms'] != r['seconds'] * 1000 for r in runs):
        warnings.append('Sample counts differ from the requested cadence; extrema and sample p95 can be biased')
        counters_comparable = False
    if statistic == 'change':
        spans_ms = [span for r in runs if (span := r.get('sample_span_ms')) is not None]
        if len(spans_ms) != len(runs):
            warnings.append('First-to-last sample span unavailable; net changes are descriptive only')
            counters_comparable = False
        elif max(spans_ms) > 1.01 * min(spans_ms):
            warnings.append('First-to-last sample spans differ by over 1%; net changes are not rates')
            counters_comparable = False

    unstable_engines = False
    for label, group in (('before', baseline), ('after', candidate)):
        affected = 0
        for run in group:
            issue = run.get('source_issues', {}).get('gpu_windows', {})
            if (issue.get('engine_gap_samples') or issue.get('engine_churn') or issue.get('status') == 'unavailable'
                    or {'query', 'engine'}.intersection(issue.get('errors', {}))):
                affected += 1
        if affected:
            unstable_engines = True
            warnings.append(f'{label}: gpu_windows engine gaps or churn in {affected} run(s); '
                            'affected peaks omitted, remaining engine deltas are descriptive')

    deltas = {}
    omitted = []
    adapters = {}
    for key in keys:
        if key.startswith(('target_', 'tree_')) and not same_target:
            omitted.append(key)
            continue
        if key.startswith('nv'):
            index = key.partition('_')[0]
            if index not in adapters:
                # Recording stores [name, UUID]. Device order can change across runs.
                identities = [run['environment'].get('nvidia_adapters', {}).get(index) for run in runs]
                adapters[index] = all(device and device[1] and device == identities[0] for device in identities)
                if not adapters[index]:
                    warnings.append(f'{index}: missing or different adapter UUID or name; index deltas withheld')
            if not adapters[index]:
                omitted.append(key)
                continue
        values = []
        for run in runs:
            metric = run['metrics'].get(key)
            if not metric or metric['count'] != run['samples'] or metric.get(statistic) is None:
                omitted.append(key)
                break
            values.append(metric[statistic])
        else:
            reliable = counters_comparable and not (unstable_engines and key.endswith('gpu_engine_pct'))
            delta = deltas[key] = difference(values, reliable)
            if statistic == 'change':
                delta['relative_pct'] = None  # A signed net change has no meaningful percentage baseline.
            elif not repeated and statistic in ('min', 'max'):
                for side, run in zip(('before', 'after'), runs, strict=True):
                    delta[f'{side}_at_ms'] = run['metrics'][key].get(f'{statistic}_at_ms')

    if omitted:
        warnings.append(f'Some metrics lacked {statistic}, complete coverage or matching identity across runs')
    interpretation = 'After minus before. Descriptive only; matching metadata does not establish causation.'
    if statistic == 'change':
        interpretation += ' Change is last minus first valid reading, not a rate.'
    elif statistic == 'p95':
        interpretation += ' Sample p95 requires at least 20 readings per run.'
    if repeated:
        interpretation += (f' Medians of per-run {statistic} values or frame statistics, ranges and median absolute deviations.'
                           ' Separated ranges do not establish significance.')
        if overlap:
            warnings.append('Overlapping or touching run ranges are inconclusive')
    return {'status': 'mismatch' if changed else 'caution' if warnings else 'matched_metadata',
            'warnings': [*changed.values(), *warnings],
            'baseline': [run['id'] for run in baseline] if repeated else baseline[0]['id'],
            'candidate': [run['id'] for run in candidate] if repeated else candidate[0]['id'],
            'interpretation': interpretation, f'{statistic}_deltas': deltas, 'omitted': omitted, 'frame_deltas': frames}


def compare(before: dict, after: dict) -> dict:
    if before['id'] == after['id']:
        raise ValueError('Choose two distinct recordings')
    return _compare([before], [after])


def compare_runs(baseline: list[dict], candidate: list[dict], metrics: list[str] | None = None,
                 statistic: str = 'mean') -> dict:
    """Use one observation per completed recording; never pool samples or frame intervals."""
    if not 1 <= len(baseline) <= 10 or not 1 <= len(candidate) <= 10:
        raise ValueError('Choose 1–10 recordings per group')
    if len({run['id'] for group in (baseline, candidate) for run in group}) != len(baseline) + len(candidate):
        raise ValueError('Choose distinct recording IDs within and across both groups')
    for label, group in (('baseline', baseline), ('candidate', candidate)):
        if len(group) > 1 and (changed := _differences(group, within_group=True)):
            raise ValueError(f'Incompatible {label} recordings: {"; ".join(changed.values())}')
    return _compare(baseline, candidate, metrics, statistic)
