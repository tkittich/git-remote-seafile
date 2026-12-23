"""Housekeeping of the overlay store, **slice 1: read, verdict, report** (BLOB_FOR_A_PERSON.md draft 11 section 4 (6) and section 7; DESIGN_REVIEW_TRIAGE_R17.md K27, K28).

``Housekeeper.report()`` is *report-only as the only mode*: it writes a run file and a done file under ``gc/runs/`` and **nothing else**; it renames nothing and deletes nothing.
It answers, with proofs: may this store be freed from at all (``Store.verdict``, the history guard, the owner check, the setting), what would be freed (the candidates by ``keep_set``,
checked against what a reading still returns: the run refuses and names the object when a candidate is in use), how many bytes that is, and for every
pending delete its two dates (the undo date, and the date the bytes may go: ``drift`` later).

The steps are the draft's, in the code's order:
0. the owner check (F24), the ``housekeeping`` setting, the history guard (``-1`` is full history and passes), the pre-run ``verdict(None)``: **a refusal here leaves no run file**;
1. the run file, written as a record is (upload, list, require it at its size); its listed time is this run's ``now``; ``due: []``;
2. every folder and shard it decides from, **proved** through one root listing; a record the read did not see means the read was stale: refuse;
3. ``verdict(now, ...)`` with the run file's time (a run file listed before the newest file, or far from the local clock, refuses);
4. the candidates by both routes, their sizes from proved fan-out listings;
5. the done file (also after a refusal past step 1: the run ended normally and made no tombstone, so there is nothing to adopt).
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import timezone
from typing import Any, Callable

from . import format_v1 as fmt, proof
from . import freshness
from . import overlay as ov
from . import overlay_gc, overlay_ops, recover
from . import runs as runs_mod
from . import settings
from .settings import DEFAULT_WAIT, GRACE, PRUNE_AFTER, RESTORE_QUIET, TRASH_FLOOR  # noqa: F401  (GRACE: the old shared name, still read by tests)
from .overlay_put import OverlayWriter
from ..client import SeafileAPIError
from ..units import parse_iso_time
from .store import Store, StoreError

FREEING = frozenset({"auto"})         # the modes in which a run frees bytes (slice 3a): a run that frees nothing prints no date for when space comes back
DAY = settings.DAY


UNLOCKED = "nothing is freed: 0.11 may still write to this store, and what it refers to cannot be seen from here; stop 0.11 machines writing to it and run `sfblob upgrade`"


def pins_message(pinned: "list[str]") -> str:
    shown = ", ".join(pinned[:5]) + (f" and {len(pinned) - 5} more" if len(pinned) > 5 else "")
    return (f"this store has 0.11 pins ({shown}), which keep files for 0.11 clients: nothing is freed while they exist; when no 0.11 machine uses this store, "
            "`sfblob upgrade --forget-pins` removes them")


@dataclass
class Report:
    refused: str = ""                        # why nothing was decided ("" when the run decided)
    run: str = ""
    now: "int | None" = None
    mode: str = "report-only"
    due: "list[str]" = field(default_factory=list)          # the objects both routes call candidates, sorted
    bytes_due: int = 0
    disagreement: "list[str]" = field(default_factory=list)  # objects one route calls a candidate and the other does not
    dates: "list[dict[str, Any]]" = field(default_factory=list)   # one per live delete record: path or layer, the undo date, the date the bytes may go
    dead_puts: "list[str]" = field(default_factory=list)    # objects of puts that never finished (expired pending files) among the candidates
    blocked: bool = False                    # the history guard refused to free: no space date is printed
    blocked_why: str = ""                    # the reason it said so, for the message of a run that frees nothing
    notes: "list[str]" = field(default_factory=list)
    wrote: "list[str]" = field(default_factory=list)        # every file this run wrote (the gate: only gc/runs/; the renames of slice 2 are not files)
    sizes: "dict[str, int]" = field(default_factory=dict)   # the listed size of every due object
    runs_entries: "list[dict[str, Any]]" = field(default_factory=list)   # the proved ``gc/runs`` listing the decision was made through (slice 3a deletes from it: D75)
    deleted: "list[str]" = field(default_factory=list)      # slice 3a: the tombstones this run deleted (its own and the ones it adopted), by name
    freed_bytes: int = 0
    removed_runs: "list[str]" = field(default_factory=list)  # slice 3b: finished runs whose files this run removed
    orphans_adopted: "list[str]" = field(default_factory=list)   # slice 3d (B4): tombstones whose run left no file, taken over by this run's sweep
    duplicates_deleted: "list[str]" = field(default_factory=list)   # slice 3c: tombstones deleted because the object itself is listed beside them (a proved listing, the same file id)
    root: Any = None                                        # the proved root listing the decision was made through (slice 3c lists a fan-out folder through it)
    pending_deleted: "list[str]" = field(default_factory=list)   # slice 3b: expired pending files this run deleted
    refused_deletes: int = 0                 # deletes the server refused (each is in ``notes``): ``free`` must not end in "nothing is due" and exit 0
    keep: "frozenset[str]" = frozenset()                    # the objects the proved keep set holds (the audit of slice 3a drops a tombstone whose object is in it)
    tombstoned: "list[str]" = field(default_factory=list)   # slice 2: objects renamed to ``<sha>.gc-<run>`` this run (before the rescue)
    still_present: "set[str]" = field(default_factory=set)  # settled under both names, possibly an adopted copy
    rescued: "list[str]" = field(default_factory=list)      # ... and renamed back because a reading names them
    adopted: "list[str]" = field(default_factory=list)      # ... tombstones of a provably dead run taken over
    dropped: bool = False                                    # objects of the batch were gone by the time of the settle: another run took them
    moved: bool = False                                     # refused because another actor kept writing: worth another try soon, not tomorrow
    dead: bool = False                                      # the run made a tombstone and could not prove its re-read: no done file
    renamed: bool = False                                   # the run has made (or tried) its first rename: from here an exception ends it dead
    started: float = 0.0                                    # the local time the run file was written: the budget runs from here

    @property
    def decided(self) -> bool:
        return not self.refused

    def as_json(self) -> "dict[str, Any]":
        return {"schema": 1, "mode": self.mode, "run": self.run, "refused": self.refused, "now": self.now, "candidates": len(self.due), "bytes": self.bytes_due,
                "tombstoned": len(self.tombstoned), "rescued": len(self.rescued), "adopted": len(self.adopted), "deleted": len(self.deleted), "freed_bytes": self.freed_bytes,
                "removed_runs": len(self.removed_runs), "pending_deleted": len(self.pending_deleted), "duplicates_deleted": len(self.duplicates_deleted), "orphans_adopted": len(self.orphans_adopted),
                "disagreement": self.disagreement, "dates": self.dates, "from_puts_that_never_finished": len(self.dead_puts), "notes": self.notes}


REVERT_PREFIX = "Reverted library to status at"          # the description Seafile gives the commit of a library restore (measured on CE and Pro 13.0.29, tools/probe_reuse2.py)


class HistoryUnanswered(Exception):
    """The library's commit history gave no answer: that is not "no restore": nothing is freed until it does."""


