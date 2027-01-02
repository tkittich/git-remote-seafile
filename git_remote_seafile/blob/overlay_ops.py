"""``delete`` and ``undo`` as operations on an overlay store (BLOB_FOR_A_PERSON.md section 7; format records ``delete`` and ``undo``).  The commands (``overlay_cli``) resolve what the person typed and print;
this module writes the records and says what happened, so the rules are tested without a command line.

* **A delete is one write-once record per target** (a path or a layer id): it hides the path in every layer older than itself; its ``free-after`` is **its own listed time plus its ``wait``**.  Nothing is
  freed here: housekeeping frees, after ``free-after``, what nothing else names.
* **An undo is one more write-once record per delete record it cancels, and no pending file**: it counts only if it is **listed at or before the record's deadline**,
  ``D(R) = R.listed + R.wait - drift`` (the record's ``free-after`` a drift earlier).  The undo is written, then listed, and it says "back" only after a fresh read shows the path in the view; one that
  was listed late counts for nobody and is deleted by exact name.  What an undo is told is judged by listed times; the newest listed time of what it read (never a client clock) only decides whether to try."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field, replace
from collections.abc import Iterable
from typing import Any

from . import freshness, proof
from . import overlay as ov
from .overlay import Rec
from .overlay_put import OverlayWriter, Written
from .settings import DEFAULT_WAIT
from ..client import SeafileAPIError
from .store import Store, StoreError, StoreTransportError, lost_connection

ID_PREFIX = re.compile(r"^[0-9a-f]{6,64}$")


class OpsRefusal(StoreError):
    """A refusal with a short code the command prints with its hint."""

    def __init__(self, code: str, reason: str, hint: str = "") -> None:
        super().__init__(reason)
        self.code, self.reason, self.hint = code, reason, hint


@dataclass
class Deleted:
    target: str                     # the path, or the layer id
    layer: bool
    record: Written
    wait: int
    free_after: int                 # the record's own listed time plus its wait
    undo_until: int                 # a drift earlier: the last instant an undo record may be listed
    freed_bytes: int = 0            # what only the target held (a visible entry elsewhere keeps the rest)
    hidden: bool = True             # D82/D109: a fresh read shows nothing the record should hide (``False``: some layer listed before the record still shows)
    tied: bool = False              # a layer listed in the record's own second still shows the path: unconfirmed (nothing is claimed)
    proved: bool = True             # the read that judged it went through a proved root (``False``: no proved read could be had, so what was printed is unconfirmed)
    undone: bool = False            # an ``undo`` of the record was listed before this command could say it was hidden: the other person's choice, never written over
    part: int = 0                   # files that were shown under the target when the command began and are not now
    still: "list[str]" = field(default_factory=list)          # files under the target that the view shows after the delete
    also: "list[str]" = field(default_factory=list)           # files it hides that the person was not shown: stored or brought back by another machine meanwhile


@dataclass
class Undone:
    record_id: str
    target: str
    back: "list[str]" = field(default_factory=list)
    late: bool = False
    note: str = ""
    still: "list[str]" = field(default_factory=list)          # paths under a folder brought back that were deleted one by one before it, and stay hidden (W399)
    hollow: "list[str]" = field(default_factory=list)         # listed again, but their stored bytes are gone: not "back"


def _gate(writer: OverlayWriter, *, repairing: bool = False) -> ov.Store:
    """What every change to the store asks first; the store it read, so the caller does not read it twice."""
    writer.store.check_root(create=False)
    writer.store.require_writable()
    risk = writer.client.hidden_history_risk(writer.repo, "objects", lost_raises=True) if hasattr(writer.client, "hidden_history_risk") else None
    if risk:
        raise OpsRefusal("risk", risk)
    return require_known_format(writer.read_store(), repairing=repairing)


def require_known_format(st: ov.Store, *, repairing: bool = False, for_freeing: bool = False) -> ov.Store:
    """Check the very view used to authorize a change, including a migration with no layers."""
    if st.too_new:                             # a record of a later format: the store is only read, nothing is written into it
        raise OpsRefusal("too-new", "this store holds a record of a later format (" + ", ".join(sorted(st.too_new_in)) + "); upgrade git-remote-seafile to change it")
    # An unreadable delete can make a migrated name seem live, so even
    # a freshly proved listing cannot release a pin. Keep repair reachable.
    # What releases a protection (a 0.11 pin) is as strict as ``free``; the repair is what makes the store whole, so it is not asked for that first (W303).
    if for_freeing:
        if st.lost_layers() or st.invalid_total() or st.missing_layers(for_freeing=True):
            raise OpsRefusal("incomplete-view", "the store history is incomplete, so nothing that protects an object is released. Run 'sfblob status'")
    elif not repairing and (st.missing_layers() or st.unreadable_names()):
        raise OpsRefusal("incomplete-view", "the store history is incomplete. Run 'sfblob status': it names the way out")
    return st


def store_wait(st: ov.Store) -> int:
    setting = st.setting("wait")
    return int(setting.obj["value"]) if setting is not None and isinstance(setting.obj["value"], int) else DEFAULT_WAIT


def unique_bytes(view: "dict[str, tuple[str, int, int, bool]]", targets: "list[str]") -> int:
    """The bytes only the targets hold: an object that a visible path outside them also names is not freed by deleting them."""
    def inside(path: str) -> bool:
        return any(path == t or path.startswith(t + "/") for t in targets)

    held_elsewhere = {h for p, (h, _s, _m, _x) in view.items() if not inside(p)}
    seen: "dict[str, int]" = {}
    for p, (h, size, _m, _x) in view.items():
        if inside(p) and h not in held_elsewhere:
            seen[h] = size
    return sum(seen.values())


def live_records(st: ov.Store) -> "list[Rec]":
    """The delete records that still hide something: not cancelled for everything they name."""
    undos = st._undos_by_record()
    out = []
    for d in st.deletes:
        if d.obj["path"] is None:
            if not any(u.obj["paths"] == "all" for u in undos.get(d.id, ())):
                out.append(d)
        elif not st._cancelled(undos, d, d.obj["path"]):
            out.append(d)
    return sorted(out, key=lambda r: r.key)


def server_floor(st: ov.Store) -> int:
    """The newest listed time of any record this read saw: a lower bound of the server's time that comes from the server (no client clock).  A record whose deadline is below it is past."""
    return max((x.mtime for x in (*st.layers, *st.pending, *st.deletes, *st.undos, *st.settings)), default=0)


