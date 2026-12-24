"""Recording-local process leaders and private-memory trends, never causal verdicts."""

from array import array
from dataclasses import dataclass, field
from heapq import nlargest
from itertools import chain, combinations, pairwise
from math import isfinite
from operator import itemgetter
from statistics import median, median_low


_FIELDS = {'cpu': 'cpu_pct', 'gpu': 'gpu_engine_pct', 'io': 'io_mib_s', 'private': 'private_mib'}
_COVERAGE = .8
_MIN_GROWTH = 8
_MAX_FIT_POINTS = 25


@dataclass(slots=True)
class _Track:
    """One uninterrupted identity and tree membership, starting at a tick index."""

    pid: int
    created: str
    name: str
    in_tree: bool
    start: int
    private: array = field(default_factory=lambda: array('d'))
    # In _FIELDS order. Missing windows contribute neither time nor activity.
    totals: list[float] = field(default_factory=lambda: [0.] * len(_FIELDS))
    valid_ms: list[float] = field(default_factory=lambda: [0.] * len(_FIELDS))
    active_ms: list[float] = field(default_factory=lambda: [0.] * len(_FIELDS))
    counts: list[int] = field(default_factory=lambda: [0] * len(_FIELDS))

    def owner(self) -> dict:
        name = self.name if len(self.name) <= 48 else self.name[:45] + '...'
        return {'pid': self.pid, 'created': self.created, 'name': name}


def _growth(track: _Track, times: list[float]) -> float | None:
    values = track.private
    n = len(values)
    start = track.start
    span = times[start + n - 1] - times[start]
    if n < _MIN_GROWTH or span < _COVERAGE * (times[-1] - times[0]) or values[-1] <= values[0]:
        return None

    # Theil-Sen on evenly spaced observations, keeping both endpoints. Bound
    # pair work even for long soaks, but always divide by actual elapsed time.
    points = range(n) if n <= _MAX_FIT_POINTS else [
        round(i * (n - 1) / (_MAX_FIT_POINTS - 1)) for i in range(_MAX_FIT_POINTS)]
    slopes = [(values[b] - values[a]) / (times[start + b] - times[start + a])
              for a, b in combinations(points, 2)]
    # A single level shift can give a positive median. Require broader support.
    if sum(s > 0 for s in slopes) * 3 < len(slopes) * 2:
        return None
    return median(slopes) * 60_000


