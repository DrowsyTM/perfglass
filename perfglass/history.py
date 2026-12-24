"""One transaction per completed run, shared by local CLI and MCP processes."""

import json
import sqlite3
import zlib
from bisect import bisect_left, bisect_right
from contextlib import closing, contextmanager
from math import isfinite
from pathlib import Path

from .paths import data_directory

_RETAIN = 50
_CHUNK = 1024


def _encode(data) -> str:
    return json.dumps(data, separators=(',', ':'), allow_nan=False)


def timeline_page(run_id: str, points: list[dict], offset: int, limit: int, at_ms: float | None) -> dict:
    size = len(points)
    if at_ms is not None:
        if offset:
            raise ValueError('Choose either at_ms or an offset')
        offset = bisect_left(points, at_ms, key=lambda p: p['elapsed_ms'])
        if not isfinite(at_ms) or at_ms < 0 or offset >= size:
            raise ValueError('Time outside sampled windows; check elapsed_ms of the final sample')
        limit = limit or 1
    return {'id': run_id, 'offset': offset, 'samples': size,
            'next_offset': offset + limit if offset + limit < size else None, 'timeline': points[offset:offset + limit]}


def _chunks(key: str, timeline: list[dict], intervals: dict, stages: dict):
    # Peak-indexed chunks let a sparse hitch query skip regular frames without
    # storing one SQLite row per frame. Stage columns belong to the ending row.
    ends = [p['elapsed_ms'] for p in timeline]
    for chain, events in intervals.items():
        columns = stages.get(chain)
        if columns is not None and len(columns) != len(events):
            raise ValueError('Mismatched interval and stage counts')
        for base in range(0, len(events), _CHUNK):
            rows = []
            peak = 0
            earliest = float('inf')
            for i in range(base, min(base + _CHUNK, len(events))):
                end, gap = events[i]
                peak = max(peak, gap)
                end = round(end, 4)
                begin = round(end - gap, 4)
                earliest = min(earliest, begin)
                first = bisect_right(ends, begin)
                sample = bisect_left(ends, end)
                rows.append((end, gap, first if first < len(ends) else None,
                             sample if sample < len(ends) else None, columns[i] if columns else None))
            yield (key, chain, base, peak, zlib.compress(_encode(rows).encode(), 1)), earliest, rows[-1][0]


def _blocks(db: sqlite3.Connection, run_id: str, chain: str, start: float, end: float | None, *,
            before: float | None = None, until: float | None = None, offset: int = 0, minimum: float = 0):
    # Historical chunks without time bounds still use the peak and offset index.
    # Bounds are conservative: a long interval can cross one or both windows.
    chunks = db.execute('''SELECT base, payload FROM frame_chunks
                           LEFT JOIN frame_bounds USING (run_id, chain, base)
                           WHERE run_id=? AND chain=? AND base>=? AND peak>=?
                             AND (earliest IS NULL OR (latest>? AND (? IS NULL OR earliest<?))
                                 OR (latest>? AND earliest<?))
                           ORDER BY base''',
                        (run_id, chain, offset - offset % _CHUNK, minimum, start, end, end, before, until))
    for base, payload in chunks:
        yield base, json.loads(zlib.decompress(payload))


def _frame_context(events: list[dict], points: list[dict]) -> dict:
    # Use the stored mapping, not a nominal cadence. Multiple frames can share
    # one sample, and a final frame can extend beyond the measured timeline.
    offsets = set()
    for event in events:
        first, last = event['first_sample_offset'], event['sample_offset']
        if first is not None:
            offsets.update(range(first, len(points) if last is None else last + 1))
    context = []
    for offset in sorted(offsets)[:5]:
        point = points[offset]
        sample = {k: point[k] for k in ('elapsed_ms', 'process_window_ms', 'workers', 'background', 'target_gpu_engine',
                                        'target_gpu_engine_observed', 'source_issues', 'target_foreground', 'devices',
                                        'gpu_engine_observed_pct')
                  if k in point}
        sample['offset'] = offset
        sample['values'] = {k: v for k, v in point['values'].items() if v is not None and (
            k in ('cpu_pct', 'busiest_logical_pct', 'target_cpu_pct', 'tree_cpu_pct', 'target_gpu_engine_pct',
                  'disk_ms_per_transfer', 'processor_queue', 'pages_in_s') or k.endswith('_busy_pct'))}
        if usage := point.get('thread_usage'):
            sample['thread_status'] = usage['status']
            if usage['rows']:
                sample['hot_thread'] = usage['rows'][0]
        context.append(sample)
    return {'context': context, 'context_omitted': len(offsets) - len(context),
            'context_scope': 'First five distinct overlapping process windows, not frame-level measurements or causes. '
                             'Use get_recording with offset and limit for all counters.'}