def server_now(store: Store, st: ov.Store, *, local_fallback: bool = False) -> int:
    """What time the server says it is, as well as it is known **without writing**: the newest record's listed time, or the server's own ``Date`` header (a store nobody writes to has no newer
    record: round 27, Opus 2a/b: a delete you walk away from looked "inside its window" for ever).  With no ``Date`` header the local clock is used only when asked (``local_fallback``): as a
    hint to *try* a housekeeping run, never to decide one (a run decides from the listed time of its own run file)."""
    floor = server_floor(st)
    client = getattr(store, "client", None)
    if client is not None and getattr(client, "server_time_measured", False):
        return max(floor, int(client.get_server_time()))
    return max(floor, int(time.time())) if local_fallback else floor


def restorable(st: ov.Store, now: "int | None" = None) -> "list[Rec]":
    """The live delete records whose undo window is not over (by the server's own listed times, or *now* when the caller knows the server's time): what ``ls --deleted`` and a bare ``undo`` show."""
    floor = server_floor(st) if now is None else now
    return [d for d in live_records(st) if d.mtime + d.obj["wait"] - ov.DRIFT >= floor]


def affected_objects(st: ov.Store, paths: "list[str]", layers: "list[str]", wait: int) -> "set[str]":
    """The object hashes whose free date is infinite now and finite once a delete record for these targets exists."""
    from dataclasses import replace
    before = st.fates()
    seq = st.next_seq()
    floor = server_floor(st)
    extra = [Rec("delete", "f" * 64, {"v": 1, "kind": "delete", "nonce": "0" * 16, "seq": seq + i, "wait": wait, "machine": "x", "path": None if is_layer else t, "layer": t if is_layer else None}, floor, "")
             for i, (t, is_layer) in enumerate([*((p, False) for p in paths), *((i, True) for i in layers)])]
    after = replace(st, deletes=[*st.deletes, *extra]).fates()
    return {h for h, t in after.items() if before.get(h, float("inf")) == float("inf") and t != float("inf")}