class Attribution:
    """Observe one Workloads.read table per tick. Elapsed time is relative to priming."""

    def __init__(self, root_pid: int | None = None):
        self._root = root_pid
        self.workers: dict = {}
        self._worker_peaks: dict[str, dict | None] = dict.fromkeys(_FIELDS)
        self._times: list[float] = []
        self._measured_ms = 0.
        self._unidentified = 0
        self._live: dict[int, _Track] = {}
        self._ended: list[_Track] = []
        self._peaks: dict[str, dict | None] = dict.fromkeys(_FIELDS)

    def observe(self, elapsed_ms: float, rows: dict[int, dict], target_tree: set[int], *,
                process_window_ms: float | None = None, observers: set[int] | None = None) -> dict:
        """Return positive leaders outside the current target tree, or null per metric."""
        index = len(self._times)
        width = process_window_ms if process_window_ms is not None else elapsed_ms - (self._times[-1] if index else 0)
        self._measured_ms += width
        self._times.append(elapsed_ms)
        previous = self._live
        self._live = {}
        peer_highs = [0.] * len(_FIELDS)
        peers: list[_Track | None] = [None] * len(_FIELDS)
        worker_highs = [0.] * len(_FIELDS)
        workers: list[_Track | None] = [None] * len(_FIELDS)
        for pid, row in rows.items():
            if observers and pid in observers:
                continue
            created = row['created']
            if created == '0':
                self._unidentified += 1
                continue
            inside = pid in target_tree
            track = previous.get(pid)
            if (track is not None and track.created == created and track.name == row['name']
                    and track.in_tree == inside):
                del previous[pid]
            else:
                track = _Track(pid, created, row['name'], inside, index)
            self._live[pid] = track
            private = row['private_mib']
            track.private.append(private)
            if inside and (self._root is None or pid == self._root):
                continue
            highs, leaders = (worker_highs, workers) if inside else (peer_highs, peers)

            read, write = row['read_mib_s'], row['write_mib_s']
            io = read + write if read is not None and write is not None else None
            for i, value in enumerate((row['cpu_pct'], row.get('gpu_engine_pct'), io, private)):
                if value is None:
                    continue
                track.counts[i] += 1
                track.valid_ms[i] += width
                if value > 0:
                    track.totals[i] += value * width
                    track.active_ms[i] += width
                    if value > highs[i]:
                        highs[i] = value
                        leaders[i] = track

        # A retired segment can never recover lost coverage. Retain only
        # segments still eligible, not a table of every PID seen in a run.
        if previous or self._ended:
            minimum = max(3, len(self._times) * _COVERAGE)
            self._ended = [p for p in chain(self._ended, previous.values()) if len(p.private) >= minimum]

        if self._root is not None:
            self.workers = self._leaders(workers, worker_highs, self._worker_peaks, elapsed_ms)
        return self._leaders(peers, peer_highs, self._peaks, elapsed_ms)

    @staticmethod
    def _leaders(leaders, highs, peaks, elapsed_ms):
        context = {}
        for i, (key, metric) in enumerate(_FIELDS.items()):
            leader = leaders[i]
            high = round(highs[i], 3)
            if leader is None or not high:
                context[key] = None
                continue
            context[key] = {**leader.owner(), metric: high}
            peak = peaks[key]
            if peak is None or high > peak[metric]:
                peaks[key] = {**context[key], 'elapsed_ms': elapsed_ms}
        return context

    def _sustained(self, i: int, metric: str, limit: int, inside: bool = False) -> list[dict]:
        elapsed = self._measured_ms
        minimum = max(3, _COVERAGE * len(self._times))
        ranked = ((p.totals[i] / p.valid_ms[i], p) for p in chain(self._live.values(), self._ended)
                  if p.in_tree == inside and p.counts[i] >= minimum and p.valid_ms[i] >= _COVERAGE * elapsed
                  and p.active_ms[i] >= .5 * p.valid_ms[i])
        return [{**p.owner(), f'mean_{metric}': round(mean, 3),
                 'coverage_pct': round(100 * p.valid_ms[i] / elapsed, 1)}
                for mean, p in nlargest(limit, ranked, key=itemgetter(0)) if round(mean, 3)]

    def _growers(self, inside: bool) -> list[dict]:
        minimum = _COVERAGE * len(self._times)
        ranked = ((rate, p) for p in chain(self._live.values(), self._ended)
                  if p.in_tree == inside and len(p.private) >= minimum
                  and (rate := _growth(p, self._times)) is not None)
        return [{**p.owner(), 'mib_per_min': round(rate, 3), 'change_mib': round(p.private[-1] - p.private[0], 3),
                 'start_mib': round(p.private[0], 3), 'end_mib': round(p.private[-1], 3),
                 'start_ms': self._times[p.start], 'end_ms': self._times[p.start + len(p.private) - 1],
                 'samples': len(p.private)}
                for rate, p in nlargest(2, ranked, key=itemgetter(0)) if round(rate, 3)]

    def report(self) -> dict:
        times = self._times
        notes = ['Peers exclude tree. I/O not disk-only.',
                 '80%+ coverage. Time-weighted means: 3+ samples, 50%+ active. Growth: 8+, not proof of leaks.']
        result = {'peaks': self._peaks.copy(), 'sustained': {k: [] for k in _FIELDS},
                  'private_growth': {'outside_tree': [], 'target_tree': []}, 'limitations': notes}
        if self._root is not None:
            notes.append('Worker rankings exclude the target root and observers.')
            result.update(worker_peaks=self._worker_peaks.copy(), worker_sustained={k: [] for k in _FIELDS})
        if self._unidentified:
            result['unidentified_process_samples'] = self._unidentified
            notes.append('Rows without a creation time excluded from attribution.')
        intervals = [b - a for a, b in pairwise(times)]
        if times and (times[0] < 0 or not all(map(isfinite, times)) or any(t <= 0 for t in intervals)):
            result['peaks'] = dict.fromkeys(_FIELDS)
            if self._root is not None:
                result['worker_peaks'] = dict.fromkeys(_FIELDS)
            notes.append('Nonmonotonic or invalid elapsed times; highlights withheld.')
        elif len(times) >= 3:
            # Include the primed interval. On short runs a single late tick
            # must not inflate its own reference cadence.
            if times[0] > 0:
                intervals.append(times[0])
            if max(intervals) > 2.5 * median_low(intervals):
                notes.append('Sampling gap over 2.5x median cadence; rankings withheld.')
            else:
                result['sustained'] = {k: self._sustained(i, metric, 2 if k == 'cpu' else 1)
                                       for i, (k, metric) in enumerate(_FIELDS.items())}
                if self._root is not None:
                    result['worker_sustained'] = {k: self._sustained(i, metric, 1, inside=True)
                                                  for i, (k, metric) in enumerate(_FIELDS.items())}
                result['private_growth'] = {'outside_tree': self._growers(False), 'target_tree': self._growers(True)}
        return result
