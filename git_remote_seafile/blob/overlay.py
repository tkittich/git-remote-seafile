"""The overlay store's core, as pure functions over a listing (BLOB_FOR_A_PERSON.md draft 11, sections 4, 5 and 7; BLOB_FORMAT_V1.md).

Nothing here talks to a server: ``load`` takes the files of a store as ``(path, listed_mtime, bytes)`` (what a listing and a read give) and builds a ``Store``;
the questions the commands ask are methods of it: which layers count, the view, the order, the parents a new layer would record, the next ``seq``, the keep set,
and **whether housekeeping may free at all** (``verdict``).  Every instant compared is the **listed mtime of a write-once file** (the one deadline rule); nothing
reads a clock except the one sanity check in ``verdict``.  The tests check the view against the exhaustive model (``tools/view_model.py``) and the keep rules
against ``tools/pending_model.py``.

The view is a path trie (``O(entries x depth)``, not quadratic); a file the reader cannot use is counted **per folder** and stops freeing; one keep
rule: an entry is freeable when **some** record hiding it is past ``wait + drift`` counted from the later of the record's and the entry's listed time (the
**earliest** rule: the undo date a person is told is the earliest; ``tools/records_nested_model.py`` shows that the latest rule promises a date the bytes did not
live to when a second delete is written after the first one's wait has passed: BROKEN).
"""

from __future__ import annotations

import re
import math
from dataclasses import dataclass, field
from collections.abc import Iterator
from typing import Any, Iterable

from . import format_v1 as fmt
from . import settings

#: Housekeeping judges a pending file expired only after ``expires + DRIFT`` seconds, and a delete record's ``free-after`` is honoured only ``DRIFT`` later
#: (design section 4 (4); PROTOCOL F25, F29): an allowance against a server clock that steps back and against two nodes whose clocks differ.
DRIFT = settings.DRIFT                # one definition
#: A run file listed this far from the local clock stops freeing (a gross clock error: a VM resume, a dead RTC battery).
CLOCK_SANITY = 6 * 3600
_FOLDER = {"layer": "layers", "pending": "pending", "delete": "deletes", "undo": "deletes", "setting": "settings"}


AN_ID = re.compile(r"[0-9a-f]{64}")

class UnknownLayer(ValueError):
    """``--at ID`` named a layer that is not a valid layer of this store (unknown, or listed after its deadline)."""


def under(p: str, q: str) -> bool:
    """Is path ``p`` at or below path ``q``?  The empty path holds everything."""
    return q == "" or p == q or p.startswith(q + "/")


def prefixes(p: str) -> "Iterator[str]":
    """``p`` and every folder above it, longest first, ending with the empty path."""
    while p:
        yield p
        p = p.rpartition("/")[0]
    yield ""


@dataclass(frozen=True)
class Rec:
    kind: str
    id: str
    obj: "dict[str, Any]"
    mtime: int                 # the listed time of the earliest valid copy of the file
    path: str

    @property
    def key(self) -> "tuple[int, str]":
        return (self.obj["seq"], self.id)


def files_of(layer: Rec) -> "dict[str, str]":
    """Every file of a layer's tree: store path -> hash."""
    out: dict[str, str] = {}
    for folder, node in layer.obj["tree"].items():
        for e in node["entries"]:
            if e[1] == "f":
                out[f"{folder}/{e[0]}" if folder else e[0]] = e[5]
    return out


def entries_of(layer: Rec) -> "dict[str, tuple[str, int, int, bool]]":
    """Every file of a layer's tree with what a restore needs: store path -> (hash, size, mtime_ns, executable)."""
    out: dict[str, tuple[str, int, int, bool]] = {}
    for folder, node in layer.obj["tree"].items():
        for e in node["entries"]:
            if e[1] == "f":
                out[f"{folder}/{e[0]}" if folder else e[0]] = (e[5], int(e[2]), int(e[3]), bool(e[4]))
    return out