def freed_by(st: ov.Store, paths: "list[str]", layers: "list[str]", wait: int) -> int:
    """The bytes **only** these targets hold: the objects whose free date is infinite now and finite once a delete record for the targets exists (one function, ``Store.fates``, answers: the
    history, a pending file and a second name for the same bytes all count)."""
    sizes = {h: size for layer in st.valid_layers() for h, size, _m, _x in ov.entries_of(layer).values()}
    return sum(sizes.get(h, 0) for h in affected_objects(st, paths, layers, wait))


def resolve_layer(st: ov.Store, given: str) -> str:
    """A layer id from a prefix (6 hex digits or more)."""
    if not ID_PREFIX.fullmatch(given):
        raise OpsRefusal("bad-id", f"{given!r} is not a layer id (6 or more hex digits)", "use the id that put printed after the word layer")
    hits = sorted({x.id for x in st.valid_layers() if x.id.startswith(given)})
    if not hits:
        raise OpsRefusal("no-layer", f"no layer starts with {given}", "use the id that put printed after the word layer")
    if len(hits) > 1:
        raise OpsRefusal("ambiguous-id", f"{given} starts {len(hits)} layers: " + ", ".join(h[:12] for h in hits[:5]), "type more of the id")
    return hits[0]


def _stopped(exc: Exception, before: str, name: str, done: str, rest: "Iterable[str]") -> StoreError:
    """The error of a command that stopped at the record for *name*.  That record may have landed (the listing that looks for it can fail too), so nothing is claimed of it; the ones
    after it were not sent.  *before*: what is written already."""
    later = ", ".join(dict.fromkeys(rest))
    return StoreError(f"{exc}; {before}whether {name} was {done} is not known (`sfblob ls` shows it)" + (f"; not sent: {later}" if later else ""))


# ---- delete -------------------------------------------------------------------------------------------------------------------------------------------
def delete(writer: OverlayWriter, *, paths: "list[str]", layers: "list[str]", machine: str, wait: "int | None" = None, min_wait: "int | None" = None, shown: "dict[str, Any] | None" = None) -> "list[Deleted]":
    """Write one delete record per path or layer, each with a fresh ``seq`` above everything listed.  The caller has resolved and confirmed the targets.
    *shown*: the view the person was asked about (by default, what the store shows now): what the records hide beyond it is named."""
    st = _gate(writer)
    view = st.view_entries()
    current_wait = store_wait(st)
    if min_wait is not None and current_wait < min_wait:
        raise OpsRefusal("changed", "the store's delete wait shortened while this command was running, so nothing was deleted", "run the same command again")
    wait = current_wait if wait is None else wait
    seq = st.next_seq()
    out: "list[Deleted]" = []
    targets = [*((p, False) for p in paths), *((i, True) for i in layers)]
    for target, is_layer in targets:
        rec = {"v": 1, "kind": "delete", "nonce": writer.token(), "seq": seq, "wait": wait, "machine": machine,
               "path": None if is_layer else target, "layer": target if is_layer else None}
        seq += 1
        try:
            written = writer.write_record("delete", rec)
        except (StoreError, SeafileAPIError) as exc:
            done = ", ".join(d.target for d in out)          # these are hidden and their undo window runs: said, not left to be found (W387)
            before = f"deleted before this failed: {done} (`sfblob undo` brings them back); " if out else ""
            raise _stopped(exc, before, target, "deleted", [t for t, _ in targets[len(out) + 1:]]) from exc
        freed = 0 if is_layer else unique_bytes(view, [target])
        out.append(Deleted(target, is_layer, written, wait, written.listed + wait, written.listed + wait - ov.DRIFT, freed))
    _prove_hidden(writer, out, view if shown is None else shown)
    return out


def _own_record(st: ov.Store, d: "Deleted") -> "Rec | None":
    return next((x for x in st.deletes if x.id == d.record.id), None)


