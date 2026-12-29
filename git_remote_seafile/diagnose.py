"""Server-side checks behind ``git-remote-seafile doctor <url>``, and how a refused upload is read.

* Are there Seafile conflict copies anywhere under the repository path?  One under ``refs/`` stops ``gc`` for good
  (ROADMAP S14).
* A proxy with a small body limit refuses a large pack: ``size_refusal`` and ``split_cap_bytes`` let a push split its
  packs by itself (ROADMAP S15).

The checks take a client, so they run against the in-process stub in tests and against a real server (and a real nginx
limit) in the container workflow.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .client_base import _LAYOUT_DIR_NAMES, SeafileConnectionError, status_of
from .listing import entries_of
from .refs import is_conflict_copy

if TYPE_CHECKING:
    from .client import SeafileClient

MIB = 1024 * 1024

#: A pack may overrun ``--max-pack-size`` by one object and carries framing, so a
#: remembered cap leaves this much of the size that worked unused.
PACK_HEADROOM = 0.8
#: Directories listed by the conflict walk before it stops and says so.
CONFLICT_WALK_MAX_DIRS = 5000


def find_conflict_copies(
    client: SeafileClient, repo_id: str, repo_path: str, *, max_dirs: int = CONFLICT_WALK_MAX_DIRS
) -> tuple[list[str], bool]:
    """Conflict copies under *repo_path*, and whether the walk stopped at the cap.

    Walks every folder of the repository, not just ``refs/``: a copy of a pack or of
    the lock ticket is also a sign that two writers raced, and the report names
    where each one is so the caller can say which of them blocks ``gc``.  A folder a person
    put beside them is not walked: a copy of a document of theirs stopped the upgrade, with the advice to remove it (W683).
    """
    found: list[str] = []
    stack = [repo_path.rstrip("/") or "/"]
    listed = 0
    while stack:
        if listed >= max_dirs:
            return sorted(found), True
        directory = stack.pop()
        listed += 1
        for entry in entries_of(client, repo_id, directory):          # a folder that could not be read is not one without copies
            name = entry.get("name", "")
            full = f"{directory.rstrip('/')}/{name}"
            # A folder carrying the marker is reported too (and still walked): the file test
            # alone skipped it (review dfd2269, gemini-4-hydrogen-2-B3).
            if is_conflict_copy(name):
                found.append(full)
            if entry.get("type") == "dir" and (listed > 1 or name.partition(" (")[0] in _LAYOUT_DIR_NAMES or name.startswith("refs.pre2-")):
                stack.append(full)
    return sorted(found), False


#: A refusal this small is not a body limit worth splitting a push over.
SPLIT_FLOOR_BYTES = 4 * MIB

#: An upload that failed on the connection, not on a status, is read as a size
#: refusal only for a body at least this big: a proxy that refuses a body closes
#: the socket while it is being sent, but a reset on a small body is the network.
RESET_MEANS_LIMIT_BYTES = 8 * MIB


def size_refusal(exc: BaseException, size: int) -> str | None:
    """How a failed upload of *size* bytes reads as a body limit: ``"413"``, ``"reset"`` or None."""
    if status_of(exc) == 413:
        return "413"
    if size >= RESET_MEANS_LIMIT_BYTES and isinstance(exc, SeafileConnectionError):
        return "reset"
    return None


def split_cap_bytes(refused_size: int, current_cap: int | None) -> int | None:
    """The pack-size cap to retry with after a refusal of *refused_size* bytes, or None to give up.

    Half of what was refused (or of the cap, if that was already smaller), so a
    server that takes 48 MiB is found in a handful of rebuilds rather than one
    per MiB.  Below :data:`SPLIT_FLOOR_BYTES` splitting stops helping, so a half that
    lands under it is raised to the floor, which is tried once: a 6 MiB refusal (or a
    remembered 6 MiB cap) retries at the floor rather than giving up (triage T17).  Only
    a refusal at or under the floor itself ends the retries.
    """
    base = min(refused_size, current_cap) if current_cap else refused_size
    if base <= SPLIT_FLOOR_BYTES:
        return None
    smaller = (base // 2) // MIB * MIB
    return max(smaller, SPLIT_FLOOR_BYTES)
