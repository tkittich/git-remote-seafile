"""``status``, with ``--verify`` and ``--repair``."""

from __future__ import annotations

import gzip
import json
import math
import zlib

import argparse
from typing import Any


from ..client import ListedButUnreadableError, SeafileAPIError
from ..listing import Absent, Present, probe_file, Unknown
from . import batch_put
from . import cache as cache_mod
from . import pins as pins_mod
from . import format_v1 as fmt
from . import overlay_hk as hk_mod, overlay_ops, recover, refs, settings as settings_mod
from . import overlay as ov
from . import runs as runs_mod
from .metacache import CacheUnusable
from .overlay_put import OverlayWriter
from .overlay_session import (CONFIG_FILE, EXIT_REFUSED, Access, Refusal, Session, _n, library_access, load_config, open_address, open_session, read_warning,  # noqa: F401
                              require_write, session_of)
from .store import NotInStore, ReadBackMismatch, Store, StoreError, lost_connection
from .cli_common import (EXIT_TRANSPORT, Machine, Printer, _SUBSET, _ask, _show_wait, _size, _what, undo_command)


# ---- status -------------------------------------------------------------------------------------------------------------------------------------------
def _staging(store: Store) -> "dict[str, int]":
    """The folders of puts under ``staging/`` and the bytes in them.  A listing that cannot be had counts as none."""
    folders = size = 0
    try:
        for e in store.client.list_dir(store.repo_id, f"{store.root}/staging", fresh=True):
            if not batch_put.is_a_puts_folder(e):
                continue
            folders += 1
            size += sum(int(f.get("size") or 0) for f in store.client.list_dir(store.repo_id, f"{store.root}/staging/{e['name']}", fresh=True))
    except SeafileAPIError:
        pass
    return {"folders": folders, "bytes": size}


def _store_status(m: Machine, name: str, entry: "dict[str, Any]") -> "dict[str, Any]":
    sess = session_of(m, name, entry)
    store = sess.store
    store.check_root(create=False)                                              # a store that is not there is an error, not "0 files"
    writer = sess.writer
    st = writer.read_store()
    view = st.view_entries()
    unique = {h: size for h, size, _m, _x in view.values()}
    by_top: "dict[str, int]" = {}
    for path, (_h, size, _m, _x) in view.items():
        top = path.split("/", 1)[0]
        by_top[top] = by_top.get(top, 0) + size
    now = overlay_ops.server_now(store, st)
    live = overlay_ops.restorable(st, now)
    wait = overlay_ops.store_wait(st)
    days = store.client.get_history_limit(store.repo_id) if hasattr(store.client, "get_history_limit") else None
    ok, why = hk_mod.history_allows(days, max([wait] + [d.obj["wait"] for d in live]))
    dates = hk_mod.Housekeeper._dates(st, lambda hs: {}, int(now), space=ok)  # no space date while the history guard blocks freeing
    by_record = {d["record"]: d for d in dates}
    rows = []
    for d in live:
        row = by_record.get(d.id, {})
        rows.append({"id": d.id, "target": _what(d), "cmd": f"sfblob undo --at {d.id[:12]}" if d.obj["path"] is None else undo_command(d.obj['path']), "deleted": d.mtime, "undo_until": d.mtime + d.obj["wait"] - ov.DRIFT, "space_back": row.get("space_back")})
    keep, due_now = st.keep_set(int(now))                               # what a run would free now, from the records already read
    sizes = {h: size for layer in st.valid_layers() for h, size, _m, _x in ov.entries_of(layer).values()}
    due = {h: sizes[h] for h in due_now if h in sizes}
    try:                                                                # the records say an object is due for ever, so what a run already deleted is dropped: only objects still listed under their own name are due
        present: "set[str]" = set()
        for xx in sorted({h[:2] for h in due}):
            listing = store._listing(f"{store.root}/blobs/{xx}", fresh=True)
            present |= {str(e.get("name")) for e in (listing.entries if listing is not None else [])}
        due = {h: size for h, size in due.items() if h in present}
    except (StoreError, SeafileAPIError):
        pass                                                            # not listable now: the records' answer stands
    runs_unread = False
    try:
        runs = runs_mod.runs(store)
    except (StoreError, SeafileAPIError):
        runs, runs_unread = {}, True          # said as unknown, never as "never"
    last = max((r.finished for r in runs.values() if r.finished is not None), default=None)
    dead = sum(1 for r in runs.values() if r.finished is None)
    expired = sum(1 for pf in st.pending if pf.obj["for"] == "put" and pf.obj["objects"] and now > pf.mtime + pf.obj["ttl"] + ov.DRIFT)
    from .. import quota
    try:
        quota_info = quota.account_quota(store.client) if library_access(store).mine else None
    except Exception:  # noqa: BLE001 - informational
        quota_info = None
    try:
        reverted = hk_mod.last_revert(store.client, store.repo_id, since=now - settings_mod.RESTORE_QUIET)
    except hk_mod.HistoryUnanswered:
        reverted = None                                                 # status is information; the housekeeper's run is the one that fails closed
    if reverted is not None and reverted < now - settings_mod.RESTORE_QUIET:
        reverted = None                                                 # old news: only a restore inside RESTORE_QUIET (a week) is said
    return {"store": name, "address": entry["address"], "staging": _staging(store), "files": len(view), "objects": len(unique), "bytes": sum(unique.values()),
            "quota": quota_info, "reverted": reverted, "due": {"objects": len(due), "bytes": sum(due.values())}, "largest": sorted(by_top.items(), key=lambda kv: -kv[1])[:3], "layers": len(st.valid_layers()), "late": len(st.late_layers()), "late_kept": len([x for x in st.late_layers() if x.id not in st.replaced_layers()]) + len(st.late_undos()), "deleted": rows,
            "runs_unread": runs_unread, "wait": wait, "history_days": days, "history_ok": ok, "history_note": "" if ok else why, "last_run": last, "dead_runs": dead, "pending": len(st.pending), "pending_expired": expired,
            "invalid": [{"path": pth, "size": size, "listed": t, "ours": fmt.parse_path(pth) is not None} for pth, size, t in st.invalid_files], "too_new": st.too_new, "_st": st, "_store": store, "_writer": writer, "_sess": sess}


