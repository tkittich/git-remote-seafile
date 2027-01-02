"""``delete`` and ``undo``."""

from __future__ import annotations

import argparse
from typing import Any, TYPE_CHECKING


from . import overlay_hk as hk_mod, overlay_ops
from . import overlay as ov
from .overlay_session import (CONFIG_FILE, EXIT_REFUSED, Access, Refusal, Session, _n, library_access, load_config, open_address, open_session, read_warning,  # noqa: F401
                              require_write, session_of)
from .cli_common import (EXIT_PARTIAL, Machine, Printer, _ask, _candidates, _show_wait, _size, _what, undo_command)
from .cli_put import (_is_place)
from .cli_read import _resolve, paths_under, require_not_another_file

if TYPE_CHECKING:
    from .overlay_put import OverlayWriter


def _delete_paths(m: Machine, entry: dict[str, Any], view: dict[str, Any], folders: dict[str, int], requested: list[str]) -> list[str]:
    """Resolve every path before changing the store. Only files are eligible."""
    known: "dict[str, Any]" = {**dict.fromkeys(folders), **view}
    paths: "list[str]" = []
    for typed in requested:
        tgt = _resolve(m, entry, known, typed)
        require_not_another_file(m, tgt)
        if tgt.name == "" or _is_place(tgt.name):
            raise Refusal("whole-place", f"{typed} is the top of a place: name what to delete", "sfblob ls   (lists what is stored)")
        if not paths_under(view, tgt.name):
            raise Refusal("empty-folder", f"{typed} has no files to delete. Folder metadata stays in the store")
        paths.append(tgt.name)
    return paths


def _under(view: "dict[str, Any]", paths: "list[str]") -> "dict[str, Any]":
    return {x: v for x, v in view.items() if any(x == t or x.startswith(t + "/") for t in paths)}


def _ask_to_delete(
    m: Machine,
    writer: OverlayWriter,
    view: "dict[str, Any]",
    paths: "list[str]",
    layers: "list[str]",
    wait: int,
    affected: "set[str]",
    question: str,
    yes: bool,
) -> None:
    """Ask, then look again: the delete hides what is there when it is written, not what was asked about."""
    _ask(m, question, yes)
    if not yes:
        now_st = writer.read_store()
        now_wait = overlay_ops.store_wait(now_st)
        now_view = now_st.reading()[0]
        now_affected = overlay_ops.affected_objects(now_st, paths, layers, now_wait)
        if now_wait < wait or (paths and _under(now_view, paths) != _under(view, paths)) or (now_affected - affected):
            raise Refusal("changed", "what you named changed while the question was open, so nothing was deleted", "run the same command again")


def _say_deleted(p: Printer, d: "overlay_ops.Deleted") -> None:
    """One result of ``delete``, said: "deleted" only of what was proved to be hidden, and to hide nothing it was not asked to."""
    what = f"layer {d.target[:12]}" if d.layer else d.target
    cmd = f"sfblob undo --at {d.target[:12]}" if d.layer else undo_command(d.target)
    if not (d.hidden or d.tied) and d.part and d.still:
        why = "undid part of the delete" if d.undone else "changed what still shows"
        p.line(f"deleted in part: {_n(d.part, 'file')} of {what} {'is' if d.part == 1 else 'are'} hidden, and {_n(len(d.still), 'file')} still {'shows' if len(d.still) == 1 else 'show'} "
               f"(first: {d.still[0]}), because another machine, or another window, {why} while this command ran. Delete again if you meant that too; to keep the rest, undo until "
               f"{overlay_ops.iso(d.undo_until)}: {cmd}")
    elif d.undone:
        p.line(f"NOT deleted: the delete of {what} was undone while this command ran (another machine, or another window), and the undo is left as it is: run `sfblob ls`, and delete again if you meant it")
    elif d.tied:
        p.line(f"NOT confirmed: {what} may still be in the view (a layer listed in the same second as the delete shows it, and that cannot be told from another machine's put a moment later): run `sfblob ls` and delete again if it is there")
    elif d.hidden and not d.proved:                       # success is said only of what was proved
        p.line(f"NOT confirmed: the delete of {what} is written, and the store could not be read back to prove it is hidden: run `sfblob ls`; undo until {overlay_ops.iso(d.undo_until)}: {cmd}")
    elif d.hidden:
        p.line(f"deleted {what}; undo until {overlay_ops.iso(d.undo_until)}: {cmd}")
    else:
        p.line(f"NOT deleted: another machine changed {what} while this command ran, and what it stored was left as it is: run `sfblob ls`, and delete again if you meant what it still shows")
    if d.also:
        p.line(f"it also hides {_n(len(d.also), 'file')} that another machine stored or brought back while this command ran (first: {d.also[0]}): if you did not mean that, undo until "
               f"{overlay_ops.iso(d.undo_until)}: {undo_command(d.also[0])}")