def _commit_time(c: "dict[str, Any]") -> "int | None":
    t = c.get("time")
    if isinstance(t, str):
        try:
            parsed = parse_iso_time(t)
        except ValueError:
            return None
        if parsed.tzinfo is None:          # no zone: local time or UTC, nobody can tell; the later reading, for a wait is never shortened by a guess (round 12, F9)
            return max(int(parsed.timestamp()), int(parsed.replace(tzinfo=timezone.utc).timestamp()))
        return int(parsed.timestamp())
    return t if isinstance(t, int) and not isinstance(t, bool) else None


#: The history is read a page at a time (every upload, delete and copy is one commit: a put of 2,000 files is 2,000 of them).  100 a page and 40 pages (4,000 commits) blocked every library that had had
#: one big put in the last week, for the whole week.  Seafile honours ``per_page`` up to at least 5,000
#: (CE 13.0.29: 1,000 commits in 0.5 s); a server that caps it lower says ``more`` and the loop goes on.
HISTORY_PER_PAGE = 1000
HISTORY_MAX_PAGES = 100


def last_revert(client: Any, repo_id: str, since: "int | None" = None) -> "int | None":
    """The time of the newest **library restore** in the library's own commit history (a restore is a new commit named "Reverted library to status at ..."), or ``None`` when the history
    answered and holds none.  The server keeps this, so it is known on a new machine and with no cache.  The history is read **page by page** until a commit older
    than *since* is met (one big put makes more than 100 commits), and a page that does not answer raises ``HistoryUnanswered`` instead of reading as "no restore"."""
    ask = getattr(client, "_json_or_none", None)
    if ask is None:
        raise HistoryUnanswered("the client cannot read the library's history")
    best: "int | None" = None
    for page in range(1, HISTORY_MAX_PAGES + 1):
        data = ask(f"/api/v2.1/repos/{repo_id}/history/?page={page}&per_page={HISTORY_PER_PAGE}")
        commits = data.get("data") if isinstance(data, dict) else None
        if not isinstance(commits, list):
            raise HistoryUnanswered(f"the library's history gave no answer (page {page})")
        oldest: "int | None" = None
        for c in commits:
            if not isinstance(c, dict):
                continue
            t = _commit_time(c)
            if t is None and str(c.get("description", "")).startswith(REVERT_PREFIX):
                raise HistoryUnanswered("a library restore in the history has a time that cannot be read, so whether a restore was lately made is not known (round 12, F9: it read as no restore)")
            if t is not None:
                oldest = t if oldest is None else min(oldest, t)
            if t is not None and str(c.get("description", "")).startswith(REVERT_PREFIX):
                best = t if best is None else max(best, t)
        if not data.get("more") or (since is not None and oldest is not None and oldest < since):
            return best
    raise HistoryUnanswered(f"the library's history is longer than {HISTORY_PER_PAGE * HISTORY_MAX_PAGES:,} commits inside the wait plus a week: it cannot be read through")