class History:
    def __init__(self, root: Path | None = None):
        self.root = root if root is not None else data_directory()
        self.path = self.root / 'history.sqlite3'

    @contextmanager
    def _open(self):
        self.root.mkdir(exist_ok=True, parents=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('PRAGMA foreign_keys = ON')
            db.execute('''CREATE TABLE IF NOT EXISTS runs(
                id TEXT PRIMARY KEY, metadata TEXT NOT NULL, summary TEXT NOT NULL, timeline TEXT NOT NULL
            )''')
            db.execute('''CREATE TABLE IF NOT EXISTS frame_chunks(
                run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                chain TEXT NOT NULL, base INTEGER NOT NULL, peak REAL NOT NULL, payload BLOB NOT NULL,
                PRIMARY KEY (run_id, chain, base)
            ) WITHOUT ROWID''')
            db.execute('''CREATE TABLE IF NOT EXISTS frame_bounds(
                run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                chain TEXT NOT NULL, base INTEGER NOT NULL, earliest REAL NOT NULL, latest REAL NOT NULL,
                PRIMARY KEY (run_id, chain, base)
            ) WITHOUT ROWID''')
            yield db

    def save(self, summary: dict, timeline: list[dict], intervals: dict | None = None, stages: dict | None = None) -> None:
        metadata = {key: summary[key] for key in ('id', 'started_at', 'scenario', 'target', 'elapsed_s',
                                                  'samples', 'end_reason')}
        metadata['variant'] = summary.get('variant', '')
        frames = summary['frames']
        metadata['frames'] = {'status': frames['status'], 'mode': frames['mode']} if frames else None
        with self._open() as db:
            db.execute('INSERT INTO runs VALUES(?,?,?,?)',
                       (summary['id'], _encode(metadata), _encode(summary), _encode(timeline)))
            if intervals:
                for chunk, earliest, latest in _chunks(summary['id'], timeline, intervals, stages or {}):
                    db.execute('INSERT INTO frame_chunks VALUES(?,?,?,?,?)', chunk)
                    db.execute('INSERT INTO frame_bounds VALUES(?,?,?,?,?)', (*chunk[:3], earliest, latest))
            db.execute('DELETE FROM runs WHERE rowid IN (SELECT rowid FROM runs ORDER BY rowid DESC LIMIT -1 OFFSET ?)',
                       (_RETAIN,))

    def recent(self, limit: int) -> dict:
        if not self.path.exists():
            return {'recordings': []}
        with self._open() as db:
            rows = db.execute('SELECT metadata FROM runs ORDER BY rowid DESC LIMIT ?', (limit,))
            return {'recordings': [json.loads(row[0]) for row in rows]}

    @staticmethod
    def _load(db: sqlite3.Connection, run_id: str, *, timeline: bool = False):
        query = 'SELECT timeline FROM runs WHERE id=?' if timeline else 'SELECT summary FROM runs WHERE id=?'
        row = db.execute(query, (run_id,)).fetchone()
        if not row:
            raise ValueError(f'Unknown or expired recording: {run_id}')
        return json.loads(row[0])

    def get(self, run_id: str, offset: int = 0, limit: int = 0, at_ms: float | None = None) -> dict:
        page = bool(limit or at_ms is not None)
        if offset and not page:
            raise ValueError('A timeline offset requires a positive limit')
        with self._open() as db:
            data = self._load(db, run_id, timeline=page)
        return timeline_page(run_id, data, offset, limit, at_ms) if page else data

    def compare(self, baseline: str | list[str], candidate: str | list[str], metrics: list[str] | None = None,
                statistic: str = 'mean') -> dict:
        from .analysis import compare_runs
        left = [baseline] if isinstance(baseline, str) else baseline
        right = [candidate] if isinstance(candidate, str) else candidate
        if not (1 <= len(left) <= 10 and 1 <= len(right) <= 10):
            raise ValueError('Provide 1–10 recording IDs per group')
        with self._open() as db:
            db.execute('BEGIN')  # Hold one consistent view while the retention window moves.
            before = [self._load(db, key) for key in left]
            after = [self._load(db, key) for key in right]
        return compare_runs(before, after, metrics, statistic)

    @staticmethod
    def _chain(db: sqlite3.Connection, run_id: str, frames: dict | None, swapchain: str | None) -> dict:
        chains = [row[0] for row in db.execute('SELECT DISTINCT chain FROM frame_chunks WHERE run_id=?', (run_id,))]
        if not chains or not frames:
            raise ValueError('No frame intervals retained. Check the frame report or record with frames enabled.')
        if swapchain is None and len(chains) == 1:
            swapchain = chains[0]
        if swapchain not in chains:
            raise ValueError(f'Choose a retained swapchain: {", ".join(chains)}')
        return next(c for c in frames['chains'] if c['swapchain'] == swapchain)

    def window(self, run_id: str, start_ms: float, end_ms: float,
               baseline_start_ms: float | None = None, baseline_end_ms: float | None = None,
               metrics: list[str] | None = None, swapchain: str | None = None) -> dict:
        from .windows import inspect_windows
        with self._open() as db:
            db.execute('BEGIN')
            report = self._load(db, run_id)
            points = self._load(db, run_id, timeline=True)
            frames = report['frames']
            selected = None
            chunks = ()
            if swapchain is not None or (frames and frames['chains'] and
                    db.execute('SELECT 1 FROM frame_chunks WHERE run_id=? LIMIT 1', (run_id,)).fetchone()):
                selected = self._chain(db, run_id, frames, swapchain)
                chunks = _blocks(db, run_id, selected['swapchain'], start_ms, end_ms,
                                 before=baseline_start_ms, until=baseline_end_ms)
            return inspect_windows(report, points, start_ms, end_ms, baseline_start_ms, baseline_end_ms, metrics,
                                   selected, chunks)

    def frame_page(self, run_id: str, swapchain: str | None = None, min_ms: float = 0,
                   offset: int = 0, limit: int = 20, start_ms: float = 0, end_ms: float | None = None,
                   context: bool = False) -> dict:
        if not isfinite(start_ms) or start_ms < 0 or (end_ms is not None and
                                                      (not isfinite(end_ms) or end_ms <= start_ms)):
            raise ValueError('Choose a finite frame range with 0 <= start_ms < end_ms')
        if not isfinite(min_ms) or min_ms < 0:
            raise ValueError('min_ms must be a nonnegative finite duration')
        with self._open() as db:
            db.execute('BEGIN')
            report = self._load(db, run_id)
            frames = report['frames']
            selected = self._chain(db, run_id, frames, swapchain)
            address: str = selected['swapchain']
            events = []
            page = {'id': run_id, 'mode': frames['mode'], 'status': selected.get('status', frames['status']),
                    'issues': selected.get('issues', frames['issues']), 'trace_status': frames['status'],
                    'swapchain': address, 'offset': offset, 'min_ms': min_ms, 'next_offset': None,
                    'start_ms': start_ms, 'end_ms': end_ms, 'chain_limitations': selected.get('limitations', []),
                    'intervals': events}
            if 'stage_scope' in frames:
                page['stage_scope'] = frames['stage_scope']
            chunks = _blocks(db, run_id, address, start_ms, end_ms, offset=offset, minimum=min_ms)
            for base, rows in chunks:
                for i, (end, gap, first, sample, stages) in enumerate(rows, base):
                    if end_ms is not None and round(end - gap, 4) >= end_ms:
                        if selected.get('discontinuities') == 0:
                            break
                        continue
                    if i < offset or gap < min_ms or end <= start_ms:
                        continue
                    if len(events) == limit:
                        page['next_offset'] = i
                        break
                    event = {'index': i, 'start_ms': round(end - gap, 4), 'end_ms': end, 'duration_ms': gap,
                             'first_sample_offset': first, 'sample_offset': sample}
                    if stages is not None:
                        event['stages'] = dict(zip(frames['stage_fields'], stages, strict=True))
                    events.append(event)
                else:
                    continue
                break
            if context:
                page['target'] = report['target']
                points = self._load(db, run_id, timeline=True) if events else []
                page.update(_frame_context(events, points))
            return page
