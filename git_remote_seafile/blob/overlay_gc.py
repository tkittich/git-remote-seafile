"""A freeing run's second half: **tombstone, re-read, rescue, and the run's own delete**.  (BLOB_FOR_A_PERSON.md draft 11 section 4 (6) steps (5) to (8); DESIGN_REVIEW_TRIAGE_R21.md D108; since round 26 (ONE) there is no grace between a tombstone and its delete).

``quarantine`` runs after the report has decided (step (4): the candidates, their sizes from proved fan-out listings) in every run.  It
*renames* a batch of due objects to ``<sha>.gc-<run>`` beside where they were: a rename frees no quota (F10), keeps the bytes and the listed time (F15), and is undone by renaming back.
It then **deletes, by exact name, the tombstones this run made or adopted** once its re-read and rescue are done (``_delete_own``: the library's trash holds
them; a duplicate, the object listed beside the tombstone with the same file id, goes whatever the keep set says).  The steps, in the order the requests are made:

5. rename every object of the batch, one request each, back to back (an answer is a hint: F6); then **one new root listing after the last rename**, through which ``blobs/`` and each
   fan-out folder holding a batch object are listed, and **every tombstone this run made must be shown** (the tombstones are the run's witness: a replica that shows them is at least
   as new as the last rename).  An object still under its own name with no tombstone: its rename did not land, send it again (three rounds); an object listed neither way is dropped
   with a note.  A mismatch between a folder and the id its parent gave means another actor wrote between the two requests: the root is taken again and must show the tombstones again.
6. the re-read, atomic only where a stale read can free bytes: through that root the chain ``pending/``, ``layers/``, ``deletes/``, ``settings/`` (each listing finished by its id), and
   **the rescue, driven by the keep set**: a tombstone whose object a reading names goes back to ``<sha>`` at once, whichever run's suffix it carries.  The inventory of the tombstones
   (the folders the earlier runs' ``.done`` bodies list, and every folder when one has no body) is **outside** the chain: it only drives the rescue and the adoption, and a stale one
   postpones a rescue (``get`` and ``verify`` rescue meanwhile), never loses bytes.
7. the ``.done``, written by the caller, **only after the re-read and the rescue**; its body lists the tombstones the run leaves, by folder.
8. adoption: a run with a run file and no done file whose run file was listed at least the budget plus a drift before this run's is **provably dead**, and (round 26) a finished run whose
   done body lists a tombstone, or cannot be read, left something: their tombstones are renamed to this run's suffix and take part in the re-read, the rescue and the delete like the batch.

A run that cannot prove its re-read (a chain that does not match three roots in a row) **gives its tombstones back and ends normally**: renaming back is always
safe (it only un-quarantines), so a busy writer makes a run that does nothing, never a dead run; whatever it could not find stays in the folders of its ``.done`` body for the next run.
**A run is dead from its first rename on**: any exception after it, a network error included, ends it with no ``.done`` (``report.renamed`` is set before the first
rename); a ``.done`` written after a tombstone without its re-read would make the run neither adoptable nor listed in any inventory.  The run's own tombstones are rescued from the **proved**
settle state (F2); the inventory (unproved) serves the earlier runs' tombstones and the adoption.  A run that adopted **all** the tombstones of a dead run names it in its ``.done`` body
(``"adopted"``): that run is closed, so it is not adopted again and does not make every later run inventory every folder (F3).  A duplicate with the
tombstone's file id goes (``_delete_own``; ``recover.rename_back`` removes the ``<sha> (n)`` a rename landed as: F8).
"""

from __future__ import annotations

import json
import os
import re
import threading
from contextlib import suppress
from dataclasses import dataclass, field
from collections.abc import Callable, Collection
from typing import TYPE_CHECKING, Any, NewType

from ..client import SeafileAPIError, _server_writes
from ..listing import holds_the_object
from . import format_v1 as fmt, proof
from . import batch_put, freshness
from . import overlay as ov
from . import recover
from . import runs as runs_mod
from .settings import PENDING_MARGIN, SWEEP_EVERY
from .store import StoreError

if TYPE_CHECKING:
    from .overlay_hk import Housekeeper, Report

BATCH_OBJECTS: "int | None" = None     # no limit of count or size; the run's time budget is the bound.  Tests and the soak set them to stress the leftover paths.
BATCH_BYTES: "int | None" = None
BUDGET = 120                          # seconds of local time a run may spend; checked between objects
RENAME_WORKERS = 4                    # renames in flight at once (see ``_run``); 1 turns the pool off
POOL_MIN = 8                          # fewer renames than this go one by one
DELETE_BATCH = 100                    # tombstones named in one batch-delete request (one library commit)
RENAME_SHARE = 1 / 3                  # the part of the budget the renames (this run's batch and what it adopts) may use: the rest is for the re-read, the rescue and the delete (round 28, Opus: with no
                                      # object limit a run that spent the whole budget on renames could delete nothing, and the next run adopted the same tombstones and did the same, every day)
SEND_AGAIN = 3                        # rounds of "its rename did not land, send it again"
_FOLDER = re.compile(r"^[0-9a-f]{2}$")


class DeadRun(StoreError):
    """The run made a tombstone and could not prove its re-read: it ends here with no ``.done`` (its tombstones are adopted by a later run)."""


class OutOfTime(DeadRun):
    """The run used its time budget before every rescue was made: there is none left to rename back what it made."""


@dataclass
class Outcome:
    tombstoned: "list[str]" = field(default_factory=list)       # objects of the batch that now hold a tombstone of this run (before the rescue)
    rescued: "list[str]" = field(default_factory=list)          # objects renamed back because a reading names them
    dropped: "list[str]" = field(default_factory=list)          # listed neither under their name nor as a tombstone: dropped from the batch
    adopted: "list[str]" = field(default_factory=list)          # tombstones of a provably dead run, renamed to this run's suffix
    unrescued: "list[str]" = field(default_factory=list)        # named by a reading and not brought back (the rename did not settle)
    stuck: "list[str]" = field(default_factory=list)            # ``unrescued`` and every other object a reading names that is not back under its name
    left: "dict[str, list[str]]" = field(default_factory=dict)  # fan-out folder -> the shas whose tombstone this run leaves (the body of the done file); the batch's folders are always keys
    deleted: "list[str]" = field(default_factory=list)          # slice 3a: tombstone names deleted this run (its own and the ones it adopted, whose object no reading names)
    freed_bytes: int = 0
    duplicates: "list[str]" = field(default_factory=list)       # slice 3c: tombstone names deleted because the object is listed beside them with the same file id
    pending_deleted: "list[str]" = field(default_factory=list)  # slice 3b: pending files past ``expires + drift + PENDING_MARGIN``, deleted by name
    closed: "list[str]" = field(default_factory=list)           # dead runs whose tombstones this run adopted to the last one (named in the done body)
    orphans: "list[str]" = field(default_factory=list)          # slice 3d (B4): tombstone names whose run has no file in ``gc/runs``, adopted by this run's sweep
    swept: bool = False                                         # the sweep ran to the last orphan: the done body says so and no run sweeps again for ``SWEEP_EVERY`` (a week)
    adopted_from: "list[tuple[str, str]]" = field(default_factory=list)   # (sha, dead run) of every adoption rename this run sent: a rename that did not land keeps its run open
    notes: "list[str]" = field(default_factory=list)
    sends: "dict[str, int]" = field(default_factory=dict)      # renames sent per object (``recover.tombstone_name``)
    refused_deletes: int = 0
    dead: "set[str]" = field(default_factory=set)              # the earlier runs whose tombstones this run was to take over
    refusal: str = ""                                          # why the server refused a rename, the first time it did
    unfinished: "set[str]" = field(default_factory=set)        # objects still set aside that this run was to free
    others: "set[str]" = field(default_factory=set)            # ... that are for another run: it may be running, or was stopped too lately to be called dead
    unlisted: "set[str]" = field(default_factory=set)          # fan-out folders ``blobs/`` shows that would not list: what is set aside there is not known


