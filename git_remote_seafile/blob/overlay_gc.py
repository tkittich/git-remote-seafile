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

A run that cannot prove its re-read (a chain that does not match three roots in a row) **gives its tombstones back and ends normally** (round 22, D123, GLM Cut 3.5): renaming back is always
safe (it only un-quarantines), so a busy writer makes a run that does nothing, never a dead run; whatever it could not find stays in the folders of its ``.done`` body for the next run.
**A run is dead from its first rename on** (round 22, Opus F1): any exception after it, a network error included, ends it with no ``.done`` (``report.renamed`` is set before the first
rename); a ``.done`` written after a tombstone without its re-read would make the run neither adoptable nor listed in any inventory.  The run's own tombstones are rescued from the **proved**
settle state (F2); the inventory (unproved) serves the earlier runs' tombstones and the adoption.  A run that adopted **all** the tombstones of a dead run names it in its ``.done`` body
(``"adopted"``): that run is closed, so it is not adopted again and does not make every later run inventory every folder (F3).  Nothing is deleted, **but a duplicate with the
tombstone's file id** (``recover._rename_back`` removes the ``<sha> (n)`` a rename landed as: F8).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from ..client import SeafileAPIError
from . import format_v1 as fmt
from . import freshness
from . import overlay as ov
from . import recover
from . import runs as runs_mod
from .overlay_put import ROOT_TRIES
from .settings import GRACE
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
    left: "dict[str, list[str]]" = field(default_factory=dict)  # fan-out folder -> the shas whose tombstone this run leaves (the body of the done file); the batch's folders are always keys
    deleted: "list[str]" = field(default_factory=list)          # slice 3a: tombstone names deleted this run (a finished run's, a grace old, whose object no reading names)
    freed_bytes: int = 0
    duplicates: "list[str]" = field(default_factory=list)       # slice 3c: tombstone names deleted because the object is listed beside them with the same file id
    removed_runs: "list[str]" = field(default_factory=list)     # slice 3b: finished runs whose two files were removed (a full inventory showed no ``*.gc-<run>`` left)
    pending_deleted: "list[str]" = field(default_factory=list)  # slice 3b: pending files past ``expires + drift + grace``, deleted by name
    closed: "list[str]" = field(default_factory=list)           # dead runs whose tombstones this run adopted to the last one (named in the done body)
    orphans: "list[str]" = field(default_factory=list)          # slice 3d (B4): tombstone names whose run has no file in ``gc/runs``, adopted by this run's sweep
    swept: bool = False                                         # the sweep ran to the last orphan: the done body says so and no run sweeps again for a grace
    adopted_from: "list[tuple[str, str]]" = field(default_factory=list)   # (sha, dead run) of every adoption rename this run sent: a rename that did not land keeps its run open (round 23, F-A)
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
    started = report.started or hk.local_now()                          # the budget runs from the run file (round 22, Opus F5), not from here
    root_path = store.root

    def over_budget() -> bool:
        return hk.local_now() - started > BUDGET

    # ---- slice 3a: the delete of what a finished run quarantined a grace ago -------------------------------------------------------------------------------
    if report.mode == "auto" and not report.blocked and not report.disagreement:
        _delete_old(hk, report, out, now)
        _delete_expired_pending(hk, st, out, now, set(report.due))
    elif report.mode == "auto":
        out.notes.append("this run frees nothing: " + ("the library's history is too short for the wait (see the note above)" if report.blocked else "the two routes of the keep set disagree"))

    # ---- the batch -------------------------------------------------------------------------------------------------------------------------------
    # Round 26 (Opus, plan step 4): a run that is blocked (the library's history is too short to free anything) or that doubts its own keep set renames nothing: the tombstones it
    # would make could not be deleted, and in a library with no history they would only be leftovers.  It still reports what is due.
    order = [] if (report.blocked or report.disagreement) else sorted(report.due, reverse=int(run, 16) % 2 == 1)          # two housekeepers then work from the two ends
    batch: list[str] = []
    total = 0
    for h in order:
        size = sizes.get(h, 0)
        if size > BATCH_BYTES:
            continue                                                    # an object over the limit waits until the limits are raised (a limit one object may exceed is no limit)
        if len(batch) >= BATCH_OBJECTS or total + size > BATCH_BYTES:
            break
        batch.append(h)
        total += size

    # ---- what the earlier runs left, and which of them are closed -------------------------------------------------------------------------------------
    folders, closed = _earlier(hk, run, batch)                          # ``folders``: where tombstones may be (``None``: anywhere); ``closed``: runs a finished run adopted to the last tombstone

    # ---- (8) the adoption of a provably dead run's tombstones -----------------------------------------------------------------------------------
    dead = sorted(r for r in runs_mod.adoptable(store, run, BUDGET + ov.DRIFT) if r not in closed)
    adopted: list[tuple[str, str]] = []                                # (fan-out folder, sha)
    known = _known_runs(report)
    sweep = _sweep_due(hk, report, now)                                 # B4: once a grace, every folder is listed for tombstones whose run left no file
    if dead or sweep:
        left_of_dead: "dict[str, int]" = {}
        left_orphans = 0
        for xx, names in _inventory(hk, None).items():
            for n in sorted(names):
                m = recover.TOMBSTONE.match(n)
                orphan = bool(m and sweep and m.group(3) not in known and m.group(3) != run)
                if not (m and (m.group(3) in dead or orphan)):
                    continue
                if len(adopted) < BATCH_OBJECTS and not over_budget():
                    report.renamed = True                               # from here on an exception ends the run dead
                    try:
                        client.rename_entry_result(store.repo_id, f"{root_path}/blobs/{xx}/{n}", f"{m.group(1)}.gc-{run}")
                    except SeafileAPIError:
                        pass                                            # the answer is a hint: the listing below decides
                    adopted.append((xx, m.group(1)))
                    out.adopted_from.append((m.group(1), m.group(3)))
                    if orphan:
                        out.orphans.append(n)
                elif orphan:
                    left_orphans += 1
                else:
                    left_of_dead[m.group(3)] = left_of_dead.get(m.group(3), 0) + 1
        out.closed = [r for r in dead if not left_of_dead.get(r)]       # adopted to the last tombstone (or it had none): never adopted again
        out.swept = sweep and left_orphans == 0
        if folders is not None:
            folders = None                                              # a dead run's tombstones may be anywhere: this run lists every folder once

    wanted = sorted(set(batch) | {s for _, s in adopted})
    try:
        return _run(hk, report, st, now, out, batch, adopted, wanted, folders, started)
    except DeadRun as exc:
        if "past its time budget" in str(exc):
            raise                                                       # no time to give back: a later run adopts what is left
        _give_back(hk, report, wanted, out, str(exc))                   # three roots that do not match: rename back what this run made and end normally
        return out


