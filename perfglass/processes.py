"""Read-only process snapshots for 64-bit Windows, without process handles."""

import ctypes as ct
from codecs import utf_16_le_decode
from heapq import heappush, heappushpop
from ntpath import basename
from struct import Struct
from threading import Lock
from time import perf_counter


_query = ct.WinDLL('ntdll.dll').NtQuerySystemInformation
_query.argtypes = (ct.c_uint32, ct.c_void_p, ct.c_uint32, ct.POINTER(ct.c_uint32))
_query.restype = ct.c_uint32  # NTSTATUS as unsigned for hex diagnostics
_processor_count = ct.WinDLL('kernel32.dll', use_last_error=True).GetActiveProcessorCount
_processor_count.argtypes = (ct.c_uint16,)
_processor_count.restype = ct.c_uint32

_SYSTEM_PROCESS_INFORMATION = 5
_ALL_PROCESSOR_GROUPS = 0xFFFF
_MIB = 1 << 20
_MAX_BUFFER = 256 * _MIB

# x64 SYSTEM_PROCESS_INFORMATION. Skip unused fields, including padding. Keep
# ImageName.Buffer an integer: never follow a pointer supplied in a snapshot.
_HEADER = Struct(
    '<II24x'       # NextEntryOffset, NumberOfThreads
    'qqqHH4xQ8x'   # CreateTime, UserTime, KernelTime, UNICODE_STRING
    'QQI44x'       # PID, inherited PID, HandleCount
    'Q48xQ24x'     # WorkingSetSize, PrivatePageCount (both in bytes)
    'qq8x'         # ReadTransferCount, WriteTransferCount
)
# x64 SYSTEM_THREAD_INFORMATION. Skip WaitTime, StartAddress and priorities.
_THREAD = Struct('<qqq16xQQ8xIII4x')
_STATES = (
    'Initialized', 'Ready', 'Running', 'Standby', 'Terminated', 'Waiting', 'Transition',
    'DeferredReady', 'GateWaitObsolete', 'WaitingForProcessInSwap',
)
_WAIT_REASONS = (
    'Executive', 'FreePage', 'PageIn', 'PoolAllocation', 'DelayExecution', 'Suspended',
    'UserRequest', 'WrExecutive', 'WrFreePage', 'WrPageIn', 'WrPoolAllocation',
    'WrDelayExecution', 'WrSuspended', 'WrUserRequest', 'WrEventPair', 'WrQueue',
    'WrLpcReceive', 'WrLpcReply', 'WrVirtualMemory', 'WrPageOut', 'WrRendezvous',
    'WrKeyedEvent', 'WrTerminated', 'WrProcessInSwap', 'WrCpuRateControl', 'WrCalloutStack',
    'WrKernel', 'WrResource', 'WrPushLock', 'WrMutex', 'WrQuantumEnd', 'WrDispatchInt',
    'WrPreempted', 'WrYieldExecution', 'WrFastMutex', 'WrGuardedMutex', 'WrRundown',
    'WrAlertByThreadId', 'WrDeferredPreempt', 'WrPhysicalFault', 'WrIoRing', 'WrMdlCache',
    'WrRcu',
)


def _label(names: tuple[str, ...], code: int) -> str:
    return names[code] if code < len(names) else f'Unknown ({code})'


