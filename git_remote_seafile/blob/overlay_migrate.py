"""``sfblob upgrade``: a 0.11 store becomes readable by the overlay commands (BLOB_FOR_A_PERSON.md section 11; additive: nothing is edited, nothing is freed, nothing is uploaded again).

0.11 kept objects (``blobs/<xx>/<sha>``) and **pins** (keep-lists of hashes); it kept no names except in a record file a person chose to write, and in a put log on the machine that
put.  The overlay is a view of names.  So, for each pin, one layer complete for ``migrated/<pin>/`` names the pin's objects, and one layer complete for ``migrated/_unpinned/`` names
the objects no pin and no overlay record names (a bare 0.11 ``put``), so nothing a person put becomes garbage because of the migration.  A name comes from a record file given with
``--record``, else from this machine's put log, else it is ``sha256-<first 12 hex>`` (``sfblob`` has no ``mv`` yet: the name is the migration's, not a promise).  0.11 kept neither a
modification time nor the executable bit: every migrated file has the migration's time and is not executable, and the summary says so.  The marker and ``pins/`` are not touched, so a
0.11 client can still ``put --pin`` into the store.  Run again, it writes a layer only for a folder whose names would change (the same plan is "already there"); a file a person deleted from ``migrated/`` comes back when a pin still names it."""

from __future__ import annotations

import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from ..client_base import ListedButUnreadableError, SeafileAPIError
from . import gcreport, pins, putlog, record, recover, refs
from .overlay import files_of
from .overlay_put import FileSpec, OverlayWriter
from .store import Store, StoreError

UNPINNED = "_unpinned"
PREFIX = "migrated"


@dataclass
class Layer:
    """One layer to write: the folder it is complete for and the files in it (``path -> (hash, size)``)."""

    folder: str
    files: "dict[str, tuple[str, int]]" = field(default_factory=dict)
    already: bool = False                                    # the view already holds exactly this under the folder
    meta: "dict[str, tuple[int, bool]]" = field(default_factory=dict)      # path -> (mtime_ns, executable), where the source says them (a payload manifest); else the time of the migration
    hollow: bool = False                                               # a name of it lacks its stored bytes


@dataclass
class Plan:
    every: bool = False                                                 # made with everything that is there to be named, not only what a pin holds
    layers: "list[Layer]" = field(default_factory=list)
    holes: "list[tuple[str, str]]" = field(default_factory=list)       # (pin, hash) of a pin that names an object the store does not hold
    empty_pins: "list[str]" = field(default_factory=list)
    missing: "list[str]" = field(default_factory=list)                  # migrated names whose stored object is gone
    stuck: "list[str]" = field(default_factory=list)                    # objects a stopped `free` had set aside that could not be read or renamed
    named: int = 0                                                      # files named from a record file or the put log
    notes: "list[str]" = field(default_factory=list)

    @property
    def files(self) -> int:
        return sum(len(layer.files) for layer in self.layers)


def _names_from(records: "list[Path]", store: Store, notes: "list[str]", recorded: "set[str] | None" = None) -> "dict[str, str]":
    """hash -> a store path, from the record files given and then this machine's put log (a record file wins; later rows of the log win over earlier ones).  *recorded* gets the hashes a record names."""
    names: "dict[str, str]" = {}
    for log_row in putlog.search(store.cache, None, notes):
        ref, where = log_row.get("ref"), log_row.get("path")
        if not isinstance(ref, str) or not isinstance(where, str):
            continue
        try:
            full = refs.full(ref).hex
        except (refs.RefError, ValueError):
            continue
        leaf = (PureWindowsPath(where) if "\\" in where or (len(where) > 1 and where[1] == ":") else PurePosixPath(where)).as_posix()
        if leaf.startswith("/") or (len(leaf) > 1 and leaf[1] == ":"):
            leaf = leaf.rsplit("/", 1)[-1]                           # an absolute path on the machine that put: its file name only
        try:
            names[full] = record.normalise_path(leaf)
        except record.RecordError:
            continue
    for path in records:
        try:
            entries = record.parse(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, record.RecordError) as exc:
            notes.append(f"{path}: not used ({exc})")
            continue
        for entry in entries:
            names[entry.ref.hex] = entry.path
            if recorded is not None:
                recorded.add(entry.ref.hex)
    return names


def _clash(leaf: str, taken: "set[str]") -> bool:
    """A name that is taken, or a file where a folder of the same path is (``foo`` beside ``foo/bar``): one put cannot hold both."""
    if leaf in taken:
        return True
    parts = leaf.split("/")
    if any("/".join(parts[:i]) in taken for i in range(1, len(parts))):
        return True
    return any(t.startswith(leaf + "/") for t in taken)