def _tombs(names: "dict[str, dict[str, Any]]", sha: str, run: "str | None" = None) -> "list[str]":
    out = []
    for n, e in names.items():
        m = recover.TOMBSTONE.fullmatch(n)
        if m and m.group(1) == sha and (run is None or recover.run_of(m.group(3)) == run) and e.get("type") != "dir":
            out.append(n)
    return sorted(out)


def quarantine(hk: "Housekeeper", report: "Report", st: ov.Store, sizes: "dict[str, int]", now: int) -> Outcome:
    out = Outcome()
    run, store, client = report.run, hk.store, hk.client
    started = report.started or hk.local_now()                          # the budget runs from the run file, not from here
    root_path = store.root

    def over_budget() -> bool:
        return hk.local_now() - started > BUDGET

    rename_clock: "list[float | None]" = [None]                         # when the first rename was sent: the renames' share of the budget runs from there (a long read before them is not theirs: round 28 probe, 2,000 files: the read took the whole share and no object was ever renamed)

    def over_rename_share() -> bool:
        if over_budget():
            return True
        return rename_clock[0] is not None and hk.local_now() - rename_clock[0] > BUDGET * RENAME_SHARE

    def share_clock(share: float) -> "Callable[[], bool]":
        """A phase's share of the budget, counted from **its own start**: a long read before it is not its time.  The run's budget still bounds all."""
        begun = hk.local_now()
        return lambda: over_budget() or hk.local_now() - begun > BUDGET * share

    # ---- the expired pending files (what a finished run quarantined is adopted below, round 26: there is no grace to wait for any more) -----------------------------------
    if not report.blocked and not report.disagreement:
        _delete_expired_pending(hk, st, out, now, set(report.due), report.keep, share_clock(1 / 6))      # at most a sixth of the budget
        _sweep_staging(hk, out, share_clock(1 / 6))
    elif not report.blocked:                  # (a blocked run's reason is already a note: said once, round 28, Gemini 5.1)
        out.notes.append("this run frees nothing: the run's own check of its work found something wrong")

    # ---- the batch -------------------------------------------------------------------------------------------------------------------------------
    # A run that is blocked (the library's history is too short to free anything) or that doubts its own keep set renames no *new* object (it still adopts the leftovers of runs that died, not those of finished runs: round 28, Opus 1.c): the tombstones it
    # would make could not be deleted, and in a library with no history they would only be leftovers.  It still reports what is due.
    order = [] if (report.blocked or report.disagreement) else sorted(report.due, reverse=int(run, 16) % 2 == 1)          # two housekeepers then work from the two ends
    batch: list[str] = []
    total = 0
    for h in order:
        size = sizes.get(h, 0)
        if BATCH_BYTES is not None and size > BATCH_BYTES:
            continue                                                    # (only when a test sets a size limit) an object over it waits
        if (BATCH_OBJECTS is not None and len(batch) >= BATCH_OBJECTS) or (BATCH_BYTES is not None and total + size > BATCH_BYTES) or over_rename_share():
            break
        batch.append(h)
        total += size

    # ---- what the earlier runs left, and which of them are closed -------------------------------------------------------------------------------------
    folders, closed, leftovers = _earlier(hk, run, batch)               # ``folders``: where tombstones may be (``None``: anywhere); ``closed``: runs a finished run adopted to the last tombstone

    # ---- (8) the adoption of a provably dead run's tombstones, and of a finished run's leftovers ---------------------------------------
    dead = sorted(r for r in runs_mod.adoptable(store, run, BUDGET + ov.DRIFT) if r not in closed)
    dead_only = bool(dead)
    if not report.blocked and not report.disagreement:
        dead = sorted(set(dead) | leftovers)                            # one rule, no grace: what a finished run left goes through this run's re-read and its own delete
    out.dead = set(dead)
    adopted: list[tuple[str, str]] = []                                # (fan-out folder, sha)
    sends: "dict[str, int]" = out.sends                              # how many renames of each object this run has sent: each gets a name of its own
    known = _known_runs(report)
    sweep = _sweep_due(hk, report, now)                                 # B4: once a week (``SWEEP_EVERY``), every folder is listed for tombstones whose run left no file
    if dead or sweep:
        left_of_dead: "dict[str, int]" = {}
        left_orphans = 0
        inventory, whole = _inventory_whole(hk, None if (dead_only or sweep) else folders, out.unlisted)
        strangers = sweep and any((m := recover.TOMBSTONE.fullmatch(n)) and recover.run_of(m.group(3)) not in known | {run} for names in inventory.values() for n in names)
        if strangers:                                                 # runs that began after the decision are not orphans: judged against a run list newer than the inventory
            alive = _runs_listed_now(hk, run)
            if alive is None:
                sweep = False                                         # none proved: no orphan is judged this time
            else:
                known = known | alive
        collected = not (sweep and (report.blocked or report.disagreement))          # a run that was to look at the numbered copies and was blocked did not sweep: its done body must not say so (round 12, F6)
        if sweep and not report.blocked and not report.disagreement:
            collected = _collect_copies(hk, report, out, inventory, share_clock(1 / 3))      # BACKLOG 11e, in the weekly sweep
            if report.refused:                                   # no follow-up quarantine on an unproved move
                return out
        for xx, names in inventory.items():
            for n in sorted(names):
                m = recover.TOMBSTONE.fullmatch(n)
                made = recover.run_of(m.group(3)) if m else ""
                orphan = bool(m and sweep and made not in known and made != run)
                if not (m and (made in dead or orphan)):
                    continue
                if (BATCH_OBJECTS is None or len(adopted) < BATCH_OBJECTS) and not over_rename_share():
                    if rename_clock[0] is None:
                        rename_clock[0] = hk.local_now()
                    report.renamed = True                               # from here on an exception ends the run dead
                    try:
                        client.rename_entry_result(store.repo_id, f"{root_path}/blobs/{xx}/{n}", recover.tombstone_name(m.group(1), run, sends.get(m.group(1), 0)))
                    except SeafileAPIError as exc:
                        out.refusal = out.refusal or str(exc)           # the answer is a hint: the listing below decides
                    sends[m.group(1)] = sends.get(m.group(1), 0) + 1
                    adopted.append((xx, m.group(1)))
                    out.adopted_from.append((m.group(1), made))
                    if orphan:
                        out.orphans.append(n)
                elif orphan:
                    left_orphans += 1
                else:
                    left_of_dead[made] = left_of_dead.get(made, 0) + 1
        out.closed = [r for r in dead if not left_of_dead.get(r)] if whole else []      # adopted to the last tombstone (or it had none): never adopted again; a folder that disagreed with its parent may hide a name
        out.swept = sweep and whole and collected and left_orphans == 0              # a sweep whose listings were not whole did not sweep
        if folders is not None and (dead_only or sweep):
            folders = None                                              # a dead run's tombstones may be anywhere: this run lists every folder once

    wanted = sorted(set(batch) | {s for _, s in adopted})
    try:
        return _run(hk, report, st, now, out, batch, adopted, wanted, folders, started, rename_clock)
    except OutOfTime:
        raise                                                           # no time to give back: a later run adopts what is left
    except DeadRun as exc:
        _give_back(hk, report, wanted, out, str(exc))                   # three roots that do not match: rename back what this run made and end normally
        return out


