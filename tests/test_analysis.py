import unittest

from perfglass import analysis
from perfglass.analysis import compare, process_view, summarize


class AnalysisTests(unittest.TestCase):
    def test_tree_excludes_reused_ancestor_and_keeps_descendants(self):
        rows = {pid: {'pid': pid, 'parent_pid': parent, 'created': str(start), 'name': 'app', 'cpu_pct': load}
                for pid, parent, start, load in [(4, 1, 9, 0), (5, 4, 10, 25), (6, 5, 13, None),
                                                 (7, 4, 3, 60), (8, 7, 4, 10)]}
        result = process_view(rows, 'cpu', None, 4, True, 0, 5)
        self.assertEqual([row['pid'] for row in result['rows']], [5, 4, 6])
        self.assertEqual(result['matched'], 3)

    def test_recorded_descendants_survive_exited_parents_but_not_pid_reuse(self):
        rows = {pid: {'pid': pid, 'parent_pid': parent, 'created': str(start), 'name': 'app'}
                for pid, parent, start in [(10, 1, 2), (20, 10, 3), (30, 20, 4), (35, 20, 5)]}
        known = {}
        self.assertEqual(analysis.descendants(rows, 10, known), {10, 20, 30, 35})
        del rows[20]
        rows[35]['created'] = '6'
        rows[40] = {'pid': 40, 'parent_pid': 30, 'created': '7', 'name': 'worker'}
        self.assertEqual(analysis.descendants(rows, 10, known), {10, 30, 40})
        self.assertEqual(analysis.descendants(rows, 10), {10})
        del rows[30]
        self.assertEqual(analysis.descendants(rows, 10, known), {10, 40})
        del rows[40]
        self.assertEqual(analysis.descendants(rows, 10, known), {10})
        self.assertEqual(set(known), {10})

    def test_tree_rates_require_every_member_per_counter(self):
        rows = {1: {'pid': 1, 'parent_pid': 0, 'created': '10', 'private_mib': 7, 'handles': 13,
                    'cpu_pct': 4, 'read_mib_s': 1, 'write_mib_s': 0},
                2: {'pid': 2, 'parent_pid': 1, 'created': '11', 'private_mib': 2, 'handles': 12,
                    'cpu_pct': None, 'read_mib_s': None, 'write_mib_s': 3}}
        tree = analysis.descendants(rows, 1)
        result = analysis.target_metrics(rows, 1, tree)
        self.assertEqual(result['tree_handles'], 25)
        self.assertEqual(result['tree_private_mib'], 9)
        self.assertEqual(result['tree_write_mib_s'], 3)
        self.assertIsNone(result['tree_read_mib_s'])
        self.assertIsNone(result['tree_cpu_pct'])
        self.assertEqual(result['target_read_mib_s'], 1)
        rows[2]['read_mib_s'] = 2
        rows[2]['write_mib_s'] = None
        result = analysis.target_metrics(rows, 1, tree)
        self.assertEqual(result['tree_read_mib_s'], 3)
        self.assertIsNone(result['tree_write_mib_s'])

    def test_partial_gpu_work_is_discoverable_but_not_used_as_a_complete_peak(self):
        rows = {1: {'pid': 1, 'gpu_engine_pct': 20}, 2: {'pid': 2, 'gpu_engine_observed_pct': 80}, 3: {'pid': 3}}
        ranked = process_view(rows, 'gpu', None, None, False, 0, 2)
        self.assertEqual([r['pid'] for r in ranked['rows']], [2, 1])
        self.assertNotIn('gpu_engine_pct', ranked['rows'][0])
        self.assertIsNone(analysis.target_metrics(rows, 2, {2})['target_gpu_engine_pct'])

    def test_missing_readings_are_not_zero_or_full_coverage(self):
        summary = summarize([{'cpu_pct': 50}, {'cpu_pct': None}, {'cpu_pct': 10}])
        self.assertEqual(summary['cpu_pct']['mean'], 30)
        self.assertEqual(summary['cpu_pct']['count'], 2)
        self.assertEqual(summary['cpu_pct']['change'], -40)

    def test_extreme_timestamps_follow_first_valid_observation_not_compacted_column(self):
        samples = [{}, {'cpu': 4}, {'cpu': None, 'gpu': 0}, {'cpu': 3}, {'cpu': 8}, {'cpu': 3}, {'cpu': 8}]
        summary = summarize(samples, at_ms=[200, 410, 600, 850, 1100, 1200, 1450])
        self.assertEqual(summary['cpu']['min_at_ms'], 850)
        self.assertEqual(summary['cpu']['max_at_ms'], 1100)
        self.assertEqual(summary['gpu']['min_at_ms'], 600)
        self.assertEqual(summary['gpu']['max_at_ms'], 600)
        with self.assertRaises(ValueError):
            summarize(samples, at_ms=[0])

    def test_comparison_does_not_invent_ratios_or_hide_a_mismatch(self):
        baseline = {'id': 'a', 'environment': {'power_plan': 'A'}, 'seconds': 10, 'elapsed_s': 10,
                    'scenario': 'scene', 'target': {'name': 'app'}, 'interval_ms': 1000,
                    'end_reason': 'duration', 'samples': 10, 'warnings': [], 'frames': None,
                    'metrics': summarize([{'cpu_pct': 0, 'target_cpu_pct': 20}] * 10)}
        after = {**baseline, 'id': 'b', 'environment': {'power_plan': 'B'},
                 'metrics': summarize([{'cpu_pct': 3, 'target_cpu_pct': 10}] * 10)}
        result = compare(baseline, after)
        self.assertEqual(result['status'], 'mismatch')
        self.assertTrue(any('power_plan' in note for note in result['warnings']))
        self.assertEqual(result['mean_deltas']['target_cpu_pct']['delta'], -10)
        self.assertIsNone(result['mean_deltas']['cpu_pct']['relative_pct'])
        other = {**after, 'target': {'name': 'different.exe'}}
        self.assertNotIn('target_cpu_pct', compare(baseline, other)['mean_deltas'])

    def test_comparison_never_mixes_presents_with_display_changes(self):
        chain = {'intervals': 200, 'present_modes': {}, 'frame_types': {}, 'mean_fps': 60}
        frames = {'status': 'ok', 'chains': [chain]}
        base = {'id': 'x', 'environment': {}, 'seconds': 10, 'elapsed_s': 10, 'scenario': 'same',
                'target': {'name': 'app'}, 'interval_ms': 1000, 'end_reason': 'duration', 'samples': 10,
                'warnings': [], 'frames': {**frames, 'mode': 'present'}, 'metrics': {}}
        other = {**base, 'id': 'y', 'frames': {**frames, 'mode': 'display'}}
        result = compare(base, other)
        self.assertEqual(result['status'], 'mismatch')
        self.assertEqual(result['frame_deltas'], {})