def _short(h: str, taken: "set[str]") -> str:
    for n in range(12, 65):
        name = f"sha256-{h[:n]}"
        if name not in taken:
            return name
    return f"sha256-{h}"


def really_gone(store: Store, ref: Any) -> bool:
    """A second, direct look at one object: its folder listed again, and a folder that will not list counts only when its parent does not show it either."""
    try:
        return ref.hex in store.lacking({ref.hex: None}, "any")
    except ListedButUnreadableError:
        return False


def _without_bytes(store: Store, layer: "Layer", objects: "dict[str, int]") -> "list[str]":
    """The paths of *layer* whose stored object is gone, each confirmed by a second look."""
    gone = store.lacking({h: s for h, s in layer.files.values() if objects.get(h) != s}, "plain")          # a second look, at the size too, and at the one name the put accepts
    return [p for p, (h, _s) in sorted(layer.files.items()) if h in gone]


def _judge_layers(store: Store, plan: "Plan", view: "dict[str, tuple[str, int, int, bool]]", objects: "dict[str, int]") -> None:
    """Which layers are there already, and which names lack their bytes: a name is not the object, and what an earlier run named may be gone since (a library restore, a deletion), so
    "already there" alone says nothing (Opus review 2026-12-26)."""
    for layer in plan.layers:
        have = {p: v[0] for p, v in view.items() if p.startswith(layer.folder + "/")}
        layer.already = have == {p: h for p, (h, _s) in layer.files.items()}
        gone = _without_bytes(store, layer, objects)
        layer.hollow = bool(gone)
        plan.missing += [p for p in gone if layer.files[p][0] not in plan.stuck]          # its copy is there: "delete that name" is not the advice for it


def _named_before(view: "dict[str, tuple[str, int, int, bool]]", folder: str, recorded: "set[str]") -> "dict[str, tuple[str, int, int, bool]]":
    """What *folder* holds already, by the name below it.  A later run keeps every one of them (W350: rebuilt from the pin alone, a run without the record renamed each file to ``sha256-``, and dropped
    what was put there since); only a ``sha256-`` name gives way to a record given now."""
    have = {path[len(folder) + 1:]: entry for path, entry in view.items() if path.startswith(folder + "/")}
    return {leaf: entry for leaf, entry in have.items() if not (entry[0] in recorded and leaf.startswith(f"sha256-{entry[0][:12]}"))}


def names_owed(st: Any) -> "set[str]":
    """The objects an upgrade that stopped was about to name and that never had a ``migrated/`` name: its pending file stays until they do (W707).  One whose name a person deleted since is not owed again."""
    wanted = {h for pf in st.pending if pf.obj["for"] == "name" for h in pf.obj["objects"]}
    if wanted:
        for layer in st.valid_layers():
            wanted.difference_update(h for p, h in files_of(layer).items() if p.startswith(f"{PREFIX}/"))
    return wanted


def _bring_back(store: Store, report: gcreport.Report, plan: Plan, wanted: "list[str]", dry_run: bool) -> None:
    """Give the objects *wanted* their own names again: a ``free`` that was stopped had set them aside, so nothing here saw them, they were not named, and the next ``free`` deleted them (W744).

    A copy is read before it gets the name: under it, a damaged one would keep the next ``put`` of the right bytes from storing them.  The note that names are owed is written before the first
    rename, so that no ``free`` deletes one between here and its new name, also after this run was stopped or failed."""
    if not wanted:
        return
    if plan.every and not dry_run:
        store.owe_names()
    sys.stderr.write(f"Note: reading {len(wanted)} object(s) that a stopped `sfblob free` had set aside, to see that they are whole\n")
    sys.stderr.flush()
    back = damaged = 0
    for h in wanted:
        folder, done, names = f"{store.root}/blobs/{h[:2]}", recover.Recovery(), report.aside[h]
        try:
            name = recover.whole_copy(store, folder, h, names, unread=False, sure=True)
            if name is None:
                damaged += 1
                continue
            if not dry_run:
                recover.rename_back(store, folder, name, h, names[name], done)
        except (StoreError, SeafileAPIError, OSError):          # requests' own errors are OSErrors
            plan.stuck.append(h)
            continue
        if not dry_run and h not in done.renamed_back:
            plan.stuck.append(h)
            continue
        back += 1
        report.objects[h] = int(names[name].get("size") or 0)
        if h not in report.pinned:
            report.unused.append(h)
    if back:
        plan.notes.append(f"{back} object(s) that a stopped `sfblob free` had set aside {'would be' if dry_run else 'were'} brought back, to be named with the others")
    if damaged:
        plan.notes.append(f"{damaged} object(s) that a stopped `sfblob free` had set aside are damaged in every copy that is left, so they get no name")


