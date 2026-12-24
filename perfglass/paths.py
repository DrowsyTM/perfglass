"""Resolve the same per-user directory even in a minimal stdio environment."""

import ctypes as ct
from ctypes import wintypes as wt
from pathlib import Path


def data_directory() -> Path:
    folder = ct.create_unicode_buffer(260)
    shell = ct.WinDLL('shell32', winmode=0x800)
    if shell.SHGetFolderPathW(None, 0x1C, None, 0, folder):  # CSIDL_LOCAL_APPDATA
        raise OSError('Cannot locate Windows Local AppData for perfglass.')
    root = Path(folder.value).resolve(strict=True)
    drive_type = ct.WinDLL('kernel32').GetDriveTypeW
    drive_type.argtypes = (wt.LPCWSTR,)
    if drive_type(root.anchor) not in (2, 3, 6):
        raise OSError('perfglass requires a local data directory.')
    directory = root / 'perfglass'
    if directory.is_junction() or directory.is_symlink():
        raise OSError(f'Refusing redirected perfglass directory: {directory}')
    return directory
