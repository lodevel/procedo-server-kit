"""One log file shared between handles and processes: opened so another handle may rename it,
and written by one process at a time.

On Windows, Python's ``open`` shares a file for reading and writing but not for deleting, and a
rename needs that share from every handle open on the file: while the Log window reads the log,
or a second app writes it, the writer's rotation (``bench.log`` -> ``bench.log.1``) fails. Opened
here, with ``FILE_SHARE_DELETE``, the rename goes through and the handle keeps the renamed file.
Elsewhere a rename never needed it: the plain ``os.open``.

:func:`opener` is ``open``'s *opener*: ``open(path, "ab", opener=log_share.opener)``.

Two apps writing one log (Bench and Studio, or two Benches) take turns (:class:`WriterLock`):
each one's record — and the rotation it may make first — is written while it holds the lock on
the log's ``.lock`` file beside it, so the file is never rotated twice for one fullness (the
second rename overwrote or deleted the file just set aside, with lines no reader had read yet)
and no line goes into a file the other app has just set aside.
"""

from __future__ import annotations

import errno
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

#: How long a write waits for the other process's turn before it writes anyway: a process
#: stopped while it holds the lock (a debugger) must not stop this one's log, nor its exit.
LOCK_WAIT_S = 2.0
#: The only errnos that mean "another process holds it"; any other means the folder's
#: filesystem cannot lock (some network shares): the writes go on unlocked.
_HELD_ERRNOS = frozenset(
    getattr(errno, name)
    for name in ("EACCES", "EAGAIN", "EWOULDBLOCK", "EDEADLK")
    if hasattr(errno, name)
)

_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_SHARE_ALL = 0x1 | 0x2 | 0x4  # read, write, delete
_CREATE_ALWAYS, _OPEN_EXISTING, _OPEN_ALWAYS = 2, 3, 4
_FILE_ATTRIBUTE_NORMAL = 0x80


def opener(path: str, flags: int) -> int:
    """A file descriptor for *path* opened with *flags* (``os.O_*``), every share granted."""
    if os.name != "nt":
        return os.open(path, flags, 0o666)
    return _open_windows(path, flags)


def _open_windows(path: str, flags: int) -> int:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel32.CreateFileW
    create.restype = wintypes.HANDLE
    create.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    writes = flags & (os.O_WRONLY | os.O_RDWR)
    access = _GENERIC_WRITE if flags & os.O_WRONLY else _GENERIC_READ
    if flags & os.O_RDWR:
        access = _GENERIC_READ | _GENERIC_WRITE
    if flags & os.O_CREAT:
        disposition = _CREATE_ALWAYS if flags & os.O_TRUNC else _OPEN_ALWAYS
    else:
        disposition = _OPEN_EXISTING
    handle: Any = create(
        str(path), access, _SHARE_ALL, None, disposition, _FILE_ATTRIBUTE_NORMAL, None
    )
    if handle is None or handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    kept = flags & (os.O_APPEND | os.O_TEXT | os.O_NOINHERIT)
    if not writes:
        kept |= os.O_RDONLY
    return msvcrt.open_osfhandle(handle, kept)


class WriterLock:
    """The turn of one process among those writing one log: an exclusive lock on *path* (the
    log's name plus ``.lock``), held for one record and the rotation before it — microseconds.
    Opened at the first turn, kept open until :meth:`close`. Never raises: a lock that cannot be
    had in :data:`LOCK_WAIT_S`, or a filesystem without locks, writes unlocked."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._fd: int | None = None
        self.unlockable = False  # the filesystem has no locks, or the lock file cannot be made

    @contextmanager
    def turn(self) -> Iterator[bool]:
        """Hold the lock (when it can be had) for the block: ``False`` when another process kept
        it all that time (the block runs without it)."""
        fd = self._take()
        try:
            yield fd is not None or self.unlockable
        finally:
            if fd is not None:
                try:
                    _lock(fd, take=False)
                except OSError:  # an unlock refused: closing the file lets the lock go
                    self.unlockable = True
                    self.close()

    def close(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)

    def _take(self) -> int | None:
        """The lock file's descriptor, locked; ``None``: writing unlocked."""
        if self.unlockable:
            return None
        try:
            if self._fd is None:
                self._fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o666)
            deadline = time.monotonic() + LOCK_WAIT_S
            while not _lock(self._fd, take=True):
                if time.monotonic() >= deadline:
                    return None
                time.sleep(0.001)
        except OSError:  # no lock file, or no locks on this filesystem: unlocked from now on
            self.unlockable = True
            self.close()
            return None
        return self._fd


def _lock(fd: int, *, take: bool) -> bool:
    """Take (``False``: another process holds it) or drop the lock on *fd*. An error that is
    not "held" raises: the filesystem cannot lock."""
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK if take else msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, (fcntl.LOCK_EX | fcntl.LOCK_NB) if take else fcntl.LOCK_UN)
    except OSError as exc:
        if take and exc.errno in _HELD_ERRNOS:
            return False
        raise
    return True