def _run(hk: "Housekeeper", report: "Report", st: ov.Store, now: int, out: Outcome, batch: "list[str]", adopted: "list[tuple[str, str]]", wanted: "list[str]",
         folders: "list[str] | None", started: float) -> Outcome:
    run, store, client = report.run, hk.store, hk.client
    root_path = store.root

    def over_budget() -> bool:
        return hk.local_now() - started > BUDGET

    # ---- (5) rename, settle, send again ------------------------------------------------------------------------------------------------------------
    if folders is not None:
        folders = sorted(set(folders) | {h[:2] for h in wanted})
    if not wanted and folders == []:
        return out                                                      # nothing to make and nothing earlier left: no re-read
    root = hk.writer.fresh_root()
    state: "dict[str, Seen]" = {}
    todo = list(batch)
    for _ in range(SEND_AGAIN):
        for h in todo:
            if over_budget():
                break
            report.renamed = True                                       # from here on an exception ends the run dead
            try:
                client.rename_entry_result(store.repo_id, f"{root_path}/blobs/{h[:2]}/{h}", f"{h}.gc-{run}")
            except SeafileAPIError:
                pass                                                    # an answer, or the lack of one, is not an outcome (F3, F4, F9)
        if not wanted:
            break
        root, state = _settle(hk, wanted, run)
        todo = [h for h in batch if not state[h].tombs and state[h].own]    # no tombstone and still under its own name: the rename did not land
        if not todo:
            break
    out.dropped = [h for h in batch if not state[h].tombs and not state[h].own]
    if out.dropped:
        out.notes.append(f"{len(out.dropped)} object(s) were neither under their name nor quarantined (an earlier run freed them, or they were never uploaded): left out, e.g. {out.dropped[0][:12]}")
    out.tombstoned = [h for h in batch if state[h].tombs]
    out.adopted = [s for _, s in adopted if state[s].tombs]
    unlanded = {r for s, r in out.adopted_from if s not in set(out.adopted)}      # an adoption rename that was answered and did not land (or whose object is gone): the tombstone may still be under the dead run's suffix
    if unlanded:
        out.closed = [r for r in out.closed if r not in unlanded]       # round 23, F-A (Opus): that run's files stay and a later run adopts it again

    # ---- (6) the re-read through the settle root, and the rescue ---------------------------------------------------------------------------------
    st2: "ov.Store | None" = None
    wanted_all = sorted(set(out.tombstoned) | set(out.adopted))
    for i in range(ROOT_TRIES):
        try:
            st2 = _read_through(hk, root)
            break
        except freshness.NotFresh as exc:
            if i == ROOT_TRIES - 1:
                raise DeadRun(f"the re-read could not be proved after {ROOT_TRIES} roots ({exc}): this run ends here and a later run adopts its tombstones") from None
            root, state = _settle(hk, wanted_all, run)                  # another actor wrote between two requests: a new root, which must show the tombstones again
            if any(not state[h].tombs for h in wanted_all):
                raise DeadRun("the tombstones this run made are not all shown by a later root: this run ends here and a later run adopts them") from None
    assert st2 is not None
    # The re-read is structural only: ``verdict(None)`` skips the clock checks (round 22, the first run on a real server: a put that wrote a file a second after the run file made
    # ``now < newest`` read as "the server's clock stepped back" and sent every tombstone back).  Those checks were made at step (3), on the read the decision came from.
    verdict, why = st2.verdict(None, layers_seen=st.layers_seen)
    keep, _cand = st2.keep_set(now)
    setting2 = st2.setting("housekeeping")
    still_auto = setting2 is not None and setting2.obj["value"] == "auto"      # round 26 (Opus): a mode that was changed between the decision and this re-read is honoured: the delete below happens in this run
    everything = verdict == "refuse"                                    # a re-read that cannot be trusted names nothing it can free: every tombstone of this run goes back
    if everything:
        out.notes.append(f"the re-read refused ({why}): this run's tombstones go back")
    rec = recover.Recovery()
    renamed: "set[tuple[str, str]]" = set()

    def back(xx: str, name: str, sha: str, entry: "dict[str, Any]") -> None:
        if over_budget():
            raise DeadRun("this run is past its time budget before every rescue was made: it ends here and a later run adopts its tombstones")
        recover._rename_back(store, f"{root_path}/blobs/{xx}", name, sha, entry, rec)
        renamed.add((xx, sha))

    # this run's own tombstones: from the **proved** settle state, never from an unproved listing (round 22, Opus F2)
    for h in wanted_all:
        if (h in keep or everything) and not state[h].own and state[h].tombs:
            name = state[h].tombs[0]
            back(h[:2], name, h, state[h].entries[name])
    # the earlier runs' tombstones: the inventory is outside the chain (it only drives this; behind, it postpones a rescue)
    own = set(wanted_all)
    for xx, names in _inventory(hk, folders).items():
        for n in sorted(names):
            m = recover.TOMBSTONE.match(n)
            if m is None or m.group(1) in own or (xx, m.group(1)) in renamed:
                continue
            sha = m.group(1)
            if sha in keep and sha not in names:
                back(xx, n, sha, names[n])
                names[sha] = names[n]                                   # the object is under its own name now: a second tombstone of it is a duplicate, not a rename onto it
    out.rescued = list(rec.renamed_back)
    out.unrescued = list(rec.failed)
    named_and_gone = [h for h in wanted_all if (h in keep or everything) and not state[h].own and h not in set(out.rescued)]
    if out.unrescued or named_and_gone:
        out.notes.append(f"{len(set(out.unrescued)) + len(named_and_gone)} object(s) a reading names could not be brought back this run (the next run's inventory sees them; `get` and `verify` rescue meanwhile)")
    # the body of the done file: the tombstones this run leaves, **as the settle root listed them**, and every folder it worked in (a rename that lands late is then found next time)
    left = [h for h in wanted_all if h not in set(out.rescued)]
    if report.mode == "auto" and still_auto and not report.blocked and not report.disagreement and not everything:
        left = _delete_own(hk, report, out, state, left, keep, over_budget)
    out.left = _group(left)
    for h in batch:
        out.left.setdefault(h[:2], [])
    out.left = dict(sorted(out.left.items()))
    return out


