"""The run files of ``gc`` (PROTOCOL.md section 4 and 9, STORE.md D6): a start, an end, and the clock between them.

``gc/runs/<run>.json`` is written **first** and never rewritten; ``gc/runs/<run>.done`` is written, write-once, when the run ends normally.
Time is read from the server, never a local clock: the **listed mtime** of a run file (F15: a fresh upload's mtime is the ``Date`` second
of its commit and is kept across renames), so a machine whose clock is fast or jumps can only delay a deletion.

The rule this module serves (the model's ``done_file``): a run may delete only the tombstones of a run that **has a done file** which is
at least the grace old *by the run files' mtimes*.  A run with no done file died or is still going: its tombstones are **adopted**
(renamed to the new run's suffix and quarantined again), never deleted.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..client import SeafileAPIError
from .store import StoreError, _failure

if TYPE_CHECKING:
    from .store import Store

GC = "gc"
RUNS = "runs"
DAY = 86400


@dataclass(frozen=True)
class Run:
    name: str
    started: "int | None"          # the listed mtime of ``<run>.json``
    finished: "int | None"         # the listed mtime of ``<run>.done``; ``None``: it died, or it is still going


def new_run_name() -> str:
    return os.urandom(8).hex()


def _folder(store: "Store") -> str:
    return f"{store.root}/{GC}/{RUNS}"


def start(store: "Store", run: str, due: "list[str]") -> None:
    """Write the run file first (write-once): its listed mtime is this run's time; it carries the list of due objects."""
    store.require_writable()
    body = json.dumps({"run": run, "due": sorted(due)}, sort_keys=True).encode("utf-8")
    try:
        store.client.upload_file(store.repo_id, _folder(store), f"{run}.json", body, replace=False)
    except SeafileAPIError as exc:
        raise _failure(f"could not write the run file for {run}: {exc}", exc) from None
    if _mtime(store, f"{run}.json") is None:
        raise StoreError(f"the run file for {run} was written but is not listed: this run does not go on")


def finish(store: "Store", run: str) -> None:
    """Write the done file, write-once, when the run ends normally (a run that died never does)."""
    store.require_writable()
    try:
        store.client.upload_file(store.repo_id, _folder(store), f"{run}.done", b"done\n", replace=False)
    except SeafileAPIError as exc:
        raise _failure(f"could not write the done file for {run}: {exc}", exc) from None
    if _mtime(store, f"{run}.done") is None:
        raise StoreError(f"the done file for {run} was written but is not listed: this run is not finished")


_RUN_FILE = re.compile(r"^(?P<run>[^ /()]+?)(?: \(\d+\))?\.(?P<kind>json|done)$")


def _mtime(store: "Store", name: str) -> "int | None":
    """The listed time of a run file: the earliest of the file and its server-made ` (n)` copies (a retried upload lands twice: PROTOCOL F28)."""
    found = []
    for entry in store._list(_folder(store), fresh=True):
        m = _RUN_FILE.match(str(entry.get("name", "")))
        if m and f"{m.group('run')}.{m.group('kind')}" == name and entry.get("type") != "dir":
            value = entry.get("mtime")
            if isinstance(value, int) and not isinstance(value, bool):
                found.append(int(value))
    return min(found) if found else None


def runs(store: "Store") -> "dict[str, Run]":
    """Every run the store's ``gc/runs/`` shows, from one fresh listing."""
    started: "dict[str, int]" = {}
    finished: "dict[str, int]" = {}
    for entry in store._list(_folder(store), fresh=True):
        mtime = entry.get("mtime")
        m = _RUN_FILE.match(str(entry.get("name", "")))
        if m is None or entry.get("type") == "dir" or not isinstance(mtime, int) or isinstance(mtime, bool):
            continue
        table = started if m.group("kind") == "json" else finished          # a ` (1)` copy is the same file, listed at the earliest copy (round 17)
        table[m.group("run")] = min(mtime, table.get(m.group("run"), mtime))
    return {r: Run(r, started.get(r), finished.get(r)) for r in sorted(set(started) | set(finished))}


def deletable(store: "Store", this_run: str, grace_seconds: int) -> "set[str]":
    """The earlier runs whose tombstones *this_run* may delete: a done file, and this run's file written at least the grace after it.

    Measured between two run files' listed mtimes.  A run with no done file is never in the set (it is adopted, not deleted)."""
    known = runs(store)
    me = known.get(this_run)
    if me is None or me.started is None:
        raise StoreError(f"the run file for {this_run} is not listed: nothing is deleted without it")
    return {name for name, run in known.items()
            if name != this_run and run.finished is not None and me.started - run.finished >= grace_seconds}


def deletable_in(entries: "list[dict]", this_run: str, grace_seconds: int) -> "set[str]":
    """``deletable`` from a listing the caller already **proved** (the housekeeper's ``gc/runs`` through its root: D75) instead of a second, unproved one.  Same rule: an earlier run with a done
    file, and this run's file listed at least the grace after it (the earliest listed time of each, a ` (n)` copy counting once)."""
    started: "dict[str, int]" = {}
    finished: "dict[str, int]" = {}
    for entry in entries:
        mtime = entry.get("mtime")
        m = _RUN_FILE.match(str(entry.get("name", "")))
        if m is None or entry.get("type") == "dir" or not isinstance(mtime, int) or isinstance(mtime, bool):
            continue
        table = started if m.group("kind") == "json" else finished
        table[m.group("run")] = min(mtime, table.get(m.group("run"), mtime))
    me = started.get(this_run)
    if me is None:
        raise StoreError(f"the run file for {this_run} is not listed: nothing is deleted without it")
    return {name for name, done in finished.items() if name != this_run and me - done >= grace_seconds}


def adoptable(store: "Store", this_run: str, min_age: int) -> "set[str]":
    """The earlier runs with a run file and **no** done file whose run file was listed at least *min_age* before this run's: they died, so their tombstones are adopted.

    A run inside its time budget has no done file either, so a run is adoptable only once it is **provably dead**: the budget plus the drift after its own run file (both listed
    times of write-once files; round 21, GLM: two machines' housekeeping otherwise turned each other's live runs into dead ones).  Without this run's own listed file nothing is adopted."""
    known = runs(store)
    me = known.get(this_run)
    if me is None or me.started is None:
        raise StoreError(f"the run file for {this_run} is not listed: nothing is adopted without it")
    return {name for name, run in known.items()
            if name != this_run and run.started is not None and run.finished is None and me.started - run.started >= min_age}


def files_of(store: "Store", run: str) -> "list[str]":
    """The exact names ``gc/runs/`` lists for *run* (its run file, its done file, and any ` (n)` copy of either), from one fresh listing, **run file first**: the files are removed in this order,
    because a run file with no done file looks dead (a later run lists every folder for it) while a done file alone is only deletable (round 23, Opus F-C, Gemini 1.3.5)."""
    out = []
    for entry in store._list(_folder(store), fresh=True):
        m = _RUN_FILE.match(str(entry.get("name", "")))
        if m is not None and m.group("run") == run and entry.get("type") != "dir":
            out.append((m.group("kind") != "json", str(entry["name"])))
    return [name for _, name in sorted(out)]
