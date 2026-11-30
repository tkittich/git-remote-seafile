"""The commands of the overlay store (BLOB_FOR_A_PERSON.md section 3, draft 12; names: BLOB_NAMES.md).  **First slice: ``init``, ``root``, ``put``, ``get``, ``ls``**: what ``put X`` then ``get X`` needs.
``delete``, ``undo``, ``status``, ``config`` and ``verify`` follow (they write delete and undo records and read the housekeeper's state).

It is **not yet the default** ``sfblob``: 0.11's verbs keep their meaning in ``cli.py`` until the release switches (the new verbs replace ``put``/``get``/``ls``/``status`` and the 0.11 ones move under ``raw``).
It is reachable as ``python -m git_remote_seafile.blob.overlay_cli`` and every effect on the machine goes through a ``Machine`` (home, shell flavor, config folder, how a store is opened), so the
tests run the real commands on the stub with no network and no real home folder.

Refusals are ``Refusal(code, reason, hint, exit_code)``: plain output is ``Error: <reason>`` and ``Hint: <hint>`` (the hint is a command that works), ``--json`` is one document with ``"schema": 1``
and ``"ok": false``.  Exit codes: 0 done, 1 a refusal, 2 a usage error, 4 a part of a ``get`` could not be restored."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import stat
import sys
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Any, TextIO

from ..client import SeafileAPIError
from . import names, recover, refs
from .names import Flavor, NamesError
from .overlay_put import FileSpec, OverlayWriter
from .store import Store, StoreError
from .tree import is_link_or_junction

CONFIG_FILE = "overlay.json"
EXIT_REFUSED, EXIT_USAGE, EXIT_PARTIAL = 1, 2, 4


class Refusal(Exception):
    """Something this command will not do, with the command that works.  ``code`` is a short stable word for scripts."""

    def __init__(self, code: str, reason: str, hint: str = "", exit_code: int = EXIT_REFUSED) -> None:
        super().__init__(reason)
        self.code, self.reason, self.hint, self.exit_code = code, reason, hint, exit_code


class Printer:
    """The one place output is made: plain lines, or (``--json``) one document."""

    def __init__(self, as_json: bool, out: TextIO, err: TextIO) -> None:
        self.json, self.out, self.err = as_json, out, err
        self.lines: "list[str]" = []

    def line(self, text: str) -> None:
        if not self.json:
            self.out.write(text + "\n")
        self.lines.append(text)

    def note(self, text: str) -> None:
        if not self.json:
            self.err.write(text + "\n")

    def result(self, payload: "dict[str, Any]") -> None:
        if self.json:
            self.out.write(json.dumps({"schema": 1, "ok": True, **payload}, sort_keys=True) + "\n")

    def refusal(self, r: Refusal) -> None:
        if self.json:
            self.out.write(json.dumps({"schema": 1, "ok": False, "code": r.code, "reason": r.reason, "hint": r.hint}, sort_keys=True) + "\n")
        else:
            self.err.write(f"Error: {r.reason}\n" + (f"Hint: {r.hint}\n" if r.hint else ""))


@dataclass
class Machine:
    """What the commands need from this machine; the tests build one over temporary folders and the stub."""

    home: str
    config_dir: Path
    cache_dir: "Path | None" = None
    flavor: Flavor = "windows" if os.name == "nt" else "posix"
    cwd: "Callable[[], str]" = field(default=os.getcwd)
    env: "dict[str, str]" = field(default_factory=lambda: dict(os.environ))
    label: str = field(default_factory=socket.gethostname)
    open_store: "Callable[[str], Store] | None" = None            # address -> Store; ``None``: the 0.11 opener (a real server)
    account: "Callable[[Store], str] | None" = None               # the Seafile account of the token, for a shared store's handle
    now: "Callable[[], float] | None" = None
    wsl_mounts: "dict[str, str] | None" = None

    @property
    def roots(self) -> "names.Roots":
        return names.Roots(self.config_dir / "roots.json")

    def realpath(self, path: str) -> str:
        return os.path.realpath(path)


# ---- the machine's list of stores ---------------------------------------------------------------------------------------------------------------------
def _load(m: Machine) -> "dict[str, Any]":
    try:
        data = json.loads((m.config_dir / CONFIG_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"v": 1, "stores": {}}
    return data if isinstance(data, dict) and isinstance(data.get("stores"), dict) else {"v": 1, "stores": {}}


def _save(m: Machine, data: "dict[str, Any]") -> None:
    m.config_dir.mkdir(parents=True, exist_ok=True)
    tmp = m.config_dir / (CONFIG_FILE + ".tmp")
    tmp.write_text(json.dumps(data, sort_keys=True, indent=1), encoding="utf-8", newline="\n")
    os.replace(tmp, m.config_dir / CONFIG_FILE)


def _open(m: Machine, address: str) -> Store:
    if m.open_store is not None:
        return m.open_store(address)
    from . import cli
    try:
        return cli.open_store(address, str(m.cache_dir) if m.cache_dir else None)
    except cli.UsageError as exc:
        raise Refusal("bad-address", str(exc), "sfblob init seafile://LIBRARY/FOLDER") from None


def pick_store(m: Machine, given: "str | None") -> "tuple[str, dict[str, Any], Store]":
    stores = _load(m)["stores"]
    name = given or m.env.get("SFBLOB_STORE") or (next(iter(stores)) if len(stores) == 1 else None)
    if name is None:
        if not stores:
            raise Refusal("no-store", "no store is set up on this machine", "sfblob init seafile://LIBRARY/FOLDER")
        raise Refusal("which-store", "which store?", " or ".join(f"--store {n}" for n in sorted(stores)))
    if name not in stores:
        raise Refusal("unknown-store", f"no store named {name!r} on this machine", "sfblob init seafile://LIBRARY/FOLDER" if not stores else "use one of: " + ", ".join(sorted(stores)))
    return name, stores[name], _open(m, stores[name]["address"])


def _writer(m: Machine, store: Store) -> OverlayWriter:
    kw: "dict[str, Any]" = {}
    if m.now is not None:
        kw["now"] = m.now
    return OverlayWriter(store, m.label, **kw)


def _user(entry: "dict[str, Any]") -> "str | None":
    return entry.get("user") if entry.get("shared") else None


def _name_of(m: Machine, entry: "dict[str, Any]", real: str) -> str:
    try:
        return names.name_of(real, flavor=m.flavor, home=m.realpath(m.home), user=_user(entry), wsl_mounts=m.wsl_mounts)
    except NamesError as exc:
        raise Refusal("name", str(exc), exc.hint) from None


# ---- init ---------------------------------------------------------------------------------------------------------------------------------------------
def cmd_init(m: Machine, p: Printer, args: argparse.Namespace) -> int:
    if not args.address:
        raise Refusal("no-address", "init needs the store's address", "sfblob init seafile://LIBRARY/FOLDER")
    from ..url import parse_seafile_url
    try:
        parsed = parse_seafile_url(args.address)
    except ValueError as exc:
        raise Refusal("bad-address", f"not a seafile:// address: {exc}", "sfblob init seafile://LIBRARY/FOLDER") from None
    store = _open(m, args.address)
    store.check_root(create=True)
    data = _load(m)
    stores = data["stores"]
    for n, e in stores.items():
        if e["address"] == args.address:
            p.line(f"store {n} is already set up here ({args.address})")
            p.result({"store": n, "created": False})
            return 0
    base = parsed.library_name
    name = base if base not in stores else f"{base}-{parsed.repo_path.strip('/').replace('/', '-') or 'store'}"
    entry: "dict[str, Any]" = {"address": args.address, "shared": bool(args.shared)}
    if args.shared:
        if m.account is None:
            raise Refusal("no-account", "cannot tell which Seafile account this is", "sfblob init ADDRESS (without --shared) for a store you own alone")
        entry["user"] = names.user_handle(m.account(store), {e.get("user") for e in stores.values() if e.get("user")})
    stores[name] = entry
    _save(m, data)
    home = m.realpath(m.home)
    named = f"+u/{entry['user']}/..." if entry.get("shared") else "their own path"
    p.line(f"store {name}: files under {home} are named from there ({named})" if not entry.get("shared") else f"store {name} (shared): your files are named +u/{entry['user']}/...")
    p.result({"store": name, "created": True, "shared": bool(entry["shared"]), "user": entry.get("user")})
    return 0


# ---- root ---------------------------------------------------------------------------------------------------------------------------------------------
def cmd_root(m: Machine, p: Printer, args: argparse.Namespace) -> int:
    if args.remove:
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
        raise Refusal("root", str(exc), exc.hint) from None
    p.result({"root": args.name, "folder": folder, "dry_run": bool(args.dry_run)})
    return 0


# ---- put ----------------------------------------------------------------------------------------------------------------------------------------------
@dataclass
class _Plan:
    specs: "list[FileSpec]" = field(default_factory=list)
    complete: "list[str]" = field(default_factory=list)
    lines: "list[str]" = field(default_factory=list)
    skipped: "list[str]" = field(default_factory=list)
    nested: "list[str]" = field(default_factory=list)


def _is_place(name: str) -> bool:
    """A name that is a place (home, a root, ``+abs/e``, ``+u/alice``): its own folder is never complete (draft 12 section 5, rule 2)."""
    parts = name.split("/") if name else []
    return not parts or (parts[0].startswith("+") and anchor_len(parts) == len(parts))


def anchor_len(parts: "list[str]") -> int:
    return names.anchor_length(parts)


def _plan_put(m: Machine, entry: "dict[str, Any]", typed: "list[str]") -> _Plan:
    plan = _Plan()
    missing = [t for t in typed if not os.path.lexists(os.path.join(m.cwd(), t))]
    if missing:
        raise Refusal("missing", f"{missing[0]} does not exist" + (f" (and {len(missing) - 1} more)" if len(missing) > 1 else ""), "check the path; nothing was uploaded")
    exec_bits = m.flavor == "posix"
    for t in typed:
        path = os.path.join(m.cwd(), t)
        if os.path.islink(path) or is_link_or_junction(Path(path)):
            target = os.path.realpath(path)
            raise Refusal("symlink", f"{t} is a symlink to {target}", f"sfblob put {target}")
        real = m.realpath(path)
        top = _name_of(m, entry, real)
        if os.path.isdir(real):
            own_root = names.root_of(real, flavor=m.flavor)
            count = 0
            if not _is_place(top):
                plan.complete.append(top)
            for dirpath, dirnames, filenames in os.walk(real):
                rel_dir = os.path.relpath(dirpath, real)
                here = top if rel_dir == "." else (f"{top}/{rel_dir.replace(os.sep, '/')}" if top else rel_dir.replace(os.sep, "/"))
                keep = []
                for d in sorted(dirnames):
                    full = os.path.join(dirpath, d)
                    sub = f"{here}/{d}" if here else d
                    if os.path.islink(full) or is_link_or_junction(Path(full)):
                        plan.skipped.append(sub)
                        continue
                    inner = names.default_reader(PurePath(full))
                    if inner is not None:
                        try:
                            nested = names.parse_marker(inner)
                        except NamesError:
                            nested = None
                        if nested is not None and (own_root is None or nested != own_root[0] or os.path.realpath(full) != str(own_root[1])):
                            plan.nested.append(f"{sub} is its own root +{nested}: put it separately")
                            continue
                    keep.append(d)
                    if _is_place(top) and here == top:
                        plan.complete.append(sub)                       # a place's own folder is never complete: each subfolder is complete for itself (draft 12 section 5, rule 2)
                dirnames[:] = keep
                for f in sorted(filenames):
                    full = os.path.join(dirpath, f)
                    sub = f"{here}/{f}" if here else f
                    if os.path.islink(full) or is_link_or_junction(Path(full)):
                        plan.skipped.append(sub)
                        continue
                    st = os.stat(full)
                    plan.specs.append(FileSpec(sub, Path(full), st.st_mtime_ns, bool(exec_bits and st.st_mode & stat.S_IXUSR)))
                    count += 1
            plan.lines.append(f"{t}: {top or '(home)'}  ({count} files)")
        else:
            st = os.stat(real)
            plan.specs.append(FileSpec(top, Path(real), st.st_mtime_ns, bool(exec_bits and st.st_mode & stat.S_IXUSR)))
            plan.lines.append(f"{t}: {top}")
    seen: "dict[str, str]" = {}
    fold = m.flavor == "windows"
    for s in plan.specs:
        key = unicodedata.normalize("NFC", s.path)
        key = key.casefold() if fold else key
        if key in seen and seen[key] != s.path:
            raise Refusal("name-clash", f"{seen[key]} and {s.path} would have one stored name", "rename one of them; nothing was uploaded")
        seen[key] = s.path
    return plan


def cmd_put(m: Machine, p: Printer, args: argparse.Namespace) -> int:
    name, entry, store = pick_store(m, args.store)
    plan = _plan_put(m, entry, args.paths)
    for n in plan.nested:
        p.note(f"Note: {n}")
    outside = sorted({s.path.split("/")[1] if s.path.count("/") else s.path for s in plan.specs if s.path.startswith("+abs/")})
    if outside:
        p.note("Note: some paths are in no root, so their names depend on this machine's layout (" + ", ".join("+abs/" + o for o in outside[:3]) + "); "
               "`sfblob root NAME FOLDER` names a folder the same on every machine")
    if args.dry_run:
        p.line(f"store {name}: would put {len(plan.specs)} files")
        for ln in plan.lines:
            p.line(ln)
        p.result({"store": name, "files": len(plan.specs), "dry_run": True})
        return 0
    if not plan.specs and not plan.complete:
        raise Refusal("nothing", "there is nothing to put", "name a file or a folder with files in it")
    try:
        result = _writer(m, store).put(plan.specs, complete=tuple(sorted(set(plan.complete))))
    except (StoreError, SeafileAPIError) as exc:
        raise Refusal("put", str(exc)) from None
    if not result.stored:
        raise Refusal("put", result.why or "the put was not stored", "run it again")
    total = sum(s.source.stat().st_size for s in plan.specs)
    p.line(f"store {name}: {len(plan.specs)} files, {total} bytes")
    for ln in plan.lines:
        p.line(ln)
    for sk in plan.skipped[:5]:
        p.note(f"Note: {sk} is a symlink and was skipped")
    layer = result.layer.id if result.layer else ""
    p.line(f"layer {layer}")
    p.result({"store": name, "files": len(plan.specs), "bytes": total, "layer": layer, "skipped": plan.skipped, "names": [s.path for s in plan.specs]})
    return 0


# ---- reading a name -----------------------------------------------------------------------------------------------------------------------------------
@dataclass
class _Target:
    typed: str
    name: str
    route: str                                  # "path" or "name"
    base: "str | None"                          # the typed absolute path (route "path")
    contents: bool = False


def _under(view: "dict[str, Any]", name: str) -> "list[str]":
    """The stored paths that are *name* or below it (``""`` is the whole store)."""
    if name == "":
        return sorted(view)
    pre = name + "/"
    return sorted(p for p in view if p == name or p.startswith(pre))


def _resolve(m: Machine, entry: "dict[str, Any]", view: "dict[str, Any]", typed: str) -> _Target:
    contents = typed.endswith("/") or typed.endswith("\\") or typed == "."
    trimmed = typed.rstrip("/\\") if typed not in ("/", "\\") else ""
    absolute = m.realpath(os.path.join(m.cwd(), typed))
    try:
        as_path = names.name_of(absolute, flavor=m.flavor, home=m.realpath(m.home), user=_user(entry), wsl_mounts=m.wsl_mounts)
    except NamesError:
        as_path = None
    if as_path is not None and typed not in ("/",) and _under(view, as_path) and not (typed.startswith("+") and not os.path.exists(absolute)):
        return _Target(typed, as_path, "path", absolute, contents)
    nm = trimmed.replace("\\", "/")
    if entry.get("shared") and not nm.startswith("+") and nm:
        nm = f"+u/{entry['user']}/{nm}"
    if nm == "" and typed in ("/", "\\"):
        return _Target(typed, "", "name", None, True)
    if _under(view, nm):
        return _Target(typed, nm, "name", None, contents)
    raise Refusal("not-found", f"{typed} is not in the store", "sfblob ls   (lists what is stored; `sfblob ls TEXT` searches names)")


def _restore_rel(stored: str, name: str, contents: bool) -> "list[str]":
    if name == "":
        return stored.split("/")
    return names.relative_to_leaf(stored, name, contents=contents)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _rescue(store: Store, sha: str) -> bool:
    """Bring an object back from its tombstone (housekeeping quarantined it and a layer still names it): ``get`` and ``verify`` rename back before they read."""
    folder = f"{store.root}/blobs/{sha[:2]}"
    listing = store._listing(folder, fresh=True)
    if listing is None:
        return False
    entries = {str(e.get("name")): e for e in listing.entries}
    for n, e in sorted(entries.items()):
        mt = recover.TOMBSTONE.match(n)
        if mt and mt.group(1) == sha and sha not in entries:
            rec = recover.Recovery()
            try:
                recover._rename_back(store, folder, n, sha, e, rec)
            except (StoreError, SeafileAPIError):
                return False
            return sha in rec.renamed_back
    return False


def cmd_get(m: Machine, p: Printer, args: argparse.Namespace) -> int:
    name, entry, store = pick_store(m, args.store)
    st = _writer(m, store).read_store()
    view = st.view_entries()
    flavor = m.flavor
    home = m.realpath(m.home)
    restored = skipped = failed = 0
    total = 0
    problems: "list[str]" = []
    results: "list[dict[str, Any]]" = []
    for typed in args.paths:
        tgt = _resolve(m, entry, view, typed)
        p.line(f"{typed}: used as a {'path' if tgt.route == 'path' else 'stored name'} ({tgt.name or 'the whole store'})")
        place: "PurePath | None" = None
        if tgt.route == "name" and not args.output:
            try:
                place = names.own_place(tgt.name, flavor=flavor, home=home, user=_user(entry), roots=m.roots.load())
            except NamesError as exc:
                raise Refusal("name", str(exc), exc.hint) from None
            if place is None:
                first = tgt.name.split("/")[0]
                if first.startswith("+") and first not in ("+abs", "+u"):
                    raise Refusal("unknown-root", f"this machine has no folder for {first}", f"sfblob root {first[1:]} FOLDER   or   sfblob get {tgt.typed} -o DIR")
                raise Refusal("needs-output", f"{tgt.name} is a name from outside your own place: it is not written anywhere by itself", f"sfblob get {tgt.typed} -o DIR")
        for stored in _under(view, tgt.name):
            h, size, mtime_ns, executable = view[stored]
            try:
                if tgt.route == "path":
                    rest = stored[len(tgt.name):].lstrip("/").split("/") if stored != tgt.name else []
                    dest_root = tgt.base or ""
                    target = names.restore_path(rest, dest_root, flavor) if rest else _pure(flavor)(dest_root)
                elif args.output:
                    dest_root = m.realpath(os.path.join(m.cwd(), args.output))
                    target = names.restore_path(_restore_rel(stored, tgt.name, tgt.contents), dest_root, flavor)
                else:
                    assert place is not None
                    rest = stored[len(tgt.name):].lstrip("/").split("/") if stored != tgt.name else []
                    dest_root = str(place)
                    target = names.restore_path(rest, dest_root, flavor) if rest else place
                    # a file name restored into its own place: the place of the whole name is the file itself
            except NamesError as exc:
                problems.append(f"{stored}: {exc}")
                failed += 1
                continue
            tpath = Path(str(target))
            line = f"restoring {stored} -> {tpath}"
            if args.dry_run:
                p.line("would " + line)
                continue
            if tpath.exists() or tpath.is_symlink():
                if tpath.is_file() and not tpath.is_symlink() and _sha256(tpath) == h and not args.overwrite:
                    skipped += 1
                    results.append({"path": stored, "to": str(tpath), "status": "already there"})
                    continue
                if not args.overwrite:
                    problems.append(f"{tpath}: skipped, differs (--overwrite replaces it, -o DIR puts the copy elsewhere)")
                    failed += 1
                    results.append({"path": stored, "to": str(tpath), "status": "skipped, differs"})
                    continue
                try:
                    tpath.unlink()
                except OSError as exc:
                    problems.append(f"{tpath}: {exc}")
                    failed += 1
                    continue
            try:
                tpath.parent.mkdir(parents=True, exist_ok=True)
                names.ensure_contained(dest_root if dest_root else str(tpath.parent), str(tpath))
                ref = refs.full(f"sha256:{h}")
                try:
                    store.get_to(ref, tpath)
                except StoreError as exc:
                    if "not in the store" in str(exc) and _rescue(store, h):
                        p.note(f"Note: {stored}: housekeeping had quarantined the object; it was brought back")
                        store.get_to(ref, tpath)
                    else:
                        raise
                os.utime(tpath, ns=(mtime_ns, mtime_ns))
                if executable and flavor == "posix":
                    tpath.chmod(tpath.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            except (NamesError, StoreError, OSError, SeafileAPIError) as exc:
                problems.append(f"{stored}: {exc}")
                failed += 1
                results.append({"path": stored, "to": str(tpath), "status": "failed"})
                continue
            p.line(line)
            restored += 1
            total += size
            results.append({"path": stored, "to": str(tpath), "status": "restored"})
    for pr in problems:
        p.note(f"Skipped: {pr}")
    if not args.dry_run:
        p.line(f"proved {restored} files, {total} bytes" + (f"; {skipped} already there" if skipped else "") + (f"; {failed} not restored" if failed else ""))
    p.result({"store": name, "restored": restored, "already_there": skipped, "failed": failed, "bytes": total, "files": results})
    return EXIT_PARTIAL if failed else 0


def _pure(flavor: Flavor) -> "type[PurePath]":
    return names._pure(flavor)


# ---- ls -----------------------------------------------------------------------------------------------------------------------------------------------
def cmd_ls(m: Machine, p: Printer, args: argparse.Namespace) -> int:
    name, entry, store = pick_store(m, args.store)
    view = _writer(m, store).read_store().view_entries()
    typed = args.path or "."
    if typed in ("/", "\\"):
        base = ""
    else:
        try:
            tgt = _resolve(m, entry, view, typed)
            base = tgt.name
        except Refusal:
            hits = sorted(x for x in view if typed.lower() in x.lower())
            if not hits:
                raise
            p.line(f"no path {typed}; names containing it:")
            for h in hits[:200]:
                p.line(h)
            p.result({"store": name, "matched": hits[:200]})
            return 0
    kids: "dict[str, str]" = {}
    pre = base + "/" if base else ""
    if base and base in view:
        h, size, mtime_ns, _x = view[base]
        p.line(f"{base}  {size} bytes")
        p.result({"store": name, "entries": [base]})
        return 0
    for stored in view:
        if stored.startswith(pre):
            rest = stored[len(pre):]
            first, _, tail = rest.partition("/")
            kids[first] = "dir" if tail else f"{view[stored][1]} bytes"
    for k in sorted(kids):
        p.line(f"{k}/" if kids[k] == "dir" else f"{k}  {kids[k]}")
    p.result({"store": name, "entries": sorted(kids)})
    return 0


# ---- main ---------------------------------------------------------------------------------------------------------------------------------------------
def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="sfblob", description="Store files and get them back.")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--store", metavar="NAME", default=None)
    common.add_argument("--json", action="store_true")
    common.add_argument("--dry-run", action="store_true")
    sub = ap.add_subparsers(dest="verb", required=True)
    a = sub.add_parser("init", parents=[common], help="set up a store on this machine")
    a.add_argument("address", nargs="?")
    a.add_argument("--shared", action="store_true")
    a = sub.add_parser("root", parents=[common], help="make a folder a root: one name on every machine")
    a.add_argument("name")
    a.add_argument("folder", nargs="?")
    a.add_argument("--remove", action="store_true")
    a = sub.add_parser("put", parents=[common], help="store files and folders")
    a.add_argument("paths", nargs="+")
    a = sub.add_parser("get", parents=[common], help="restore what you put")
    a.add_argument("paths", nargs="+")
    a.add_argument("-o", "--output", metavar="DIR", default=None)
    a.add_argument("--overwrite", action="store_true")
    a = sub.add_parser("ls", parents=[common], help="list what is stored")
    a.add_argument("path", nargs="?")
    return ap


VERBS = {"init": cmd_init, "root": cmd_root, "put": cmd_put, "get": cmd_get, "ls": cmd_ls}


def run(argv: "list[str]", m: Machine, out: "TextIO | None" = None, err: "TextIO | None" = None) -> int:
    out, err = out or sys.stdout, err or sys.stderr
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return EXIT_USAGE if exc.code else 0
    p = Printer(bool(args.json), out, err)
    try:
        return VERBS[args.verb](m, p, args)
    except Refusal as r:
        p.refusal(r)
        return r.exit_code
    except (StoreError, SeafileAPIError) as exc:
        p.refusal(Refusal("store", str(exc)))
        return EXIT_REFUSED


def main(argv: "list[str] | None" = None) -> int:
    home = str(Path.home())
    cfg = Path(os.environ.get("XDG_CONFIG_HOME") or (os.environ.get("APPDATA") if os.name == "nt" else None) or Path(home) / ".config") / "sfblob"
    return run(list(sys.argv[1:] if argv is None else argv), Machine(home=home, config_dir=cfg))


if __name__ == "__main__":
    raise SystemExit(main())
