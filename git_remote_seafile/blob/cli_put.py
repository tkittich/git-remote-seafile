"""``put``: the plan, the "already there" check and the write."""

from __future__ import annotations

import argparse
import contextlib
import functools
import glob
import os
import stat
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Any, Callable, TYPE_CHECKING


from ..client import SeafileAPIError, SeafileConnectionError
from ..git_util import PARTIAL
from . import hashcache
from . import progress
from . import freshness, names, opening, overlay_ops, overlay_put
from . import overlay as ov
from .names import NamesError
from .overlay_put import FileSpec, sha256_file
from .overlay_session import (CONFIG_FILE, EXIT_REFUSED, Access, Refusal, Session, _n, library_access, load_config, open_address, open_session, read_warning,  # noqa: F401
                              require_write, session_of)
from .store import SourceChanged, Store, StoreError, StoreTransportError
from .names import is_link_or_junction
from .cli_common import (EXIT_TRANSPORT, Machine, Printer, _me, _modifier_of, _name_of, _quota_full, _quote, _sha256, _size, _store_made_by_011, NOT_OPENED)

if TYPE_CHECKING:
    from .overlay_put import OverlayWriter


def replaced_versions(store: Store, st: Any, specs: "list[FileSpec]", me: "str | None", limit: int = 5, known: "dict[str, tuple[str, int]] | None" = None) -> "list[str]":
    """Warnings for the paths this put replaces whose newest stored version another account wrote (a shared library is one namespace: told, not blocked; history keeps both).
    The layer that gave each path its current version is found in **one pass** over the layers, and the server is asked once per such layer, never once per path."""
    if me is None:
        return []
    view = st.view_entries()
    changed: "dict[str, str]" = {}                                      # path -> the hash the view shows now
    for spec in specs:
        old = view.get(spec.path)
        if old is None or (spec.source is not None and old[1] == spec.source.stat().st_size and old[2] == spec.mtime_ns
                           and (known[str(spec.source)][0] if known and str(spec.source) in known else _sha256(spec.source)) == old[0]):      # the put's own hash: not read again
            continue                                                    # new, or the same file again (size, time and bytes: round 27, Gemini 6.1, the sibling of A1): nothing is replaced
        changed[spec.path] = old[0]
    if not changed:
        return []
    source: "dict[str, Any]" = {}                                       # path -> the newest layer that holds the version the view shows
    for layer in sorted(st.valid_layers(), key=lambda x: x.key, reverse=True):
        for pth, ent in ov.entries_of(layer).items():
            if pth in changed and pth not in source and ent[0] == changed[pth]:
                source[pth] = layer
        if len(source) == len(changed):
            break
    who_of: "dict[str, tuple[str, str, int] | None]" = {}
    out: "list[str]" = []
    for pth in sorted(source):
        layer = source[pth]
        if layer.id not in who_of:
            who_of[layer.id] = _modifier_of(store, layer)
        who = who_of[layer.id]
        if who is not None and who[0] != me:
            out.append(f"{pth}: this put replaces the newest version, written by {who[1]} ({overlay_ops.iso(who[2])}); the older version stays in the history")
        if len(out) >= limit:
            break
    return out


# ---- put ----------------------------------------------------------------------------------------------------------------------------------------------
@dataclass
class _Plan:
    specs: "list[FileSpec]" = field(default_factory=list)
    complete: "list[str]" = field(default_factory=list)
    lines: "list[str]" = field(default_factory=list)
    skipped: "list[str]" = field(default_factory=list)
    special: "set[str]" = field(default_factory=set)                      # of those skipped: not links but pipes, devices or sockets (the note says which)
    nested: "list[str]" = field(default_factory=list)
    nested_at: "list[str]" = field(default_factory=list)                  # the stored names of those folders
    bytes: int = 0
    excluded: "list[str]" = field(default_factory=list)
    matched: "set[str]" = field(default_factory=set)                      # the --exclude patterns that left something out
    folders: "dict[str, int]" = field(default_factory=dict)               # every folder read whole, with its time (a place's own folder is not one)


