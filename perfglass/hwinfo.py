"""Read CPU sensors from an already running HWiNFO SM2 publisher."""

import re
import struct
import sys

from ._publisher import FLT_MAX, read_publisher, unavailable


# Packed hwisenssm2.h: signature, version, revision, poll time, then two
# (offset, stride, count) triples. Version 2 adds the poll interval in ms.
_HEADER = struct.Struct('<4sIIq6I')
_ANSI = 'mbcs' if sys.platform == 'win32' else 'cp1252'
_TEMP, _POWER, _CLOCK = 1, 5, 6
_CORE = r'(?:[PE]-)?Core \d+'
_CLOCK_LABEL = re.compile(_CORE + r'(?: T\d+)? (Effective )?Clock(?: \(perf #[\d/]+\))?', re.I)


def _extent(header: tuple) -> int:
    so, ss, ns, ro, rs, nr = header[4:]
    return max(48, so + ss * ns, ro + rs * nr)


def _text(field: bytes | bytearray, encoding: str = _ANSI) -> str:
    return field.partition(b'\0')[0].decode(encoding, errors='replace').strip()


def _decode(data: bytes | bytearray, now: float) -> dict:
    if len(data) < _HEADER.size:
        return unavailable('Truncated SM2 header')
    sig, version, _, poll, so, ss, ns, ro, rs, nr = _HEADER.unpack_from(data)
    if sig in (b'DAED', b'DEAD'):
        return unavailable('HWiNFO stopped publishing', poll_unix_s=poll)
    if sig != b'HWiS' or not version:
        return unavailable('Unrecognized SM2 header')
    header_size = 48 if version >= 2 else 44
    if (ss < 264 or rs < 316 or so < header_size or so + ss * ns > ro
            or ro + rs * nr > len(data)):
        return unavailable('Invalid SM2 section bounds or strides', poll_unix_s=poll)

    result = {'poll_unix_s': poll, 'readings': []}
    period_ms = struct.unpack_from('<I', data, 44)[0] if version >= 2 else 0
    if period_ms:
        result['poll_interval_ms'] = period_ms
    # The poll clock has whole-second precision. Allow three slow poll cycles.
    if poll <= 0 or poll > now or now - poll > max(10, 3 * period_ms / 1000):
        return {**result, 'status': 'stale', 'reason': 'Old or invalid HWiNFO poll time'}

    # Match original names, not aliases: users can rename both groups and rows.
    cpus = {}
    for i in range(ns):
        pos = so + i * ss
        original = _text(data[pos + 8:pos + 136])
        if not original.startswith(('CPU [', 'CPU:', 'CPU #')) and original != 'CPU':
            continue
        utf = _text(data[pos + 264:pos + 392], 'utf-8') if ss >= 392 else ''
        cpus[i] = utf or _text(data[pos + 136:pos + 264]) or original

    missing = {'core_temperature', 'package_temperature', 'package_power',
               'core_clock', 'effective_clock'}
    for pos in range(ro, ro + rs * nr, rs):
        kind, index, reading_id = struct.unpack_from('<III', data, pos)
        if index not in cpus or kind not in (_TEMP, _POWER, _CLOCK):
            continue
        original = _text(data[pos + 12:pos + 140])
        if kind == _POWER and original not in ('CPU Package Power', 'Package Power'):
            continue
        if not original or 'distance to' in original.lower():
            continue
        value = struct.unpack_from('<d', data, pos + 284)[0]
        if not -FLT_MAX < value < FLT_MAX:
            continue
        label = unit = ''
        if rs >= 460:
            label = _text(data[pos + 316:pos + 444], 'utf-8')
            unit = _text(data[pos + 444:pos + 460], 'utf-8')
        label = label or _text(data[pos + 140:pos + 268]) or original
        unit = unit or _text(data[pos + 268:pos + 284], 'cp1252')
        if not unit:
            continue
        if kind == _CLOCK:
            match = _CLOCK_LABEL.fullmatch(original)
            if not match or unit != 'MHz' or value < 0:
                continue
            metric = 'effective_clock' if match[1] else 'core_clock'
        elif kind == _POWER:
            if unit != 'W' or value < 0:
                continue
            metric = 'package_power'
        elif original in ('CPU Package', 'CPU Package Temperature', 'Package'):
            metric = 'package_temperature'
        elif original in ('CPU (Tctl/Tdie)', 'CPU Die (average)', 'CPU (Tdie)'):
            metric = 'die_temperature'
        elif re.fullmatch(_CORE, original, re.I):
            metric = 'core_temperature'
        else:
            metric = 'temperature'
        missing.discard(metric)
        result['readings'].append({'device': cpus[index], 'label': label, 'unit': unit,
                                   'value': value, 'metric': metric, 'reading_id': reading_id,
                                   'sensor_index': index, 'original_label': original})

    if not result['readings']:
        return unavailable('No usable CPU temperature, package power or clock readings', **result)
    return {**result, 'status': 'ok', 'unavailable': sorted(missing)}


def read_hwinfo() -> dict:
    return read_publisher(r'Global\HWiNFO_SENS_SM2', _HEADER, _extent, _decode,
                          mutex_name=r'Global\HWiNFO_SM2_MUTEX')