class _Trie:
    """The view as a trie: a file at a node, children by name.  A file at ``q`` removes the files above and everything below ``q``; a complete folder drops its
    subtree (section 5, rules 4 and 7)."""

    __slots__ = ("root",)

    def __init__(self) -> None:
        self.root: list = [None, {}, 0]                   # file value, children, folder time (0: none recorded)

    def clear(self, folder: str) -> None:
        if folder == "":
            self.root = [None, {}, 0]
            return
        node, parts = self.root, folder.split("/")
        for part in parts[:-1]:
            node = node[1].get(part)
            if node is None:
                return
        node[1].pop(parts[-1], None)

    def set(self, path: str, value: Any) -> None:
        node = self.root
        node[0] = None
        for part in path.split("/"):
            node = node[1].setdefault(part, [None, {}, 0])
            node[0] = None                                 # a file above is shadowed by an entry below
        node[1] = {}                                       # a file shadows everything below it
        node[0], node[2] = value, 0

    def folder(self, path: str, mtime_ns: int) -> None:
        """A folder a layer recorded.  It never hides a file (so the file view is what it was without folders); the newest time that is not 0 wins."""
        node = self.root
        for part in path.split("/"):
            node = node[1].setdefault(part, [None, {}, 0])
            if node[0] is not None:
                return
        if mtime_ns:
            node[2] = mtime_ns

    def folders(self) -> "dict[str, int]":
        out: "dict[str, int]" = {}
        stack = [("", self.root)]
        while stack:
            prefix, node = stack.pop()
            if prefix and node[0] is None:
                out[prefix] = node[2]
            for name, child in node[1].items():
                stack.append((f"{prefix}/{name}" if prefix else name, child))
        return out

    def items(self) -> "dict[str, Any]":
        out: dict[str, Any] = {}
        stack = [("", self.root)]
        while stack:
            prefix, node = stack.pop()
            if node[0] is not None and prefix:
                out[prefix] = node[0]
            for name, child in node[1].items():
                stack.append((f"{prefix}/{name}" if prefix else name, child))
        return out


