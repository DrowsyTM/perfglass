import unittest
from contextlib import ExitStack
from unittest.mock import patch

from perfglass import gpu_counters as gpu


_A = "luid_0x00000000_0x00000abc_phys_0"
_B = "luid_0x00000000_0x00000abc_phys_1"
_C = "luid_0x00000001_0x00000abc_phys_0"


def _item(name, first, second=0, status=0):
    item = gpu._Item()
    item.name = name
    item.raw.first = first
    item.raw.second = second
    item.raw.status = status
    return item


def _engine(pid, adapter, index, busy, time, status=0):
    return _item(f"pid_{pid}_{adapter}_eng_{index}_engtype_Copy_1", busy, time, status)


class GpuTests(unittest.TestCase):
    def sample(self, *snapshots):
        # Only the native query is substituted; each collection replaces all instances.
        data = iter(snapshots)
        with ExitStack() as stack, patch.object(gpu, "_Pdh") as native:
            query = native.return_value

            def collect():
                snapshot = next(data)
                if isinstance(snapshot, OSError):
                    raise snapshot

                def items(field):
                    value = snapshot.get(field, ())
                    if isinstance(value, OSError):
                        raise value
                    return value

                query.items.side_effect = items

            query.collect.side_effect = collect
            counters = gpu.GpuCounters(stack)
            return [counters.read() for _ in snapshots[1:]]

    def test_busiest_engine_sums_pids_not_parallel_engines_or_adapters(self):
        rows = [(1, _A, 1, 20), (2, _A, 1, 30), (1, _A, 2, 40),
                (1, _B, 1, 25), (1, _C, 1, 35)]
        before = [_engine(pid, adapter, i, 200, 500) for pid, adapter, i, _ in rows]
        after = [_engine(pid, adapter, i, 200 + busy, 600) for pid, adapter, i, busy in rows]
        [(info, processes)] = self.sample({"engine": before}, {"engine": after[::-1]})
        self.assertEqual(processes[1]["gpu_engine_pct"], 40)
        self.assertEqual(processes[1]["gpu_engine"], f"{_A}_eng_2_engtype_Copy_1")
        adapters = {a["adapter"]: a["gpu_engine_pct"] for a in info["adapters"]}
        self.assertEqual(adapters, {_A: 50, _B: 25, _C: 35})

    def test_process_memory_sums_adapters_but_adapter_gauges_are_independent(self):
        mib = 1 << 20
        process_a, process_b = f"pid_42_{_A}", f"pid_42_{_B}"
        sample = {
            "engine": [_engine(42, _A, 1, 10, 150, status=1)],
            "process_dedicated": [_item(process_a, mib), _item(process_b, mib // 4)],
            "process_shared": [_item(process_b, 0), _item(process_a, 2 * mib)],
            "adapter_dedicated": [_item(_A, 8 * mib), _item(_B, 0)],
            "adapter_shared": [_item(_B, mib), _item(_A, 3 * mib)],
        }
        [(info, processes)] = self.sample({"engine": [_engine(42, _A, 1, 10, 100)]}, sample)
        self.assertEqual(info["status"], "ok")
        self.assertEqual(processes[42]["gpu_engine_pct"], 0)
        self.assertEqual(processes[42]["gpu_dedicated_mib"], 1.25)
        self.assertEqual(processes[42]["gpu_shared_mib"], 2)
        adapters = {a["adapter"]: a for a in info["adapters"]}
        self.assertEqual(adapters[_A]["gpu_dedicated_mib"], 8)
        self.assertEqual(adapters[_B]["gpu_shared_mib"], 1)
        self.assertNotIn("gpu_engine_pct", adapters[_B])

    def test_missing_or_bad_gauge_does_not_understate_a_pid_sum(self):
        a, b = f"pid_1_{_A}", f"pid_1_{_B}"
        good = [_item(a, 1 << 20), _item(b, 0)]
        for bad in ([], [_item(a, 0)], [_item(a, 0), _item(b, 0, status=3)],
                    [_item(a, 0), _item(b, -1)], OSError("access denied")):
            with self.subTest(bad=bad):
                [(info, processes)] = self.sample({}, {"process_shared": good, "process_dedicated": bad})
                self.assertEqual(info["status"], "partial")
                self.assertIn("process_dedicated", info["errors"])
                self.assertEqual(processes[1], {"gpu_shared_mib": 1})

    def test_new_reset_invalid_and_disappeared_instances_are_not_idle(self):
        before = [_engine(pid, _A, 1, 40, 100) for pid in (1, 2, 3, 4)]
        after = [_engine(1, _A, 1, 1, 200), _engine(2, _A, 1, 60, 100),
                 _engine(3, _A, 1, 70, 200, status=3), _engine(5, _A, 1, 70, 200)]
        recovered = [_engine(1, _A, 1, 21, 300), _engine(5, _A, 1, 70, 300)]
        (info, missing), (_, processes) = self.sample(
            {"engine": before}, {"engine": after}, {"engine": recovered}
        )
        self.assertEqual(info["status"], "unavailable")
        self.assertIn("engine", info["errors"])
        self.assertEqual(missing, {})
        self.assertEqual(processes[1]["gpu_engine_pct"], 20)
        self.assertEqual(processes[5]["gpu_engine_pct"], 0)

    def test_reset_hides_only_affected_pid_and_adapter_peaks(self):
        before = [_engine(1, _A, 1, 20, 100), _engine(1, _A, 2, 30, 100), _engine(2, _B, 1, 10, 100)]
        after = [_engine(1, _A, 1, 25, 200), _engine(1, _A, 2, 0, 200), _engine(2, _B, 1, 40, 200)]
        [(info, processes)] = self.sample({'engine': before}, {'engine': after})
        self.assertNotIn('gpu_engine_pct', processes[1])
        self.assertEqual(processes[1]['gpu_engine_observed_pct'], 5)
        self.assertEqual(processes[2]['gpu_engine_pct'], 30)
        adapters = {a['adapter']: a for a in info['adapters']}
        self.assertNotIn('gpu_engine_pct', adapters[_A])
        self.assertEqual(adapters[_A]['gpu_engine_observed_pct'], 5)
        self.assertEqual(adapters[_B]['gpu_engine_pct'], 30)

    def test_churn_preserves_busy_engine_evidence_without_claiming_complete_utilization(self):
        stable = [_engine(1, _A, 1, 0, 100), _engine(2, _A, 1, 0, 100)]
        for extra in ([_engine(1, _A, 2, 0, 200)], [_engine(1, _B, 1, 0, 200)]):
            after = [_engine(1, _A, 1, 70, 200), _engine(2, _A, 1, 15, 200), *extra]
            [(info, rows)] = self.sample({'engine': stable}, {'engine': after})
            self.assertEqual(info['status'], 'partial')
            self.assertEqual(rows[1]['gpu_engine_observed_pct'], 70)
            self.assertNotIn('gpu_engine_pct', rows[1])
            self.assertEqual(rows[2]['gpu_engine_pct'], 15)
            adapter = info['adapters'][0]
            field = 'gpu_engine_observed_pct' if _A in extra[0].name else 'gpu_engine_pct'
            self.assertEqual(adapter[field], 85)

    def test_reset_from_negative_baseline_does_not_create_a_utilization_spike(self):
        before = [_engine(1, _A, 0, -10_000_000_000, 100)]
        after = [_engine(1, _A, 0, 0, 200)]
        [(info, processes)] = self.sample({"engine": before}, {"engine": after})
        self.assertEqual(info["status"], "unavailable")
        self.assertNotIn(1, processes)

    def test_valid_signed_timer_baselines_use_deltas_not_absolute_readings(self):
        before = [_engine(1, _A, 0, -10_000_000_000, 100), _engine(2, _A, 0, -500, 100)]
        after = [_engine(1, _A, 0, -10_000_000_000, 200), _engine(2, _A, 0, -495, 200)]
        [(info, processes)] = self.sample({"engine": before}, {"engine": after})
        self.assertNotIn("engine", info["errors"])
        self.assertEqual(processes[1]["gpu_engine_pct"], 0)
        self.assertEqual(processes[2]["gpu_engine_pct"], 5)

    def test_query_outage_breaks_interval_but_gauges_can_recover_immediately(self):
        initial = {"engine": [_engine(1, _A, 0, 10, 100)]}
        recovery = {"engine": [_engine(1, _A, 0, 80, 300)], "process_shared": [_item(f"pid_1_{_A}", 0)]}
        (info, _), (_, processes), (_, later) = self.sample(
            initial, OSError("permission denied"), recovery, {"engine": [_engine(1, _A, 0, 89, 400)]}
        )
        self.assertEqual(info["status"], "unavailable")
        self.assertIn("permission denied", info["errors"]["query"])
        self.assertEqual(processes[1], {"gpu_shared_mib": 0})
        self.assertEqual(later[1]["gpu_engine_pct"], 9)
