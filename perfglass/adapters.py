"""DXGI logical adapters, keyed by the LUID used in Windows GPU counters."""

import ctypes as ct
from functools import cache
from itertools import count
from uuid import UUID

_IID_FACTORY1 = UUID('770aae78-f26f-4dba-a829-253c83d1b387').bytes_le
_DXGI_ERROR_NOT_FOUND = 0x887A0002
_DXGI_ADAPTER_FLAG_SOFTWARE = 2
_MIB = 1 << 20


class _Desc1(ct.Structure):
    # DXGI_ADAPTER_DESC1. Treat both DWORDs of AdapterLuid as raw bits: even
    # a negative HighPart is printed as eight hexadecimal digits by PDH.
    _fields_ = [('description', ct.c_wchar * 128), ('vendor', ct.c_uint),
                ('device', ct.c_uint), ('subsystem', ct.c_uint), ('revision', ct.c_uint),
                ('video', ct.c_size_t), ('system', ct.c_size_t), ('shared', ct.c_size_t),
                ('low', ct.c_uint32), ('high', ct.c_uint32), ('flags', ct.c_uint)]


@cache
def _factory_api():
    # Cache the binding, never the factory: each factory snapshots the topology.
    dxgi = ct.WinDLL('dxgi.dll', winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
    create = dxgi.CreateDXGIFactory1
    create.argtypes = (ct.c_void_p, ct.POINTER(ct.c_void_p))
    create.restype = ct.c_uint32
    return create


def _descriptions(errors: list[str]):
    create = _factory_api()
    # ctypes COM prototypes take the vtable slot and supply the implicit this.
    release = ct.WINFUNCTYPE(ct.c_ulong)(2, 'Release')
    enum = ct.WINFUNCTYPE(ct.c_uint32, ct.c_uint, ct.POINTER(ct.c_void_p))(12, 'EnumAdapters1')
    describe = ct.WINFUNCTYPE(ct.c_uint32, ct.POINTER(_Desc1))(10, 'GetDesc1')
    factory = ct.c_void_p()
    if code := create(_IID_FACTORY1, ct.byref(factory)):
        raise OSError(f'CreateDXGIFactory1 failed (0x{code:08X})')
    try:
        for index in count():
            adapter = ct.c_void_p()
            code = enum(factory, index, ct.byref(adapter))
            if code == _DXGI_ERROR_NOT_FOUND:
                break
            if code:
                raise OSError(f'EnumAdapters1 failed (0x{code:08X})')
            try:
                desc = _Desc1()
                code = describe(adapter, ct.byref(desc))
            finally:
                release(adapter)
            if code:
                errors.append(f'GetDesc1 failed (0x{code:08X})')
            else:
                yield desc
    finally:
        release(factory)


def adapter_catalog() -> dict:
    """Capture once per snapshot/run. Sizes are nominal, not process budgets."""
    devices = {}
    errors = []
    try:
        for desc in _descriptions(errors):
            luid = f'luid_0x{desc.high:08x}_0x{desc.low:08x}'
            devices[luid] = {
                'name': desc.description.strip(),
                'vendor_id': f'0x{desc.vendor:04x}', 'device_id': f'0x{desc.device:04x}',
                'software': bool(desc.flags & _DXGI_ADAPTER_FLAG_SOFTWARE),
                'dedicated_video_mib': round(desc.video / _MIB, 3),
                'dedicated_system_mib': round(desc.system / _MIB, 3),
                'shared_system_mib': round(desc.shared / _MIB, 3),
            }
    except OSError as exc:
        errors.append(str(exc))
    result = {'source': 'DXGI', 'scope': 'logical_adapter', 'adapters': devices, 'status': 'ok'}
    if errors or not devices:
        result['status'] = 'partial' if devices else 'unavailable'
        result['reason'] = '; '.join(errors) or 'No DXGI adapters'
    return result


def annotate_adapters(info: dict, catalog: dict) -> None:
    """Label physical counter rows without attributing logical sizes to each node."""
    devices = catalog['adapters']
    for row in info.get('adapters', ()):
        luid, _, node = row['adapter'].lower().rpartition('_phys_')
        device = devices.get(luid)
        if device and node.isdecimal() and device['name']:
            row['name'] = device['name']