def _delete_own(hk: "Housekeeper", report: "Report", out: Outcome, state: "dict[str, Seen]", left: "list[str]", keep: "frozenset[str] | set[str]",
                over_budget: "Callable[[], bool]") -> "list[str]":
    """**Round 25, B1: in ``auto`` mode a run deletes, by exact name, the tombstones it made (or adopted) once its re-read and rescue are done**; the server's trash then holds them
    (``recover.restore_from_trash`` brings one back, measured on CE and Pro 13.0.29: ``tools/probe_trash.py``).  Three reviewers, and a model run (one housekeeper, grace 0 and 1: SAFE;
    two housekeepers, grace 0, 1, 2: SAFE), found the week-long quarantine bought nothing the library's own history does not.  A tombstone is left when a reading names its object, when
    the object is listed under its own name with another file id, or when it is not a file.  **A duplicate** (the object listed under its own name beside the tombstone with the same file id, in the proved settle listing) goes at once, whatever the keep set says: the bytes stay under the own name (round 26, ONE: the duplicate rule is part of the run's own delete).  Returns what is left, for the done body."""
    kept: "list[str]" = []
    mine = 0
    for h in left:
        tomb = state[h].tombs[0] if state[h].tombs else None
        entry = state[h].entries.get(tomb) if tomb else None
        if tomb is None or entry is None or entry.get("type") == "dir" or over_budget():
            kept.append(h)
            continue
        twin = state[h].own_entry
        dup = bool(state[h].own and twin is not None and twin.get("type") != "dir" and entry.get("id") and twin.get("id") == entry.get("id"))
        if not dup and (h in keep or state[h].own):
            kept.append(h)                                              # a reading names it and only the tombstone holds it, or the object is listed beside it with another id
            continue                                                    # (a duplicate, the same file id beside it in the proved settle listing, goes whatever the keep set says: round 26, ONE)
        if mine >= BATCH_OBJECTS:                                       # round 26 (Opus): this run's own deletes only; what _delete_old deleted earlier does not count against them
            kept.append(h)
            continue
        try:
            hk.client.delete_file_checked(hk.store.repo_id, f"{hk.store.root}/blobs/{h[:2]}/{tomb}")
        except SeafileAPIError:
            kept.append(h)                                              # a 404 or a failed request: the tombstone is still where it was; the next run finds it
            continue
        mine += 1
        out.deleted.append(tomb)
        if dup:
            out.duplicates.append(tomb)
        out.freed_bytes += int(entry.get("size") or 0)
    return kept


