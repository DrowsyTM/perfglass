"""Physical disk rates and active Windows interface deltas for a shared sample window."""

import ctypes as ct
import time
from contextlib import ExitStack
from ctypes.wintypes import DWORD
from math import isfinite

import pywintypes
import win32pdh as pdh

_MIB = 1 << 20
_DISK = {
    'queue': ('Current Disk Queue Length', 1),
    'avg_queue': ('Avg. Disk Queue Length', 1),
    'read_mib_s': ('Disk Read Bytes/sec', 1 / _MIB),
    'write_mib_s': ('Disk Write Bytes/sec', 1 / _MIB),
    'iops': ('Disk Transfers/sec', 1),
    'ms_per_transfer': ('Avg. Disk sec/Transfer', 1000),
}


def _section(rows: list, errors: dict) -> dict:
    result = {'status': 'partial' if errors else 'ok', 'rows': rows}
    if errors:
        result['errors'] = errors
    if not rows:
        result['status'] = 'unavailable'
        if not errors:
            result['reason'] = 'No active instances'
    return result


class _Disks:
    def __init__(self, stack: ExitStack):
        self.handles = {}
        self.errors = {}
        try:
            self.query = pdh.OpenQuery()
        except pywintypes.error as exc:
            self.errors['query'] = str(exc)
            return
        stack.callback(pdh.CloseQuery, self.query)
        for key, (counter, _) in _DISK.items():
            try:
                self.handles[key] = pdh.AddEnglishCounter(self.query, fr'\PhysicalDisk(*)\{counter}')
            except pywintypes.error as exc:
                self.errors[key] = str(exc)

    def _column(self, key, errors):
        try:
            return pdh.GetFormattedCounterArray(self.handles[key], pdh.PDH_FMT_DOUBLE | pdh.PDH_FMT_NOCAP100)
        except pywintypes.error as exc:
            errors[key] = str(exc)
            return {}

    def prime(self) -> None:
        self.error = None
        self.queue = None
        self.queue_errors = {}
        if not self.handles:
            return
        try:
            pdh.CollectQueryData(self.query)
        except pywintypes.error as exc:
            self.error = str(exc)
            return
        # This gauge is available on the first collection, before rates are valid.
        if 'queue' in self.handles:
            self.queue = self._column('queue', self.queue_errors) or None

    def read(self) -> dict:
        if not self.handles:
            return _section([], self.errors)
        previous, error = self.queue, self.error
        self.prime()
        if self.error or error:
            return _section([], {'query': self.error or error})
        errors = self.errors | self.queue_errors
        rows = {}
        if previous is not None and self.queue is not None and previous.keys() != self.queue.keys():
            errors['instances'] = 'Disk instances changed during the interval'
        for key in self.handles:
            values = self.queue if key == 'queue' else self._column(key, errors)
            if not values:
                errors.setdefault(key, 'No counter values')
                continue
            scale = _DISK[key][1]
            for name, value in values.items():
                # PhysicalDisk instances begin with the disk number, unlike _Total.
                if not name or not name[0].isdigit():
                    continue
                if previous is not None and name not in previous:
                    errors['instances'] = 'New disk lacks a baseline'
                    continue
                if name not in rows:
                    rows[name] = {'name': name}
                if not isfinite(value) or value < 0:
                    errors[key] = 'Invalid disk counter value'
                    continue
                rows[name][key] = round(value * scale, 4)
        for row in rows.values():
            for key in _DISK:
                if key not in row:
                    errors.setdefault(key, 'Missing disk counter value')
                    row[key] = None
            # PDH reports zero both for no completed transfers and for a zero timer delta.
            if not row['iops']:
                row['ms_per_transfer'] = None
        return _section(list(rows.values()), errors)


# netioapi.h: MIB_IF_ROW2. Only the alias, flags, speeds and counters leave IP Helper.
class _IfRow(ct.Structure):
    _fields_ = [('luid', ct.c_uint64), ('index', DWORD), ('guid', ct.c_byte * 16),
                ('alias', ct.c_wchar * 257), ('description', ct.c_wchar * 257),
                ('address_length', DWORD), ('addresses', ct.c_byte * 64)] + [
        (name, DWORD) for name in ('mtu', 'type', 'tunnel', 'media', 'physical', 'access', 'direction')
    ] + [('flags', ct.c_ubyte), ('oper', DWORD), ('admin', DWORD), ('state', DWORD),
         ('network_guid', ct.c_byte * 16), ('connection', DWORD)] + [
        (name, ct.c_uint64) for name in (
            'tx_speed', 'rx_speed', 'received', 'in_ucast', 'in_non_ucast', 'in_discards', 'in_errors',
            'in_unknown', 'in_ucast_bytes', 'in_multicast', 'in_broadcast', 'sent', 'out_ucast',
            'out_non_ucast', 'out_discards', 'out_errors', 'out_ucast_bytes', 'out_multicast',
            'out_broadcast', 'out_queue',
        )
    ]


class _IfTable(ct.Structure):
    _fields_ = [('count', DWORD), ('rows', _IfRow * 1)]


