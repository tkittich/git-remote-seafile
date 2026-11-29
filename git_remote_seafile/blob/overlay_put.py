"""The writer of the overlay store's ``put`` (BLOB_FOR_A_PERSON.md draft 11, section 4 rules 1 to 6; BLOB_FORMAT_V1.md): pending file, objects, layer.

This is the first code that writes to a server.  It is the **core of one put**, with every step a request the trail corpus can hold between two steps
(``tools/pending_trails.json``, replayed by ``tests/test_overlay_replay.py``): claim ``seq`` from a fresh read of the store, write the pending file and read it back,
prove the listing fresh (the witness), put each object (0.11's ``Store.put``: presence, upload, read-back), write the layer, **list it and only then say stored**,
delete the pending file (every copy).  No clock decides anything here: every deadline is judged by a **listed time** of a write-once file (the one deadline rule);
the local clock only decides *when to renew* (``now``), and a wrong one costs a renewal, never a loss.

Not in this slice (the rows of the plan): ``delete``, ``undo``, housekeeping, the cache, bindings and names, the commands.
"""

from __future__ import annotations

import hashlib
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..client import SeafileAPIError
from . import format_v1 as fmt
from . import freshness
from . import overlay as ov
from .store import Store, StoreError


class LostWrite(StoreError):
    """A write was answered and is not in the listing (or is listed at another size): it did not land."""


@dataclass(frozen=True)
class Written:
    path: str
    id: str
    listed: int                 # the earliest listed time of the record's valid copies
    copies: "tuple[str, ...]"   # every name the record is listed under (the original and any ` (n)` copy)
    size: int


@dataclass(frozen=True)
class FileSpec:
    """One file of a put: its store path, where its bytes are, and what a tree entry records."""

    path: str
    source: Path
    mtime_ns: int
    executable: bool = False


@dataclass
class PutResult:
    stored: bool
    layer: "Written | None" = None
    seq: int = 0
    attempts: int = 0
    objects: "list[str]" = field(default_factory=list)
    why: str = ""


def sha256_file(path: Path) -> "tuple[str, int]":
    h, n = hashlib.sha256(), 0
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
            n += len(block)
    return h.hexdigest(), n


def tree_of(specs: "list[tuple[FileSpec, str, int]]", complete: "list[str]") -> "dict[str, Any]":
    """The layer's ``tree`` object per folder, from ``(spec, hash, size)`` rows and the folders the layer is complete for."""
    t: dict[str, dict[str, list]] = {"": {}}
    for c in complete:
        parts = c.split("/")
        for i in range(len(parts)):
            t.setdefault("/".join(parts[:i + 1]), {})
            t["/".join(parts[:i])][parts[i]] = ["d"]
    for spec, digest, size in specs:
        parts = spec.path.split("/")
        for i in range(len(parts) - 1):
            t.setdefault("/".join(parts[:i + 1]), {})
            t["/".join(parts[:i])][parts[i]] = ["d"]
        t["/".join(parts[:-1])][parts[-1]] = ["f", size, spec.mtime_ns, 1 if spec.executable else 0, digest]
    tree = {}
    for folder, ents in t.items():
        if folder == "" and not ents:
            continue
        rows = [[n, "d"] if e == ["d"] else [n, "f", *e[1:]] for n, e in sorted(ents.items(), key=lambda kv: kv[0].encode("utf-8"))]
        tree[folder] = {"mtime_ns": 0, "entries": rows}
    return tree


