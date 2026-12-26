"""What says that a file was written by a **later** version of this program: asked before anything calls such a file damaged, or takes it for one this version understands."""

from __future__ import annotations

import re

from . import __version__

_VERSION = re.compile(r"^\s*v?(\d+(?:\.\d+)*)")


def version_tuple(text: "str | None") -> "tuple[int, ...] | None":
    """The numbers of a version, a release candidate as the release it leads to (``0.12.0rc12`` is ``(0, 12, 0)``); ``None`` for what is not a version."""
    match = _VERSION.match(text or "")
    return tuple(int(part) for part in match.group(1).split(".")) if match else None


def asks_for_newer(needed: object) -> bool:
    """Whether *needed* (a file's ``min_git_remote_seafile``) is a version above this one.  What is not a version asks for nothing."""
    need, have = version_tuple(needed if isinstance(needed, str) else None), version_tuple(str(__version__))
    return need is not None and have is not None and need > have
