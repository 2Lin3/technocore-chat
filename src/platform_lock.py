"""Cross-platform coordination for locks, share-delete reads, and atomic replacement."""

from __future__ import annotations

import errno
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

_WINDOWS = os.name == "nt"

if _WINDOWS:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _create_file = _kernel32.CreateFileW
    _create_file.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _create_file.restype = wintypes.HANDLE
    _replace_file = _kernel32.ReplaceFileW
    _replace_file.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.LPVOID,
    ]
    _replace_file.restype = wintypes.BOOL
    _close_handle = _kernel32.CloseHandle
    _close_handle.argtypes = [wintypes.HANDLE]
    _close_handle.restype = wintypes.BOOL
    _invalid_handle = ctypes.c_void_p(-1).value
else:
    import fcntl

_RETRY_SECONDS = 0.01
_IO_RETRY_SECONDS = 2.0
_OPEN_BUSY_ERRORS = {32, 33}
_REPLACE_BUSY_ERRORS = {5, 32, 33}
_GENERIC_READ = 0x80000000
_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x00000080


def _retry_sharing[T](operation: Callable[[], T], errors: set[int]) -> T:
    deadline = time.monotonic() + _IO_RETRY_SECONDS
    while True:
        try:
            return operation()
        except OSError as exc:
            if getattr(exc, "winerror", None) not in errors:
                raise
            if time.monotonic() >= deadline:
                raise
        time.sleep(_RETRY_SECONDS)


if _WINDOWS:

    def _open_shared(path: Path) -> BinaryIO:
        handle = _create_file(
            str(path),
            _GENERIC_READ,
            _SHARE_ALL,
            None,
            _OPEN_EXISTING,
            _FILE_ATTRIBUTE_NORMAL,
            None,
        )
        if handle == _invalid_handle:
            error = ctypes.get_last_error()
            raise ctypes.WinError(error)
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
        except BaseException:
            _close_handle(handle)
            raise
        try:
            return os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise

    def _replace_existing(src: str | Path, dst: str | Path, backup: Path) -> None:
        if not _replace_file(str(dst), str(src), str(backup), 0, None, None):
            error = ctypes.get_last_error()
            raise ctypes.WinError(error)


def open_read(path: Path) -> BinaryIO:
    """Open a core data file so Windows can atomically replace its visible name."""
    if not _WINDOWS:
        return path.open("rb")
    return _retry_sharing(lambda: _open_shared(path), _OPEN_BUSY_ERRORS)


def replace(src: str | Path, dst: str | Path) -> Path | None:
    """Replace a path with POSIX old-reader/new-path semantics on Windows too.

    Callers must serialize concurrent replacements of the same destination.
    """
    if not _WINDOWS:
        os.replace(src, dst)
        return None
    backup = Path(f"{src}.bak")

    def attempt() -> None:
        try:
            _replace_existing(src, dst, backup)
        except FileNotFoundError:
            os.replace(src, dst)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1177:
                try:
                    _retry_sharing(lambda: os.replace(backup, dst), _REPLACE_BUSY_ERRORS)
                except OSError as recovery:
                    raise OSError(
                        f"old file preserved at {backup}; restore to {dst} failed"
                    ) from recovery
            raise

    _retry_sharing(attempt, _REPLACE_BUSY_ERRORS)
    try:
        _retry_sharing(lambda: backup.unlink(missing_ok=True), _REPLACE_BUSY_ERRORS)
    except OSError:
        return backup
    return None


def acquire(file: BinaryIO) -> None:
    """Block until this process exclusively owns the file's lock domain."""
    if os.name != "nt":
        fcntl.flock(file, fcntl.LOCK_EX)
        return
    while True:
        file.seek(0)
        try:
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EDEADLK}:
                raise
            time.sleep(_RETRY_SECONDS)


def release(file: BinaryIO) -> None:
    """Release a lock previously obtained by :func:`acquire`."""
    if os.name != "nt":
        fcntl.flock(file, fcntl.LOCK_UN)
        return
    file.seek(0)
    msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
