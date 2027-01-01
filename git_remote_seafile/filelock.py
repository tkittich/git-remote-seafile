"""Non-blocking exclusive file locks for cross-process coordination on the local machine."""

from __future__ import annotations

import os
import sys


def try_lock(fd: int) -> None:
    """Take an exclusive lock on the whole file without waiting; ``OSError`` when another holder has it."""
    os.lseek(fd, 0, 0)
    if sys.platform == "win32":
        import msvcrt
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def unlock(fd: int) -> None:
    """Release an exclusive file lock taken by :func:`try_lock`."""
    os.lseek(fd, 0, 0)
    if sys.platform == "win32":
        import msvcrt
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)