def _is_place(name: str) -> bool:
    """A name that is a place (home, a root, ``+abs/e``): its own folder is never complete (draft 12 section 5, rule 2)."""
    parts = name.split("/") if name else []
    if not parts:
        return True
    if parts[0] == "+abs":                                              # stated here, not read off ``anchor_length`` (which keeps the leaf of ``+abs/foo.txt``)
        if len(parts) == 1:
            return True
        if parts[1] == "unc":
            return len(parts) <= 4                                      # +abs/unc, +abs/unc/host, +abs/unc/host/share
        return len(parts) == 2 and len(parts[1]) == 1 and parts[1].isascii() and parts[1].isalpha()      # +abs/e: a whole drive; +abs/foo.txt is a file
    return parts[0].startswith("+") and len(parts) == 1                 # +work


def anchor_len(parts: "list[str]") -> int:
    return names.anchor_length(parts)


def _excluded(patterns: "list[str]", rel: str, stored: str, matched: "set[str]") -> bool:
    """``put --exclude PATTERN``, the same rules as ``git seafile-snapshot`` (round 3, C9): a bare name is a file or folder of that name at any depth, a path is a prefix, ``*`` and ``?`` match,
    case and Unicode form do not matter, and a leading ``/`` means the top of the folder being put.  Matched against the path below that folder and against the stored name."""
    from ..excludes import TypedAnchoredExclude, exclude_matches
    hits = []
    for pattern in patterns:                                             # every one is tried: a pattern is judged by whether it did anything
        forward = pattern.strip().replace("\\", "/")
        if forward.startswith("/"):
            top_only = names.fold(forward.strip("/"))
            below = names.fold(rel)
            # Keep the existing folded literal match. Only the path below the put root
            # participates in a typed anchored glob, never its stored prefix.
            has_glob = any(ch in top_only for ch in "*?[")
            if top_only and (below == top_only or below.startswith(top_only + "/")
                             or (has_glob and exclude_matches(rel, TypedAnchoredExclude(forward.strip("/"), pattern)))):
                hits.append(pattern)
        elif exclude_matches(rel, pattern) or exclude_matches(stored, pattern):
            hits.append(pattern)
    matched.update(hits)
    return bool(hits)


def _cannot_list(exc: OSError) -> None:
    raise Refusal("unreadable", f"{exc.filename or 'a folder'} cannot be listed ({exc.strerror or exc}); nothing was uploaded", "fix its permissions or leave it out with --exclude, then run it again")


def _already_there(view: "dict[str, tuple[str, int, int, bool]]", plan: "_Plan", known: "dict[str, tuple[str, int]]", folders: "dict[str, int]") -> bool:
    """The view already holds exactly what this put would store (the same size, time and executable bit for every file, and nothing more under a folder it is complete for): no layer is written."""
    for sp in plan.specs:
        v = view.get(sp.path)
        if sp.source is None or v is None or v[1] != sp.source.stat().st_size or v[2] != sp.mtime_ns or v[3] != sp.executable:
            return False
        if (known[str(sp.source)][0] if str(sp.source) in known else _sha256(sp.source)) != v[0]:          # size and time can agree for different bytes
            return False
    for c in set(plan.complete):
        stored = {x for x in view if x == c or x.startswith(c + "/")}
        mine = {sp.path for sp in plan.specs if sp.path == c or sp.path.startswith(c + "/")}
        under_c = {f for f in folders if f == c or f.startswith(c + "/")}
        if stored != mine or under_c != {f for f in map(_nfc, plan.folders) if f == c or f.startswith(c + "/")}:
            return False
    if any(folders.get(_nfc(f)) != t for f, t in plan.folders.items()):          # a folder's time alone is a change to store
        return False
    return bool(plan.specs or plan.folders)


