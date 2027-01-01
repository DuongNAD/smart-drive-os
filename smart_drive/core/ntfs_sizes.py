"""smart_drive.core.ntfs_sizes - What a file really takes on NTFS, where Windows can keep it compressed.

`os.stat` gives the size a program reads. Only Windows itself knows the smaller one of a compressed file, and it has to
be asked file by file, so this is for the folders `bloat --compress` works on and not for a whole drive.
"""

from __future__ import annotations

import sys

_INVALID = 0xFFFFFFFF


def compressed_size(path: str, size: int) -> int:
    """Bytes the content of `path` takes; `size`, the one from `stat`, when it is not compressed or cannot be asked."""
    if sys.platform != "win32":
        return size
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ask = kernel32.GetCompressedFileSizeW
    ask.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    ask.restype = wintypes.DWORD
    high = wintypes.DWORD(0)
    if len(path) >= 240 and not path.startswith("\\\\"):
        path = "\\\\?\\" + path
    ctypes.set_last_error(0)
    low = ask(path, ctypes.byref(high))
    if low == _INVALID and ctypes.get_last_error() != 0:
        return size
    return min(size, (high.value << 32) + low)


__all__ = ["compressed_size"]