@dataclass
class Seen:
    """What the settle root lists for one object: this run's tombstones of it (their entries by name), and whether its own name is listed."""

    tombs: "list[str]" = field(default_factory=list)
    own: bool = False
    entries: "dict[str, dict[str, Any]]" = field(default_factory=dict)
    own_entry: "dict[str, Any] | None" = None                           # the entry of the object's own name in the same proved listing (round 26: the duplicate rule of ``_delete_own``)


def _known_runs(report: "Report") -> "set[str]":
    """The runs that have a file in the proved ``gc/runs`` listing the decision was made through (a tombstone of any other run has no owner: an orphan)."""
    out = set()
    for e in report.runs_entries:
        m = runs_mod._RUN_FILE.match(str(e.get("name", "")))
        if m is not None:
            out.add(m.group("run"))
    return out


def _sweep_due(hk: "Housekeeper", report: "Report", now: int) -> bool:
    """True when no finished run listed within the last grace says it swept (``"swept": true`` in its done body): then this run lists every folder for orphans.  A store with no
    tombstone at all still sweeps once a grace: 257 requests, in any store size (round 23, B4)."""
    for e in report.runs_entries:
        m = runs_mod._RUN_FILE.match(str(e.get("name", "")))
        if m is None or m.group("kind") != "done" or m.group("run") == report.run:
            continue
        mtime = e.get("mtime")
        if not isinstance(mtime, int) or now - mtime >= GRACE:
            continue
        info = _body(hk, e)
        if info is not None and info.get("swept") is True:
            return False
    return True


