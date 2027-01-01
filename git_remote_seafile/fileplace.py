"""Atomic no-replace file placement so a downloaded file never overwrites an existing one."""

from __future__ import annotations

import ctypes
import errno
import os
import shutil
import sys
from pathlib import Path


def _windows() -> bool:
    return os.name == "nt"


def _rename_new(temp: Path, target: Path) -> "bool | None":
    """POSIX: rename *temp* to *target* unless that name is taken.  ``True`` done, ``False`` taken, ``None`` the system or the volume cannot.

    ``os.rename`` replaces on POSIX; these two calls refuse instead.  Linux offers the first on FAT and exFAT, which have no hard links.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    here, there = os.fsencode(temp), os.fsencode(target)
    if sys.platform == "darwin":
        call = getattr(libc, "renamex_np", None)
        args: "tuple[object, ...]" = (here, there, ctypes.c_uint(4))                  # RENAME_EXCL
    else:
        call = getattr(libc, "renameat2", None)
        args = (-100, here, -100, there, ctypes.c_uint(1))                            # AT_FDCWD, RENAME_NOREPLACE
    if call is None:
        return None
    if call(*args) == 0:
        return True
    code = ctypes.get_errno()
    if code == errno.EEXIST:
        return False
    if code in (errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EPERM, errno.EACCES):          # EPERM: a sandbox refusing the call; EACCES: a folder where names may be made and not taken away, where a link works
        return None
    raise OSError(code, os.strerror(code), str(target))


def place_new(temp: Path, target: Path, *, atomic_only: bool = False) -> bool:
    """Give *temp* the name *target* unless something already has it; one act, so nothing is replaced in a window.

    Windows: a rename, which refuses a taken name.  Elsewhere the no-replace rename of the system does; where the system or the volume has none, a hard link, whose second
    name is then deleted (a name that cannot be deleted stayed beside the person's file: W627).  A volume with neither: ``atomic_only`` refuses (an interrupted restore must not leave a
    partial destination under its final name), otherwise the name is claimed with ``O_EXCL`` and the bytes are copied into it.
    """
    if _windows():
        try:
            os.rename(temp, target)
        except FileExistsError:
            return False
        return True
    renamed = _rename_new(temp, target)
    if renamed is not None:
        return renamed
    try:
        os.link(temp, target)
    except FileExistsError:
        return False
    except OSError as link_error:
        if atomic_only:
            raise OSError(link_error.errno, "this volume cannot put a file in place without risking one already there; "
                          "restore to another folder and copy it over") from link_error
        try:
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o644)
        except FileExistsError:
            return False
        try:
            with os.fdopen(fd, "wb") as dst, open(temp, "rb") as src:
                shutil.copyfileobj(src, dst, 1 << 20)
                dst.flush()
                os.fsync(dst.fileno())
        except OSError as exc:
            # Once the handle closes the name may already belong to someone else.
            raise OSError(exc.errno, f"copy failed ({exc}). Check {target} for a partial copy") from exc
        try:
            shutil.copystat(temp, target)
        except OSError:
            pass          # such a volume may keep neither times nor modes
    try:
        temp.unlink()
    except OSError:
        pass          # the file is in place (W316); the caller deletes the scratch name again and names one that stays
    return True
