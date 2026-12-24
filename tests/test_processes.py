import ctypes
import struct
import unittest
from unittest.mock import patch

from perfglass import processes


_CREATED = 134_567_890_123_456_789
_MIB = 1024 * 1024


def _thread(tid, created=_CREATED + 1, *, user=0, kernel=0, switches=0, state=2, reason=0, pid=8):
    thread = bytearray(80)
    struct.pack_into('<qqq', thread, 0, kernel, user, created)
    struct.pack_into('<QQ', thread, 40, pid, tid)
    struct.pack_into('<III', thread, 64, switches, state, reason)
    return thread


def _record(pid, created=_CREATED, user=0, kernel=0, read=0, write=0, name=r'C:\apps\test.exe',
            threads=None):
    # x64 SYSTEM_PROCESS_INFORMATION followed by threads and a counted name.
    if threads is None:
        threads = [_thread(12, pid=pid)]
    image = name.encode('utf-16-le')
    pos = 256 + 80 * len(threads)
    record = bytearray((pos + len(image) + 7) & ~7)
    struct.pack_into('<I', record, 4, len(threads))
    struct.pack_into('<qqqHH', record, 32, created, user, kernel, len(image), len(image))
    struct.pack_into('<QQI', record, 80, pid, 24, 17)
    struct.pack_into('<Q', record, 144, 3 * _MIB)
    struct.pack_into('<Q', record, 200, 2 * _MIB)
    struct.pack_into('<qq', record, 232, read, write)
    record[256:pos] = b''.join(threads)
    record[pos:pos + len(image)] = image
    return record


def _snapshot(*records):
    def fill(buffer):
        offset = 0
        for i, record in enumerate(records):
            buffer[offset:offset + len(record)] = record
            if i + 1 < len(records):
                struct.pack_into('<I', buffer, offset, len(record))
            count, = struct.unpack_from('<I', record, 4)
            pos = offset + 256 + count * 80
            struct.pack_into('<Q', buffer, offset + 64, ctypes.addressof(buffer) + pos)
            offset += len(record)
        return offset
    return fill


def _threads(sampler: processes.Processes) -> dict:
    sampler.read()
    assert sampler.thread_usage is not None
    return sampler.thread_usage