def _objects_listed(writer: OverlayWriter, st: Any, view: "dict[str, tuple[str, int, int, bool]]", plan: "_Plan", note: "Callable[[str], None]") -> bool:
    """Whether every object those files name is on the server at its size.  The view only says what was stored once; a person deletes the local copy after "already there", so the bytes are looked for,
    and so is a record that the read *st* missed: one old listing of ``deletes/`` was enough to say it of files that another machine had deleted (W765, D82).
    A root as old as the read agrees with it, so each root must show a record written now (W785).  It is ``for: "undo"``: it promises no layer, and no other put waits for it.
    A listing that cannot be proved answers no: the ordinary put then says what is wrong.  A server that takes no new file (a full quota) must not fail a put with nothing to store: the listings
    are believed as they are, and that is said."""
    wanted = {view[sp.path][0]: view[sp.path][1] for sp in plan.specs}
    written: "list[overlay_put.Written]" = []
    look, own, refused = writer.root_nobody_proved, frozenset[str](), None
    try:
        try:
            shown, _ = writer.write_pending(st.next_seq(), [], overlay_put.DEFAULT_TTL, kind="undo", written=written)
            look, own = functools.partial(writer.witness, shown), frozenset({shown.id})
        except freshness.NotFresh:
            return False
        except (StoreError, SeafileAPIError) as exc:
            if written:          # it may have landed: not refused
                return False
            refused = exc
        root = look()
        if writer.records_missed(st, root, own):
            return False
        found = writer.presence_folder_by_folder(sorted(wanted), root, functools.partial(look, 1), gave_up="the store kept changing while it was looked at")
    except (freshness.NotFresh, StoreError, SeafileAPIError, ValueError):          # ValueError: no number is left for a record
        return False
    finally:
        for w in list(written):
            with contextlib.suppress(StoreError, SeafileAPIError):          # left behind it expires, and `free` takes it away
                writer.delete_copies(w, written)
    listed = all(found.get(sha) == size for sha, size in wanted.items())
    if listed and refused is not None:
        note(f"Note: the server took no new file ({refused}), so the next line rests on its listings alone; a change another machine made in the last seconds may be missing from them")
    return listed


def _nfc(path: str) -> str:
    return unicodedata.normalize("NFC", path)


def _put_in_flight(store: Store, st: Any) -> bool:
    """Whether another put has an unexpired pending file: what it lands may replace what the view shows now, so "already there" would leave this put without a say."""
    now = overlay_ops.server_now(store, st, local_fallback=True)
    return any(pf.obj["for"] != "undo" and now <= pf.mtime + pf.obj["ttl"] + ov.DRIFT for pf in st.pending)


def _way_back(path: str) -> str:
    """How to get back what a put hid: the puts that touched *path* have ids, and ``--at`` takes one.  Never an age: a time before the earlier put finds nothing.  A typed
    ``--store`` is added where it is printed (``names.with_store``)."""
    return (f"`sfblob ls --history {_quote(path)}` lists the puts, newest first, and `sfblob get {_quote(path)} --at ID -o DIR/` "
            "writes into DIR what an earlier one held")


def _hides(view: "dict[str, tuple[str, int, int, bool]]", plan: "_Plan") -> "list[str]":
    """A folder put is complete for its folder: what the view holds there and this put does not is hidden from the view (still in the history).  Said when it is half or more."""
    out = []
    for c in sorted(set(plan.complete)):
        stored = {x for x in view if x == c or x.startswith(c + "/")}
        mine = {sp.path for sp in plan.specs if sp.path == c or sp.path.startswith(c + "/")}
        gone = stored - mine
        if gone and len(gone) * 2 >= len(stored):
            out.append(f"{c}: this put hides {len(gone)} of {len(stored)} stored paths of {c} from the view; they are still stored: {_way_back(c)}")
    return out


def _volume_folds_case(m: Any, sources: "list[Path | None] | None" = None) -> bool:
    """Whether the volume the files are on treats two names that differ by case as one.

    Looked at, without writing anything into the person's folders: a file whose name has letters is asked for again under the other case; if
    that name is there and is not a second entry of its own folder, the volume folds (an exFAT or CIFS share under Linux does, a case-sensitive
    APFS volume does not).  ``sfblob get`` asks the volume about the two names themselves (``cli_read._one_file``).  With nothing to look at, the platform's usual answer: Windows and macOS fold (round 10, R10-12)."""
    usual = bool(m.flavor == "windows" or sys.platform == "darwin")
    for source in [s for s in (sources or []) if s is not None][:20]:
        try:
            other = source.name.swapcase()
            if other == source.name:
                continue
            if other in os.listdir(source.parent):
                return False          # both spellings are entries of the folder: it keeps them apart
            return (source.parent / other).exists()
        except OSError:
            continue
    return usual