def _state(st: ov.Store, d: "Deleted") -> str:
    """What a proved read says of one delete: ``unproved`` (the read does not list our own record: a consistent lagging replica passes every id check, only a record
    we know we wrote can show it is not behind), ``undone`` (a counting ``undo`` cancels our record, whole or in part: someone's choice), ``stale`` (a layer **listed before** the record still shows what it should hide and the record's ``(seq, id)`` does not outrank it: the read the
    ``seq`` came from was stale), ``tied`` (the same, listed in the record's own second: another machine's later put cannot be told from a stale read, so nothing is claimed), or ``ok``.
    A layer the record outranks is hidden by it and can show only because an ``undo`` cancelled the record: that is the person's choice, never a stale read.  A layer listed after the record, or
    any later layer that shows the path, is another machine's later put: it is meant to show."""
    rec = _own_record(st, d)
    if rec is None:
        return "unproved"
    undos = st._undos_by_record()
    if any(u.obj["paths"] == "all" or not d.layer for u in undos.get(rec.id, ())):    # a list-form undo of a layer delete cancels nothing (the format)
        return "undone"
    gone = st.gone_layers()
    later: "set[str]" = set()                                           # per path: a later put of one path says nothing about another
    before: "set[str]" = set()
    tied: "set[str]" = set()
    for layer in st.valid_layers():
        if layer.id in gone:
            continue
        if d.layer:
            if layer.id != d.target:
                continue
            paths = {""}
        else:
            paths = {p for p in ov.files_of(layer) if ov.under(p, d.target) and not st.hiding(layer, p)}
        if not paths:
            continue
        if not d.layer and layer.key < rec.key:
            continue                                                    # outranked by our record: shown only because an undo cancelled it
        if layer.mtime > d.record.listed:
            later |= paths                                              # a later put by another machine is meant to show, and it shadows what a stale layer under it shows
        elif layer.mtime == d.record.listed:
            tied |= paths
        else:
            before |= paths
    if before - later:
        return "stale"
    return "tied" if tied - later else "ok"


def proved_read(writer: OverlayWriter, tries: int = proof.STALL_TRIES, witnesses: "Iterable[str]" = ()) -> ov.Store:
    """The store read **through a proved root** (each folder is the one its parent named: ``OverlayWriter.read_proved``), taken again when the root moves under it.  Raises ``freshness.NotFresh``
    when no proved read could be had: a caller that judges a write by what it reads back must not judge it by a read that can be as stale as the one it checks.  *witnesses*:
    the ids of records this caller wrote; a read that does not list every one of them is a consistent replica from before the write (every ``oid`` matches inside a stale snapshot) and is taken
    again."""
    want = set(witnesses)

    def read() -> ov.Store:
        st = writer.read_proved(writer.unproved_root())
        if want and not want <= {x.id for x in (*st.deletes, *st.undos)}:
            raise freshness.NotFresh("the proved read does not list the record written a moment ago: a replica that lags")
        return st

    return proof.again(read, tries)


def read_back(writer: OverlayWriter, what: str, witnesses: "Iterable[str]" = ()) -> ov.Store:
    """``proved_read`` after a write.  The record is on the server however this read ends, so the error says that: a lost connection stays one (exit 3), any other failure is "not confirmed"
    (``freshness.NotFresh``)."""
    try:
        return proved_read(writer, witnesses=witnesses)
    except freshness.NotFresh:
        raise
    except (StoreError, SeafileAPIError) as exc:
        if lost_connection(exc):
            raise StoreTransportError(f"{what} is written, but it could not be confirmed: {exc}") from exc
        raise freshness.NotFresh(f"{what} is written, but it could not be confirmed: {exc}") from exc


def _prove_hidden(writer: OverlayWriter, out: "list[Deleted]", shown: "dict[str, Any]") -> None:
    """D82/D109: a proved read after the writes (it must list our records) must show every target hidden.  One that a layer listed before its record still shows (another machine's put,
    which the read the ``seq`` came from did not see) is reported as not hidden, never as deleted.  *shown* is the view the person was asked about; what the records hide beyond it is named:
    a file another machine stored, or brought back with ``undo``, since then.

    No second record is written by itself: the person was asked about what the first read showed.  One that ranks above what is there now also hid what another machine put, or brought
    back with ``undo``, meanwhile, and its bytes were freed later; every rule for taking it back left an order in which it stayed (W592)."""
    try:
        st = read_back(writer, "the delete", [d.record.id for d in out])
    except freshness.NotFresh:
        for d in out:
            d.proved = False                                            # no proved read: the records are written and nothing is claimed beyond that (the command says so)
        return
    for d in out:
        state = _state(st, d)
        d.hidden, d.tied, d.undone = state == "ok", state == "tied", state == "undone"
    ours = {d.record.id for d in out}
    now, without = set(st.view_entries()), replace(st, deletes=[x for x in st.deletes if x.id not in ours]).view_entries()
    for d in (x for x in out if not x.layer):
        d.still = sorted(p for p in now if ov.under(p, d.target))
        d.part = sum(ov.under(p, d.target) and p not in now for p in shown)
        d.also = sorted(p for p, entry in without.items() if ov.under(p, d.target) and p not in now and entry != shown.get(p))


