"""The writer of the overlay store's ``put`` (BLOB_FOR_A_PERSON.md draft 11, section 4 rules 1 to 6; BLOB_FORMAT_V1.md): pending file, objects, layer.

This is the first code that writes to a server.  It is the **core of one put**, with every step a request the trail corpus can hold between two steps
(``tools/pending_trails.json``, replayed by ``tests/test_overlay_replay.py``).  The steps, in order, and the request each makes:

1. plan: hash every file, build the tree, ``encode`` the layer with placeholders (the cap is found **before** anything is written), refuse a duplicate path or a file and a
   folder of one name, normalise names to NFC; ``hidden_history_risk`` (F24);
2. ``read_store``: a fresh listing of every folder and a read of every record; refuse on a later format and on an invalid file under ``layers/`` or ``deletes/``;
   ``seq`` is the largest ``seq`` in any **name**, plus one; ``parents`` are the tips of the valid layers;
3. write a pending file (a ``nonce`` of its own), **list the folder** for its earliest listed time at the written size, read it back (rule 1); delete the previous
   attempt's pending file only now;
4. the witness: root listing (``oid``) -> ``pending/`` shows the file; and the top two shards of ``layers/`` and ``deletes/`` through the same root: a record there that the
   read of step 2 did not see means that read was stale, and the put starts again;
5. **proved presence**: ``blobs/`` and each fan-out folder through the same chain; ``Store.put`` per object with that listing (never its 30-second cache);
6. the pending file is **never renewed**: its ``ttl`` (24 hours, ``settings.LEASE``) is the whole put's time, and every object is read back;
7. before the layer: the deadline is judged by the listed time of the layer, below;
8. write the layer and **list it**: its listed time must be at or before ``expires``; a late layer is ignored by every reader, the put starts again and deletes the late
   layer once the retry lands; a layer reported ok and not listed (or listed at another size) is written again;
9. delete every copy of the pending file; say stored.

The outcome has three states: ``stored``, ``not stored`` and ``unknown`` (a write may have landed: its answer was lost and the folder does not show it yet; the pending file
is **kept** and expires on its own).  Every other failure deletes the put's pending files by exact name.

No clock decides a deadline: every deadline is judged by a **listed time** of a write-once file (the one deadline rule).

Not in this slice (the plan): ``delete``, ``undo``, housekeeping, the cache (``read_store`` reads every record), bindings and names, the commands.
"""

from __future__ import annotations

import errno
import hashlib
import os
import stat
import threading
import sys
import time
import unicodedata
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterable

from ..client import ListedButUnreadableError, SeafileAPIError, _server_reads, TransferAborted
from ..numbering import copy_pattern
from .. import climb
from ..listing import Absent, GONE_FOR_GOOD, if_gone_for_good, Listing, make_again, probe_file, Unknown
from . import format_v1 as fmt, proof
from . import freshness
from . import overlay as ov
from . import batch_put
from . import transfer
from .names import with_store
from .metacache import MetaCache
from .settings import LEASE, TTL_CAP
from .store import SourceChanged, Store, StoreError

DEFAULT_TTL = LEASE                                             # a pending file's ``ttl`` (``settings.LEASE``: not a setting any more, D111)
LARGE_UPLOADS = 4          # large objects in flight at most: more is unmeasured here; ``SFBLOB_WORKERS`` overrides
ZIP_READS = not transfer.switched_off("SFBLOB_NO_ZIP")         # cold record reads by zip task; ``SFBLOB_NO_ZIP=1`` turns them off
ZIP_MIN = 6                                                     # fewer cold files in a folder than this are read one by one: a zip task is three requests and a second listing


class LostWrite(StoreError):
    """A write was answered and is not in the listing (or is listed at another size): it did not land."""

    written: "Written | None" = None                  # what was written, so a cleanup can delete it by exact name though it was never listed


class UnseenWrite(freshness.NotFresh):
    """A write was sent and its folder could not be listed: it may have landed.  Not a ``LostWrite``, which every caller takes for "it is not there" (a put then said "nothing was stored")."""

    written: "Written | None" = None


class _Ledger:
    """Every write this put made that it may have to remove, and the one fact that decides what stays.

    ``pending``: every pending file written, including the placeholder (``listed`` 0) of a write that was answered and never listed; ``late``: layers listed after their ``expires``
    (ignored by every reader, removed on every exit); ``in_flight``: a layer write is under way, its answer not yet known.  ``settle`` is the **one exit rule**."""

    def __init__(self) -> None:
        self.pending: list[Written] = []
        self.late: list[Written] = []
        self.in_flight = False

    def settle(self, writer: "OverlayWriter", outcome: str, uploaded: bool) -> None:
        """Remove what must go; keep what must stay.  A late layer always goes.  When the layer's answer is **unknown** every pending file stays (the layer may land; they expire on
        their own).  When the put **stored**, the pending files go.  Otherwise (not stored) they go too, except that when objects were *uploaded* (or were there before, and an upgrade was
        naming them: nothing else says that they are to have a name) the newest **listed** pending file stays: it names them until it expires, and a placeholder of a lost write is not a lease (P4)."""
        for lw in self.late:
            writer.delete_copies(lw)
        if outcome == "unknown" or self.in_flight:
            return
        keep = next((w for w in reversed(self.pending) if w.listed > 0), None) if outcome != "stored" and uploaded else None
        for w in list(self.pending):
            if w is not keep:
                writer.delete_copies(w, self.pending)


class _Restart(Exception):
    """This attempt cannot go on and the put starts again (its reason is the text)."""


@dataclass(frozen=True)
class Written:
    path: str
    id: str
    listed: int                 # the earliest listed time of the record's valid copies
    copies: "tuple[str, ...]"   # every name the record is listed under (the original and any ` (n)` copy)
    size: int
    sf_id: str = ""             # the server's id of the file (equal ids are equal bytes: F8), for the cache


@dataclass(frozen=True)
class FileSpec:
    """One file of a put: its store path, where its bytes are, and what a tree entry records."""

    path: str
    source: "Path | None"
    mtime_ns: int
    executable: bool = False
    digest: "str | None" = None          # an object the store already holds (``migrate``): named by hash and size, nothing to read, hash or upload
    size: "int | None" = None


@dataclass
class PutResult:
    outcome: str = "not stored"          # stored | not stored | unknown
    layer: "Written | None" = None
    seq: int = 0
    attempts: int = 0
    objects: "list[str]" = field(default_factory=list)
    why: str = ""
    restarts: "list[str]" = field(default_factory=list)       # the reason of each restart: late, lost, stale, renewal lapsed
    notes: "list[str]" = field(default_factory=list)
    hidden_by: "list[str]" = field(default_factory=list)      # delete records newer than the layer that hide some of its paths (it landed hidden: draft section 7)

    @property
    def stored(self) -> bool:
        return self.outcome == "stored"

    def as_json(self) -> "dict[str, Any]":
        return {"schema": 1, "outcome": self.outcome, "layer": self.layer.id if self.layer else None, "seq": self.seq, "attempts": self.attempts,
                "restarts": self.restarts, "why": self.why, "notes": self.notes, "landed_hidden_by": self.hidden_by}


def _open_regular_ro(path: Path) -> Any:
    """Open *path* for reading only if it is a regular file, without following symlinks or blocking on FIFOs."""
    if os.name == "nt":
        if os.path.islink(path) or not stat.S_ISREG(os.lstat(path).st_mode):
            raise OSError(errno.EINVAL, "not a regular file", str(path))
        return open(path, "rb")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "not a regular file", str(path))
        return os.fdopen(fd, "rb")
    except (OSError, ValueError):
        os.close(fd)
        raise


def sha256_file(path: Path) -> "tuple[str, int]":
    h, n = hashlib.sha256(), 0
    with _open_regular_ro(path) as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
            n += len(block)
    return h.hexdigest(), n


def _refuse_to_cover_newer_work(st: "ov.Store", since: int, seq: int, complete: "list[str]", tree: "dict[str, Any]") -> None:
    """A put that starts again because its layer was late or lost takes a new, higher ``seq``: hours later that put it above everything done meanwhile, and hid it (W381, W665).
    Raises when the store would read otherwise with the layer at *seq* than with it where the put first claimed it (*since*): another's file replaced, or hidden by a folder this
    put is complete for, or by a file where a folder was; a deleted path back; or a path hidden that an ``undo`` brought back meanwhile."""
    def with_ours(at: int) -> "dict[str, str]":
        ours = ov.Rec("layer", "0" * 64, {"seq": at, "parents": [], "expires": 1, "complete": complete, "tree": tree}, 0, "")          # before any other of its number: that one came meanwhile
        return replace(st, layers=[*st.layers, ours]).view()

    then, now = with_ours(since), with_ours(seq)
    covered = {path for path in then.keys() | now.keys() if then.get(path) != now.get(path)}
    shown, before = st.view(), replace(st, undos=[u for u in st.undos if u.obj["seq"] < since]).view()
    covered |= {path for path, digest in shown.items() if before.get(path) != digest and now.get(path) != digest}
    if covered:
        raise StoreError(f"not stored: while this put was starting again, others put, deleted or brought back {len(covered)} of the files it would replace or hide (first: {sorted(covered)[0]}), "
                         "and storing it now would cover their newer work; run put again if yours should replace it")


