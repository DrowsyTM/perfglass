import struct
import unittest

from perfglass.afterburner import _decode


NOW = 1_800_000_000


def snapshot(*, poll=NOW, extra=()):
    # Extended header and entry strides; the localized labels are not identifiers.
    rows = [
        (0x20, b'Core clock', b'MHz', 2000),
        (0x80, b'CPU temperature', b'\xb0C', 45),
        (0x90, b'CPU16 usage', b'%', 0),
        (0xA0, b'CPU16 clock', b'MHz', 3600),
        (0x100, b'CPU power', b'W', 45.25),
        *extra,
    ]
    data = bytearray(40 + 1328 * len(rows) + 1304)
    struct.pack_into('<4s4Ii2I', data, 0, b'MHAM', 0x20000, 40, len(rows), 1328, poll, 1, 1304)
    for i, (source, name, unit, value) in enumerate(rows):
        struct.pack_into('<260s260s260s520xf16xI', data, 40 + i * 1328,
                         name, unit, b'Alias', value, source)
    return data


class AfterburnerTests(unittest.TestCase):
    def test_cpu_channels_keep_publisher_labels_not_package_or_topology_claims(self):
        result = _decode(snapshot(), NOW)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['poll_unix_s'], NOW)
        self.assertEqual([(r['label'], r['metric'], r['value'], r['unit'])
                          for r in result['readings']], [
            ('CPU temperature', 'cpu_temperature', 45, '°C'),
            ('CPU16 usage', 'cpu_usage', 0, '%'),
            ('CPU16 clock', 'cpu_clock', 3600, 'MHz'),
            ('CPU power', 'cpu_power', 45.25, 'W'),
        ])

    def test_no_last_values_if_stopped_or_poll_not_current(self):
        for poll in (-1, 0, NOW - 8, NOW + 1):
            with self.subTest(poll=poll):
                result = _decode(snapshot(poll=poll), NOW)
                self.assertEqual(result['status'], 'stale')
                self.assertEqual(result['poll_unix_s'], poll)
                self.assertEqual(result['readings'], [])

    def test_invalid_layout_does_not_return_partial_readings(self):
        data = snapshot()
        for bad in (data[:31], data[:-1]):
            self.assertEqual(_decode(bad, NOW)['status'], 'unavailable')
        for field, value in ((0, 0xDEAD), (0, 0), (4, 0x10000), (8, 24), (12, 0xffffffff),
                             (16, 1320), (24, 0xffffffff), (28, 1300)):
            with self.subTest(field=field, value=value):
                bad = data.copy()
                struct.pack_into('<I', bad, field, value)
                result = _decode(bad, NOW)
                self.assertEqual(result['status'], 'unavailable')
                self.assertEqual(result['readings'], [])

    def test_invalid_rows_never_hide_live_channels(self):
        data = snapshot(extra=[
            (0x80, b'CPU2 temperature', b'\xb0C', float('nan')),
            (0x80, b'CPU3 temperature', b'\xb0C', float('inf')),
            (0xA0, b'CPU4 clock', b'MHz', float.fromhex('0x1.fffffep127')),
            (0xA0, b'CPU5 clock', b'MHz', -100),
            (0x90, b'CPU6 usage', b'%', 101),
            (0x100, b'CPU power', b'%', 64),
            (0x100, b'', b'W', 33),
            (0xF1, b'CPU power', b'W', 22),
        ])
        self.assertEqual([r['value'] for r in _decode(data, NOW)['readings']],
                         [45, 0, 3600, 45.25])
