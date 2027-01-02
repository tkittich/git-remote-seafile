"""``get`` and ``ls``."""

from __future__ import annotations

import argparse
import functools
import os
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Any


from .. import still
from ..client import SeafileAPIError, SeafileConnectionError
from ..git_util import delete_scratch, drop_leftovers, PARTIAL, with_execute_bits
from . import names, overlay_ops, placement, recover, refs
from . import overlay as ov
from .names import NamesError
from .overlay_session import (CONFIG_FILE, EXIT_REFUSED, Access, Refusal, Session, _n, library_access, load_config, open_address, open_session, read_warning,  # noqa: F401
                              require_write, session_of)
from .store import DestinationExists, NotInStore, NotWritten, ReadBackMismatch, Store, StoreError, StoreTransportError
from .names import is_link_or_junction
from .cli_common import (EXIT_PARTIAL, EXIT_TRANSPORT, Machine, Printer, another_answers, as_typed, by_a_short_name, _candidates, _pure, _quote, _sha256, _size, deleted_since, layers_at, reading_at, say_deleted_since, _what, _who_wrote)


# ---- reading a name -----------------------------------------------------------------------------------------------------------------------------------
@dataclass
class _Target:
    typed: str
    name: str
    route: str                                  # "path" or "name"
    base: "str | None"                          # the typed absolute path (route "path")
    contents: bool = False
    other: str = ""                             # what Windows opens for the stored name, when that is another file (``a.txt`` for ``a.txt.``, a long name for ``LONGFI~1.TXT``)
    top: bool = False                           # ``/``: the whole store, every form (``""`` otherwise means home: the names that do not start with ``+``)


def paths_under(view: "dict[str, Any]", name: str, home: bool = True) -> "list[str]":
    """The stored paths that are *name* or below it.  ``""`` is **home** (every name that does not start with ``+``) unless *home* is false, which is the whole store (``/``)."""
    if name == "":
        return sorted(p for p in view if not (home and p.startswith("+")))
    pre = name + "/"
    return sorted(p for p in view if p == name or p.startswith(pre))


def _resolve(m: Machine, entry: "dict[str, Any]", view: "dict[str, Any]", typed: str, at: "str | None" = None, gone: "Sequence[str]" = ()) -> _Target:
    contents = typed.endswith("/") or typed.endswith("\\") or typed == "."
    trimmed = typed.rstrip("/\\") if typed not in ("/", "\\") else ""
    full, other = os.path.join(m.cwd(), typed), ""
    as_path: "str | None" = None
    absolute = m.realpath(full)
    try:
        as_path = names.name_of(absolute, flavor=m.flavor, home=m.realpath(m.home), wsl_mounts=m.wsl_mounts)
        spelled = as_typed(m, typed, as_path)
        if spelled is not None and paths_under(view, spelled):
            other = "" if names.fold(spelled) == names.fold(as_path) else absolute
            as_path = spelled          # stored as it is typed: the disk's spelling may be another stored file's name (``docs/A.txt`` beside ``docs/a.txt``, W713)
        elif another_answers(m, typed, as_path):          # not stored, and the disk's answer is the file beside it
            as_path = None
    except NamesError:
        as_path = None
    if as_path is not None and typed not in ("/",) and paths_under(view, as_path) and not (typed.startswith("+") and not os.path.exists(absolute)):
        if m.flavor == "windows" and any(part[-1:] in (".", " ") for part in as_path.split("/")):          # nothing there yet: the write itself drops the dot
            other = other or os.sep.join(part.rstrip(". ") or part for part in absolute.split(os.sep))
        return _Target(typed, as_path, "path", absolute, contents, other)
    nm = trimmed.replace("\\", "/")
    if nm == "" and typed in ("/", "\\"):
        return _Target(typed, "", "name", None, True, top=True)
    if paths_under(view, nm) and not (as_path and paths_under(dict.fromkeys(gone), as_path)):          # the file of this place was deleted since: another of that name is not it
        return _Target(typed, nm, "name", None, contents)
    if gone and any(paths_under(dict.fromkeys(gone), word) for word in (as_path, nm) if word):
        raise Refusal("deleted-since", f"{typed} was in the store as of {at} and was deleted since: `sfblob ls --deleted` lists what `sfblob undo` can still bring back", "sfblob ls --deleted")
    raise Refusal("not-found", f"{typed} is not in the store" + (f" as it was at {at}" if at else ""), f"sfblob ls {_quote(typed.rstrip('/').rstrip(chr(92)))}   (searches the names for it; `sfblob ls` lists what is stored)")


def _one_entry(a: str, b: str) -> bool:
    """Whether two paths are one entry of one folder.  A link is not followed: the link is the entry."""
    try:
        return names.fold(os.path.basename(a)) == names.fold(os.path.basename(b)) and os.path.samefile(os.path.dirname(a), os.path.dirname(b)) and os.path.samestat(os.lstat(a), os.lstat(b))
    except OSError:
        return False


def _typed_place(m: Machine, tgt: _Target) -> str:
    return os.path.join(m.cwd(), tgt.typed.rstrip("/\\"))