def _run(hk: "Housekeeper", report: "Report", st: ov.Store, now: int, out: Outcome, batch: "list[str]", adopted: "list[tuple[str, str]]", wanted: "list[str]",
         folders: "list[str] | None", started: float, rename_clock: "list[float | None]") -> Outcome:
    run, store, client = report.run, hk.store, hk.client
    root_path = store.root

    def over_budget() -> bool:
        return hk.local_now() - started > BUDGET

    # ---- (5) rename, settle, send again ------------------------------------------------------------------------------------------------------------
    if folders is not None:
        folders = sorted(set(folders) | {h[:2] for h in wanted})
    if not wanted and folders == []:
        return out                                                      # nothing to make and nothing earlier left: no re-read
    state = Settled({})
    witness = ""
    todo = list(batch)
    attempted: "set[str]" = set()                                      # the objects whose rename was sent: only those are settled again and named in the done body
    gate = threading.Lock()
    sent_now = [0]

    def rename_one(h: str) -> bool:
        with gate:
            first = rename_clock[0]
            if first is None:
                first = rename_clock[0] = hk.local_now()
            if hk.local_now() - first > BUDGET * RENAME_SHARE or over_budget():
                return False                                        # what is left under its own name is due again next run (it was never renamed: nothing to give back)
            report.renamed = True                                   # from here on an exception ends the run dead
            attempted.add(h)
            sent_now[0] += 1
            send = out.sends.get(h, 0)
            out.sends[h] = send + 1
        try:
            client.rename_entry_result(store.repo_id, f"{root_path}/blobs/{h[:2]}/{h}", recover.tombstone_name(h, run, send))
        except SeafileAPIError as exc:
            out.refusal = out.refusal or str(exc)                   # an answer, or the lack of one, is not an outcome (F3, F4, F9)
        return True

    for _ in range(SEND_AGAIN):
        sent_now[0] = 0
        if RENAME_WORKERS > 1 and len(todo) >= POOL_MIN:                # adaptive up to RENAME_WORKERS (BACKLOG 11l); round 28: renames of different objects are independent; the server commits one at a time, and four at once were 2.4 times faster than one on CE 13.0.29 (eight were slower)
            _server_writes(todo, rename_one, RENAME_WORKERS)
        else:
            for h in todo:
                if not rename_one(h):
                    break
        sent = sent_now[0]
        if not wanted:
            break
        if state and sent == 0:
            break                                                       # nothing was sent this round (the share is spent): a settle would list every folder again to learn nothing new
        witness = _settle_witness(hk, run)                         # after the sends of this round
        state = _settle(hk, wanted, run, witness)
        todo = [h for h in batch if not state[h].tombs and state[h].own]    # no tombstone and still under its own name: the rename did not land
        if not todo:
            break
    out.dropped = [h for h in batch if not state[h].tombs and not state[h].own]
    if out.dropped:
        out.notes.append(f"{len(out.dropped)} object(s) were neither under their name nor quarantined (an earlier run freed them, or they were never uploaded): left out, e.g. {out.dropped[0][:12]}")
    out.tombstoned = [h for h in batch if state[h].tombs]
    # A tombstone may be an adoption alone. Keep it in the inventory but
    # never credit a new quarantine while the original is still listed.
    report.still_present = {h for h in out.tombstoned if state[h].own}
    out.adopted = [s for _, s in adopted if state[s].tombs]
    unlanded = {r for s, r in out.adopted_from if s not in set(out.adopted)}      # an adoption rename that was answered and did not land (or whose object is gone): the tombstone may still be under the dead run's suffix
    if unlanded:
        out.closed = [r for r in out.closed if r not in unlanded]       # round 23, F-A (Opus): that run's files stay and a later run adopts it again

    # ---- (6) the re-read through the settle root, and the rescue ---------------------------------------------------------------------------------
    wanted_all = sorted(set(out.tombstoned) | set(out.adopted))
    if wanted_all:
        witness = _settle_witness(hk, run)                         # after the tombstones were SEEN: a rename can land long after it was sent
    def reread() -> "tuple[ov.Store, list[str]]":
        # one root for the four record folders and the pins (never split: tools/proof_model.py), newer than every tombstone this run may delete
        root = _root_showing(hk, witness) if witness else hk.writer.unproved_root()
        return _read_through(hk, root), hk.pins_held(root)          # a 0.11 pin written since the decision (its put saw the object before the rename): every tombstone goes back

    try:
        st2, pinned = proof.again(reread, proof.ROOT_TRIES)
    except freshness.NotFresh as exc:
        raise DeadRun(f"the re-read could not be proved after {proof.ROOT_TRIES} roots ({exc}): this run ends here and a later run adopts its tombstones") from None
    # The re-read is structural only: ``verdict(None)`` skips the clock checks (round 22, the first run on a real server: a put that wrote a file a second after the run file made
    # ``now < newest`` read as "the server's clock stepped back" and sent every tombstone back).  Those checks were made at step (3), on the read the decision came from.
    # Every layer the decision was made from must still be there, not only those the cache knew: a new machine's cache knows none, and a library put back meanwhile looked like an empty store.
    verdict, why = st2.verdict(None, layers_seen=st.layers_seen | {x.id for x in st.valid_layers()})
    if verdict != "refuse" and wanted_all and not report.blocked:          # and the marker, after that read: one put back says that 0.11 writes here, or that names are owed (W743)
        owed = store.names_owed_now()
        if owed or not store.locked:
            verdict, why = "refuse", "the store was put back to an earlier state, or an upgrade of it began, while this run worked"
    keep = _reread_keep(st2, now)
    everything = verdict == "refuse" or bool(pinned)                    # a re-read that cannot be trusted (or that shows a 0.11 pin) names nothing it can free: every tombstone of this run goes back
    if verdict == "refuse":
        out.notes.append(f"the re-read refused ({why}): this run's tombstones go back")
    elif pinned and wanted_all:
        out.notes.append(f"0.11 pins are listed ({', '.join(pinned[:5])}): this run's tombstones go back")
    rec = recover.Recovery()
    renamed: "set[tuple[str, str]]" = set()
    sizes: "dict[str, int]" = {}          # what the layers say an object's size is; made at the first rescue

    def back(xx: str, sha: str, names: "dict[str, dict[str, Any]]") -> None:
        if over_budget():
            raise OutOfTime("this run is past its time budget before every rescue was made: it ends here and a later run adopts its tombstones")
        if not sizes:
            sizes.update({h: size for layer in st2.valid_layers() for h, size, _m, _x in ov.entries_of(layer).values()})
        recover.rename_whole_back(store, f"{root_path}/blobs/{xx}", sha, names, rec, sizes.get(sha), read=False)
        renamed.add((xx, sha))

    # this run's own tombstones: from the **proved** settle state, never from an unproved listing
    for h in wanted_all:
        if (h in keep or everything) and not state[h].own and state[h].tombs:
            back(h[:2], h, state[h].entries)
    # the earlier runs' tombstones: the inventory is outside the chain (it only drives this; behind, it postpones a rescue)
    own = set(wanted_all)
    for xx, names in _inventory_whole(hk, folders, out.unlisted)[0].items():
        for n in sorted(names):
            m = recover.TOMBSTONE.fullmatch(n)
            if m is None or m.group(1) in own or (xx, m.group(1)) in renamed:
                continue
            sha = m.group(1)
            if sha in keep and sha not in names:
                back(xx, sha, names)          # and not again for its second tombstone (``renamed``): that is a duplicate, not a rename onto it
            else:
                (out.unfinished if recover.run_of(m.group(3)) in out.dead else out.others).add(sha)          # it takes its space still
    if out.refusal and (todo or out.unfinished):
        out.notes.append(f"{len(todo) + len(out.unfinished)} object(s) could not be set aside: a rename was refused: {out.refusal}")
    if everything:
        out.unfinished.update(wanted_all)                               # sent back: due again
    out.rescued = list(rec.renamed_back)
    out.unrescued = list(rec.failed)
    named_and_gone = [h for h in wanted_all if (h in keep or everything) and not state[h].own and h not in set(out.rescued)]
    out.stuck = sorted({name[:64] for name in out.unrescued} | set(named_and_gone))          # hashes: a failed rename back is recorded under its tombstone's name
    if out.stuck:
        out.notes.append(f"{len(out.stuck)} object(s) a reading names could not be brought back this run (the next run's inventory sees them; `get` and `verify` rescue meanwhile)")
    # the body of the done file: the tombstones this run leaves, **as the settle root listed them**, and every folder it worked in (a rename that lands late is then found next time)
    rescued = set(out.rescued)
    left = [h for h in wanted_all if h not in rescued]
    extras = [h for h in wanted_all if h in rescued and len(state[h].tombs) > 1]       # a numbered second tombstone of a rescued object is still there: the body must list it
    if not report.blocked and not report.disagreement and not everything:
        left = _delete_own(hk, report, out, state, left, keep, over_budget)
    left = left + extras
    out.left = _group(left)
    for h in batch:
        if h in attempted:
            out.left.setdefault(h[:2], [])                              # (an object never renamed has no tombstone anywhere: it is not a folder a later run must look in)
    out.left = dict(sorted(out.left.items()))
    return out