_ip = ct.WinDLL('iphlpapi.dll', winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
_ip.GetIfTable2Ex.argtypes = (ct.c_int, ct.POINTER(ct.POINTER(_IfTable)))
_ip.GetIfEntry2.argtypes = (ct.POINTER(_IfRow),)
_ip.FreeMibTable.argtypes = (ct.c_void_p,)
_ip.FreeMibTable.restype = None
_HARDWARE, _FILTER = 1, 2
_UP, _LOOPBACK = 1, 24


def _interfaces(details: bool) -> dict:
    # MibIfTableNormalWithoutStatistics avoids querying every NDIS filter in the stack.
    table = ct.POINTER(_IfTable)()
    code = _ip.GetIfTable2Ex(2, ct.byref(table))
    if code:
        raise ct.WinError(code)
    result = {}
    try:
        data = table.contents
        for entry in (_IfRow * data.count).from_address(ct.addressof(data.rows)):
            if entry.oper != _UP or entry.flags & _FILTER or entry.type == _LOOPBACK:
                continue
            hardware = bool(entry.flags & _HARDWARE)
            if not hardware and not details:
                continue
            row = _IfRow(luid=entry.luid)
            code = _ip.GetIfEntry2(ct.byref(row))
            # Keep a failed endpoint in the set: even two consecutive misses must
            # not turn a partial hardware sum into an apparently complete one.
            result[entry.luid, hardware] = row if not code and row.oper == _UP else None
    finally:
        _ip.FreeMibTable(table)
    return result


def _speed(bps: int) -> float | None:
    return round(bps / 1_000_000, 3) if 0 < bps < 2**64 - 1 else None


def _network(before, after, elapsed, error, details):
    sent = received = count = 0
    errors = {}
    rows = []
    network = None
    reason = error
    if not reason and elapsed <= 0:
        reason = 'Invalid network sample interval'
    if reason:
        errors['query'] = reason
    else:
        scale = 1 / (_MIB * elapsed)
        for key, current in after.items():
            _, hardware = key
            previous = before.get(key)
            if (current is None or previous is None or current.sent < previous.sent
                    or current.received < previous.received):
                errors['instances'] = 'New, unavailable or reset interface counters'
                if hardware:
                    reason = 'Hardware interface changed, reset or unavailable'
                continue
            tx, rx = current.sent - previous.sent, current.received - previous.received
            if hardware:
                count += 1
                sent += tx
                received += rx
            if not details:
                continue
            row = {'name': current.alias, 'hardware': hardware,
                   'sent_mib_s': round(tx * scale, 6), 'received_mib_s': round(rx * scale, 6),
                   'send_link_mbps': _speed(current.tx_speed), 'receive_link_mbps': _speed(current.rx_speed)}
            for field, counter in (('errors_in_delta', 'in_errors'), ('errors_out_delta', 'out_errors'),
                                   ('drops_in_delta', 'in_discards'), ('drops_out_delta', 'out_discards')):
                delta = getattr(current, counter) - getattr(previous, counter)
                row[field] = delta if delta >= 0 else None
                if delta < 0:
                    errors[field] = 'Interface counter reset'
            rows.append(row)
        for key in before:
            if key not in after:
                errors['removed'] = 'Interface disappeared or went down'
                if key[1]:
                    reason = 'Hardware interface disappeared or went down'
        if not reason and count:
            network = {'sent_mib_s': round(sent * scale, 6), 'received_mib_s': round(received * scale, 6)}
    if network is None:
        network = {'status': 'unavailable', 'reason': reason or 'No active hardware interfaces'}
    result = {'network': network}
    if details:
        result['interfaces'] = _section(rows, errors)
        result['interfaces']['warning'] = ('Virtual interfaces can repeat traffic. Network totals use only '
                                           'active Windows hardware interfaces, excluding filters and loopback.')
    return result


class Devices:
    """Prime once, then sample alongside the hardware clock. Never sleep here."""

    def __init__(self, stack: ExitStack, *, details: bool = True):
        self.disks = _Disks(stack) if details else None

    def _sample(self) -> None:
        self.error = None
        try:
            self.interfaces = _interfaces(self.disks is not None)
        except OSError as exc:
            self.interfaces = {}
            self.error = str(exc)
        self.timestamp = time.perf_counter()

    def prime(self) -> None:
        self._sample()
        if self.disks is not None:
            self.disks.prime()

    def read(self) -> dict:
        before, start, error = self.interfaces, self.timestamp, self.error
        self._sample()
        result = _network(before, self.interfaces, self.timestamp - start, self.error or error, self.disks is not None)
        if self.disks is not None:
            result['disks'] = self.disks.read()
        return result


def device_highlights(data: dict) -> dict:
    """Keep one active row per source, without manufacturing an idle winner."""
    disk = interface = None
    iops = throughput = 0
    for row in data.get('disks', {}).get('rows', ()):
        if (row['iops'] or 0) > iops:
            disk, iops = row, row['iops']
    for row in data.get('interfaces', {}).get('rows', ()):
        rate = row['sent_mib_s'] + row['received_mib_s']
        if rate > throughput:
            interface, throughput = row, rate
    return {'disk': disk, 'interface': interface}
