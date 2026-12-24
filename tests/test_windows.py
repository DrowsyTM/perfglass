import tempfile
import unittest
from pathlib import Path

from perfglass.history import History


def point(end, cpu, gpu, owner):
    return {'elapsed_ms': end, 'process_window_ms': 500, 'cpu_elapsed_ms': end - 5,
            'window_ms': 500, 'values': {'cpu_pct': cpu, 'target_gpu_engine_pct': gpu},
            'source_issues': ['gpu_windows'] if gpu is None else [],
            'background': {'cpu': {'pid': owner, 'name': 'compile', 'created': '101', 'cpu_pct': cpu / 2}}}


def summary(key):
    return {'id': key, 'started_at': '2026-01-01', 'scenario': 'build', 'variant': 'main',
            'target': {'pid': 11}, 'elapsed_s': 4, 'samples': 8, 'end_reason': 'duration', 'warnings': [],
            'frames': None, 'metrics': {'cpu_pct': {}, 'target_gpu_engine_pct': {}}}


class WindowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.history = History(Path(tmp.name))
        self.points = [point(i * 500, 90 if i == 6 else 10, None if i == 5 else 1, i) for i in range(1, 9)]
        self.history.save(summary('a'), self.points)

    def test_adjacent_phases_share_no_intervals_or_attribution(self):
        view = self.history.window('a', 2000, 4000, 0, 2000)
        before, after = view['baseline'], view['window']
        self.assertEqual((before['samples'], after['samples']), (4, 4))
        self.assertEqual(after['metrics']['cpu_pct']['max_at_ms'], 3000)
        self.assertEqual(after['background_peaks']['cpu']['pid'], 6)
        self.assertEqual(before['background_peaks']['cpu']['pid'], 1)
        self.assertEqual(after['source_issues'], {'gpu_windows': 1})
        self.assertEqual(after['metrics']['target_gpu_engine_pct']['count'], 3)
        self.assertEqual(view['mean_deltas']['cpu_pct'], 20)
        self.assertNotIn('target_gpu_engine_pct', view['mean_deltas'])
        self.assertIn('target_gpu_engine_pct', view['omitted'])
        self.assertNotIn('p95', after['metrics']['cpu_pct'])

    def test_boundaries_exclude_straddling_samples(self):
        view = self.history.window('a', 501, 2650, metrics=['cpu_pct'])['window']
        self.assertEqual(view['samples'], 3)
        self.assertEqual((view['first_offset'], view['last_offset']), (2, 4))
        self.assertEqual((view['sample_start_ms'], view['sample_end_ms']), (1000, 2500))
        self.assertEqual(list(view['metrics']), ['cpu_pct'])
        with self.assertRaisesRegex(ValueError, 'metric'):
            self.history.window('a', 0, 3000, metrics=['typo'])

    def test_empty_overlap_nonfinite_and_missing_bounds_are_rejected(self):
        for start, end in ((0, 0), (2000, 1000), (-1, 500), (10, float('nan')), (0, float('inf')),
                           (0, 4001), (1001, 1400)):
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                self.history.window('a', start, end)
        for before, until in ((0, 1500), (3000, None), (None, 4000)):
            with self.subTest(before=before, until=until), self.assertRaises(ValueError):
                self.history.window('a', 1000, 3000, before, until)

    def test_partial_trace_preserves_hitches_at_subsample_resolution(self):
        report = summary('b')
        report.update(target_fps=60, budget_tolerance_ms=.1, frames={
            'mode': 'present', 'rows_read': 4, 'status': 'partial', 'issues': ['etw_loss'], 'chains': [{'swapchain': 'A'}]})
        self.history.save(report, self.points, {'A': [(1020, 50), (1030, 10), (1090, 60), (1110, 20)]})
        window = self.history.window('b', 1000, 1100)['window']
        self.assertEqual(window['samples'], 0)
        frames = window['frames']
        self.assertEqual((frames['intervals'], frames['hitches'], frames['over_budget']), (2, 1, 1))
        self.assertEqual(frames['coverage_pct'], 70)
        self.assertEqual(frames['worst_end_ms'], 1090)
        self.assertEqual(frames['worst_index'], 2)
        self.assertIn('etw_loss', frames['issues'])
        self.assertEqual(frames['status'], 'partial')
        self.assertNotIn('mean_fps', self.history.window('b', 1500, 3000)['window']['frames'])

    def test_duration_weighting_and_insufficient_coverage(self):
        points = [point(end, cpu, 1, 1) for end, cpu in [(500, 10), (1000, 10), (1500, 10), (3500, 95)]]
        points[-1]['process_window_ms'] = 2000
        points[-1]['workers'] = {'cpu': {'pid': 70, 'cpu_pct': 80}}
        self.history.save(summary('d'), points)
        view = self.history.window('d', 1000, 3400, 0, 1000)
        self.assertEqual(view['window']['sample_coverage_pct'], 20.83)
        self.assertEqual(view['mean_deltas'], {})
        self.assertIn('cpu_pct', view['omitted'])
        complete = self.history.window('d', 1000, 3500, 0, 1000)
        self.assertEqual(complete['window']['metrics']['cpu_pct']['mean'], 78)
        self.assertEqual(complete['mean_deltas']['cpu_pct'], 68)
        self.assertEqual(complete['window']['worker_peaks']['cpu']['pid'], 70)
        self.assertEqual(complete['baseline']['worker_peaks'], {})

    def test_hitch_straddling_phase_boundary_remains_visible_to_both(self):
        report = summary('e')
        report['frames'] = {'mode': 'present', 'status': 'ok', 'issues': [], 'hitch_threshold_ms': 50,
                            'chains': [{'swapchain': 'A'}]}
        events = [(i, 10) for i in range(10, 1851, 10)] + [(2100, 250)] + [(i, 10) for i in range(2110, 4001, 10)]
        self.history.save(report, self.points, {'A': events})
        view = self.history.window('e', 2000, 4000, 0, 2000)
        for phase in ('baseline', 'window'):
            frames = view[phase]['frames']
            self.assertEqual(frames['status'], 'partial')
            self.assertEqual(frames['hitches'], 0)
            self.assertEqual(frames['crossing_intervals'], 1)
            self.assertEqual(frames['worst_crossing']['index'], 185)
            self.assertEqual(frames['worst_crossing']['duration_ms'], 250)
        inside = self.history.window('e', 1920, 1950)['window']['frames']
        self.assertEqual(inside['intervals'], 0)
        self.assertEqual(inside['worst_crossing']['end_ms'], 2100)
        self.assertNotIn('mean_fps', inside)

    def test_clean_phase_distinguishes_trace_limitations_from_local_coverage(self):
        report = summary('f')
        report['frames'] = {'mode': 'display', 'status': 'partial', 'issues': ['coverage_below_90_pct'],
                            'chains': [{'swapchain': 'A', 'limitations': ['timing_na_in_trace']}]}
        self.history.save(report, self.points, {'A': [(i, 10) for i in range(2010, 4001, 10)]})
        frames = self.history.window('f', 2000, 4000)['window']['frames']
        self.assertEqual(frames['coverage_pct'], 100)
        self.assertEqual(frames['status'], 'ok')
        self.assertEqual(frames['trace_status'], 'partial')
        self.assertIn('timing_na_in_trace', frames['chain_limitations'])

    def test_multiple_chains_require_explicit_selection(self):
        report = summary('c')
        report['frames'] = {'mode': 'display', 'rows_read': 2, 'status': 'partial', 'issues': ['coverage_below_90_pct'],
                            'chains': [{'swapchain': 'A'}, {'swapchain': 'B'}]}
        self.history.save(report, self.points, {'A': [(1200, 60)], 'B': [(1200, 40)]})
        with self.assertRaisesRegex(ValueError, 'swapchain'):
            self.history.window('c', 0, 3000)
        self.assertEqual(self.history.window('c', 0, 3000, swapchain='B')['window']['frames']['max_ms'], 40)