def _delete_old(hk: "Housekeeper", report: "Report", out: Outcome, now: int) -> None:
    """**Slice 3a: delete by exact name the tombstones of finished runs a grace old.**  A run is *deletable* when it has a done file and this run's file was listed at least the grace after it
    (taken from the ``gc/runs`` listing the decision was proved through: D75).  Its tombstones are the names ``<sha>.gc-<run>`` (or ``<sha> (n).gc-<run>``) in the folders its done body lists.
    **The audit, locally, before any request:** a tombstone whose object the proved keep set holds (a visible entry of a valid layer, or an unexpired pending file) is left; so is one that is
    not a file.  At most 20 objects and 20 MiB a run.  Safe with an unproved inventory because **a finished run's tombstone names are never created again** (only run R makes ``*.gc-R`` names,
    in its own steps, before its ``.done``): the set only shrinks, so a stale listing can only miss a name or meet a 404.  Slice 3b then removes the run's two files when a full inventory shows no ``*.gc-<run>`` left."""
    store, client = hk.store, hk.client
    try:
        deletable = runs_mod.deletable_in(report.runs_entries, report.run, GRACE)
    except StoreError as exc:
        out.notes.append(str(exc))
        return
    folders: set[str] = set()
    for e in report.runs_entries:
        m = runs_mod._RUN_FILE.match(str(e.get("name", "")))
        if m is None or m.group("kind") != "done" or m.group("run") not in deletable:
            continue
        info = _body(hk, e)
        if info is None:
            folders = set(_ALL)                                         # a 0.11 or empty body: the folders are unknown, so every one is listed
            break
        folders |= set(info["tombstones"])
    if not deletable or not folders:
        return
    freed = 0
    inventory, complete = _inventory_whole(hk, None if folders == set(_ALL) else sorted(folders))      # whole: the blobs listing was had and every folder it shows was listed (a folder it no longer shows holds no name)
    holding: set[str] = set()                                           # finished runs that still have a name in the inventory after this pass
    proved: "dict[str, dict[str, dict[str, Any]] | None]" = {}          # fan-out folder -> its files listed through the decision root (slice 3c)
    _prove_twins(hk, report, inventory, deletable, proved)             # **before the first delete**: our own delete changes ``blobs/`` and the root no longer proves it (real server, round 23 drill)
    for xx, names in sorted(inventory.items()):
        for n in sorted(names):
            m = recover.TOMBSTONE.match(n)
            entry = names[n]
            if m is None or m.group(3) not in deletable:
                continue
            run = m.group(3)
            sha = m.group(1)
            size = int(entry.get("size") or 0)
            if entry.get("type") == "dir":
                holding.add(run)
                continue
            if sha in report.keep:
                # slice 3c, the duplicate rule: a reading names the object.  If the object itself is listed beside the tombstone **through the proved root** with the same file id (F8: equal ids are
                # equal bytes), the tombstone is a duplicate and goes; objects are only ever renamed, never deleted under their own name, so the bytes stay.  Otherwise (the rescue is not made
                # yet, or the listing is not proved) it is left, as in 3a.
                if not _duplicate(hk, report, xx, sha, entry, proved):
                    holding.add(run)
                    continue
                dup = True
            else:
                dup = False
            if len(out.deleted) >= BATCH_OBJECTS or (out.deleted and freed + size > BATCH_BYTES) or hk.local_now() - report.started > BUDGET:
                holding.add(run)                                        # the limit or the time budget stopped the pass: the name is still here
                continue
            try:
                client.delete_file_checked(store.repo_id, f"{store.root}/blobs/{xx}/{n}")
            except SeafileAPIError:
                holding.add(run)                                        # a 404, or a request that failed: the next run finds it (the delete is idempotent by name)
                continue
            out.deleted.append(n)
            if dup:
                out.duplicates.append(n)
            out.freed_bytes += size
            freed += size
    if not complete:
        return
    # slice 3b: a finished run with no name left in a full inventory has nothing more to delete: its two files go (the run file first: a run file alone looks dead, a done file alone does not)
    for run in sorted(deletable - holding):
        try:
            for leaf in runs_mod.files_of(store, run):                  # the run file first (``files_of``)
                client.delete_file_checked(store.repo_id, f"{store.root}/gc/runs/{leaf}")
        except (SeafileAPIError, StoreError):
            continue
        out.removed_runs.append(run)