def cmd_delete(m: Machine, p: Printer, args: argparse.Namespace) -> int:
    sess = open_session(m, args.store)
    name, entry, store = sess.name, sess.entry, sess.store
    require_write(store)
    writer = sess.writer
    st = writer.read_store()
    view, folders = st.reading()
    layers: "list[str]" = []
    if args.at and args.paths:
        raise Refusal("usage", "--at takes a layer id and no path", "sfblob delete --at ID")
    paths = _delete_paths(m, entry, view, folders, args.paths)
    if args.at:
        try:
            layers.append(overlay_ops.resolve_layer(st, args.at))
        except overlay_ops.OpsRefusal as exc:
            raise Refusal(exc.code, exc.reason, exc.hint) from None
    if not paths and not layers:
        raise Refusal("usage", "delete needs a path, or --at ID", "sfblob delete PATH")
    wait = overlay_ops.store_wait(st)
    affected = overlay_ops.affected_objects(st, paths, layers, wait)
    freed = overlay_ops.freed_by(st, paths, layers, wait)
    count = sum(1 for x in view if any(x == t or x.startswith(t + "/") for t in paths)) + sum(len(ov.files_of(x)) for x in st.valid_layers() if x.id in layers)
    what_all = ", ".join([*paths, *[f"layer {i[:12]}" for i in layers]])
    stuck = bool(st.lost_layers())          # nothing is freed while a layer recorded as lost is away, so no line promises it
    fate = "stay: nothing is freed while a layer recorded as lost is not back" if stuck else f"may be freed after {_show_wait(wait)}"
    plan = f"delete {what_all}: {_n(count, 'file')}; the bytes only they hold ({_size(freed)}) {fate}"
    if args.yes or args.dry_run or m.confirm is None:
        p.line(f"store {name}: {plan}")                                  # with a question the plan is the question: printed once
    if args.dry_run:
        p.result({"store": name, "paths": paths, "layers": layers, "dry_run": True, "freed_bytes": freed})
        return 0
    _ask_to_delete(m, writer, view, paths, layers, wait, affected, f"store {name}: {plan}?", bool(args.yes))
    try:
        done = overlay_ops.delete(writer, paths=paths, layers=layers, machine=m.label, wait=None, min_wait=wait, shown=view)
    except overlay_ops.OpsRefusal as exc:
        raise Refusal(exc.code, exc.reason, exc.hint) from None
    out_docs = []
    for d in done:
        _say_deleted(p, d)
        out_docs.append({"target": d.target, "layer": d.layer, "record": d.record.id, "undo_until": int(d.undo_until), "free_after": int(d.free_after), "hidden": d.hidden, "proved": d.proved, "tied": d.tied, "undone": d.undone, "still_shown": d.still, "also_hidden": d.also})
    actual_wait = done[0].wait if done else wait
    can_free, why_not = hk_mod.history_allows(store.client.get_history_limit(store.repo_id), actual_wait)
    if stuck:
        p.line("nothing is freed while a layer recorded as lost is not back. This delete also covers files under these names that only a lost layer holds: once it is back, "
               "`sfblob free` may free them without asking again")
    elif not can_free:
        p.line(f"the bytes cannot be freed from this account yet: {why_not}")           # never a date for a promise nothing keeps
    else:
        p.line(f"nothing is freed by itself: `sfblob free` frees the space, from {overlay_ops.iso(min(d.free_after for d in done) + ov.DRIFT)} at the earliest")
    p.result({"store": name, "deleted": out_docs})
    return 0 if all(d.hidden and d.proved and not d.tied and not d.also for d in done) else 1


def _say_still(p: Printer, r: Any) -> None:
    if r.still:
        p.note(f"Note: {_n(len(r.still), 'delete')} made under it earlier still stands (first: {r.still[0]}): `{undo_command(r.still[0])}` brings that back")


def _say_undone(p: Printer, r: Any, returned: "set[str]") -> int:
    """One result of ``undo``, said; 1 when it did not all come back."""
    if r.hollow:
        p.note(f"Warning: {r.target} is listed again, but the stored contents of {_n(len(r.hollow), 'file')} are gone (first: {r.hollow[0]}): restore them from the library's trash or history "
               "(`sfblob status --verify` lists them)")
        if r.back:
            p.line(f"back: {r.target} ({_n(len(r.back), 'file')})")
        _say_still(p, r)
        return 1
    elif r.late and r.target in returned:
        p.note(f"Note: an older delete of {r.target} was past its undo window; what is stored now is back")
    elif r.late or not r.back:
        p.note(f"Skipped: {r.note or 'nothing came back for ' + r.target}")
        return 1
    else:
        p.line(f"back: {r.target} ({_n(len(r.back), 'file')})")
        _say_still(p, r)
    return 0


