"""Housekeeping of the overlay store, **slice 1: read, verdict, report** (BLOB_FOR_A_PERSON.md draft 11 section 4 (6) and section 7; DESIGN_REVIEW_TRIAGE_R17.md K27, K28).

``Housekeeper.report()`` is *report-only as the only mode*: it writes a run file and a done file under ``gc/runs/`` and **nothing else**; it renames nothing and deletes nothing.
It answers, with proofs: may this store be freed from at all (``Store.verdict``, the history guard, the owner check, the setting), what would be freed (the candidates by two
routes: the fast ``keep_set`` and the deliberately dumb ``keep_set_slow``: the run refuses when they disagree and names the object), how many bytes that is, and for every
pending delete its two dates (the undo date, and the date the bytes may go: ``drift`` later).

The steps are the draft's, in the code's order:
0. the owner check (F24), the ``housekeeping`` setting, the history guard (``-1`` is full history and passes), the pre-run ``verdict(None)``: **a refusal here leaves no run file**;
1. the run file, written as a record is (upload, list, require it at its size); its listed time is this run's ``now``; ``due: []`` (D28: the report-only bound is re-derived);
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
from typing import Any, Callable

from . import format_v1 as fmt
from . import freshness
from . import overlay as ov
from .overlay_put import OverlayWriter
from ..client import SeafileAPIError
from .store import Store, StoreError

GRACE = 7 * 86400                    # the tombstone grace (D15); the history guard needs ``wait + GRACE``
DAY = 86400
DEFAULT_WAIT = 7 * DAY                 # the store setting ``wait`` when none was written (draft section 3)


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
    notes: "list[str]" = field(default_factory=list)
    wrote: "list[str]" = field(default_factory=list)        # every file this run wrote (the gate: only gc/runs/)

    @property
    def decided(self) -> bool:
        return not self.refused

    def as_json(self) -> "dict[str, Any]":
        return {"schema": 1, "mode": self.mode, "run": self.run, "refused": self.refused, "now": self.now, "candidates": len(self.due), "bytes": self.bytes_due,
                "disagreement": self.disagreement, "dates": self.dates, "from_puts_that_never_finished": len(self.dead_puts), "notes": self.notes}


def history_allows(days: "int | None", wait_seconds: int) -> "tuple[bool, str]":
    """The history guard (D12; F34): ``-1`` is **full history** and passes; unknown refuses; a finite number must cover ``wait`` plus the grace."""
    if days is None:
        return False, "the library's history length is unknown: bytes are not freed until it is known (`doctor --set-history` says how)"
    if days == -1:
        return True, ""
    need = -(-(wait_seconds + GRACE) // DAY)
    if days < need:
        return False, f"the library keeps {days} day(s) of history and a delete's wait plus the grace is {need}: bytes are not freed (`doctor --set-history`)"
    return True, ""


class Housekeeper:
    def __init__(self, store: Store, machine: str, *, local_now: "Callable[[], float]" = time.time, actor: "str | None" = None,
                 writer: "OverlayWriter | None" = None) -> None:
        self.store = store
        self.local_now = local_now
        self.writer = writer or OverlayWriter(store, machine, now=local_now, actor=actor)
        self.client = store.client
        self.repo = store.repo_id

    # ---- step 0 ----------------------------------------------------------------------------------------------------------------------------------
    def _pre(self, report: Report) -> "ov.Store | None":
        """Everything before the run file.  **A refusal here leaves no run file.**  A failure of a request is a refusal with its reason, not a traceback (the caller is inside
        ``put``'s guard)."""
        try:
            self.store.check_root(create=False)
            self.store.require_writable()                               # a later version's feature in the marker: read-only (BLOB_FORMAT_V1 section 6.2)
            risk = self.client.hidden_history_risk(self.repo, "objects") if hasattr(self.client, "hidden_history_risk") else None
            if risk:
                report.refused = risk
                return None
            root = self.writer.fresh_root()
            if root.entry("layers") is None and root.entry("pending") is None:   # the marker rule: a store is an overlay store when layers/ or pending/ is listed (section 4)
                report.refused = "this is not an overlay store (`layers/` and `pending/` are not listed): nothing is decided (`sfblob init`, or `migrate`)"
                return None
            st = self.writer.read_store()
            setting = st.setting("housekeeping")
            mode = str(setting.obj["value"]) if setting is not None else "report-only"
            if mode == "off":
                report.refused = "housekeeping is off for this store (`config housekeeping report-only` turns it on)"
                return None
            if mode != "report-only":                                   # fail closed: an unknown value is not a mode (round 18, Gemini H3)
                report.refused = f"the housekeeping setting is {mode!r}, which this version does not know: nothing is decided"
                return None
            report.mode = mode
            verdict, why = st.verdict(None)
            if verdict == "refuse":
                report.refused = why
                return None
            undos = st._undos_by_record()
            live = [d for d in st.deletes if (not st._cancelled(undos, d, d.obj["path"]) if d.obj["path"] is not None
                                              else not any(u.obj["paths"] == "all" for u in undos.get(d.id, ())))]
            wait_setting = st.setting("wait")                           # the store's own wait is what the next ``delete`` will write: the library must keep history for it too (round 19, D70)
            waits = [d.obj["wait"] for d in live] + [int(wait_setting.obj["value"]) if wait_setting is not None and isinstance(wait_setting.obj["value"], int) else DEFAULT_WAIT]
            ok, why = history_allows(self.client.get_history_limit(self.repo), max(waits))
            if not ok:
                report.notes.append(why)                                # a report-only run reports; the free path refuses *to free* and still writes its report
        except (StoreError, SeafileAPIError) as exc:
            report.refused = str(exc)
            return None
        return st

    # ---- the run -----------------------------------------------------------------------------------------------------------------------------------
    def report(self) -> Report:
        report = Report()
        st = self._pre(report)
        if st is None:
            return report
        run = os.urandom(8).hex()
        report.run = run
        body = json.dumps({"due": [], "mode": report.mode, "run": run}, sort_keys=True).encode("utf-8")
        run_file = self.writer.write_named("gc/runs", f"{run}.json", body)
        report.wrote.append(run_file.path)
        now = run_file.listed
        report.now = now
        try:
            self._decide(st, report, run_file, now)                     # an exception leaves **no** done file: the run died and its tombstones are adopted (round 18, DS-r18-2)
        except (StoreError, SeafileAPIError) as exc:                    # a failed or unproved request before any tombstone is a refusal with its reason, and the run is closed (round 19, D71;
            report.refused = str(exc)                                   # slice 2 narrows this to *before the first tombstone is attempted*: after it, an exception is a dead run)
        done = self.writer.write_named("gc/runs", f"{run}.done", b"done\n")   # only on a normal exit: decided, or refused past the run file
        report.wrote.append(done.path)
        return report

    def _decide(self, st: ov.Store, report: Report, run_file: Any, now: int) -> None:
        root = self.writer.fresh_root()                 # the one root listing: the run file is proved in it and every later read descends from it (D33)
        gc = freshness._child(self.store, root, "gc", "the gc folder")
        runs = freshness._child(self.store, gc, "runs", "gc/runs")
        if not any(c.rpartition("/")[2] in runs.names() for c in run_file.copies):
            raise freshness.NotFresh("the run file written a moment ago is not in the proved gc/runs listing: nothing is decided from it")
        stale = self.writer.stale_reads(st, root, folders=fmt.READ_ORDER, all_shards=True)
        if stale:
            report.refused = f"another machine stored something while this run was reading ({len(stale)} new file(s), e.g. {stale[0]}), so this run did nothing and runs again by itself"
            return
        verdict, why = st.verdict(now, local_now=int(self.local_now()))
        if verdict == "refuse":
            report.refused = why
            return
        keep, cand = st.keep_set(now)
        _, cand_slow = st.keep_set_slow(now)
        if cand != cand_slow:                           # report-only prints the disagreement and goes on (nothing is freed); a run that frees refuses (round 18, DS-r18-12)
            report.disagreement = sorted(cand ^ cand_slow)
            report.notes.append(f"this run found a disagreement in its own bookkeeping ({len(report.disagreement)} object(s), e.g. {report.disagreement[0][:12]}) and frees nothing; nothing was lost, please report this line")
        report.due = sorted(cand)
        report.bytes_due = self._bytes(report.due, root)
        expired = {h for pf in st.pending if pf.obj["for"] == "put" and now > pf.mtime + pf.obj["ttl"] + ov.DRIFT for h in pf.obj["objects"]}
        report.dead_puts = sorted(set(report.due) & expired)
        report.dates = self._dates(st, lambda hashes: self.writer.proved_presence(hashes, root), now)

    def _bytes(self, hashes: "list[str]", root: "freshness.Listing") -> int:
        """The listed sizes of these objects from proved fan-out listings (an object not listed counts 0: it is already gone)."""
        sizes = self.writer.proved_presence(hashes, root)
        return sum(sizes.get(h, 0) for h in hashes)

    @staticmethod
    def _dates(st: ov.Store, sizes_of: "Callable[[list[str]], dict[str, int]]", now: int = 0) -> "list[dict[str, Any]]":
        """One row per path (or layer) that a live delete record hides something under (round 19, D69).  The row is built from **the entries its records hide**, not from the
        records: the undo date is the earliest ``free-after`` among the records that hide at least one entry (a record that hides nothing does not hide the path), the first and
        the last date bytes may go come from the entries (an entry that landed after its record has its own window, ``max(record, layer) + wait + drift``), and ``objects`` and
        ``bytes`` count what would actually be freed: an object some **visible** entry or an unexpired pending file still names is not counted (the same bytes under a second
        name stay).  A layer a ``delete --at`` removed is governed by that delete alone (``keep_set`` gives it precedence), and a record cancelled for everything it hides
        prints nothing."""
        undos, index = st._undos_by_record(), st._path_deletes()
        gone = st.gone_layers()
        layers = {x.id: x for x in st.valid_layers()}
        visible = {h for pf in st.pending if now <= pf.mtime + pf.obj["ttl"] + ov.DRIFT for h in pf.obj["objects"]}
        rows: dict[str, dict[str, Any]] = {}                          # key -> {"records": {id: free_after}, "hidden": [(date, hash)], "path", "layer", "first"}

        def row(key: str, path: "str | None", layer: "str | None") -> "dict[str, Any]":
            return rows.setdefault(key, {"records": {}, "hidden": [], "path": path, "layer": layer})

        for layer in layers.values():
            if layer.id in gone:
                for d in gone[layer.id]:
                    r = row(f"layer:{layer.id}", None, layer.id)
                    r["records"][d.id] = st.free_after(d)
                    r["hidden"].extend((max(d.mtime, layer.mtime) + d.obj["wait"] + ov.DRIFT, h) for h in ov.files_of(layer).values())
                continue
            for p, h in ov.files_of(layer).items():
                hiding = st.hiding(layer, p, _undos=undos, _index=index)
                if not hiding:
                    visible.add(h)
                for d in hiding:
                    r = row(d.obj["path"], d.obj["path"], None)
                    r["records"][d.id] = st.free_after(d)
                    r["hidden"].append((max(d.mtime, layer.mtime) + d.obj["wait"] + ov.DRIFT, h))
        out = []
        shown = [k for k in sorted(rows) if rows[k]["hidden"]]       # a record that hides nothing is not a row (a folder delete fully cancelled by a list-form undo)
        sizes = sizes_of(sorted({h for k in shown for _, h in rows[k]["hidden"]} - visible))       # one proved presence check for the whole report (round 19, DS19-9)
        for key in shown:
            r = rows[key]
            undo_until = min(r["records"].values())
            freed = sorted({h for _, h in r["hidden"]} - visible)
            dates = [t for t, h in r["hidden"] if h not in visible]
            out.append({"record": min(r["records"], key=lambda i: (r["records"][i], i)), "path": r["path"], "layer": r["layer"], "undo_until": undo_until,
                        "bytes_may_go": min(dates, default=undo_until + ov.DRIFT), "last_bytes_may_go": max(dates, default=undo_until + ov.DRIFT),
                        "space_back": min(dates, default=undo_until + ov.DRIFT) + GRACE,            # a rename frees no quota (F10): the bytes go a grace after they are quarantined (round 20, D92)
                        "last_space_back": max(dates, default=undo_until + ov.DRIFT) + GRACE,
                        "objects": len(freed), "bytes": sum(sizes.get(h, 0) for h in freed)})
        return out

    def raise_if_refused(self, report: Report) -> None:
        if report.refused:
            raise StoreError(report.refused)
