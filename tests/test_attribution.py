import json
import unittest

from perfglass.attribution import Attribution


def row(pid, *, created='123', name='worker.exe', cpu: float | None = 0, gpu: float | None = None,
        read: float | None = 0, write: float | None = 0, private: float = 64):
    return {'pid': pid, 'created': created, 'name': name, 'cpu_pct': cpu, 'gpu_engine_pct': gpu,
            'read_mib_s': read, 'write_mib_s': write, 'private_mib': private}


class AttributionTests(unittest.TestCase):
    def test_outside_owners_keep_per_metric_peak_times_after_exit(self):
        tracker = Attribution()
        first = tracker.observe(500, {
            1: row(1, cpu=80, gpu=90, read=900, private=10000),
            2: row(2, cpu=10, gpu=80, read=300, private=9000),
            3: dict(row(3, cpu=6, read=5, write=4), command_line='not public'),
            4: row(4, cpu=2, gpu=20, read=8, private=256),
        }, {1, 2})
        self.assertEqual(first['cpu'], {'pid': 3, 'name': 'worker.exe', 'created': '123', 'cpu_pct': 6})
        self.assertEqual(first['gpu']['pid'], 4)
        self.assertEqual(first['io']['io_mib_s'], 9)
        self.assertEqual(first['private']['pid'], 4)
        second = tracker.observe(1000, {4: row(4, gpu=40, private=128)}, set())
        self.assertIsNone(second['cpu'])
        self.assertIsNone(second['io'])
        peaks = tracker.report()['peaks']
        self.assertEqual(peaks['cpu'], {**first['cpu'], 'elapsed_ms': 500})
        self.assertEqual(peaks['private'], {**first['private'], 'elapsed_ms': 500})
        self.assertEqual(peaks['gpu'], {**second['gpu'], 'elapsed_ms': 1000})
        self.assertEqual(peaks['io']['pid'], 3)

    def test_unknown_identity_partial_io_and_counter_reset_are_not_activity(self):
        tracker = Attribution()
        empty = dict.fromkeys(('cpu', 'gpu', 'io', 'private'))
        self.assertEqual(tracker.observe(500, {1: row(1, created='0', cpu=80)}, set()), empty)
        for i in range(2, 12):
            point = tracker.observe(i * 500, {1: row(1, cpu=30 if i < 7 else None, read=5, write=None)}, set())
            if i >= 7:
                self.assertIsNone(point['cpu'])
            self.assertIsNone(point['io'])
            self.assertIsNone(point['gpu'])
        report = tracker.report()
        self.assertEqual(report['sustained']['cpu'], [])
        self.assertEqual(report['sustained']['io'], [])
        self.assertIsNone(report['peaks']['io'])

    def test_descendant_leaders_are_distinct_from_root_peers_and_observers(self):
        tracker = Attribution(root_pid=1)
        for i in range(5):
            rows = {1: row(1, cpu=60, gpu=99), 2: row(2, cpu=10, gpu=2),
                    3: row(3, cpu=4, gpu=40, write=7), 4: row(4, cpu=20, gpu=90),
                    5: row(5, cpu=99, gpu=100)}
            if not i:
                rows[6] = row(6, cpu=30, gpu=0)
            peer = tracker.observe((i + 1) * 500, rows, {1, 2, 3, 5, 6}, observers={5})
            self.assertEqual(peer['cpu']['pid'], 4)
            self.assertEqual(tracker.workers['cpu']['pid'], 6 if not i else 2)
            self.assertEqual(tracker.workers['gpu']['pid'], 3)
            self.assertEqual(tracker.workers['io']['io_mib_s'], 7)
        report = tracker.report()
        self.assertEqual(report['worker_peaks']['cpu']['pid'], 6)
        self.assertEqual(report['worker_peaks']['cpu']['elapsed_ms'], 500)
        self.assertEqual(report['worker_sustained']['cpu'][0]['pid'], 2)
        self.assertEqual(report['sustained']['cpu'][0]['pid'], 4)

    def test_process_window_weights_and_observer_exclusion(self):
        tracker = Attribution()
        for i, window in enumerate((500, 1500, 500, 1500)):
            tracker.observe((i + 1) * 1000, {1: row(1, cpu=50), 2: row(2, cpu=10 if i % 2 == 0 else 30),
                                              3: row(3, created='0', cpu=90)}, set(),
                            process_window_ms=window, observers={1})
        report = tracker.report()
        self.assertEqual(report['sustained']['cpu'][0]['mean_cpu_pct'], 25)
        self.assertEqual(report['peaks']['cpu']['pid'], 2)
        self.assertEqual(report['unidentified_process_samples'], 4)

    def test_sustained_ranks_use_measured_windows_not_sample_counts(self):
        tracker = Attribution()
        elapsed = 0
        for i in range(10):
            elapsed += 500 if i % 2 == 0 else 1000
            rows = {1: row(1, cpu=20, gpu=40, private=300),
                    2: row(2, cpu=3 if i % 2 == 0 else 33, gpu=90 if i == 0 else 0, write=50),
                    3: row(3, cpu=70 if i == 0 else 0, read=200 if i == 1 else 0),
                    4: row(4, cpu=60, read=250, private=500, gpu=99)}
            tracker.observe(elapsed, rows, {4})
        leaders = tracker.report()['sustained']
        self.assertEqual([item['pid'] for item in leaders['cpu']], [2, 1])
        self.assertEqual(leaders['cpu'][0]['mean_cpu_pct'], 23)
        self.assertEqual(leaders['gpu'][0]['pid'], 1)
        self.assertEqual(leaders['io'][0]['pid'], 2)
        self.assertEqual(leaders['private'][0]['pid'], 1)

    def test_growth_ranks_include_workers_and_use_actual_time_despite_outlier(self):
        tracker = Attribution()
        for i in range(15):
            t = 5 * (i + 1)
            tracker.observe(t * 1000, {
                1: row(1, private=100 + 2 * t), 2: row(2, private=200 + 3 * t),
                3: row(3, private=100 + t + (500 if i == 8 else 0)), 4: row(4, private=100 + t / 2),
                5: row(5, private=100 + (800 if i >= 8 else 0)),
                6: row(6, private=100 + (10 * t if i != 14 else 0)),
            }, {1, 2})
        growth = tracker.report()['private_growth']
        self.assertEqual([p['pid'] for p in growth['target_tree']], [2, 1])
        self.assertEqual([p['pid'] for p in growth['outside_tree']], [3, 4])
        top = growth['outside_tree'][0]
        self.assertEqual(top['mib_per_min'], 60)
        self.assertEqual(top['change_mib'], 70)
        self.assertEqual((top['start_mib'], top['end_mib']), (105, 175))
        self.assertEqual((top['start_ms'], top['end_ms']), (5000, 75000))

    def test_joins_exits_pid_reuse_and_tree_changes_do_not_stitch_observations(self):
        tracker = Attribution()
        for i in range(20):
            rows = {1: row(1, cpu=11, created='45' if i < 10 else '99', private=100 + i),
                    2: row(2, cpu=12, name='a' if i < 10 else 'b', private=200 + i),
                    3: row(3, cpu=13, private=300 + i)}
            if i != 10:
                rows[4] = row(4, cpu=14, private=400 + i)
            if i < 18:
                rows[5] = row(5, cpu=7, private=500 + i)
            if i > 15:
                rows[6] = row(6, cpu=44, private=2000 + i)
            tracker.observe(1000 * (i + 1), rows, {3} if i < 10 else set())
        report = tracker.report()
        self.assertEqual([item['pid'] for item in report['sustained']['cpu']], [5])
        self.assertEqual(report['sustained']['cpu'][0]['coverage_pct'], 90)
        self.assertEqual(report['peaks']['cpu']['pid'], 6)
        self.assertEqual([item['pid'] for item in report['private_growth']['outside_tree']], [5])
        self.assertEqual(report['private_growth']['target_tree'], [])

    def test_slow_cadence_with_churn_preserves_rankings_and_bounds_serialized_evidence(self):
        tracker = Attribution()
        elapsed = 0
        for i in range(40):
            elapsed += 9500 if i % 2 else 10500
            rows = {pid: row(pid, created=str(133527826738473112 + pid), name='ApplicationHost.exe',
                             private=500 + elapsed * (pid - 9999) / 10000, cpu=10004 - pid, gpu=10, read=0.25)
                    for pid in range(10000, 10004)}
            rows[10400] = row(10400, created=str(i + 1), cpu=50, private=2000 + 10 * i)
            context = tracker.observe(elapsed, rows, {10000, 10001})
            self.assertLess(len(json.dumps(context, separators=(',', ':'), allow_nan=False)), 800)
        result = tracker.report()
        self.assertEqual(result['sustained']['cpu'][0]['pid'], 10002)
        self.assertEqual(result['private_growth']['outside_tree'][0]['mib_per_min'], 24)
        self.assertEqual(result['peaks']['private']['created'], '40')
        self.assertLess(len(json.dumps(result, separators=(',', ':'), allow_nan=False)), 2048)

    def test_short_gapped_or_reversed_time_does_not_support_trend(self):
        for seconds in ([1, 2], [1, 2, 15], [1, 2, 3, 4, 8, 9, 10, 11, 12], [1, 2, 3, 4, 4, 5, 6, 7, 8],
                        [1, 2, 3, 4, 3, 5, 6, 7, 8]):
            with self.subTest(seconds=seconds):
                tracker = Attribution()
                for i, t in enumerate(seconds):
                    tracker.observe(t * 1000, {1: row(1, cpu=10, private=100 + i)}, set())
                report = tracker.report()
                self.assertEqual(report['private_growth']['outside_tree'], [])
                self.assertEqual(report['sustained']['cpu'], [])
                self.assertTrue(report['limitations'])