def _run(run_id, cpu=10, **settings):
    samples = settings.get('samples', 30)
    return {'id': run_id, 'environment': {'power_plan': 'AC'}, 'seconds': 30, 'elapsed_s': 30,
            'scenario': 'scene', 'target': {'name': 'app.exe'}, 'interval_ms': 1000,
            'end_reason': 'duration', 'samples': samples, 'warnings': [], 'frames': None,
            'metrics': {'cpu_pct': {'mean': cpu, 'count': samples, 'peak_at_ms': 1000}}, **settings}


def _frames(**fields):
    chain = {'intervals': 1800, 'coverage_pct': 99, 'present_modes': {'flip': 1800},
             'frame_types': {'Application': 1800}, 'mean_fps': 60, 'p50_ms': 16.6, 'p95_ms': 18,
             'p99_ms': 22, 'max_ms': 73, 'hitch_rate_pct': 1, 'one_percent_low_fps': 32,
             'hitch_time_pct': 4, 'over_budget_pct': 8, 'over_budget_time_pct': 14, **fields}
    return {'status': 'ok', 'mode': 'display', 'chains': [chain]}


class ComparisonTests(unittest.TestCase):
    def test_repeat_medians_do_not_pool_or_cherry_pick_runs(self):
        baseline = [_run('a', 10), _run('b', 14), _run('c', 80, samples=28)]
        candidate = [_run('d', 30), _run('e', 29), _run('f', 31)]
        result = analysis.compare_runs(baseline, candidate)
        cpu = result['mean_deltas']['cpu_pct']
        self.assertEqual((cpu['before'], cpu['after'], cpu['delta']), (14, 30, 16))
        self.assertEqual(cpu['before_range'], [10, 80])
        self.assertEqual(cpu['before_mad'], 4)
        self.assertEqual(cpu['status'], 'inconclusive')
        self.assertTrue(any('overlap' in note.lower() for note in result['warnings']))
        baseline[2]['metrics']['cpu_pct']['mean'] = 12
        cpu = analysis.compare_runs(baseline, candidate)['mean_deltas']['cpu_pct']
        self.assertEqual(cpu['status'], 'separated_ranges')
        self.assertEqual(cpu['relative_pct'], 150)

    def test_touching_ranges_and_changed_conditions_cannot_signal_a_win(self):
        left = [_run('a', 1), _run('b', 2), _run('c', 3)]
        right = [_run('d', 3), _run('e', 4), _run('f', 5)]
        self.assertEqual(analysis.compare_runs(left, right)['mean_deltas']['cpu_pct']['status'], 'inconclusive')
        right[0]['metrics']['cpu_pct']['mean'] = 6
        for run in right:
            run['environment']['power_plan'] = 'battery'
        result = analysis.compare_runs(left, right)
        self.assertEqual(result['status'], 'mismatch')
        self.assertEqual(result['mean_deltas']['cpu_pct']['status'], 'inconclusive')

    def test_one_by_one_contract_and_sparse_unequal_groups(self):
        a, b, c = _run('a', 0), _run('b', 2), _run('c', 3)
        self.assertEqual(analysis.compare_runs([a], [b]), compare(a, b))
        result = analysis.compare_runs([a], [b, c])
        cpu = result['mean_deltas']['cpu_pct']
        self.assertEqual(cpu['status'], 'inconclusive')
        self.assertIsNone(cpu['relative_pct'])
        self.assertEqual(cpu['after'], 2.5)
        self.assertTrue(any('unequal' in note.lower() for note in result['warnings']))
        self.assertTrue(any('three' in note.lower() for note in result['warnings']))

    def test_invalid_groups_never_contribute_repeated_observations(self):
        a, b, c = _run('a'), _run('b'), _run('c')
        for left, right in [([], [a]), ([a], []), ([a, a], [b]), ([a, b], [b, c]),
                            ([a], [_run(str(n)) for n in range(11)])]:
            with self.assertRaises(ValueError):
                analysis.compare_runs(left, right)
        for change in [{'scenario': 'other'}, {'environment': {'power_plan': 'battery'}},
                       {'interval_ms': 500}, {'seconds': 10}, {'target': None},
                       {'frames': _frames()}, {'target_fps': 144}, {'variant': 'patch-7'}]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                analysis.compare_runs([a], [b, {**c, **change}])

    def test_variant_is_the_intentional_change_across_groups(self):
        left = [_run('a', variant='main'), _run('b', variant='main')]
        right = [_run('c', variant='patch'), _run('d', variant='patch')]
        self.assertNotEqual(analysis.compare_runs(left, right)['status'], 'mismatch')
        self.assertEqual(compare(left[0], right[0])['status'], 'matched_metadata')

    def test_focused_comparison_keeps_omissions_and_frame_evidence(self):
        left, right = _run('a', frames=_frames()), _run('b', frames=_frames())
        left['metrics']['target_cpu_pct'] = {'mean': 15, 'count': 30}
        result = analysis.compare_runs([left], [right], metrics=['target_cpu_pct'])
        self.assertEqual(result['mean_deltas'], {})
        self.assertEqual(result['omitted'], ['target_cpu_pct'])
        self.assertEqual(result['frame_deltas']['p99_ms']['before'], 22)
        with self.assertRaisesRegex(ValueError, 'metric'):
            analysis.compare_runs([left], [right], metrics=['typo'])

    def test_comparing_spikes_uses_each_run_not_the_single_worst_sample(self):
        runs = [_run(str(i), metrics={'cpu_pct': {'count': 30, 'mean': 5, 'max': peak,
                                                  'max_at_ms': 1000 + i, 'p95': peak - 1}})
                for i, peak in enumerate((10, 15, 20, 31, 32, 99))]
        result = analysis.compare_runs(runs[:3], runs[3:], statistic='max')
        peak = result['max_deltas']['cpu_pct']
        self.assertEqual((peak['before'], peak['after'], peak['delta']), (15, 32, 17))
        self.assertEqual(peak['status'], 'separated_ranges')
        self.assertNotIn('mean_deltas', result)
        pair = analysis.compare_runs(runs[:1], runs[-1:], statistic='max')
        self.assertEqual(pair['max_deltas']['cpu_pct']['after_at_ms'], 1005)
        del runs[-1]['metrics']['cpu_pct']['p95']
        result = analysis.compare_runs(runs[:3], runs[3:], statistic='p95')
        self.assertEqual(result['p95_deltas'], {})
        self.assertEqual(result['omitted'], ['cpu_pct'])
        self.assertTrue(any('p95' in w for w in result['warnings']))
        with self.assertRaisesRegex(ValueError, 'statistic'):
            analysis.compare_runs(runs[:1], runs[-1:], statistic='count')

    def test_sparse_samples_cannot_certify_extrema_or_p95_but_keep_frame_rates(self):
        runs = []
        for i in range(6):
            count = 20 if i < 3 else 30
            runs.append(_run(str(i), samples=count, frames=_frames(mean_fps=50 + i),
                             metrics={'cpu_pct': {'count': count, 'max': 85 + i, 'p95': 20 + i}}))
        for statistic in ('max', 'p95'):
            diff = analysis.compare_runs(runs[:3], runs[3:], statistic=statistic)
            self.assertEqual(diff[statistic + '_deltas']['cpu_pct']['status'], 'inconclusive')
            self.assertEqual(diff['frame_deltas']['mean_fps']['status'], 'separated_ranges')
            self.assertTrue(any('cadence' in w for w in diff['warnings']))

    def test_net_change_checks_actual_span_between_readings_not_requested_duration(self):
        runs = [_run(str(i), sample_span_ms=27000 if i < 3 else 29000,
                     metrics={'tree_private_mib': {'count': 30, 'change': 270 if i < 3 else 290}})
                for i in range(6)]
        diff = analysis.compare_runs(runs[:3], runs[3:], statistic='change')
        self.assertEqual(diff['change_deltas']['tree_private_mib']['status'], 'inconclusive')
        self.assertTrue(any('span' in w for w in diff['warnings']))
        for run in runs:
            run['sample_span_ms'] = 29000
        diff = analysis.compare_runs(runs[:3], runs[3:], statistic='change')
        self.assertEqual(diff['change_deltas']['tree_private_mib']['status'], 'separated_ranges')

    def test_change_compares_growth_without_a_percentage_of_a_decline(self):
        a, b = _run('a'), _run('b')
        for run, delta in ((a, -10), (b, 10)):
            run['metrics']['target_private_mib'] = {'change': delta, 'count': run['samples']}
        result = analysis.compare_runs([a], [b], metrics=['target_private_mib'], statistic='change')
        change = result['change_deltas']['target_private_mib']
        self.assertEqual(change['delta'], 20)
        self.assertIsNone(change['relative_pct'])

    def test_compact_report_retains_partial_trace_and_hitch_navigation(self):
        run = _run('a', frames=_frames(worst_index=88, worst_end_ms=1212, swapchain='A',
                                       limitations=['generated_or_repeated_frames']))
        run['frames'].update(status='partial', issues=['etw_loss'])
        run.update(source_issues={'gpu_windows': {'status': 'partial', 'samples': 2}}, markers=[],
                   attribution={'peaks': {'cpu': {'pid': 100, 'elapsed_ms': 1100}},
                                'private_growth': {'target_tree': []}})
        brief = analysis.overview(run)
        self.assertEqual(brief['frames']['issues'], ['etw_loss'])
        self.assertEqual(brief['frames']['chains'][0]['worst_index'], 88)
        self.assertEqual(brief['frames']['chains'][0]['limitations'], ['generated_or_repeated_frames'])
        self.assertEqual(brief['attribution']['peaks']['cpu']['pid'], 100)
        self.assertEqual(brief['source_issues']['gpu_windows']['samples'], 2)

    def test_incomplete_metrics_are_omitted_for_both_groups(self):
        a, b, c = _run('a'), _run('b'), _run('c')
        a['metrics']['cpu_pct']['count'] -= 1
        c['metrics']['temperature'] = {'mean': 61, 'count': 30}
        result = analysis.compare_runs([a, b], [c])
        self.assertEqual(result['mean_deltas'], {})
        self.assertEqual(result['omitted'], ['cpu_pct', 'temperature'])
        self.assertTrue(any('coverage' in note for note in result['warnings']))

    def test_only_stable_adapter_indices_are_compared(self):
        a, b = _run('a'), _run('b')
        for run, uuid in [(a, 'x'), (b, 'y')]:
            run['environment']['nvidia_adapters'] = {'nv0': ['A', uuid], 'nv1': ['B', 'z']}
            for key in ('nv0_busy_pct', 'nv1_power_w', 'nv10_busy_pct'):
                run['metrics'][key] = {'count': 30, 'mean': 23}
        result = compare(a, b)
        self.assertEqual(result['status'], 'mismatch')
        self.assertEqual(result['omitted'], ['nv0_busy_pct', 'nv10_busy_pct'])
        self.assertIn('nv1_power_w', result['mean_deltas'])
        self.assertTrue(any('UUID' in note for note in result['warnings']))

    def test_short_unlabeled_and_early_runs_are_not_clean_matches(self):
        a = _run('a', elapsed_s=4, scenario='  ', end_reason='stopped')
        result = compare(a, {**a, 'id': 'b'})
        self.assertEqual(result['status'], 'caution')
        notes = ' '.join(result['warnings']).lower()
        for text in ('label', 'short', 'stopped'):
            self.assertIn(text, notes)

    def test_missing_target_withholds_identity_dependent_measurements(self):
        a = _run('a', frames=_frames())
        a['metrics']['target_cpu_pct'] = {'count': 30, 'mean': 4}
        for change in [{'target': None}, {'target': {'name': ''}}, {'end_reason': 'target_exited_or_reused'}]:
            result = compare(a, {**a, 'id': 'b', **change})
            self.assertIn('target_cpu_pct', result['omitted'])
            self.assertEqual(result['frame_deltas'], {})
            self.assertIn('cpu_pct', result['mean_deltas'])

    def test_frame_deltas_require_complete_like_for_like_capture(self):
        a = _run('a', frames=_frames(), target_fps=60)
        for change in [{'frames': _frames(frame_types={'Generated': 1800})},
                       {'frames': _frames(present_modes={'copy': 1800})},
                       {'frames': _frames(sync_intervals={'1': 1800})},
                       {'frames': _frames(allows_tearing={'1': 1800})},
                       {'frames': {'status': 'unavailable', 'mode': 'display'}},
                       {'frames': _frames(coverage_pct=75)}, {'frames': _frames(discontinuities=1)},
                       {'frames': {**_frames(), 'status': 'partial'}}, {'target_fps': 90}]:
            with self.subTest(change=change):
                result = compare(a, {**a, 'id': 'b', **change})
                self.assertNotEqual(result['status'], 'matched_metadata')
                self.assertEqual(result['frame_deltas'], {})
        with self.assertRaises(ValueError):
            analysis.compare_runs([a, _run('b', frames=_frames(frame_types={'Other': 1800}), target_fps=60)],
                                  [{**a, 'id': 'c'}])

    def test_mixed_frame_regimes_cannot_certify_repeated_system_or_frame_deltas(self):
        runs = [_run(str(i), cpu=i, frames=_frames(frame_types={
            'Application': 1799 if i < 3 else 1, 'Generated': 1 if i < 3 else 1799}))
            for i in range(6)]
        result = analysis.compare_runs(runs[:3], runs[3:])
        self.assertEqual(result['frame_deltas'], {})
        self.assertEqual(result['mean_deltas']['cpu_pct']['status'], 'inconclusive')
        self.assertTrue(any('Mixed' in w for w in result['warnings']))

    def test_exposure_difference_only_suppresses_counts_not_independent_rates(self):
        runs = [_run(str(i), cpu=10 + i, frames=_frames(observed_ms=29550 if i < 3 else 29910,
                     mean_fps=60 + i, hitches=5 + i)) for i in range(6)]
        diff = analysis.compare_runs(runs[:3], runs[3:])
        self.assertNotIn('hitches', diff['frame_deltas'])
        self.assertEqual(diff['frame_deltas']['mean_fps']['status'], 'separated_ranges')
        self.assertEqual(diff['mean_deltas']['cpu_pct']['status'], 'separated_ranges')
        self.assertTrue(any('Observed frame time' in w for w in diff['warnings']))

    def test_unstable_gpu_source_cautions_only_affected_metrics(self):
        runs = [_run(str(i), cpu=10 + i) for i in range(6)]
        for i, run in enumerate(runs):
            run['metrics']['target_gpu_engine_pct'] = {'mean': 70 - i, 'count': 30}
        runs[4]['source_issues'] = {'gpu_windows': {'status': 'partial', 'engine_churn': {'new': 3}, 'samples': 5}}
        diff = analysis.compare_runs(runs[:3], runs[3:])
        self.assertEqual(diff['mean_deltas']['target_gpu_engine_pct']['status'], 'inconclusive')
        self.assertEqual(diff['mean_deltas']['cpu_pct']['status'], 'separated_ranges')
        self.assertTrue(any('gpu_windows' in w for w in diff['warnings']))

    def test_simultaneous_captures_are_not_independent_repeats(self):
        runs = [_run(str(i), cpu=10 + i, started_at=f'2026-01-02T00:0{i}:00.000+00:00') for i in range(6)]
        runs[-1]['started_at'] = '2026-01-02T00:01:15.000+00:00'
        result = analysis.compare_runs(runs[:3], runs[3:])
        self.assertEqual(result['mean_deltas']['cpu_pct']['status'], 'inconclusive')
        self.assertTrue(any('overlap in time' in w for w in result['warnings']))

    def test_raw_hitch_counts_are_not_compared_over_different_exposures(self):
        a = _run('a', frames=_frames(hitches=27, coverage_pct=90, observed_ms=27000, hitches_per_s=1))
        b = _run('b', frames=_frames(hitches=30, coverage_pct=100, observed_ms=30000, hitches_per_s=1))
        result = compare(a, b)
        self.assertNotIn('hitches', result['frame_deltas'])
        self.assertEqual(result['frame_deltas']['hitches_per_s']['delta'], 0)
        self.assertEqual(result['status'], 'caution')

    def test_frame_rates_and_counts_are_distinct_and_do_not_pool_intervals(self):
        runs = [_run(str(n), target_fps=60, frames=_frames(intervals=100 * n, hitches=n, over_budget=n + 2,
                                                          frame_types={'Application': 100 * n}))
                for n in (1, 10, 3, 4, 5, 6)]
        deltas = analysis.compare_runs(runs[:3], runs[3:])['frame_deltas']
        self.assertEqual(deltas['hitches']['before'], 3)
        self.assertEqual(deltas['hitches']['delta'], 2)
        self.assertEqual(deltas['over_budget']['before'], 5)
        self.assertEqual(deltas['hitch_rate_pct']['delta'], 0)

    def test_repeat_frame_spread_uses_run_percentiles_and_budget_statistics(self):
        runs = [_run(str(n), frames=_frames(p99_ms=n, one_percent_low_fps=100 - n, hitch_time_pct=n,
                                            over_budget_time_pct=n), target_fps=60) for n in (12, 14, 16, 21, 23, 25)]
        deltas = analysis.compare_runs(runs[:3], runs[3:])['frame_deltas']
        for key in ('p99_ms', 'hitch_time_pct', 'over_budget_time_pct'):
            self.assertEqual(deltas[key]['delta'], 9)
            self.assertEqual(deltas[key]['status'], 'separated_ranges')
        self.assertEqual(deltas['one_percent_low_fps']['delta'], -9)
        self.assertEqual(deltas['p95_ms']['status'], 'inconclusive')