def _still_listed(hk: "Housekeeper", out: Outcome, parent: str, sent: int) -> "set[str] | None":
    """The names *parent* lists after *sent* deletes.  ``None``: none was sent, or it cannot be told, which is said: nothing is counted as deleted and every tombstone stays on the list."""
    if not sent:
        return None
    try:
        return {str(e.get("name")) for e in hk.client.list_dir(hk.store.repo_id, parent, fresh=True)}
    except SeafileAPIError as exc:
        out.notes.append(f"{sent} {'delete was' if sent == 1 else 'deletes were'} sent and could not be confirmed: {exc}; not counted as freed, and the next run looks again")
        return None


def _delete_own(hk: "Housekeeper", report: "Report", out: Outcome, state: Settled, left: "list[str]", keep: Reread,
                over_budget: "Callable[[], bool]") -> "list[str]":
    """**A run deletes, by exact name, the tombstones it made (or adopted) once its re-read and rescue are done**; the server's trash then holds them
    (``recover.restore_from_trash`` brings one back, measured on CE and Pro 13.0.29: ``tools/probe_trash.py``).  Three reviewers, and a model run (one housekeeper, grace 0 and 1: SAFE;
    two housekeepers, grace 0, 1, 2: SAFE), found the week-long quarantine bought nothing the library's own history does not.  A tombstone is left when a reading names its object, when
    the object is listed under its own name with another file id, or when it is not a file.  **A duplicate** (the object listed under its own name beside the tombstone with the same file id, in the proved settle listing) goes at once, whatever the keep set says: the bytes stay under the own name.  Returns what is left, for the done body."""
    kept: "set[str]" = set()
    plan: "dict[str, list[tuple[str, str, int, bool]]]" = {}              # fan-out folder -> (object, tombstone, size, is a duplicate) to delete
    mine, freed, beside = 0, 0, 0
    for h in left:
        if not state[h].tombs:
            kept.add(h)
            continue
        twin = state[h].own_entry
        for tomb in state[h].tombs:                                     # every tombstone of this object this run holds (a numbered second one too: round 27, Opus), each judged alone
            entry = state[h].entries.get(tomb)
            if entry is None or entry.get("type") == "dir":
                kept.add(h)
                continue
            dup = bool(state[h].own and twin is not None and twin.get("type") != "dir" and entry.get("id") and twin.get("id") == entry.get("id"))
            if not dup and (h in keep or state[h].own):
                beside += bool(state[h].own)
                kept.add(h)                                             # a reading names it and only the tombstone holds it, or the object is listed beside it with another id
                continue                                                # (a duplicate, the same file id beside it in the proved settle listing, goes whatever the keep set says: round 26, ONE)
            size = int(entry.get("size") or 0)
            if (BATCH_OBJECTS is not None and mine >= BATCH_OBJECTS) or (BATCH_BYTES is not None and mine and freed + size > BATCH_BYTES):
                kept.add(h)
                continue
            plan.setdefault(h[:2], []).append((h, tomb, size, dup))
            mine += 1
            freed += size
    if beside:
        out.notes.append(f"{beside} set-aside {'copy is' if beside == 1 else 'copies are'} kept: the object is listed under its own name beside it with other contents "
                         "(`sfblob status --verify --deep` checks that object)")
    # **Batch delete**: the tombstones of one fan-out folder go in one request per DELETE_BATCH (one library commit: 60 in 0.08 s against 2.6 s one by one on CE 13.0.29), and a fresh listing of the folder says which are gone.  The names are files the proved settle listing showed; a name already gone is ignored by the server, so what the listing shows decides, never the answer.
    for xx, items in sorted(plan.items()):
        parent = f"{hk.store.root}/blobs/{xx}"
        names = [tomb for _h, tomb, _s, _d in items]
        sent = 0
        for k in range(0, len(names), DELETE_BATCH):
            if over_budget():
                break                                                   # the rest stays: it is in the done body and the next run adopts it
            try:
                hk.client.batch_delete_files(hk.store.repo_id, parent, names[k:k + DELETE_BATCH])
                sent += len(names[k:k + DELETE_BATCH])
            except SeafileAPIError as exc:
                out.refused_deletes += 1
                out.notes.append(f"a delete was refused and its files stay for the next run: {exc}")
                break
        still = _still_listed(hk, out, parent, sent)
        for h, tomb, size, dup in items:
            if still is None or tomb in still or (not dup and h in still):
                kept.add(h)                                             # still listed, not confirmed, or renamed back to its own name under us: nothing was freed of it
                out.unfinished |= {h} if still is None or tomb in still else set()
                continue
            out.deleted.append(tomb)
            if dup:
                out.duplicates.append(tomb)
            out.freed_bytes += size
    return [h for h in left if h in kept]


@dataclass
class Seen:
    """What the settle root lists for one object: this run's tombstones of it (their entries by name), and whether its own name is listed."""

    tombs: "list[str]" = field(default_factory=list)
    own: bool = False
    entries: "dict[str, dict[str, Any]]" = field(default_factory=dict)
    own_entry: "dict[str, Any] | None" = None                           # the entry of the object's own name in the same proved listing


#: R1: what a delete is decided from has a type that only the proof makes.  ``Settled`` comes out of ``_settle`` (listings through a root that shows the settle witness), ``Reread`` out of
#: ``_reread_keep`` (the records read through one root newer than every tombstone).  A plain listing or a keep set of an earlier read does not type-check as either.
Settled = NewType("Settled", "dict[str, Seen]")
Reread = NewType("Reread", "frozenset[str]")


def _reread_keep(st2: ov.Store, now: int) -> Reread:
    return Reread(frozenset(st2.keep_set(now)[0]))


def _known_runs(report: "Report") -> "set[str]":
    """The runs that have a file in the proved ``gc/runs`` listing the decision was made through (a tombstone of any other run has no owner: an orphan)."""
    out = set()
    for e in report.runs_entries:
        m = runs_mod._RUN_FILE.fullmatch(str(e.get("name", "")))
        if m is not None:
            out.add(m.group("run"))
    return out


