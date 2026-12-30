"""Cross-process file locks that work on Windows, Linux and macOS."""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager

if sys.platform == "win32":
    import msvcrt

    # Windows locks bytes and enforces them, so lock one far past the end of any real file:
    # other processes can then still read the content.
    _LOCK_BYTE = 1 << 62

    def _at_lock_byte(descriptor: int, mode: int) -> None:
        position = os.lseek(descriptor, 0, os.SEEK_CUR)
        os.lseek(descriptor, _LOCK_BYTE, os.SEEK_SET)
        try:
            msvcrt.locking(descriptor, mode, 1)
        finally:
            os.lseek(descriptor, position, os.SEEK_SET)

    def _acquire(descriptor: int, blocking: bool) -> None:
        while True:
            try:
                return _at_lock_byte(descriptor, msvcrt.LK_NBLCK)
            except PermissionError as exc:
                if not blocking:
                    raise BlockingIOError(exc.errno, "the lock is held elsewhere") from exc
                time.sleep(0.01)

    def _release(descriptor: int) -> None:
        _at_lock_byte(descriptor, msvcrt.LK_UNLCK)

else:
    import fcntl

    def _acquire(descriptor: int, blocking: bool) -> None:
        fcntl.flock(descriptor, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))

    def _release(descriptor: int) -> None:
        fcntl.flock(descriptor, fcntl.LOCK_UN)


@contextmanager
def locked(descriptor: int, *, blocking: bool = True) -> Iterator[None]:
    """Hold an exclusive lock. Non-blocking mode raises ``BlockingIOError`` if it is taken.

    The OS also releases it if the holder dies. Flush buffered writes before leaving the block.
    """
    _acquire(descriptor, blocking)
    try:
        yield
    finally:
        _release(descriptor)