def _subset_of(text: "str | None") -> "tuple[int, int] | None":
    """``--subset K/N``: the K-th of N parts of the objects, by the first four hex digits of the hash (so a part is the same every day, and N days of K = 1..N cover every object)."""
    if text is None:
        return None
    m = _SUBSET.match(text)
    if not m or not 1 <= int(m.group(1)) <= int(m.group(2)):
        raise Refusal("bad-subset", f"{text!r} is not K/N with 1 <= K <= N", "for example sfblob status --verify --subset 3/30")
    return int(m.group(1)), int(m.group(2))


def _verify(m: Machine, p: Printer, doc: "dict[str, Any]", deep: bool, subset: "tuple[int, int] | None" = None, dry_run: bool = False) -> "list[str]":
    """Every object a valid layer names **and the keep set still protects** is listed at its size (history and live deletes included, not only the current view); only with ``deep`` are its
    bytes read and hashed, and only then is it said to be verified.  An object
    only housekeeping's tombstone holds is renamed back first (section 4 (6))."""
    store: Store = doc["_store"]
    st = doc["_st"]
    keep, _cand = st.keep_set(int(overlay_ops.server_now(store, st)))   # the server's time (its listed records, its ``Date`` header), never this machine's clock; round 27 (Gemini C1): not the newest record alone, or an object ``auto`` freed on a quiet store was "still kept" and ``--verify`` pulled it back out of the trash
    where: "dict[str, str]" = {}
    objs: "dict[str, int]" = {}
    for layer in st.valid_layers():
        for path, (h, size, _m2, _x) in ov.entries_of(layer).items():
            if h in keep and (subset is None or int(h[:4], 16) % subset[1] == subset[0] - 1):
                objs[h] = size
                where.setdefault(h, path)
    present: "dict[str, int]" = {}
    for xx in sorted({h[:2] for h in objs}):
        for e in store.client.list_dir(store.repo_id, f"{store.root}/blobs/{xx}", fresh=True):          # one "not found" must not make every object of the folder missing
            n = str(e.get("name"))
            if len(n) == 64 and e.get("type") != "dir":
                present[n] = int(e.get("size") or 0)
    problems: "list[str]" = []
    said: "set[str]" = set()          # the objects a problem is already said of
    rescued = 0
    for h, size in sorted(objs.items()):
        if present.get(h) == size:
            continue
        if not dry_run and recover.rescue(store, h, size, damaged=h in present):          # renames or restores on the server
            rescued += 1
            present[h] = size
            continue
        said.add(h)
        if h in present:
            problems.append(f"{where[h]} is stored with {present[h]} bytes and the layer says {size}: put that file again, or {_the_earlier(h)}")
        elif dry_run:
            problems.append(f"not under its name: {where[h]} ({h[:12]}); a run without --dry-run brings back what the quarantine or the trash holds")
        else:
            problems.append(f"an object a layer names is not under its name and could not be brought back: {where[h]} ({h[:12]}); it may still be in the library's trash (a Note above says when that could not be searched): look there before treating it as lost")
    if deep:
        for h in sorted(objs):
            if h in said:          # by the hash, not by looking for its letters in the messages (a file's name can hold them)
                continue
            try:
                store.prove(refs.full(f"sha256:{h}"), listed=present.get(h))
            except (StoreError, SeafileAPIError) as exc:
                if isinstance(exc, ReadBackMismatch) and not dry_run and recover.rescue(store, h, objs[h], damaged=True):
                    rescued += 1          # read whole before it took the name
                    continue
                if not isinstance(exc, (ReadBackMismatch, NotInStore)):          # a read that failed says nothing about the file: no advice to put another in its place
                    problems.append(f"{where[h]} ({h[:12]}) could not be read, so it is not known whether it is whole: {exc}. If every run says so, keep any copy you have, and {_the_earlier(h)}")
                    continue
                problems.append(f"{where[h]} ({h[:12]}) does not read back right: {exc}. Keep any copy you have, and {_the_earlier(h)}; or, if you have the file, delete that object there and put the file again")
    part = f" (part {subset[0]} of {subset[1]})" if subset else ""
    looked = (f"verified {_n(len(objs), 'object')}{part} (their bytes too)" if deep else          # never "verified" for a look at the listing (walk-through 2026-12-25, find 13)
              f"checked {_n(len(objs), 'object')}{part}: names and sizes only, no bytes were read (`sfblob status --verify --deep` reads and hashes them)")
    p.line(f"  {looked}" + (f"; {rescued} brought back from quarantine" if rescued else "") + (f"; {len(problems)} problems" if problems else ""))
    late = doc["late"]
    if late:
        p.line(f"  {_n(late, 'late layer')} (listed after their deadline: no reader counts them)")
    return problems


