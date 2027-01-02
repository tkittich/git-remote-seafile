"""Long-path filesystem walk, relative path, and junction helpers for the snapshot tool."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable

from .. import git_util, winpaths


def below(path: str, root: "str | Path") -> str:
    """``os.path.relpath`` for a *path* that a walk of *root* gave.  On Windows ``relpath`` asks what a name means, and
    a file called ``nul`` is the device to it: it raised, and no snapshot of that tree was ever taken (W343)."""
    if os.name != "nt":
        return os.path.relpath(path, root)
    top = os.path.join(os.path.abspath(root), "")
    if os.path.join(path, "") == top:
        return "."
    return path[len(top):] if path.startswith(top) else os.path.relpath(path, root)


def is_junction(path: "str | Path") -> bool:
    """Whether the folder *path* is a junction or a mount point: a folder somewhere else, which no walk of the source enters."""
    try:
        st = os.lstat(winpaths.extended_path(Path(path)))
    except OSError:
        return False
    return git_util.leads_elsewhere(st) and not os.path.islink(winpaths.extended_path(Path(path)))


def _plain(path: Path) -> str:
    """*path* as a person writes it, without the prefix Windows wants for long ones."""
    text = str(path)
    if os.name == "nt":
        bs = chr(92)
        prefix = bs * 2 + "?" + bs
        if text.startswith(prefix + "UNC" + bs):
            return bs + text[len(prefix) + 3:]
        if text.startswith(prefix):
            return text[len(prefix):]
    return text


def walk_long(root: "Path | str", onerror: "Callable[[OSError], Any]") -> Any:
    """``os.walk(root)``, but a directory past 260 characters is entered on every Windows.

    Without ``LongPathsEnabled`` a plain walk treats such a directory as unreadable and
    skips it with no error the caller sees, so a backup left out everything under it
    (AA24).  The walk runs on the extended-length form and the prefix is taken off what
    it yields, so callers keep plain ``dirpath`` values (and still wrap a path in
    ``extended_path`` before a stat, as they did).  Elsewhere it is ``os.walk``.

    *onerror* has no default: a folder that could not be listed was taken for an empty one in eight walks (W784, W789).  ``prewrite.stop_if_unlisted`` ends the run.

    A junction is yielded among the folders and never entered: the plain walk goes into one, past 260 characters without an end when two lead to each other (W650).
    """
    if os.name != "nt":
        yield from os.walk(root, onerror=onerror)
        return
    bs = chr(92)
    prefix = bs * 2 + "?" + bs
    long_root = winpaths.extended_path(Path(os.path.abspath(str(root))))

    def told(exc: OSError) -> None:          # its path loses the prefix as well: compared with the source as it was, it ended the run in a traceback (check of W784)
        exc.filename = _plain(Path(os.fspath(exc.filename))) if exc.filename else exc.filename
        onerror(exc)

    for dirpath, dirnames, filenames in os.walk(long_root, onerror=told):
        if dirpath.startswith(prefix + "UNC" + bs):
            dirpath = bs + dirpath[len(prefix) + 3:]
        elif dirpath.startswith(prefix):
            dirpath = dirpath[len(prefix):]
        yield dirpath, dirnames, filenames
        dirnames[:] = [name for name in dirnames if not is_junction(os.path.join(dirpath, name))]