def _two_files(m: Machine, tgt: _Target) -> "tuple[bool, tuple[PurePath, list[str]] | None]":
    """Whether the typed word names one file in the current folder and another in the store, and the stored one's own place here."""
    typed = _typed_place(m, tgt)
    if tgt.route != "name" or tgt.top or not os.path.lexists(typed):
        return False, None
    try:
        own = names.own_base(tgt.name, flavor=m.flavor, home=m.realpath(m.home), roots=m.roots.load())
    except NamesError:
        own = None
    return not (own is not None and _one_entry(typed, str(own[0].joinpath(*own[1])))), own          # its own place: a link there now, or a name whose case changed


def _lands_on_the_typed_file(m: Machine, tgt: _Target, output: str) -> bool:
    """Whether ``-o`` *output* puts what *tgt* names in the place of the file or folder typed: ``get x -o .`` in a folder with an ``x`` of its own (W595)."""
    out = m.realpath(m.typed(output, to_write=True))
    into = os.path.isdir(out) or output.endswith(("/", "\\"))
    return _one_entry(_typed_place(m, tgt), os.path.join(out, tgt.name.split("/")[-1]) if into and not tgt.contents else out)


def require_the_long_name(m: Machine, tgt: _Target) -> None:
    if tgt.route == "path" and by_a_short_name(m, tgt.typed, tgt.name):
        raise Refusal("short-name", f"{tgt.typed} is a short name of {tgt.name}; nothing was changed", "type the long name")


def require_not_another_file(m: Machine, tgt: _Target) -> None:
    """For a command that replaces or hides: a word that names a file in the current folder and, only because that one is not stored, was taken for a stored name
    means one file to the person and another to the store.  ``get x --overwrite`` replaced the ``x`` under home, ``delete x`` hid it (W580)."""
    require_the_long_name(m, tgt)
    two, own = _two_files(m, tgt)
    if not two:
        return
    where = f"run the command in {_quote(str(own[0]))}, for {_quote(tgt.typed)} alone" if own is not None else "run it in a folder that has nothing of that name"
    raise Refusal("two-files", f"{tgt.typed} here is not in the store, and the store has another file or folder of that name ({tgt.name}); nothing was changed", f"for the stored one, {where}")


def _restore_rel(stored: str, name: str, contents: bool) -> "list[str]":
    if name == "":
        return stored.split("/")
    return names.relative_to_leaf(stored, name, contents=contents)


#: what works for a name that Windows reads as another
ELSEWHERE = "a file goes under another name with 'sfblob get NAME -o FILE', what is in a folder with 'sfblob get NAME/ -o DIR'"


def _destination(m: Machine, entry: "dict[str, Any]", tgt: "_Target", args: argparse.Namespace, stored: str, single: bool,
                 own: "tuple[PurePath, list[str]] | None") -> "tuple[str, PurePath]":
    """**The one place a ``get`` decides where a file goes**: ``(safe root, target)`` for the typed path, a typed name (into this machine's own place) and ``-o DIR`` / ``-o FILE``
    alike.  Every component of what is below the root passes ``names.restore_path``; the root is where the person said, or home, or the folder of a known root, never a link-resolved parent."""
    flavor = m.flavor
    suffix = stored.split("/") if tgt.name == "" else ([] if stored == tgt.name else stored[len(tgt.name):].lstrip("/").split("/"))
    if args.output:
        out = m.realpath(m.typed(args.output, to_write=True))
        if single and len(args.paths) == 1 and not os.path.isdir(out) and not args.output.endswith(("/", "\\")):         # ``-o FILE``: this one file under the name the person gives it
            names.check_leaf(os.path.basename(out), flavor)
            return os.path.dirname(out), _pure(flavor)(out)
        rel = stored.split("/") if tgt.top else _restore_rel(stored, tgt.name, tgt.contents)
        return out, names.restore_path(rel, out, flavor)
    if tgt.other:
        raise NamesError(f"Windows takes that name for {tgt.other}, so nothing is written there: {ELSEWHERE}")
    if tgt.route == "path":
        base = tgt.base or ""
        if stored == tgt.name:                                                                        # one file typed by its path: its own folder is the root
            names.check_leaf(os.path.basename(base), flavor)
            return os.path.dirname(base), _pure(flavor)(base)
        return base, names.restore_path(suffix, base, flavor)
    assert own is not None
    base_dir, rest = own
    return str(base_dir), names.restore_path([*rest, *suffix], str(base_dir), flavor)


def _or_rescued(store: Store, p: Printer, what: str, h: str, size: "int | None", read: "Callable[[], object]") -> None:
    """*read* the object *h*; when it is not there, or is there and damaged, bring it back from the copies set aside or the library's trash and read it again.  **Every
    reader of an object goes through this**: ``cat``, ``-o -`` and ``get sha256:`` did not, and said "not in the store" of a file ``get`` restores (W579)."""
    try:
        read()
    except (NotInStore, ReadBackMismatch) as exc:          # not there, or read and not the object; a disk that is full here says nothing about it
        damaged = isinstance(exc, ReadBackMismatch)
        if not recover.rescue(store, h, size, damaged=damaged):
            raise
        p.note(f"Note: {what}: " + ("the stored file was damaged; a whole copy that had been set aside took its place" if damaged else "the object had been set aside to be freed; it was brought back"))
        read()