def _duplicate(hk: "Housekeeper", report: "Report", xx: str, sha: str, entry: "dict[str, Any]", proved: "dict[str, dict[str, dict[str, Any]] | None]") -> bool:
    """Is the object ``sha`` listed under its own name with the tombstone's file id, in a listing proved through this run's root?"""
    files = proved.get(xx)
    if files is None or not entry.get("id"):
        return False
    twin = files.get(sha)
    return twin is not None and twin.get("id") == entry.get("id")


def _prove_twins(hk: "Housekeeper", report: "Report", inventory: "dict[str, dict[str, dict[str, Any]]]", deletable: "set[str]",
                 proved: "dict[str, dict[str, dict[str, Any]] | None]") -> None:
    """The proved listing of every fan-out folder that holds a tombstone whose object a reading names, taken before this pass deletes anything.  A folder that cannot be proved is ``None``
    (its tombstones stay)."""
    if report.root is None:
        return
    for xx, names in sorted(inventory.items()):
        for n, e in names.items():
            m = recover.TOMBSTONE.match(n)
            if m is not None and m.group(3) in deletable and m.group(1) in report.keep and e.get("type") != "dir" and xx not in proved:
                try:
                    proved[xx] = hk.writer.proved_entries(report.root, xx)
                except freshness.NotFresh:
                    proved[xx] = None


def _delete_expired_pending(hk: "Housekeeper", st: "Any", out: Outcome, now: int, due: "set[str]") -> None:
    """**Slice 3b (D38): delete by exact name the pending files of puts that ended long ago** (``expires + drift + grace`` past the file's listed time).  A pending file past its expiry plus
    the drift protects nothing, and every later put reads it; the grace is the margin for a put that was still unlisted when it ended.  At most 20 a run.  **A pending file stays while any
    object it names is still due** (listed under its own name and a candidate, not quarantined yet): it is what makes the object a candidate (nothing else names it), and the 20-object limit
    quarantines a large dead put over several runs (round 24, Opus: deleting it first left the rest named by nothing and never freed)."""
    store = hk.store
    for pf in sorted(st.pending, key=lambda r: r.mtime):
        if len(out.pending_deleted) >= BATCH_OBJECTS:
            return
        if pf.obj.get("for") != "put" or now <= pf.mtime + int(pf.obj["ttl"]) + ov.DRIFT + GRACE:
            continue
        if due.intersection(pf.obj["objects"]):
            continue                                                    # some of its objects are still waiting for a run to quarantine them
        try:
            hk.client.delete_file_checked(store.repo_id, f"{store.root}/{pf.path}")
        except SeafileAPIError:
            continue
        out.pending_deleted.append(pf.path)