@dataclass
class Store:
    layers: "list[Rec]" = field(default_factory=list)          # every layer that parsed, valid or late
    pending: "list[Rec]" = field(default_factory=list)
    deletes: "list[Rec]" = field(default_factory=list)
    undos: "list[Rec]" = field(default_factory=list)
    settings: "list[Rec]" = field(default_factory=list)
    invalid: "dict[str, int]" = field(default_factory=dict)    # files under layers/, pending/, deletes/, settings/ that are not valid records, by folder
    invalid_files: "list[tuple[str, int, int]]" = field(default_factory=list)   # (path, size, listed time) of each of those files: ``status`` names them
    too_new: bool = False                                       # a later format was met: read-only, frees nothing
    too_new_in: "set[str]" = field(default_factory=set)
    name_seq: int = 0                                           # the largest ``seq`` in the name of any file under the four folders, valid or not
    files: "list[tuple[str, int, bytes]]" = field(default_factory=list, repr=False, compare=False)   # what it was loaded from (a restart and the after-read start from it, D95)
    folder_ids: "dict[str, str | None] | None" = field(default=None, repr=False, compare=False)       # the id (``oid``) of every folder the read listed, by path under the store root
    layers_seen: "frozenset[str]" = field(default_factory=frozenset, repr=False, compare=False)       # the ids of the valid layers this machine's cache had seen before this read (empty without a cache)

    def invalid_total(self) -> int:
        return sum(self.invalid.values())

    # ---- which records count -------------------------------------------------------------------------------------------------------------------------
    def valid_layers(self) -> "list[Rec]":
        """A layer counts only if it was listed at or before the ``expires`` it relied on (every reader ignores a late one)."""
        return sorted((x for x in self.layers if x.mtime <= x.obj["expires"]), key=lambda x: x.key)

    def unreadable_names(self) -> bool:
        """A file that may be a record, unread: its name carries a record id.  A stray ``desktop.ini`` names nothing, and stops freeing only (``verdict``).
        Invalid replicas with a valid sibling are already excluded by load."""
        return any(path.startswith(("layers/", "deletes/")) and AN_ID.search(path) for path, _size, _listed in self.invalid_files)

    def given_up(self) -> "set[str]":
        """Layer ids a person recorded as lost (``status --repair``, W303): a ``lost`` setting names each.  Reading and writing go on without them; freeing does not."""
        return {x.obj["value"] for x in self.settings if x.obj["name"] == "lost" and isinstance(x.obj["value"], str)}

    def lost_layers(self) -> "set[str]":
        """Recorded as lost and still not back."""
        return self.given_up() - {x.id for x in self.valid_layers()}

    def missing_layers(self, *, for_freeing: bool = False) -> set[str]:
        """A late upload never counted unless a previous read or a child says it did.  One recorded as lost is not missing, except to whatever frees."""
        valid = self.valid_layers()
        expected = {parent for x in valid for parent in x.obj["parents"]}
        expected.update(self.layers_seen)
        missing = expected.difference(x.id for x in valid)
        return missing if for_freeing else missing - self.given_up()

    def late_layers(self) -> "list[Rec]":
        return [x for x in self.layers if x.mtime > x.obj["expires"]]

    def replaced_layers(self) -> "set[str]":
        """The layers a **counted** layer says it replaced: a put that landed too late and started again (``supersedes``)."""
        return {i for x in self.valid_layers() for i in x.obj.get("supersedes", ())}

    def _undos_by_record(self, *, keeping: bool = False) -> "dict[str, list[Rec]]":
        """Undo records that count (listed at or before the ``expires`` they were judged by), by the delete record they cancel.

        ``keeping`` is for deciding what may be freed, where **a doubtful record may only keep**: every undo counts, a late one too.  A re-upload or a sync
        of one undo file gives it a new time, and ignoring it brought the delete back and freed what the person had restored."""
        out: dict[str, list[Rec]] = {}
        deletes = {d.id: d for d in self.deletes}
        for u in self.undos:
            # The deadline is the server's: the listed time of the delete plus its wait, less the drift margin.  The ``expires`` the undo's author wrote is not
            # believed (a skewed or hostile clock could make a late undo count, or a timely one not): second review round, X12 of the second reviewer.
            target = deletes.get(u.obj["cancels"])
            if keeping or (target is not None and u.mtime <= target.mtime + target.obj["wait"] - DRIFT):
                out.setdefault(u.obj["cancels"], []).append(u)
        return out

    def late_undos(self) -> "list[Rec]":
        """Undo records that do not count: listed after the deadline the server's times give their delete record."""
        counted = {u.id for us in self._undos_by_record().values() for u in us}
        return [u for u in self.undos if u.id not in counted]

    def _path_deletes(self) -> "dict[str, list[Rec]]":
        out: dict[str, list[Rec]] = {}
        for d in self.deletes:
            if d.obj["path"] is not None:
                out.setdefault(d.obj["path"], []).append(d)
        return out

    @staticmethod
    def _cancelled(undos: "dict[str, list[Rec]]", d: Rec, path: str) -> bool:
        for u in undos.get(d.id, ()):
            paths = u.obj["paths"]
            if paths == "all" or any(under(path, r) for r in paths):
                return True
        return False

    def hiding(self, layer: Rec, path: str, *, _undos: "dict[str, list[Rec]] | None" = None, _index: "dict[str, list[Rec]] | None" = None) -> "list[Rec]":
        """The live delete records that hide ``path`` of ``layer``: newer than the layer, at or above the path, not cancelled for it by a live undo."""
        undos = _undos if _undos is not None else self._undos_by_record()
        index = _index if _index is not None else self._path_deletes()
        return [d for q in prefixes(path) for d in index.get(q, ()) if layer.key < d.key and not self._cancelled(undos, d, path)]

    def gone_layers(self, *, keeping: bool = False) -> "dict[str, list[Rec]]":
        """Layers a live ``delete --at ID`` hides, by layer id, with every record that hides it (an undo with ``paths: "all"`` cancels one; a list-form undo of a
        layer delete is ignored: the format says a layer comes back whole or not at all, section 7 of the design)."""
        undos = self._undos_by_record(keeping=keeping)
        out: dict[str, list[Rec]] = {}
        for d in self.deletes:
            if d.obj["layer"] is not None and not any(u.obj["paths"] == "all" for u in undos.get(d.id, ())):
                out.setdefault(d.obj["layer"], []).append(d)
        return out

    def setting(self, name: str) -> "Rec | None":
        """The newest setting of ``name``: the highest ``seq`` (a writer that saw an earlier one outranks it), then the one listed latest, then the id."""
        return max((x for x in self.settings if x.obj["name"] == name), key=lambda x: (x.obj["seq"], x.mtime, x.id), default=None)

    # ---- the view ------------------------------------------------------------------------------------------------------------------------------------
    def view_entries(self, *, at_date: "int | None" = None, upto: "str | None" = None) -> "dict[str, tuple[str, int, int, bool]]":
        """The same reading as ``view`` with what a restore needs: path -> (hash, size, mtime_ns, executable)."""
        return self._view(at_date, upto, True).items()

    def reading(self, *, at_date: "int | None" = None, upto: "str | None" = None) -> "tuple[dict[str, tuple[str, int, int, bool]], dict[str, int]]":
        """``(view_entries, folders)``: the folders are every folder of the reading with its recorded time (0: none)."""
        trie = self._view(at_date, upto, True)
        return trie.items(), trie.folders()

    def view(self, *, at_date: "int | None" = None, upto: "str | None" = None) -> "dict[str, str]":
        """The files a reading returns: path -> hash.

        ``at_date``: only layers listed at or before it (every delete record still applies, whatever its date).  ``upto``: only that layer and the layers it had
        seen (its ``parents``, transitively; raises ``UnknownLayer`` for an id that never counted).  Rules (section 5): the order is ``(seq, id)``; a delete record
        hides a path in layers older than itself; a complete folder clears what older layers stored under it; a newer file at ``p`` shadows everything under ``p/``
        and a newer entry at ``p/c`` shadows an older file at ``p`` (the view is always a tree).
        """
        return self._view(at_date, upto, False).items()

    def view_layers(self, *, at_date: "int | None" = None, upto: "str | None" = None) -> "dict[str, Any]":
        """The winning layer record for each visible path in the selected view."""
        gone = self.gone_layers()
        keep_ids = self.ancestors(upto) if upto is not None else None
        undos, index = self._undos_by_record(), self._path_deletes()
        trie = _Trie()
        for layer in self.valid_layers():
            if layer.id in gone or (at_date is not None and layer.mtime > at_date) or (keep_ids is not None and layer.id not in keep_ids):
                continue
            for c in layer.obj["complete"]:
                trie.clear(c)
            for p in files_of(layer):
                if not (index and self.hiding(layer, p, _undos=undos, _index=index)):
                    trie.set(p, layer)
        result: dict[str, Any] = trie.items()
        return result

    def _view(self, at_date: "int | None", upto: "str | None", detail: bool) -> "_Trie":
        gone = self.gone_layers()
        keep_ids = self.ancestors(upto) if upto is not None else None
        undos, index = self._undos_by_record(), self._path_deletes()
        trie = _Trie()
        for layer in self.valid_layers():
            if layer.id in gone or (at_date is not None and layer.mtime > at_date) or (keep_ids is not None and layer.id not in keep_ids):
                continue
            for c in layer.obj["complete"]:
                trie.clear(c)
            if detail:
                for q, node in layer.obj["tree"].items():
                    if q and not (index and self.hiding(layer, q, _undos=undos, _index=index)):
                        trie.folder(q, node["mtime_ns"])
            for p, h in (entries_of(layer) if detail else files_of(layer)).items():
                if not (index and self.hiding(layer, p, _undos=undos, _index=index)):
                    trie.set(p, h)
        return trie

    def ancestors(self, layer_id: str) -> "set[str]":
        """The layer and every layer it had seen, through ``parents``.  The walk goes through a parent that is late or unreadable-as-valid as long as its record
        parsed, so a hole in the middle never hides the layers behind it; an id that is not a valid layer raises ``UnknownLayer``."""
        by_id = {x.id: x for x in self.layers}
        valid = {x.id for x in self.valid_layers()}
        if layer_id not in valid:
            raise UnknownLayer(f"layer {layer_id[:12]} never counted in this store (unknown, or listed after its deadline)")
        out, todo = set(), [layer_id]
        while todo:
            i = todo.pop()
            if i in out or i not in by_id:
                continue
            out.add(i)
            todo.extend(by_id[i].obj["parents"])
        return out

    # ---- what a new write records -------------------------------------------------------------------------------------------------------------------
    def next_seq(self) -> int:
        """The largest ``seq`` in a fresh listing of ``layers/``, ``deletes/`` and ``pending/``, plus one (section 5, rule 1)."""
        seqs = [x.obj["seq"] for x in (*self.layers, *self.deletes, *self.undos, *self.pending, *self.settings)] + [self.name_seq]
        nxt = max(seqs, default=0) + 1
        if nxt > fmt.MAX_SEQ:
            raise ValueError("the store's sequence numbers are used up")      # callers map it to a StoreError; no real store gets here
        return nxt

    def tips(self) -> "list[str]":
        """The ``parents`` a new layer records: the valid landed layers that are not already a parent of another valid layer (delete records ignored)."""
        valid = self.valid_layers()
        named = {p for x in valid for p in x.obj["parents"]}
        return sorted(x.id for x in valid if x.id not in named)

    # ---- the keep set (section 4 (5)) ---------------------------------------------------------------------------------------------------------------
    @staticmethod
    def free_after(d: Rec) -> int:
        """The undo date a person is told: the record's own listed time plus its ``wait``."""
        return int(d.mtime + d.obj["wait"])

    def entry_dates(self, *, drift: int = DRIFT) -> "Iterator[tuple[str, str, str | None, float]]":
        """Every counted naming of an object, as ``(object, kind, key, date)`` with the **date from which that naming no longer keeps the object**: ``math.inf`` while a reading can
        still return it (a visible entry; a pending file until ``expires + drift``).  ``kind`` is ``entry`` (``key`` is the entry's path), ``layer`` (a layer a ``delete --at`` removed;
        ``key`` its id), ``pending`` or ``late``.  An entry hidden by several records is freeable as soon as **one** is past ``max(record's listed time, the entry's layer's listed time) +
        wait + drift`` (the earliest rule, the date ``delete`` prints; an entry that landed after its hiding record has its own window, so a put that lands hidden still has an undo
        window).  Taken over entries ``(layer, path)``: the same bytes under two names survive the delete of one."""
        gone = self.gone_layers(keeping=True)
        undos, index = self._undos_by_record(keeping=True), self._path_deletes()
        for layer in self.valid_layers():
            recs = gone.get(layer.id)
            if recs is not None:
                t = min(max(d.mtime, layer.mtime) + d.obj["wait"] + drift for d in recs)
                yield from ((h, "layer", layer.id, t) for h in files_of(layer).values())
                continue
            for p, h in files_of(layer).items():
                hiding = self.hiding(layer, p, _undos=undos, _index=index) if index else []
                t = min((max(d.mtime, layer.mtime) + d.obj["wait"] + drift for d in hiding), default=math.inf)
                yield (h, "entry", p, t)
        for pf in self.pending:
            until = math.inf if pf.obj["for"] == "name" else pf.mtime + pf.obj["ttl"] + drift + 1          # freeable when ``now > mtime + ttl + drift``; an upgrade's makes nothing garbage (W707)
            yield from ((h, "pending", None, until) for h in pf.obj["objects"])
        replaced = self.replaced_layers()
        for late in self.late_layers():                                 # a doubtful record may only keep: only a late layer its own writer replaced frees what it names
            yield from ((h, "late", late.id, -math.inf if late.id in replaced else math.inf) for h in files_of(late).values())

    def fates(self, *, drift: int = DRIFT) -> "dict[str, float]":
        """**The free date of every object**: the latest date among all its namings (``entry_dates``), ``math.inf`` while any naming still keeps it.  An object is a
        candidate at ``now`` when ``now >= fates[h]``.  ``keep_set``, the rows ``_dates`` prints and ``ls PATH`` read this one table, so the date a person is told is the date the
        keep set acts on (GLM, round 21: a row's date came from its own records and ignored a second name a later delete hid)."""
        out: "dict[str, float]" = {}
        for h, _kind, _key, t in self.entry_dates(drift=drift):
            out[h] = max(out.get(h, -math.inf), t)
        return out

    def keep_set(self, now: int, *, drift: int = DRIFT) -> "tuple[set[str], set[str]]":
        """``(keep, candidates)`` at housekeeping time ``now`` (the listed time of its run file).

        ``keep`` is every object some reading can still return: the entries of every valid layer **minus what delete records past their time hide**, the objects
        of a deleted layer until its records' time, and every pending file's objects until ``expires + drift``.  ``candidates`` is what housekeeping may free: objects named only
        by freeable entries, by a deleted layer past its time, or by an expired pending file of a put, and by nothing in ``keep``.  A late layer names nothing (it never counted).  The
        dates are ``fates`` (one table).  **Call ``verdict`` first: this function does not know about files it could not read.**
        """
        keep: set[str] = set()
        cand: set[str] = set()
        for h, t in self.fates(drift=drift).items():
            (cand if now >= t else keep).add(h)
        return keep, cand

    def candidates_in_use(self, cand: "set[str]", now: int, *, drift: int = DRIFT) -> "list[str]":
        """The cheap structural check a production run makes in place of ``keep_set_slow``: the candidates that a reading still returns (a hash in ``view_entries``)
        or that an unexpired pending file names.  Both must be empty; a run that frees refuses and names the object otherwise.  One pass over the view and the pending files."""
        used = {v[0] for v in self.view_entries().values()}
        for pf in self.pending:
            if pf.obj["for"] == "name" or not now > pf.mtime + pf.obj["ttl"] + drift:
                used.update(pf.obj["objects"])
        return sorted(cand & used)

    def keep_set_slow(self, now: int, *, drift: int = DRIFT) -> "tuple[set[str], set[str]]":
        """The same answer as ``keep_set`` by a **deliberately dumb second route**: no trie, no index, no cache,
        every rule written out per entry.  Housekeeping frees only what **both routes** call a candidate and refuses, naming the object, when they disagree."""
        live = self.undos                                               # a late undo keeps too (see ``_undos_by_record``)
        by_path: dict[str, list[Rec]] = {}                              # the path deletes by their exact path: a plain dict, no trie; an entry looks at its own prefixes (round 20, D90: the scan
        for d in self.deletes:                                          # of every delete per entry was O(entries x deletes), 36 s at 100k x 1k)
            if d.obj["path"] is not None:
                by_path.setdefault(d.obj["path"], []).append(d)
        keep: set[str] = set()
        cand: set[str] = set()
        for layer in self.layers:
            if layer.mtime > layer.obj["expires"]:
                replaced = any(layer.id in x.obj.get("supersedes", ()) for x in self.layers if x.mtime <= x.obj["expires"])
                for node in layer.obj["tree"].values():                 # a late layer keeps what it names, unless its own writer replaced it
                    (cand if replaced else keep).update(e[5] for e in node["entries"] if e[1] == "f")
                continue
            whole = [d for d in self.deletes if d.obj["layer"] == layer.id
                     and not any(u.obj["cancels"] == d.id and u.obj["paths"] == "all" for u in live)]
            for folder, node in layer.obj["tree"].items():
                for e in node["entries"]:
                    if e[1] != "f":
                        continue
                    path = f"{folder}/{e[0]}" if folder else e[0]
                    if whole:
                        (cand if any(now >= max(d.mtime, layer.mtime) + d.obj["wait"] + drift for d in whole) else keep).add(e[5])
                        continue
                    hiding = []
                    parts = path.split("/")
                    for d in (x for k in range(1, len(parts) + 1) for x in by_path.get("/".join(parts[:k]), ())):
                        if (layer.obj["seq"], layer.id) >= (d.obj["seq"], d.id):
                            continue
                        if any(u.obj["cancels"] == d.id and (u.obj["paths"] == "all" or any(path == r or path.startswith(r + "/") for r in u.obj["paths"])) for u in live):
                            continue
                        hiding.append(d)
                    if hiding and any(now >= max(d.mtime, layer.mtime) + d.obj["wait"] + drift for d in hiding):
                        cand.add(e[5])
                    else:
                        keep.add(e[5])
        for pf in self.pending:
            (cand if pf.obj["for"] != "name" and now > pf.mtime + pf.obj["ttl"] + drift else keep).update(pf.obj["objects"])
        return keep, cand - keep

    # ---- may housekeeping free at all? ------------------------------------------------------------------------------------------------------------
    def verdict(self, now: "int | None", *, cache_valid_layers: int = 0, layers_seen: "Iterable[str]" = (), local_now: "int | None" = None) -> "tuple[str, str]":
        """``("free", "")`` or ``("refuse", reason)``: the fail-closed rules in the one function every caller shares.

        Refuses on: a later format; **any file under ``layers/``, ``pending/``, ``deletes/`` or ``settings/`` that is not a valid record** (named per folder: an
        unreadable pending file stops the run, section 4 (6)); fewer valid layers than the cache knew; **late layers that make a copied store** (any late layer and no
        valid one, or more than ``max(5, 5%)`` late: a store re-uploaded or synced loses its timestamps, and a cold machine has no cache to notice); a run file listed
        before the newest time seen (the clock stepped back); a run file listed more than ``CLOCK_SANITY`` from ``local_now`` when that is known.
        """
        if self.too_new:
            return "refuse", "a record of a later format is present (" + ", ".join(sorted(self.too_new_in)) + "): upgrade before freeing"
        bad = {k: v for k, v in self.invalid.items() if v}
        if bad:
            first = f"; e.g. {self.invalid_files[0][0]} ({self.invalid_files[0][1]} bytes)" if self.invalid_files else ""
            return "refuse", "files that are not valid records, so nothing is freed: " + ", ".join(f"{v} in {k}/" for k, v in sorted(bad.items())) + first + "; `sfblob status --repair` removes the ones that are damaged"
        valid, lates = len(self.valid_layers()), self.late_layers()
        # A layer born late is never anybody's parent (``tips`` takes valid ones): a late parent once counted, so its listed time moved (a copy, a sync).
        named = {p for x in self.layers for p in x.obj["parents"]}
        if any(x.id in named for x in lates):
            return "refuse", "a layer that others were built on is listed after its expires (a store copied by upload or sync loses its timestamps)"
        # ``origin`` is written once, before the first layer: listed at or after any layer's deadline, the store was listed again as a whole.
        born = min((x.mtime for x in self.settings if x.obj["name"] == "origin"), default=None)
        if born is not None and any(born >= x.obj["expires"] for x in self.layers):          # an undo's own `expires` is a writer's word and decides nothing (round 3, R3-PROOF 6)
            return "refuse", "the store's first record is listed after a later record's expires (a store copied by upload or sync loses its timestamps)"
        known = self.replaced_layers()          # late layers a counted layer replaced: litter, not a sign of a copy (a late layer's own word does not count: round 3)
        late = sum(1 for x in lates if x.id not in known)
        if valid < cache_valid_layers:
            return "refuse", f"{valid} valid layers listed, {cache_valid_layers} known before"
        if self.lost_layers():          # recorded on one machine, it stops freeing on all of them, remembered there or not
            return "refuse", f"{len(self.lost_layers())} layer(s) recorded as lost are not back, so nothing is freed"
        gone = set(layers_seen) - {x.id for x in self.valid_layers()}          # the ids, not the count: a revert followed by a new put keeps the count
        if gone:
            return "refuse", f"{len(gone)} layer(s) this machine saw are no longer listed (a library reverted?); nothing is freed until that is accepted"
        if self.missing_layers(for_freeing=True):
            return "refuse", "a missing parent or previously observed layer makes the store incomplete"
        if late and (valid == 0 or late > max(5, (valid + late) // 20)):
            return "refuse", f"{late} of {valid + late} layers are listed after their expires (a store copied by upload or sync loses its timestamps)"
        if now is None:                                 # the checks that need no run file yet (a housekeeper asks before it writes one)
            return "free", ""
        newest = max((x.mtime for x in (*self.layers, *self.pending, *self.deletes, *self.undos, *self.settings)), default=0)
        if now < newest:
            return "refuse", f"the run file is listed at {now}, before the newest file ({newest}): the server's clock stepped back"
        if local_now is not None and abs(now - local_now) > CLOCK_SANITY:
            return "refuse", f"the run file's listed time and this machine's clock differ by {abs(now - local_now)} s"
        return "free", ""


def load(files: "Iterable[tuple[str, int, bytes]]") -> Store:
    """Build a ``Store`` from ``(path, listed_mtime, data)`` of every file under ``layers/``, ``pending/``, ``deletes/`` and ``settings/``.

    A file elsewhere is skipped (``blobs/`` and ``gc/`` are not read here).  **A file under one of the four folders that is not a v1 name, or whose content is not a
    valid record, is counted in ``invalid`` by folder** (never skipped silently: round 16, Opus E3); a ` (n)` copy of the same content is one record with the
    earliest listed time; a record of a later format sets ``too_new`` and does not hide the count of the others.
    """
    st = Store()
    groups: dict[tuple[str, str], list[tuple[str, int, bytes]]] = {}
    for path, mtime, data in files:
        if not fmt.is_ours(path):
            continue
        parsed = fmt.parse_path(path)
        if parsed is None:
            folder = path.split("/", 1)[0]
            st.invalid[folder] = st.invalid.get(folder, 0) + 1
            st.invalid_files.append((path, len(data), mtime))
            continue
        if parsed[1] is not None and parsed[1] < fmt.MAX_SEQ:   # a name at the top of the range orders nothing a writer can claim above
            st.name_seq = max(st.name_seq, parsed[1])
        groups.setdefault((parsed[0], parsed[2]), []).append((path, mtime, data))
    bucket = {"layer": st.layers, "pending": st.pending, "delete": st.deletes, "undo": st.undos, "setting": st.settings}
    for (kind, _), copies in sorted(groups.items()):
        ok = None
        newer = False
        for path, mtime, data in copies:
            try:
                k, obj, rid = fmt.decode(path, data)
            except fmt.TooNew:
                newer = True
                continue
            except fmt.FormatError:
                continue
            if ok is None or mtime < ok.mtime:
                ok = Rec(k, rid, obj, mtime, path)
        if newer:
            st.too_new = True
            st.too_new_in.add(_FOLDER[kind])
        if ok is None:
            if not newer:
                folder = _FOLDER[kind]
                st.invalid[folder] = st.invalid.get(folder, 0) + 1
                st.invalid_files.extend((path, len(data), mtime) for path, mtime, data in copies)
            continue
        bucket[kind].append(ok)
    return st
