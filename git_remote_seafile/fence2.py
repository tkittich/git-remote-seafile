"""What keeps older versions of this tool out of a repository in format 2 (DESIGN_0.12_REDESIGN.md 3.5).

Releases before 0.12 read and write ``refs/`` and ``objects/pack/``.  A repository in format 2 keeps its state in the
log, so an old client that finds nothing, or something stale, must *fail* and not report an empty repository (its
``fetch --prune`` would then delete every tracking branch).  Three things make it fail, measured against v0.3.3 to
v0.10.23 and 0.11.3 (``keep_probes/review_draft5``):

* a lock ticket that never expires, which 0.4 and later helpers obey;
* an **empty** file under ``refs/heads`` whose name is a Seafile conflict copy: old clients skip it by name, so
  ``refs/`` reads as empty, and an old payload gc (which takes no lock) refuses to act on a ``refs/`` that holds a
  conflict copy.  A marker with text in it is listed as a ref by v0.3.3;
* a **valid** pack of no objects in ``objects/pack/``: with no pack there, old clients report an empty repository.  A
  junk file instead breaks their ``gc`` and every later fetch.

Nothing here deletes or overwrites.  Whoever writes the log puts back what is missing.
"""

from __future__ import annotations

import hashlib
import json
import struct
import time
from typing import Any

from . import numbering
from .client import SeafileClient

MARKER_NAME = "UPGRADED do not delete (SFConflict upgrade 2026-12-11-00-00-00)"
#: The name git gives a pack of no objects: the SHA-1 of an empty object list.
PLACEHOLDER_STEM = "pack-da39a3ee5e6b4b0d3255bfef95601890afd80709"
TICKET_NONCE = "0" * 32
TICKET_FOLDER = ".git-lock.d"


def empty_pack() -> bytes:
    body = b"PACK" + struct.pack(">II", 2, 0)
    return body + hashlib.sha1(body).digest()


def empty_index() -> bytes:
    """The version 2 index of :func:`empty_pack`: no objects, the pack's own checksum, then its own."""
    body = b"\xfftOc" + struct.pack(">I", 2) + b"\x00" * (256 * 4) + empty_pack()[-20:]
    return body + hashlib.sha1(body).digest()


def ticket_body(now: "float | None" = None) -> bytes:
    """A lock ticket whose lease does not run out: the owner says why, and 0.4 and later helpers wait for it."""
    now = time.time() if now is None else now
    body: dict[str, Any] = {
        "owner": "upgraded to format 2 (0.12): do not remove", "machine": "format-2", "machine_id": "0", "install_id": "0",
        "nonce": TICKET_NONCE, "timestamp": now + 3e9, "order_ts": 1.0, "lease": 900, "pid": 0, "holding": True, "held_since": now,
    }
    return json.dumps(body).encode("utf-8")


def _names(client: SeafileClient, repo_id: str, folder: str) -> "set[str]":
    return {e["name"] for e in client.list_dir(repo_id, folder, fresh=True) if isinstance(e, dict)}


def put_ticket(client: SeafileClient, repo_id: str, repo_path: str) -> bool:
    """Write the lock ticket if it is not there; ``True`` if it was written now."""
    base = repo_path.rstrip("/")
    if f"{TICKET_NONCE}.json" in _names(client, repo_id, f"{base}/{TICKET_FOLDER}"):
        return False
    client.upload_file(repo_id, f"{base}/{TICKET_FOLDER}", f"{TICKET_NONCE}.json", ticket_body(), replace=False)
    return True


def put_back(client: SeafileClient, repo_id: str, repo_path: str) -> list[str]:
    """Write whatever of the three is missing (never over anything); return what was written."""
    base = repo_path.rstrip("/")
    written: list[str] = []
    heads = _names(client, repo_id, f"{base}/refs/heads")
    if MARKER_NAME not in heads:
        client.upload_file(repo_id, f"{base}/refs/heads", MARKER_NAME, b"", replace=False)
        written.append("the marker under refs/heads")
    packs = _names(client, repo_id, f"{base}/objects/pack")
    for suffix, data in ((".idx", empty_index()), (".pack", empty_pack())):
        if f"{PLACEHOLDER_STEM}{suffix}" not in packs:
            client.upload_file(repo_id, f"{base}/objects/pack", f"{PLACEHOLDER_STEM}{suffix}", data, replace=False)
            written.append(f"the placeholder pack{suffix}")
    tickets = _names(client, repo_id, f"{base}/{TICKET_FOLDER}")
    if f"{TICKET_NONCE}.json" not in tickets:
        client.upload_file(repo_id, f"{base}/{TICKET_FOLDER}", f"{TICKET_NONCE}.json", ticket_body(), replace=False)
        written.append("the lock ticket")
    return written


def strays(client: SeafileClient, repo_id: str, repo_path: str, taken_in: "tuple[str, ...]" = ()) -> list[str]:
    """What an older client left where only the marker belongs: files under ``refs/``, or an upgrade's renamed folder the log does not name."""
    base = repo_path.rstrip("/")
    found: list[str] = []
    for name in sorted(_names(client, repo_id, f"{base}/refs")):
        if name != "heads":
            found.append(f"refs/{name}")
    for name in sorted(_names(client, repo_id, f"{base}/refs/heads")):
        if name != MARKER_NAME and not numbering.is_numbered_copy(MARKER_NAME, name):          # two first pushers at once leave a copy (F6 of the 0.12 review)
            found.append(f"refs/heads/{name}")
    for name in sorted(_names(client, repo_id, base)):
        if name.startswith("refs.pre2-") and name not in taken_in:
            found.append(name)
    return found


__all__ = ["MARKER_NAME", "PLACEHOLDER_STEM", "empty_index", "empty_pack", "put_back", "strays", "ticket_body"]
