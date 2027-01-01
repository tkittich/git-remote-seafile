"""Shared commit-by-rename and in-place repair of content-addressed objects (used by payload and ``sfblob``)."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

from . import climb, winpaths
from .client import HashingReader, SeafileAPIError
from .git_util import new_scratch, remove_tree
from .units import format_bytes

if TYPE_CHECKING:
    from .client import SeafileClient


class RepairSpaceError(RuntimeError):
    """Not enough temporary disk space to stage a private copy while repairing a damaged object."""


#: A repair of this size or more would be a chunked overwrite, measured unsafe beside a second writer (M2).
_REPAIR_MAX_BYTES = 1 << 30


def _holds_object(entries: list, sha: str, size: int) -> bool:
    return any(isinstance(e, dict) and e.get("name") == sha and e.get("type") != "dir"
               and e.get("size") == size for e in entries)


def _commit_object(client: SeafileClient, rid: str, directory: str, temp: str, name: str, size: int) -> bool:
    """Give the verified temporary file its name, and say whether the object is stored.  Used by the file store (``sfblob``), whose objects are named by their hash;
    the snapshot tool's objects are uploaded under names used once and need no rename.

    Stored means the listing, after the rename, shows a **file** with that name at the expected size (RESUME.md D1 step 5: no reply names anything).
    """
    temp_path = f"{directory}/{temp}"
    try:
        client.rename_entry(rid, temp_path, name)
        renamed = True
    except SeafileAPIError:          # the listing decides
        renamed = False
    stored = _holds_object(client.list_dir(rid, directory, fresh=True), name, size)
    if stored and not renamed:
        client.remove_leftover(rid, temp_path)
    return stored


def _scratch_copy(source: Path, rel: str, sha: str, size: int) -> "Path | None":
    """Copy a payload file to a private scratch file while hashing it; ``None`` when what was read is not *sha*.

    The source can change while it is read, so it may not be streamed onto a name that promises its hash:
    only this copy, whose digest was just proven, is uploaded.  Needs one object of scratch space.
    """
    folder = new_scratch("grs-repair-")
    try:
        if shutil.disk_usage(folder).free < size + (64 << 20):
            raise RepairSpaceError(
                f"not enough free space in {folder.parent} to repair {rel} ({format_bytes(size)} needed "
                "for a private copy); free some, or set TMPDIR / TEMP to a bigger disk"
            )
        target = folder / "object"
        digest = hashlib.sha256()
        copied = 0
        with open(winpaths.extended_path(source / rel), "rb") as src, open(target, "wb") as out:
            while True:
                block = src.read(1 << 20)
                if not block:
                    break
                digest.update(block)
                out.write(block)
                copied += len(block)
        if copied != size or digest.hexdigest() != sha:
            remove_tree(folder)
            return None
        return target
    except BaseException:
        remove_tree(folder)
        raise


def repair_object(
    client: SeafileClient, rid: str, directory: str, source: Path, rel: str, sha: str, size: int,
    meter: "climb._ByteMeter | None",
) -> str:
    """Overwrite a damaged ``<sha>`` with bytes proven to hash to it.  One of ``stored``, ``present``, ``changed``, ``failed:<why>``, ``fresh``.

    ``present`` means another writer repaired it first: nothing was uploaded.

    ``fresh`` means nothing is held under the name any more, so the caller publishes the ordinary way.
    One server operation (``replace=1``) with the same bytes every honest writer sends: the name is never
    empty, and nothing is deleted or renamed; the old content stays in library history (measured: M9, M10).
    A folder under the name is never overwritten (an upload with ``replace=1`` would take it away).
    """
    entry = next((e for e in client.list_dir(rid, directory) if isinstance(e, dict) and e.get("name") == sha), None)
    if entry is None:
        return "fresh"
    if entry.get("type") == "dir":
        return "failed:a folder holds the object's name; nothing was replaced or deleted"
    if entry.get("size") == size:
        return "present"                             # another writer repaired it a moment ago
    if size >= _REPAIR_MAX_BYTES:
        return ("failed:the object is damaged on the server (another size) and is 1 GiB or more, which is not "
                "repaired in place (a chunked overwrite is unsafe beside another writer); delete that file by "
                "hand in the library and run again")
    scratch = _scratch_copy(source, rel, sha, size)
    if scratch is None:
        return "changed"
    try:
        # The copy took a while: judge the name again right before the overwrite (a folder is taken away by it).
        entry = next((e for e in client.list_dir(rid, directory) if isinstance(e, dict) and e.get("name") == sha), None)
        if entry is None:
            return "fresh"
        if entry.get("type") == "dir":
            return "failed:a folder holds the object's name; nothing was replaced or deleted"
        if entry.get("size") == size:
            return "present"
        with open(scratch, "rb") as fh:
            client.upload_file(rid, directory, sha, HashingReader(fh, size, meter), replace=True)          # raises when it is not stored
    finally:
        remove_tree(scratch.parent)
    if _holds_object(client.list_dir(rid, directory), sha, size):
        return "stored"
    return "failed:the server accepted the repair but does not list the object at its size"