def _sweep_due(hk: "Housekeeper", report: "Report", now: int) -> bool:
    """True when no finished run listed within the last ``SWEEP_EVERY`` says it swept (``"swept": true`` in its done body): then this run lists every folder for orphans.  A store with no
    tombstone at all still sweeps once a week: 257 requests, in any store size."""
    for e in report.runs_entries:
        m = runs_mod._RUN_FILE.fullmatch(str(e.get("name", "")))
        if m is None or m.group("kind") != "done" or m.group("run") == report.run:
            continue
        mtime = e.get("mtime")
        if not isinstance(mtime, int) or now - mtime >= SWEEP_EVERY:
            continue
        info = _body(hk, e)
        if info is not None and info.get("swept") is True:
            return False
    return True


def _blob_folders(hk: "Housekeeper") -> "dict[str, Any] | None":
    """The fan-out folders a fresh listing of ``blobs/`` shows, with their ids; ``None`` when there is no ``blobs/`` (its parent does not list it either)."""
    blobs = hk.store._listing(f"{hk.store.root}/blobs", fresh=True)
    return None if blobs is None else {str(e["name"]): e.get("id") for e in blobs.entries if e.get("type") == "dir" and _FOLDER.match(str(e.get("name", "")))}


class _StillThere:
    """Whether any file of an object is in ``blobs/``, under its own name or another; a folder that cannot be told counts as holding it.  Each folder is listed once."""

    def __init__(self, hk: "Housekeeper") -> None:
        self.hk = hk
        self.folders: "dict[str, Any] | None" = None
        self.held: "dict[str, set[str] | None]" = {}

    def __call__(self, sha: str) -> bool:
        if self.folders is None:
            self.folders = _blob_folders(self.hk) or {}
        xx = sha[:2]
        if xx not in self.folders:
            return False
        if xx not in self.held:
            listing, agrees = _sweep_listing(self.hk, xx, self.folders[xx])
            self.held[xx] = {str(e.get("name"))[:64] for e in listing.entries} if listing is not None and agrees else None
        there = self.held[xx]
        return there is None or sha in there


def _delete_expired_pending(hk: "Housekeeper", st: "Any", out: Outcome, now: int, due: "set[str]", keep: "Collection[str]", out_of_time: "Callable[[], bool]") -> None:
    """**Slice 3b: delete by exact name the pending files of puts and upgrades that ended long ago** (``expires + drift + PENDING_MARGIN`` past the file's listed time).  A pending file past its expiry plus
    the drift protects nothing, and every later put reads it; the margin is for a put that was still unlisted when it ended.  The run's time budget bounds it.  **A pending file stays while any
    object it names is still due** (listed under its own name and a candidate, not quarantined yet): it is what makes the object a candidate (nothing else names it), and the time budget
    may quarantine a large dead put over several runs.  **It stays too while a file of such an object is there under any name**: a tombstone of a dead run is not due, and a run that renamed
    it back after its pending file was gone left bytes no run ever called a candidate, with "nothing is due" (W593)."""
    store = hk.store
    from .overlay_migrate import names_owed
    still_there, owed, waiting = _StillThere(hk), names_owed(st), False
    for pf in sorted(st.pending, key=lambda r: r.mtime):
        if (BATCH_OBJECTS is not None and len(out.pending_deleted) >= BATCH_OBJECTS) or out_of_time():
            return
        if pf.obj.get("for") == "undo" and pf.obj["objects"] or now <= pf.mtime + int(pf.obj["ttl"]) + ov.DRIFT + PENDING_MARGIN:
            continue
        if due.intersection(pf.obj["objects"]):
            continue                                                    # some of its objects are still waiting for a run to quarantine them
        if any(still_there(h) for h in pf.obj["objects"] if h not in keep):
            continue
        if pf.obj["for"] == "name" and any(still_there(h) for h in pf.obj["objects"] if h in owed):
            if not waiting:          # nothing else says that they are to have a name: without it a put and a delete of the same bytes made them garbage
                out.notes.append("an upgrade was stopped before it had named what it found, and those files are kept: run `sfblob upgrade` again")
            waiting = True
            continue
        try:
            hk.client.delete_file_checked(store.repo_id, f"{store.root}/{pf.path}")
        except SeafileAPIError as exc:
            out.refused_deletes += 1
            out.notes.append(f"a finished put's record was not removed: {exc}")
            continue
        out.pending_deleted.append(pf.path)


_COPY = recover.COPY
_DUP = recover.DUP          # a numbered copy this sweep set aside under a name of its own: ``<sha>.dup-<run>-<k>``, never used twice


def _witnessed_root(hk: "Housekeeper", run: str) -> freshness.Shown:
    """A root that shows **this run's file** under ``gc/runs``: a root with no witness may be a lagging server's old one (PROTOCOL I9; round 32, Gemini 2.1).  Raises ``NotFresh``."""
    root = freshness.Shown(hk.writer.unproved_root())
    freshness.require_shown(hk.store, root, "gc/runs", lambda n: n.startswith(run) and n.endswith(".json"),
                            "the run file written by this run is not in the proved gc/runs listing: nothing is decided from it")
    return root


def _is_the_object(hk: "Housekeeper", path: str, sha: str) -> bool:
    """Whether the file at *path* holds the bytes *sha* names, hashed as they arrive."""
    return holds_the_object(hk.client, hk.store.repo_id, path, sha) is True


#: bytes of one numbered copy the sweep will download to check (about the run's budget at 2 MiB/s)
COPY_READ_LIMIT = 256 * 1024 * 1024


def _confirmed_moves(hk: "Housekeeper", run: str, xx: str, renamed: "set[str]", aside: "set[str]", out_of_time: "Callable[[], bool]") -> "dict[str, dict[str, Any]]":
    """After the sends, prove each requested landing. A competing writer can have supplied the plain file, even one of the right size."""
    after = hk.writer.proved_entries(_root_showing(hk, _settle_witness(hk, run)), xx)
    if not aside.issubset(after):                         # each target was unique to this run and has not yet been handed to the duplicate collector
        raise StoreError("a numbered copy is not listed under its requested name")
    for sha in sorted(renamed):
        if (sha not in after or out_of_time() or int(after[sha].get("size") or 0) > COPY_READ_LIMIT
                or not _is_the_object(hk, f"{hk.store.blob_dir(sha)}/{sha}", sha)):
            raise StoreError("an object could not be verified under its own name")
    return after