def history_allows(days: "int | None", wait_seconds: int) -> "tuple[bool, str]":
    """The history guard: ``-1`` is **full history** and passes; unknown refuses; a finite number must cover ``wait`` plus ``TRASH_FLOOR``."""
    if days is None:
        return False, "the library's history length is unknown: bytes are not freed until it is known (it is a setting of the library in Seafile's own settings, and only the library's owner can read it: free bytes from the owner's account)"
    if days == -1:
        return True, ""
    need = -(-(wait_seconds + TRASH_FLOOR) // DAY)
    if days < need:
        return False, f"the library keeps {days} day(s) of history and freeing needs {need} (the wait plus a week): bytes are not freed; raise the library's history in Seafile's settings (or `git-remote-seafile doctor SEAFILE-URL --set-history {need}`), or lower `sfblob config wait`"
    return True, ""


class Housekeeper:
    def __init__(self, store: Store, machine: str, *, local_now: "Callable[[], float]" = time.time, actor: "str | None" = None,
                 writer: "OverlayWriter | None" = None, mode: "str | None" = None) -> None:
        self.store = store
        self.mode = mode                                                 # what ``sfblob free`` asks for; None reads the store's own (older) setting
        self.local_now = local_now
        self.writer = writer or OverlayWriter(store, machine, now=local_now, actor=actor)
        self.client = store.client
        self.repo = store.repo_id
        self.swept = False                                              # the last run's sweep for orphan tombstones reached the end (its done body says so)
        self.held: "ov.Store | None" = None                             # the store the last attempt decided from when it had to take in records its root showed

    def _judge(self, st: ov.Store, report: Report) -> bool:
        """The mode the store's newest ``housekeeping`` setting names; True when the run must stop (and ``report.refused`` says why).  It runs on the first read and again on the
        held one: a setting that lands between the two is honoured."""
        if self.mode is not None:
            report.mode = self.mode
            return False
        setting = st.setting("housekeeping")
        mode = str(setting.obj["value"]) if setting is not None else "report-only"
        if mode == "off":
            report.refused = "freeing was switched off for this store; `sfblob free` frees it"
            return True
        if mode not in ("report-only", "tombstone", "auto"):               # fail closed: an unknown value is not a mode
            report.refused = f"the housekeeping setting is {mode!r}, which this version does not know: nothing is decided"
            return True
        report.mode = mode
        return False

    def _history(self, st: ov.Store, report: Report, now: "int | None" = None) -> None:
        """The history guard for the live waits of *st* (and the store's own wait); on the held read again, so a longer wait that landed between the reads is checked."""
        undos = st._undos_by_record()
        live = [d for d in st.deletes if (not st._cancelled(undos, d, d.obj["path"]) if d.obj["path"] is not None
                                          else not any(u.obj["paths"] == "all" for u in undos.get(d.id, ())))]
        wait_setting = st.setting("wait")                           # the store's own wait is what the next ``delete`` will write: the library must keep history for it too
        waits = [d.obj["wait"] for d in live] + [int(wait_setting.obj["value"]) if wait_setting is not None and isinstance(wait_setting.obj["value"], int) else DEFAULT_WAIT]
        ok, why = history_allows(self.client.get_history_limit(self.repo), max(waits))
        if ok and report.mode == "auto" and not recover.trash_answers(self.store):
            ok, why = False, "the library's trash did not answer: it is the safety net of every delete, so bytes are not freed until it does (D12)"
        report.blocked = not ok
        if not ok:
            report.blocked_why = why
        if not ok and why not in report.notes:
            report.notes.append(why)                                # a report-only run reports; the free path refuses *to free* and still writes its report
        # "Now" for the quiet week after a library restore: the run file's listed time when there is one, else the server's time as far as it is known (round 27, Gemini 6.3: the newest *record*
        # never moves on a quiet store, so a restore stayed "recent" for ever and ``auto`` was blocked 15 days later).
        newest = now if now is not None else overlay_ops.server_now(self.store, st)
        try:
            reverted = last_revert(self.client, self.repo, since=newest - RESTORE_QUIET)
        except HistoryUnanswered as exc:
            report.blocked = True                                   # fail closed: no answer is not "no restore"
            report.blocked_why = f"{exc}"
            note = f"{exc}: nothing is freed until it does"
            if note not in report.notes:
                report.notes.append(note)
            return
        if reverted is not None and newest - reverted < RESTORE_QUIET:
            report.blocked = True                                   # a library restore is recent: records and objects may have gone back in time; nothing is freed until ``RESTORE_QUIET`` has passed
            report.blocked_why = f"the library was restored to an older state on {overlay_ops.iso(reverted)}"
            note = f"the library was restored to an older state on {overlay_ops.iso(reverted)}: nothing is freed for 7 days after that, so what changed can be seen"
            if note not in report.notes:
                report.notes.append(note)

    def pins_held(self, root: "freshness.Listing") -> "list[str]":
        """The 0.11 pins that hold something, from listings proved through *root*.  A pin keeps objects for 0.11 clients and the keep set here reads no pin, so while one is listed nothing is freed
        .  A 0.11 writer lists its object **after** its pin is readable, so a pin written after *root* finds its object gone and uploads it again."""
        return sorted(name for name, listing in freshness.pins_view(self.store, root).items() if any(e.get("type") != "dir" for e in listing.entries))

    # ---- step 0 ----------------------------------------------------------------------------------------------------------------------------------
    def _pre(self, report: Report) -> "ov.Store | None":
        """Everything before the run file.  **A refusal here leaves no run file.**  A failure of a request is a refusal with its reason, not a traceback (the caller is inside
        ``put``'s guard)."""
        try:
            self.store.check_root(create=False)
            self.store.require_writable()                               # a later version's feature in the marker: read-only (BLOB_FORMAT_V1 section 6.2)
            risk = self.client.hidden_history_risk(self.repo, "objects", lost_raises=True) if hasattr(self.client, "hidden_history_risk") else None
            if risk:
                report.refused = risk
                return None
            root = self.writer.fresh_root()
            if root.entry("layers") is None and root.entry("pending") is None:   # the marker rule: a store is an overlay store when layers/ or pending/ is listed (section 4)
                report.refused = "this is not an overlay store (`layers/` and `pending/` are not listed): nothing is decided (`sfblob init`, or `upgrade`)"
                return None
            st = self.writer.read_store(dirs=False)                      # the housekeeper decides to free: it lists every folder itself (bodies may come from the cache)
            verdict, why = st.verdict(None, layers_seen=st.layers_seen)       # the mode comes first, as it did: a store that is off or in an unknown mode says so before anything else
            if self._judge(st, report):
                return None
            if verdict == "refuse":
                report.refused = why
                return None
            self._history(st, report)
        except (StoreError, SeafileAPIError) as exc:
            report.refused = str(exc)
            return None
        return st

    # ---- the run -----------------------------------------------------------------------------------------------------------------------------------
    def report(self) -> Report:
        report = Report()
        self.swept = False
        st = self._pre(report)
        if st is None:
            return report
        run = os.urandom(8).hex()
        report.run = run
        body = json.dumps({"due": [], "mode": report.mode, "run": run}, sort_keys=True).encode("utf-8")
        try:
            run_file = self.writer.write_named("gc/runs", f"{run}.json", body)
        except (StoreError, SeafileAPIError) as exc:                    # nothing is on the server (or only a file nobody can read as a run): a refusal, never a traceback
            report.refused = f"could not start a run: {exc}"
            return report
        report.wrote.append(run_file.path)
        report.started = self.local_now()
        now = run_file.listed
        report.now = now
        left: "dict[str, list[str]]" = {}
        closed: "list[str]" = []
        try:
            self._decide(st, report, run_file, now)                     # an exception leaves **no** done file: the run died and its tombstones are adopted
            if report.decided and report.mode in ("tombstone", "auto"):
                left, closed = self._quarantine(self.held or st, report, now)
        except overlay_gc.DeadRun as exc:                               # after the first tombstone an exception is a dead run: no done file, a later run adopts what it made
            report.refused, report.dead = str(exc), True
            return report
        except (StoreError, SeafileAPIError) as exc:                    # a failed or unproved request before any tombstone is a refusal with its reason, and the run is closed
            if report.renamed:                                          # ... but after the first rename it is a dead run: no done file, a later run adopts what it made
                report.refused, report.dead = f"{exc} (after the first rename: this run ends here and a later run adopts its tombstones)", True
                return report
            report.refused = str(exc)
        if report.decided and report.mode in ("tombstone", "auto") and report.due and not report.refused and not report.blocked and not (report.tombstoned or report.deleted or report.rescued or report.adopted or report.dropped):
            report.notes.append(f"nothing was freed: {len(report.due)} object(s) are due, and this run had spent its share of the time budget before its first rename (if this repeats, reading this store takes longer than a run is allowed: please report it)")      # a run must never be silent about that
        if report.renamed and report.started and self.local_now() - report.started > overlay_gc.BUDGET:
            report.notes.append("this run used its whole time budget: what it could not delete is listed in its done file and the next run adopts it")      # it finishes, it does not die:
                                                                        # every phase has returned, and the tombstones left are named in the done body (a dead run would be adopted whole, and the gate would never close)
        more = report.mode == "auto" and (bool(any(left.values())) or len(report.due) > len(report.tombstoned) and not report.blocked) or (report.mode == "auto" and report.moved)      # tombstones left, or due objects this run did not reach
        body = json.dumps({"tombstones": left, "adopted": sorted(closed), **({"swept": True} if self.swept else {}), **({"more": True} if more else {})}, sort_keys=True).encode("utf-8")      # the tombstones this run leaves, by folder: the next run's inventory (a 0.11 done file has no body)
        try:
            done = self.writer.write_named("gc/runs", f"{run}.done", body)   # only on a normal exit: decided, or refused past the run file
        except (StoreError, SeafileAPIError) as exc:
            report.notes.append(f"the run could not write its done file ({exc}): the next run may call it dead, and it made nothing to adopt")
            return report
        report.wrote.append(done.path)
        self._remove_closed(report, closed)
        self._prune(report, run)
        return report

    def _remove_closed(self, report: Report, closed: "list[str]") -> None:
        """After this run's ``.done`` is written: the files of the dead runs it adopted to their last tombstone (their tombstones carry this run's suffix and this run's body lists them; if this
        run had died before its done file the files would stay and the next run would adopt again).  Nothing removed a dead run's file."""
        for name in closed:          # one that is refused does not keep the others
            try:
                for leaf in runs_mod.files_of(self.store, name):
                    self.client.delete_file_checked(self.repo, self.writer._folder(f"gc/runs/{leaf}"))
                report.removed_runs.append(name)
            except (StoreError, SeafileAPIError) as exc:
                report.refused_deletes += 1
                report.notes.append(f"a closed run's files were not removed: {exc}")

    def _quarantine(self, st: ov.Store, report: Report, now: int) -> "tuple[dict[str, list[str]], list[str]]":
        out = overlay_gc.quarantine(self, report, st, report.sizes, now)
        report.tombstoned, report.rescued, report.adopted = out.tombstoned, out.rescued, out.adopted
        report.deleted, report.freed_bytes = out.deleted, out.freed_bytes
        report.dropped = bool(out.dropped)
        report.pending_deleted = out.pending_deleted
        report.refused_deletes += out.refused_deletes
        report.duplicates_deleted = out.duplicates
        report.orphans_adopted = out.orphans
        self.swept = out.swept
        report.notes.extend(out.notes)
        return out.left, out.closed

    def _left_nothing(self, name: str) -> bool:
        """A ``tombstone`` run whose done body lists no tombstone and adopted no run holds nothing: its two files go with the report-only ones, ``PRUNE_AFTER`` later."""
        body = self.client.get_file_bytes(self.repo, self.writer._folder(f"gc/runs/{name}.done"), max_bytes=fmt.MAX_COMPRESSED)
        try:
            info = json.loads(body.decode("utf-8")) if body else None
        except ValueError:
            return False
        return isinstance(info, dict) and isinstance(info.get("tombstones"), dict) and not any(info["tombstones"].values())      # a run that adopted a dead run holds nothing too: that run's files went with its done file

    def _prune(self, report: Report, run: str) -> None:
        """Remove the files of every earlier **report-only** run ``PRUNE_AFTER`` old (round 21, GLM F2: ``gc/runs/`` takes two files per run and nothing removed them; a flat folder past
        5,000 entries stops listing whole).  Only a run whose run file says it made no tombstone (``mode`` present and ``due`` empty: a 0.11 run file has no ``mode``) is touched, so
        a tombstone never loses its run file; a finished run's files are removed ``PRUNE_AFTER`` past its done file, and only once it left nothing."""
        try:
            for name in sorted(runs_mod.deletable(self.store, run, PRUNE_AFTER)):
                body = self.client.get_file_bytes(self.repo, self.writer._folder(f"gc/runs/{name}.json"), max_bytes=fmt.MAX_COMPRESSED)
                try:
                    info = json.loads(body.decode("utf-8")) if body else None
                except ValueError:
                    info = None
                if not (isinstance(info, dict) and info.get("due") == [] and self._left_nothing(name)):             # the run file's mode is the mode at its start; the done body is what the run left
                    continue
                try:
                    for leaf in runs_mod.files_of(self.store, name):
                        self.client.delete_file_checked(self.repo, self.writer._folder(f"gc/runs/{leaf}"))
                except (StoreError, SeafileAPIError) as exc:
                    report.refused_deletes += 1
                    report.notes.append(f"old run files were not removed: {exc}")
        except (StoreError, SeafileAPIError) as exc:
            report.notes.append(f"old run files were not looked at: {exc}")

    def _decide(self, st: ov.Store, report: Report, run_file: Any, now: int) -> None:
        """Everything decided from the server, through **one root that shows the run file** (the run file is the housekeeper's witness, as the pending file is a put's).  When another
        actor changed a folder under that root, the root is taken again (it must again show the run file), up to ``proof.ROOT_TRIES`` times, then the run refuses: D55 said the housekeeper
        does this, and it did not."""
        try:
            out = proof.again(lambda: self._attempt(st, report, run_file, now))
        except freshness.NotFresh:
            report.moved = True
            raise
        report.refused = out.get("refused", "")
        if "due" in out:
            report.due, report.bytes_due, report.dead_puts, report.dates = out["due"], out["bytes_due"], out["dead_puts"], out["dates"]
            report.sizes, report.runs_entries, report.keep = out["sizes"], out["runs"], out["keep"]
            report.disagreement = out["disagreement"]
            report.notes.extend(out["notes"])

    def _attempt(self, st: ov.Store, report: Report, run_file: Any, now: int) -> "dict[str, Any]":
        self.held = None
        root = self.writer.fresh_root()                 # the one root listing: the run file is proved in it and every later read descends from it
        report.root = root
        gc = freshness._child(self.store, root, "gc", "the gc folder")
        runs = freshness._child(self.store, gc, "runs", "gc/runs")
        if not any(c.rpartition("/")[2] in runs.names() for c in run_file.copies):
            raise freshness.NotFresh("the run file written a moment ago is not in the proved gc/runs listing: nothing is decided from it")
        verdict, why = st.verdict(now, layers_seen=st.layers_seen, local_now=int(self.local_now()))      # the clock checks are for the read this run's file follows
        if verdict == "refuse":
            return {"refused": why}
        stale = self.writer.stale_reads(st, root, folders=fmt.READ_ORDER, all_shards=True)
        if stale:
            # Beside a writer every refusal was a stale read (45 of 45) and 37 to 40 % of runs decided.  The put decides from the read plus the records the
            # proved root showed; so does the housekeeper: a record that lands after the root is concurrent with this run and the re-read of slice 2 rescues what it forbids.
            st = self.writer.read_proved(root)                          # one read through the root replaces the held read; a folder that is not the one its parent named is a ``NotFresh``, which ``_decide`` retries
            verdict, why = st.verdict(None, layers_seen=st.layers_seen)      # structure only: a record newer than the run file is not a clock that stepped back
            if verdict == "refuse":
                return {"refused": why}
            if self._judge(st, report):                                 # a setting or a longer wait that landed between the two reads
                return {"refused": report.refused}
            self._history(st, report, now)
            self.held = st                                              # the quarantine and the pending-file delete use the store this run decided from
        keep, cand = st.keep_set(now)
        notes: list[str] = []
        pinned = self.pins_held(root)
        if pinned:
            report.blocked = True
            report.blocked_why = pins_message(pinned)
            notes.append(report.blocked_why)
        if not self.store.locked:                       # a 0.11 object is referenced from outside the store, so while 0.11 may write here nothing is known to be unneeded
            report.blocked = True
            report.blocked_why = UNLOCKED
            notes.append(UNLOCKED)
        disagreement: list[str] = st.candidates_in_use(cand, now)      # a cheap structural check; the dumb second route stays as the test oracle only
        if disagreement:                                # report-only prints the disagreement and goes on (nothing is freed); a run that frees refuses
            notes.append(f"this run found a disagreement in its own bookkeeping ({len(disagreement)} object(s), e.g. {disagreement[0][:12]}) and frees nothing; nothing was lost, please report this line")
        folders: "dict[str, dict[str, int]]" = {}       # the fan-out folders this root listed: one proof per root, whoever asks

        def sizes_of(hashes: "list[str]") -> "dict[str, int]":
            # folder by folder: one root for every fan-out folder let any writer anywhere refuse the run; the run file is the witness each new root must show
            return self.writer.presence_folder_by_folder(hashes, root, lambda: overlay_gc._witnessed_root(self, report.run), folders=folders,
                                                         gave_up="another machine kept writing to the store while this run looked for what is due")

        sizes = sizes_of(sorted(cand))
        due = [h for h in sorted(cand) if h in sizes]   # an object the store does not list is not due: there is nothing to rename or to count (GLM F7)
        if disagreement:
            due = []                                    # a run that doubts its own keep set renames nothing either: an object the view names must not become a tombstone
        expired = {h for pf in st.pending if pf.obj["for"] == "put" and now > pf.mtime + pf.obj["ttl"] + ov.DRIFT for h in pf.obj["objects"]}
        dates = self._dates(st, sizes_of, now, space=report.mode in FREEING and not report.blocked)
        return {"runs": [dict(e) for e in runs.entries], "keep": frozenset(keep), "due": due, "sizes": {h: sizes[h] for h in due}, "bytes_due": sum(sizes[h] for h in due), "dead_puts": sorted(set(due) & expired), "dates": dates, "disagreement": disagreement, "notes": notes}

    @staticmethod
    def _dates(st: ov.Store, sizes_of: "Callable[[list[str]], dict[str, int]]", now: int = 0, *, space: bool = True) -> "list[dict[str, Any]]":
        """One row per path (or layer) that a live delete record hides something under.

        The undo date is the earliest ``free-after`` among the records that hide at least one entry of the row (a record that hides nothing does not hide the path).  **The
        dates bytes may go are the objects' own: ``Store.fates``, the one table the keep set reads** (round 21, GLM: a row built from its own records printed "space back in
        14 days" for an object a later delete of a second name kept four days longer).  An object is counted once, in the row of the entry that frees it last (ties: the
        smaller key); one that a visible entry or an unexpired pending file still names has no date and is counted nowhere; and only an object **listed in the store** counts
        (``objects`` and ``bytes``), so a row never promises bytes that are already gone.  A layer a ``delete --at`` removed is governed by that delete alone, and a record cancelled
        for everything it hides prints nothing.  ``space=False`` prints no ``space_back``: the mode does not free, and the date would be a promise nothing keeps."""
        undos, index = st._undos_by_record(), st._path_deletes()
        gone = st.gone_layers()
        fates = st.fates()
        rows: dict[str, dict[str, Any]] = {}                          # key -> {"records": {id: free_after}, "path", "layer"}
        owner: dict[str, tuple[float, str]] = {}                      # object -> (the date its latest-freeing entry frees it, that entry's row key); the latest wins, the smaller key breaks a tie
        under: dict[str, set[str]] = {}                               # row key -> every object an entry hidden under it names (the dates of a row come from these, the counts from its own)

        def row(key: str, path: "str | None", layer: "str | None") -> "dict[str, Any]":
            return rows.setdefault(key, {"records": {}, "path": path, "layer": layer})

        def claim(h: str, t: float, key: str) -> None:
            old = owner.get(h)
            if old is None or t > old[0] or (t == old[0] and key < old[1]):
                owner[h] = (t, key)

        for layer in st.valid_layers():
            if layer.id in gone:
                key = f"layer:{layer.id}"
                for d in gone[layer.id]:
                    row(key, None, layer.id)["records"][d.id] = st.free_after(d)
                t = min(max(d.mtime, layer.mtime) + d.obj["wait"] + ov.DRIFT for d in gone[layer.id])
                for h in ov.files_of(layer).values():
                    claim(h, t, key)
                    under.setdefault(key, set()).add(h)
                continue
            for p, h in ov.files_of(layer).items():
                hiding = st.hiding(layer, p, _undos=undos, _index=index)
                if not hiding:
                    continue
                dated = sorted((max(d.mtime, layer.mtime) + d.obj["wait"] + ov.DRIFT, d.obj["path"], d.id) for d in hiding)
                for d in hiding:
                    row(d.obj["path"], d.obj["path"], None)["records"][d.id] = st.free_after(d)
                    under.setdefault(d.obj["path"], set()).add(h)
                claim(h, dated[0][0], dated[0][1])                    # the earliest hiding record frees the entry, and its row owns the object if this entry frees it last
        mine: dict[str, list[str]] = {k: [] for k in rows}
        for h, (_t, key) in owner.items():
            if fates.get(h, float("inf")) != float("inf"):
                mine[key].append(h)
        sizes = sizes_of(sorted(h for hs in mine.values() for h in hs))     # one proved presence check for the whole report
        out = []
        for key in sorted(rows):
            r = rows[key]
            undo_until = min(r["records"].values()) - ov.DRIFT         # an undo record counts only if listed a drift before the record's free-after
            dates = [int(fates[h]) for h in under.get(key, ()) if fates.get(h, float("inf")) != float("inf")]
            first: "int | None" = min(dates) if dates else None        # a row that frees nothing (another path or a pending file holds the bytes) has no date a keep set backs
            last: "int | None" = max(dates) if dates else None
            listed = [h for h in mine[key] if h in sizes]
            out.append({"record": min(r["records"], key=lambda i: (r["records"][i], i)), "path": r["path"], "layer": r["layer"], "undo_until": undo_until,
                        "bytes_may_go": first, "last_bytes_may_go": last,
                        "space_back": first if space and first is not None else None,           # a rename frees no quota (F10): since round 25 (B1) an auto run deletes at once, and housekeeping runs about once a day, so the bytes go at the first daily run after the date
                        "last_space_back": last if space and last is not None else None,
                        "objects": len(listed), "bytes": sum(sizes[h] for h in listed)})
        return out

    def raise_if_refused(self, report: Report) -> None:
        if report.refused:
            raise StoreError(report.refused)