def _fetch(store: Store, p: Printer, stored: str, h: str, tpath: Path, overwrite: bool, size: "int | None" = None, finish: "Callable[[Path], None] | None" = None) -> None:
    """Download and prove *h* into *tpath*.  An existing file is replaced **only after** the new one is proved (``--overwrite`` used to unlink first and lose the file when the download failed)."""
    ref = refs.full(f"sha256:{h}")
    drop_leftovers(tpath.parent, PARTIAL)
    dest = tpath
    if overwrite and (tpath.exists() or tpath.is_symlink()):
        dest = tpath.with_name(f".sfblob-new-{os.urandom(6).hex()}")

    def read() -> None:
        try:
            store.get_to(ref, dest, size=size, finish=finish)
        except StoreError as exc:
            if size is None or isinstance(exc, (StoreTransportError, NotInStore, DestinationExists, NotWritten)):
                raise
            store.get_to(ref, dest, finish=finish)                     # the layer's size may be wrong: ask the server's, the bytes are hashed either way

    try:
        _or_rescued(store, p, stored, h, size, read)
        if dest != tpath:
            os.replace(dest, tpath)
    finally:
        if dest != tpath:
            delete_scratch(dest)


def _prefetch_small(m: Machine, entry: "dict[str, Any]", store: Store, tgt: "_Target", args: argparse.Namespace, matched: "list[str]", view: "dict[str, Any]", single: bool,
                    own: "tuple[PurePath, list[str]] | None") -> None:
    """The small objects this ``get`` will fetch come into the cache by zip task first (about a task a fan-out folder instead of three requests an object); every object is then
    taken from the cache by the ordinary path, which still proves, rescues and reports.  A file that is already there and is not replaced is not fetched; any failure here is silent."""
    wanted: "list[tuple[str, int]]" = []
    for stored in matched:
        h, size = view[stored][0], view[stored][1]
        try:
            _root, target = _destination(m, entry, tgt, args, stored, single, own)
        except NamesError:
            continue
        tpath = Path(str(target))
        if (tpath.exists() or tpath.is_symlink()) and not args.overwrite:
            continue
        if isinstance(size, int):
            wanted.append((h, size))
    try:
        store.prefetch_zip(wanted)
    except (SeafileAPIError, StoreError, OSError):
        pass


def _plain(path: str) -> str:
    """A Windows path without the long-path prefix, so that one folder has one spelling."""
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    return path[4:] if path.startswith("\\\\?\\") else path


class _FolderTimes:
    """The folder times a ``get`` restores: only on folders it made or wrote into, below the destination, after everything else."""

    def __init__(self) -> None:
        self.changed: "set[str]" = set()
        self._want: "dict[str, tuple[str, str, int]]" = {}          # case-folded target -> (target, safe root, mtime_ns; 0: leave it)
        self._root: "dict[str, str]" = {}

    def making(self, root: str, folder: Path) -> None:
        """Before ``make_dirs_under``: what does not exist yet is changed, and so is the folder the first of them goes into."""
        at = Path(folder)
        while not at.exists() and at != at.parent:
            self.changed.update((_plain(str(at)), _plain(str(at.parent))))
            at = at.parent

    def wanted(self, root: str, target: Path, stored: str, mtime_ns: int) -> None:
        if os.path.normcase(_plain(str(target))) == os.path.normcase(_plain(str(Path(root)))):
            return
        target, root = Path(_plain(str(target))), _plain(str(root))
        key = names.fold(str(target))
        if self._root.setdefault(key, stored) != stored:          # two stored folders, one target on this volume: neither time
            mtime_ns = 0
        self._want[key] = (str(target), root, mtime_ns)

    def apply(self) -> "list[str]":
        unset: "list[str]" = []
        for target, root, mtime_ns in sorted(self._want.values(), key=lambda x: -len(x[0])):
            if not mtime_ns or target not in self.changed:
                continue
            try:
                if os.path.islink(target) or is_link_or_junction(Path(target)):          # Windows cannot set a time without following a link
                    raise OSError("is a link now")
                names.ensure_contained(root, target)
                os.utime(target, ns=(mtime_ns, mtime_ns))
            except (OSError, OverflowError, ValueError, NamesError) as exc:
                unset.append(f"{target}: {exc}")
        return unset


def _get_by_hash(m: Machine, p: Printer, args: argparse.Namespace, store: Store) -> int:
    """``get sha256:HEX -o PATH``: the object with those bytes, whatever it is called (0.11 gave out these references, and scripts and git files still hold them)."""
    if not args.output or not all(x.startswith(refs.PREFIX) for x in args.paths):
        raise Refusal("needs-output", "a sha256: reference is not a place: it needs -o, and does not mix with paths", "sfblob get sha256:HEX -o FILE")
    out = Path(m.typed(args.output, to_write=True))
    if len(args.paths) > 1 and not out.is_dir():
        raise Refusal("needs-output", f"{len(args.paths)} references need a folder", "sfblob get sha256:HEX sha256:HEX -o FOLDER")
    written = []
    for typed in args.paths:
        try:
            ref = store.resolve(refs.parse(typed))
        except refs.RefError as exc:
            raise Refusal("name", str(exc), "a reference is sha256: and 6 to 64 hex characters") from None
        target = out / f"sha256-{ref.hex[:12]}" if out.is_dir() else out
        if not args.dry_run:
            _or_rescued(store, p, str(ref), ref.hex, None, functools.partial(store.get_to, ref, target))
        p.line(f"{'would restore' if args.dry_run else 'restored'} {ref} to {target}")
        written.append(str(target))
    p.result({"restored": written, "dry_run": bool(args.dry_run)})
    return 0