def _collect_copies(hk: "Housekeeper", report: "Report", out: "Outcome", inventory: "dict[str, dict[str, dict[str, Any]]]", out_of_time: "Callable[[], bool]") -> bool:
    """**Numbered copies ``<sha> (N)`` in ``blobs/``.**  The server makes one when two writes meet a taken name; no writer relies on it.  Nothing is ever deleted *by the name the server
    gave* (round 33: a delete or a repeated delete of ``<sha> (1)`` can land on a newer file of that name).  The protocol (``Q-Copy``, ISSUES_0.12 A10, model-checked over every interleaving
    with a lagging replica, a late rename, a concurrent put and a concurrent run):

    * a copy that is the **only file of an object the keep set names** is downloaded, hashed and renamed back (a rename onto a name that exists only makes another copy);
    * any other copy beside a listed ``<sha>`` is **renamed to a name of its own**, ``<sha>.dup-<run>-<k>``, which no one ever uses again;
    * the folder is listed again through a witness written **after** the renames (a sent rename is not a landed one), and each ``.dup-`` name shown is decided: it is **deleted by its own
      name** when ``<sha>`` is listed with the same file id, or when ``<sha>`` is downloaded and hashes right; it is renamed back onto ``<sha>`` when that name is gone and its own bytes hash
      right; in every other case it stays and the run says so.  A rename that lands late is found by the next run, which decides it the same way.

    ``False`` when a folder was not looked at to the end (time, no fresh root, a failed request): the sweep is then not done.  Each run starts at another folder and no kind goes
    first: one large damaged object used up the time of every run, and no folder after it was ever looked at (W594)."""
    folders = sorted(xx for xx, names in inventory.items() if any(_COPY.fullmatch(n) or _DUP.fullmatch(n) for n in names))
    first = int(report.run, 16) % len(folders) if folders else 0
    folders = folders[first:] + folders[:first]
    restored = freed = 0
    freed_bytes = 0
    spare: "list[str]" = []
    kept: "list[str]" = []
    complete = True
    counter = 0
    looked = 0
    for xx in folders:
        if out_of_time():
            complete = False
            break
        looked += 1
        try:
            # a root of its own for every folder: our own rename changes the ids above it
            entries = hk.writer.proved_entries(_witnessed_root(hk, report.run), xx)
            sorted_ = _sort_copies(hk, report, out, entries, out_of_time, counter)
            renamed, aside, counter = sorted_.renamed, sorted_.aside, sorted_.counter
            spare.extend(sorted_.spare)
            complete = complete and sorted_.complete
            if renamed or aside or any(_DUP.fullmatch(n) for n in entries):         # the listing after what was sent decides, through a witness written after the sends
                after = _confirmed_moves(hk, report.run, xx, renamed, aside, out_of_time)
                restored += len(renamed)
                done = _decide_dups(hk, after, out_of_time)
                freed, freed_bytes = freed + done.freed, freed_bytes + done.freed_bytes
                kept.extend(done.kept)
                complete = complete and done.complete
                if done.renamed:                           # the witness above predates any .dup- rescue
                    _confirmed_moves(hk, report.run, xx, done.renamed, set(), out_of_time)
                    restored += len(done.renamed)
        except (SeafileAPIError, StoreError) as exc:
            report.refused = f"could not confirm the numbered copies in blobs/{xx} ({exc}). Run 'sfblob free' again"
            complete = False
            break
    _say_copies(out, restored, freed, freed_bytes, kept, spare)
    if not complete and not report.refused and out_of_time():          # not of a copy too large to check, which has a line of its own
        out.notes.append(f"numbered copies in blobs/: this run's time ended at folder {looked} of {len(folders)} that hold some; the next `sfblob free` goes on with the others")
    return complete


@dataclass
class _Sorted:
    renamed: "set[str]" = field(default_factory=set)         # requested plain names, still to be proved
    aside: "set[str]" = field(default_factory=set)           # requested one-use names
    spare: "list[str]" = field(default_factory=list)         # copies left as they are
    counter: int = 0
    complete: bool = True


def _sort_copies(hk: "Housekeeper", report: "Report", out: "Outcome", entries: "dict[str, dict[str, Any]]", out_of_time: "Callable[[], bool]", counter: int) -> _Sorted:
    """One fan-out folder: each numbered copy is renamed back (the only file of an object in use), set aside under ``<sha>.dup-<run>-<k>`` (``<sha>`` is listed), or left."""
    store, client = hk.store, hk.client
    got = _Sorted(counter=counter)
    for name in sorted(entries):
        m = _COPY.fullmatch(name)
        if m is None or entries[name].get("type") == "dir":
            continue
        if out_of_time():
            got.complete = False
            break
        sha, path = m.group(1), f"{store.blob_dir(m.group(1))}/{name}"
        if sha in entries or sha in got.renamed or _tombs(entries, sha) or sha not in report.keep:
            if not _tombs(entries, sha) and entries.get(sha, {}).get("type") != "dir":          # beside a listed ``<sha>`` or not: the copy is set aside, and ``_decide_dup`` judges it from a proved listing
                got.counter += 1
                target = f"{sha}.dup-{report.run}-{got.counter}"
                got.aside.add(target)
                with suppress(SeafileAPIError, StoreError):       # only the witnessed listing decides, including when the reply was lost
                    client.rename_entry_result(store.repo_id, path, target)
            else:
                got.spare.append(path)
            continue
        if int(entries[name].get("size") or 0) > COPY_READ_LIMIT:          # it would outlast the run: said, with what to do
            out.notes.append(f"{path} may be the only copy of an object in use and is too large to check here: if `status --verify` says it is gone, rename it to {sha} in the web interface")
            got.complete = False                                    # not looked at: the note comes again, not a week of silence
            continue
        if not _is_the_object(hk, path, sha):
            got.spare.append(path)
            continue
        got.renamed.add(sha)
        with suppress(SeafileAPIError, StoreError):
            client.rename_entry_result(store.repo_id, path, sha)
    return got


@dataclass
class _DupsDone:
    renamed: "set[str]" = field(default_factory=set)
    freed: int = 0
    freed_bytes: int = 0
    kept: "list[str]" = field(default_factory=list)
    complete: bool = True


def _decide_dups(hk: "Housekeeper", after: "dict[str, dict[str, Any]]", out_of_time: "Callable[[], bool]") -> _DupsDone:
    """Decide every ``<sha>.dup-...`` the proved listing *after* shows, until time runs out."""
    done = _DupsDone()
    for name in sorted(after):
        d = _DUP.fullmatch(name)
        if d is None or after[name].get("type") == "dir":
            continue
        if out_of_time():
            done.complete = False
            break
        if d.group(1) in done.renamed:                  # the same stale absence must not send another copy onto the same name
            continue
        verdict = _decide_dup(hk, after, name, d.group(1))
        if verdict == "freed":
            done.freed += 1
            done.freed_bytes += int(after[name].get("size") or 0)
        elif verdict == "sent":
            done.renamed.add(d.group(1))
        else:
            done.kept.append(f"{hk.store.blob_dir(d.group(1))}/{name}")
    return done


def _say_copies(out: "Outcome", restored: int, freed: int, freed_bytes: int, kept: "list[str]", spare: "list[str]") -> None:
    if restored:
        out.notes.append(f"numbered copies in blobs/: verified {restored} object(s) under their own name")
    if freed:
        out.notes.append(f"numbered copies in blobs/: freed {freed} duplicate(s), {freed_bytes:,} bytes, after the object under its own name was proved")
    if kept or spare:
        # Even a plain file of the right size can be corrupt. The copy beside
        # it or beside a tombstone may be the only good one.
        out.notes.append(f"{len(kept) + len(spare)} numbered copy(ies) in blobs/ remain, for example {(kept or spare)[0]}. "
                         "For recovery, keep every copy and check the stored bytes with `sfblob status --verify --deep`")


def _decide_dup(hk: "Housekeeper", after: "dict[str, dict[str, Any]]", name: str, sha: str) -> str:
    """One ``<sha>.dup-<run>-<k>`` the proved listing *after* shows: ``"freed"`` (deleted by its own name, because ``<sha>`` is listed with the same file id or hashes right), ``"sent"``
    (requested its own name after it hashed right, to be proved afterwards) or ``"kept"``.  The name is unique, so a delete that is sent twice can only meet this file."""
    store, client = hk.store, hk.client
    dup, own = after[name], after.get(sha)
    dup_path, own_path = f"{store.blob_dir(sha)}/{name}", f"{store.blob_dir(sha)}/{sha}"
    try:
        if own is not None and own.get("type") != "dir":
            same = bool(own.get("id")) and own.get("id") == dup.get("id")
            if not same:
                if int(own.get("size") or 0) > COPY_READ_LIMIT or not _is_the_object(hk, own_path, sha):
                    return "kept"
            client.delete_file_checked(store.repo_id, dup_path)
            return "freed"
        if _tombs(after, sha) or int(dup.get("size") or 0) > COPY_READ_LIMIT or not _is_the_object(hk, dup_path, sha):
            return "kept"
        with suppress(SeafileAPIError, StoreError):
            client.rename_entry_result(store.repo_id, dup_path, sha)
        return "sent"
    except (SeafileAPIError, StoreError):
        return "kept"