def tree_of(specs: "list[tuple[FileSpec, str, int]]", complete: "list[str]", folders: "dict[str, int] | None" = None) -> "dict[str, Any]":
    """The layer's ``tree`` object per folder from ``(spec, hash, size)`` rows, the folders the layer is complete for and the *folders* it read (path -> mtime_ns; empty ones too).  A duplicate path, or a file and a folder of one name,
    raises ``StoreError`` here, before anything is written."""
    t: dict[str, dict[str, list]] = {"": {}}
    files: set[str] = set()
    times = folders or {}
    for c in (*complete, *(f for f in times if f)):
        parts = c.split("/")
        for i in range(len(parts)):
            t.setdefault("/".join(parts[:i + 1]), {})
            t["/".join(parts[:i])][parts[i]] = ["d"]
    for spec, digest, size in specs:
        if spec.path in files:
            raise StoreError(f"{spec.path} is named twice in one put")
        files.add(spec.path)
        if spec.path in times:
            raise StoreError(f"{spec.path} is a file and a folder in one put")
        parts = spec.path.split("/")
        for i in range(len(parts) - 1):
            t.setdefault("/".join(parts[:i + 1]), {})
            parent = "/".join(parts[:i])
            if t[parent].get(parts[i]) not in (None, ["d"]):
                raise StoreError(f"{'/'.join(parts[:i + 1])} is a file and a folder in one put")
            t[parent][parts[i]] = ["d"]
        parent = "/".join(parts[:-1])
        if t[parent].get(parts[-1]) == ["d"] or spec.path in t:
            raise StoreError(f"{spec.path} is a file and a folder in one put")
        t[parent][parts[-1]] = ["f", size, spec.mtime_ns, 1 if spec.executable else 0, digest]
    tree = {}
    for folder, ents in t.items():
        if folder == "" and not ents:
            continue
        rows = [[n, "d"] if e == ["d"] else [n, "f", *e[1:]] for n, e in sorted(ents.items(), key=lambda kv: kv[0].encode("utf-8"))]
        tree[folder] = {"mtime_ns": times.get(folder, 0), "entries": rows}
    return tree


def _largest_folders(specs: "list[tuple[FileSpec, str, int]]", n: int = 3) -> str:
    counts: dict[str, int] = {}
    for spec, _, _ in specs:
        top = spec.path.split("/", 1)[0] if "/" in spec.path else spec.path
        counts[top] = counts.get(top, 0) + 1
    return ", ".join(f"{k} ({v} file{'' if v == 1 else 's'})" for k, v in sorted(counts.items(), key=lambda kv: -kv[1])[:n])


