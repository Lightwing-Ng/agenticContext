"""Small cross-platform file-locking helpers."""

# Code version: v1.1.0-codex.0

from __future__ import annotations

import os
from typing import TextIO

if os.name == "nt":
    import ctypes
    from ctypes import wintypes
    import msvcrt

    class _Overlapped(ctypes.Structure):
        _fields_ = (
            ("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD), ("hEvent", wintypes.HANDLE),
        )

    _lock_file_ex = ctypes.WinDLL("kernel32", use_last_error=True).LockFileEx
    _lock_file_ex.argtypes = (
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(_Overlapped),
    )
    _lock_file_ex.restype = wintypes.BOOL
else:
    import fcntl


def lock_file(handle: TextIO, *, blocking: bool = True) -> None:
    """Acquire an exclusive lock for the lifetime of an open file handle."""
    if os.name == "nt":
        # Windows byte locks may extend beyond EOF; initialization needs no write.
        handle.seek(0)
        mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
        try:
            msvcrt.locking(handle.fileno(), mode, 1)
        except OSError as exc:
            raise BlockingIOError(exc.errno, str(exc)) from exc
        return
    flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
    fcntl.flock(handle.fileno(), flags)


def lock_shared_nonblocking(handle: TextIO) -> None:
    """Acquire a shared probe on the same range as the exclusive publication lock."""
    if os.name != "nt":
        fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        return
    # The CRT read-lock modes are exclusive. Use the native shared byte-range lock.
    offset = _Overlapped()
    if not _lock_file_ex(msvcrt.get_osfhandle(handle.fileno()), 1, 0, 1, 0, ctypes.byref(offset)):
        error = ctypes.get_last_error()
        if error == 33:  # ERROR_LOCK_VIOLATION
            raise BlockingIOError("A publisher holds the exclusive byte lock.")
        raise ctypes.WinError(error)


def unlock_file(handle: TextIO) -> None:
    """Release a lock previously acquired with :func:`lock_file`."""
    if os.name == "nt":
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        return
    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