def _the_earlier(h: str) -> str:
    return f"restore the earlier version of blobs/{h[:2]}/{h[:12]}... from its history in the library's web interface"


def _gate_or_refuse(writer: OverlayWriter) -> None:
    try:
        overlay_ops._gate(writer, repairing=True)
    except overlay_ops.OpsRefusal as exc:
        raise Refusal(exc.code, exc.reason, exc.hint) from None


def _delete_by_name(writer: OverlayWriter, path: str) -> bool:
    """Delete one file by its exact name; True when the server still has it afterwards (a 200 is not a deletion: a proxy's page answers 200, so the file is asked for again - round 12, F7)."""
    folder = writer._folder(path)
    writer.client.delete_file_checked(writer.repo, folder)
    ans = probe_file(writer.client, writer.repo, folder, max_bytes=fmt.MAX_COMPRESSED)
    if isinstance(ans, Unknown):
        if isinstance(ans.error, ListedButUnreadableError):          # it is listed: it is still there
            return True
        raise ans.error or SeafileAPIError(ans.reason)
    return isinstance(ans, Present)


def _not_of_a_running_put(p: Printer, store: Store, st: Any, ours: "list[dict[str, Any]]") -> "list[dict[str, Any]]":
    """*ours* without the pending files a put may still be working under: its pending file is all that keeps what it uploaded, so it goes only once no put's lease can reach it (W353)."""
    if not any(x["path"].startswith("pending/") for x in ours):
        return ours
    now = overlay_ops.server_now(store, st)
    young = [x for x in ours if x["path"].startswith("pending/") and now <= x["listed"] + settings_mod.TTL_CAP + ov.DRIFT]
    for x in young:
        p.line(f"  left alone: {x['path']} (a put may still be running under it: run this again after {overlay_ops.iso(x['listed'] + settings_mod.TTL_CAP + ov.DRIFT)}; nothing is freed until then)")
    return [x for x in ours if x not in young]


