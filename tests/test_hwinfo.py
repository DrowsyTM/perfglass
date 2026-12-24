import struct
import unittest

from perfglass.hwinfo import _decode


NOW = 1_800_000_000


def snapshot(*, extended=False, poll=NOW, power=42.25, extra=()):
    # Leave gaps between sections and padding after extended records.
    sensors = 64
    sensor_size, reading_size = (400, 468) if extended else (264, 316)
    readings = sensors + 2 * sensor_size + 12
    rows = [
        (1, 0, b'GPU Temperature', b'\xb0C', 72),
        (1, 1, b'Core 0 Distance to TjMAX', b'\xb0C', 48),
        (5, 1, b'CPU Package Power Limit', b'W', 125),
        (1, 1, b'Core 0', b'\xb0C', 52.5),
        (5, 1, b'CPU Package Power', b'W', power),
        *extra,
    ]
    data = bytearray(readings + reading_size * len(rows))
    struct.pack_into('<4sIIq7I', data, 0, b'HWiS', 2 if extended else 1, 0, poll,
                     sensors, sensor_size, 2, readings, reading_size, len(rows), 6000)
    struct.pack_into('<II128s128s', data, sensors, 10, 0, b'GPU [#0]', b'CPU [#1]')
    cpu = sensors + sensor_size
    struct.pack_into('<II128s128s', data, cpu, 20, 1, b'CPU [#1]: Intel DTS', b'Processor')
    if extended:
        struct.pack_into('128s', data, cpu + 264, 'Processeur n°2'.encode())
    for i, (kind, index, label, unit, value) in enumerate(rows):
        start = readings + i * reading_size
        alias = b'Package' if label == b'CPU Package Power' else b''
        struct.pack_into('<III128s128s16s4d', data, start, kind, index, i, label,
                         alias, unit, value, 5, 110, 25)
        if extended and label == b'Core 0':
            struct.pack_into('128s16s', data, start + 316, 'Cœur 0'.encode(), '°C'.encode())
    return data


class HwinfoTests(unittest.TestCase):
    def test_current_cpu_values_with_renamed_and_unrelated_sensors(self):
        result = _decode(snapshot(), NOW)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['poll_unix_s'], NOW)
        self.assertEqual([(r['device'], r['label'], r['unit'], r['value'])
                          for r in result['readings']], [
            ('Processor', 'Core 0', '°C', 52.5),
            ('Processor', 'Package', 'W', 42.25),
        ])
        self.assertEqual(result['unavailable'],
                         ['core_clock', 'effective_clock', 'package_temperature'])
        self.assertEqual(result['readings'][1]['original_label'], 'CPU Package Power')

    def test_clocks_keep_core_and_thread_labels_without_aggregate_or_bus_values(self):
        data = snapshot(extended=True, extra=[
            (6, 1, b'P-core 0 Clock (perf #1/2)', b'MHz', 4900),
            (6, 1, b'P-core 0 T1 Effective Clock', b'MHz', 132.25),
            (6, 1, b'E-core 6 Effective Clock', b'MHz', 0),
            (6, 1, b'Core 1 Clock', b'MHz', 3700),
            (6, 0, b'Core 1 Clock', b'MHz', 700),
            (6, 1, b'Bus Clock', b'MHz', 100),
            (6, 1, b'Average Effective Clock', b'MHz', 150),
            (6, 1, b'Core 2 Clock', b'W', 30),
            (6, 1, b'Core 3 Clock', b'MHz', -1),
            (6, 1, b'Core 4 Clock', b'MHz', float('inf')),
            (1, 1, b'Core Max', b'\xb0C', 73),
        ])
        result = _decode(data, NOW)
        self.assertEqual([(r['label'], r['metric'], r['value']) for r in result['readings'][2:]], [
            ('P-core 0 Clock (perf #1/2)', 'core_clock', 4900),
            ('P-core 0 T1 Effective Clock', 'effective_clock', 132.25),
            ('E-core 6 Effective Clock', 'effective_clock', 0),
            ('Core 1 Clock', 'core_clock', 3700),
            ('Core Max', 'temperature', 73),
        ])
        self.assertEqual(result['unavailable'], ['package_temperature'])

    def test_die_temperature_is_distinct_from_package_temperature(self):
        result = _decode(snapshot(extra=[(1, 1, b'CPU (Tctl/Tdie)', b'\xb0C', 61)]), NOW)
        self.assertEqual(result['readings'][-1]['metric'], 'die_temperature')
        self.assertIn('package_temperature', result['unavailable'])

    def test_extended_text_and_slower_poll_interval(self):
        result = _decode(snapshot(extended=True, poll=NOW - 11), NOW)
        temp, power = result['readings']
        self.assertEqual((temp['device'], temp['label'], temp['unit'], temp['value']),
                         ('Processeur n°2', 'Cœur 0', '°C', 52.5))
        self.assertEqual((power['label'], power['value']), ('Package', 42.25))

    def test_old_or_invalid_poll_never_returns_last_values(self):
        for poll in (0, NOW - 60, NOW + 60):
            with self.subTest(poll=poll):
                result = _decode(snapshot(poll=poll), NOW)
                self.assertEqual(result['status'], 'stale')
                self.assertEqual(result['poll_unix_s'], poll)
                self.assertEqual(result['readings'], [])
                self.assertTrue(result['reason'])

    def test_bad_sections_and_stopped_publisher_are_not_partial_snapshots(self):
        data = snapshot()
        for damaged in (data[:43], data[:-1], b'DAED' + data[4:], b'????' + data[4:]):
            self.assertEqual(_decode(damaged, NOW)['status'], 'unavailable')
        for offset, value in ((20, 12), (24, 260), (32, 64), (36, 300), (40, 0xffffffff)):
            with self.subTest(offset=offset):
                damaged = data.copy()
                struct.pack_into('<I', damaged, offset, value)
                result = _decode(damaged, NOW)
                self.assertEqual(result['status'], 'unavailable')
                self.assertEqual(result['readings'], [])
                self.assertTrue(result['reason'])

    def test_missing_power_does_not_hide_valid_temperature(self):
        for value in (float('nan'), float('inf'), float.fromhex('0x1.fffffep127'), -1):
            result = _decode(snapshot(power=value), NOW)
            self.assertEqual([r['value'] for r in result['readings']], [52.5])
            self.assertEqual(result['unavailable'],
                             ['core_clock', 'effective_clock', 'package_power', 'package_temperature'])
