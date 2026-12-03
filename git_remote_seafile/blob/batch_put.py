"""Batched upload of small objects (round 29, slice 3; ``DESIGN_BATCHED_TRANSFER.md`` sections 11 and 12; model ``tools/batch_model.py``).

Option B: the objects are POSTed, several to a request, into the put's own folder ``staging/<pending id>/``, listed there, and moved out a fan-out folder at a time.  **Nothing here decides that an
object is stored**: the caller proves presence through a fresh root afterwards, and every object that is not then present at its size goes the single-file way (``Store.put``), which repairs and
reports as it always did.  So any failure of any request only ends the batching.  Rules:

* each part is read into memory once, hashed, compared with the digest the put took first, and **that buffer** is sent (a source edited in place cannot get a name);
* over plain http (``verify_by_download``) what landed in staging is read back by zip and only the bytes that hash to their name are moved (STORE.md D8);
* a name is moved only when listed in staging at its size; a taken destination is numbered by the server, and ``<sha> (N)`` copies with the object's file id are deleted after the confirm;
* the staging folder is removed when the batch ends, also on an error; what a killed put leaves is the housekeeper's (``sweep_staging``, in ``housekeeping auto`` only).
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from ..client import SeafileAPIError, _server_writes
from . import transfer
from .store import StoreError

STAGING = "staging"
ENABLED = not transfer.switched_off("SFBLOB_NO_BATCH")
SMALL = 1 << 20                       # an object at or over this goes by itself
MIN_OBJECTS = 8                       # fewer absent small objects than this are not worth a staging folder
PARTS = 80                            # per POST
MOVE_FAILURES = 3                     # refused moves in a row that end the moving
POST_BYTES = 8 << 20                  # and at most this many bytes of parts
POST_FLOOR = 256 << 10                # a 413 halves the bytes of a POST down to this


def upload(writer: Any, wanted: "list[tuple[Any, str, int]]", pending_id: str) -> "list[str]":
    """Store what it can of *wanted* (``(spec with a source, digest, size)``, absent from the store) by batch; returns the digests it moved into ``blobs/`` (to be proved by the caller).
    Raises ``StoreError`` only for a source that changed; every other trouble ends the batching quietly."""
    store, client, repo = writer.store, writer.client, writer.repo
    if not ENABLED or not hasattr(client, "upload_parts"):
        return []
    items = list({d: (spec, d, size) for spec, d, size in wanted if size < SMALL}.values())
    if len(items) < MIN_OBJECTS or (store.verify_by_download and not transfer.ENABLED):          # over plain http the staged bytes are proved by zip: without it a batch cannot be
        return []
    staging = f"{store.root}/{STAGING}/{pending_id}"
    moved: "list[str]" = []
    why = ""
    try:
        client.mkdir_p(repo, staging)
        writer.uploaded = True                                     # before the first POST: a failure from here on keeps the pending file as for any upload
        sent = 0
        limit = POST_BYTES
        queue = _batches(items, limit)
        while queue:
            batch = queue.pop(0)
            writer.status(f"sending small files: {sent:,} of {len(items):,}")
            parts = []
            for spec, digest, size in batch:
                try:
                    data = spec.source.read_bytes()
                except OSError as exc:
                    raise StoreError(f"cannot read {spec.source}: {exc}") from None
                if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
                    raise StoreError(f"{spec.path} changed while it was being put; nothing was stored, run again")
                parts.append((digest, data))
            try:
                status = client.upload_parts(repo, staging, parts)
            except SeafileAPIError as exc:
                why = str(exc)
                break
            if status == 413 and limit > POST_FLOOR and len(batch) > 1:           # a proxy's body limit: smaller requests (round 32)
                limit = max(min(limit, sum(len(data) for _, data in parts)) // 2, POST_FLOOR)          # half of what was refused, not of the old limit (round 33)
                queue = _batches(batch + [item for later in queue for item in later], limit)
                continue
            if status != 200:
                why = f"HTTP {status}"
                break                                              # what landed is still listed and moved below
            sent += len(batch)
        listing = client.list_dir_listing(repo, staging, fresh=True)
        sizes = {d: size for _, d, size in items}
        landed = [str(e.get("name")) for e in (listing.entries if listing is not None else ())
                  if e.get("type") != "dir" and str(e.get("name")) in sizes and e.get("size") == sizes[str(e.get("name"))]]
        if store.verify_by_download:
            got = transfer.Zip(client).fetch(repo, staging, [(d, sizes[d]) for d in landed])
            landed = [d for d in landed if d in got and hashlib.sha256(got[d]).hexdigest() == d]
        groups: "dict[str, list[str]]" = {}
        for digest in landed:
            groups.setdefault(store.blob_dir(digest), []).append(digest)
        failed = [0]
        client.mkdir_many(repo, f"{store.root}/{store.OBJECTS}", [folder.rpartition("/")[2] for folder in sorted(groups)])

        def move_folder(item: "tuple[str, list[str]]") -> None:
            folder, digests = item
            for i in range(0, len(digests), PARTS):
                if failed[0] >= MOVE_FAILURES:
                    return                                          # a server that refuses every move is not asked 256 times
                if client.move_entries(repo, staging, digests[i:i + PARTS], folder):
                    moved.extend(digests[i:i + PARTS])
                    writer.status(f"putting small files in place: {len(moved):,} of {len(landed):,}")
                    failed[0] = 0
                else:
                    failed[0] += 1

        _server_writes(sorted(groups.items()), move_folder)          # a few at a time, adaptively (BACKLOG 11l)
    except SeafileAPIError as exc:
        why = str(exc)                                             # the single path takes what is not there
    finally:
        try:
            client.delete_entry(repo, staging)
        except Exception:                                          # noqa: BLE001 - best effort: the housekeeper removes it
            pass
    if len(moved) < len(items):                                    # said, not silent: the rest goes one request a file (round 32)
        writer.notes.append(f"Note: {len(items) - len(moved):,} of {len(items):,} small files could not be sent in batches" + (f" ({why[:120]})" if why else "") + "; they go one at a time, which is slower")
    return moved


def _batches(items: "list[tuple[Any, str, int]]", limit: int = 0) -> "list[list[tuple[Any, str, int]]]":
    out: "list[list[tuple[Any, str, int]]]" = []
    cur: "list[tuple[Any, str, int]]" = []
    total = 0
    limit = limit or POST_BYTES
    for item in items:
        if cur and (len(cur) >= PARTS or total + item[2] > limit):
            out.append(cur)
            cur, total = [], 0
        cur.append(item)
        total += item[2]
    if cur:
        out.append(cur)
    return out


def drop_copies(writer: Any, listed: "dict[str, dict[str, dict[str, Any]]]", digests: "list[str]") -> None:
    """After the proved confirm: delete ``<sha> (N)`` beside ``<sha>`` when the two have **one file id** (F8: the same bytes), for the objects just moved.  *listed* is what the confirm listed, by
    fan-out folder: no folder is listed again.  Best effort."""
    store, client, repo = writer.store, writer.client, writer.repo
    wanted = set(digests)
    for entries in listed.values():
        for name, entry in entries.items():
            m = re.fullmatch(r"([0-9a-f]{64}) \(\d+\)", name)
            if m and m.group(1) in wanted and m.group(1) in entries and entry.get("id") and entry.get("id") == entries[m.group(1)].get("id"):
                try:
                    client.delete_file_checked(repo, f"{store.blob_dir(m.group(1))}/{name}")
                except Exception:                                  # noqa: BLE001 - a copy left is collected later; the put is not failed for it
                    continue