def _left_out_hidden(view: "dict[str, tuple[str, int, int, bool]]", plan: "_Plan", fold: bool) -> "list[str]":
    """A stored file a folder put hides because it *left it out*, not because it is gone: the person still has it, so it is said by name whatever share of the folder it is (W167)."""
    def key(path: str) -> str:
        return names.fold(path) if fold else _nfc(path)

    mine = {key(sp.path) for sp in plan.specs}
    complete = [key(c) for c in plan.complete]
    gone = [(path, key(path)) for path in sorted(view) if key(path) not in mine and any(key(path) == c or key(path).startswith(c + "/") for c in complete)]
    out: "list[str]" = []
    for why, left in (("left out by --exclude", plan.excluded), ("a symlink or not a regular file", plan.skipped), ("under a folder that is its own root", plan.nested_at)):
        tops = {key(x) for x in left}                                    # a set, asked once per folder level: every excluded file can be its own entry
        hidden = [path for path, k in gone if any(k[:end] in tops for end in (*(i for i, ch in enumerate(k) if ch == "/"), len(k)))]
        if hidden:
            more = f" and {len(hidden) - 5} more" if len(hidden) > 5 else ""
            out.append(f"{', '.join(hidden[:5])}{more}: stored before and now {why}, so this put hides {'it' if len(hidden) == 1 else 'them'} from the view; "
                       f"still stored{'' if len(hidden) == 1 else ' (the same for each)'}: {_way_back(hidden[0])}")
    return out


def _check_child(m: Machine, entry: "dict[str, Any]", here: str, component: str, full: str) -> None:
    """A walked entry is checked like the typed top: a stored name must be storable, and in a personal store nothing directly under home may start with ``+`` (that is the tool's: round 24, C1)."""
    try:
        names.check_storable(component)
    except NamesError as exc:
        raise Refusal("name", f"{full}: {exc}", "rename it; nothing was uploaded") from None
    if m.flavor == "windows" and component[-1:] in (".", " "):          # Windows drops it: the file beside it was opened, and its bytes were stored under this name (W786)
        raise Refusal("name", f"{_quote(full)}: {NOT_OPENED}",
                      f"rename it where it was made (WSL or Linux), or leave it out: {_quote('--exclude=' + glob.escape(component[:-1]) + '[' + component[-1] + ']')}; nothing was uploaded")
    if here == "" and component.startswith("+"):
        raise Refusal("name", f"a folder directly under home cannot start with '+': {component}", f"rename it: {_quote(full)}")


