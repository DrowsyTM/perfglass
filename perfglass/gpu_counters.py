"""Windows GPU engine activity and memory use via one wildcard PDH query."""

import ctypes as ct
import re
from contextlib import ExitStack
from ctypes.wintypes import DWORD, FILETIME, HANDLE, LPCWSTR
from functools import lru_cache

_MORE_DATA = 0x800007D2
_INVALID_ARGUMENT = 0xC0000BBD
_MAX_BYTES = 32 << 20
_PATHS = {
    "engine": r"\GPU Engine(*)\Utilization Percentage",
    "process_dedicated": r"\GPU Process Memory(*)\Dedicated Usage",
    "process_shared": r"\GPU Process Memory(*)\Shared Usage",
    "adapter_dedicated": r"\GPU Adapter Memory(*)\Dedicated Usage",
    "adapter_shared": r"\GPU Adapter Memory(*)\Shared Usage",
}


class _Raw(ct.Structure):
    _fields_ = [("status", DWORD), ("timestamp", FILETIME), ("first", ct.c_longlong),
                ("second", ct.c_longlong), ("multi_count", DWORD)]


class _Item(ct.Structure):
    _fields_ = [("name", LPCWSTR), ("raw", _Raw)]


def _check(code: int, operation: str) -> None:
    if code:
        raise OSError(f"{operation} failed (PDH 0x{code & 0xffffffff:08X})")