class ProcessesTests(unittest.TestCase):
    def sample(self, *sweeps, interval=2, thread_pid=None):
        snapshots = iter(sweeps)

        def query(info_class, buffer, size, used):
            result = next(snapshots)
            if isinstance(result, int):
                return result
            used.value = result(buffer)
            return 0

        self.enterContext(patch.object(processes, '_query', query))
        self.enterContext(patch.object(processes, '_processor_count', lambda group: 4))
        self.enterContext(patch.object(processes, 'perf_counter', side_effect=(
            time for i in range(len(sweeps)) for time in (i * interval, i * interval)
        )))
        return processes.Processes(thread_pid=thread_pid)

    def test_hot_threads_use_one_logical_cpu_and_only_the_selected_pid(self):
        sampler = self.sample(
            _snapshot(_record(8, threads=[_thread(12, user=50, switches=30), _thread(16)]),
                      _record(24, threads=[_thread(32, pid=24)])),
            _snapshot(_record(24, threads=[_thread(32, pid=24, user=20_000_000)]),
                      _record(8, threads=[
                          _thread(16, user=5_000_000, switches=2, reason=5),
                          _thread(12, user=10_000_050, kernel=5_000_000, switches=46, state=5, reason=4),
                      ])),
            thread_pid=8,
        )
        usage = _threads(sampler)
        self.assertEqual(usage['pid'], 8)
        self.assertEqual(usage['status'], 'ok')
        self.assertEqual(usage['context_switches_s'], 9)
        self.assertEqual(usage['rows'], [
            {'tid': 12, 'created': str(_CREATED + 1), 'cpu_pct_one_logical': 75,
             'context_switches_s': 8, 'state': 'Waiting', 'wait_reason': 'DelayExecution'},
            {'tid': 16, 'created': str(_CREATED + 1), 'cpu_pct_one_logical': 25,
             'context_switches_s': 1, 'state': 'Running', 'wait_reason': None},
        ])

    def test_top_ten_caps_cpu_and_counts_switches_outside_the_page(self):
        sampler = self.sample(
            _snapshot(_record(8, threads=[_thread(tid) for tid in range(1, 13)])),
            _snapshot(_record(8, threads=[_thread(tid, kernel=2_000_000 * tid, switches=1)
                                           for tid in range(1, 13)])),
            thread_pid=8,
        )
        usage = _threads(sampler)
        self.assertEqual([r['tid'] for r in usage['rows']], list(range(12, 2, -1)))
        self.assertEqual(usage['rows'][0]['cpu_pct_one_logical'], 100)
        self.assertEqual(usage['valid_threads'], 12)
        self.assertEqual(usage['context_switches_s'], 6)

    def test_owner_change_or_missing_sweep_breaks_all_thread_windows(self):
        old = _snapshot(_record(8))
        new = _snapshot(_record(8, created=_CREATED + 1, threads=[_thread(12, user=100)]))
        missing = _snapshot(_record(4))
        sampler = self.sample(old, new, missing, new, _snapshot(_record(
            8, created=_CREATED + 1, threads=[_thread(12, user=10_000_100)])), thread_pid=8)
        for status in ('warming_up', 'unavailable', 'warming_up'):
            usage = _threads(sampler)
            self.assertEqual(usage['status'], status)
            self.assertEqual(usage['rows'], [])
            self.assertIsNone(usage['context_switches_s'])
        self.assertEqual(_threads(sampler)['rows'][0]['cpu_pct_one_logical'], 50)

    def test_reused_new_and_exited_threads_do_not_contribute_inherited_rates(self):
        sampler = self.sample(
            _snapshot(_record(8, threads=[_thread(12), _thread(16)])),
            _snapshot(_record(8, threads=[_thread(12, user=5_000_000, switches=6),
                                          _thread(16, _CREATED + 2, user=18_000_000),
                                          _thread(20, user=20_000_000)])),
            _snapshot(_record(8, threads=[_thread(16, _CREATED + 2, user=20_000_000)])),
            thread_pid=8,
        )
        for tid, cpu, previous, total in ((12, 25, 2, 3), (16, 10, 3, 1)):
            usage = _threads(sampler)
            self.assertEqual(usage['status'], 'partial')
            self.assertEqual((usage['previous_threads'], usage['valid_threads'], usage['total_threads']),
                             (previous, 1, total))
            self.assertIsNone(usage['context_switches_s'])
            self.assertEqual([(r['tid'], r['cpu_pct_one_logical']) for r in usage['rows']], [(tid, cpu)])

    def test_missing_creation_time_or_thread_breaks_a_reappearing_tids_baseline(self):
        live = _snapshot(_record(8, threads=[_thread(12, user=1_000_000)]))
        sampler = self.sample(
            live, _snapshot(_record(8, created=0)), live,
            _snapshot(_record(8, threads=[])), live,
            _snapshot(_record(8, threads=[_thread(12, created=0)])), live,
            _snapshot(_record(8, threads=[_thread(12, user=5_000_000)])), thread_pid=8,
        )
        for _ in range(6):
            usage = _threads(sampler)
            self.assertEqual(usage['valid_threads'], 0)
            self.assertEqual(usage['rows'], [])
            self.assertIsNone(usage['context_switches_s'])
        self.assertEqual(_threads(sampler)['rows'][0]['cpu_pct_one_logical'], 20)

    def test_thread_counter_resets_and_unidentified_threads_do_not_look_idle(self):
        sampler = self.sample(
            _snapshot(_record(8, threads=[_thread(12, user=20), _thread(16, switches=500),
                                          _thread(20, created=0), _thread(24)])),
            _snapshot(_record(8, threads=[_thread(12, user=10, kernel=19_000_000),
                                          _thread(16, switches=1, kernel=5_000_000),
                                          _thread(20, created=0, user=15_000_000),
                                          _thread(24, pid=40, user=20_000_000)])),
            thread_pid=8,
        )
        usage = _threads(sampler)
        self.assertEqual(usage['status'], 'partial')
        self.assertEqual([r['tid'] for r in usage['rows']], [16])
        self.assertIsNone(usage['rows'][0]['context_switches_s'])
        self.assertIsNone(usage['context_switches_s'])

    def test_no_ticks_and_no_elapsed_time_do_not_nominate_a_hottest_thread(self):
        sampler = self.sample(_snapshot(_record(8)),
                              _snapshot(_record(8, threads=[_thread(12, switches=6)])), thread_pid=8)
        usage = _threads(sampler)
        self.assertEqual(usage['rows'], [])
        self.assertEqual(usage['context_switches_s'], 3)
        sampler = self.sample(_snapshot(_record(8)),
                              _snapshot(_record(8, threads=[_thread(12, user=20_000_000)])),
                              thread_pid=8, interval=0)
        usage = _threads(sampler)
        self.assertEqual(usage['rows'], [])
        self.assertIsNone(usage['context_switches_s'])

    def test_incomplete_thread_record_does_not_advance_window(self):
        def truncated(buffer):
            return _snapshot(_record(8, threads=[_thread(12, user=12_000_000)], name=''))(buffer) - 1

        sampler = self.sample(_snapshot(_record(8)), truncated,
                              _snapshot(_record(8, threads=[_thread(12, user=20_000_000)])), thread_pid=8)
        with self.assertRaises(OSError):
            sampler.read()
        self.assertEqual(_threads(sampler)['rows'][0]['cpu_pct_one_logical'], 50)

    def test_pid_reuse_and_new_processes_have_no_inherited_rates(self):
        sampler = self.sample(
            _snapshot(_record(0), _record(4, name='System'), _record(20), _record(28)),
            _snapshot(_record(4, user=15_000_000, kernel=5_000_000, read=3 * _MIB,
                              write=_MIB, name='System'),
                      _record(20, created=_CREATED + 1, user=500, read=_MIB), _record(32)),
        )
        baseline = sampler.identities
        self.assertEqual(baseline[20], ('test.exe', _CREATED))
        self.assertNotIn(0, baseline)
        rows = sampler.read()
        self.assertEqual(set(rows), {4, 20, 32})
        self.assertEqual(rows[4], {
            'pid': 4, 'name': 'System', 'created': str(_CREATED), 'parent_pid': 24,
            'cpu_pct': 25.0, 'rss_mib': 3.0, 'private_mib': 2.0,
            'read_mib_s': 1.5, 'write_mib_s': 0.5, 'threads': 1, 'handles': 17,
        })
        self.assertNotEqual(baseline[20], sampler.identities[20])
        self.assertEqual(sampler.identities[20], ('test.exe', _CREATED + 1))
        self.assertNotIn(28, sampler.identities)
        for pid in (20, 32):
            for key in ('cpu_pct', 'read_mib_s', 'write_mib_s'):
                self.assertIsNone(rows[pid][key])

    def test_buffer_resize_preserves_baseline_and_cpu_is_bounded(self):
        sampler = self.sample(
            _snapshot(_record(8, name='工作.exe')), 0xC0000004,
            _snapshot(_record(8, name='工作.exe', user=160_000_001, read=4 * _MIB)),
        )
        row = sampler.read()[8]
        self.assertEqual(row['name'], '工作.exe')
        self.assertEqual(row['read_mib_s'], 1)
        self.assertEqual(row['cpu_pct'], 100)

    def test_counter_regression_is_not_misreported_as_inactivity(self):
        sampler = self.sample(
            _snapshot(_record(8, user=200, read=500), _record(12, created=0)),
            _snapshot(_record(8, user=100, kernel=300, read=100), _record(12, created=0)),
        )
        rows = sampler.read()
        self.assertIsNone(rows[8]['cpu_pct'])
        self.assertIsNone(rows[8]['read_mib_s'])
        self.assertEqual(rows[8]['write_mib_s'], 0)
        self.assertIsNone(rows[12]['cpu_pct'])

    def test_no_elapsed_time_means_no_rates(self):
        sampler = self.sample(_snapshot(_record(8)), _snapshot(_record(8)), interval=0)
        row = sampler.read()[8]
        for key in ('cpu_pct', 'read_mib_s', 'write_mib_s'):
            self.assertIsNone(row[key])

    def test_bad_buffers_never_publish_partial_or_stale_identities(self):
        def crossed_record(buffer):
            used = _snapshot(_record(16), _record(20))(buffer)
            struct.pack_into('<Q', buffer, 64, ctypes.addressof(buffer) + used - 32)
            return used

        def truncated(buffer):
            return _snapshot(_record(24))(buffer) - 16

        def broken_chain(buffer):
            used = _snapshot(_record(32))(buffer)
            struct.pack_into('<I', buffer, 0, 8)
            return used

        sampler = self.sample(_snapshot(_record(8)), crossed_record, truncated, broken_chain,
                              0xC0000022, _snapshot(_record(8, read=10 * _MIB)))
        for _ in range(3):
            with self.assertRaises(OSError):
                sampler.read()
            self.assertEqual(sampler.identities, {8: ('test.exe', _CREATED)})
        with self.assertRaisesRegex(OSError, '0xC0000022'):
            sampler.read()
        self.assertEqual(sampler.read()[8]['read_mib_s'], 1.0)