def _repair(m: Machine, p: Printer, doc: "dict[str, Any]", yes: bool, dry_run: bool = False) -> int:
    """Delete by exact name the unreadable files whose names are ours (they stop all freeing): never a name that does not parse (a later version may own it)."""
    ours = [x for x in doc["invalid"] if x["ours"]]
    left = [x for x in doc["invalid"] if not x["ours"]]
    writer: OverlayWriter = doc["_writer"]
    st = writer.read_store()
    every = len(ours)
    ours = _not_of_a_running_put(p, doc["_store"], st, ours)
    waiting = every - len(ours)
    proven, lost, damaged = _losses(p, writer, st, ours, left)
    if not ours and not lost:
        p.line("  nothing to repair" if not waiting else "  nothing else to repair now")
        return 0
    for x in ours:
        p.line(f"  unreadable: {x['path']} ({_size(x['size'])})")
    if any(x["path"].startswith("settings/") for x in ours):
        p.line("  a damaged setting may have recorded a lost layer: if `status` ever said one was, restore this file from the library's history before `sfblob free`")
    if any(x["path"].endswith(".undo") for x in ours):
        p.line("  a damaged undo: unless its second copy is there, the delete it cancelled applies again once this file is gone. Look in `sfblob ls`, and run `sfblob undo` again before `sfblob free`; once its undo window has ended, restore this file from the library's history instead")
    owed = any(x["path"].startswith("pending/") for x in ours) and (
        doc["_store"].was_of_0_11 or any(folder.startswith("migrated/") for x in st.valid_layers() for folder in x.obj["tree"]))          # a candidate's upgrade left no list in the marker
    if owed:
        p.line("  a damaged file under pending/ may have said which objects of 0.11 an upgrade still had to name: nothing is freed until `sfblob upgrade` has named them (it then gives a name to every object, those of deleted files too)")
    late = {x.id for x in st.late_layers()}
    for layer in lost:
        gone = "is damaged" if layer in damaged else "is listed too late to count" if layer in late else "is not there"
        if layer not in proven:
            gone += " (only this machine remembers it: if you removed it on purpose, answer no and run `sfblob status --accept-revert`)"
        p.line(f"  lost: layer {layer[:12]} {gone}. Look in the library's history and trash first: recorded as lost, the store works again, files and deletions "
               "only that layer held stay out of it, and nothing is freed until it is back")
    if damaged - {parent for x in st.valid_layers() for parent in x.obj["parents"]}:
        p.line("  no later put is known to be built on a damaged layer: if it was a recent put, put those files again")
    require_write(doc["_store"])                                        # before a dry run too: it must not predict a success the real run refuses
    if dry_run:
        p.line(f"  would delete {_n(len(ours), 'unreadable file')} by name and record {_n(len(lost), 'layer')} as lost")
        return 0
    _gate_or_refuse(writer)
    deletion = f"delete {_n(len(ours), 'unreadable file')} by name" if ours else ""
    record = f"record {_n(len(lost), 'layer')} as lost" if lost else ""
    _ask(m, f"{' and '.join(x for x in (record, deletion) if x)}?", yes)
    recorded: "list[str]" = []
    try:
        for layer in lost:          # before the file goes: a run stopped between the two leaves the record, not a loss nobody remembers
            st = writer.read_store()
            writer.write_record("setting", {"v": 1, "kind": "setting", "nonce": writer.token(), "seq": st.next_seq(), "name": "lost", "value": layer, "machine": m.label, "needs": ["lost-layer"]})
            recorded.append(layer)
    finally:          # said when a later one was refused too
        if recorded:
            doc["recorded"] = recorded
            p.line(f"  recorded {_n(len(recorded), 'layer')} as lost")
        if len(recorded) < len(lost):
            p.note(f"Note: whether layer {lost[len(recorded)][:12]} was recorded is not known: run `sfblob status --repair` again, which goes on from what is there")
    if owed:
        doc["_store"].owe_names()          # before the file goes: nobody could tell afterwards what it held (W729)
    return _delete_unreadable(p, writer, ours)


def _delete_unreadable(p: Printer, writer: OverlayWriter, ours: "list[dict[str, Any]]") -> int:
    """Delete them one by one, by exact name; how many went."""
    st = writer.read_store()
    done_with = st.given_up() | st.replaced_layers()          # no layer file goes before what it named is recorded as lost, or was replaced
    deleted = 0
    for x in ours:
        why = _still_unreadable(writer, x)                              # read again, past every cache: a delete is not decided by one transfer
        if why:
            p.line(f"  left alone: {x['path']} ({why})")
            continue
        parsed = fmt.parse_path(x["path"])
        if parsed is not None and parsed[0] == "layer" and parsed[2] not in done_with:
            p.line(f"  left alone: {x['path']} (not recorded as lost: run `sfblob status --repair` again)")
            continue
        try:
            still = _delete_by_name(writer, x["path"])
        except SeafileAPIError as exc:
            p.line(f"  not known to be deleted: {x['path']} ({exc})")
            continue
        if still:
            p.line(f"  not deleted: {x['path']} (the server answered, and the file is still there)")
            continue
        p.line(f"  deleted {x['path']}")
        deleted += 1
    return deleted