def _plan_put(m: Machine, entry: "dict[str, Any]", typed: "list[str]", exclude: "list[str] | None" = None) -> _Plan:
    plan = _Plan()
    patterns = list(exclude or [])
    missing = [t for t in typed if not os.path.lexists(m.typed(t))]
    if missing:
        raise Refusal("missing", f"{missing[0]} does not exist" + (f" (and {len(missing) - 1} more)" if len(missing) > 1 else ""), "check the path; nothing was uploaded")
    exec_bits = m.flavor == "posix"
    roots_seen: "dict[str, str]" = {}
    done: "dict[str, list[str]]" = {}
    home = m.realpath(m.home)
    for t in typed:
        path = m.typed(t)
        if os.path.islink(path) or is_link_or_junction(Path(path)):
            target = os.path.realpath(path)
            raise Refusal("symlink", f"{t} is a symlink to {_quote(target)}", f"sfblob put {_quote(target)}" if os.path.exists(target) else "sfblob put PATH   (the link points at nothing)")
        real = m.realpath(path)
        same = done.setdefault(names.fold(real), [])
        if any(names.one_path(x, real) for x in same):
            continue                                                    # the same path typed twice is one path
        same.append(real)
        top = _name_of(m, entry, real)
        try:
            found_root = names.root_of(real, flavor=m.flavor)
        except NamesError as exc:
            raise Refusal("marker", str(exc), exc.hint) from None
        if found_root is not None:
            old = roots_seen.setdefault(found_root[0], str(found_root[1]))
            if not names.one_path(old, str(found_root[1])):
                raise Refusal("same-root-name", f"{old} and {found_root[1]} are both the root +{found_root[0]}", f"put them one at a time, or give one another name: sfblob root OTHER {_quote(str(found_root[1]))}")
        if os.path.isdir(real):
            own_root = found_root
            count = 0
            if not _is_place(top):
                plan.complete.append(top)
            walk_root = names.long_path(real)
            for raw_dir, dirnames, filenames in os.walk(walk_root, onerror=_cannot_list):          # a folder that cannot be listed stops the put: skipping it would hide what it held
                dirpath = real + raw_dir[len(walk_root):]
                rel_dir = os.path.relpath(dirpath, real)
                here = top if rel_dir == "." else (f"{top}/{rel_dir.replace(os.sep, '/')}" if top else rel_dir.replace(os.sep, "/"))
                if raw_dir != walk_root and (os.path.islink(raw_dir) or is_link_or_junction(Path(raw_dir))):
                    plan.skipped.append(here)
                    if here in plan.complete:
                        plan.complete.remove(here)
                    dirnames[:] = []
                    continue
                if here and not (rel_dir == "." and _is_place(top)):
                    plan.folders[here] = os.stat(names.long_path(dirpath)).st_mtime_ns
                keep = []
                for d in sorted(dirnames):
                    full = os.path.join(dirpath, d)
                    sub = f"{here}/{d}" if here else d
                    if _excluded(patterns, sub[len(top) + 1:] if top else sub, sub, plan.matched):
                        plan.excluded.append(sub)
                        continue
                    _check_child(m, entry, here, d, full)
                    if os.path.islink(names.long_path(full)) or is_link_or_junction(Path(names.long_path(full))):
                        plan.skipped.append(sub)
                        continue
                    try:
                        inner = names.default_reader(PurePath(names.long_path(full)))
                        nested = names.parse_marker(inner) if inner is not None else None
                    except NamesError as exc:
                        raise Refusal("marker", f"{full}: {exc}", "fix or remove that .sfblob file; nothing was uploaded") from None
                    if inner is not None:
                        if nested is not None and (own_root is None or nested != own_root[0] or os.path.realpath(full) != str(own_root[1])):
                            plan.nested.append(f"{sub} is its own root +{nested}: put it separately")
                            plan.nested_at.append(sub)
                            continue
                    if own_root is None and top and names.one_path(full, home):          # two people who put one tree keep one name for each file so (check of W805)
                        plan.lines.append(f"{sub} is your home folder, whose files have shorter names in every other command: sfblob put {_quote(full)}   stores them under those")
                    keep.append(d)
                    if _is_place(top) and here == top:
                        plan.complete.append(sub)                       # a place's own folder is never complete: each subfolder is complete for itself (draft 12 section 5, rule 2)
                dirnames[:] = keep
                for f in sorted(filenames):
                    full = os.path.join(dirpath, f)
                    sub = f"{here}/{f}" if here else f
                    if names.fold(f) == names.MARKER:          # Windows and macOS read `.SFBLOB` as one too (W819)
                        if f != names.MARKER:
                            plan.lines.append(f"{sub}: left out, on Windows and macOS it is the marker of a root")
                        continue                                        # a root's marker belongs to this machine's folder: restoring it elsewhere would make that folder a root
                    if PARTIAL.fullmatch(f):
                        plan.lines.append(f"{sub}: left out, the temporary file of a `get` that was stopped or is running; if none is running, delete it")
                        continue
                    if _excluded(patterns, sub[len(top) + 1:] if top else sub, sub, plan.matched):
                        plan.excluded.append(sub)
                        continue
                    _check_child(m, entry, here, f, full)
                    if os.path.islink(names.long_path(full)) or is_link_or_junction(Path(names.long_path(full))):
                        plan.skipped.append(sub)
                        continue
                    st = os.stat(names.long_path(full))
                    if not stat.S_ISREG(st.st_mode):
                        plan.skipped.append(sub)                        # a pipe, a device, a socket: skipped and named (a pipe would hang the hash)
                        plan.special.add(sub)
                        continue
                    plan.bytes += st.st_size
                    plan.specs.append(FileSpec(sub, Path(names.long_path(full)), st.st_mtime_ns, bool(exec_bits and st.st_mode & stat.S_IXUSR)))
                    count += 1
            plan.lines.append(f"{t}: {top or '(home)'}  ({_n(count, 'file')})")
        else:
            st = os.stat(real)
            if not stat.S_ISREG(st.st_mode):
                raise Refusal("not-a-file", f"{t} is not a regular file or a folder", "name a file or a folder")
            if _excluded(patterns, os.path.basename(real), top, plan.matched):          # named and excluded: the exclude wins, and is said
                plan.excluded.append(top)
                continue
            if names.fold(os.path.basename(real)) == names.MARKER:          # restored elsewhere it makes that folder the root: the walk leaves it out too (W806)
                if len(typed) == 1:
                    raise Refusal("marker", f"{t} says which root this folder is on this computer, and is not stored", "put the other files; nothing was uploaded")
                plan.lines.append(f"{t}: left out, it says which root this folder is on this computer")
                continue
            plan.bytes += st.st_size
            plan.specs.append(FileSpec(top, Path(real), st.st_mtime_ns, bool(exec_bits and st.st_mode & stat.S_IXUSR)))
            plan.lines.append(f"{t}: {top}")
    seen: "dict[str, list[str]]" = {}
    fold = m.flavor == "windows"
    for path in (*(s.path for s in plan.specs), *plan.folders):
        same = seen.setdefault(names.fold(path) if fold else _nfc(path), [])
        clash = next((x for x in same if x != path and (not fold or names.one_on_windows(x, path))), None)
        if clash is not None:
            raise Refusal("name-clash", f"{clash} and {path} would have one stored name", "rename one of them; nothing was uploaded")
        same.append(path)
    return plan