def _undo_exactly(name: str, records: "list[tuple[Any, Any]]") -> str:
    """The command that brings back *name* and nothing else, in any folder if it was deleted by that name."""
    own = [rec.id for rec, _paths in records if rec.obj["path"] == name]
    return f"sfblob undo --at {own[-1][:12]}   (for {name})" if own else f"{undo_command(name)}   (for {name}, run in your home folder)"


def cmd_undo(m: Machine, p: Printer, args: argparse.Namespace) -> int:
    sess = open_session(m, args.store)
    name, entry, store = sess.name, sess.entry, sess.store
    require_write(store)
    writer = sess.writer
    st = writer.read_store()
    live = overlay_ops.restorable(st, overlay_ops.server_now(store, st))
    targets: "list[tuple[Any, Any]]" = []
    if args.at:
        hits: "list[tuple[Any, Any]]" = []
        if overlay_ops.ID_PREFIX.fullmatch(args.at):
            try:
                hits = overlay_ops.targets_for(st, record_id=args.at)
            except overlay_ops.OpsRefusal as exc:
                raise Refusal(exc.code, exc.reason, exc.hint) from None
            if not hits:
                try:
                    hits = overlay_ops.targets_for(st, layer=overlay_ops.resolve_layer(st, args.at))
                except overlay_ops.OpsRefusal:
                    hits = []
        if not hits:
            raise Refusal("nothing", f"no delete of record or layer {args.at} can be undone (a file deleted by its path is undone by its path)", "sfblob ls --deleted")
        targets = hits
    elif not args.paths:
        if not live:
            raise Refusal("nothing", "there is nothing to undo", "sfblob ls --deleted")
        latest = live[-1]
        targets = overlay_ops.targets_for(st, name=latest.obj["path"]) if latest.obj["path"] is not None else [(latest, "all")]
        more = f"; {len(live) - 1} more are listed by `sfblob ls --deleted`" if len(live) > 1 else ""
        p.note(f"Note: undoing the latest delete ({_what(latest)}){more}")
    else:
        for typed in args.paths:
            found: "list[tuple[Any, Any]]" = []
            cands = _candidates(m, entry, typed, lambda cand: any(overlay_ops.brings_back(st, target) for target in overlay_ops.targets_for(st, name=cand)))
            read = [(cand, records) for cand in cands if (records := overlay_ops.targets_for(st, name=cand))]
            hits = [(cand, held) for cand, records in read if (held := [target for target in records if overlay_ops.brings_back(st, target)])]
            if len(hits) > 1:          # `delete` prints the stored name, and in this folder that is another file's as well
                raise Refusal("ambiguous-name", f"{typed} may mean {' or '.join(cand for cand, _ in hits)}: both were deleted", "   or   ".join(_undo_exactly(*hit) for hit in hits))
            if hits or read:
                found = (hits or read)[0][1]
            if not found:
                under = [x for cand in cands for x in overlay_ops.below(st, cand)]
                if under:
                    raise Refusal("nothing", f"nothing was deleted at {typed} itself; deleted below it: {', '.join(under[:5])}", undo_command(under[0]))
                raise Refusal("nothing", f"no delete can be undone for {typed}", "sfblob ls --deleted")
            targets.extend(found)
    if args.dry_run:
        for rec, _paths in targets:
            p.line(f"would undo the delete of {_what(rec)} (until {overlay_ops.iso(rec.mtime + rec.obj['wait'] - ov.DRIFT)})")
        p.result({"store": name, "dry_run": True, "records": [r.id for r, _ in targets]})
        return 0
    try:
        results = overlay_ops.undo(writer, targets, machine=m.label)
    except overlay_ops.OpsRefusal as exc:
        raise Refusal(exc.code, exc.reason, exc.hint) from None
    finally:          # said when a later record was refused too
        for said in writer.notes:
            p.note(said)
    bad = 0
    docs = []
    returned = {r.target for r in results if not r.late and r.back}      # a path that came back through one record is not failed by an older record past its deadline
    for r in results:
        bad += _say_undone(p, r, returned)
        docs.append({"target": r.target, "record": r.record_id, "back": r.back, "hollow": r.hollow, "late": r.late})
    p.result({"store": name, "undone": docs})
    if bad and bad == len(results):
        return EXIT_REFUSED
    return EXIT_PARTIAL if bad else 0