_ALL = tuple(f"{i:02x}" for i in range(256))


def _body(hk: "Housekeeper", e: "dict[str, Any]") -> "dict[str, Any] | None":
    """The body of a done file (write-once: the cache has it by file id), or ``None`` when it has none this version can read."""
    writer = hk.writer
    data = writer.cache.body(e.get("id"), e.get("size")) if writer.cache is not None else None
    if data is None:
        data = hk.client.get_file_bytes(hk.repo, writer._folder(f"gc/runs/{e['name']}"))
        if data is not None and writer.cache is not None:
            writer.cache.put_body(e.get("id"), e.get("size"), data)
    try:
        info = json.loads(data.decode("utf-8")) if data else None
    except ValueError:
        return None
    return info if isinstance(info, dict) and isinstance(info.get("tombstones"), dict) else None


def _give_back(hk: "Housekeeper", report: "Report", shas: "list[str]", out: Outcome, why: str) -> None:
    """A run that cannot prove its re-read renames back every tombstone of its own suffix it can find (an inventory: not proved, and it does not need to be: a rename back only un-quarantines).
    What it cannot find stays in the folders of its done body, and the next run's inventory lists them."""
    store, run = hk.store, report.run
    rec = recover.Recovery()
    want = set(shas)
    for xx, names in _inventory(hk, sorted({h[:2] for h in shas})).items():
        for n in sorted(names):
            m = recover.TOMBSTONE.match(n)
            if m and m.group(3) == run and m.group(1) in want and m.group(1) not in names:
                recover._rename_back(store, f"{store.root}/blobs/{xx}", n, m.group(1), names[n], rec)
                names[m.group(1)] = names[n]
    out.rescued = list(rec.renamed_back)
    back = set(out.rescued)
    out.tombstoned = [h for h in out.tombstoned if h not in back]
    out.adopted = [h for h in out.adopted if h not in back]
    out.notes.append(f"{why}: this run renamed its tombstones back ({len(back)} of {len(want)} found) and ended with nothing quarantined; it runs again by itself")
    out.left = _group([h for h in shas if h not in back])
    for h in shas:
        out.left.setdefault(h[:2], [])
    out.left = dict(sorted(out.left.items()))


def _settle(hk: "Housekeeper", hashes: "list[str]", run: str) -> "tuple[freshness.Listing, dict[str, Seen]]":
    """One new root, and through it ``blobs/`` and each fan-out folder holding one of these objects: for each object its tombstones of this run and whether its own name is listed.  A folder
    that no longer matches the id its parent gave means another actor wrote between the two requests: the root is taken again (``ROOT_TRIES``)."""
    store, writer = hk.store, hk.writer
    last: "freshness.NotFresh | None" = None
    for _ in range(ROOT_TRIES):
        try:
            root = writer.fresh_root()
            if root.entry("blobs") is None:
                return root, {h: Seen() for h in hashes}
            blobs = freshness._child(store, root, "blobs", "the blobs folder")
            state: "dict[str, Seen]" = {}
            for xx in sorted({h[:2] for h in hashes}):
                names: "dict[str, dict[str, Any]]" = {}
                if blobs.entry(xx) is not None:
                    names = {str(e.get("name")): e for e in freshness._child(store, blobs, xx, f"the fan-out folder {xx}").entries}
                for h in (x for x in hashes if x[:2] == xx):
                    tombs = _tombs(names, h, run)
                    state[h] = Seen(tombs, h in names, {t: names[t] for t in tombs}, names.get(h))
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


