"""Read CPU channels from MSI Afterburner's monitoring-only MAHM publisher."""

import struct

from ._publisher import FLT_MAX, read_publisher, unavailable


# MAHMSharedMemory.h v2: the poll time is signed 32-bit even on x64.
_HEADER = struct.Struct('<5Ii2I')
_SIGNATURE = 0x4D41484D  # MSVC 'MAHM' (little-endian bytes MHAM)
# dwSrcId identifies the channel type, not CPU topology or package scope.
_SOURCES = {
    0x80: ('cpu_temperature', ('°C', '°F'), -FLT_MAX, FLT_MAX),
    0x90: ('cpu_usage', ('%',), 0, 100),
    0xA0: ('cpu_clock', ('MHz',), 0, FLT_MAX),
    0x100: ('cpu_power', ('W',), 0, FLT_MAX),
}


def _extent(header: tuple) -> int:
    _, _, offset, count, stride, _, gpus, gpu_stride = header
    return max(_HEADER.size, offset + count * stride + gpus * gpu_stride)


def _decode(data: bytes | bytearray, now: float) -> dict:
    if len(data) < _HEADER.size:
        return unavailable('Truncated MAHM header')
    header = _HEADER.unpack_from(data)
    sig, version, offset, count, stride, poll, gpus, gpu_stride = header
    if sig == 0xDEAD:
        return unavailable('Afterburner stopped publishing', poll_unix_s=poll)
    if sig != _SIGNATURE or version >> 16 != 2:
        return unavailable('Unrecognized MAHM header')
    if (offset < _HEADER.size or stride < 1324 or (gpus and gpu_stride < 1304)
            or _extent(header) > len(data)):
        return unavailable('Invalid MAHM section bounds or strides', poll_unix_s=poll)
    # Whole-second timestamps; allow three 1 s polls plus timestamp rounding.
    if poll <= 0 or poll > now or now - poll > 4:
        return {'status': 'stale', 'reason': 'Old or invalid Afterburner poll time',
                'poll_unix_s': poll, 'readings': []}

    readings = []
    for pos in range(offset, offset + count * stride, stride):
        # Five MAX_PATH strings, then data, graph limits, flags, GPU and ID.
        value, source = struct.unpack_from('<f16xI', data, pos + 1300)
        if source not in _SOURCES:
            continue
        metric, units, low, high = _SOURCES[source]
        if not low <= value <= high or abs(value) == FLT_MAX:
            continue
        label = data[pos:pos + 260].partition(b'\0')[0].decode('cp1252', 'replace').strip()
        unit = data[pos + 260:pos + 520].partition(b'\0')[0].decode('cp1252', 'replace').strip()
        if label and unit in units:
            readings.append({'label': label, 'metric': metric, 'value': value, 'unit': unit})

    if not readings:
        return unavailable('No usable Afterburner CPU readings', poll_unix_s=poll)
    return {'status': 'ok', 'poll_unix_s': poll, 'readings': readings}


def read_afterburner() -> dict:
    return read_publisher('MAHMSharedMemory', _HEADER, _extent, _decode)