def _sweep_staging(hk: "Housekeeper", out: "Outcome", out_of_time: "Callable[[], bool]") -> None:
    """**Slice 3: remove ``staging/<id>/`` when no pending file <id> exists** (a put that was killed, or that made its folder after its pending file had expired and gone: model
    ``tools/batch_model.py``).  Both folders are listed **through one root**, so a staging folder that shows has its pending file showing too (the pending file is written, and read back, before
    the folder is made).  A pending file deleted by this run leaves its folder to this same pass.  Best effort and bounded: the next run goes on."""
    store = hk.store
    removed = held = 0
    try:
        root = hk.writer.unproved_root()
        if root.entry("staging") is None:
            return
        staged = freshness._child(store, root, "staging", "the staging folder")
        live: "set[str]" = set()
        if root.entry("pending") is not None:
            for name in freshness._child(store, root, "pending", "the pending folder").names():
                parsed = fmt.parse_path(f"pending/{name}")
                if parsed is not None:
                    live.add(parsed[2])
        for e in staged.entries:
            if out_of_time():
                break
            if batch_put.is_a_puts_folder(e) and str(e.get("name")) not in live:
                folder = f"{store.root}/staging/{e['name']}"
                size = sum(int(f.get("size") or 0) for f in hk.client.list_dir(store.repo_id, folder, fresh=True))
                try:
                    hk.client.delete_entry(store.repo_id, folder)
                except SeafileAPIError as exc:
                    out.refused_deletes += 1
                    out.notes.append(f"a staging folder was not removed: {exc}")
                    continue
                removed, held = removed + 1, held + size
    except (freshness.NotFresh, SeafileAPIError, StoreError) as exc:
        out.notes.append(f"the staging folder could not be looked through ({exc}): what puts that did not finish left there is removed by a later `sfblob free`")
    finally:
        if removed:
            out.notes.append(f"removed {removed} staging folder{'s' if removed != 1 else ''} left by puts that did not finish ({held:,} bytes)")


def _done_info(data: "bytes | None") -> "dict[str, Any] | None":
    try:
        info = json.loads(data.decode("utf-8")) if data else None
    except ValueError:
        return None
    return info if isinstance(info, dict) and isinstance(info.get("tombstones"), dict) else None


def _body(hk: "Housekeeper", e: "dict[str, Any]") -> "dict[str, Any] | None":
    """The body of a done file (write-once: the cache has it by file id), or ``None`` when it has none this version can read.  It is used and cached only when it checks out: the size its
    listing gave and a done body this version reads (BACKLOG 11c; a cut download or a file swapped after its listing is not kept under this id)."""
    writer = hk.writer
    data = writer.cache.body(e.get("id"), e.get("size")) if writer.cache is not None else None
    if data is not None:
        return _done_info(data)
    data = hk.client.get_file_bytes(hk.repo, writer._folder(f"gc/runs/{e['name']}"), max_bytes=fmt.MAX_COMPRESSED)
    if data is None or (isinstance(e.get("size"), int) and len(data) != e["size"]):
        return None
    info = _done_info(data)
    if info is not None and writer.cache is not None:
        writer.cache.put_body(e.get("id"), e.get("size"), data)
    return info


def _give_back(hk: "Housekeeper", report: "Report", shas: "list[str]", out: Outcome, why: str) -> None:
    """A run that cannot prove its re-read renames back every tombstone of its own suffix it can find (an inventory: not proved, and it does not need to be: a rename back only un-quarantines).
    What it cannot find stays in the folders of its done body, and the next run's inventory lists them."""
    store, run = hk.store, report.run
    rec = recover.Recovery()
    want = set(shas)
    out.unfinished.update(want)
    listed = _inventory(hk, sorted({h[:2] for h in shas}))
    for xx, names in listed.items():
        for n in sorted(names):
            m = recover.TOMBSTONE.fullmatch(n)
            if m and recover.run_of(m.group(3)) == run and m.group(1) in want and m.group(1) not in names:
                own = {k: e for k, e in names.items() if (k_m := recover.TOMBSTONE.fullmatch(k)) and recover.run_of(k_m.group(3)) == run}
                recover.rename_whole_back(store, f"{store.root}/blobs/{xx}", m.group(1), own, rec, read=False)
                names[m.group(1)] = names[n]
    out.rescued = list(rec.renamed_back)
    back = set(out.rescued)
    out.tombstoned = [h for h in out.tombstoned if h not in back]
    out.adopted = [h for h in out.adopted if h not in back]
    out.stuck = sorted({name[:64] for name in rec.failed})          # listed as tombstones and not renamed back; what was never renamed is not among them
    lost = [h for h in want - back - set(out.stuck) if h not in listed.get(h[:2], {})]
    kept = (f"{len(out.stuck)} stay set aside; a later run takes them over" if out.stuck else f"{len(lost)} were not found: a later run looks for them" if lost
            else "ended with nothing quarantined; run `sfblob free` again")
    out.notes.append(f"{why}: this run renamed its tombstones back ({len(back)} of {len(want)} found) and {kept}")
    out.left = _group([h for h in shas if h not in back])
    for h in shas:
        out.left.setdefault(h[:2], [])
    out.left = dict(sorted(out.left.items()))


def _runs_listed_now(hk: "Housekeeper", run: str) -> "set[str] | None":
    """Every run id with a run or done file in ``gc/runs``, through a root that shows a witness written **now**: a run whose tombstones were just listed wrote its run file before them.  ``None``: not proved."""
    try:
        witness = _settle_witness(hk, run)
        names = _runs_showing(hk, witness)[1].names()
    except (freshness.NotFresh, StoreError, SeafileAPIError):
        return None
    return {m.group("run") for n in names if (m := runs_mod._RUN_FILE.fullmatch(str(n)))}          # as ``_known_runs``: its run or done file


def _settle_witness(hk: "Housekeeper", run: str) -> str:
    """Write ``gc/runs/settle-<run>-<random>``: a root that shows it is newer than everything that had **landed** when it was written, whatever folder is then listed through it.
    Written after each round of sends (for the settle) and once more after the settle has seen the tombstones (for the re-read): a sent rename is not a landed one (specs
    HOUSEKEEPING_PROOF.md section 3).  ``runs.files_of`` removes it with the run."""
    name = f"settle-{run}-{os.urandom(6).hex()}"
    hk.writer.write_named("gc/runs", name, os.urandom(16).hex().encode("ascii"))
    return name


def _root_showing(hk: "Housekeeper", witness: str) -> freshness.Shown:
    """A new root that leads to a ``gc/runs`` listing showing *witness*; ``NotFresh`` otherwise."""
    return _runs_showing(hk, witness)[0]


def _runs_showing(hk: "Housekeeper", witness: str) -> "tuple[freshness.Shown, freshness.Listing]":
    """That root, and the ``gc/runs`` listing that showed it."""
    root = freshness.Shown(hk.writer.unproved_root())
    return root, freshness.require_shown(hk.store, root, "gc/runs", lambda n: n == witness, "the witness written after the renames is not in the proved gc/runs listing: nothing is decided from it")


