"""``gc`` in this version: a **report**, and nothing else (STORE.md D3, D6; removal of objects is a later version).

It reads every pin (failing closed on one it cannot read), lists the objects, and says what no pin names, which upload
temporaries and duplicate copies exist, and what it does not recognise.  It writes nothing and deletes nothing, so it can be
run at any time, by anyone who can read the library.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

from . import pins
from .store import MARKER

if TYPE_CHECKING:
    from .store import Store

# The server puts the copy's number before the last dot: ``.seafile-store`` is a name with no stem, so the copy is
# `` (1).seafile-store`` (STORE.md D2, measured); the other order is accepted too.
_MARKER_COPY = re.compile(r" \((\d+|SFConflict [^)]*)\)" + re.escape(MARKER) + "|" + re.escape(MARKER) + r" \((\d+|SFConflict [^)]*)\)")
#: Entries a later version (``gc --apply``) writes: reported as the store's own, never as foreign, so a script that acts on
#: ``foreign`` cannot be told to remove them.  Reserved now so 0.11 does not call them strangers.
_NEWER_ROOT = frozenset({"gc", "gc-pending.json", "locks", "layers", "pending", "deletes", "settings", "staging"})
_NEWER_TOMBSTONE = re.compile(r"([0-9a-f]{64})(?: \(\d+\))?\.gc-[0-9a-f]+")
_FANOUT = re.compile(r"[0-9a-f]{2}")
_OBJECT = re.compile(r"[0-9a-f]{64}")
_TEMPORARY = re.compile(r"([0-9a-f]{64})\.part-[0-9a-f]+")
_COPY = re.compile(r"([0-9a-f]{64}) \((\d+|SFConflict [^)]*)\)")


@dataclass
class Report:
    objects: "dict[str, int]" = field(default_factory=dict)         # hex -> size
    pinned: "set[str]" = field(default_factory=set)
    pins: "dict[str, int]" = field(default_factory=dict)            # pin name -> references
    unused: "list[str]" = field(default_factory=list)
    temporaries: "list[tuple[str, int]]" = field(default_factory=list)
    copies: "list[tuple[str, int]]" = field(default_factory=list)
    foreign: "list[str]" = field(default_factory=list)
    newer: "list[str]" = field(default_factory=list)                # the store's own, written by a later version
    missing: "list[str]" = field(default_factory=list)              # named by a pin, not in the store
    aside: "dict[str, dict[str, dict[str, Any]]]" = field(default_factory=dict)          # hex -> its copies, by name: a `free` that was stopped set the object aside, and nothing has its own name


def scan(store: "Store", blobs: "Callable[[str], list[dict[str, Any]]] | None" = None) -> Report:
    """*blobs*: lists ``blobs/`` (asked for ``""``) and each folder in it (its name) for a caller that must know its listings are not from before a write."""
    store.check_root(create=False)
    report = Report()
    held = pins.read_all(store, strict=True)          # what gc decides from: fresh listings, and a vanished pin folder stops it
    for name, wanted in held.items():
        report.pins[name] = len({r.hex for r in wanted})          # as ``pin ls`` counts: a reference named twice is one
        report.pinned.update(r.hex for r in wanted)
    # D2: whatever else is in the store's own folders is reported once and left alone.
    at_root: "set[str]" = set()
    for entry in store._list(store.root or "/"):
        name = str(entry.get("name", ""))
        at_root.add(name)
        if name in _NEWER_ROOT:
            report.newer.append(name)
        elif name not in ("blobs", "pins", MARKER) and not _MARKER_COPY.fullmatch(name):
            report.foreign.append(name)

    def of(folder: str) -> "list[dict[str, Any]]":          # a folder the root listed is never read as empty: ``upgrade`` would name no file and then lock the store (W382)
        return store._list_listed(f"{store.root}/{folder}") if folder in at_root else store._list(f"{store.root}/{folder}")

    for entry in of("pins"):
        name = str(entry.get("name", ""))
        if entry.get("type") != "dir":
            report.foreign.append(f"pins/{name}")
        else:
            for inner in store._list_listed(f"{store.root}/pins/{name}"):
                if inner.get("type") == "dir":
                    report.foreign.append(f"pins/{name}/{inner.get('name', '')}")
    for fan in sorted(blobs("") if blobs else of("blobs"), key=lambda e: str(e.get("name", ""))):
        fan_name = str(fan.get("name", ""))
        if fan.get("type") != "dir" or not _FANOUT.fullmatch(fan_name):
            report.foreign.append(f"blobs/{fan_name}")
            continue
        listed = list(blobs(fan_name) if blobs else store._list_listed(f"{store.root}/blobs/{fan_name}"))
        aside: "dict[str, dict[str, dict[str, Any]]]" = {}
        for entry in listed:
            name, size = str(entry.get("name", "")), entry.get("size")
            size = size if isinstance(size, int) and not isinstance(size, bool) else 0
            if entry.get("type") == "dir":
                report.foreign.append(f"blobs/{fan_name}/{name}")
            elif _OBJECT.fullmatch(name) and name.startswith(fan_name):
                report.objects[name] = size
            elif _TEMPORARY.fullmatch(name) and name.startswith(fan_name):
                report.temporaries.append((name, size))
            elif _COPY.fullmatch(name) and name.startswith(fan_name):
                report.copies.append((name, size))
            elif _NEWER_TOMBSTONE.fullmatch(name) and name.startswith(fan_name):
                report.newer.append(f"blobs/{fan_name}/{name}")
                aside[name[:64]] = {}
            else:
                report.foreign.append(f"blobs/{fan_name}/{name}")
        for entry in listed if aside else ():          # its own copies only: the whole folder for each took a gigabyte at 100,000 of them
            if (own := str(entry.get("name", ""))[:64]) in aside and own not in report.objects:
                report.aside.setdefault(own, {})[str(entry["name"])] = entry
    report.unused = sorted(h for h in report.objects if h not in report.pinned)
    report.missing = sorted(h for h in report.pinned if h not in report.objects)
    return report
