"""Housekeeping of the overlay store, **slice 2: tombstone, re-read, rescue; no delete** (BLOB_FOR_A_PERSON.md draft 11 section 4 (6) steps (5) to (8); DESIGN_REVIEW_TRIAGE_R21.md D108).

``quarantine`` runs after the report has decided (step (4): the candidates by both routes, their sizes from proved fan-out listings) and only in the mode ``tombstone``.  It
*renames* a batch of due objects to ``<sha>.gc-<run>`` beside where they were and **deletes nothing**: a rename frees no quota (F10), keeps the bytes and the listed time (F15), and
is undone by renaming back.  The steps, in the order the requests are made:

5. rename every object of the batch, one request each, back to back (an answer is a hint: F6); then **one new root listing after the last rename**, through which ``blobs/`` and each
   fan-out folder holding a batch object are listed, and **every tombstone this run made must be shown** (the tombstones are the run's witness: a replica that shows them is at least
   as new as the last rename).  An object still under its own name with no tombstone: its rename did not land, send it again (three rounds); an object listed neither way is dropped
   with a note.  A mismatch between a folder and the id its parent gave means another actor wrote between the two requests: the root is taken again and must show the tombstones again.
6. the re-read, atomic only where a stale read can free bytes: through that root the chain ``pending/``, ``layers/``, ``deletes/``, ``settings/`` (each listing finished by its id), and
   **the rescue, driven by the keep set**: a tombstone whose object a reading names goes back to ``<sha>`` at once, whichever run's suffix it carries.  The inventory of the tombstones
   (the folders the earlier runs' ``.done`` bodies list, and every folder when one has no body) is **outside** the chain: it only drives the rescue and the adoption, and a stale one
   postpones a rescue (``get`` and ``verify`` rescue meanwhile), never loses bytes.
7. the ``.done``, written by the caller, **only after the re-read and the rescue**; its body lists the tombstones the run leaves, by folder.
8. adoption (no delete): a run with a run file and no done file whose run file was listed at least the budget plus a drift before this run's is **provably dead**; its tombstones are
   renamed to this run's suffix and quarantined again (the grace restarts), and take part in the re-read and the rescue like the batch.

A run that cannot prove its re-read (a chain that does not match three roots in a row) **is dead**: no ``.done``, its tombstones are adopted by a later run.  That is ``DeadRun``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..client import SeafileAPIError
from . import format_v1 as fmt
from . import freshness
from . import overlay as ov
from . import recover
from . import runs as runs_mod
from .overlay_put import ROOT_TRIES
from .store import StoreError

if TYPE_CHECKING:
    from .overlay_hk import Housekeeper, Report

BATCH_OBJECTS = 20                    # the first runs free little (D84): 20 objects and 20 MiB, raised after a soak
BATCH_BYTES = 20 * 2 ** 20
BUDGET = 120                          # seconds of local time a run may spend; checked between objects
SEND_AGAIN = 3                        # rounds of "its rename did not land, send it again"
_FOLDER = re.compile(r"^[0-9a-f]{2}$")


class DeadRun(StoreError):
    """The run made a tombstone and could not prove its re-read: it ends here with no ``.done`` (its tombstones are adopted by a later run)."""


@dataclass
class Outcome:
    tombstoned: "list[str]" = field(default_factory=list)       # objects of the batch that now hold a tombstone of this run (before the rescue)
    rescued: "list[str]" = field(default_factory=list)          # objects renamed back because a reading names them
    dropped: "list[str]" = field(default_factory=list)          # listed neither under their name nor as a tombstone: dropped from the batch
    adopted: "list[str]" = field(default_factory=list)          # tombstones of a provably dead run, renamed to this run's suffix
    unrescued: "list[str]" = field(default_factory=list)        # named by a reading and not brought back (the rename did not settle)
    left: "dict[str, list[str]]" = field(default_factory=dict)  # fan-out folder -> the shas whose tombstone this run leaves (the body of the done file)
    notes: "list[str]" = field(default_factory=list)


def _tombs(names: "dict[str, dict[str, Any]]", sha: str, run: "str | None" = None) -> "list[str]":
    out = []
    for n, e in names.items():
        m = recover.TOMBSTONE.match(n)
        if m and m.group(1) == sha and (run is None or m.group(3) == run) and e.get("type") != "dir":
            out.append(n)
    return sorted(out)


def quarantine(hk: "Housekeeper", report: "Report", st: ov.Store, sizes: "dict[str, int]", now: int) -> Outcome:
    out = Outcome()
    run, store, client = report.run, hk.store, hk.client
    started = hk.local_now()
    root_path = store.root

    def over_budget() -> bool:
        return hk.local_now() - started > BUDGET

    # ---- the batch -------------------------------------------------------------------------------------------------------------------------------
    order = sorted(report.due, reverse=int(run, 16) % 2 == 1)          # two housekeepers then work from the two ends
    batch: list[str] = []
    total = 0
    for h in order:
        size = sizes.get(h, 0)
        if batch and (len(batch) >= BATCH_OBJECTS or total + size > BATCH_BYTES):
            break
        if len(batch) >= BATCH_OBJECTS:
            break
        batch.append(h)
        total += size

    # ---- (8) the adoption of a provably dead run's tombstones -----------------------------------------------------------------------------------
    dead = sorted(runs_mod.adoptable(store, run, BUDGET + ov.DRIFT))
    adopted: list[tuple[str, str]] = []                                # (fan-out folder, sha)
    if dead:
        for xx, names in _inventory(hk, None).items():
            for n in sorted(names):
                m = recover.TOMBSTONE.match(n)
                if m and m.group(3) in dead and len(adopted) < BATCH_OBJECTS and not over_budget():
                    try:
                        client.rename_entry_result(store.repo_id, f"{root_path}/blobs/{xx}/{n}", f"{m.group(1)}.gc-{run}")
                    except SeafileAPIError:
                        pass                                            # the answer is a hint: the listing below decides
                    adopted.append((xx, m.group(1)))

    # ---- (5) rename, settle, send again ------------------------------------------------------------------------------------------------------------
    wanted = sorted(set(batch) | {s for _, s in adopted})
    folders = _folders_to_list(hk, run, wanted)                         # where tombstones may be: this run's folders and those the earlier runs' done files name (``None``: anywhere)
    if not wanted and folders == []:
        return out                                                      # nothing to make and nothing earlier left: no re-read
    root = hk.writer.fresh_root()
    state: "dict[str, tuple[list[str], bool]]" = {}
    todo = list(batch)
    for _ in range(SEND_AGAIN):
        for h in todo:
            if over_budget():
                break
            try:
                client.rename_entry_result(store.repo_id, f"{root_path}/blobs/{h[:2]}/{h}", f"{h}.gc-{run}")
            except SeafileAPIError:
                pass                                                    # an answer, or the lack of one, is not an outcome (F3, F4, F9)
        if not wanted:
            break
        root, state = _settle(hk, wanted, run)
        todo = [h for h in batch if not state[h][0] and state[h][1]]    # no tombstone and still under its own name: the rename did not land
        if not todo:
            break
    out.dropped = [h for h in batch if not state[h][0] and not state[h][1]]
    if out.dropped:
        out.notes.append(f"{len(out.dropped)} object(s) were neither under their name nor quarantined (an earlier run freed them, or they were never uploaded): left out, e.g. {out.dropped[0][:12]}")
    out.tombstoned = [h for h in batch if state[h][0]]
    out.adopted = [s for _, s in adopted if state[s][0]]

    # ---- (6) the re-read through the settle root, and the rescue ---------------------------------------------------------------------------------
    def attempt(r: "freshness.Listing") -> ov.Store:
        return _read_through(hk, r)

    st2: "ov.Store | None" = None
    wanted_all = sorted(set(out.tombstoned) | set(out.adopted))
    for i in range(ROOT_TRIES):
        try:
            st2 = attempt(root)
            break
        except freshness.NotFresh as exc:
            if i == ROOT_TRIES - 1:
                raise DeadRun(f"the re-read could not be proved after {ROOT_TRIES} roots ({exc}): this run ends here and a later run adopts its tombstones") from None
            root, state = _settle(hk, wanted_all, run)                  # another actor wrote between two requests: a new root, which must show the tombstones again
            if any(not state[h][0] for h in wanted_all):
                raise DeadRun("the tombstones this run made are not all shown by a later root: this run ends here and a later run adopts them") from None
    assert st2 is not None
    verdict, why = st2.verdict(now, cache_valid_layers=st.layers_known, local_now=int(hk.local_now()))
    keep, _cand = st2.keep_set(now)
    everything = verdict == "refuse"                                    # a re-read that cannot be trusted names nothing it can free: every tombstone of this run goes back
    if everything:
        out.notes.append(f"the re-read refused ({why}): this run's tombstones go back")
    rescue_names: list[tuple[str, str, str]] = []                       # (folder, tombstone name, sha)
    for xx, names in _inventory(hk, folders).items():
        for n in sorted(names):
            m = recover.TOMBSTONE.match(n)
            if m is None:
                continue
            sha = m.group(1)
            if (sha in keep or (everything and m.group(3) == run)) and sha not in names:
                rescue_names.append((xx, n, sha))
    rec = recover.Recovery()
    renamed: "set[tuple[str, str]]" = set()
    for xx, n, sha in rescue_names:
        if (xx, sha) in renamed:
            continue                                                    # another tombstone of the same object was renamed back first
        folder = f"{root_path}/blobs/{xx}"
        listing = store._listing(folder, fresh=True)
        if listing is None:
            continue
        by_name = {str(e.get("name")): e for e in listing.entries}
        if sha in by_name or n not in by_name:
            continue
        recover._rename_back(store, folder, n, sha, by_name[n], rec)
        renamed.add((xx, sha))
    out.rescued = list(rec.renamed_back)
    out.unrescued = [n for n in rec.failed]
    if out.unrescued:
        out.notes.append(f"{len(out.unrescued)} object(s) a reading names could not be brought back this run (the next run's inventory sees them; `get` and `verify` rescue meanwhile)")
    out.left = _group([s for s in wanted_all if s not in set(out.rescued)])
    return out


def _settle(hk: "Housekeeper", hashes: "list[str]", run: str) -> "tuple[freshness.Listing, dict[str, tuple[list[str], bool]]]":
    """One new root, and through it ``blobs/`` and each fan-out folder holding one of these objects: for each object its tombstones of this run and whether its own name is listed.  A folder
    that no longer matches the id its parent gave means another actor wrote between the two requests: the root is taken again (``ROOT_TRIES``)."""
    store, writer = hk.store, hk.writer
    last: "freshness.NotFresh | None" = None
    for _ in range(ROOT_TRIES):
        try:
            root = writer.fresh_root()
            if root.entry("blobs") is None:
                return root, {h: ([], False) for h in hashes}
            blobs = freshness._child(store, root, "blobs", "the blobs folder")
            state: "dict[str, tuple[list[str], bool]]" = {}
            for xx in sorted({h[:2] for h in hashes}):
                names: "dict[str, dict[str, Any]]" = {}
                if blobs.entry(xx) is not None:
                    names = {str(e.get("name")): e for e in freshness._child(store, blobs, xx, f"the fan-out folder {xx}").entries}
                for h in (x for x in hashes if x[:2] == xx):
                    state[h] = (_tombs(names, h, run), h in names)
            return root, state
        except freshness.NotFresh as exc:
            last = exc
    assert last is not None
    raise DeadRun(f"the listing after the renames could not be proved after {ROOT_TRIES} roots ({last}): this run ends here and a later run adopts its tombstones")


def _read_through(hk: "Housekeeper", root: "freshness.Listing") -> ov.Store:
    """``pending/``, ``layers/``, ``deletes/`` and ``settings/`` in that order, each listing proved against the id its parent's entry gave, through *root* (a ``NotFresh`` means another
    actor wrote between two requests)."""
    store, writer = hk.store, hk.writer
    files: "list[tuple[str, int, bytes]]" = []
    for top in fmt.READ_ORDER:
        if root.entry(top) is None:
            continue
        listing = freshness._child(store, root, top, f"the {top} folder")
        for e in listing.entries:
            if e.get("type") == "dir":
                inner = freshness._child(store, listing, str(e["name"]), f"{top}/{e['name']}")
                for f in inner.entries:
                    if f.get("type") == "dir":
                        files.append((f"{top}/{e['name']}/{f['name']}", int(f.get("mtime") or 0), b""))
                        continue
                    got = writer._read(f"{top}/{e['name']}/{f['name']}", f)
                    if got is not None:
                        files.append(got)
            else:
                got = writer._read(f"{top}/{e['name']}", e)
                if got is not None:
                    files.append(got)
    return ov.load(files)


def _folders_to_list(hk: "Housekeeper", run: str, hashes: "list[str]") -> "list[str] | None":
    """The fan-out folders the inventory lists: this run's, and those the earlier runs' done files name; ``None`` (every folder) when an earlier run's done file has no body (a 0.11 run)
    or an earlier run has no done file."""
    folders = {h[:2] for h in hashes}
    store = hk.store
    for name, r in runs_mod.runs(store).items():
        if name == run:
            continue
        if r.finished is None:
            return None
        body = hk.client.get_file_bytes(hk.repo, hk.writer._folder(f"gc/runs/{name}.done"))
        try:
            info = json.loads(body.decode("utf-8")) if body else None
        except ValueError:
            info = None
        if not (isinstance(info, dict) and isinstance(info.get("tombstones"), dict)):
            return None
        folders |= set(info["tombstones"])
    return sorted(folders)


def _inventory(hk: "Housekeeper", folders: "list[str] | None") -> "dict[str, dict[str, dict[str, Any]]]":
    """The names listed in these fan-out folders (``None``: every one), by a fresh listing of ``blobs/`` and then each folder.  **Not proved**: it only drives the rescue and the adoption;
    a folder whose id no longer matches is listed once more, and none of it can free a byte."""
    store = hk.store
    blobs = store._listing(f"{store.root}/blobs", fresh=True)
    if blobs is None:
        return {}
    present = {str(e["name"]): e for e in blobs.entries if e.get("type") == "dir" and _FOLDER.match(str(e.get("name", "")))}
    out: "dict[str, dict[str, dict[str, Any]]]" = {}
    for xx in (sorted(present) if folders is None else [f for f in folders if f in present]):
        listing = store._listing(f"{store.root}/blobs/{xx}", fresh=True)
        if listing is not None and listing.oid != present[xx].get("id"):
            listing = store._listing(f"{store.root}/blobs/{xx}", fresh=True)
        if listing is not None:
            out[xx] = {str(e.get("name")): e for e in listing.entries}
    return out


def _group(shas: "list[str]") -> "dict[str, list[str]]":
    left: "dict[str, list[str]]" = {}
    for s in shas:
        left.setdefault(s[:2], []).append(s)
    return {k: sorted(v) for k, v in sorted(left.items())}