def _get_to_stdout(m: Machine, p: Printer, args: argparse.Namespace, sess: Any) -> int:
    """``get NAME -o -``: one stored file (or ``sha256:`` reference) on standard output, and nothing else there.  The bytes are proved against their name before the first one is written."""
    stream = getattr(p.out, "buffer", None)
    if p.json or len(args.paths) != 1 or stream is None:
        raise Refusal("one-file", "-o - writes exactly one file to standard output, without --json", "sfblob get NAME -o -")
    store, typed = sess.store, args.paths[0]
    if typed.startswith(refs.PREFIX):
        try:
            ref = store.resolve(refs.parse(typed))
        except refs.RefError as exc:
            raise Refusal("name", str(exc), "a reference is sha256: and 6 to 64 hex characters") from None
    else:
        st = sess.writer.read_store()
        _view_warning(st, p)
        now = overlay_ops.server_now(store, st)
        view, _folders = reading_at(st, args.at, now)
        gone = deleted_since(st, args.at, view, now)
        tgt = _resolve(m, sess.entry, view, typed, args.at, gone)
        say_deleted_since(p, [path for path in gone if path == tgt.name], args.at, view)
        matched = paths_under(view, tgt.name, home=not tgt.top)
        if matched != [tgt.name]:
            raise Refusal("one-file", f"{typed} is {'a folder' if matched else 'not stored'}: -o - writes one file", "sfblob ls " + _quote(typed))
        ref = refs.full(f"sha256:{view[tgt.name][0]}")
        if _two_files(m, tgt)[0]:
            p.note(f"Note: this is the stored file {tgt.name}; the {typed} in this folder is another one and is not in the store")
    if not args.dry_run:
        p.out.flush()
        _or_rescued(store, p, typed, ref.hex, None, lambda: store.cat(ref, still.OnTheScreen(stream) if p.out.isatty() else stream))
        stream.flush()
    return 0


def _finisher(p: Printer, stored: str, mtime_ns: int, runnable: bool) -> "Callable[[Path], None]":
    """Gives a restored file its stored time and its execute bit.  A volume that refuses either keeps the file, and it is said."""
    def finish(path: Path) -> None:
        try:
            os.utime(path, ns=(mtime_ns, mtime_ns))
        except (OSError, OverflowError, ValueError):                                          # a record may carry any integer
            p.note(f"Note: {stored}: its stored time is not one this system can set; the file is restored with the time of now")
        if runnable:
            try:
                path.chmod(with_execute_bits(path.stat().st_mode))
            except OSError as exc:
                p.note(f"Note: {stored}: it could not be made runnable here ({exc})")
    return finish


def _one_file(a: str, b: Path) -> bool:
    """Whether two names are one file here, asked of the volume: no table of ours is the volume's own (``stra\u00dfe`` and ``STRA\u1e9eE`` are two files on Windows, W596)."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def cmd_cat(m: Machine, p: Printer, args: argparse.Namespace) -> int:
    """``cat NAME``: ``get NAME -o -``."""
    args.output, args.overwrite = "-", False
    return cmd_get(m, p, args)


def _named_otherwise(m: Machine, path: str, stored: str, seen: "dict[str, str]") -> str:
    """What the file *path* is called now, when that is not *stored*: it is not replaced by an older one of another name.  Its folder, or one above, may have become a root since (W793), or it
    is in home and was put from above it (W805): that counts when home's own name of it is stored with a newer file.  :func:`names.name_of` is asked, as ``put`` asks it: a second reading of the markers missed one of them each time."""
    folder, leaf = os.path.split(path)

    def name(of: str) -> str:
        if of not in seen:
            try:
                seen[of] = names.name_of(of, flavor=m.flavor, home=m.realpath(m.home), wsl_mounts=m.wsl_mounts)
            except NamesError as exc:          # a marker nobody can read: some root's
                seen[of] = f"+? ({exc})"
        return f"{seen[of]}/{leaf}" if seen[of] else leaf

    def same(called: str) -> bool:
        return names.fold(called) == names.fold(stored) if m.flavor == "windows" else unicodedata.normalize("NFC", called) == stored

    called = name(folder)
    return "" if same(called) or same(name(m.realpath(folder))) else called


def _short(listed: str) -> str:
    return f"Windows takes that name for {_plain(listed)}, so nothing is written there: {ELSEWHERE}"


def _require_that_root(tgt: _Target, folder: str, overwrite: bool) -> None:
    """The list of roots says where ``+work`` is; the marker in that folder says what it is now.  ``get +work --overwrite`` replaced the files of a folder that had another name since (W793)."""
    first = tgt.name.split("/")[0]
    try:
        says = names.marked_as(folder)
    except NamesError as exc:
        raise Refusal("marker", str(exc), exc.hint) from None
    if says and says != first[1:]:
        raise Refusal("root-moved", f"the folder this machine registered for {first} is +{says} now ({folder})", f"sfblob root {first[1:]} NEWFOLDER   or   sfblob get {_quote(tgt.typed)} -o DIR")
    if not says and overwrite:
        raise Refusal("root-moved", f"{folder} holds no {names.MARKER} file that says it is {first}, so it may be another folder now and nothing in it is replaced",
                      f"if it is that folder: sfblob root {first[1:]} {_quote(folder)}   or   sfblob get {_quote(tgt.typed)} -o DIR")


