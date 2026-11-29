"""The overlay store's core, as pure functions over a listing (BLOB_FOR_A_PERSON.md draft 11, sections 4, 5 and 7; BLOB_FORMAT_V1.md).

Nothing here talks to a server: ``load`` takes the files of a store as ``(path, listed_mtime, bytes)`` (what a listing and a read give) and builds a ``Store``;
the questions the commands ask are methods of it: which layers count, the view, the order, the parents a new layer would record, the next ``seq``, the keep set.
Every instant compared is the **listed mtime of a write-once file** (the one deadline rule); nothing reads a clock.  The tests check the view against the
exhaustive model (``tools/view_model.py``) and the keep rules against ``tools/pending_model.py``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from . import format_v1 as fmt

#: Housekeeping judges a pending file expired only after ``expires + DRIFT`` seconds (design section 4 (4); PROTOCOL F25, F29): a lease's allowance against a
#: server clock that steps back and against two nodes whose clocks differ.
DRIFT = 3600


def under(p: str, q: str) -> bool:
    """Is path ``p`` at or below path ``q``?  The empty path holds everything."""
    return q == "" or p == q or p.startswith(q + "/")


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


@dataclass
class Store:
    layers: "list[Rec]" = field(default_factory=list)          # every layer that parsed, valid or late
    pending: "list[Rec]" = field(default_factory=list)
    deletes: "list[Rec]" = field(default_factory=list)
    undos: "list[Rec]" = field(default_factory=list)
    settings: "list[Rec]" = field(default_factory=list)
    invalid: int = 0                                            # files that are not valid records (ignored and counted)
    too_new: bool = False                                       # a later format: read-only, frees nothing

    # ---- which records count -------------------------------------------------------------------------------------------------------------------------
    def valid_layers(self) -> "list[Rec]":
        """A layer counts only if it was listed at or before the ``expires`` it relied on (every reader ignores a late one)."""
        return sorted((x for x in self.layers if x.mtime <= x.obj["expires"]), key=lambda x: x.key)

    def late_layers(self) -> "list[Rec]":
        return [x for x in self.layers if x.mtime > x.obj["expires"]]

    def live_undos(self) -> "dict[str, list[Rec]]":
        """Undo records that count (listed at or before the ``expires`` they were judged by), by the delete record they cancel."""
        out: dict[str, list[Rec]] = {}
        for u in self.undos:
            if u.mtime <= u.obj["expires"]:
                out.setdefault(u.obj["cancels"], []).append(u)
        return out

    def applies(self, d: Rec, path: str) -> bool:
        """Does delete record ``d`` (a path record) hide ``path``?  Not if a live undo cancelled it for a path above ``path``."""
        if d.obj["path"] is None or not under(path, d.obj["path"]):
            return False
        for u in self.live_undos().get(d.id, ()):
            paths = u.obj["paths"]
            if paths == "all" or any(under(path, r) for r in paths):
                return False
        return True

    def gone_layers(self) -> "dict[str, Rec]":
        """Layers a live ``delete --at ID`` hides, by layer id, with the record that hides it (an undo for ``all`` cancels it)."""
        undone = self.live_undos()
        out: dict[str, Rec] = {}
        for d in self.deletes:
            if d.obj["layer"] is not None and not any(u.obj["paths"] == "all" for u in undone.get(d.id, ())):
                out.setdefault(d.obj["layer"], d)
        return out

    # ---- the view ------------------------------------------------------------------------------------------------------------------------------------
    def view(self, *, at_date: "int | None" = None, upto: "str | None" = None) -> "dict[str, str]":
        """The files a reading returns: path -> hash.

        ``at_date``: only layers listed at or before it (every delete record still applies, whatever its date).  ``upto``: only that layer and the layers it had
        seen (its ``parents``, transitively).  Rules (section 5): the order is ``(seq, id)``; a delete record hides a path in layers older than itself; a complete
        folder clears what older layers stored under it; a newer file at ``p`` shadows everything under ``p/`` and a newer entry at ``p/c`` shadows an older
        file at ``p`` (the view is always a tree).
        """
        gone = self.gone_layers()
        keep_ids = self.ancestors(upto) if upto is not None else None
        dels = [d for d in self.deletes if d.obj["path"] is not None]
        fs: dict[str, str] = {}
        for layer in self.valid_layers():
            if layer.id in gone or (at_date is not None and layer.mtime > at_date) or (keep_ids is not None and layer.id not in keep_ids):
                continue
            files = {p: h for p, h in files_of(layer).items()
                     if not any(layer.key < d.key and self.applies(d, p) for d in dels)}
            for c in layer.obj["complete"]:
                fs = {p: h for p, h in fs.items() if not under(p, c)}
            for q in files:
                fs = {p: h for p, h in fs.items() if not (under(p, q) or under(q, p))}
            fs.update(files)
        return fs

    def ancestors(self, layer_id: str) -> "set[str]":
        """The layer and every layer it had seen, through ``parents``."""
        by_id = {x.id: x for x in self.valid_layers()}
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
        seqs = [x.obj["seq"] for x in (*self.layers, *self.deletes, *self.undos, *self.pending)]
        return max(seqs, default=0) + 1

    def tips(self) -> "list[str]":
        """The ``parents`` a new layer records: the valid landed layers that are not already a parent of another valid layer (delete records ignored)."""
        valid = self.valid_layers()
        named = {p for x in valid for p in x.obj["parents"]}
        return sorted(x.id for x in valid if x.id not in named)

    # ---- the keep set (section 4 (5)) ---------------------------------------------------------------------------------------------------------------
    def free_after(self, d: Rec) -> int:
        return d.mtime + d.obj["wait"]

    def keep_set(self, now: int, *, drift: int = DRIFT) -> "tuple[set[str], set[str]]":
        """``(keep, candidates)`` at housekeeping time ``now`` (the listed time of its run file).

        ``keep`` is every object some reading can still return: the entries of every valid layer **minus what a delete record past its ``free-after`` hides**
        (taken over entries ``(layer, path)``, so the same bytes under two names survive the delete of one), the objects of a deleted layer until that record's
        ``free-after``, and every pending file's objects until ``expires + drift``.  ``candidates`` is what housekeeping may free: objects named only by
        hidden entries past their ``free-after``, by a deleted layer past its ``free-after``, or by an expired pending file, and by nothing in ``keep``.
        A late layer names nothing (it never counted).
        """
        keep: set[str] = set()
        cand: set[str] = set()
        gone = self.gone_layers()
        dels = [d for d in self.deletes if d.obj["path"] is not None]
        for layer in self.valid_layers():
            g = gone.get(layer.id)
            if g is not None:
                (cand if now >= self.free_after(g) else keep).update(files_of(layer).values())
                continue
            for p, h in files_of(layer).items():
                hiding = [d for d in dels if layer.key < d.key and self.applies(d, p)]
                if hiding and all(now >= self.free_after(d) for d in hiding):
                    cand.add(h)
                else:
                    keep.add(h)
        for pf in self.pending:
            (cand if now > pf.mtime + pf.obj["ttl"] + drift else keep).update(pf.obj["objects"])
        return keep, cand - keep


def load(files: "Iterable[tuple[str, int, bytes]]") -> Store:
    """Build a ``Store`` from ``(path, listed_mtime, data)`` of every file under ``layers/``, ``pending/``, ``deletes/`` and ``settings/``.

    A file that is not one of ours is skipped silently (``blobs/`` and ``gc/`` are not read here); a file of ours that is not a valid record is counted in
    ``invalid`` and ignored; a ` (n)` copy of the same content is one record with the earliest listed time; a record of a later format sets ``too_new``.
    """
    st = Store()
    groups: dict[tuple[str, str], list[tuple[str, int, bytes]]] = {}
    for path, mtime, data in files:
        parsed = fmt.parse_path(path)
        if parsed is None:
            continue
        groups.setdefault((parsed[0], parsed[2]), []).append((path, mtime, data))
    bucket = {"layer": st.layers, "pending": st.pending, "delete": st.deletes, "undo": st.undos, "setting": st.settings}
    for (kind, _), copies in sorted(groups.items()):
        ok = None
        for path, mtime, data in copies:
            try:
                k, obj, rid = fmt.decode(path, data)
            except fmt.TooNew:
                st.too_new = True
                continue
            except fmt.FormatError:
                continue
            if ok is None or mtime < ok.mtime:
                ok = Rec(k, rid, obj, mtime, path)
        if ok is None:
            if not st.too_new:
                st.invalid += 1
            continue
        bucket[kind].append(ok)
    return st
