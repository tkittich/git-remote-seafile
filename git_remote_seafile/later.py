"""What says that a file was written by a **later** version of this program: asked before anything calls such a file damaged, or takes it for one this version understands."""

from __future__ import annotations

import re

from . import __version__

_VERSION = re.compile(r"^\s*v?(\d+(?:\.\d+)*)")

#: The first bytes of the compressions a later version may choose: those a Python standard library writes beside gzip.  gzip is read already.  Raw deflate, brotli and the old ``.lzma`` have no
#: such bytes, so nothing can be told from them: a later version must not use them without a record that says so first.
_COMPRESSIONS = ((re.compile(rb"\x28\xb5\x2f\xfd"), "zstd"), (re.compile(rb"\xfd7zXZ\x00"), "xz"), (re.compile(rb"BZh[1-9]1AY&SY"), "bzip2"))


def compression(data: bytes) -> str:
    """The name of the compression *data* starts with when it is one only a later version reads, else ``""``.  Nothing this version writes, and no damage to it, starts so but by a rare chance."""
    return next((name for start, name in _COMPRESSIONS if start.match(data)), "")


def version_tuple(text: "str | None") -> "tuple[int, ...] | None":
    """The numbers of a version, a release candidate as the release it leads to (``0.12.0rc12`` is ``(0, 12, 0)``); ``None`` for what is not a version."""
    match = _VERSION.match(text or "")
    return tuple(int(part) for part in match.group(1).split(".")) if match else None


def asks_for_newer(needed: object) -> bool:
    """Whether *needed* (a file's ``min_git_remote_seafile``) is a version above this one.  What is not a version asks for nothing."""
    need, have = version_tuple(needed if isinstance(needed, str) else None), version_tuple(str(__version__))
    return need is not None and have is not None and need > have