def cmd_get(m: Machine, p: Printer, args: argparse.Namespace) -> int:
    sess = open_session(m, args.store)
    name, entry, store = sess.name, sess.entry, sess.store
    read_warning(store, p)
    if args.output == "-":
        return _get_to_stdout(m, p, args, sess)
    if any(x.startswith(refs.PREFIX) for x in args.paths):
        return _get_by_hash(m, p, args, store)
    st = sess.writer.read_store()
    _view_warning(st, p)
    if p.view_incomplete and args.overwrite:
        raise Refusal("incomplete-view", "refusing to overwrite local files from an incomplete history", "omit --overwrite and use -o DIR to recover into a new folder")
    now = overlay_ops.server_now(store, st)
    view, folders = reading_at(st, args.at, now)
    gone = deleted_since(st, args.at, view, now)
    known: "dict[str, Any]" = {**dict.fromkeys(folders), **view}          # a name that is only an empty folder can be asked for
    flavor = m.flavor
    home = m.realpath(m.home)
    restored = skipped = failed = 0
    total = 0
    transport = False
    problems: "list[str]" = []
    results: "list[dict[str, Any]]" = []
    marked: "dict[str, str]" = {}
    folded: "dict[str, list[tuple[str, str]]]" = {}          # case-folded destination -> every (stored name, destination) under it
    times = _FolderTimes()
    plans = [(typed, _resolve(m, entry, known, typed, args.at, gone)) for typed in args.paths]           # every typed word is resolved before anything is written
    gone = sorted({path for _typed, tgt in plans for path in paths_under(dict.fromkeys(gone), tgt.name, home=not tgt.top)})
    if args.overwrite:
        for _typed, tgt in plans:
            require_the_long_name(m, tgt)          # also with -o: the file it would replace there may be the long-named one (W804)
            if not args.output or _lands_on_the_typed_file(m, tgt, args.output):
                require_not_another_file(m, tgt)
    in_home = {names.fold(name): view[name][2] for name in view if not name.startswith("+")} if args.overwrite else {}
    place: "placement.Placement | None" = None
    apart_count: "dict[str, int]" = {}
    me = placement.account(store)                                                            # who wrote what is worked out for every get: -o DIR chooses the place, never the execute bit
    if me is None:
        if not args.output:          # nobody's file can be told apart, so none is put in place (round 4, F7)
            raise Refusal("account", "the server did not say which account this is, so files another account wrote cannot be told apart; nothing was written",
                          "run it again, or put the copies in a folder of your choice: sfblob get NAME -o DIR")
        p.note("Note: the server did not say which account this is, so no file is made runnable")
    else:
        place = placement.read(store, st, view, me, name, winners=layers_at(st, args.at, now))
    for typed, tgt in plans:
        if tgt.route == "name":                                                                 # a path needs no comment; a stored name says what it was taken for
            p.line(f"{typed}: used as a stored name ({tgt.name or 'the whole store'})")
        own: "tuple[PurePath, list[str]] | None" = None
        if tgt.route == "name" and not args.output:
            if tgt.top:
                raise Refusal("needs-output", "the whole store is not written anywhere by itself", "sfblob get / -o DIR")
            try:
                own = names.own_base(tgt.name, flavor=flavor, home=home, roots=m.roots.load())
            except NamesError as exc:
                raise Refusal("name", str(exc), exc.hint) from None
            if own is not None and tgt.name.startswith("+") and not os.path.isdir(own[0]):
                first = tgt.name.split("/")[0]                          # a root whose registered folder is gone (moved or renamed): never recreate the old path
                raise Refusal("root-moved", f"the folder this machine registered for {first} is not there ({own[0]})", f"sfblob root {first[1:]} NEWFOLDER   or   sfblob get {_quote(tgt.typed)} -o DIR")
            if own is not None and tgt.name.startswith("+"):
                _require_that_root(tgt, str(own[0]), bool(args.overwrite))
            if own is None:
                first = tgt.name.split("/")[0]
                if first.startswith("+") and first != "+abs":
                    raise Refusal("unknown-root", f"this machine has no folder for {first}", f"sfblob root {first[1:]} FOLDER   or   sfblob get {_quote(tgt.typed)} -o DIR")
                raise Refusal("needs-output", f"{tgt.name} is a name from outside your own place: it is not written anywhere by itself", f"sfblob get {_quote(tgt.typed)} -o DIR")
        matched = paths_under(view, tgt.name, home=not tgt.top)
        single = len(matched) == 1 and matched[0] == tgt.name
        if args.output and matched and not (single and len(args.paths) == 1) and os.path.isfile(m.typed(args.output, to_write=True)):
            raise Refusal("output-is-a-file", f"{args.output} is a file, and what is asked for goes into a folder", "sfblob get ... -o DIR with the name of a folder, or of one to be made")
        inside = [] if single else paths_under(folders, tgt.name, home=not tgt.top)
        if not args.dry_run and len(matched) >= 2:
            _prefetch_small(m, entry, store, tgt, args, matched, view, single, own)
        for stored in matched:
            h, size, mtime_ns, executable = view[stored]
            try:
                dest_root, target = _destination(m, entry, tgt, args, stored, single, own)
            except NamesError as exc:
                problems.append(f"{stored}: {exc}")
                failed += 1
                results.append({"path": stored, "to": None, "status": "failed"})
                continue
            account = place.apart(stored, explicit=bool(tgt.name) and not tgt.top, single=single) if place is not None and not args.output else None
            if account is not None and place is not None:                                    # another account's file, outside what this account also put to: never in place
                dest_root = os.path.join(home, place.from_folder(account))
                try:
                    target = names.restore_path([("root-" + c[1:] if c.startswith("+") else c) if i == 0 else c for i, c in enumerate(stored.split("/"))], dest_root, flavor)
                except NamesError as exc:
                    problems.append(f"{stored}: {exc}")
                    failed += 1
                    results.append({"path": stored, "to": None, "status": "failed"})
                    continue
                apart_count[account] = apart_count.get(account, 0) + 1
            shown = Path(str(target))
            if os.name == "nt" and len(str(target)) >= 248:                          # past the usual Windows limit: both in the extended form, so the containment check compares like with like
                from ..winpaths import extended_path
                dest_root, target = str(extended_path(Path(dest_root))), extended_path(Path(str(target)))
            tpath = Path(str(target))
            if listed := names.reached_by_a_short_name(str(dest_root), str(target)):
                problems.append(f"{stored}: {_short(listed)}")
                failed += 1
                results.append({"path": stored, "to": None, "status": "failed"})
                continue
            if names.fold(tpath.name) == names.MARKER or any(names.fold(part) == names.MARKER for part in stored.split("/")):
                problems.append(f"{stored}: refused, would write a {names.MARKER} root marker into {shown.parent}")
                failed += 1
                results.append({"path": stored, "to": str(tpath), "status": "failed"})
                continue
            line = f"restoring {stored} -> {shown}"
            key = str(tpath).casefold()                                               # the volume is asked only when two stored names differ in nothing but case
            clash = next((name for name, other in folded.get(key, []) if name != stored and (other == str(tpath) or _one_file(other, tpath))), "")
            if clash:
                same = any(other == str(tpath) for name, other in folded[key] if name == clash)
                problems.append(f"{stored}: would replace {clash} (" + ("both have the same name in that folder" if same else "the names differ only by case and this volume does not tell them apart") + "): -o DIR puts it elsewhere")
                failed += 1
                results.append({"path": stored, "to": str(tpath), "status": "case clash"})
                continue
            folded.setdefault(key, []).append((stored, str(tpath)))
            if tpath.exists() or tpath.is_symlink():
                if tpath.is_file() and not tpath.is_symlink() and _sha256(tpath) == h and not args.overwrite:
                    skipped += 1
                    results.append({"path": stored, "to": str(tpath), "status": "already there"})
                    continue
                if not args.overwrite:
                    who = _who_wrote(store, st, stored, h)
                    by = f"; the stored version was written by {who[1]} ({overlay_ops.iso(who[2])})" if who is not None else ""
                    advice = "-o DIR puts the copy elsewhere" if p.view_incomplete else "--overwrite replaces it, -o DIR puts the copy elsewhere"
                    problems.append(f"{tpath}: skipped, differs{by} ({advice})")
                    failed += 1
                    results.append({"path": stored, "to": str(tpath), "status": "skipped, differs"})
                    continue
                if not args.output and account is None and (called := _named_otherwise(m, _plain(str(tpath)), stored, marked)) and (called.startswith("+") or in_home.get(names.fold(called), mtime_ns) > mtime_ns):
                    if tpath.is_file() and not tpath.is_symlink() and _sha256(tpath) == h:
                        skipped += 1
                        results.append({"path": stored, "to": str(tpath), "status": "already there"})
                        continue
                    problems.append(f"{stored}: {shown} is {called} now, so it is not replaced: -o DIR puts the copy elsewhere")
                    failed += 1
                    results.append({"path": stored, "to": str(tpath), "status": "failed"})
                    continue
                if tpath.is_dir() and not tpath.is_symlink():
                    problems.append(f"{tpath}: is a folder here and a file in the store: -o DIR puts the copy elsewhere")
                    failed += 1
                    results.append({"path": stored, "to": str(tpath), "status": "failed"})
                    continue
            if args.dry_run:
                p.line(f"would restore {stored} -> {shown}")
                continue
            try:
                times.making(dest_root, tpath.parent)
                names.make_dirs_under(dest_root, tpath.parent)
                names.ensure_contained(dest_root, str(tpath.parent))
                runnable = bool(executable and flavor == "posix" and place is not None and stored not in place.foreign)          # another account's file is never made runnable by a get
                _fetch(store, p, stored, h, tpath, bool(args.overwrite), size=size, finish=_finisher(p, stored, mtime_ns, runnable))
                names.ensure_contained(dest_root, str(tpath))                               # re-checked after the download, not only before
            except (SeafileConnectionError, StoreTransportError) as exc:
                problems.append(f"{stored}: the connection failed: {exc}")
                failed += 1
                results.append({"path": stored, "to": str(tpath), "status": "failed"})
                transport = True
                break
            except (NamesError, StoreError, OSError, SeafileAPIError) as exc:
                problems.append(f"{stored}: {exc}" + ("   (close the program that is using it, or put the copy elsewhere: -o DIR)" if isinstance(exc, PermissionError) else ""))
                failed += 1
                results.append({"path": stored, "to": str(tpath), "status": "failed"})
                continue
            times.changed.add(_plain(str(tpath.parent)))
            p.line(line)
            restored += 1
            total += size
            results.append({"path": stored, "to": str(tpath), "status": "restored"})
        if transport:
            break
        for stored in inside:
            if place is not None and place.foreign and not args.output and placement.risky(stored) and not any(p.startswith(stored + "/") for p in view):          # a folder carries no writer: in a shared store no risky one is made by itself
                p.note(f"Note: the empty folder {stored}/ is not made: the store is shared, and a folder like this is not made without knowing whose it is")
                continue
            try:
                dest_root, target = _destination(m, entry, tgt, args, stored, False, own)
                if os.name == "nt" and len(str(target)) >= 248:
                    from ..winpaths import extended_path
                    dest_root, target = str(extended_path(Path(dest_root))), extended_path(Path(str(target)))
                tpath = Path(str(target))
                if names.fold(tpath.name) == names.MARKER or any(names.fold(part) == names.MARKER for part in stored.split("/")):
                    raise OSError(f"refused, would write a {names.MARKER} root marker into {tpath.parent}")
                if listed := names.reached_by_a_short_name(str(dest_root), str(target)):
                    raise OSError(_short(listed))
                if tpath.is_symlink() or (tpath.exists() and (not tpath.is_dir() or is_link_or_junction(tpath))):
                    raise OSError(f"{tpath} is not a folder available for restore")
                if args.dry_run or (stored == tgt.name and (tgt.contents or tgt.top)):
                    # Validate the destination even for an empty contents-only
                    # selection, without creating it or changing its times.
                    continue
                if not tpath.exists():
                    times.making(dest_root, tpath)
                    names.make_dirs_under(dest_root, tpath)
                times.wanted(dest_root, tpath, stored, folders[stored])
            except (NamesError, OSError) as exc:
                problems.append(f"{stored}/: {exc}")
                failed += 1
                results.append({"path": stored + "/", "to": None, "status": "failed"})
    if not args.dry_run and not transport:          # last, after every write into them (a run again after a break sets them)
        unset = times.apply()
        if unset:
            p.note(f"Note: some folder times were not set: {len(unset)} (first: {unset[0]})")
    for pr in problems:
        p.note(f"Skipped: {pr}")
    if place is not None and not args.dry_run:
        for account, count in sorted(apart_count.items()):
            p.note(f"Note: {_n(count, 'file')} written by {account} {'was' if count == 1 else 'were'} not put in place: they are under {os.path.join(home, place.from_folder(account))} "
                   f"(`get .` puts only your own files in place; naming a folder puts another account's files in place too, except under a dot name, a startup or program folder, or loose at the top); move what you want by hand")
        if place.unknown and args.output:
            p.note(f"Note: the server did not say who wrote {_n(len(place.unknown), 'file')}: none of them was made runnable")
    if transport:
        p.note("Hint: check your network connection and run the same command again; what is already there is skipped")
    if not args.dry_run:
        source = " from the readable history" if p.view_incomplete else ""
        p.line(f"proved {_n(restored, 'file')}{source}, {_size(total)}" + (f"; {skipped} already there" if skipped else "") + (f"; {failed} not restored" if failed else ""))
    say_deleted_since(p, gone, args.at, view)
    p.result({"store": name, "restored": restored, **({"deleted_since": gone} if args.at else {}), "already_there": skipped, "failed": failed, "bytes": total, "files": results})
    return EXIT_TRANSPORT if transport else (EXIT_PARTIAL if failed else 0)


