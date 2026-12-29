"""``init``, ``migrate``, ``root``, ``config`` and ``free``."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any, Callable

from ..client import SeafileAPIError
from . import freshness, names, overlay, overlay_hk as hk_mod, overlay_ops, overlay_put, refs, settings as settings_mod
from . import record as record_mod
from .names import NamesError
from .overlay_session import (CONFIG_FILE, EXIT_REFUSED, Access, Refusal, Session, _n, library_access, load_config, open_address, open_session, read_warning,  # noqa: F401
                              require_write, session_of)
from .store import Store, StoreError
from .cli_common import (EXIT_USAGE, Machine, Printer, STORE_SETTINGS, _quote, _save, _setting_now, _show_wait, _size, _store_made_by_011, parse_duration)


def _place(address: str) -> "tuple[str, str, str]":
    """Where an address points, as ``(server, library, folder)``: one store however it was typed (a trailing slash, ``SEAFILE://``).  One that does not parse is itself."""
    from ..url import parse_seafile_url
    try:
        u = parse_seafile_url(address)
    except ValueError:
        return "", address, ""
    return u.server_url or "", u.library_name, u.repo_path.strip("/")


def _forget(m: Machine, p: Printer, args: argparse.Namespace) -> int:
    """``init --remove``: this machine's record of a store goes, and nothing else.  The store is never opened: a mistyped or unreachable address must still be forgettable."""
    data = load_config(m)
    stores = data["stores"]
    given, name = args.address, args.store
    if given is None and name is None:
        raise Refusal("usage", "which store is to be forgotten?", "name it: sfblob init --remove --store NAME" + (f"   (one of: {', '.join(sorted(stores))})" if stores else ""), EXIT_USAGE)
    found = [n for n, e in stores.items() if given is not None and (n == given or _place(e["address"]) == _place(given))]
    if name is None:
        if len(found) > 1:
            raise Refusal("which-store", f"{given} is set up here more than once", " or ".join(f"sfblob init --remove --store {n}" for n in sorted(found)))
        name = found[0] if found else given
    elif given is not None and name not in found:
        raise Refusal("usage", f"{given} and --store {name} are not the same store: give one of them", "sfblob init --remove --store NAME", EXIT_USAGE)
    if name not in stores:
        raise Refusal("unknown-store", f"this machine has no store {name!r}", "sfblob status   (lists the stores)")
    address = stores[name]["address"]
    if args.dry_run:
        p.line(f"would forget store {name} ({address}) on this machine; nothing is changed")
        p.result({"store": name, "removed": False, "dry_run": True})
        return 0
    del stores[name]
    _save(m, data)
    p.line(f"store {name} ({address}) is forgotten on this machine; nothing in the library was changed")
    p.line(f"to set it up again: sfblob init {_quote(address)} --store {name}")
    p.result({"store": name, "address": address, "removed": True})
    return 0


def _say_made_or_found(p: Printer, name: str, address: str, made: bool, stores: "dict[str, Any]") -> None:
    """A mistyped folder reads as an empty one, so what was made and what was found are never said in the same words (walk-through 2026-12-25, find 7)."""
    if not made:
        p.line(f"store {name}: found the store that is already there ({address})")
        return
    p.line(f"store {name}: a new, empty store was made at {address} (the folder held none)")
    p.line(f"expected a store that exists already? Then the address is wrong: `sfblob init --remove --store {name}` forgets this one here "
           "(the new folder stays in the library until you delete it there)")
    for other, e in sorted(stores.items()):
        if other != name and _place(e["address"])[:2] == _place(address)[:2]:
            p.note(f"Note: this machine already has store {other} in this library ({e['address']}): check that {address} is the folder you meant")


def cmd_init(m: Machine, p: Printer, args: argparse.Namespace) -> int:
    if args.remove:
        return _forget(m, p, args)
    if not args.address:
        libs = m.libraries() if m.libraries is not None else None
        if libs:
            p.line("libraries this login can see:")
            for lib in libs:
                p.line(f"  {lib}")
            p.line("next: sfblob init seafile://LIBRARY/FOLDER")
            p.result({"libraries": libs})
            return 0
        raise Refusal("no-address", "init needs the store's address", "sfblob init seafile://LIBRARY/FOLDER")
    from ..url import parse_seafile_url
    try:
        parsed = parse_seafile_url(args.address)
    except ValueError as exc:
        raise Refusal("bad-address", f"not a seafile:// address: {exc}", "sfblob init seafile://LIBRARY/FOLDER") from None
    store = open_address(m, args.address)
    data = load_config(m)
    stores = data["stores"]
    for n, e in stores.items():
        if _place(e["address"]) == _place(args.address):
            if args.store and args.store != n:
                raise Refusal("already", f"{args.address} is already set up here as store {n}, not {args.store}", f"sfblob status --store {n}")
            p.line(f"store {n} is already set up here ({args.address})")
            p.result({"store": n, "created": False})
            return 0
    base = parsed.library_name
    name = args.store or (base if base not in stores else f"{base}-{parsed.repo_path.strip('/').replace('/', '-') or 'store'}")
    if name in stores:
        raise Refusal("name-taken", f"a store called {name!r} is already set up here ({stores[name]['address']})", "pick another name: sfblob init ADDRESS --store NAME")
    if args.dry_run:
        new = store.would_make()
        p.line(f"store {name}: would be set up here ({args.address}); it " + ("would make a new, empty store: the folder holds none" if new else "is already there") + "; nothing is written")
        p.result({"store": name, "created": False, "new": new, "dry_run": True})
        return 0
    store.made_here = False
    store.check_root(create=True)
    if store.made_here:
        store.lock()                                    # a new store: no 0.11 object can be in it
    entry: "dict[str, Any]" = {"address": args.address}
    stores[name] = entry
    _save(m, data)
    home = m.realpath(m.home)
    _say_made_or_found(p, name, args.address, store.made_here, stores)
    p.line(f"store {name}: files under {home} are named from there")
    acc = library_access(store)
    for note in acc.notes(store, args.address):
        p.note(f"Note: {note}")
    old = _store_made_by_011(store)
    if old:
        p.line(f"this is a 0.11 store ({old}): `sfblob upgrade` names what it holds under migrated/ (it changes and frees nothing)")
    p.line("next: sfblob put PATH   (stores files and folders)   or   sfblob ls")
    p.result({"store": name, "created": True, "new": store.made_here, "owner": acc.owner, "mine": acc.mine, "permission": acc.permission, "shared_with": acc.shared_with})
    return 0


# ---- migrate ------------------------------------------------------------------------------------------------------------------------------------------
def _pin_witness(writer: overlay_put.OverlayWriter, view: overlay.Store) -> overlay_put.Written:
    try:
        seq = view.next_seq()
    except ValueError as exc:
        raise StoreError(str(exc)) from None
    pending, _ = writer.write_pending(seq, [], overlay_put.DEFAULT_TTL)
    return pending


def _blobs_now(sess: Session, view: overlay.Store) -> "Callable[[str], list[dict[str, Any]]]":
    """Lists ``blobs/`` (``""``) and the folders in it, each through a root that shows a record written now.  The last naming pass takes the store's word for "everything is named", and a listing
    from before a 0.11 put left that file without a name, for ``free`` to delete (W695)."""
    writer, store = sess.writer, sess.store
    writer.witness(_pin_witness(writer, view))
    top: "list[tuple[freshness.Listing, freshness.Listing | None]]" = []          # the last root and its ``blobs/``: one more request for a new root, not for each folder

    def look(root: freshness.Listing, name: str) -> "list[dict[str, Any]]":
        if not top or top[0][0] is not root:
            top[:] = [(root, freshness.object_folder(store, root, ""))]
        at = freshness.object_folder(store, root, name, top[0][1]) if name else top[0][1]
        return [] if at is None else list(at.entries)

    return lambda name: writer.descend(lambda root: look(root, name))


def _pin_proof(sess: Session, view: overlay.Store, pin: str, files: dict[str, list[refs.Ref]], gone: set[str]) -> overlay.Store:
    """One root for every fact that allows these exact pin files to go.
    Matching child IDs alone also match a replica from before a delete.
    A normal empty pending record witnesses this read and expires normally.
    """
    from . import pins
    writer, store = sess.writer, sess.store
    pending = _pin_witness(writer, view)

    def check(root: freshness.Listing) -> overlay.Store:
        latest = overlay_ops.require_known_format(writer.read_proved(root), for_freeing=True)
        folder = freshness.pin_view(store, root, pin)
        current = pins.files_listed(store, pin, list(folder.entries))
        # Only the files we started with can be removed. A concurrently
        # added file stays, even if it has exactly the same references.
        if any(current.get(name) != wanted for name, wanted in files.items()):
            raise StoreError(f"the files of pin {pin} changed during upgrade. The pin is kept")
        if freshness.any_object_copy(store, root, gone):
            raise StoreError(f"an object of pin {pin} appeared during upgrade. The pin is kept")
        return latest

    return writer.descend(check, writer.witness(pending))


def _remove_pin_files(sess: Session, view: overlay.Store, pin: str, files: dict[str, list[refs.Ref]]) -> "tuple[set[str], overlay.Store]":
    from . import pins
    removed = pins.remove(sess.store, pin, only=set(files))
    # The root that authorized deletion predates the requests. A newer
    # witness distinguishes an empty listing from an old replica.
    pending = _pin_witness(sess.writer, view)

    def listed(root: freshness.Listing) -> "tuple[set[str], overlay.Store]":
        return freshness.remaining_pin_files(sess.store, root, pin), sess.writer.read_proved(root)          # what holds the objects now, through the root that shows the removal

    remaining, after = sess.writer.descend(listed, sess.writer.witness(pending))
    if not removed or files.keys() & remaining:
        raise StoreError(f"could not confirm removal of the original files of pin {pin}")
    return remaining, after


def _require_still_held(store: Store, pin: str, kept: set[str], after: overlay.Store) -> None:
    """The proof was made before the removal; a library put back or a delete between the two leaves neither pin nor name (Opus review 2026-12-26).  Asked again of what is there now."""
    gone = store.lacking({**dict.fromkeys(kept, None), **{v[0]: v[1] for v in after.view_entries().values() if v[0] in kept}})
    if gone:
        raise StoreError(f"the pin {pin} was removed, and {_n(len(gone), 'object')} it held now has no stored bytes (the library changed while this ran): take the store's folder back from the "
                         "library's history, then run `sfblob upgrade` again. Do not run `sfblob free` before that")
    unnamed = kept - {v[0] for v in after.view_entries().values()}
    if unnamed:
        raise StoreError(f"the pin {pin} was removed, and {_n(len(unnamed), 'object')} it held now has no name (deleted or taken back while this ran); the bytes are there: "
                         "run `sfblob upgrade --name-all` to name them again, before any `sfblob free`")


def _forget_pins(p: Printer, sess: Session) -> int:
    """Remove each 0.11 pin whose every object has a name in a proved read: the pin then protects nothing the names do not, and while one is listed nothing in the store is ever freed.  Returns how many pins were kept because a name they rely on lacks its bytes."""
    from . import gcreport, overlay_migrate, overlay_ops, pins
    store = sess.store
    held = pins.read_all(store, strict=True)
    if not held:
        return 0
    present = gcreport.scan(store).objects
    view = overlay_ops.require_known_format(overlay_ops.proved_read(sess.writer), for_freeing=True)
    named = {v[0] for v in view.view_entries().values()}
    hollow = 0
    for pin in sorted(held):
        files = pins.files_of(store, pin)
        unnamed = [r for wanted in files.values() for r in wanted if r.hex in present and r.hex not in named]
        if unnamed:
            p.note(f"Note: the pin {pin} is kept, because it holds {_n(len(unnamed), 'object')} with no name yet; run `sfblob upgrade` again")
            continue
        gone = {r.hex: r for wanted in files.values() for r in wanted if r.hex not in present and r.hex not in named}
        if not all(overlay_migrate.really_gone(store, r) for r in gone.values()):
            p.note(f"Note: the pin {pin} is kept: the store's listing did not show all it names, and that could not be confirmed; run `sfblob upgrade` again")
            continue
        kept = {r.hex for wanted in files.values() for r in wanted} - set(gone)
        if without := store.lacking({**dict.fromkeys(kept, None), **{v[0]: v[1] for v in view.view_entries().values() if v[0] in kept}}):          # a name is not the bytes: asked before the pin goes, not only after
            p.note(f"Note: the pin {pin} is kept: {_n(len(without), 'object')} it holds has a name and no stored bytes (first: sha256:{min(without)[:12]}): restore it from the library's trash or history, "
                   "or `sfblob delete` its names (`sfblob status --verify` lists them), then run `sfblob upgrade --forget-pins` again")
            hollow += 1
            continue
        view = _pin_proof(sess, view, pin, files, set(gone))
        still_named = {v[0] for v in view.view_entries().values()}
        lost = {r.hex for wanted in files.values() for r in wanted if r.hex in named and r.hex not in still_named}
        named = still_named
        if lost:
            p.note(f"Note: the pin {pin} is kept, because it holds {_n(len(lost), 'object')} with no name yet; run `sfblob upgrade` again")
            continue
        try:
            remaining, after = _remove_pin_files(sess, view, pin, files)
            _require_still_held(store, pin, kept, after)
        except (StoreError, SeafileAPIError) as exc:
            # A lost response or failed post-check does not undo a delete.
            # Keep the original cause so transport failures still exit 3.
            raise StoreError(f"the original files of pin {pin} may already have been removed. "
                             f"Keep other writers stopped while checking the pin. {exc}") from exc
        if remaining:
            p.line(f"removed the original files of pin {pin}, but other pin files remain")
            continue
        p.line(f"forgot the 0.11 pin {pin}: every file it kept has a name" if not gone
               else f"forgot the 0.11 pin {pin}: {_n(len(gone), 'object')} it named are not in the store, and every other has a name")
    return hollow


def _keep_a_way_back(p: Printer, args: argparse.Namespace, store: Store) -> None:
    """The store's folder as it is, copied inside the library before 0.11 is stopped from writing to it (``--no-backup``: only the library's history could take that back)."""
    from .. import backup
    if store.locked:
        return
    if args.no_backup:
        from ..library_setup import way_back
        refusal, history_warning = way_back(store.client.get_history_limit(store.repo_id))
        p.note("Warning: no copy is made (--no-backup): " + (refusal or history_warning or "only the library's history could take this upgrade back"))
    elif (earlier := backup.existing(store.client, store.repo_id, store.root)) is not None:
        p.note(f"Note: the copy an earlier run made is kept as the way back, and it holds what the store held then, not what 0.11 wrote since. {backup.steps(store.root, earlier)}")          # round 12, F2
    else:
        from .. import upgrade2
        needed = backup.total(backup.tree(store.client, store.repo_id, store.root))
        if library_access(store).mine:
            short = upgrade2.quota_short(store.client, needed)          # asked before the dry run answers too: it must not predict a success the copy cannot have
        else:
            short = None          # the quota that counts is the owner's, and this account reads its own (round 12, F8): a wrong refusal, or a check that passes and a copy that then fails
            p.note("Note: the copy is not checked against a quota here: the one that counts is the library owner's, which this account cannot read; if the copy is refused, say so and use --no-backup")
        if short:
            raise Refusal("quota", f"not started: {short}", "make room by deleting files in the library (emptying its trash does not return quota), or use --no-backup to go on without a copy")
        if args.dry_run:
            p.line(f"a backup copy of the store's folder ({_size(needed)}) is made first")
            return

        def still_the_old_store() -> None:
            if store.locked_now():
                raise StoreError("another machine upgraded this store while it was being copied: run the command again (an unfinished copy may be beside the store; delete it)")

        copied = backup.copy(store.client, store.repo_id, store.root, say=p.line, confirm=still_the_old_store)
        p.line(backup.steps(store.root, copied))


def _why_not_stored(folder: str, result: Any) -> str:
    """What ``upgrade`` says of a folder whose put did not end "stored": gone after it was written, not known, or not written."""
    if result.outcome == "not stored" and result.layer is not None:          # the put's own words speak of files on this machine
        return f"Note: {folder}/ was written, and stored objects it names are gone (the library changed while this ran): run `sfblob upgrade` again, which says which"
    if result.outcome == "unknown":
        return f"Note: whether {folder}/ was stored completely is not known: {result.why or result.outcome}; run `sfblob upgrade` again"
    return f"Note: {folder}/ was not written: {result.why or result.outcome}"


def cmd_migrate(m: Machine, p: Printer, args: argparse.Namespace) -> int:
    """A 0.11 store becomes readable here (BLOB_FOR_A_PERSON.md section 11): one layer per pin, one for what no pin holds; additive, nothing is freed."""
    from . import overlay_migrate
    sess = open_session(m, args.store)
    name, store = sess.name, sess.store
    sess.require_write()                                                # before a dry run too: it must not predict a success the real run refuses
    store.check_root(create=False)
    st = overlay_ops.require_known_format(sess.writer.read_store())
    for given in args.record:                                           # a flag typed on the command line is checked strictly: a typo must not write sha256- names with exit 0
        try:
            record_mod.parse(Path(given).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, record_mod.RecordError) as exc:
            raise Refusal("bad-record", f"{given} is not a record file ({exc})", "name a record file 0.11 wrote (its `put -r DIR --record FILE`), or leave --record out") from None
    plan = _first_plan(sess, st, args)
    for note in plan.notes:
        p.note(f"Note: {note}")
    _say_missing(p, plan.missing)
    todo = [x for x in plan.layers if not x.already]
    _keep_a_way_back(p, args, store)          # before 0.11 is stopped from writing, which cannot be taken back
    if args.dry_run:
        return _say_plan(p, name, store, plan, _pins_without_bytes(store, st, plan) if args.forget_pins else [])
    written, last = 0, plan
    failed: "list[str]" = []

    def write(what: "overlay_migrate.Plan") -> None:
        nonlocal written, last
        last = what          # what the last pass named
        failed.extend(sorted({path.rsplit("/", 1)[0] for path in what.missing} - set(failed)))          # nothing is locked or forgotten over a store that lacks a file it names
        if new := [path for path in what.missing if path not in plan.missing]:          # lost since the first pass: named too, and part of the answer
            plan.missing += new
            _say_missing(p, new)
        for layer, result in overlay_migrate.write_plan(sess.writer, what):
            if result.outcome == "stored":
                written += 1
                p.line(f"{layer.folder}/: {_n(len(layer.files), 'file')}")
            else:
                failed.append(layer.folder)
                p.note(_why_not_stored(layer.folder, result))

    write(plan)
    if not failed and not store.locked:
        # Everything is named: keep 0.11 writers out, then name once more what a 0.11 machine added while this ran (one already past its marker check can still be writing).
        _stop_and_name_again(p, store, sess, args, write, failed)
        p.line("0.11 machines can still read this store and can no longer write to it (stop any that is writing now, and run `sfblob upgrade --name-all` once more if one was)")
    if not failed:
        _note_that_all_is_named(p, sess, last)          # only now: until then `free` frees nothing and a plain rerun names again
    hollow_pins = _forget_pins(p, sess) if args.forget_pins and not failed else 0
    if plan.holes:
        by_pin: "dict[str, int]" = {}
        for pin, _h in plan.holes:
            by_pin[pin] = by_pin.get(pin, 0) + 1
        p.note("Note: pins that name objects the store does not hold (0.11 allowed it): " + ", ".join(f"{pin} ({_n(k, 'object')})" for pin, k in sorted(by_pin.items())))
    _say_empty_pins(p, plan.empty_pins)
    p.line(f"store {name}: migrated {_n(written, 'folder')}" + (f", {_n(len(plan.layers) - len(todo), 'folder')} already there" if len(plan.layers) != len(todo) else "")
           + f"; {_n(plan.files, 'file')} in all, {plan.named} named from a record or the put log, the rest sha256-NAME")
    if todo:
        p.line("0.11 kept no times: every migrated file has the time of this migration and is not executable; nothing was changed or freed")
    p.line("next: sfblob ls migrated")
    p.result({"store": name, "folders": written, "already": len(plan.layers) - len(todo), "files": plan.files, "holes": len(plan.holes), "failed": failed, "missing": plan.missing})
    return 1 if failed or hollow_pins else 0


def _say_empty_pins(p: Printer, names: "list[str]") -> None:
    if names:
        p.note("Note: empty pins, nothing to name: " + ", ".join(names))


def _note_that_all_is_named(p: Printer, sess: Session, last: Any) -> None:
    """Take the note that names are owed out of the store, and then look once more at what the *last* pass named: a library put back just before had taken those names away, and the note with
    them would have been the only thing that keeps the objects (W708).  One put back later brings the note back too."""
    store = sess.store
    if not store.names_owed:          # as this run read it: one that another run set since is that run's to take out
        return
    if not store.all_named(last.covered):
        p.note("Note: another `sfblob upgrade` began meanwhile, so `free` frees nothing until it is done: if it was stopped, run `sfblob upgrade` again")
    there = False
    try:
        named = {(path, h) for layer in overlay_ops.proved_read(sess.writer).valid_layers() for path, h in overlay.files_of(layer).items()}          # deleted since by another machine: its delete stands
        there = store.locked_now() and all((path, h) in named for layer in last.layers for path, (h, _s) in layer.files.items())
    finally:
        if not there and store.locked:
            store.owe_names()
    if not there:
        raise StoreError("the library was put back to an earlier state, or changed, while the last names were written: run `sfblob upgrade` again")


def _say_missing(p: Printer, missing: "list[str]") -> None:
    if missing:
        p.note(f"Warning: {_n(len(missing), 'migrated file')} {'has' if len(missing) == 1 else 'have'} no stored object, e.g. {missing[0]}: restore it from the library's trash or history "
               "(or, if it cannot be had back, `sfblob delete` that name), then run `sfblob upgrade` again (`sfblob status --verify` lists them)")


def _pins_without_bytes(store: Store, st: overlay.Store, plan: Any) -> "list[str]":
    """The pins ``--forget-pins`` would keep because an object they hold has a name, now or after the plan, and no bytes."""
    from . import pins
    named = {v[0]: v[1] for v in st.view_entries().values()} | {h: size for layer in plan.layers for h, size in layer.files.values()}
    held = {pin: {r.hex for wanted in pins.files_of(store, pin).values() for r in wanted} & set(named) for pin in pins.read_all(store, strict=True)}
    gone = store.lacking({h: named[h] for h in set().union(*held.values())})
    return sorted(pin for pin, hexes in held.items() if hexes & gone)


def _say_plan(p: Printer, name: str, store: Store, plan: Any, hollow_pins: "list[str]") -> int:
    """``upgrade --dry-run``: what a run would write."""
    todo = [x for x in plan.layers if not x.already and not x.hollow]
    if hollow_pins:
        p.note(f"Warning: --forget-pins would keep {', '.join(hollow_pins)}: an object it holds has a name and no stored bytes (`sfblob status --verify` lists them)")
    for layer in plan.layers:
        p.line(f"{layer.folder}/: {_n(len(layer.files), 'file')}" + (" (already there)" if layer.already else ""))
    p.line(f"store {name}: would migrate {_n(len(todo), 'folder')}, {_n(sum(len(x.files) for x in todo), 'file')}"
           + ("" if store.locked or plan.missing else " and then stop 0.11 machines from writing to it") + "; nothing is written")
    p.result({"store": name, "dry_run": True, "folders": len(todo), "files": sum(len(x.files) for x in todo), "holes": len(plan.holes), "missing": plan.missing})
    return 1 if plan.missing or hollow_pins else 0


def _first_plan(sess: Session, st: overlay.Store, args: argparse.Namespace) -> Any:
    """What this run names.  In a store that is locked already no pass follows this one, so its listings of the objects are proved."""
    from . import overlay_migrate
    store, every = sess.store, True if getattr(args, "name_all", False) else None
    last = store.locked and (every or store.names_owed) and not args.dry_run
    return overlay_migrate.make_plan(store, st, [Path(x) for x in args.record], every=every, blobs=_blobs_now(sess, st) if last else None)


def _stop_and_name_again(p: Printer, store: Store, sess: Any, args: argparse.Namespace, write: Any, failed: "list[str]") -> None:
    """Stop 0.11 machines writing, then name once more what one added meanwhile; a pass that fails is said with the way to finish it, because the store is locked now and a plain rerun names nothing more
    (round 8, W167 row 1)."""
    from . import overlay_migrate
    overlay_ops.require_known_format(overlay_ops.proved_read(sess.writer))
    try:
        store.lock(names_owed=True)
    except (StoreError, SeafileAPIError):
        p.note("Note: whether the store is stopped for 0.11 machines is not known: run `sfblob upgrade --name-all`, which stops them and names what they added")
        raise
    before, ended = len(failed), False
    try:
        now = overlay_ops.require_known_format(sess.writer.read_store())
        write(overlay_migrate.make_plan(store, now, [Path(x) for x in args.record], every=True, blobs=_blobs_now(sess, now)))
        ended = len(failed) == before
    finally:
        if not ended:
            p.note("Note: the store is now stopped for 0.11 machines, but the last naming pass did not finish: run `sfblob upgrade --name-all` to name what is left")


# ---- free ----------------------------------------------------------------------------------------------------------------------------------------------
#: how long one ``sfblob free`` starts new runs: a scheduled one ends before the next begins
FREE_FOR = 3600


def cmd_free(m: Machine, p: Printer, args: argparse.Namespace) -> int:
    """``sfblob free``, the one command that frees space: run after run until nothing is due.  Each run is bounded by its time budget, keeps every guard, and a run that dies is
    adopted by the next.  It stops when nothing is due, when a run makes no progress (and says why), once ``FREE_FOR`` is over, or at Ctrl-C."""
    sess = open_session(m, args.store)
    sess.require_write()
    store, writer = sess.store, sess.writer
    store.check_root(create=False)
    clock = m.now or hk_mod.forward_clock()
    started = clock()
    runs: "list[dict[str, Any]]" = []
    total_objects = total_bytes = 0
    why = "nothing is due"
    ended = "done"          # or "stopped", "time", "interrupted": *why* can hold a server's words, and the exit code is not read from them
    refused = 0
    stuck: "set[str]" = set()          # named by a reading and still set aside
    try:
        while True:
            report = hk_mod.Housekeeper(store, m.label, local_now=clock, writer=writer).free()
            deleted = len(report.deleted)
            total_objects += deleted
            total_bytes += report.freed_bytes
            # A late pin can send every new tombstone back. Retrying those
            # renames until the deadline used to turn no progress into success.
            moved = len(set(report.tombstoned).difference(report.rescued, report.still_present))
            left = max(len(report.due) - moved, 0)
            runs.append({"run": report.run, "due": len(report.due), "deleted": deleted, "bytes": report.freed_bytes, "left": left})
            p.line(f"run {len(runs)}: freed {_n(deleted, 'object')} ({_size(report.freed_bytes)}); {left} still due" + (f"; {report.refused}" if report.refused else ""))
            for note in report.notes:
                p.note(f"Note: {note}")
            refused += report.refused_deletes
            stuck.update(report.unrescued)
            if report.refused or report.blocked:
                why, ended = report.refused or report.blocked_why or "a guard refused", "stopped"
                break
            if report.disagreement:
                why, ended = "the run doubted its own bookkeeping and freed nothing: see the notes above", "stopped"
                break
            progress = deleted + moved          # what was deleted, or newly set aside: taking back its own leftovers is not progress (round 12, F1: a refused delete looped until its time was up and exited 0)
            if not report.due and not progress:
                why, ended = _left_aside(report)
                if ended == "stopped" and _worth_another_look(report, runs) and clock() - started < FREE_FOR:
                    continue
                break
            if progress == 0:
                why, ended = "a run made no progress: see the notes above", "stopped"
                break
            if clock() - started >= FREE_FOR:
                why, ended = "stopped after an hour; run `sfblob free` again for the rest", "time"
                break
    except KeyboardInterrupt:
        why, ended = "interrupted: what a run had set aside is freed by a `sfblob free` in an hour or more", "interrupted"
    why, ended = _free_ending(store, why, ended, refused, stuck)
    p.line(f"store {sess.name}: freed {_n(total_objects, 'object')} ({_size(total_bytes)}) in {_n(len(runs), 'run')}; {why}")
    p.result({"store": sess.name, "runs": runs, "objects": total_objects, "bytes": total_bytes, "stopped": why})
    if ended == "interrupted":
        return 130
    return 0 if ended in ("done", "time") and not refused else 1


def _worth_another_look(report: "hk_mod.Report", runs: "list[dict[str, Any]]") -> bool:
    """One more run, not two: another machine's run may have taken what this one could not."""
    return not report.refused_deletes and not any(r["due"] == r["deleted"] == 0 for r in runs[:-1])


def _left_aside(report: "hk_mod.Report") -> "tuple[str, str]":
    """How ``free`` ended when nothing more is due.  An object set aside is not due any more and still takes its space, so what is due does not say it."""
    if report.unfinished:
        return f"{_n(len(report.unfinished), 'object')} an earlier run set aside could not be freed: see the notes above, and run `sfblob free` again", "stopped"
    if report.unlisted:
        return f"{_n(len(report.unlisted), 'folder')} of stored objects could not be looked at, so what is set aside there is not known: run `sfblob free` again", "stopped"
    if report.others:
        return (f"{_n(len(report.others), 'object')} another run set aside {'is' if len(report.others) == 1 else 'are'} still there (a `sfblob free` is running elsewhere, or one was stopped): "
                "run `sfblob free` again in an hour or more"), "time"
    return "nothing is due", "done"


def _free_ending(store: Store, why: str, ended: str, refused: int, stuck: "set[str]") -> "tuple[str, str]":
    """What ``free`` says at its end, and how it ended: it is not "nothing is due" when a delete was refused or an object a file needs is still set aside."""
    if ended == "interrupted":
        return why, ended
    if refused:
        said = "a delete was refused, so something that was to go is still there: see the notes above"
        why = said if ended == "done" else f"{why}; {said}"
    # asked of the store now: a later run, a ``get`` or a ``verify`` elsewhere may have brought it back since
    try:
        still = [h for h in sorted(stuck) if not any(e.get("name") == h for e in store.client.list_dir(store.repo_id, store.blob_dir(h), fresh=True))]
    except SeafileAPIError as exc:          # after the work: the summary must still be printed
        return f"{why}; whether {_n(len(stuck), 'object')} left set aside came back could not be checked ({exc}): run `sfblob status --verify`", "stopped"
    if still:
        said = f"{_n(len(still), 'object')} a file still needs could not be brought back: see the notes above, and run `sfblob status --verify`"
        why, ended = (said if ended == "done" else f"{why}; {said}"), "stopped"
    return why, ended


# ---- root ---------------------------------------------------------------------------------------------------------------------------------------------
def cmd_root(m: Machine, p: Printer, args: argparse.Namespace) -> int:
    if args.remove:
        if args.name not in m.roots.load():          # "is forgotten", exit 0, of a mistyped name (scan G3)
            raise Refusal("missing", f"this machine has no root named {args.name}", "sfblob status lists the roots")
        if args.dry_run:
            p.line(f"would forget {args.name} on this machine; nothing is changed")
            p.result({"root": args.name, "removed": False, "dry_run": True})
            return 0
        m.roots.remove(args.name)
        p.line(f"{args.name} is forgotten on this machine (the marker file stays in the folder)")
        p.result({"root": args.name, "removed": True})
        return 0
    folder = m.realpath(os.path.join(m.cwd(), args.folder) if args.folder else m.cwd())
    try:
        names.check_root_name(args.name)
        if args.dry_run:
            p.line(f"would make {folder} the root +{args.name}")
        else:
            names.make_root(folder, args.name, m.roots)
            p.line(f"{folder} is now +{args.name}")
    except NamesError as exc:
        raise Refusal("root", str(exc), exc.hint.replace("FOLDER", _quote(folder))) from None
    p.result({"root": args.name, "folder": folder, "dry_run": bool(args.dry_run)})
    return 0


def cmd_config(m: Machine, p: Printer, args: argparse.Namespace) -> int:
    sess = open_session(m, args.store)
    name, store = sess.name, sess.store
    writer = sess.writer
    st = writer.read_store()
    if not args.name:
        docs = {}
        for n in STORE_SETTINGS:
            value, set_ = _setting_now(st, n)
            shown = _show_wait(value) if n == "wait" else value
            p.line(f"{n} = {shown}" + ("" if set_ else "  (the default; nothing was set)"))
            docs[n] = {"value": value, "set": set_}
        p.result({"store": name, "settings": docs})
        return 0
    if args.name == "housekeeping":
        raise Refusal("removed-setting", settings_mod.refusal(args.name, args.value), "sfblob free   (frees what `sfblob status` says is due)")
    if args.name not in STORE_SETTINGS:
        why = settings_mod.refusal(args.name, args.value)
        raise Refusal("unknown-setting", why or f"{args.name!r} is not a setting of a store", "sfblob config   (lists the settings)")
    if args.value is not None:
        require_write(store)
    if args.value is None:
        value, set_ = _setting_now(st, args.name)
        p.line(f"{args.name} = " + (_show_wait(value) if args.name == "wait" else str(value)) + ("" if set_ else "  (the default)"))
        p.result({"store": name, "name": args.name, "value": value, "set": set_})
        return 0
    value = parse_duration(args.value) if args.name == "wait" else args.value
    why = settings_mod.refusal(args.name, value)
    if why:
        raise Refusal("setting", why)
    if args.dry_run:
        p.line(f"would set {args.name} = {args.value}")
        p.result({"store": name, "name": args.name, "value": value, "dry_run": True})
        return 0
    sent = False
    try:
        st = overlay_ops._gate(writer)
        sent = True
        rec = {"v": 1, "kind": "setting", "nonce": writer.token(), "seq": st.next_seq(), "name": args.name, "value": value, "machine": m.label}
        writer.write_record("setting", rec)
        now = None
        for _ in range(3):                                          # a read through a proved root may still be from before the write: it is taken again before it is believed
            seen = overlay_ops.read_back(writer, f"the setting {args.name}")
            now = seen.setting(args.name)
            if now is not None and now.obj["value"] == value:
                break
    except freshness.NotFresh:
        raise Refusal("setting-unconfirmed", f"{args.name} was written, but the store could not be read back through a proved listing, so it is not known to be set", f"look with: sfblob config {args.name}") from None
    except (StoreError, SeafileAPIError) as exc:
        raise Refusal("setting", f"{exc}; whether {args.name} was set is not known" if sent else str(exc), f"look with: sfblob config {args.name}" if sent else "") from None
    if now is None or now.obj["value"] != value:
        raise Refusal("setting-lost", f"another setting of {args.name} was written at the same moment and wins", f"run it again: sfblob config {args.name} {args.value}")
    p.line(f"{args.name} = {args.value}")
    p.result({"store": name, "name": args.name, "value": value})
    return 0
