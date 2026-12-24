import sqlite3
import tempfile
import unittest
from pathlib import Path

from perfglass.frames import FrameMode
from perfglass.history import History
from perfglass.recording import Recording


def summary(key, *addresses):
    return {'id': key, 'started_at': '2026-01-01', 'scenario': 'warm', 'variant': 'new', 'target': None,
            'elapsed_s': 2, 'samples': 2, 'end_reason': 'duration', 'frames': {
                'mode': 'display', 'status': 'partial', 'issues': ['etw_loss'],
                'chains': [{'swapchain': addr} for addr in addresses], 'stage_fields': ['MsGPUBusy', 'FrameType']}}


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.history = History(Path(tmp.name))
        self.points = [{'elapsed_ms': 1001, 'values': {'cpu_pct': 75}},
                       {'elapsed_ms': 1999, 'values': {'cpu_pct': 20}}]

    def test_time_lookup_uses_actual_edges_and_never_invents_a_last_bucket(self):
        self.history.save(summary('a', '0x1'), self.points)
        self.assertEqual(self.history.get('a', at_ms=1001)['timeline'][0]['values']['cpu_pct'], 75)
        self.assertEqual(self.history.get('a', at_ms=1001.1)['offset'], 1)
        with self.assertRaisesRegex(ValueError, 'outside'):
            self.history.get('a', at_ms=2000)
        with self.assertRaisesRegex(ValueError, 'offset'):
            self.history.get('a', offset=1, at_ms=1000)
        with self.assertRaisesRegex(ValueError, 'retained'):
            self.history.frame_page('a')

    def test_filtered_paging_preserves_order_chain_and_stage_alignment(self):
        intervals = {'A': [(75, 25), (90, 15), (1001.1, 55), (2000, 35)], 'B': [(99, 90)]}
        stages = {'A': [(0, 'Application'), (None, 'Generated'), (17, 'Application'), (4, 'Generated')],
                  'B': [(40, 'Application')]}
        self.history.save(summary('a', 'A', 'B'), self.points, intervals, stages)
        with self.assertRaisesRegex(ValueError, 'swapchain'):
            self.history.frame_page('a')
        first = self.history.frame_page('a', 'A', min_ms=25, limit=1)
        self.assertEqual(first['issues'], ['etw_loss'])
        self.assertEqual(first['intervals'][0]['sample_offset'], 0)
        self.assertEqual(first['intervals'][0]['stages']['MsGPUBusy'], 0)
        rest = self.history.frame_page('a', 'A', min_ms=25, offset=first['next_offset'])
        self.assertEqual([(r['duration_ms'], r['sample_offset']) for r in rest['intervals']], [(55, 1), (35, None)])
        self.assertEqual(rest['intervals'][0]['stages']['MsGPUBusy'], 17)
        self.assertIsNone(rest['next_offset'])
        self.assertEqual(self.history.frame_page('a', 'B')['intervals'][0]['duration_ms'], 90)
        self.assertEqual(self.history.recent(1)['recordings'][0]['variant'], 'new')

    def test_long_interval_links_all_overlapping_samples_and_keeps_stage_scope(self):
        report = summary('a', 'A')
        report['frames']['stage_scope'] = 'Ending row only'
        samples = [{'elapsed_ms': t} for t in (1000, 2000, 3000)]
        self.history.save(report, samples, {'A': [(2100, 1500), (2500, 500)]})
        page = self.history.frame_page('a')
        self.assertEqual(page['stage_scope'], 'Ending row only')
        stall, boundary = page['intervals']
        self.assertEqual((stall['first_sample_offset'], stall['sample_offset']), (0, 2))
        self.assertEqual((boundary['first_sample_offset'], boundary['sample_offset']), (2, 2))

    def test_context_deduplicates_shared_samples_and_never_fills_an_unmeasured_tail(self):
        points = [{'elapsed_ms': i * 100, 'values': {'cpu_pct': i}, 'background': {'cpu': {'pid': 20 + i}}}
                  for i in range(1, 8)]
        report = summary('ctx', 'A')
        report['target'] = {'pid': 10, 'created': '1234', 'name': 'preview.exe'}
        points[1]['workers'] = {'cpu': {'pid': 42, 'created': '1235', 'name': 'worker.exe', 'cpu_pct': 15}}
        points[1]['gpu_engine_observed_pct'] = {'target': 30}
        points[1]['target_gpu_engine_observed'] = 'eng_2_engtype_VideoEncode'
        self.history.save(report, points, {'A': [(90, 40), (110, 20), (750, 640), (800, 50)]})
        first = self.history.frame_page('ctx', limit=2, context=True)
        self.assertEqual(first['target'], report['target'])
        self.assertEqual(first['context'][1]['workers']['cpu']['pid'], 42)
        self.assertEqual(first['context'][1]['target_gpu_engine_observed'], 'eng_2_engtype_VideoEncode')
        self.assertNotIn('target_gpu_engine', first['context'][1])
        self.assertEqual([p['offset'] for p in first['context']], [0, 1])
        self.assertEqual(first['context'][1]['background']['cpu']['pid'], 22)
        self.assertEqual(first['context_omitted'], 0)
        rest = self.history.frame_page('ctx', offset=first['next_offset'], context=True)
        self.assertEqual([p['offset'] for p in rest['context']], [1, 2, 3, 4, 5])
        self.assertEqual(rest['context_omitted'], 1)
        self.assertIsNone(rest['intervals'][0]['sample_offset'])
        self.assertEqual(self.history.frame_page('ctx', start_ms=750, context=True)['context'], [])
        self.assertNotIn('context', self.history.frame_page('ctx'))

    def test_time_filter_keeps_overlapping_hitches_and_paginates_by_original_index(self):
        events = [(i, 1) for i in range(1, 1025)] + [(1324, 300), (1350, 26), (1400, 50), (1500, 100)]
        self.history.save(summary('a', 'A'), self.points, {'A': events})
        page = self.history.frame_page('a', start_ms=1100, end_ms=1400, min_ms=50, limit=1)
        self.assertEqual(page['intervals'][0]['index'], 1024)
        self.assertEqual(page['intervals'][0]['start_ms'], 1024)
        rest = self.history.frame_page('a', start_ms=1100, end_ms=1400, min_ms=50, offset=page['next_offset'])
        self.assertEqual([e['index'] for e in rest['intervals']], [1026])
        self.assertIsNone(rest['next_offset'])
        self.assertEqual(self.history.frame_page('a', start_ms=1324, end_ms=1350)['intervals'][0]['index'], 1025)
        for start, end in [(100, 99), (0, 0), (-1, 1), (0, float('inf')), (float('nan'), 1)]:
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                self.history.frame_page('a', start_ms=start, end_ms=end)

    def test_later_discontinuous_interval_can_reach_back_into_an_earlier_phase(self):
        events = [(i, 1) for i in range(1, 3000)] + [(3000, 2700)]
        report = summary('late', 'A')
        report['frames']['chains'][0]['discontinuities'] = 1
        self.history.save(report, self.points, {'A': events})
        page = self.history.frame_page('late', start_ms=500, end_ms=600, min_ms=50)
        self.assertEqual([e['index'] for e in page['intervals']], [2999])
        # A database written before chunk time bounds were available is still readable.
        db = sqlite3.connect(self.history.path)
        self.addCleanup(db.close)
        with db:
            db.execute('DROP TABLE frame_bounds')
        self.assertEqual(self.history.frame_page('late', start_ms=500, end_ms=600, min_ms=50), page)

    def test_filter_resumes_in_later_chunk_and_eviction_removes_the_evidence(self):
        events = [(i, 1) for i in range(1, 4001)]
        events[90] = (91, 40)
        events[-1] = (4000, 55)
        self.history.save(summary('a', 'A'), self.points, {'A': events})
        page = self.history.frame_page('a', min_ms=30, limit=1)
        second = self.history.frame_page('a', min_ms=30, offset=page['next_offset'])
        self.assertEqual(second['intervals'][0]['index'], 3999)
        self.assertNotIn('stages', second['intervals'][0])
        for i in range(50):
            self.history.save(summary(str(i), 'A'), self.points)
        with self.assertRaisesRegex(ValueError, 'expired'):
            self.history.frame_page('a')
        db = sqlite3.connect(self.history.path)
        self.addCleanup(db.close)
        self.assertEqual(db.execute('SELECT count(*) FROM frame_chunks').fetchone()[0], 0)

    def test_long_runs_require_bounded_sampling_and_no_frame_trace(self):
        cases: list[tuple[int, int, FrameMode | None, float | None]] = [
            (3600, 1000, None, None), (305, 5000, 'display', None), (301, 5000, None, None),
            (300, 500, None, 60), (300, 500, 'present', 0),
        ]
        for seconds, interval, frames, fps in cases:
            with self.subTest(seconds=seconds, interval=interval, fps=fps), self.assertRaises(ValueError):
                Recording(self.history, seconds, interval, 123, frames, '', target_fps=fps)
        run = Recording(self.history, 3600, 5000, None, None, 'soak', variant='patched')
        run.stop.set()
        report = run.run()
        self.assertEqual((report['samples'], report['end_reason'], report['variant']), (0, 'stopped', 'patched'))