def _view_warning(st: "ov.Store", p: Printer) -> None:
    """A record this version cannot read may name files: what is listed or restored without it is not the whole store, and saying nothing would pass it off as that."""
    # Invalid copies are counted only when no valid replica exists. Pending uploads and settings do not supply names.
    if st.unreadable_names() or st.missing_layers():
        p.view_incomplete = True
        p.note("Warning: the store view is incomplete. A record is missing or unreadable and a newer file or a deletion may be missing. Run sfblob status")
    if st.lost_layers():          # not "incomplete": a person accepted the loss, so ``get --overwrite`` runs, and is told
        p.note("Warning: a layer of this store is recorded as lost: a file or a deletion only it held is not here, and an older version of a file may show")
    if st.too_new:
        p.note("Warning: this store holds records written by a newer version (in " + ", ".join(sorted(st.too_new_in)) + "); files they name are not shown and not restored: upgrade git-remote-seafile")
        p.view_incomplete = True


# ---- ls -----------------------------------------------------------------------------------------------------------------------------------------------
def cmd_ls(m: Machine, p: Printer, args: argparse.Namespace) -> int:
    sess = open_session(m, args.store)
    name, entry, store = sess.name, sess.entry, sess.store
    read_warning(store, p)
    st = sess.writer.read_store()
    _view_warning(st, p)
    now = overlay_ops.server_now(store, st)
    if args.deleted:
        return _ls_deleted(p, st, name, now)
    view, folders = reading_at(st, args.at, now)
    gone = deleted_since(st, args.at, view, now)
    known: dict[str, Any] = {**dict.fromkeys(folders), **view}
    typed = args.path or "."
    if args.history:
        return _ls_history(m, p, entry, st, name, args.path)
    top = typed in ("/", "\\")
    if top:
        base = ""
    else:
        try:
            tgt = _resolve(m, entry, known, typed, args.at, gone)
            base = tgt.name
            top = tgt.top
        except Refusal as exc:
            if exc.code == "deleted-since":
                raise
            if args.path is None:                                       # a bare ``ls`` outside every place lists the top, never searches for "."
                base, top = "", True
            else:
                hits = sorted(x for x in known if typed.lower() in x.lower())
                if not hits:
                    raise Refusal(exc.code, exc.reason, "`sfblob ls` lists what is stored") from None          # (the resolver's own hint is this very command)
                p.line(f"readable names containing {typed}:" if p.view_incomplete else f"no path {typed}; names containing it:")
                for h in hits[:200]:
                    p.line(h)
                if len(hits) > 200:
                    p.line(f"... and {len(hits) - 200} more: type more of the name")
                p.result({"store": name, "matched": hits[:200], "more": max(0, len(hits) - 200)})
                return 0
    says_freed = args.path is not None and not args.at and not p.view_incomplete and not st.lost_layers()          # nothing is freed while a layer is lost, and a delete acts on what is there now
    kids: dict[str, str | None] = {}
    pre = base + "/" if base else ""
    if base and base in view:
        h, size, mtime_ns, _x = view[base]
        p.line(f"{base}  {_size(size)}" + f"  {overlay_ops.iso(mtime_ns / 1e9)}")
        if says_freed:
            freed = overlay_ops.freed_by(st, [base], [], overlay_ops.store_wait(st))
            p.line(f"deleting it frees {_size(freed)} of the library's quota once its wait is over; the server's disk follows its own history expiry")
        say_deleted_since(p, [path for path in gone if path == base], args.at, view)
        p.result({"store": name, "entries": [base]})
        return 0
    if not known and not p.view_incomplete:
        p.line(f"store {name} is empty: sfblob put PATH")
    for stored in known:
        if not top and base == "" and stored.startswith("+"):
            continue                                                    # home does not list the tool's forms (``+abs``, ``+work``): ``ls /`` does
        if stored.startswith(pre):
            rest = stored[len(pre):]
            first, _, tail = rest.partition("/")
            kids[first] = None if tail or stored not in view else stored
    if base in folders and not kids and not p.view_incomplete:
        p.line(f"{base}/ is empty")
    for k, child in sorted(kids.items()):
        if child is None:
            p.line(f"{k}/")
        else:
            _h, size, mtime_ns, _x = view[child]
            p.line(f"{k}  {_size(size)}  {overlay_ops.iso(mtime_ns / 1e9)}")
    if base and says_freed:
        freed = overlay_ops.freed_by(st, [base], [], overlay_ops.store_wait(st))
        p.line(f"deleting {base} frees {_size(freed)} of the library's quota once its wait is over; the server's disk follows its own history expiry")
    _say_outside_home(p, known, shown=bool(base or top))
    gone = paths_under(dict.fromkeys(gone), base, home=not top)
    say_deleted_since(p, gone, args.at, view)
    p.result({"store": name, "entries": sorted(kids), **({"deleted_since": gone} if args.at else {})})
    return 0