class _Pdh:
    def __init__(self, stack: ExitStack):
        pdh = self._pdh = ct.WinDLL("pdh.dll", winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
        pdh.PdhOpenQueryW.argtypes = (LPCWSTR, ct.c_size_t, ct.POINTER(HANDLE))
        pdh.PdhAddEnglishCounterW.argtypes = (HANDLE, LPCWSTR, ct.c_size_t, ct.POINTER(HANDLE))
        pdh.PdhCloseQuery.argtypes = pdh.PdhCollectQueryData.argtypes = (HANDLE,)
        pdh.PdhGetRawCounterArrayW.argtypes = (HANDLE, ct.POINTER(DWORD), ct.POINTER(DWORD), ct.c_void_p)
        self._query = HANDLE()
        _check(pdh.PdhOpenQueryW(None, 0, ct.byref(self._query)), "PdhOpenQuery")
        stack.callback(pdh.PdhCloseQuery, self._query)
        self._handles = {}
        self._errors = {}
        self._buffer = None
        for field, path in _PATHS.items():
            handle = HANDLE()
            code = pdh.PdhAddEnglishCounterW(self._query, path, 0, ct.byref(handle))
            if code:
                self._errors[field] = f"{path} unavailable (PDH 0x{code & 0xffffffff:08X})"
            else:
                self._handles[field] = handle

    def collect(self) -> None:
        if self._handles:
            _check(self._pdh.PdhCollectQueryData(self._query), "PdhCollectQueryData")

    def items(self, field: str):
        """The returned array borrows the buffer until the next counter read."""
        if field in self._errors:
            raise OSError(self._errors[field])
        get = self._pdh.PdhGetRawCounterArrayW
        handle = self._handles[field]
        count = DWORD()
        code = 0
        while True:
            if self._buffer is None or code:
                # Only a zero-sized probe gives a reliable required size. Some
                # Windows versions signal a short buffer with INVALID_ARGUMENT.
                size = DWORD()
                probe = get(handle, ct.byref(size), ct.byref(count), None)
                if probe & 0xffffffff != _MORE_DATA:
                    _check(probe, "PdhGetRawCounterArray")
                if code == _INVALID_ARGUMENT and self._buffer is not None and size.value <= len(self._buffer):
                    _check(code, "PdhGetRawCounterArray")
                if not ct.sizeof(_Item) <= size.value <= _MAX_BYTES:
                    raise OSError("Invalid PDH GPU counter array size")
                if self._buffer is None or size.value > len(self._buffer):
                    self._buffer = ct.create_string_buffer(size.value)
            size = DWORD(len(self._buffer))
            status = get(handle, ct.byref(size), ct.byref(count), self._buffer) & 0xffffffff
            if not code and status in (_MORE_DATA, _INVALID_ARGUMENT):
                code = status
                continue
            _check(status, "PdhGetRawCounterArray")
            if not count.value * ct.sizeof(_Item) <= size.value <= len(self._buffer):
                raise OSError("Truncated PDH GPU counter array")
            return (_Item * count.value).from_buffer(self._buffer)


_ADAPTER = r"luid_0x[0-9a-f]{8}_0x[0-9a-f]{8}_phys_[0-9]+"
_ENGINE = re.compile(rf"pid_([0-9]+)_({_ADAPTER})_(eng_[0-9]+)_engtype_(.+)", re.I)
_MEMORY = re.compile(rf"(?:pid_([0-9]+)_)?({_ADAPTER})", re.I)


@lru_cache(maxsize=4096)
def _engine_key(name: str):
    # One name per PID per engine; most survive for many intervals.
    match = _ENGINE.fullmatch(name)
    if match:
        pid, adapter, engine, kind = match.groups()
        return int(pid), adapter.lower(), engine.lower(), kind
    return None


def _peak(row, pct, engine, kind, adapter=None):
    if pct > row.get("gpu_engine_pct", -1):
        row["gpu_engine_pct"] = pct
        label = f"{engine}_engtype_{kind}"
        row["gpu_engine"] = f"{adapter}_{label}" if adapter else label


def _activity(before, after, adapters, by_pid, errors):
    totals = {}
    invalid = new = 0
    incomplete_pids = set()
    incomplete_adapters = set()
    for key, value in after.items():
        pid, adapter, engine, kind = key
        if key not in before:
            new += 1
            incomplete_pids.add(pid)
            incomplete_adapters.add(adapter)
            continue
        previous = before.pop(key)
        if previous is None or value is None:
            invalid += 1
            incomplete_pids.add(pid)
            incomplete_adapters.add(adapter)
            continue
        # PERF_100NSEC_TIMER: both the running time and clock are in 100 ns units.
        busy = value[0] - previous[0]
        elapsed = value[1] - previous[1]
        # A negative timer resetting to zero looks like a large positive
        # delta. Don't turn a sign discontinuity into apparent saturation.
        if busy < 0 or elapsed <= 0 or previous[0] < 0 <= value[0]:
            invalid += 1
            incomplete_pids.add(pid)
            incomplete_adapters.add(adapter)
            continue
        pct = min(100.0, busy * 100 / elapsed)
        if pid not in by_pid:
            by_pid[pid] = {}
        _peak(by_pid[pid], pct, engine, kind, adapter)
        # Type is a label, not an engine ID. Multiple copy engines can run at once.
        identity = adapter, engine
        total = totals.get(identity)
        totals[identity] = (total[0] + pct if total else pct, kind)

    for pid, adapter, _, _ in before:
        incomplete_pids.add(pid)
        incomplete_adapters.add(adapter)
    for (adapter, engine), (pct, kind) in totals.items():
        if adapter not in adapters:
            adapters[adapter] = {"adapter": adapter}
        _peak(adapters[adapter], min(100.0, pct), engine, kind)
    # Positive work on stable counters is still useful during churn, but it
    # is not the peak over the complete set. Never turn partial silence into idle.
    for rows, incomplete in ((by_pid, incomplete_pids), (adapters, incomplete_adapters)):
        for owner in incomplete:
            if row := rows.get(owner):
                observed = row.pop('gpu_engine_pct')
                if observed > 0:
                    row['gpu_engine_observed_pct'] = round(observed, 4)
                else:
                    del rows[owner]
    if invalid:
        errors.setdefault("engine", f"{invalid} invalid engine deltas")
    return {"new": new, "disappeared": len(before)} if new or before else None


class GpuCounters:
    """Prime now; read once per interval. Process memory is summed across adapters."""

    def __init__(self, stack: ExitStack):
        self._last = {}
        self._pdh = None
        self._initial_errors = {}
        try:
            self._pdh = _Pdh(stack)
            self._pdh.collect()
            self._last = self._engines(self._initial_errors)
        except OSError as exc:
            self._initial_errors["query"] = str(exc)

    def _items(self, field, errors):
        assert self._pdh is not None
        try:
            items = self._pdh.items(field)
        except OSError as exc:
            errors[field] = str(exc)
            return ()
        if not items:
            errors[field] = "No instances"
        return items

    def _engines(self, errors):
        values = {}
        for item in self._items("engine", errors):
            key = _engine_key(item.name or "")
            if key is None:
                errors["engine"] = "Unrecognized engine instance"
                continue
            raw = item.raw
            # Valid/new timers can have a negative signed baseline; only the
            # delta represents running time. Memory gauges below are absolute.
            if key in values or raw.status not in (0, 1) or raw.second <= 0:
                values[key] = None
            else:
                values[key] = raw.first, raw.second
        return values

    def _memory(self, scope, rows, errors):
        # Adapter gauges come directly from GPU Adapter Memory. Process counters
        # can include shared allocations, so summing PIDs would double count.
        process = scope == "process"
        instances = {}
        for kind in ("dedicated", "shared"):
            field = f"{scope}_{kind}"
            for item in self._items(field, errors):
                match = _MEMORY.fullmatch(item.name or "")
                if not match or bool(match[1]) != process:
                    errors[field] = "Unrecognized memory instance"
                    continue
                adapter = match[2].lower()
                owner = int(match[1]) if process else adapter
                gauges = instances.setdefault((owner, adapter), {})
                raw = item.raw
                if kind in gauges or raw.status not in (0, 1) or raw.first < 0:
                    gauges[kind] = None
                else:
                    gauges[kind] = raw.first

        # Don't publish a partial sum if either gauge exposed an additional
        # PID/adapter pair for which this gauge is missing or invalid.
        for kind in ("dedicated", "shared"):
            totals = {}
            for (owner, _), gauges in instances.items():
                value = gauges.get(kind)
                subtotal = totals.get(owner, 0)
                if value is None:
                    errors.setdefault(f"{scope}_{kind}", "Missing or invalid memory instance")
                    totals[owner] = None
                elif subtotal is not None:
                    totals[owner] = subtotal + value
            for owner, value in totals.items():
                if value is not None:
                    if owner not in rows:
                        rows[owner] = {} if process else {"adapter": owner}
                    rows[owner][f"gpu_{kind}_mib"] = round(value / (1 << 20), 3)

    def read(self) -> tuple[dict, dict[int, dict]]:
        errors = self._initial_errors
        if self._pdh is None:
            return {"status": "unavailable", "errors": errors, "adapters": []}, {}
        self._initial_errors = {}
        try:
            self._pdh.collect()
        except OSError as exc:
            self._last.clear()
            return {"status": "unavailable", "errors": {"query": str(exc)}, "adapters": []}, {}

        adapters = {}
        by_pid = {}
        current = self._engines(errors)
        churn = _activity(self._last, current, adapters, by_pid, errors)
        self._last = current
        for rows in (by_pid, adapters):
            for row in rows.values():
                if "gpu_engine_pct" in row:
                    row["gpu_engine_pct"] = round(row["gpu_engine_pct"], 4)
        self._memory("process", by_pid, errors)
        self._memory("adapter", adapters, errors)
        status = "partial" if errors or churn else "ok"
        info = {"status": status if adapters or by_pid else "unavailable", "adapters": list(adapters.values())}
        if churn:
            info["engine_churn"] = churn
        if errors:
            info["errors"] = errors
        return info, by_pid