# ---- undo ---------------------------------------------------------------------------------------------------------------------------------------------
def targets_for(st: ov.Store, *, name: "str | None" = None, record_id: "str | None" = None, layer: "str | None" = None) -> "list[tuple[Rec, list[str] | str]]":
    """The live delete records an undo cancels and, for each, the ``paths`` of the undo record (``"all"`` or the paths below the record's path).

    * a **name**: the records that name it or a folder above it (above: for the files under the name only);
    * a **record id** (a prefix of 6 or more hex digits): that record, ``all``;
    * a **layer id**: every live record that removes it (cancelling one of two leaves it gone, so all of them)."""
    live = live_records(st)
    out: "list[tuple[Rec, list[str] | str]]" = []
    if name is not None:
        for d in live:
            p = d.obj["path"]
            if p is None:
                continue
            if name == p or name.startswith(p + "/") or p == "":
                out.append((d, "all" if name == p else [name]))
    elif record_id is not None:
        hits = [d for d in live if d.id.startswith(record_id)]
        if len(hits) > 1:
            raise OpsRefusal("ambiguous-id", f"{record_id} starts {len(hits)} delete records", "type more of the id")
        out = [(d, "all") for d in hits]
    elif layer is not None:
        out = [(d, "all") for d in live if d.obj["layer"] == layer]
    return out


def brings_back(st: ov.Store, target: "tuple[Rec, list[str] | str]") -> bool:
    """Whether an undo of *target* (of ``targets_for``, which takes any name under a deleted folder) has a stored file to bring back."""
    return _stored_under(st, target[0], _asked_back(*target)[0])


def below(st: ov.Store, name: str) -> "list[str]":
    """Paths of live records under *name*: a message for an ``undo`` of a folder whose files were deleted one by one."""
    return sorted({d.obj["path"] for d in live_records(st) if d.obj["path"] is not None and d.obj["path"].startswith(name + "/")})


def _asked_back(rec: Rec, paths: "list[str] | str") -> "tuple[list[str], str]":
    """The paths an undo of *rec* asks back, and the name it is called by."""
    wanted = [rec.obj["path"]] if paths == "all" and rec.obj["path"] is not None else (list(paths) if isinstance(paths, list) else [])
    label = rec.obj["path"] if rec.obj["path"] is not None else f"layer {rec.obj['layer'][:12]}"
    return wanted, wanted[0] if len(wanted) == 1 else label


def undo(writer: OverlayWriter, targets: "list[tuple[Rec, list[str] | str]]", *, machine: str, now: "float | None" = None) -> "list[Undone]":
    """One undo record per target still in time; each listed, and the ones that landed late removed.  Then a fresh read decides what is back."""
    st = _gate(writer)
    results: "list[Undone]" = []
    written: "list[tuple[Undone, Written, Rec, list[str]]]" = []
    floor = server_floor(st)
    seq = st.next_seq()
    for at, (rec, paths) in enumerate(targets):
        deadline = rec.mtime + rec.obj["wait"] - ov.DRIFT
        wanted, name = _asked_back(rec, paths)
        res = Undone(rec.id, name)
        results.append(res)
        too_late = f"{res.target} was deleted too long ago to undo (the undo window ended {_iso(deadline)}): put the files again"
        if floor > deadline:                                  # the server's own newest listed time is already past the deadline (no client clock is compared)
            res.late = True
            res.note = too_late
            continue
        if wanted and not _stored_under(st, rec, wanted):
            res.note = f"nothing is stored at {res.target} under that delete: there is nothing to bring back"
            continue
        obj = {"v": 1, "kind": "undo", "nonce": writer.token(), "seq": seq, "cancels": rec.id, "paths": paths, "expires": deadline, "machine": machine}
        seq += 1
        try:
            w = writer.write_record("undo", obj)
        except (StoreError, SeafileAPIError) as exc:
            done = ", ".join(dict.fromkeys(r.target for r, *_ in written))          # as in ``delete`` (W387)
            before = f"undo written before this failed: {done}; " if written else ""
            raise _stopped(exc, before, name, "brought back", [_asked_back(*later)[1] for later in targets[at + 1:]]) from exc
        if w.listed > deadline:                               # listed late: it counts for nobody (every reader ignores it); remove it by exact name
            writer.delete_copies(w)
            res.late = True
            res.note = too_late
            continue
        try:
            twin = writer.write_record("undo", {**obj, "nonce": writer.token(), "seq": seq})          # twice, as two different files: one damaged one must not bring the delete back (W338)
            if twin.listed > deadline:
                writer.delete_copies(twin)
        except (StoreError, SeafileAPIError) as exc:          # the first copy is in place and counts: the files are back (W388)
            writer.notes.append(f"Note: {res.target} is back; the second copy of its undo could not be confirmed ({exc})")
        seq += 1
        written.append((res, w, rec, wanted))
    _judge_back(writer, written)
    return results