def _say_outside_home(p: Printer, known: "dict[str, Any]", *, shown: bool) -> None:
    """The home level alone read as the whole store (W358).  It still lists none of the tool's forms (``+abs``, ``+work``): it says where they are."""
    if not shown and any(stored.startswith("+") for stored in known):
        p.line("some files here came from outside home: `sfblob ls /` lists everything")


def _ls_deleted(p: Printer, st: Any, name: str, now_ts: int) -> int:
    """The deletes whose time to undo is not over."""
    rows = []
    for d in overlay_ops.restorable(st, now_ts):
        until = d.mtime + d.obj["wait"] - ov.DRIFT
        window = f"undo until {overlay_ops.iso(until)}" if until >= now_ts else f"undo window ended {overlay_ops.iso(until)}"
        p.line(f"{d.id[:12]}  {_what(d)}  deleted {overlay_ops.iso(d.mtime)}  {window}")
        rows.append({"id": d.id, "target": _what(d), "deleted": d.mtime, "undo_until": until})
    if not rows and not p.view_incomplete:
        p.line("nothing deleted can be undone")
    p.result({"store": name, "deleted": rows})
    return 0


def _ls_history(m: Machine, p: Printer, entry: "dict[str, Any]", st: Any, name: str, typed: "str | None") -> int:
    """Every layer that touched a path, newest first, with its id (what ``--at ID`` takes), its listed time and its machine: the order the view uses."""
    if typed is None:
        raise Refusal("usage", "ls --history needs a path", "sfblob ls --history PATH")
    layers = sorted(st.valid_layers(), key=lambda x: x.key, reverse=True)

    def touched(cand: str) -> "list[dict[str, Any]]":
        rows = []
        for layer in layers:
            hit = {pth: v for pth, v in ov.entries_of(layer).items() if pth == cand or pth.startswith(cand + "/")}
            if hit or cand in layer.obj["tree"]:
                rows.append({"layer": layer.id, "listed": layer.mtime, "machine": layer.obj.get("machine"), "files": len(hit), "bytes": sum(v[1] for v in hit.values())})
        return rows

    rows = next((found for cand in _candidates(m, entry, typed, touched) if (found := touched(cand))), [])
    if not rows:
        raise Refusal("not-found", f"no layer has touched {typed}", f"sfblob ls {_quote(typed)}   (searches the names for it)")
    for r in rows:
        p.line(f"{r['layer'][:12]}  {overlay_ops.iso(r['listed'])}  {r['machine']}  {_n(r['files'], 'file')}, {_size(r['bytes'])}")
    p.line(f"a version comes back with: sfblob get {_quote(typed)} --at ID" + (" (without what was deleted after it)" if st.deletes else ""))
    p.result({"store": name, "history": rows})
    return 0
