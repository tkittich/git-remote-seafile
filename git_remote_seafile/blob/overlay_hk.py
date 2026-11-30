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
            live = [d for d in st.deletes if not any(u.obj["paths"] == "all" for u in undos.get(d.id, ()))]
            waits = [d.obj["wait"] for d in live] or [0]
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
        self._decide(st, report, run_file, now)                         # an exception leaves **no** done file: the run died and its tombstones are adopted (round 18, DS-r18-2)
        done = self.writer.write_named("gc/runs", f"{run}.done", b"done\n")   # only on a normal exit: decided, or refused past the run file
        report.wrote.append(done.path)
        return report

    def _decide(self, st: ov.Store, report: Report, run_file: Any, now: int) -> None:
        root = self.writer.fresh_root()                 # the one root listing: the run file is proved in it and every later read descends from it (D33)
        gc = freshness._child(self.store, root, "gc", "the gc folder")
        runs = freshness._child(self.store, gc, "runs", "gc/runs")
        if run_file.copies[0].rpartition("/")[2] not in runs.names():
            raise freshness.NotFresh("the run file written a moment ago is not in the proved gc/runs listing: nothing is decided from it")
        stale = self.writer.stale_reads(st, root, folders=fmt.READ_ORDER, all_shards=True)
        if stale:
            report.refused = f"the read of the store was stale (it did not see {len(stale)} file(s), e.g. {stale[0]}): nothing is decided from it"
            return
        verdict, why = st.verdict(now, local_now=int(self.local_now()))
        if verdict == "refuse":
            report.refused = why
            return
        keep, cand = st.keep_set(now)
        _, cand_slow = st.keep_set_slow(now)
        if cand != cand_slow:                           # report-only prints the disagreement and goes on (nothing is freed); a run that frees refuses (round 18, DS-r18-12)
            report.disagreement = sorted(cand ^ cand_slow)
            report.notes.append(f"the two routes to the candidates disagree on {len(report.disagreement)} object(s), e.g. {report.disagreement[0][:12]}: a run that frees refuses")
        report.due = sorted(cand)
        report.bytes_due = self._bytes(report.due, root)
        expired = {h for pf in st.pending if pf.obj["for"] == "put" and now > pf.mtime + pf.obj["ttl"] + ov.DRIFT for h in pf.obj["objects"]}
        report.dead_puts = sorted(set(report.due) & expired)
        report.dates = self._dates(st, lambda hashes: self._bytes(hashes, root))

    def _bytes(self, hashes: "list[str]", root: "freshness.Listing") -> int:
        """The listed sizes of these objects from proved fan-out listings (an object not listed counts 0: it is already gone)."""
        sizes = self.writer.proved_presence(hashes, root)
        return sum(sizes.get(h, 0) for h in hashes)

    @staticmethod
    def _dates(st: ov.Store, bytes_of: "Callable[[list[str]], int]") -> "list[dict[str, Any]]":
        """One row per path (or layer) with a live delete record, the **earliest** record's dates: the undo date a person is told, the date the first bytes may go and the
        date the last may (an entry that landed after its record has its own window, ``max(record, layer) + wait + drift``), how many objects and bytes the record hides.
        A record cancelled for all it hides (``"all"``, or a list-form undo covering its path) is not printed."""
        undos = st._undos_by_record()
        layers = {x.id: x for x in st.valid_layers()}
        rows: dict[str, dict[str, Any]] = {}
        for d in sorted(st.deletes, key=lambda x: x.key):
            if any(u.obj["paths"] == "all" for u in undos.get(d.id, ())):
                continue
            path = d.obj["path"]
            if path is not None and st._cancelled(undos, d, path):
                continue
            hidden: list[tuple[int, str]] = []                          # (the date this entry's bytes may go, its object)
            if path is not None:
                for layer in layers.values():
                    for p, h in ov.files_of(layer).items():
                        if ov.under(p, path) and d in st.hiding(layer, p, _undos=undos):
                            hidden.append((max(d.mtime, layer.mtime) + d.obj["wait"] + ov.DRIFT, h))
            elif d.obj["layer"] in layers:
                layer = layers[d.obj["layer"]]
                hidden = [(max(d.mtime, layer.mtime) + d.obj["wait"] + ov.DRIFT, h) for h in ov.files_of(layer).values()]
            undo_until = st.free_after(d)
            row = {"record": d.id, "path": path, "layer": d.obj["layer"], "undo_until": undo_until,
                   "bytes_may_go": min([t for t, _ in hidden], default=undo_until + ov.DRIFT), "last_bytes_may_go": max([t for t, _ in hidden], default=undo_until + ov.DRIFT),
                   "objects": len({h for _, h in hidden}), "bytes": bytes_of(sorted({h for _, h in hidden}))}
            key = path if path is not None else f"layer:{d.obj['layer']}"
            if key not in rows or row["undo_until"] < rows[key]["undo_until"]:
                rows[key] = row                                         # two records for one path print one row: the earliest undo date (section 7)
        return [rows[k] for k in sorted(rows)]

    def raise_if_refused(self, report: Report) -> None:
        if report.refused:
            raise StoreError(report.refused)