def make_plan(store: Store, st: Any, records: "list[Path]", *, every: "bool | None" = None, blobs: "Any" = None, dry_run: bool = False) -> Plan:
    """What would be written, from the store as it is now: pins read strictly (a vanished pin stops the plan), object sizes from the whole ``blobs/`` listing, and the view of the overlay
    to tell what is already named.  *every* (default: while the store is not locked, or an upgrade that locked it did not finish) names under ``_unpinned/`` every object no ``migrated/`` name holds, **also one another layer or a
    pending file already names**: 0.11 may refer to it from outside the store, and naming too much costs nothing.  *blobs*: as for ``gcreport.scan``."""
    every = not store.locked or store.names_owed if every is None else every
    owed = names_owed(st)
    plan = Plan(every)
    report = gcreport.scan(store, blobs)
    held = pins.read_all(store, strict=True)
    recorded: "set[str]" = set()
    names = _names_from(records, store, plan.notes, recorded)
    view = st.view_entries()
    named = {v[0] for p, v in view.items() if p.startswith(f"{PREFIX}/")}
    _bring_back(store, report, plan, sorted(h for h in report.aside if every or h in owed or h in report.pinned or h in named), dry_run)
    if UNPINNED in held:
        plan.notes.append(f"a pin is called {UNPINNED!r}, the name the migration uses for objects no pin holds: its objects are migrated under it as any pin's")
    for name, wanted in sorted(held.items()):
        before = _named_before(view, f"{PREFIX}/{name}", recorded)
        files = {f"{PREFIX}/{name}/{leaf}": (entry[0], entry[1]) for leaf, entry in before.items()}
        meta = {f"{PREFIX}/{name}/{leaf}": (entry[2], entry[3]) for leaf, entry in before.items()}
        taken = set(before)
        named_there = {entry[0] for entry in before.values()}
        for ref in dict.fromkeys(r.hex for r in wanted):
            if ref not in report.objects:
                plan.holes.append((name, ref))
                continue
            if ref in named_there:
                continue
            leaf = names.get(ref)
            if leaf is None or _clash(leaf, taken):
                leaf = _short(ref, taken)
            else:
                plan.named += 1
            taken.add(leaf)
            files[f"{PREFIX}/{name}/{leaf}"] = (ref, report.objects[ref])
        if not files:
            plan.empty_pins.append(name)
            continue
        plan.layers.append(Layer(f"{PREFIX}/{name}", files, meta=meta))
    loose = [h for h in report.unused if h not in named and (every or h in owed)]
    earlier = {p: (v[0], v[1]) for p, v in view.items() if p.startswith(f"{PREFIX}/{UNPINNED}/")}      # what an earlier run named: the layer is complete for the folder, so it must name them again
    if loose or earlier:
        files = dict(earlier)
        prefix = f"{PREFIX}/{UNPINNED}/"
        taken = {p[len(prefix):] for p in earlier}                      # the whole path below the folder, not its last name (Gemini 4.2.1: ``sub/a.txt`` was not taken by ``sub/a.txt``)
        for ref in loose:
            leaf = names.get(ref)
            if leaf is None or _clash(leaf, taken):
                leaf = _short(ref, taken)
            else:
                plan.named += 1
            taken.add(leaf)
            files[f"{PREFIX}/{UNPINNED}/{leaf}"] = (ref, report.objects[ref])
        merged = [x for x in plan.layers if x.folder == f"{PREFIX}/{UNPINNED}"]
        if merged:                                                        # a pin named like the folder: one layer for both, whole
            merged[0].files.update(files)
        else:
            plan.layers.append(Layer(f"{PREFIX}/{UNPINNED}", files))
    _judge_layers(store, plan, view, report.objects)
    return plan


def write_plan(writer: OverlayWriter, plan: Plan, *, now_ns: "int | None" = None) -> "Iterator[tuple[Layer, Any]]":
    """One put per layer that is not already there; gives ``(layer, PutResult)`` after each, so that what is written is said when a later one stops.  The objects are in the store: a spec has a hash and a size and no source."""
    when = now_ns if now_ns is not None else time.time_ns()
    for layer in plan.layers:
        if layer.already or layer.hollow:          # a hollow one cannot be written (the put refuses it); it is in ``plan.missing``, and the others go on
            continue
        specs = [FileSpec(path, None, *layer.meta.get(path, (when, False)), digest=h, size=s) for path, (h, s) in sorted(layer.files.items())]
        yield layer, writer.put(specs, complete=(layer.folder,), lease_for="name")