class Processes:
    """Prime on construction. Each successful read replaces the identity map."""

    identities: dict[int, tuple[str, int]]
    thread_usage: dict | None = None

    def __init__(self, thread_pid: int | None = None):
        if ct.sizeof(ct.c_void_p) != 8:
            raise OSError('Process sampling requires 64-bit Python')
        self.logical_count = _processor_count(_ALL_PROCESSOR_GROUPS)
        if not self.logical_count:
            raise ct.WinError(ct.get_last_error())
        self._lock = Lock()
        self._buffer = ct.create_string_buffer(2 * _MIB)
        self.sampled_at = None
        self._thread_pid = thread_pid
        self._thread_baseline = None
        self._sweep()

    def _capture(self) -> tuple[int, float]:
        while True:
            used = ct.c_uint32()
            size = len(self._buffer)
            start = perf_counter()
            status = _query(_SYSTEM_PROCESS_INFORMATION, self._buffer, size, used)
            midpoint = (start + perf_counter()) / 2
            if status == 0:
                if not _HEADER.size <= used.value <= size:
                    raise OSError('Invalid SystemProcessInformation return length')
                return used.value, midpoint
            if status not in (0xC0000004, 0xC0000023):  # length mismatch / buffer too small
                raise OSError(f'NtQuerySystemInformation(SystemProcessInformation): 0x{status:08X}')
            if size >= _MAX_BUFFER or used.value > _MAX_BUFFER:
                raise OSError('SystemProcessInformation exceeded the process buffer limit')
            capacity = max(size * 2, used.value + used.value // 4)
            self._buffer = ct.create_string_buffer(min(capacity, _MAX_BUFFER))

    def read(self) -> dict[int, dict]:
        with self._lock:
            return self._sweep()

    def _read_threads(self, data: memoryview | bytes, identity: tuple[str, int] | None,
                      elapsed: float) -> None:
        """Rank only positive CPU deltas. State and wait reason describe the second endpoint."""
        pid = self._thread_pid
        assert pid is not None
        total = len(data) // _THREAD.size if identity is not None else None
        usage = {'pid': pid, 'status': 'unavailable', 'valid_threads': 0, 'total_threads': total,
                 'previous_threads': None, 'context_switches_s': None, 'rows': []}
        if identity is None or identity[1] <= 0:
            usage['reason'] = 'PID not present' if identity is None else 'Unknown process creation time'
            self._thread_baseline = None
            self.thread_usage = usage
            return

        previous = None
        if self._thread_baseline is not None and self.identities.get(pid) == identity:
            usage['previous_threads'], previous = self._thread_baseline
        current = {}
        hot = []
        valid = switch_coverage = switches = 0
        for kernel, user, created, owner, tid, count, state, reason in _THREAD.iter_unpack(data):
            if owner != pid or not tid or created <= 0:
                continue
            current[tid] = (created, user, kernel, count)
            if not previous or elapsed <= 0:
                continue
            old = previous.get(tid)
            if old is None or old[0] != created or not (user >= old[1] >= 0 and kernel >= old[2] >= 0):
                continue
            valid += 1
            delta = None
            if count >= old[3]:  # A reset or 32-bit wrap is not a measured zero.
                delta = count - old[3]
                switches += delta
                switch_coverage += 1
            ticks = user - old[1] + kernel - old[2]
            if ticks:
                item = (ticks, -tid, created, delta, state, reason)
                if len(hot) < 10:
                    heappush(hot, item)
                else:
                    heappushpop(hot, item)

        usage['valid_threads'] = valid
        if not total:
            usage['reason'] = 'No threads at sample time'
        elif previous is None:
            usage.update(status='warming_up', reason='New process identity')
        elif elapsed <= 0:
            usage['reason'] = 'No elapsed time'
        elif not valid:
            usage['reason'] = 'No stable threads with valid CPU counters'
        else:
            # A departed thread is just as much a gap as a newly observed one.
            if switch_coverage == total == usage['previous_threads']:
                usage.update(status='ok', context_switches_s=round(switches / elapsed, 3))
            else:
                usage['status'] = 'partial'
            if not hot:
                usage['reason'] = 'No CPU ticks observed on measured threads'
            cpu_ticks = elapsed * 10_000_000
            hot.sort(reverse=True)
            for ticks, neg_tid, created, delta, state, reason in hot:
                usage['rows'].append({
                    'tid': -neg_tid, 'created': str(created),
                    'cpu_pct_one_logical': round(min(100.0, ticks * 100 / cpu_ticks), 3),
                    'context_switches_s': round(delta / elapsed, 3) if delta is not None else None,
                    'state': _label(_STATES, state),
                    'wait_reason': _label(_WAIT_REASONS, reason) if state == 5 else None,
                })
        self._thread_baseline = total, current
        self.thread_usage = usage

    def _sweep(self) -> dict[int, dict]:
        used, timestamp = self._capture()
        data = memoryview(self._buffer)
        base = ct.addressof(self._buffer)
        elapsed = timestamp - self.sampled_at if self.sampled_at is not None else 0
        cpu_ticks = elapsed * 10_000_000 * self.logical_count
        io_bytes = elapsed * _MIB
        thread_pid = self._thread_pid
        thread_data = b''
        identities = {}
        counters = {}
        rows = {}
        offset = 0
        while True:
            (step, threads, created, user, kernel, length, capacity, pointer,
             pid, parent, handles, rss, private, read, write) = _HEADER.unpack_from(data, offset)
            end = offset + step if step else used
            thread_end = offset + _HEADER.size + threads * _THREAD.size
            if thread_end > end or (step and (step % 8 or end + _HEADER.size > used)):
                raise OSError('Invalid SystemProcessInformation record bounds')
            if pid:  # PID 0 accounts for idle time, not work.
                if length:
                    pos = pointer - base
                    if (length % 2 or length > capacity or pos % 2 or
                            pos < thread_end or pos + length > end):
                        raise OSError('Invalid SystemProcessInformation image name bounds')
                    name = utf_16_le_decode(data[pos:pos + length], 'replace', True)[0]
                    if '\\' in name or '/' in name or ':' in name:
                        name = basename(name)
                else:
                    name = 'System' if pid == 4 else ''
                identity = (name, created)
                identities[pid] = identity
                counters[pid] = (user, kernel, read, write)
                if pid == thread_pid:
                    thread_data = data[offset + _HEADER.size:thread_end]
                if self.sampled_at is not None:
                    cpu = read_rate = write_rate = None
                    if elapsed > 0 and created > 0 and self.identities.get(pid) == identity:
                        u, k, r, w = self._counters[pid]
                        if user >= u >= 0 and kernel >= k >= 0:
                            cpu = min(100.0, (user - u + kernel - k) * 100 / cpu_ticks)
                        if read >= r >= 0:
                            read_rate = (read - r) / io_bytes
                        if write >= w >= 0:
                            write_rate = (write - w) / io_bytes
                    rows[pid] = {
                        'pid': pid, 'name': name, 'created': str(created), 'parent_pid': parent,
                        'cpu_pct': cpu, 'rss_mib': rss / _MIB, 'private_mib': private / _MIB,
                        'read_mib_s': read_rate, 'write_mib_s': write_rate,
                        'threads': threads, 'handles': handles,
                    }
            if not step:
                break
            offset = end

        # Failed or incomplete sweeps must never replace the last good baseline.
        if thread_pid is not None:
            self._read_threads(thread_data, identities.get(thread_pid), elapsed)
        self.identities = identities
        self._counters = counters
        self.sampled_at = timestamp
        self.window_ms = round(elapsed * 1000, 2)
        return rows