class OverlayWriter:
    """Writes one overlay ``put`` through a ``Store``'s client.  ``machine`` is the label of this machine (format section 2, rule 7); ``ttl`` the setting
    ``ttl`` the pending file's lease (``None``: 24 hours, ``settings.LEASE``; **never renewed**, round 22); ``now`` the local clock (the housekeeper's sanity checks); ``actor`` a header
    the test stub reads to hold one actor's request."""

    def __init__(self, store: Store, machine: str, *, ttl: "int | None" = None, now: "Callable[[], float]" = time.time, actor: "str | None" = None,
                 token: "Callable[[], str]" = lambda: os.urandom(8).hex(), cache: "MetaCache | None" = None) -> None:
        self.store, self.machine, self.ttl, self.now, self.token = store, machine, ttl, now, token
        store.overlay_writer = True                     # the overlay's writer may put into a locked store (``store.LOCK``)
        self._risk: "bool | None" = None
        self.cache = cache                                      # record bodies by file id, folder listings by id: a convenience, every decision is re-proved
        self.last_root: "freshness.Shown | None" = None      # the root listing that showed this writer's newest witnessed pending file
        self.last_pending: "Written | None" = None             # ... and that file
        self._zip: "transfer.Zip | None" = None                  # the zip reader of this writer (its ceilings and whether the server refused it last for the whole session)
        self._zipped: "dict[tuple[str, object, object], bytes]" = {}      # bodies a zip task returned, by (path, listed size), taken by ``_read`` in place of one request each
        self._held: "list[tuple[str, str | None, int, bytes]]" = []       # bodies read cold and decoded, not yet in the cache: admitted when their folder is listed again and is unchanged
        self._bodies: "dict[tuple[str, object, object], bytes]" = {}   # record bodies this writer has read, by (path, listed size): the after-read and a retry read only what is new
        self._pending_listing: "freshness.Listing | None" = None   # the ``pending/`` listing the witness proved through ``last_root`` (reused by the stale-read check, D77)
        self.hasher: "Callable[[list[Path]], dict[str, tuple[str, int]]] | None" = None    # the sources' hashes, with a cache of what cannot have changed (BACKLOG 11n); ``None``: read every file
        self.notes: "list[str]" = []                          # what the person should be told after the put
        self._said_no_layers = False
        self.new_objects: "dict[str, int]" = {}               # digest -> size of what this put found absent and stored
        self.status: "Callable[[str], None]" = lambda _text: None      # what the put is doing now, for a progress line
        self._stored_layers: "frozenset[str]" = frozenset()          # the layers this writer stored
        self._seen_blobs: "freshness.Listing | None" = None          # ``blobs/`` as last listed for a presence proof, and what each fan-out folder held under which id (``_require_objects``)
        self._seen_folders: "dict[str, tuple[str | None, dict[str, int]]]" = {}
        self._after_root: "freshness.Shown | None" = None          # the root that showed the layer this put wrote
        self.uploaded = False                                  # this put uploaded at least one object
        self.batch_attempted: "list[str]" = []                 # the digests the last batched upload tried (round 12, F4)
        self._missing: "dict[str, dict[str, Any]]" = {}        # the entries of the names the newest ``stale_reads`` found that the read did not see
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

    def _listing(self, folder: str) -> "Listing | None":
        listing = self.client.list_dir_listing(self.repo, self._folder(folder), fresh=True)
        if listing is None:          # one "not found" must not read as an empty store, or a pending folder with nothing in it
            self.store.require_gone(self._folder(folder))
        return listing

    def _entries(self, folder: str) -> "list[dict[str, Any]]":
        listing = self._listing(folder)
        return [] if listing is None else list(listing.entries)

    def _entries_after(self, folder: str, name: str) -> "list[dict[str, Any]]":
        """The folder a file was just sent to.  One "not found" for it is asked again, and then it is a write that cannot be seen (``UnseenWrite``): the file may be there."""
        for _look in range(2):
            try:
                return self._entries(folder)
            except freshness.NotFresh as exc:
                why = str(exc)
        raise UnseenWrite(f"{folder}/{name} was written and its folder could not be listed: {why}")

    def _hidden_risk(self) -> bool:
        """Whether this account may not see the whole library (a Pro non-owner: F24); asked once per writer."""
        if self._risk is None:
            self._risk = bool(self.client.hidden_history_risk(self.repo, "objects", lost_raises=True)) if hasattr(self.client, "hidden_history_risk") else False
        return self._risk

    def _folder_entries(self, rel: str, wanted: "str | None", ids: "dict[str, str | None]", use_cache: bool, listed: bool = False) -> "list[dict[str, Any]]":
        """The entries of ``<root>/<rel>`` and, in *ids*, the id they carry.  With the cache: the id the **parent's entry gave** (*wanted*) finds a stored listing and costs no request; a
        listing fetched is stored only when its own ``oid`` header equals *wanted* (the chain proved it).  A folder the cache may not hold (``blobs/``, ``gc/``) is always fetched."""
        if use_cache and self.cache is not None and wanted:
            hit = self.cache.dir(rel, wanted)
            if hit is not None:
                ids[rel] = wanted
                return hit
        listing = self._listing(rel)
        if listing is None and listed:          # the parent listed it: not an empty folder (scan G1: "verified 0 objects", exit 0)
            raise freshness.NotFresh(f"{rel} was listed a moment ago and is gone; nothing is decided from it (run it again)")
        ids[rel] = listing.oid if listing is not None else None
        entries = [] if listing is None else list(listing.entries)
        if use_cache and self.cache is not None and listing is not None and wanted and listing.oid == wanted:
            self.cache.put_dir(rel, wanted, entries)
        return entries

    def _layers_known(self) -> "frozenset[str]":
        """The layers that must still be listed: what this machine remembers, and what this very command stored, which needs no cache (one that is locked remembers nothing)."""
        return frozenset(self.cache.seen_layers()[1] if self.cache is not None else ()) | self._stored_layers

    def read_store(self, *, dirs: bool = True) -> ov.Store:
        """Every file under ``layers/``, ``pending/``, ``deletes/`` and ``settings/``, read and loaded.  Listings are fresh; with a cache a folder whose id the **root listing** gives is
        taken from it when stored, and record bodies come from it by file id.  *dirs* ``False`` (the housekeeper, which decides to free) lists every folder."""
        files: list[tuple[str, int, bytes]] = []
        self._held = []
        ids: "dict[str, str | None]" = {}                                # the id of every folder this read listed: the witness root is compared with them
        use_cache = dirs and self.cache is not None and not self._hidden_risk()        # a Pro non-owner's stripped listing carries the owner's id (F24): never cached
        root = self._listing("") if dirs else None          # asked first: a folder it does not list costs no request, and one it lists is never read as empty.  The housekeeper (not *dirs*) lists every folder
        root_entries: "dict[str, dict[str, Any]]" = {str(e.get("name")): e for e in (root.entries if root is not None else ())}
        seen_before = self._layers_known()
        for top in fmt.READ_ORDER:
            if dirs and top not in root_entries:
                ids[top] = None                                          # the root does not list it: no request for a folder that is not there
                continue
            top_entries = self._folder_entries(top, (root_entries.get(top) or {}).get("id"), ids, use_cache, listed=dirs)
            for e in top_entries:
                if e.get("type") == "dir":
                    inner_entries = self._folder_entries(f"{top}/{e['name']}", e.get("id"), ids, use_cache, listed=True)
                    self._prefetch(f"{top}/{e['name']}", inner_entries)
                    if ids.get(f"{top}/{e['name']}") != e.get("id"):
                        ids[top] = None                                  # the shard's listing is not the folder its parent named (a replica that lags, or a write between the two requests): the parent's id proves nothing about it
                    for f in inner_entries:
                        if f.get("type") != "dir":
                            got = self._read(f"{top}/{e['name']}/{f['name']}", f)
                            if got is not None:
                                files.append(got)
                        else:                                            # files only: a folder inside a shard is counted as an invalid file
                            files.append((f"{top}/{e['name']}/{f['name']}", int(f.get("mtime") or 0), b""))
                    self._admit_held(f"{top}/{e['name']}", ids.get(f"{top}/{e['name']}"))
                else:
                    got = self._read(f"{top}/{e['name']}", e)
                    if got is not None:
                        files.append(got)
            self._admit_held(top, ids.get(top))
        if not files:          # nothing at all: a store with nothing in it, or a store that is not there (removed, renamed), which is not "empty"
            self.store.check_root(create=False)
        st = ov.load(files)
        st.files, st.folder_ids, st.layers_seen = files, ids, seen_before
        if self.cache is not None:
            self.cache.note_layers({x.id for x in st.valid_layers()})
        self._warn_if_layers_are_gone(st)
        return st

    def _warn_if_layers_are_gone(self, st: ov.Store) -> None:
        """Records and objects and not one layer: ``layers/`` was moved or deleted in the web interface, and a machine new to the store read it as empty (W398).  Said, never refused:
        a 0.11 store whose first ``put`` stopped looks the same.  A machine that remembers layers has the guard of ``put`` instead."""
        if self._said_no_layers or st.layers or st.pending or st.layers_seen or not (st.deletes or st.setting("origin")):
            return
        if any(path.startswith("layers/") for path, _, _ in st.invalid_files) or st.lost_layers():
            return
        blobs = self.store.list_folder(f"{self.store.root}/blobs")
        if blobs is None or not blobs.entries:
            return
        self._said_no_layers = True
        sys.stderr.write("Warning: this store has records and stored objects but lists no layer, so it reads as empty: was its `layers` folder moved or deleted in the web "
                                    "interface? Restore it from the library's trash before putting anything (a store from 0.11 is read after "
                         f"`{with_store('sfblob upgrade', self.store.typed_store)}`).\n")

    def _prefetch(self, folder: str, entries: "Iterable[dict[str, Any]]") -> None:
        """Cold record reads by zip (cache stage 2): the files of *folder* whose bodies neither this writer nor the cache has, **when there are at least ``ZIP_MIN`` of them**, come in zip tasks
        of up to 80 names instead of two requests each.  What a task does not return is read singly by ``_read`` as before; nothing here decides what a missing file means."""
        if not ZIP_READS or not hasattr(self.client, "zip_task"):
            return
        self._zipped = {}                                  # what one folder's tasks returned is used by that folder's reads only
        cold: "list[tuple[str, int]]" = []
        ids: "dict[str, Any]" = {}
        for e in entries:
            size = e.get("size")
            if e.get("type") == "dir" or not isinstance(size, int) or fmt.parse_path(f"{folder}/{e['name']}") is None:
                continue
            rel = f"{folder}/{e['name']}"
            if (rel, e.get("id"), size) in self._bodies:
                continue
            if self.cache is not None and self.cache.body(e.get("id"), size) is not None:
                continue
            cold.append((str(e["name"]), size))
            ids[str(e["name"])] = e.get("id")
        if len(cold) < ZIP_MIN:
            return
        if self._zip is None:
            self._zip = transfer.Zip(self.client)
        if not self._zip.usable:
            return
        try:
            got = self._zip.fetch(self.repo, self._folder(folder), cold)
        except SeafileAPIError:
            return                                          # a transfer that broke: every file is read by itself
        for name, data in got.items():
            self._zipped[(f"{folder}/{name}", ids.get(name), len(data))] = data

    def _admit_held(self, rel: str, oid: "str | None") -> None:
        """Admit the record bodies read from folder *rel* to the cache, **only if** the folder, listed again now, still has the ``oid`` it had when their ids were read: an unchanged ``oid`` proves no file
        in it was replaced in between, so a body is under the id its own listing gave (a file swapped after the listing would otherwise cache its new bytes under the old id: Gemini's repro, round 29).
        One listing per folder that had cold reads.  Bodies of other folders wait; a read that never admits them (a held restart, a too-new check) simply does not cache."""
        mine = [h for h in self._held if h[0] == rel]
        if not mine:
            return
        self._held = [h for h in self._held if h[0] != rel]
        if self.cache is None or not oid:
            return
        again = self._listing(rel)
        if again is not None and again.oid == oid:
            for _, sf_id, size, data in mine:
                self.cache.put_body(sf_id, size, data)

    def _read(self, rel: str, entry: "dict[str, Any]") -> "tuple[str, int, bytes] | None":
        """The file as listed.  ``None`` only for a **pending** file that is gone (its writer deleted it between the listing and this read, round 20, D79): a vanished file is not a corrupt one.
        A listed layer, delete or setting is permanent: one that cannot be read makes the whole read incomplete (``NotFresh``), because leaving it out lets what it keeps be deleted
        .  Every reader of the records comes through here."""
        size = entry.get("size")
        key = (rel, entry.get("id"), size)                   # the file id too: another file under the name is another body
        data = self._bodies.get(key) if isinstance(size, int) else None
        if data is None and isinstance(size, int):
            data = self._zipped.pop(key, None)                 # by a zip task (``_prefetch``)
            if data is not None:
                try:
                    fmt.decode(rel, data)
                except fmt.TooNew:
                    data = None                                # a later format is judged before its id: read the file by itself, so that what is kept is the file's own bytes
                except fmt.FormatError:
                    data = None                                # a member that is not the record: read the file by itself, which judges it
                else:
                    self._bodies[key] = data
                    if self.cache is not None:
                        self._held.append((rel.rpartition("/")[0], entry.get("id"), size, data))
                    return rel, int(entry.get("mtime") or 0), data
        if data is None and self.cache is not None:
            data = self.cache.body(entry.get("id"), size)    # the same file id and size are the same bytes (F8); it was admitted only after it decoded as a record
        if data is None:
            ans = probe_file(self.client, self.repo, self._folder(rel), max_bytes=fmt.MAX_COMPRESSED)
            if isinstance(ans, Unknown):
                if isinstance(ans.error, ListedButUnreadableError):          # one "not found": a pending file read as gone would leave its objects unprotected
                    raise freshness.NotFresh(f"{ans.reason}") from None
                raise ans.error or SeafileAPIError(ans.reason)
            if isinstance(ans, Absent):
                if rel.startswith("pending/"):
                    return None
                raise freshness.NotFresh(f"{rel} is listed and cannot be read: nothing is decided from a read with a record missing (run it again; if it stays, `status` and the server's logs say why)")
            data = ans.value
            if isinstance(size, int) and len(data) != size:     # a cut or stale transfer is not the file's content: never judged, never repaired away
                raise freshness.NotFresh(f"{rel} came back as {len(data)} bytes where {size} are listed: the transfer was cut or the listing is old; run it again")
            if isinstance(size, int):
                self._bodies[key] = data                    # a record is write-once and named by its own hash: the same name at the same size is the same bytes
                if self.cache is not None:
                    try:
                        fmt.decode(rel, data)
                    except fmt.FormatError:
                        pass                                # not a valid record (or a later format): never cached
                    else:
                        self._held.append((rel.rpartition("/")[0], entry.get("id"), size, data))          # cached only once the folder is seen unchanged (``_admit_held``)
        else:
            if isinstance(size, int):
                self._bodies[key] = data
        return rel, int(entry.get("mtime") or 0), data

    # ---- one write-once record ------------------------------------------------------------------------------------------------------------------
    def write_record(self, kind: str, obj: "dict[str, Any]") -> Written:
        """Upload a record with ``replace=0``, then **list the folder** and take the record's listed time from the listing: the earliest copy of the name whose listed size is
        the size written (a cut body is not there, and a cut copy of **our own** record is deleted by exact name).  An error from the upload does not end it: the folder is
        listed first (F28: the write may have landed and its answer been lost).  Raises ``LostWrite`` when no copy is listed at that size."""
        path, data, rid = fmt.encode(kind, obj)
        folder, _, name = path.rpartition("/")
        self.client.mkdir_p(self.repo, self._folder(folder))
        error: "SeafileAPIError | None" = None
        try:
            self.client.upload_file(self.repo, self._folder(folder), name, data, replace=False)
        except SeafileAPIError as exc:
            error = exc
        copies, listed, cut = [], [], []
        sf_id = ""
        try:
            entries = self._entries_after(folder, name)
        except UnseenWrite as unseen:
            unseen.written = Written(path, rid, 0, (path,), len(data))
            raise
        for e in entries:
            if e.get("type") == "dir":
                continue
            parsed = fmt.parse_path(f"{folder}/{e['name']}")
            if parsed is None or parsed[0] != kind or parsed[2] != rid:
                continue
            if e.get("size") == len(data):
                copies.append(f"{folder}/{e['name']}")
                listed.append(int(e.get("mtime") or 0))
                sf_id = sf_id or str(e.get("id") or "")
            else:
                cut.append(f"{folder}/{e['name']}")
        for c in cut:                                   # our own record, cut by a proxy: it is invalid for every reader and it stops freeing
            self.client.remove_leftover(self.repo, self._folder(c), file_only=True)          # one that stays is counted by the next read
        if not copies:
            if error is not None:
                raise StoreError(f"could not write {path}: {error}") from None
            lost = LostWrite(f"{path} was written and is not listed at {len(data)} bytes: it did not land")
            lost.written = Written(path, rid, 0, (path,), len(data))
            raise lost
        if self.cache is not None and not self.store.verify_by_download and kind in ("layer", "delete", "undo", "setting") and len(copies) == 1 and not cut:      # beside another copy the id may be that copy's; over http the bytes there are not proved
            self.cache.put_body(sf_id, len(data), data)              # our own record: the next command on this machine does not download it
        return Written(path, rid, min(listed), tuple(copies), len(data), sf_id)

    def write_named(self, folder: str, name: str, data: bytes) -> Written:
        """Write a file that is not a v1 record (a run file, a done file) the way a record is written: upload with ``replace=0``, **list the folder** and require the name (or a
        ` (n)` copy of it) at the written size; its listed time is the earliest copy's.  Raises ``LostWrite`` when it is not there."""
        self.client.mkdir_p(self.repo, self._folder(folder))
        try:
            self.client.upload_file(self.repo, self._folder(folder), name, data, replace=False)
        except SeafileAPIError as exc:
            error: "SeafileAPIError | None" = exc
        else:
            error = None
        copy = copy_pattern(name)                                          # the name or a copy the server numbered (``numbering``: a dotfile or a name with no dot too)
        copies, listed = [], []
        for e in self._entries_after(folder, name):
            if e.get("type") != "dir" and copy.match(str(e.get("name", ""))) and e.get("size") == len(data):
                copies.append(f"{folder}/{e['name']}")
                listed.append(int(e.get("mtime") or 0))
        if not copies:
            if error is not None:
                raise StoreError(f"could not write {folder}/{name}: {error}") from None
            raise LostWrite(f"{folder}/{name} was written and is not listed at {len(data)} bytes: it did not land")
        return Written(f"{folder}/{name}", hashlib.sha256(data).hexdigest(), min(listed), tuple(copies), len(data))

    def read_back(self, w: Written, kind: str) -> "dict[str, Any]":
        """The record as the server holds it (rule 1: a pending file is read back before its first presence check)."""
        for c in w.copies:
            data = self.client.get_file_bytes(self.repo, self._folder(c), max_bytes=fmt.MAX_COMPRESSED)
            if data is None:
                continue
            try:
                k, obj, rid = fmt.decode(c, data)
            except fmt.FormatError:
                continue
            if k == kind and rid == w.id:
                return obj
        raise LostWrite(f"{w.path} is listed and cannot be read back as the record written")

    def delete_copies(self, w: "Written | None", written: "list[Written] | None" = None) -> None:
        """Delete every listed copy of a record by exact name (the put's pending file; a retried upload leaves a ` (1)`).  A name that is gone is harmless.  With *written*
        the file is also taken out of that list, so the cleanup at the end does not list and delete it a second time."""
        if w is None:
            return
        for c in w.copies:
            self.client.remove_leftover(self.repo, self._folder(c), file_only=True)
        if written is not None:
            written[:] = [x for x in written if x is not w]

    # ---- the steps of a put ----------------------------------------------------------------------------------------------------------------------
    def write_pending(self, seq: int, objects: "list[str]", ttl: int, kind: str = "put", tries: int = 3, written: "list[Written] | None" = None) -> "tuple[Written, int]":
        """Write a pending file, list it, read it back; returns it and its ``expires`` (its earliest listed time plus its ``ttl``).  A write that did not land, or that
        reads back wrong, is written again with a new nonce; the file that read back wrong is deleted by exact name once a readable one is read back."""
        broken: list[Written] = []
        for _ in range(tries):
            obj = {"v": 1, "kind": "pending", "nonce": self.token()[:16].ljust(16, "0"), "seq": seq, "ttl": ttl, "for": kind, "machine": self.machine,
                   "objects": sorted(set(objects))}
            try:
                w = self.write_record("pending", obj)
            except (LostWrite, UnseenWrite) as exc:          # a pending file alone is written again though it may be there: two leases do no harm
                if written is not None and exc.written is not None:
                    written.append(exc.written)           # it may be on the server unlisted: the cleanup deletes it by exact name
                continue
            if written is not None:
                written.append(w)
            try:
                self.read_back(w, "pending")
            except LostWrite:
                broken.append(w)
                continue
            for b in broken:
                self.delete_copies(b, written)                       # a file that did not read back is not a lease: it leaves the ledger too
            return w, w.listed + ttl
        raise StoreError("the pending file would not land after three tries")

    def unproved_root(self) -> freshness.Listing:
        """A root listing for a caller that has no witness of its own (a test, a report).  **A put never calls it after its witness**: the one root listing that showed the
        pending file is the root every later decision descends from (PROTOCOL I9; round 18 D33: three roots were three witnesses and two of them witnessed nothing)."""
        return freshness._root(self.store)

    def witness(self, w: Written, tries: int = proof.STALL_TRIES) -> freshness.Shown:
        """Prove the ``pending/`` listing fresh: the root's entry for ``pending`` must carry the id the folder's own listing sends, and the folder must show the file
        (any copy of it: the pending file *is* the witness).  **Returns the root listing that showed it**: ``stale_reads`` and ``proved_presence`` descend from that root
        and from no other.  Raises ``freshness.NotFresh``.  *tries* is 1 for a caller that tries again itself (W634)."""
        mine = {c.rpartition("/")[2] for c in w.copies}

        def show() -> freshness.Shown:                       # another writer may change the folder between the two requests, or a replica lag: the root is taken again
            root = freshness.Shown(self.unproved_root())
            folder = freshness.require_shown(self.store, root, "pending", lambda n: n in mine,
                                             "the pending folder's listing does not show the pending file written a moment ago: nothing is decided from it")
            self.last_root, self.last_pending, self._pending_listing = root, w, folder
            return root

        return proof.again(show, tries)

    def root_nobody_proved(self, _tries: int = 1) -> freshness.Shown:
        """The root as it is listed, called shown though it shows nothing of ours: **only** for a server that takes no file, where nothing can be proved and nothing is written or deleted
        after it (``cli_put._objects_listed``, which says so to the person)."""
        return freshness.Shown(self.unproved_root())

    def records_missed(self, st: ov.Store, root: "freshness.Shown", own: "frozenset[str]") -> "list[str]":
        """``stale_reads``, without the records of puts that only look (``for: "undo"``): two machines that put the same files at the same time took each other's for a put under way."""
        names = self.stale_reads(st, root, own=own)
        if not names or any(not n.startswith("pending/") for n in names):
            return names
        read = {pf.path: pf.obj["for"] for pf in self._with_missing(st).pending}
        return [n for n in names if n in read and read[n] != "undo" or n not in read and self._still_listed(n)]

    def _still_listed(self, path: str) -> bool:
        folder, _, name = path.rpartition("/")
        return any(e.get("name") == name for e in self._entries_after(folder, name))

    def descend(self, fn: "Callable[[freshness.Shown], Any]", root: "freshness.Shown | None" = None) -> Any:
        """Run *fn* on the root that showed the pending file.  When a folder under it no longer matches its entry (**another actor wrote** between the root and that listing, or a
        replica lags) the root is taken again, and it must again show the pending file (PROTOCOL I9: any such root is a witness); after ``proof.STALL_TRIES`` the put fails closed.
        The one-root rule alone made two honest writers fail each other."""
        root = root if root is not None else self.last_root
        assert root is not None and self.last_pending is not None
        pending, current = self.last_pending, [root]
        return proof.again(lambda: fn(current.pop() if current else self.witness(pending, 1)))

    def stale_reads(self, st: ov.Store, root: "freshness.Shown", folders: "tuple[str, ...]" = ("pending", "layers", "deletes", "settings"),
                    all_shards: bool = False, own: "frozenset[str]" = frozenset(), proved: "dict[str, freshness.Listing] | None" = None) -> "list[str]":
        """Names in these folders, listed **through the root that showed the pending file** (or run file), that the read of ``st`` did not see: the read was stale (the claim of
        ``seq`` and the ``parents`` came from it).  An empty list is a fresh read.

        The read kept the id of every folder it listed.  A folder whose entry in the proved root carries the same id has not changed since,
        so it is not listed again; one whose id differs is listed (proved against its parent), and so is each shard whose id differs, **in any shard** (the top-two-shards window of
        round 20 missed a layer a long put claimed early: Opus P2).  A read without ids (a ``Store`` built by hand) lists the top two shards, or every shard with *all_shards*.
        The entries of the names found are kept in ``self._missing`` (a restart or the after-read reads their bodies).  *proved*: listings the caller has already proved through this very
        root, by folder (``layers``, ``layers/3``); they are not asked for again."""
        proved = dict(proved or {})
        if root is self.last_root and self._pending_listing is not None:
            proved["pending"] = self._pending_listing                       # the witness proved it through this very root (D77)
        known = {x.id for x in (*st.layers, *st.deletes, *st.undos, *st.pending, *st.settings)}
        unreadable = {path for path, _, _ in st.invalid_files}                  # seen, and counting for no reader: not a record the read missed
        known |= own                                                            # this put's own pending files (the claim's read was taken before they were written)
        ids = st.folder_ids
        missing: list[str] = []
        self._missing = {}

        def note(top: str, e: "dict[str, Any]", shard: "str | None" = None) -> None:
            path = f"{top}/{shard}/{e['name']}" if shard is not None else f"{top}/{e['name']}"
            parsed = fmt.parse_path(path)
            if path not in unreadable and (parsed is None and fmt.is_ours(path) or parsed is not None and parsed[2] not in known):
                missing.append(path)                                   # a name the read did not see, even one that is not a record
                self._missing[path] = e

        for top in folders:
            top_entry = root.entry(top)
            if top_entry is None:
                continue
            if ids is not None and ids.get(top) is not None and ids[top] == top_entry.get("id"):
                continue                                               # the same folder the read listed: nothing in it changed since
            listing = proved.get(top) or freshness._child(self.store, root, top, f"the {top} folder")
            shards = sorted((str(e["name"]) for e in listing.entries if e.get("type") == "dir" and str(e["name"]).isdigit()), key=int)
            if ids is None:
                scan = shards if all_shards else shards[-2:]
            else:
                scan = [x for x in shards if ids.get(f"{top}/{x}") is None or ids[f"{top}/{x}"] != (listing.entry(x) or {}).get("id")]
            for shard in scan:
                inner = proved.get(f"{top}/{shard}") or freshness._child(self.store, listing, shard, f"{top}/{shard}")
                for e in inner.entries:
                    note(top, e, shard)
            for e in listing.entries:                              # a flat folder (pending/, settings/): the files are in the listing itself
                if e.get("type") != "dir":
                    note(top, e)
        return missing

    def proved_presence(self, objects: "list[str]", root: "freshness.Shown", folders: "dict[str, dict[str, int]] | None" = None,
                        listed: "dict[str, dict[str, dict[str, Any]]] | None" = None) -> "dict[str, int]":
        """The listed size of every object of these hashes that is in the store, from ``blobs/`` and each fan-out folder **proved fresh through the root that showed the
        pending file** (never the 30-second cache of ``Store.put``).  A folder that is not there holds nothing."""
        if not objects:
            return {}                                                       # nothing to ask: no listing of ``blobs/``
        if root.entry("blobs") is None:
            return {}
        blobs = self._seen_blobs = self._blobs_folder(root)
        folders = {} if folders is None else folders
        out: dict[str, int] = {}
        todo: "list[str]" = []
        for xx in sorted({h[:2] for h in objects}):
            if xx in folders:                       # a folder already proved (one proof per folder, not one per caller)
                out.update(folders[xx])
            elif blobs.entry(xx) is not None:
                todo.append(xx)
            else:
                folders[xx] = {}                    # no request: it must not go through the ramp

        def look(xx: str) -> "tuple[dict[str, Any], ...] | freshness.NotFresh":
            try:
                return freshness._child(self.store, blobs, xx, f"the fan-out folder {xx}").entries
            except freshness.NotFresh as exc:       # the others are still listed and kept: only this one is asked again
                return exc

        moved: "freshness.NotFresh | None" = None
        for xx, entries in zip(todo, _server_reads(todo, look), strict=True):          # a few listings at a time, adaptively (BACKLOG 11m)
            if isinstance(entries, freshness.NotFresh):
                moved = entries
                continue
            sizes: dict[str, int] = {}
            if listed is not None:
                listed[xx] = {str(e.get("name")): e for e in entries if e.get("type") != "dir"}
            for e in entries:
                if e.get("type") != "dir" and isinstance(e.get("size"), int) and isinstance(e.get("name"), str):
                    sizes[e["name"]] = e["size"]
            folders[xx] = sizes
            out.update(sizes)
            self._seen_folders[xx] = ((blobs.entry(xx) or {}).get("id"), sizes)
        if moved is not None:
            raise moved
        return out

    def presence_by_folder(self, objects: "list[str]", root: "freshness.Shown | None" = None, listed: "dict[str, dict[str, dict[str, Any]]] | None" = None) -> "dict[str, int]":
        """``proved_presence`` for a put: **each fan-out folder through any root that shows the pending file** (PROTOCOL I9: every such root is a witness, and each is newer than that file).
        A folder another writer changed is listed again under a new witnessed root; the ones already proved stay (round 33, Opus B2: one root for ~170 folders made two machines' puts fail
        each other).  Gives up after ``proof.STALL_TRIES`` roots in a row that proved nothing more."""
        root = root if root is not None else self.last_root
        pending = self.last_pending
        assert root is not None and pending is not None
        return self.presence_folder_by_folder(objects, root, lambda: self.witness(pending, 1), listed,
                                              gave_up="the store kept changing while this put checked it: nothing was stored; run it again")

    def presence_folder_by_folder(self, objects: "list[str]", root: "freshness.Shown", new_root: "Callable[[], freshness.Shown]",
                                  listed: "dict[str, dict[str, dict[str, Any]]] | None" = None, folders: "dict[str, dict[str, int]] | None" = None, *, gave_up: str) -> "dict[str, int]":
        """``proved_presence`` where each fan-out folder may come through its own root, **every one from *new_root*, which must show the caller's witness** (specs HOUSEKEEPING_PROOF.md
        section 2: an object folder answers about its own objects only).  Gives up after ``proof.STALL_TRIES`` roots in a row that proved nothing more."""
        folders = {} if folders is None else folders
        current: "list[freshness.Shown]" = [root]

        def attempt() -> "dict[str, int]":
            here = current.pop() if current else new_root()         # a new root that cannot be proved counts as a try that proved nothing, like a folder
            return self.proved_presence(objects, here, folders, listed)

        return proof.while_progressing(attempt, lambda: len(folders), lambda exc: freshness.NotFresh(f"{gave_up} ({exc})"))

    def _blobs_folder(self, root: "freshness.Listing") -> "freshness.Listing":
        """``blobs/`` as *root* names it."""
        return freshness._child(self.store, root, "blobs", "the blobs folder")

    def _require_stored(self, result: "PutResult", layer: Written, hashed: "list[tuple[FileSpec, str, int]]") -> None:
        """Take "stored" back unless the layer is there and every object of it.  A library put back between the upload and the layer leaves a layer that names nothing, and people delete local
        files on the strength of "stored" (Opus review 2026-12-26).  Asked through the root that showed the layer.  An object is not asked for again only when it was **seen** in the very
        folder (same id) that ``blobs/`` still names.  An object a cleanup has set aside (``<sha>.gc-...``) is there: the cleanup puts it back on seeing the layer."""
        wanted = {d: n for _, d, n in hashed}

        def showing() -> freshness.Shown:
            return self._root_showing(layer)[0]

        try:
            root = self._after_root or proof.again(showing)          # set only when it showed the layer
            changed = self._not_as_seen(root, wanted)
            present = self.presence_folder_by_folder(sorted(changed), root, showing, gave_up="the store kept changing while it was looked at") if changed else {}
        except (StoreError, SeafileAPIError) as exc:
            result.outcome, result.why = "unknown", f"the layer was written, but whether its objects are there could not be checked: {exc}"
            return
        set_aside = {(name.partition(".gc-")[0], size) for name, size in present.items() if ".gc-" in name}
        absent = sum(1 for d, n in changed.items() if present.get(d) != n and (d, n) not in set_aside)
        if absent:
            result.outcome = "not stored"
            result.why = (f"{absent} object(s) of this put are not on the server after its layer was written (the library was restored, or files were deleted, while this ran): "
                          "the files are NOT stored; keep your copies and run the put again")

    def _not_as_seen(self, root: "freshness.Shown", wanted: "dict[str, int]") -> "dict[str, int]":
        """The objects of *wanted* to look for again.  A shortcut only: a ``blobs/`` another writer just changed shortcuts nothing (it was an "unknown" put after one neighbour's upload)."""
        named = root.entry("blobs")
        if named is None or self._seen_blobs is None:
            return dict(wanted)
        try:
            blobs = self._seen_blobs if self._seen_blobs.oid == named.get("id") else self._blobs_folder(root)
        except freshness.NotFresh:
            return dict(wanted)          # all are looked for, by the read that takes a new root when this happens
        return {d: n for d, n in wanted.items() if not self._still_as_seen(blobs, d, n)}

    def _still_as_seen(self, blobs: "freshness.Listing", digest: str, size: int) -> bool:
        folder_id, sizes = self._seen_folders.get(digest[:2], (None, {}))
        return folder_id is not None and (blobs.entry(digest[:2]) or {}).get("id") == folder_id and sizes.get(digest) == size

    def proved_entries(self, root: "freshness.Shown", xx: str) -> "dict[str, dict[str, Any]]":
        """The files of ``blobs/<xx>`` as listed **through the root** (entries with their file ids), for the duplicate rule of slice 3c; a folder that is not there holds nothing.  Raises ``NotFresh``."""
        if root.entry("blobs") is None:
            return {}
        blobs = self._blobs_folder(root)
        if blobs.entry(xx) is None:
            return {}
        return {str(e["name"]): e for e in freshness._child(self.store, blobs, xx, f"the fan-out folder {xx}").entries if e.get("type") != "dir"}

    def _refuse_to_make_a_deleted_folder(self, st: ov.Store, going: "set[str]", root: "freshness.Shown | None", pending: Written) -> None:
        """Stop before a folder of ``blobs/`` is made again that somebody deleted with files of this store in it: the library's trash does not list a deleted folder once one of that name is there,
        and the put said "stored" (W615).  Nothing of ours deletes such a folder: ``free`` deletes the files in it.  What this put brings back itself is no reason to stop."""
        assert root is not None
        if not going and (self._seen_blobs is None or self._seen_blobs.entry(GONE_FOR_GOOD) is None):          # one that nobody needed must not agree to a later deletion
            return
        if root.entry("blobs") is None:
            blobs = None
        elif self._seen_blobs is not None and self._seen_blobs.oid == (root.entry("blobs") or {}).get("id"):
            blobs = self._seen_blobs
        else:
            blobs = proof.again(lambda: self._blobs_folder(self.witness(pending, 1)))
        given_up = blobs is not None and blobs.entry(GONE_FOR_GOOD) is not None
        folders = {d[:2] for d in going}
        named = {h for layer in st.valid_layers() for h, _size, _m, _x in ov.entries_of(layer).values()
                 if h not in going and (blobs is None or ((given_up or h[:2] in folders) and blobs.entry(h[:2]) is None))}
        if given_up:
            self.notes.append(make_again(self.client, self.repo, f"{self.store.root}/{self.store.OBJECTS}", {h[:2] for h in named}, len(named)))
            return
        if not named:          # the usual answer: a folder nothing was ever put into
            return
        named &= st.keep_set(pending.listed)[0]          # at the server's own time; what a cleanup was free to take is nobody's loss
        if named:
            gone = [f"{self.store.root}/blobs"] if blobs is None else [f"{self.store.root}/blobs/{xx}" for xx in sorted({h[:2] for h in named})]
            raise StoreError(f"the folder {gone[0]}{f' and {len(gone) - 1} more like it' if len(gone) > 1 else ''} was deleted, with {len(named)} stored file(s) this put does not have: nothing was put. "
                             f"Restore it from the library's trash ({if_gone_for_good(f'{self.store.root}/{self.store.OBJECTS}')}), then put again")

    def _ensure_objects(self, hashed: "list[tuple[FileSpec, str, int]]", root: "freshness.Shown | None" = None, pending: "Written | None" = None, st: "ov.Store | None" = None) -> None:
        """Every object present on a proved listing, uploaded if absent (0.11's ``Store.put``: upload, commit, read-back).  The pending file already protects them.  There is **no renewal**
        : an upload that outlasts the lease lists its layer late, and the put starts again and finds every
        object it uploaded present."""
        root = root if root is not None else self.last_root
        presence = self.presence_by_folder([d for _, d, _ in hashed], root)
        if st is not None and pending is not None:
            self._refuse_to_make_a_deleted_folder(st, {d for s, d, _ in hashed if s.source is not None and d not in presence}, root, pending)
        for spec, digest, size in hashed:
            if spec.source is not None and digest not in presence:
                self.new_objects[digest] = size
        if pending is not None:                                  # small absent objects go several to a POST; whatever is not proved present afterwards goes singly below
            self.batch_attempted = []
            moved = batch_put.upload(self, [(s, d, n) for s, d, n in hashed if s.source is not None and d not in presence], pending.id)
            if moved or self.batch_attempted:          # every object the batch tried is read again, not only those it says it moved: a move whose answer was lost landed, and was uploaded a second time as ``<sha> (1)`` (round 12, F4)
                # The confirm (a 200 that moved nothing is not believed) is read through a **witness**: a root that shows this put's pending file, so it is from after that file was listed and
                # cannot show an object that was quarantined before.  It is believed only for what was moved; everything
                # else keeps the answer the witness root gave before the batch.
                after = self.witness(pending)
                wanted = set(moved) | set(self.batch_attempted)
                listed: "dict[str, dict[str, dict[str, Any]]]" = {}
                seen = self.presence_by_folder(sorted(wanted), after, listed=listed)
                presence = {k: v for k, v in presence.items() if k not in wanted}
                presence.update({k: v for k, v in seen.items() if k in wanted})
        sent = self._upload_large(hashed, presence)
        for index, (spec, digest, size) in enumerate(hashed):
            if sent.get(digest) is spec:                          # this file was the one uploaded, and checked there; another of the same bytes is read again below
                continue
            if digest not in presence:
                self.status(f"storing files one at a time: {index:,} of {len(hashed):,}")
            if spec.source is None:                              # a migrated entry: the object must be there, and it is never uploaded
                if presence.get(digest) != size:
                    raise StoreError(f"{spec.path}: the object {digest[:12]} is not in the store (or has another size): nothing was stored")
                continue
            if digest not in presence:
                self.uploaded = True
            stored = self.store.put(spec.source, presence=presence)
            if stored.ref.hex != digest:
                raise SourceChanged(spec.path, spec.source)
            presence[digest] = size

    def _upload_large(self, hashed: "list[tuple[FileSpec, str, int]]", presence: "dict[str, int]") -> "dict[str, FileSpec]":
        """Absent objects of ``batch_put.SMALL`` bytes or more go **several at a time**, the count found at run time from the bytes that move (``climb.run_climbing``, as payload uploads; BACKLOG
        11m), each by ``Store.put`` on a store of its own thread.  Their fan-out folders are made first, together: two threads making one folder would leave a numbered copy.  Returns, per digest
        stored, the file that was uploaded for it; without a way to make a store for a thread, or with fewer than two, none (the ordinary loop does them)."""
        todo = {d: (spec, size) for spec, d, size in hashed if spec.source is not None and size >= batch_put.SMALL and presence.get(d) != size}
        if len(todo) < 2 or getattr(self.store, "_factory", None) is None:
            return {}
        self.uploaded = True
        self.client.mkdir_many(self.repo, f"{self.store.root}/{self.store.OBJECTS}", sorted({d[:2] for d in todo}))
        meter = climb._ByteMeter()
        local = threading.local()
        snapshot = dict(presence)
        done: "set[str]" = set()
        stop = threading.Event()
        gave_up: "list[str]" = []
        clones: "list[Any]" = []

        def one(digest: str) -> "tuple[str, str] | None":
            if not hasattr(local, "store"):
                local.store = self.store.clone()
                clones.append(local.store)
            spec, _size = todo[digest]
            at = [0]

            def progress(now: int, _total: int) -> None:
                if stop.is_set():
                    # ``TransferAborted``: the client swallows every other exception a progress callback raises
                    raise TransferAborted("stopped: another upload of this put failed, or it was interrupted")
                meter.add(max(now - at[0], 0))
                at[0] = now

            assert spec.source is not None
            try:
                stored = local.store.put(spec.source, progress=progress, presence=dict(snapshot))
            except TransferAborted:
                return None                                      # the failure that set the event is the one to report
            except (StoreError, SeafileAPIError) as exc:
                if climb.throttle_status(exc):
                    return "throttled", str(exc)                 # the queue sends it again, with fewer in flight
                raise
            if stored.ref.hex != digest:
                raise SourceChanged(spec.path, spec.source)
            done.add(digest)
            self.status(f"sending large files: {len(done):,} of {len(todo):,}")
            return None

        count, typed = climb.env_workers("SFBLOB_WORKERS", os.environ.get("SFBLOB_WORKERS", ""), LARGE_UPLOADS)
        order = sorted(todo, key=lambda d: -todo[d][1])                  # largest first: the last in flight is small
        try:
            climb.run_climbing(order, one, ceiling=min(count, len(order)), meter=meter, exhausted=lambda _d, message: gave_up.append(message), forced=typed, say=lambda _line: None, abort=stop.set)
        finally:
            for other in clones:
                if other.client is not self.client:
                    other.client.close()
        if gave_up:
            raise StoreError(gave_up[0])
        for digest in done:
            presence[digest] = todo[digest][1]
        return {digest: todo[digest][0] for digest in done}

    def saw_a_store(self) -> bool:
        """Has this machine seen a store at this address?  One that is not there now was renamed or removed: ``put`` made a second, nearly empty one in its place (W383)."""
        return self.cache is not None and self.cache.stored_here()

    # ---- one put ---------------------------------------------------------------------------------------------------------------------------------
    def put(self, files: "list[FileSpec]", *, complete: "tuple[str, ...]" = (), attempts: int = 3, skipped: "tuple[str, ...]" = (),
            folders: "dict[str, int] | None" = None, supersede: "tuple[str, ...]" = (), lease_for: str = "put") -> PutResult:
        """Plan, claim, protect, store the objects, write the layer, list it in time, release the pending file (the module docstring has the steps).
        *lease_for*: ``name`` for objects that were in the store before this run: one that stops leaves them as they were."""
        self.store.check_root(create=True, known=self.saw_a_store())
        self.store.require_writable()
        risk = self.client.hidden_history_risk(self.repo, "objects", lost_raises=True) if hasattr(self.client, "hidden_history_risk") else None
        if risk:
            raise StoreError(risk)
        self._skipped = sorted({unicodedata.normalize("NFC", x) for x in skipped})          # the layer remembers what a folder put skipped (draft 12 section 3)
        specs = [replace(f, path=unicodedata.normalize("NFC", f.path)) for f in files]
        comp = sorted(unicodedata.normalize("NFC", c) for c in complete)
        hashed = []
        known = self.hasher([s.source for s in specs if s.source is not None]) if self.hasher is not None else {}
        for spec in specs:
            if spec.source is None:
                if spec.digest is None or spec.size is None:
                    raise StoreError(f"{spec.path}: a file without a source needs its hash and size")
                hashed.append((spec, spec.digest, spec.size))
                continue
            digest, size = known[str(spec.source)] if str(spec.source) in known else sha256_file(spec.source)
            hashed.append((spec, digest, size))
        objects = [d for _, d, _ in hashed]
        tree = tree_of(hashed, comp, {unicodedata.normalize("NFC", k): v for k, v in (folders or {}).items()})
        if not hashed and not tree and supersede:
            tree = {"": {"mtime_ns": 0, "entries": []}}          # a layer that only dismisses late ones: it shows nothing and changes no folder time
        try:                                                    # the cap is found before anything is written
            fmt.encode("layer", {"v": 1, "kind": "layer", "seq": 0, "parents": [], "expires": 0, "machine": self.machine, "complete": comp,
                                 "links": {"skipped": self._skipped, "followed": []}, "tree": tree})
        except fmt.FormatError as exc:
            raise StoreError(f"{exc}; the largest folders are {_largest_folders(hashed)}") from None
        result = PutResult(objects=objects)
        self.uploaded = False
        self.new_objects = {}
        self._seen_blobs = None
        self._seen_folders = {}
        self._after_root = None
        ledger = _Ledger()
        written, late = ledger.pending, ledger.late             # every pending file this put wrote; the late layers to remove
        previous: "Written | None" = None
        held: "ov.Store | None" = None                          # D78: after a stale restart, the first read plus the records the witness root showed and it had missed
        first_seq = 0
        try:
            for attempt in range(1, attempts + 1):
                result.attempts = attempt
                if held is not None:
                    st, from_held, held = held, True, None
                else:
                    st, from_held = self.read_store(), False
                    if not (st.layers or st.undos or st.too_new or st.setting("origin")):          # a new store: say when it began, before its first layer (``Store.verdict``)
                        self._said_no_layers = True          # the origin written now is this put's own: nothing was here before it to have been moved
                        self.write_record("setting", {"v": 1, "kind": "setting", "nonce": self.token(), "seq": st.next_seq(), "name": "origin", "value": self.token(), "machine": self.machine})
                        st = self.read_store()
                if st.too_new:                                   # a later format: read-only (an unreadable file under pending/ or settings/ only stops *freeing*)
                    raise StoreError("this store holds a record of a later format (" + ", ".join(sorted(st.too_new_in)) + "); upgrade before writing")
                # D37: a file that does not decode counts for no reader and orders nothing anyone can read (a later version's record is ``too_new``, refused above), so
                # the put goes on with a note; ``verdict`` stays the gate that stops freeing.  The note never advises removing a file whose *name* does not parse (it may be a later
                # version's): ``status --repair`` names only v1-named files whose content does not decode.
                result.notes = [f"{v} file(s) under {k}/ are not valid records: nothing is freed until they are removed (`sfblob status --repair`)"
                                for k, v in sorted(st.invalid.items()) if v]
                ttl = self.ttl if self.ttl is not None else DEFAULT_TTL          # the lease is fixed: a ``pending-expiry`` setting an older version wrote is ignored
                if ttl > TTL_CAP:
                    ttl = TTL_CAP                                 # a test's or caller's ttl is never above ``TTL_CAP``
                try:
                    seq, parents = st.next_seq(), st.tips()
                except ValueError as exc:
                    raise StoreError(str(exc)) from None
                if {"late", "lost"} & set(result.restarts):
                    _refuse_to_cover_newer_work(st, first_seq, seq, comp, tree)
                first_seq = first_seq or seq
                pending, expires = self.write_pending(seq, objects, ttl, lease_for, written=written)
                self.delete_copies(previous, written)            # only now: the new file is read back
                previous = None
                try:
                    root = self.witness(pending)                 # the one root listing every later decision of this attempt descends from
                    mine = frozenset(w.id for w in written)
                    def look(r: "freshness.Shown", mine: "frozenset[str]" = mine, st: ov.Store = st) -> "list[str]":
                        return self.stale_reads(st, r, own=mine)

                    if not from_held:                            # a second attempt read from the root that showed the first pending file: that root holds every record landed before it
                        names = self.descend(look, root)         # was visible, and one that landed after is concurrent with the claim that file has held all along
                        if any(self._stale_matters(n, seq) or self._too_new(n, self._missing.get(n)) for n in names):
                            held = self._with_missing(st)
                            raise _Restart("stale")
                    gone = st.layers_seen - {x.id for x in st.valid_layers()} - st.given_up()
                    if gone:                                     # proved: the witness root showed no layer this read missed (a lagging replica restarts above), so the library lost layers this machine saw
                        raise StoreError(f"{len(gone)} layer(s) this machine saw are no longer listed: they were deleted (look in the library's trash) or the library was put back to an earlier state; if it was on purpose, run "
                                         "`sfblob status --accept-revert` (this machine forgets the layers it has seen) and put again")
                    self._ensure_objects(hashed, root, pending, st)
                    layer_obj = self.layer_obj(seq, parents, expires, comp, tree)
                    if late or supersede:
                        layer_obj["supersedes"] = sorted({w.id for w in late} | set(supersede))          # born late and replaced by this one: the guard does not count them (``supersede``: late layers a person dismissed)
                    try:                                         # the real layer (its parents, seq and expires), before the flag: a layer that cannot be encoded was never written
                        fmt.encode("layer", layer_obj)
                    except fmt.FormatError as exc:
                        raise StoreError(f"{exc}; the largest folders are {_largest_folders(hashed)}") from None
                    ledger.in_flight = True                      # a layer may land from here: unless it is proved absent the pending file stays
                    layer = self.write_record("layer", layer_obj)
                    if self.store.verify_by_download:          # over http, as its objects are: "stored" is what a person deletes their own copy on
                        try:
                            self.read_back(layer, "layer")
                        except LostWrite:          # it is listed, so "nothing was stored" would be false: a second look, and then it is not known
                            try:
                                self.read_back(layer, "layer")
                            except LostWrite as unread:
                                raise StoreError(f"{unread}: run it again") from None
                    ledger.in_flight = False
                except _Restart as why:
                    result.restarts.append(str(why))
                    previous = pending
                    continue
                except LostWrite:
                    ledger.in_flight = False
                    result.restarts.append("lost")
                    previous = pending
                    continue
                if layer.listed > expires:                       # listed late: ignored by every reader; start again, and remove it once the retry lands
                    result.restarts.append("late")
                    late.append(layer)
                    previous = pending
                    continue
                self.delete_copies(pending, written)
                self._stored_layers |= {layer.id}
                if self.cache is not None:          # its own layer too: lost before the next command read it, nobody would notice and `free` could take the bytes (W366)
                    self.cache.note_layers({layer.id})
                result.outcome, result.layer, result.seq = "stored", layer, seq
                paths = [s.path for s, _, _ in hashed]
                self._after_root = None
                try:                                             # the put is stored: a failing look for a delete made during it is a note, never a failed put
                    after = self._read_after(st, layer)              # proved through a root that shows the layer just written
                    result.hidden_by = [d.id for d in after.deletes if d.obj["path"] is not None and (seq, layer.id) < d.key
                                        and any(ov.under(p, d.obj["path"]) for p in paths)]
                    view = after.view()          # a quicker put of the same folder, numbered above this one, shows instead of it (W386)
                    shown = [] if result.hidden_by else sorted(s.path for s, digest, _ in hashed if view.get(s.path) != digest)
                    if shown and any((x.obj["seq"], x.id) > (seq, layer.id) for x in after.valid_layers()):
                        result.notes.append(f"Warning: stored, but a put made at the same time shows instead for {len(shown)} of these paths (first: {shown[0]}): "
                                            f"`sfblob get PATH --at {layer.id[:12]}` fetches what this put stored; put again if yours should be what shows")
                except (StoreError, SeafileAPIError):
                    result.notes.append("could not check whether a delete made during the put hides it: run `sfblob status`")
                self._require_stored(result, layer, hashed)
                return result
            words = {"stale": "another writer's records appeared while it was starting", "lost": "a write did not land", "late": "the layer was listed too late (the upload outlasted its 24 hours)"}
            causes = ", ".join(dict.fromkeys(words.get(r, r) for r in result.restarts))
            result.why = f"every try had to start again ({causes}): run it again (nothing was stored)"
            return result
        except (StoreError, SeafileAPIError) as exc:
            if ledger.in_flight:                                 # the layer's answer is unknown: it may land later; its pending file expires on its own
                result.outcome, result.why = "unknown", str(exc)
                return result
            raise
        finally:
            ledger.settle(self, result.outcome, self.uploaded or lease_for == "name")

    @staticmethod
    def _stale_matters(name: str, claim: int) -> bool:
        """A record the read did not see changes this put only if it is a layer (its ``parents``), a setting (a fence), or has a ``seq`` at or above the claim; a delete or a
        pending file below the claim orders nothing about this layer."""
        parsed = fmt.parse_path(name)
        if parsed is None:
            return True
        kind, seq, _id, _copy = parsed
        return kind in ("layer", "setting") or seq is None or seq >= claim

    def read_proved(self, root: "freshness.Listing") -> ov.Store:
        """Every record under the four folders, read **through** *root*: each folder listed is the very folder its parent named (the ``oid`` chain of ``freshness._child``), so a listing a
        lagging replica or a cache served from before a change is a ``NotFresh``, never a store with a record missing.  The housekeeper decides from this when its first read was stale (round 23,
        B3: both reviewers asked for one proved read; it replaces the held read, ``_with_missing``, and the second ``stale_reads`` check).  Costs one request per folder and shard, and bodies come
        from the cache by file id."""
        files: "list[tuple[str, int, bytes]]" = []
        self._held = []
        ids: "dict[str, str | None]" = {}
        seen_before = self._layers_known()
        for top in fmt.READ_ORDER:
            if root.entry(top) is None:
                ids[top] = None
                continue
            listing = freshness._child(self.store, root, top, f"the {top} folder")
            ids[top] = listing.oid
            for e in listing.entries:
                name = str(e["name"])
                if e.get("type") == "dir":
                    inner = freshness._child(self.store, listing, name, f"{top}/{name}")
                    ids[f"{top}/{name}"] = inner.oid
                    self._prefetch(f"{top}/{name}", inner.entries)
                    for f in inner.entries:
                        rel = f"{top}/{name}/{f['name']}"
                        if f.get("type") == "dir":
                            files.append((rel, int(f.get("mtime") or 0), b""))     # a folder inside a shard counts as an invalid file
                        else:
                            got = self._read(rel, f)
                            if got is not None:
                                files.append(got)
                    self._admit_held(f"{top}/{name}", inner.oid)
                else:
                    got = self._read(f"{top}/{name}", e)
                    if got is not None:
                        files.append(got)
            self._admit_held(top, listing.oid)
        st = ov.load(files)
        st.files, st.folder_ids, st.layers_seen = files, ids, seen_before
        if self.cache is not None:
            self.cache.note_layers({x.id for x in st.valid_layers()})
        return st

    def _with_missing(self, st: ov.Store) -> ov.Store:
        """*st* plus the records of the names the newest ``stale_reads`` found it had missed (their bodies read once; a file that vanished meanwhile is left out).  It keeps the folder ids
        of *st*, so a later revalidation lists whatever changed after the read this started from."""
        files = list(st.files)
        have = {f[0] for f in files}
        for rel, entry in self._missing.items():
            if rel in have:
                continue
            if entry.get("type") == "dir":                              # a folder inside a shard is counted as an invalid file, as ``read_store`` does
                files.append((rel, int(entry.get("mtime") or 0), b""))
                continue
            got = self._read(rel, entry)
            if got is not None:
                files.append(got)
        out = ov.load(files)
        out.files, out.folder_ids, out.layers_seen = files, st.folder_ids, st.layers_seen      # the guard of the cache survives the hold
        return out

    def _root_showing(self, layer: Written) -> "tuple[freshness.Shown, freshness.Listing, freshness.Listing]":
        """A root, ``layers/`` and the layer's shard that **show the layer** this put wrote; raises ``NotFresh`` when they do not (a lagging replica, or a library restore took it)."""
        shard, name = layer.path.split("/")[1:3]
        root = freshness.Shown(self.unproved_root())
        layers = freshness._child(self.store, root, "layers", "the layers folder")
        inner = freshness._child(self.store, layers, shard, f"layers/{shard}")
        if name not in inner.names() and not any(c.rpartition("/")[2] in inner.names() for c in layer.copies):
            raise freshness.NotFresh("the layers folder does not show the layer written a moment ago")
        return root, layers, inner

    def _read_after(self, st: ov.Store, layer: Written) -> ov.Store:
        """The store of this attempt plus the delete records written since its read, with ``deletes/`` proved through a root listing that **shows the layer** (the layer is its own
        witness: a replica that has it is at least that new), so ``hidden_by`` cannot be empty because a lagging replica served ``deletes/``.  It
        reads nothing again: ``deletes/`` is listed only when its id differs from the one the attempt's read saw, and only the new records are read."""
        shard = layer.path.split("/")[1]

        def look() -> ov.Store:
            root, layers, inner = self._root_showing(layer)
            self._after_root = root
            self.stale_reads(st, root, folders=("layers", "deletes"), proved={"layers": layers, f"layers/{shard}": inner})
            return self._with_missing(st)

        return proof.again(look)

    def _too_new(self, name: str, entry: "dict[str, Any] | None" = None) -> bool:
        """A record the read missed that this version cannot read (a later format) matters whatever its ``seq``: writing beside it is writing blind.  A name
        that cannot be read at all is treated the same; a file that is simply not a valid record counts for no reader and does not."""
        try:
            if entry is not None:
                got = self._read(name, entry)                       # through the body memo: a name read here is not read again by the held restart
                data = got[2] if got is not None else None
            else:
                ans = probe_file(self.client, self.repo, self._folder(name), max_bytes=fmt.MAX_COMPRESSED)
                if isinstance(ans, Unknown):
                    return True
                data = None if isinstance(ans, Absent) else ans.value
        except SeafileAPIError:
            return True
        if data is None:
            return not name.startswith("pending/")                  # a pending file that vanished is a put that finished; any other missing name is read as too new
        try:
            fmt.decode(name, data)
        except fmt.TooNew:
            return True
        except fmt.FormatError:
            return False
        return False

    def layer_obj(self, seq: int, parents: "list[str]", expires: int, complete: "list[str]", tree: "dict[str, Any]") -> "dict[str, Any]":
        return {"v": 1, "kind": "layer", "seq": seq, "parents": sorted(parents), "expires": expires, "machine": self.machine,
                "complete": sorted(complete), "links": {"skipped": list(getattr(self, "_skipped", [])), "followed": []}, "tree": tree}
