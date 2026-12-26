"""Repair of a damaged payload object, without deleting or renaming anything (ported from 0.10.18)."""
from __future__ import annotations

from . import climb
from . import common
from . import payload_upload
from ..git_util import remove_tree

import hashlib
import shutil
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..client import SeafileClient


# -- Repair of a damaged object, without deleting or renaming anything -----------
#
# Bytes proven here to hash to ``<sha>`` may overwrite a damaged ``<sha>`` (``replace=1``, one server
# operation); an upload never deletes or renames an object (DESIGN_REPAIR_WITHOUT_DELETE.md).


#: A repair of this size or more would be a chunked overwrite, measured unsafe beside a second writer (M2).
_REPAIR_MAX_BYTES = 1 << 30


def _holds_object(entries: list, sha: str, size: int) -> bool:
    return any(isinstance(e, dict) and e.get("name") == sha and e.get("type") != "dir"
               and e.get("size") == size for e in entries)


def _scratch_copy(source: Path, rel: str, sha: str, size: int) -> "Path | None":
    """Copy a payload file to a private scratch file while hashing it; ``None`` when what was read is not *sha*.

    The source can change while it is read, so it may not be streamed onto a name that promises its hash:
    only this copy, whose digest was just proven, is uploaded.  Needs one object of scratch space.
    """
    from . import payload_restore, remote_ops
    folder = Path(tempfile.mkdtemp(prefix="grs-repair-"))
    try:
        if shutil.disk_usage(folder).free < size + (64 << 20):
            raise common.SnapshotError(
                f"not enough free space in {folder.parent} to repair {rel} ({remote_ops.human_bytes(size)} needed "
                "for a private copy); free some, or set TMPDIR / TEMP to a bigger disk"
            )
        target = folder / "object"
        digest = hashlib.sha256()
        copied = 0
        with open(payload_restore.extended_path(source / rel), "rb") as src, open(target, "wb") as out:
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
            client.upload_file(rid, directory, sha, payload_upload._HashingFile(fh, size, meter), replace=True)          # raises when it is not stored
    finally:
        remove_tree(scratch.parent)
    if _holds_object(client.list_dir(rid, directory), sha, size):
        return "stored"
    return "failed:the server accepted the repair but does not list the object at its size"