def _judge_back(writer: OverlayWriter, written: "list[tuple[Undone, Written, Rec, list[str]]]") -> None:
    """What each undo brought back, said on its ``Undone``: from a proved read, and only paths whose stored bytes are there."""
    if not written:
        return
    try:
        fresh = read_back(writer, "the undo", [w.id for _res, w, _rec, _wanted in written])    # what is back is judged by a proved read, not by one that can be as stale as the read the undo started from
    except freshness.NotFresh:
        for res, _w, _rec, _wanted in written:          # the undo is written; that it took effect is not claimed from a read that may be stale
            res.back = []
            res.note = f"the undo of {res.target} is written, but it could not be confirmed (the server's answers could not be proved current): run `sfblob ls` in a minute to see it"
        return
    view = fresh.view_entries()
    judged: "list[tuple[Undone, dict[str, tuple[str, int]]]]" = []
    for res, _w, rec, wanted in written:
        res.still = below(fresh, res.target)          # from the read that judged what is back: not a read of its own
        if rec.obj["path"] is None:                       # a layer delete: what is back is what the view shows of that layer's files now (another delete may still hide them)
            lid = rec.obj["layer"]
            layer = next((x for x in fresh.valid_layers() if x.id.startswith(lid) or lid.startswith(x.id)), None)
            layer_entries = ov.entries_of(layer) if layer is not None else {}
            res.back = sorted(pth for pth in layer_entries if pth in view)
            expected = {pth: (layer_entries[pth][0], layer_entries[pth][1]) for pth in res.back}
        else:
            res.back = sorted({x for want in wanted for x in view if x == want or x.startswith(want + "/")})
            expected = {pth: (view[pth][0], view[pth][1]) for pth in res.back}
        if not res.back:
            res.note = f"the undo of {res.target} is written, but nothing of it shows in the view: another delete may still hide it (sfblob ls --deleted)"
        else:
            judged.append((res, expected))
    _split_hollow(writer.store, judged)


def _split_hollow(store: Store, judged: "list[tuple[Undone, dict[str, tuple[str, int]]]]") -> None:
    """A path in the view is a name, not bytes: what was deleted may have lost its object since, and "back" is what people trust (Opus review 2026-12-26)."""
    try:
        gone = store.lacking({h: size for _res, expected in judged for h, size in expected.values()})
    except (StoreError, SeafileAPIError) as exc:
        for res, _expected in judged:
            res.back, res.note = [], f"the undo of {res.target} is written, but whether the stored contents are there could not be checked ({exc}): run `sfblob status --verify`"
        return
    for res, expected in judged:
        res.hollow = [p for p in res.back if expected[p][0] in gone]
        res.back = [p for p in res.back if expected[p][0] not in gone]


def _stored_under(st: ov.Store, rec: Rec, wanted: "list[str]") -> bool:
    """Does a layer older than the record hold a file at or under one of the paths asked for (the thing an undo brings back)?"""
    for layer in st.valid_layers():
        if layer.key >= rec.key:
            continue
        for p in ov.files_of(layer):
            if any(p == w or p.startswith(w + "/") for w in wanted):
                return True
    return False


def _iso(ts: float) -> str:
    """A local ISO time to the minute; a time the platform cannot convert (the stub's listed times are tiny numbers) is shown in UTC."""
    from datetime import datetime, timezone
    try:
        return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="minutes")
    except (OSError, OverflowError, ValueError):
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="minutes")


def iso(ts: float) -> str:
    return _iso(ts)