def _earlier(hk: "Housekeeper", run: str, batch: "list[str]") -> "tuple[list[str] | None, set[str]]":
    """What the earlier runs left: the fan-out folders the inventory lists (this batch's, and those the earlier runs' done files name; ``None``, every folder, when a run has no done file
    or its done file has no body: a dead run, a 0.11 run) and the runs a finished run **adopted to the last tombstone** (``"adopted"`` in its done body): closed, so they are not adopted
    again and do not widen the inventory.  The bodies are write-once: they come from the cache when it has them."""
    store, writer = hk.store, hk.writer
    folders: "set[str] | None" = {h[:2] for h in batch}
    closed: set[str] = set()
    entries = store._list(f"{store.root}/gc/runs", fresh=True)
    bodies: "dict[str, dict[str, Any] | None]" = {}
    finished: set[str] = set()
    started: set[str] = set()
    for e in entries:
        m = runs_mod._RUN_FILE.match(str(e.get("name", "")))
        if m is None or e.get("type") == "dir":
            continue
        name = m.group("run")
        if m.group("kind") == "json":
            started.add(name)
            continue
        finished.add(name)
        if name in bodies:
            continue
        data = writer.cache.body(e.get("id"), e.get("size")) if writer.cache is not None else None
        if data is None:
            data = hk.client.get_file_bytes(hk.repo, writer._folder(f"gc/runs/{e['name']}"))
            if data is not None and writer.cache is not None:
                writer.cache.put_body(e.get("id"), e.get("size"), data)
        try:
            info = json.loads(data.decode("utf-8")) if data else None
        except ValueError:
            info = None
        bodies[name] = info if isinstance(info, dict) and isinstance(info.get("tombstones"), dict) else None
    for name, info in bodies.items():
        if name == run:
            continue
        if info is None:
            folders = None
        elif folders is not None:
            folders |= set(info["tombstones"])
        if info is not None:
            closed |= set(info.get("adopted") or ())
    for name in started - finished - {run}:
        if name not in closed:
            folders = None                                              # a run with no done file: its tombstones may be anywhere (until a run adopts it to the last one)
    return (None if folders is None else sorted(folders)), closed


def _inventory(hk: "Housekeeper", folders: "list[str] | None") -> "dict[str, dict[str, dict[str, Any]]]":
    return _inventory_whole(hk, folders)[0]


def _inventory_whole(hk: "Housekeeper", folders: "list[str] | None") -> "tuple[dict[str, dict[str, dict[str, Any]]], bool]":
    """The names listed in these fan-out folders (``None``: every one), by a fresh listing of ``blobs/`` and then each folder.  **Not proved**: it only drives the rescue and the adoption;
    a folder whose id no longer matches is listed once more, and none of it can free a byte."""
    store = hk.store
    blobs = store._listing(f"{store.root}/blobs", fresh=True)
    if blobs is None:
        return {}, False
    present = {str(e["name"]): e for e in blobs.entries if e.get("type") == "dir" and _FOLDER.match(str(e.get("name", "")))}
    out: "dict[str, dict[str, dict[str, Any]]]" = {}
    whole = True
    for xx in (sorted(present) if folders is None else [f for f in folders if f in present]):
        listing = store._listing(f"{store.root}/blobs/{xx}", fresh=True)
        if listing is not None and listing.oid != present[xx].get("id"):
            listing = store._listing(f"{store.root}/blobs/{xx}", fresh=True)
            if listing is not None and listing.oid != present[xx].get("id"):
                whole = False                                           # round 23, F-B (Opus): a folder that still disagrees with the id its parent gave may be a lagging copy that hides a name
        if listing is not None:
            out[xx] = {str(e.get("name")): e for e in listing.entries}
        else:
            whole = False                                               # a folder the blobs listing shows but its own listing refused: not whole
    return out, whole


def _group(shas: "list[str]") -> "dict[str, list[str]]":
    left: "dict[str, list[str]]" = {}
    for s in shas:
        left.setdefault(s[:2], []).append(s)
    return {k: sorted(v) for k, v in sorted(left.items())}
