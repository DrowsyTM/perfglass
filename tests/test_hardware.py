import unittest
from types import SimpleNamespace

from perfglass.hardware import _compact, cpu_activity


def ticks(user, system, idle):
    # Windows interrupt and DPC time is already counted within system time.
    return SimpleNamespace(user=user, system=system, idle=idle, interrupt=system, dpc=system)


class CpuTests(unittest.TestCase):
    def test_compact_peaks_are_independent_of_localized_duplicate_labels(self):
        readings = [{'label': 'Temperatur', 'unit': '°C', 'metric': 'cpu_temperature', 'value': v}
                    for v in (50, 68, 42)]
        compact = _compact(readings)
        self.assertEqual([item['value'] for item in compact], [68])
        self.assertEqual(compact[0]['aggregation'], 'max')

    def test_a_saturated_thread_is_visible_at_low_system_usage(self):
        before = [ticks(0, 0, 0)] * 8
        after = [ticks(0, 1, 0)] + [ticks(0, 0, 1)] * 7
        result = cpu_activity(before, after, 1, details=True)
        self.assertEqual(result['busy_pct'], 12.5)
        self.assertEqual(result['busiest_logical_pct'], 100)
        self.assertEqual(result['logical_busy_pct'][1], 0)

    def test_parked_cpu_with_unchanged_idle_ticks_does_not_hide_activity(self):
        before = [ticks(0, 0, 0)] * 2
        after = [ticks(.5, 0, .5), ticks(0, 0, 0)]
        result = cpu_activity(before, after, 1, details=True)
        self.assertEqual(result['busy_pct'], 25)
        self.assertEqual(result['logical_busy_pct'], [50, None])

    def test_idle_clock_corrections_and_sub_tick_drift_do_not_erase_activity(self):
        before = [ticks(0, 7897.812500000058, 0), ticks(0, 0, 1), ticks(0, 0, 0)]
        after = [ticks(0, 7897.8125, .5), ticks(0, 0, .984375), ticks(.75, 0, .25)]
        result = cpu_activity(before, after, 1, details=True)
        self.assertEqual(result['logical_busy_pct'], [0, None, 75])
        self.assertEqual(result['busy_pct'], 25)

    def test_zero_elapsed_reset_or_topology_change_is_not_idle(self):
        baseline = [ticks(1, 1, 1)]
        for after in (baseline, [ticks(2, 0, 2)], baseline * 2):
            self.assertIsNone(cpu_activity(baseline, after, 1, details=False)['busy_pct'])