def _settle(hk: "Housekeeper", hashes: "list[str]", run: str, witness: str) -> Settled:
    """For each object its tombstones of this run and whether its own name is listed, **each fan-out folder through any root that shows the settle witness** (one root for all of them
    let a writer anywhere undo the run: round 34).  Gives up after ``proof.STALL_TRIES`` roots in a row that proved no further folder."""
    store = hk.store
    state = Settled({})
    todo = sorted({h[:2] for h in hashes})
    wanted = len(todo)

    def attempt() -> None:
        root = _root_showing(hk, witness)
        blobs = freshness._child(store, root, "blobs", "the blobs folder") if root.entry("blobs") is not None else None
        last: "freshness.NotFresh | None" = None
        for xx in list(todo):
            names: "dict[str, dict[str, Any]]" = {}
            if blobs is not None and blobs.entry(xx) is not None:
                try:
                    names = {str(e.get("name")): e for e in freshness._child(store, blobs, xx, f"the fan-out folder {xx}").entries}
                except freshness.NotFresh as exc:       # another writer in this folder: it is asked again, the others are kept
                    last = exc
                    continue
            for h in (x for x in hashes if x[:2] == xx):
                tombs = _tombs(names, h, run)
                state[h] = Seen(tombs, h in names, {t: names[t] for t in tombs}, names.get(h))
            todo.remove(xx)
        if last is not None:
            raise last

    if todo:
        proof.while_progressing(attempt, lambda: wanted - len(todo),
                                lambda exc: DeadRun(f"the listing after the renames could not be proved after {proof.STALL_TRIES} roots ({exc}): this run ends here and a later run adopts its tombstones"))
    return state


def _read_through(hk: "Housekeeper", root: "freshness.Listing") -> ov.Store:
    """``pending/``, ``layers/``, ``deletes/`` and ``settings/`` in that order, each listing proved against the id its parent's entry gave, through *root* (a ``NotFresh`` means another
    actor wrote between two requests)."""
    store, writer = hk.store, hk.writer
    files: "list[tuple[str, int, bytes]]" = []
    writer._held = []
    for top in fmt.READ_ORDER:
        if root.entry(top) is None:
            continue
        listing = freshness._child(store, root, top, f"the {top} folder")
        for e in listing.entries:
            if e.get("type") == "dir":
                inner = freshness._child(store, listing, str(e["name"]), f"{top}/{e['name']}")
                writer._prefetch(f"{top}/{e['name']}", inner.entries)
                for f in inner.entries:
                    if f.get("type") == "dir":
                        files.append((f"{top}/{e['name']}/{f['name']}", int(f.get("mtime") or 0), b""))
                        continue
                    got = writer._read(f"{top}/{e['name']}/{f['name']}", f)
                    if got is not None:
                        files.append(got)
                writer._admit_held(f"{top}/{e['name']}", inner.oid)
            else:
                got = writer._read(f"{top}/{e['name']}", e)
                if got is not None:
                    files.append(got)
                elif top == "pending":                            # its put may have written the layer after this listing: neither would be read
                    raise freshness.NotFresh(f"pending/{e['name']} is listed through the re-read root and is gone: the listing is older than the file")
        writer._admit_held(top, listing.oid)
    return ov.load(files)


def _earlier(hk: "Housekeeper", run: str, batch: "list[str]") -> "tuple[list[str] | None, set[str], set[str]]":
    """What the earlier runs left: the fan-out folders the inventory lists (this batch's, and those the earlier runs' done files name; ``None``, every folder, when a run has no done file
    or its done file has no body: a dead run, a 0.11 run) and the runs a finished run **adopted to the last tombstone** (``"adopted"`` in its done body): closed, so they are not adopted
    again and do not widen the inventory.  The bodies are write-once: they come from the cache when it has them."""
    store = hk.store
    folders: "set[str] | None" = {h[:2] for h in batch}
    closed: set[str] = set()
    entries = store._list(f"{store.root}/gc/runs", fresh=True)
    bodies: "dict[str, dict[str, Any] | None]" = {}
    finished: set[str] = set()
    started: set[str] = set()
    for e in entries:
        m = runs_mod._RUN_FILE.fullmatch(str(e.get("name", "")))
        if m is None or e.get("type") == "dir":
            continue
        name = m.group("run")
        if m.group("kind") == "json":
            started.add(name)
            continue
        finished.add(name)
        if name in bodies:
            continue
        bodies[name] = _body(hk, e)
    leftovers: set[str] = set()                                         # finished runs whose done body lists a tombstone: the next run adopts them
    for name, info in bodies.items():
        if name == run:
            continue
        if info is None:
            folders = None
            leftovers.add(name)                                         # a finished run whose body cannot be read may hold tombstones anywhere: the next run lists every folder and adopts its names
        elif folders is not None:
            folders |= set(info["tombstones"])
        if info is not None:
            closed |= set(info.get("adopted") or ())
            if any(info["tombstones"].values()):
                leftovers.add(name)
    for name in started - finished - {run}:
        if name not in closed:
            folders = None                                              # a run with no done file: its tombstones may be anywhere (until a run adopts it to the last one)
    return (None if folders is None else sorted(folders)), closed, leftovers - closed


def _inventory(hk: "Housekeeper", folders: "list[str] | None") -> "dict[str, dict[str, dict[str, Any]]]":
    return _inventory_whole(hk, folders)[0]


def _sweep_listing(hk: "Housekeeper", xx: str, parent_id: Any) -> "tuple[freshness.Listing | None, bool]":
    """One fan-out folder of a sweep: its listing, or ``None`` when it cannot be told now, and whether it agrees with the id ``blobs/`` gave for it."""
    store = hk.store
    try:
        listing = store._listing(f"{store.root}/blobs/{xx}", fresh=True)
        if listing is None or listing.oid == parent_id:
            return listing, True
        listing = store._listing(f"{store.root}/blobs/{xx}", fresh=True)
    except freshness.NotFresh:
        return None, True
    # round 23, F-B (Opus): a folder that still disagrees with the id its parent gave may be a lagging copy that hides a name
    return listing, listing is None or listing.oid == parent_id


def _inventory_whole(hk: "Housekeeper", folders: "list[str] | None", unlisted: "set[str] | None" = None) -> "tuple[dict[str, dict[str, dict[str, Any]]], bool]":
    """The names listed in these fan-out folders (``None``: every one), by a fresh listing of ``blobs/`` and then each folder.  **Not proved**: it only drives the rescue and the adoption;
    a folder whose id no longer matches is listed once more, and none of it can free a byte.  *unlisted* gets the folders ``blobs/`` shows that would not list."""
    present = _blob_folders(hk)
    if present is None:
        return {}, False
    out: "dict[str, dict[str, dict[str, Any]]]" = {}
    whole = True
    for xx in (sorted(present) if folders is None else [f for f in folders if f in present]):
        listing, agrees = _sweep_listing(hk, xx, present[xx])
        whole = whole and agrees
        if listing is not None:
            out[xx] = {str(e.get("name")): e for e in listing.entries}
        else:
            whole = False                                               # a folder the blobs listing shows but its own listing refused: not whole
            if unlisted is not None:
                unlisted.add(xx)
    return out, whole


def _group(shas: "list[str]") -> "dict[str, list[str]]":
    left: "dict[str, list[str]]" = {}
    for s in shas:
        left.setdefault(s[:2], []).append(s)
    return {k: sorted(v) for k, v in sorted(left.items())}