def cmd_put(m: Machine, p: Printer, args: argparse.Namespace) -> int:
    sess = open_session(m, args.store)
    name, entry, store = sess.name, sess.entry, sess.store
    plan = _plan_put(m, entry, args.paths, args.exclude)
    for n in plan.nested:
        p.note(f"Note: {n}")
    for pattern in args.exclude or []:
        if pattern not in plan.matched:
            beside = " (a folder another --exclude leaves out is not looked into)" if len(args.exclude) > 1 else ""
            p.note(f"Note: --exclude {pattern!r} matched nothing, so it left nothing out; check the spelling{beside}")          # a Note: a nightly `put --exclude` is not a failed job; the put names what it left out (round 8, R5-5b)
    if plan.excluded:
        p.note(f"Note: left out by --exclude: {', '.join(plan.excluded[:5])}" + (f" and {len(plan.excluded) - 5} more" if len(plan.excluded) > 5 else ""))
    outside = sorted({s.path.split("/")[1] if s.path.count("/") else s.path for s in plan.specs if s.path.startswith("+abs/")})
    if outside:
        p.note("Note: some paths are in no root, so their names depend on this machine's layout (" + ", ".join("+abs/" + o for o in outside[:3]) + "); "
               "`sfblob root NAME FOLDER` names a folder the same on every machine")
    acc = require_write(store)                                          # before a dry run too: it must not predict a success the real run refuses
    if args.dry_run:
        store.would_make(known=sess.writer.saw_a_store())          # refuses what the put would: no store here any more, or a folder that may not become one
        p.line(f"store {name}: would put {_n(len(plan.specs), 'file')}")
        for ln in plan.lines:
            p.line(ln)
        p.result({"store": name, "files": len(plan.specs), "dry_run": True})
        return 0
    if not plan.specs and not plan.complete:
        raise Refusal("nothing", "there is nothing to put", "name a file or a folder with files in it")
    writer = sess.writer
    if acc.mine:
        warning = opening.quota_warning(store.client, plan.bytes)       # the quota that counts is the owner's
        if warning:
            p.note(warning)
    # each source is hashed once, from the cache where it cannot have changed (BACKLOG 11n): the "already there" check and the put share the answers
    hash_all = hashcache.hasher(m.cache_dir / hashcache.CACHE_NAME if m.cache_dir else None, bool(getattr(args, "rehash", False)), sha256_file)
    with progress.Heartbeat(p.progress) as beat:
        # Hashed before the store is read: a delete on another machine while a large folder was hashed was not seen, and "already there" was said of files that were in no view (W745)
        beat.set(f"reading {_n(len(plan.specs), 'file')}, {_size(plan.bytes)}")
        known = hash_all([sp.source for sp in plan.specs if sp.source is not None])
        try:
            st0 = writer.read_store()
        except (StoreError, SeafileAPIError) as exc:
            st0 = None
            if plan.complete:                                               # what this put hides is judged against that read: not judged is said
                p.note(f"Note: what the store holds could not be read first ({exc}), so files this put hides from the view are not named")
        if st0 is not None:
            view0 = st0.view_entries()
            incomplete = st0.unreadable_names() or bool(st0.missing_layers() or st0.lost_layers())
            if incomplete:          # the shortcut would call a file stored on the word of an older version of it
                p.note("Warning: the store view is incomplete, so this put stores what it was given instead of answering from the view. Run sfblob status")
            if not incomplete and store.marker and _already_there(view0, plan, known, st0.reading()[1]) and not _put_in_flight(store, st0) and _objects_listed(writer, st0, view0, plan, p.note):
                p.line(f"store {name}: already there: nothing new to store ({_n(len(plan.specs), 'file')}, {_size(plan.bytes)})")
                p.result({"store": name, "files": len(plan.specs), "bytes": plan.bytes, "already_there": True, "layer": None, "skipped": plan.skipped})
                return 0
            if not st0.layers and not st0.pending:
                old = _store_made_by_011(store)
                if old:
                    p.note(f"Note: this store was made by 0.11 ({old}): its objects have no names here yet, and this put is the first name; `sfblob upgrade` names them (nothing of theirs is lost or changed)")
            for w in (*_left_out_hidden(view0, plan, _volume_folds_case(m, [sp.source for sp in plan.specs])), *_hides(view0, plan)):
                p.note(f"Warning: {w}")
            try:                                                            # say whose version this put replaces (told, not blocked): two machines of one account stay silent, another account is named
                for w in replaced_versions(store, st0, plan.specs, _me(store), known=known):
                    p.note(f"Warning: {w}")
            except (StoreError, SeafileAPIError):
                pass
        beat.set(f"storing {_n(len(plan.specs), 'file')}")
        writer.status = beat.set
        try:
            writer.hasher = (lambda paths: {str(path): known[str(path)] if str(path) in known else hash_all([path])[str(path)] for path in paths}) if known else hash_all
            result = writer.put(plan.specs, complete=tuple(sorted(set(plan.complete))), skipped=tuple(plan.skipped), folders=plan.folders)
        except (SeafileConnectionError, StoreTransportError):
            full = _quota_full(store)
            if full:                                                        # a library over its quota cuts the upload: the server aborts the connection (measured), which is not a network fault
                raise Refusal("quota", f"the upload was cut and the library's quota looks full ({full})", "free space (sfblob delete PATH, then after its wait: sfblob free) or ask for more quota, then run the same command again; what was stored is kept", diagnosed=True) from None
            raise
        except SourceChanged as exc:
            if m.cache_dir and exc.source is not None:
                hashcache.forget(m.cache_dir / hashcache.CACHE_NAME, exc.source)          # or every later put would believe the same old hash (W818)
            raise Refusal("put", str(exc)) from None
        except (StoreError, SeafileAPIError) as exc:
            raise Refusal("put", str(exc)) from None
    if not result.stored:
        if result.outcome == "unknown":                       # nobody can tell whether it landed: that is "run it again", not "refused"
            raise Refusal("unknown", result.why or "it is not known whether the put was stored", "run the same command again: it says `already there` if it was", EXIT_TRANSPORT)
        raise Refusal("put", result.why or "the put was not stored", "run it again")
    total = plan.bytes
    for w in (*writer.notes, *result.notes):
        p.note(w)
    new_bytes = sum(writer.new_objects.values())
    p.line(f"store {name}: {_n(len(plan.specs), 'file')}, {_size(total)}" + (f" ({_size(new_bytes)} new)" if new_bytes < total else ""))
    for ln in plan.lines:
        p.line(ln)
    for sk in plan.skipped[:5]:
        p.note(f"Note: {sk} is " + ("not a regular file (a pipe, device or socket)" if sk in plan.special else "a symlink") + " and was skipped")
    if len(plan.skipped) > 5:
        p.note(f"Note: and {len(plan.skipped) - 5} more were skipped, as symlinks or as things that are not regular files")
    if result.hidden_by:
        p.note(f"Warning: the layer is stored, but a delete made while this put ran hides {_n(len(result.hidden_by), 'record')} of it: sfblob undo brings it back while its window is open (`sfblob ls --deleted`); after that, put it again")
    layer = result.layer.id if result.layer else ""
    p.line(f"layer {layer[:12]}   (the id of this put)")
    p.result({"store": name, "files": len(plan.specs), "bytes": total, "new_bytes": new_bytes, "layer": layer, "skipped": plan.skipped, "names": [s.path for s in plan.specs]})
    return 0
