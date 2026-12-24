import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import pywintypes

from perfglass import io_devices as io


_MIB = 1 << 20


def nic(name, sent, received, drops=0, errors=0):
    return SimpleNamespace(alias=name, sent=sent, received=received,
                           tx_speed=10_000_000_000, rx_speed=2**64 - 1,
                           in_discards=drops, out_discards=drops + 1,
                           in_errors=errors, out_errors=errors + 2)


class DeviceTests(unittest.TestCase):
    def sample(self, *interfaces, disks=None):
        # Each collection replaces all instances. PDH returns rates, IP Helper totals.
        with ExitStack() as stack:
            stack.enter_context(patch.object(io, '_interfaces', side_effect=interfaces))
            stack.enter_context(patch.object(io.time, 'perf_counter', side_effect=range(0, 2 * len(interfaces), 2)))
            if disks is not None:
                pdh = stack.enter_context(patch.object(io, 'pdh'))
                pdh.AddEnglishCounter.side_effect = lambda _, path: path.rsplit('\\', 1)[1]
                samples = iter(disks)
                current = {}

                def collect(_):
                    nonlocal current
                    current = next(samples)
                    if isinstance(current, Exception):
                        raise current

                def values(counter, _):
                    column = current[counter]
                    if isinstance(column, Exception):
                        raise column
                    return column

                pdh.CollectQueryData.side_effect = collect
                pdh.GetFormattedCounterArray.side_effect = values
            devices = io.Devices(stack, details=disks is not None)
            devices.prime()
            return [devices.read() for _ in interfaces[1:]]

    def test_virtual_traffic_is_visible_but_not_added_to_hardware(self):
        before = {(1, True): nic('Old alias', 100, 200, 7, 1), (2, False): nic('VPN', 0, 0)}
        after = {(1, True): nic('Office', 100 + _MIB, 200 + 2 * _MIB, 9, 4),
                 (2, False): nic('VPN', 4 * _MIB, 0)}
        result, = self.sample(before, after, disks=[disk_sample(), disk_sample()])
        self.assertEqual(result['network'], {'sent_mib_s': .5, 'received_mib_s': 1})
        self.assertEqual(result['interfaces']['status'], 'ok')
        office = next(r for r in result['interfaces']['rows'] if r['hardware'])
        self.assertEqual(office['name'], 'Office')
        self.assertEqual(office['send_link_mbps'], 10_000)
        self.assertIsNone(office['receive_link_mbps'])
        self.assertEqual((office['errors_in_delta'], office['errors_out_delta']), (3, 3))
        self.assertEqual((office['drops_in_delta'], office['drops_out_delta']), (2, 2))
        self.assertEqual(io.device_highlights(result)['interface']['name'], 'VPN')

    def test_hardware_sum_preserves_low_traffic_and_virtual_only_is_not_idle(self):
        before = {(1, True): nic('A', 0, 0), (2, True): nic('B', 0, 0)}
        after = {(1, True): nic('A', 64, 0), (2, True): nic('B', 192, _MIB)}
        virtual = {(3, False): nic('VPN', 0, 0)}
        active, disconnected, no_hardware = self.sample(before, after, virtual, virtual)
        self.assertEqual(active['network'], {'sent_mib_s': .000122, 'received_mib_s': .5})
        for result in (disconnected, no_hardware):
            self.assertEqual(result['network']['status'], 'unavailable')

    def test_reset_new_missing_and_failed_reads_do_not_bias_aggregate(self):
        old = {(1, True): nic('A', 9, 20), (2, True): nic('B', 1, 0)}
        reset = {(1, True): nic('A', 1, 21), (2, True): nic('B', 10 * _MIB, 0)}
        changed = {(3, True): nic('A', 2, 22), (2, True): nic('B', 11 * _MIB, 0)}
        results = self.sample(old, reset, changed, OSError('table offline'), changed, changed)
        for result in results[:-1]:
            self.assertEqual(result['network']['status'], 'unavailable')
            self.assertNotIn('sent_mib_s', result['network'])
        self.assertEqual(results[-1], {'network': {'sent_mib_s': 0, 'received_mib_s': 0}})

    def test_healthy_nic_survives_virtual_churn_and_discard_reset(self):
        before = {(1, True): nic('A', 0, 0, 8), (2, False): nic('V', 0, 0)}
        after = {(1, True): nic('A', 0, _MIB, 0), (3, False): None}
        result, = self.sample(before, after, disks=[disk_sample(), disk_sample()])
        self.assertEqual(result['network']['received_mib_s'], .5)
        self.assertEqual(result['interfaces']['status'], 'partial')
        row = io.device_highlights(result)['interface']
        self.assertEqual(row['name'], 'A')
        self.assertIsNone(row['drops_in_delta'])
        self.assertEqual(row['errors_in_delta'], 0)

    def test_disk_latency_requires_transfers_and_excludes_totals(self):
        result, = self.sample({}, {}, disks=[disk_sample(), disk_sample()])
        self.assertEqual(result['disks']['status'], 'ok')
        rows = {row['name']: row for row in result['disks']['rows']}
        self.assertEqual(set(rows), {'0', '1 C: D:', '2 E:'})
        self.assertIsNone(rows['0']['ms_per_transfer'])
        self.assertEqual(rows['2 E:']['ms_per_transfer'], 0)
        active = io.device_highlights(result)['disk']
        self.assertEqual(active['name'], '1 C: D:')
        self.assertEqual((active['read_mib_s'], active['write_mib_s']), (1, 2))
        self.assertEqual(active['ms_per_transfer'], 2.5)
        self.assertEqual((active['queue'], active['avg_queue']), (1, .25))

    def test_missing_disk_counters_and_query_outage_recover_without_long_delta(self):
        error = pywintypes.error(5, 'PDH', 'unavailable')
        partial = disk_sample()
        partial['Avg. Disk sec/Transfer'] = error
        partial['Disk Read Bytes/sec']['0'] = float('nan')
        samples = [disk_sample(), partial, error, disk_sample(), disk_sample()]
        first, outage, warm, recovered = self.sample(*[{} for _ in samples], disks=samples)
        self.assertEqual(first['disks']['status'], 'partial')
        self.assertIsNone(io.device_highlights(first)['disk']['ms_per_transfer'])
        self.assertIsNone(next(r for r in first['disks']['rows'] if r['name'] == '0')['read_mib_s'])
        for result in (outage, warm):
            self.assertEqual(result['disks']['status'], 'unavailable')
            self.assertIsNone(io.device_highlights(result)['disk'])
        self.assertEqual(recovered['disks']['status'], 'ok')

    def test_new_disk_is_not_a_spike_and_idle_has_no_leader(self):
        before = disk_sample()
        for column in before.values():
            del column['1 C: D:']
        result, = self.sample({}, {}, disks=[before, disk_sample()])
        self.assertEqual(result['disks']['status'], 'partial')
        self.assertEqual(io.device_highlights(result)['disk']['name'], '2 E:')
        idle = {'disks': {'rows': [{'iops': 0}]}, 'interfaces': {'rows': [{'sent_mib_s': 0, 'received_mib_s': 0}]}}
        self.assertEqual(io.device_highlights(idle), {'disk': None, 'interface': None})


def disk_sample() -> dict:
    values = {'Disk Read Bytes/sec': _MIB, 'Disk Write Bytes/sec': 2 * _MIB,
              'Disk Transfers/sec': 100, 'Current Disk Queue Length': 1,
              'Avg. Disk Queue Length': .25, 'Avg. Disk sec/Transfer': .0025}
    return {counter: {'0': 0, '1 C: D:': value, '2 E:': 10 if counter == 'Disk Transfers/sec' else 0,
                      '_Total': 999} for counter, value in values.items()}