def _losses(p: Printer, writer: OverlayWriter, st: Any, ours: "list[dict[str, Any]]", left: "list[dict[str, Any]]") -> "tuple[set[str], list[str], set[str]]":
    """What the repair would record as lost, which of it is proved (not only remembered) and which has its damaged file here, with a line for every file that is left alone."""
    there = {x.id for x in st.layers}          # read from their own name: nothing to rename a copy to
    copies = {x["path"]: found[0] for x in left if x["path"].startswith("layers/") for found in [ov.AN_ID.findall(x["path"])] if found and found[0] not in there}          # renamed or conflicted
    for x in left:
        if x["path"] in copies:
            p.note(f"Note: {x['path']} looks like a copy of layer {copies[x['path']][:12]}: do not delete it, rename it back in the library's web interface")
        elif x["path"].startswith(("pending/", "deletes/", "settings/")) and ov.AN_ID.search(x["path"]):          # renamed or conflicted too: what it says counts for nothing under this name (W740)
            p.note(f"Note: {x['path']} looks like a renamed record of this store: do not delete it, rename it back in the library's web interface (delete it only when the same record is also "
                   "there under its own name and can be read)")
        else:
            p.note(f"Note: {x['path']} is not a name this version knows: left alone, and nothing is freed while it is there. A newer version may have made it: upgrade git-remote-seafile here and look again. "
                   "Only if no newer version uses this store, delete it in the library's web interface")
    looked = {x["path"]: _still_unreadable(writer, x) for x in ours}          # read again first: a file that reads after all proves no loss, in a dry run too
    reads = {parsed[2] for parsed in (fmt.parse_path(x) for x, w in looked.items() if w not in ("", "it is gone")) if parsed is not None}
    proven, lost, damaged = _gone_for_good(st, [x for x in ours if looked[x["path"]] in ("", "it is gone")])
    lost = [x for x in lost if x not in reads and (x in damaged or x not in copies.values())]          # a damaged one is recorded even so: its file goes
    return proven, lost, damaged & set(lost)


def _gone_for_good(st: Any, unreadable: "list[dict[str, Any]]") -> "tuple[set[str], list[str], set[str]]":
    """The layers the repair offers to record as lost.  Every one whose damaged file is here, built on or not: the repair deletes that file, and without a record
    a later ``free`` deletes what it named (W313).  A missing one that a counted layer is built on.  One that only this machine remembers is left to
    ``--accept-revert`` (a library put back on purpose looks the same), unless the store has a loss of the first two kinds: then it goes with it, or a chain of lost
    layers could never be recorded."""
    built_on = {parent for x in st.valid_layers() for parent in x.obj["parents"]}
    damaged = {parsed[2] for parsed in (fmt.parse_path(x["path"]) for x in unreadable) if parsed is not None and parsed[0] == "layer"}
    damaged -= {x.id for x in st.valid_layers()} | st.given_up() | st.replaced_layers()          # a replaced layer counts for nothing
    missing = st.missing_layers()
    proven = (missing & built_on) | damaged
    return proven, sorted(missing | proven if proven or st.lost_layers() else proven), damaged


def _only_late(st: Any, pick: "list[Any]") -> "list[str]":
    """What no counted layer names and these late ones do: the files a dismissal gives up, so the person agrees to names and sizes, not to a number (round 4, F10)."""
    picked = {layer.id for layer in pick}
    kept = {h for h, kind, key, date in st.entry_dates() if date == math.inf and not (kind == "late" and key in picked)}          # a name a delete hid keeps nothing (W352)
    lost = {path: ent[1] for layer in pick for path, ent in ov.entries_of(layer).items() if ent[0] not in kept}
    if not lost:
        return ["  no file is only in these layers"]
    shown = [f"    {path}  {_size(size)}" for path, size in sorted(lost.items())[:20]]
    more = [f"    ... and {len(lost) - 20} more"] if len(lost) > 20 else []
    return [f"  {_n(len(lost), 'file')} ({_size(sum(lost.values()))}) only these layers hold, which would be freed:", *shown, *more]


