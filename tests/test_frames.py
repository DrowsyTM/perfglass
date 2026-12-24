import io
import json
import tempfile
import unittest

from perfglass import frames


_HEADER = (
    'Application,ProcessID,SwapChainAddress,PresentMode,FrameType,TimeInQPC,'
    'MsBetweenPresents,MsBetweenDisplayChange,MsUntilDisplayed\n'
)


def summarize(*rows, window_ms=100, **kwargs):
    data = io.StringIO(_HEADER + '\n'.join(rows))
    return frames._summarize(data, pid=42, start_qpc=1000, hz=1000, window_ms=window_ms,
                             loss={'events': 0, 'buffers': 0}, **kwargs)


class FrameTests(unittest.TestCase):
    def test_target_budget_uses_unrounded_period_plus_tolerance_not_hitch_threshold(self):
        rows = ['ProcessID,SwapChainAddress,TimeInQPC,MsBetweenPresents,SyncInterval']
        end = 1000
        for gap in (16667, 16668, 25000, 16667, 50000, 50000, 10000, 50000):
            end += gap
            rows.append(f'42,0x1,{end},{gap / 1000},1')
        stages = {}
        result = frames._summarize(rows, pid=42, start_qpc=1000, hz=1_000_000, window_ms=236,
                                   mode='present', target_fps=60, stages=stages, loss={'events': 0, 'buffers': 0})
        self.assertEqual(result['budget_tolerance_ms'], .001)
        chain, = result['chains']
        self.assertEqual(chain['target_fps'], 60)
        self.assertAlmostEqual(chain['budget_ms'], 1000 / 60, places=4)
        self.assertEqual(chain['over_budget'], 5)
        self.assertEqual(chain['over_budget_pct'], 62.5)
        self.assertAlmostEqual(chain['over_budget_time_pct'], 100 * 191.668 / 235.002, places=3)
        self.assertEqual(chain['longest_over_budget_streak'], 2)
        self.assertEqual(chain['hitches'], 3)
        self.assertAlmostEqual(chain['hitch_time_pct'], 100 * 150 / 235.002, places=3)
        self.assertEqual(chain['longest_hitch_streak'], 2)
        self.assertIsNone(chain['one_percent_low_fps'])
        self.assertIn('fewer_than_100_intervals', chain['limitations'])
        self.assertEqual(chain['sync_intervals'], {'1': 8})
        self.assertEqual(chain['allows_tearing'], {})
        self.assertEqual(stages, {})

    def test_fractional_refresh_and_tolerance_are_explicit(self):
        rows = ['ProcessID,SwapChainAddress,TimeInQPC,MsBetweenPresents',
                '42,0x1,17683,16.683', '42,0x1,34413,16.730', '42,0x1,51213,16.800']
        result = frames._summarize(rows, pid=42, start_qpc=1000, hz=1_000_000, window_ms=51,
                                   mode='present', target_fps=59.94, budget_tolerance_ms=.1, loss={})
        chain, = result['chains']
        self.assertEqual(chain['over_budget'], 1)
        self.assertAlmostEqual(chain['observed_ms'], 50.213)
        self.assertEqual(chain['hitches_per_s'], 0)

    def test_sparse_secondary_does_not_invalidate_primary(self):
        result = summarize('a,42,0x1,Flip,Application,1000,2,50,50',
                           'a,42,0x1,Flip,Application,1050,2,50,50',
                           'a,42,0x2,Flip,Application,1000,2,10,10')
        primary, secondary = result['chains']
        self.assertEqual(primary['status'], 'ok')
        self.assertEqual(secondary['status'], 'partial')
        self.assertEqual(primary['hitches_per_s'], 20)

    def test_one_percent_low_inverts_tail_mean_with_round_up(self):
        rows = [f'a,42,0x1,Flip,Application,{1000 + 10*i},2,10,10' for i in range(99)]
        rows.extend(['a,42,0x1,Flip,Application,1990,2,20,20', 'a,42,0x1,Flip,Application,2010,2,80,80'])
        hundred = summarize(*rows[:-1], window_ms=1010)['chains'][0]
        self.assertEqual(hundred['one_percent_low_fps'], 50)
        chain = summarize(*rows, window_ms=1090)['chains'][0]
        self.assertEqual(chain['one_percent_low_fps'], 20)
        self.assertEqual(chain['p99_ms'], 20)
        self.assertNotIn('over_budget', chain)

    def test_stage_rows_follow_sorted_display_end_not_present_order(self):
        intervals, stages = {}, {}
        rows = [
            _HEADER.rstrip() + ',SyncInterval,AllowsTearing,MsCPUBusy,MsCPUWait,MsGPUBusy,MsGPUWait,MsRenderPresentLatency',
            'a,42,0x1,Flip,Generated,1000,0,70,100,0,1,NA,0,3,inf,12',
            'a,42,0x1,Blit,Application,1000,12,30,30,1,0,2,5,4,1,8',
            'a,42,0x1,Flip,Application,1099,1,10,11,0,1,1,1,1,1,1',
        ]
        result = frames._summarize(rows, pid=42, start_qpc=1000, hz=1000, window_ms=100,
                                   loss={'events': 0, 'buffers': 0}, output=intervals, stages=stages)
        self.assertEqual(intervals, {'0x1': [(30, 30), (100, 70)]})
        self.assertEqual(stages, {'0x1': [(12, 30, 2, 5, 4, 1, 8, 'Blit', 'Application'),
                                          (0, 100, None, 0, 3, None, 12, 'Flip', 'Generated')]})
        chain, = result['chains']
        self.assertEqual(chain['coverage_pct'], 100)
        self.assertEqual(chain['allows_tearing'], {'1': 1, '0': 1})
        self.assertIn('sync_interval_changed', chain['limitations'])
        self.assertIn('tearing_permission_changed', chain['limitations'])
        self.assertIn('present_mode_changed', chain['limitations'])
        self.assertIn('generated_or_repeated_frames', chain['limitations'])
        json.dumps(result, allow_nan=False)

    def test_exclusions_reconcile_na_columns_without_counting_rows_twice(self):
        result = summarize('a,42,0x1,Flip,Application,990,2,20,10',
                           'a,42,0x1,Flip,Application,1010,2,NA,NA',
                           'a,42,0x1,Flip,Application,1020,2,NA,20',
                           'a,42,0x1,Flip,Application,1030,2,30,NA',
                           'a,42,0x1,Flip,Application,1040,2,NaN,20',
                           'a,42,0x1,Flip,Application,1050,2,100,50',
                           'a,42,0x1,Flip,Application,1100,2,10,10')
        self.assertEqual(result['rows_read'], 7)
        self.assertEqual(result['timing_na'], {'MsBetweenDisplayChange': 2, 'MsUntilDisplayed': 2})
        excluded = result['excluded_rows']
        self.assertEqual(excluded['timing_na'], 3)
        self.assertEqual(excluded['outside_window'], 2)
        self.assertEqual(excluded['invalid'], 1)
        self.assertEqual(sum(excluded.values()) + result['chains'][0]['intervals'], result['rows_read'])
        self.assertEqual(result['chains'][0]['timing_na_rows'], 3)

    def test_read_windows_temporary_file_like_live_presentmon(self):
        with tempfile.TemporaryFile('w+', encoding='utf-16') as stream:
            stream.write(_HEADER + 'test.exe,42,0x1,Flip,Application,1000,2,100,100\n')
            stream.seek(0)
            result = frames._summarize(stream, pid=42, start_qpc=1000, hz=1000, window_ms=100,
                                       loss={'events': 0, 'buffers': 0})
            self.assertEqual(result['chains'][0]['mean_fps'], 10)

    def test_display_onsets_not_presents(self):
        report = summarize(
            'a,pp.exe,42,0x1,Flip,Application,997,2,8,5',  # crosses the left edge
            'a,pp.exe,42,0x2,Blit,Application,1000,2,100,100',
            'a,pp.exe,42,0x1,Flip,Application,1001,2,10,11',
            'a,pp.exe,42,0x1,Flip,Generated,1001,2,20,31',  # same present, new display
            'a,pp.exe,42,0x1,Flip,Application,1010,2,NA,NA',
            'a,pp.exe,42,0x1,Flip,Application,1020,2,68,80',
            'a,pp.exe,42,0x1,Flip,Application,1095,2,10,15',  # drain, outside window
        )
        self.assertEqual(report['status'], 'ok')
        first, second = report['chains']
        self.assertEqual((first['swapchain'], second['swapchain']), ('0x1', '0x2'))
        self.assertEqual(first['intervals'], 3)
        self.assertEqual(first['frame_types'], {'Application': 2, 'Generated': 1})
        self.assertEqual(first['present_modes'], {'Flip': 3})
        self.assertEqual((first['p50_ms'], first['p99_ms']), (20, 68))
        self.assertEqual(first['coverage_pct'], 98)
        self.assertEqual(first['mean_fps'], 30.61)
        self.assertEqual(first['hitches'], 1)
        self.assertEqual(first['worst_end_ms'], 100)
        json.dumps(report, allow_nan=False)

    def test_present_mode_has_no_display_columns_and_measures_submission_cadence(self):
        data = io.StringIO('Application,ProcessID,SwapChainAddress,TimeInQPC,MsBetweenPresents\n'
                           'test.exe,42,0x1,1050,50\n'
                           'test.exe,42,0x1,1100,50\n')
        result = frames._summarize(data, pid=42, start_qpc=1000, hz=1000, window_ms=100,
                                   loss={'events': 0, 'buffers': 0}, mode='present')
        self.assertEqual(result['mode'], 'present')
        self.assertEqual(result['chains'][0]['mean_fps'], 20)
        self.assertEqual(result['chains'][0]['present_modes'], {})
        self.assertEqual(result['status'], 'ok')

    def test_no_display_timing_is_not_zero_fps(self):
        for csv in ('', _HEADER, _HEADER + 'a,42,0x1,Flip,Application,1001,2,NA,NA'):
            with self.subTest(csv=csv):
                result = frames._summarize(io.StringIO(csv), pid=42, start_qpc=1000, hz=1000,
                                           window_ms=100, loss=None)
                self.assertEqual(result['status'], 'unavailable')
                self.assertEqual(result['chains'], [])

    def test_unavailable_trace_distinguishes_no_rows_from_missing_display_timestamps(self):
        empty = summarize()
        missing = summarize('a,42,0x1,Flip,Application,1001,2,NA,NA')
        self.assertIn('no_trace_rows', empty['issues'])
        self.assertNotIn('no_trace_rows', missing['issues'])
        self.assertIn('present', missing['next_step'])
        self.assertNotIn('mean_fps', missing)

    def test_discontinuity_does_not_invent_hitch_or_double_count_time(self):
        report = summarize('a,42,0x1,Flip,Application,1000,2,50,50',
                           'a,42,0x1,Flip,Application,1030,2,60,70')
        self.assertEqual(report['status'], 'partial')
        chain = report['chains'][0]
        self.assertEqual(chain['discontinuities'], 1)
        self.assertEqual(chain['hitches'], 2)
        self.assertEqual(chain['longest_hitch_streak'], 1)
        self.assertIsNone(chain['coverage_pct'])

    def test_missing_tail_is_explicit(self):
        result = summarize('a,42,0x1,Flip,Application,1001,2,10,10')
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['chains'][0]['last_end_ms'], 11)

    def test_trace_loss_marks_full_window_partial(self):
        for loss in (None, {'events': 1, 'buffers': 0}, {'events': 0, 'buffers': 2}):
            with self.subTest(loss=loss):
                result = frames._summarize(io.StringIO(_HEADER + 'a,42,0x1,Flip,Application,1000,2,100,100'),
                                           pid=42, start_qpc=1000, hz=1000, window_ms=100, loss=loss)
                self.assertEqual(result['status'], 'partial')
                self.assertEqual(result['etw_loss'], loss)

    def test_bad_timing_does_not_poison_percentiles(self):
        result = summarize('a,42,0x1,Flip,Application,1000,2,NaN,50',
                           'a,42,0x1,Flip,Application,1000,2,100,100')
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['chains'][0]['mean_fps'], 10)
        json.dumps(result, allow_nan=False)

    def test_incomplete_trailing_record_makes_capture_partial(self):
        result = summarize('a,42,0x1,Flip,Application,1000,2,100,100',
                           'a,42,0x1,Flip,Application,1080')
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['invalid_rows'], 1)
        self.assertEqual(result['chains'][0]['intervals'], 1)

    def test_no_aggregate_can_hide_a_more_active_chain(self):
        rows = [f'a,42,0x{i},Flip,Application,1000,2,100,100' for i in range(20)]
        rows += ['a,42,0xFF,Flip,Application,1000,2,50,50',
                 'a,42,0xFF,Flip,Application,1050,2,50,50']
        intervals, stages = {}, {}
        report = summarize(*rows, output=intervals, stages=stages)
        self.assertEqual(report['chains'][0]['swapchain'], '0xFF')
        self.assertEqual(list(intervals), [c['swapchain'] for c in report['chains']])
        self.assertEqual(list(stages), list(intervals))
        self.assertEqual(len(intervals), 8)
        self.assertEqual(intervals['0xFF'], [(50, 50), (100, 50)])
        self.assertEqual(stages['0xFF'][0], (2, 50, None, None, None, None, None, 'Flip', 'Application'))
        self.assertEqual(report['excluded_rows']['omitted_chain'], 13)
        self.assertGreater(report['chains_omitted'], 0)
        self.assertEqual(report['chains_omitted'] + len(report['chains']), 21)

    def test_na_only_chains_cannot_evict_the_only_measured_chain(self):
        rows = [f'a,42,0x{i},Flip,Application,1020,2,NA,NA' for i in range(65)]
        rows.append('a,42,0x64,Flip,Application,1000,2,100,100')
        result = summarize(*rows)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['excluded_rows']['timing_na'], 65)
        chain, = result['chains']
        self.assertEqual(chain['swapchain'], '0x64')
        self.assertIsNone(chain['timing_na_rows'])

    def test_display_cannot_fall_back_to_cpu_start_or_submission_intervals(self):
        for header in (_HEADER.replace('TimeInQPC', 'CPUStartQPC'),
                       _HEADER.replace('MsBetweenDisplayChange', 'DisplayedTime')):
            with self.subTest(header=header):
                result = frames._summarize([header, 'a,42,0x1,Flip,Application,1000,100,100,100'],
                                           pid=42, start_qpc=1000, hz=1000, window_ms=100,
                                           loss={'events': 0, 'buffers': 0})
                self.assertEqual(result['status'], 'unavailable')
                self.assertIn('missing_timing_columns', result['issues'])
                self.assertEqual(result['chains'], [])

    def test_mismatched_pid_is_not_attributed(self):
        with self.assertRaisesRegex(RuntimeError, 'process ID'):
            summarize('a,43,0x1,Flip,Application,1000,2,100,100')
