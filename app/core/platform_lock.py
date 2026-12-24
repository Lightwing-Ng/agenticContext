"""Small cross-platform file-locking helpers."""

# Code version: v1.2.0-codex.0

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

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _lock_file_ex = _kernel32.LockFileEx
    _lock_file_ex.argtypes = (
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(_Overlapped),
    )
    _lock_file_ex.restype = wintypes.BOOL
    _unlock_file_ex = _kernel32.UnlockFileEx
    _unlock_file_ex.argtypes = (
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(_Overlapped),
    )
    _unlock_file_ex.restype = wintypes.BOOL
else:
    import fcntl


_LOCKFILE_FAIL_IMMEDIATELY = 0x01
_LOCKFILE_EXCLUSIVE_LOCK = 0x02
_ERROR_LOCK_VIOLATION = 33


def _windows_lock(handle: TextIO, flags: int) -> None:
    """Lock byte zero on a synchronous handle, including an empty file."""
    # The CRT's blocking mode polls once per second. LockFileEx lets the
    # kernel wake a waiter as soon as the conflicting range is released.
    offset = _Overlapped()
    native = msvcrt.get_osfhandle(handle.fileno())
    if not _lock_file_ex(native, flags, 0, 1, 0, ctypes.byref(offset)):
        error = ctypes.get_last_error()
        if error == _ERROR_LOCK_VIOLATION:
            raise BlockingIOError("Another handle owns the byte lock.")
        raise ctypes.WinError(error)


def lock_file(handle: TextIO, *, blocking: bool = True) -> None:
    """Acquire an exclusive lock for the lifetime of an open file handle."""
    if os.name == "nt":
        handle.seek(0)
        flags = _LOCKFILE_EXCLUSIVE_LOCK
        if not blocking:
            flags |= _LOCKFILE_FAIL_IMMEDIATELY
        _windows_lock(handle, flags)
        return
    flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
    fcntl.flock(handle.fileno(), flags)


def lock_shared_nonblocking(handle: TextIO) -> None:
    """Acquire a shared probe on the same range as the exclusive publication lock."""
    if os.name != "nt":
        fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        return
    _windows_lock(handle, _LOCKFILE_FAIL_IMMEDIATELY)


def unlock_file(handle: TextIO) -> None:
    """Release the shared or exclusive lock held by this handle."""
    if os.name == "nt":
        # Flush buffered writes before handing the range to another owner.
        handle.seek(0)
        offset = _Overlapped()
        native = msvcrt.get_osfhandle(handle.fileno())
        if not _unlock_file_ex(native, 0, 1, 0, ctypes.byref(offset)):
            raise ctypes.WinError(ctypes.get_last_error())
        return
    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