def _dismiss_late(m: Machine, p: Printer, doc: "dict[str, Any]", yes: bool, dry_run: bool) -> int:
    """``status --repair`` also dismisses late layers: one empty layer that names the late layers in ``supersedes`` (a record kind that exists already, so nothing in the format changes).  Only when most layers
    are on time: a store that was copied or synced has nearly every layer late, and that is what the guard is for."""
    writer: OverlayWriter = doc["_writer"]
    store = doc["_store"]
    st = writer.read_store()
    unreplaced = [x for x in st.late_layers() if x.id not in st.replaced_layers()]
    if not unreplaced:
        return 0
    built_on = {parent for x in st.layers for parent in x.obj["parents"]}
    pick = [x for x in unreplaced if x.id not in built_on]
    valid = len(st.valid_layers())
    if valid == 0 or 2 * len(unreplaced) > valid + len(unreplaced):
        raise Refusal("late-layers", f"{len(unreplaced)} of {valid + len(unreplaced)} layers are listed after their own date: that is a store that was copied or synced, not puts that were killed",
                      "restore the store from the library's history, or ask for help: nothing was changed")
    if not pick:          # every late layer has one built on it: an empty layer would dismiss nothing
        return 0
    require_write(store)
    for line in _only_late(st, pick):
        p.line(line)
    after = "nothing is freed while a layer recorded as lost is not back" if st.lost_layers() else "what only they name is freed by the next `sfblob free`, unless a layer is recorded as lost (the library's history is then the way back)"
    p.line(f"  {_n(len(pick), 'late layer')} would stop being counted; {after}")
    if dry_run:
        return 0
    _gate_or_refuse(writer)
    _ask(m, f"write one empty layer that dismisses {_n(len(pick), 'late layer')}?", yes)
    result = writer.put([], supersede=tuple(x.id for x in pick))
    if result.outcome != "stored":
        raise Refusal("late-layers", result.why or "the layer was not stored", "run it again")
    p.line(f"  dismissed {_n(len(pick), 'late layer')} with layer {result.layer.id[:12] if result.layer else ''}")
    return len(pick)


def _still_unreadable(writer: OverlayWriter, found: "dict[str, Any]") -> str:
    """Why a file reported unreadable is **not** to be deleted, or ``""``: a second download of the whole listed size that still does not decode."""
    ans = probe_file(writer.client, writer.repo, writer._folder(found["path"]), max_bytes=fmt.MAX_COMPRESSED)
    if isinstance(ans, Unknown):
        raise ans.error or SeafileAPIError(ans.reason)
    if isinstance(ans, Absent):
        return "it is gone"
    assert isinstance(ans, Present)
    data = ans.value
    if len(data) != found["size"]:
        return f"it downloads as {len(data)} bytes where {found['size']} are listed"
    try:
        fmt.decode(found["path"], data)
    except fmt.TooNew:
        return "a later version wrote it"
    except fmt.FormatError:
        return "" if _is_garbage(data) else "it is a well-formed record this version does not understand (a later version may have written it)"
    return "it reads now"


def _is_garbage(data: bytes) -> bool:
    """Whether *data*, which does not decode and is not ``TooNew``, is damage: not a whole gzip member or JSON, no object with a ``kind``, or a record that says it is of **this** format
    (``v`` 1) and is not valid in it, which no writer of any version makes (a later meaning sets ``v`` or ``needs``: the design's rules for a later version).  Anything else parses, names a
    kind and may be a later version's, so it is never deleted (round 3, F3; round 4, F8: one planted record stopped ``free`` for good)."""
    try:
        raw = gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data
        body = json.loads(raw)
    except (OSError, EOFError, ValueError, zlib.error):
        return True
    return not (isinstance(body, dict) and isinstance(body.get("kind"), str)) or (type(body.get("v")) is int and body["v"] == fmt.V)


def _paths(m: Machine, p: Printer) -> "dict[str, str]":
    """Say where this machine keeps what it needs (``git_remote_seafile/appdirs.py``)."""
    where = {"config": str(m.config_dir), "cache": str(m.cache_dir) if m.cache_dir else "", "objects": str(m.objects_dir or cache_mod.default_dir())}
    p.line(f"settings: {where['config']}")
    p.line(f"cache, can be deleted: {', '.join(dict.fromkeys(x for x in (where['cache'], where['objects']) if x))}")
    return where


def _address_011(m: Machine) -> "str | None":
    """The store address 0.11's commands would use here (its variable, else its git config), so that a machine coming from 0.11 is not told it has nothing."""
    given = m.env.get("SFBLOB_STORE") or ""
    if not given.startswith("seafile://") and m.git_config is not None:
        given = m.git_config("seafile.blob.store") or ""
    return given if given.startswith("seafile://") else None