class OverlayWriter:
    """Writes one overlay ``put`` through a ``Store``'s client.  ``machine`` is the label of this machine (format section 2, rule 7); ``ttl`` the setting
    ``pending-expiry``; ``now`` the local clock (renewal only); ``actor`` a header the test stub reads to hold one actor's request."""

    def __init__(self, store: Store, machine: str, *, ttl: int = 6 * 3600, now: "Callable[[], float]" = time.time, actor: "str | None" = None,
                 renew_after: float = 0.5, token: "Callable[[], str]" = lambda: os.urandom(8).hex()) -> None:
        self.store, self.machine, self.ttl, self.now, self.renew_after, self.token = store, machine, ttl, now, renew_after, token
        self.client = store.client
        self.repo = store.repo_id
        if actor:
            try:
                self.client.session.headers["X-GRS-Actor"] = actor
            except AttributeError:
                pass

    # ---- listing and reading ---------------------------------------------------------------------------------------------------------------------
    def _folder(self, name: str) -> str:
        return f"{self.store.root}/{name}"

    def _entries(self, folder: str) -> "list[dict[str, Any]]":
        return [e for e in (self.client.list_dir_checked(self.repo, self._folder(folder), fresh=True) or [])]

    def read_store(self) -> ov.Store:
        """Every file under ``layers/``, ``pending/``, ``deletes/`` and ``settings/`` through a fresh listing, read and loaded.  (A cache and zip tasks come later.)"""
        files: list[tuple[str, int, bytes]] = []
        for top in fmt.OUR_FOLDERS:
            for e in self._entries(top):
                if e.get("type") == "dir":
                    for f in self._entries(f"{top}/{e['name']}"):
                        if f.get("type") != "dir":
                            files.append(self._read(f"{top}/{e['name']}/{f['name']}", f))
                else:
                    files.append(self._read(f"{top}/{e['name']}", e))
        return ov.load(files)

    def _read(self, rel: str, entry: "dict[str, Any]") -> "tuple[str, int, bytes]":
        data = self.client.get_file_bytes(self.repo, self._folder(rel)) or b""
        return rel, int(entry.get("mtime") or 0), data

    # ---- one write-once record ------------------------------------------------------------------------------------------------------------------
    def write_record(self, kind: str, obj: "dict[str, Any]") -> Written:
        """Upload a record with ``replace=0``, then **list the folder** and take the record's listed time from the listing: the earliest copy of the name whose listed size is
        the size written (a cut body is not there).  Raises ``LostWrite`` when no copy is listed at that size (the write did not land)."""
        path, data, rid = fmt.encode(kind, obj)
        folder, _, name = path.rpartition("/")
        self.client.mkdir_p(self.repo, self._folder(folder))
        try:
            self.client.upload_file(self.repo, self._folder(folder), name, data, replace=False)
        except SeafileAPIError as exc:
            raise StoreError(f"could not write {path}: {exc}") from None
        copies, listed = [], []
        for e in self._entries(folder):
            if e.get("type") == "dir":
                continue
            parsed = fmt.parse_path(f"{folder}/{e['name']}")
            if parsed is not None and parsed[0] == kind and parsed[2] == rid and e.get("size") == len(data):
                copies.append(f"{folder}/{e['name']}")
                listed.append(int(e.get("mtime") or 0))
        if not copies:
            raise LostWrite(f"{path} was written and is not listed at {len(data)} bytes: it did not land")
        return Written(path, rid, min(listed), tuple(copies), len(data))

    def read_back(self, w: Written, kind: str) -> "dict[str, Any]":
        """The record as the server holds it (rule 1: a pending file is read back before its first presence check)."""
        for c in w.copies:
            data = self.client.get_file_bytes(self.repo, self._folder(c))
            if data is None:
                continue
            try:
                k, obj, rid = fmt.decode(c, data)
            except fmt.FormatError:
                continue
            if k == kind and rid == w.id:
                return obj
        raise LostWrite(f"{w.path} is listed and cannot be read back as the record written")

    def delete_copies(self, w: Written) -> None:
        """Delete every listed copy of a record by exact name (the put's pending file; a retried upload leaves a ` (1)`)."""
        for c in w.copies:
            self.client.delete_file_checked(self.repo, self._folder(c))

    # ---- the steps of a put ----------------------------------------------------------------------------------------------------------------------
    def write_pending(self, seq: int, objects: "list[str]", kind: str = "put", tries: int = 3) -> "tuple[Written, int]":
        """Write a pending file and read it back; returns it and its ``expires`` (its earliest listed time plus its ``ttl``).  A write that did not land is written again
        (a new nonce: a lost write leaves nothing to collide with)."""
        for _ in range(tries):
            obj = {"v": 1, "kind": "pending", "nonce": self.token()[:16].ljust(16, "0"), "seq": seq, "ttl": self.ttl, "for": kind, "machine": self.machine,
                   "objects": sorted(set(objects))}
            try:
                w = self.write_record("pending", obj)
                self.read_back(w, "pending")
            except LostWrite:
                continue
            return w, w.listed + self.ttl
        raise StoreError("the pending file would not land after three tries; nothing was uploaded")

    def witness(self, w: Written) -> None:
        """Prove the ``pending/`` listing fresh: the root's entry for ``pending`` must carry the id the folder's own listing sends, and the folder must show the file
        (the pending file *is* the witness: it was written a moment ago).  Raises ``freshness.NotFresh``."""
        root = freshness._root(self.store)
        folder = freshness._child(self.store, root, "pending", "the pending folder")
        if w.path.rpartition("/")[2] not in folder.names():
            raise freshness.NotFresh("the pending folder's listing does not show the pending file written a moment ago: nothing is decided from it")

    def write_layer(self, seq: int, parents: "list[str]", expires: int, complete: "list[str]", tree: "dict[str, Any]") -> Written:
        obj = {"v": 1, "kind": "layer", "seq": seq, "parents": sorted(parents), "expires": expires, "machine": self.machine,
               "complete": sorted(complete), "links": {"skipped": [], "followed": []}, "tree": tree}
        return self.write_record("layer", obj)

    # ---- one put ---------------------------------------------------------------------------------------------------------------------------------
    def put(self, files: "list[FileSpec]", *, complete: "tuple[str, ...]" = (), attempts: int = 3) -> PutResult:
        """Hash, claim, protect, store the objects, write the layer, list it in time, release the pending file.

        A layer listed after the ``expires`` it relied on does not count: the put starts again (a new ``seq`` claim from a fresh read, a new pending file, a presence
        recheck), at most ``attempts`` times; ``stored`` is False and ``why`` says so if none lands in time.
        """
        self.store.check_root(create=True)
        self.store.require_writable()
        hashed = []
        for spec in files:
            digest, size = sha256_file(spec.source)
            hashed.append((spec, digest, size))
        objects = [d for _, d, _ in hashed]
        result = PutResult(stored=False)
        for attempt in range(1, attempts + 1):
            result.attempts = attempt
            st = self.read_store()
            if st.too_new:                                      # a later format: read-only (an unreadable file only stops *freeing*)
                raise StoreError("this store holds a record of a later format (" + ", ".join(sorted(st.too_new_in)) + "); upgrade before writing")
            seq, parents = st.next_seq(), st.tips()
            pending, expires = self.write_pending(seq, objects)
            started = self.now()
            try:
                self.witness(pending)
                for spec, digest, _size in hashed:              # presence, upload, read-back (0.11's put): the pending file already protects them
                    stored = self.store.put(spec.source)
                    if stored.ref.hex != digest:
                        raise StoreError(f"{spec.path} changed while it was being put; nothing was stored, run again")
                if self.now() - started > self.ttl * self.renew_after:        # a long put renews: a new write, its own listed time
                    renewal, expires = self.write_pending(seq, objects)
                    self.delete_copies(pending)
                    pending = renewal
                layer = self.write_layer(seq, parents, expires, list(complete), tree_of(hashed, list(complete)))
            except LostWrite:
                self.delete_copies(pending)
                continue
            if layer.listed > expires:                          # listed late: ignored by every reader; start again
                self.delete_copies(pending)
                continue
            self.delete_copies(pending)
            result.stored, result.layer, result.seq, result.objects = True, layer, seq, objects
            return result
        result.why = "the layer was not listed in time after every try"
        return result