def cmd_status(m: Machine, p: Printer, args: argparse.Namespace) -> int:
    stores = load_config(m)["stores"]
    if args.store and args.store not in stores:
        raise Refusal("unknown-store", f"no store named {args.store!r} on this machine", "use one of: " + ", ".join(sorted(stores)) if stores else "sfblob init seafile://LIBRARY/FOLDER")
    chosen = [args.store] if args.store else sorted(stores)
    if not chosen:
        p.line("no store is set up on this machine")
        old = _address_011(m)
        if old:
            p.line(f"0.11's commands use {old}: set the new ones up with that address, then `sfblob upgrade` names what it holds")
        p.line("next: sfblob init seafile://LIBRARY/FOLDER" if not old else "next: `sfblob init` with that address")
        p.result({"stores": [], "roots": m.roots.load(), "paths": _paths(m, p)})
        return 0
    problem = False
    lost: "list[str]" = []                       # stores this run could not reach
    docs = []
    if args.accept_revert and len(chosen) > 1:          # one library was put back; another store's loss must still be noticed (W389)
        raise Refusal("usage", "--accept-revert forgets what this machine has seen, one store at a time: name it", f"sfblob status --accept-revert --store {chosen[0]}")
    for name in chosen:
        entry = stores[name]
        try:
            doc = _store_status(m, name, entry)
        except (Refusal, StoreError, SeafileAPIError) as exc:
            problem = True
            if lost_connection(exc):
                lost.append(name)
            p.line(f"store {name} ({entry['address']}): could not be read: {exc}")
            docs.append({"store": name, "error": str(exc)})
            continue
        p.line(f"store {name} ({doc['address']})")
        p.line(f"  {_n(doc['files'], 'file')}, {_size(doc['bytes'])} in {_n(doc['layers'], 'layer')}" + (f"; largest: {', '.join(f'{k} {_size(v)}' for k, v in doc['largest'])}" if doc["largest"] else ""))
        now_ts = overlay_ops.server_now(doc["_store"], doc["_st"])
        for r in doc["deleted"]:
            stuck = bool(doc["_st"].lost_layers())          # then no line below may promise freeing
            space = "; nothing is freed while a layer is lost" if stuck else f"; quota back after {overlay_ops.iso(r['space_back'])} at the earliest" if r["space_back"] else ""
            if r["undo_until"] < now_ts:
                p.line(f"  deleted: {r['target']} (the undo window ended {overlay_ops.iso(r['undo_until'])}{space})")
            else:
                p.line(f"  deleted: {r['target']} (undo until {overlay_ops.iso(r['undo_until'])}{space}): {r['cmd']}")
        if doc["quota"] is not None:
            p.line(f"  quota: {_size(doc['quota'][0])} of {_size(doc['quota'][1])} used")
        if doc["reverted"] is not None:
            p.note(f"Note: the library was restored to an older state on {overlay_ops.iso(doc['reverted'])}: nothing can be freed for a week after that")
        last = overlay_ops.iso(doc["last_run"]) if doc["last_run"] else "unknown (the freeing runs cannot be listed)" if doc["runs_unread"] else "never"
        p.line(f"  space last freed: {last}; wait {_show_wait(doc['wait'])}; the library keeps history for "
               + ("all time" if doc["history_days"] == -1 else ("an unknown time" if doc["history_days"] is None else f"{doc['history_days']} days")))
        if doc["history_note"]:
            p.note(f"Note: {doc['history_note']}")
        if doc["due"]["objects"]:
            how = ": `sfblob free` frees them" if doc["history_ok"] else ""
            allowed, why_not = doc["_st"].verdict(None, layers_seen=doc["_st"].layers_seen)
            if allowed != "free":          # not said to be freeable while ``free`` refuses
                how = f": not now, {why_not}"
            if pins_mod.read_all(doc["_store"]):                  # the same meaning of "has pins" as the housekeeper's: an empty pin folder is none
                how = ": they stay while the store has 0.11 pins (remove them once no 0.11 machine uses this store: the guide, section 7)"
            p.line(f"  due to free now: {_n(doc['due']['objects'], 'object')} ({_size(doc['due']['bytes'])}){how}")
        hidden = doc["late_kept"]
        if hidden:
            p.note(f"Note: {_n(hidden, 'record')} of this store {'is' if hidden == 1 else 'are'} listed after {'its' if hidden == 1 else 'their'} own date (was the store copied or synced?): "
                   "what they name is not shown, and is kept: `free` never removes it")
        stuck = bool(doc["_st"].lost_layers())
        if doc["dead_runs"] and not stuck:
            p.line(f"  {_n(doc['dead_runs'], 'freeing run')} ended without finishing; the next `sfblob free` takes over what is left")
        if doc["pending_expired"] and not stuck:
            p.line(f"  {_n(doc['pending_expired'], 'put')} that never finished (`sfblob free` removes their bytes once a week has passed)")
        if doc["staging"]["folders"] and not stuck:
            p.line(f"  {_n(doc['staging']['folders'], 'staging folder')} ({_size(doc['staging']['bytes'])}) of a put that is running or did not finish: `sfblob free` removes one once its put is gone")
        if doc["too_new"]:
            p.note("Warning: this store was written by a newer version: this one only reads it")
        bad = [x for x in doc["invalid"]]
        wrong = bool(bad)                       # what is wrong with **this** store: another store's repair never clears it
        if bad:
            for x in bad[:5]:
                p.line(f"  unreadable file: {x['path']} ({_size(x['size'])}, listed {overlay_ops.iso(x['listed'])})")
            p.line("  next: sfblob status --repair   (records a damaged layer as lost and deletes the unreadable files that are ours, by name, after a yes)")
        if args.accept_revert:
            cache = doc["_writer"].cache
            if cache is None:
                p.line("  this machine keeps no memory of the layers it has seen: there is nothing to forget")
            elif args.dry_run:
                p.line("  would forget the layers this machine has seen; nothing is changed")        # round 27 (Gemini C5)
            else:
                _ask(m, f"forget the layers this machine has seen of store {name}? (use it only when the library was reverted on purpose)", bool(args.yes))
                try:
                    cache.forget_layers()
                except CacheUnusable as exc:
                    raise Refusal("cache", str(exc)) from None
                p.line("  this machine forgot the layers it has seen: the next put takes the library as it is")
        if args.subset and not (args.verify or args.deep):
            raise Refusal("usage", "--subset goes with --verify or --deep", "sfblob status --verify --subset 3/30")
        if args.verify or args.deep:
            problems = _verify(m, p, doc, bool(args.deep), _subset_of(args.subset), bool(args.dry_run))
            if doc["too_new"]:          # "verified N objects", exit 0, while ``get`` exits 4: what the newer records name was not looked at (scan G3)
                problems.append("records written by a newer version were not checked: upgrade git-remote-seafile to verify this store")
            for pr in problems:
                p.line(f"  PROBLEM: {pr}")
            wrong = wrong or bool(problems)
            doc["problems"] = problems
            doc["checked"] = "bytes" if args.deep else "names-and-sizes"
        if args.repair:
            doc["repaired"] = _repair(m, p, doc, bool(args.yes), bool(args.dry_run))          # first: a lost layer is recorded before anything is written on top of the store
            doc["dismissed"] = _dismiss_late(m, p, doc, bool(args.yes), bool(args.dry_run))          # and puts that were killed after they landed too late
            if doc["repaired"] and doc["repaired"] >= len(bad) and not doc.get("problems"):
                wrong = False                                                   # everything that was wrong was unreadable files, and they are gone: the run's exit says so
        # Forgetting the cache on purpose cannot restore a missing parent.
        history = doc["_st"]
        if args.accept_revert and not args.dry_run:
            history.layers_seen = frozenset()
        missing = history.missing_layers() - set(doc.get("recorded", ()))
        given_up = history.lost_layers() | set(doc.get("recorded", ()))
        if given_up:
            doc["lost_layers"] = len(given_up)
            p.note(f"Note: {_n(len(given_up), 'layer')} of this store recorded as lost and not back: files only it held are not shown, and nothing is freed")
        if missing:
            doc["missing_layers"] = len(missing)
            p.line(f"  PROBLEM: {len(missing)} previously seen or referenced layer(s) missing: {', '.join(x[:12] for x in sorted(missing)[:5])} (the end of a file name under layers/). Preserve local copies and look in the library's trash and history. For one that is gone for good: sfblob status --repair. If that offers nothing, or the library was put back on purpose: sfblob status --accept-revert")
            # An explicit acknowledgement can succeed even though it
            # cannot recreate a parent. Subsequent reads still report it.
            if not args.accept_revert or args.verify or args.deep:
                wrong = True
        problem = problem or wrong
        docs.append({k: v for k, v in doc.items() if not k.startswith("_")})
    roots = m.roots.load()
    if roots:
        p.line("roots on this machine: " + ", ".join(f"+{k} -> {v}" for k, v in sorted(roots.items())))
    p.result({"stores": docs, "roots": roots, "paths": _paths(m, p)})
    return EXIT_TRANSPORT if lost else EXIT_REFUSED if problem else 0
