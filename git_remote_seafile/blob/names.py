"""Names: how a stored name is made from a path, and where a stored name may be restored (BLOB_NAMES.md; decision D129 revised, round 23).

Three forms, **disjoint by their first component** (so no name can shadow another, and there is no mapping to configure):

* inside ``$HOME`` and under no marker: the path relative to home, ``docs/a.txt`` (a top-level folder starting with ``+`` is refused);
* below a folder that holds a ``.sfblob`` marker (``root: work``): ``+work/<path inside that folder>`` (the nearest marker above the path wins);
* outside home, under no marker: ``+abs/<drive or first component>/...`` (``+abs/e/work/x.bin``, ``+abs/srv/data/y``, ``+abs/unc/host/share/f``; a WSL ``drvfs`` mount reads as its drive);

Everything here is a pure function of strings and a few callbacks, so the rules of Windows and of POSIX are both tested on any host (``flavor`` is ``"windows"`` or ``"posix"``).  What this module
does **not** do: it reads no store, makes no request and writes nothing but a marker and this machine's list of roots.  **A marker is information, not authority**: it names a root, never a store,
a library or a destination.  ``get`` writes only where the person typed (``-o DIR``, a typed path) or into this machine's own place for the name (``own_place``), and every component it writes
passes ``check_component`` and stays under the destination (``restore_path``)."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import unicodedata
from collections.abc import Callable, Mapping
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Literal

from ..git_util import leads_elsewhere, opened_as_another, write_atomic  # noqa: F401
from ..url import shell_quote

Flavor = Literal["windows", "posix"]

MARKER = ".sfblob"
#: An advised command that takes ``--store``: at the start of a text or after words that introduce one.  A stored name that merely holds these words is data and is left alone.
_ADVISED = re.compile(r"((?:^|[`'(]|: |\. |; |\b(?:[Rr]un|or|and|example) )\s*sfblob (?:put|get|delete|undo|config|free|status|ls|upgrade|cat))(?![\w-])(?!(?:(?!sfblob |`).)*--store\b)")


def with_store(text: str, store: str) -> str:
    """*text* with ``--store NAME`` in the commands it advises, when the person typed one: with two stores the command as printed otherwise answers "which store?"."""
    if not store:
        return text
    option = store if re.fullmatch(r"[\w.@+-]+", store) else f'"{store}"'
    bare = re.sub(r'"[^"`]*"', lambda m: '"' + "_" * (len(m[0]) - 2) + '"', text)          # a quoted path is data, whatever words it holds
    for m in reversed(list(_ADVISED.finditer(bare))):
        text = f"{text[:m.end()]} --store {option}{text[m.end():]}"
    return text


MARKER_HEAD = "# sfblob root v1"
FIXED = ("abs",)                                      # first components the tool gives a meaning: not root names
ROOT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_DEVICE = re.compile(r"^(con|conin\$|conout\$|prn|aux|nul|com[0-9\u00b9\u00b2\u00b3]|lpt[0-9\u00b9\u00b2\u00b3])\s*(\..*)?$", re.IGNORECASE)      # Win32 strips spaces before the dot: ``CON .txt`` is the console
_WIN_BAD = set('<>:"|?*')
_MOUNT_SOURCE = re.compile(r"^([A-Za-z]):(?:\\134|\\)?$")                       # a whole drive: ``C:``, ``C:\``, ``C:\134`` (``/proc/mounts`` writes a backslash as \134)
_MOUNT_OPTION = re.compile(r"(?:^|[,;])path=([A-Za-z]):(?:\\134|\\)?(?:[,;]|$)")


class NamesError(ValueError):
    """A refusal with its fix: ``str(exc)`` says what is wrong, ``exc.hint`` the command or rename that works (the surface prints both)."""

    def __init__(self, reason: str, hint: str = "") -> None:
        super().__init__(reason)
        self.hint = hint


def _pure(flavor: Flavor) -> "type[PurePath]":
    return PureWindowsPath if flavor == "windows" else PurePosixPath


# ---- one component ----------------------------------------------------------------------------------------------------------------------------------
def check_storable(component: str) -> None:
    """The rule of ``BLOB_FORMAT_V1.md`` for one name: not empty, not ``.`` or ``..``, no ``/`` or ``\\``, no control character."""
    if component in ("", ".", "..") or "/" in component or "\\" in component:
        raise NamesError(f"{component!r} cannot be a stored name")
    for ch in component:
        o = ord(ch)
        if o < 32 or o == 127 or 0xD800 <= o <= 0xDFFF:
            raise NamesError(f"a control character in {component!r} cannot be stored")


def check_component(component: str, flavor: Flavor) -> "str | None":
    """Why *component* cannot be written on this OS (``None``: it can).  On Windows: no ``:`` (a drive, or an NTFS alternate data stream: ``dest / 'd:' / 'x'`` is ``d:x``, outside ``dest``),
    none of ``<>"|?*``, no device name (``CON``, ``NUL``, ``COM1``... with any extension), no trailing dot or space, at most 255 characters; on every OS no ``.``, ``..``, empty or NUL."""
    if component in ("", ".", ".."):
        return "an empty, '.' or '..' name"
    if "\x00" in component or "/" in component:
        return "a NUL or '/' in a name"
    if flavor == "windows":
        if len(component.encode("utf-16-le")) // 2 > 255:
            return "a name longer than 255 characters"
    elif len(component.encode("utf-8")) > 255:
        return "a name longer than 255 bytes"
    if flavor == "windows":
        if any(ch in _WIN_BAD or ord(ch) < 32 for ch in component) or "\\" in component:
            return "a character Windows does not allow in a name (one of <>:\"|?* or a control character)"
        if _DEVICE.match(component):
            return "a device name on Windows (CON, NUL, COM1, ...)"
        if component[-1] in ". ":
            return "a name ending in a dot or a space on Windows"
    return None


# ---- the marker and this machine's roots -------------------------------------------------------------------------------------------------------------
def check_root_name(name: str) -> None:
    if name in FIXED:
        raise NamesError(f'"{name}" is a built-in name', "choose another: sfblob root work FOLDER")
    if not ROOT_NAME.fullmatch(name):
        raise NamesError(f"{name!r} is not a root name (letters, digits, '.', '_', '-'; at most 64)", "choose another: sfblob root work FOLDER")


def parse_marker(text: str, folder: object = "") -> str:
    """The root name a marker file says.  A marker that is not ours is an error (it would silently change names), never ignored."""
    path = os.path.join(str(folder), MARKER)
    place = shell_quote(str(folder) or "FOLDER")
    hint = f"remove it, then write it again: sfblob root NAME {place}"
    lines = [ln.strip() for ln in text.removeprefix("\ufeff").replace("\r\n", "\n").split("\n") if ln.strip()]          # Windows editors write a mark first
    if not lines or lines[0] != MARKER_HEAD:
        raise NamesError(f"{path} is not an sfblob root marker (it must start with {MARKER_HEAD!r})", hint)
    names = [ln[5:].strip() for ln in lines[1:] if ln.startswith("root:")]
    if len(names) != 1:
        raise NamesError(f"{path} must name exactly one root (a line 'root: NAME')", hint)
    check_root_name(names[0])
    return names[0]


def marker_text(name: str) -> str:
    check_root_name(name)
    return f"{MARKER_HEAD}\nroot: {name}\n"


def default_reader(folder: "PurePath") -> "str | None":
    """The text of ``folder/.sfblob`` on this machine, or ``None`` (no such file, or not readable): the only place a name reads the disk."""
    path = Path(str(folder)) / MARKER
    try:
        return path.read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        return None
    except UnicodeError:
        raise NamesError(f"{path} is not a UTF-8 text file", f"remove it, or write it again: sfblob root NAME {folder}") from None
    except OSError as exc:          # not "no root": the file would be stored under another name
        if path.is_dir():
            raise NamesError(f"{path} is a folder where a root marker file belongs", f"rename or remove that folder, then: sfblob root NAME {folder}") from None
        raise NamesError(f"{path} cannot be read ({exc.strerror}), so the root of {folder} cannot be told", "make it readable, or remove it") from None


def _marker_here(folder: str, name: str) -> "str | None":
    """The root ``folder/.sfblob`` names, ``None`` without that file.  Refused when it cannot be read or names another root than *name*: never written over."""
    path = Path(folder) / MARKER
    if path.is_dir():
        raise NamesError(f"{path} is a folder where a root marker file belongs", f"rename or remove that folder, then: sfblob root {name} {shell_quote(folder)}")
    try:
        have = parse_marker(path.read_text(encoding="utf-8"), folder)
    except UnicodeError:
        raise NamesError(f"{path} is not a UTF-8 text file", f"remove it, then: sfblob root {name} {shell_quote(folder)}") from None
    except FileNotFoundError:
        have = None
    except OSError as exc:          # never write over a marker that was not read
        raise NamesError(f"{path} cannot be read ({exc.strerror})", f"make it readable, or remove it, then: sfblob root {name} {shell_quote(folder)}") from None
    if have is not None and have != name:
        raise NamesError(f"{folder} is already the root {have!r}", f"remove {path} first, or use: sfblob root {have} {shell_quote(folder)}")
    return have


def write_marker(folder: str, name: str) -> Path:
    """Write ``folder/.sfblob`` (the folder must exist).  A marker that names the same root is left as it is; one that names another root is refused."""
    path = Path(folder) / MARKER
    if _marker_here(folder, name) is None:
        write_atomic(path, marker_text(name).encode("utf-8"))          # cut short by a full disk, it was refused as no marker ever after (W629)
    return path


class Roots:
    """This machine's list of roots (name -> folder): a convenience for ``get +work/...``, never consulted to make a name.  One name is one folder here: a second folder with the same name is refused
    (the name would stand for two places: round 23, the DFS rule 'refuse at creation')."""

    def __init__(self, path: "str | os.PathLike[str] | None" = None) -> None:
        self.path = Path(path) if path is not None else default_registry_path()

    def load(self) -> "dict[str, str]":
        """Empty when there is no list yet.  A list that is there and cannot be read raises: the next save would drop every root in it."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise NamesError(f"the list of roots {self.path} cannot be read ({exc})", "repair it, or remove it and set the roots again: sfblob root NAME FOLDER") from None
        roots = data.get("roots") if isinstance(data, dict) else None
        if not isinstance(roots, dict):
            raise NamesError(f"the list of roots {self.path} holds no roots", "repair it, or remove it and set the roots again: sfblob root NAME FOLDER")
        return {str(k): str(v) for k, v in roots.items()}

    def check_add(self, name: str, folder: str) -> "dict[str, str]":
        check_root_name(name)
        roots = {other: held for other, held in self.load().items() if other == name or not one_path(os.path.realpath(held), os.path.realpath(folder))}          # one folder, one name (W793)
        old = roots.get(name)
        if old is not None and os.path.isdir(old) and marked_as(old) in ("", name) and not one_path(os.path.realpath(old), os.path.realpath(folder)):
            raise NamesError(f'"{name}" is already the root of {old} on this machine', f"choose another name: sfblob root {name}2 {shell_quote(folder)}   or, to give this folder the name, delete {os.path.join(old, MARKER)} and then: sfblob root {name} --remove")
        roots[name] = os.path.realpath(folder)
        return roots

    def add(self, name: str, folder: str) -> None:
        self._save(self.check_add(name, folder))

    def remove(self, name: str) -> bool:
        """Forget a root; ``False`` when this machine has none of that name."""
        roots = self.load()
        if roots.pop(name, None) is None:
            return False
        self._save(roots)
        return True

    def _save(self, roots: "dict[str, str]") -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".roots-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                json.dump({"v": 1, "roots": roots}, f, sort_keys=True, indent=1)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def marked_as(folder: str) -> str:
    """The root *folder* itself is marked as; ``""`` without a marker."""
    text = default_reader(PurePath(folder))
    return "" if text is None else parse_marker(text, folder)


def default_registry_path() -> Path:
    from .. import appdirs
    return appdirs.config_dir() / "roots.json"


def check_make_root(folder: str, name: str, registry: "Roots") -> None:
    """Validate ``sfblob root NAME FOLDER`` without writing the marker or updating the registry."""
    check_root_name(name)
    if not os.path.isdir(folder):
        raise NamesError(f"{folder} is not a folder", f"create it first, or: sfblob root {name} an-existing-folder")
    _marker_here(folder, name)                                       # the folder's own marker first: a refused command leaves the registry as it was
    registry.check_add(name, folder)


def make_root(folder: str, name: str, registry: "Roots") -> Path:
    """``sfblob root NAME FOLDER``: refuse a name that is built in or already another folder's here, then write the marker and record the folder."""
    check_make_root(folder, name, registry)
    marker = write_marker(folder, name)
    registry.add(name, folder)
    return marker


def fold(name: str) -> str:
    """The key under which two names are one on a volume that ignores case: NFC, lower case.  Not ``str.casefold``, which also makes the sharp s ``ss``: Windows keeps
    ``stra\u00dfe`` and ``strasse`` apart, and a folder holding both could not be stored (W581; ROADMAP Y1 is the same mistake in the snapshot tool)."""
    from ..winpaths import fold_key
    return fold_key(name).raw


def one_on_windows(a: str, b: str) -> bool:
    """Whether Windows takes two names :func:`fold` calls equal for one.  Asked of Windows where this runs on it: its table has no pair for some 200 letters whose lower case Unicode
    added later (the capital sharp s, the Georgian capitals), and a folder that held both could not be stored (W596).  Elsewhere the wider answer stands."""
    return _windows_reads_as_one(unicodedata.normalize("NFC", a), unicodedata.normalize("NFC", b))


def _windows_reads_as_one(a: str, b: str) -> bool:
    if sys.platform != "win32":
        return True
    import ctypes
    return bool(ctypes.windll.kernel32.CompareStringOrdinal(ctypes.c_wchar_p(a), -1, ctypes.c_wchar_p(b), -1, True) not in (1, 3))          # less, greater; 2 is equal, and 0 "cannot tell" is read as one name


def one_path(a: str, b: str) -> bool:
    """Whether two full paths on this machine are one.  ``os.path.normcase`` has more pairs than the volume, and a folder can be told to keep capitals apart (``fsutil``, WSL): of two files
    typed by name one was silently not stored (W596)."""
    if a == b or sys.platform != "win32" or not _windows_reads_as_one(a, b):
        return a == b
    try:
        found = os.stat(long_path(a))
        return os.path.samestat(found, os.stat(long_path(b))) and found.st_nlink < 2          # two names of one file (hard links) are two files to store
    except OSError:          # one of them is not there now
        return True


# ---- a path's name -----------------------------------------------------------------------------------------------------------------------------------
def _under(path: PurePath, base: PurePath, flavor: Flavor) -> "list[str] | None":
    """The parts of *path* below *base*, or ``None`` when it is not below it (a Windows comparison ignores case, as the volume does)."""
    pp, bp = list(path.parts), list(base.parts)
    if len(pp) < len(bp):
        return None
    if flavor == "windows":
        same = [fold(a) for a in pp[: len(bp)]] == [fold(b) for b in bp]
    else:
        same = pp[: len(bp)] == bp
    return pp[len(bp):] if same else None


def strip_extended(path: str, flavor: Flavor) -> str:
    """``\\\\?\\C:\\x`` is ``C:\\x`` and ``\\\\?\\UNC\\host\\share\\x`` is ``\\\\host\\share\\x``: the extended-length spelling is one more way to write the same path."""
    if flavor == "windows":
        if path[:8].upper() == "\\\\?\\UNC\\":
            return "\\\\" + path[8:]
        if path.startswith("\\\\?\\") or path.startswith("\\\\.\\"):
            return path[4:]
    return path


def root_of(path: str, *, flavor: Flavor, read_marker: "Callable[[PurePath], str | None]" = default_reader) -> "tuple[str, PurePath] | None":
    """``(root name, the folder that holds the marker)`` of the nearest marker at or above *path*, or ``None``.  The path is a real path (the caller applied ``realpath``)."""
    p = _pure(flavor)(strip_extended(path, flavor))
    for folder in (p, *p.parents):
        text = read_marker(folder)
        if text is not None:
            return parse_marker(text, folder), folder
    return None


def parse_wsl_mounts(proc_mounts: str) -> "dict[str, str]":
    """Mount point -> drive letter for the Windows drives WSL mounts (``drvfs``, or ``9p`` with a drive as its source), read once from ``/proc/mounts``."""
    out: "dict[str, str]" = {}
    for line in proc_mounts.split("\n"):
        f = line.split()
        if len(f) < 4:
            continue
        m = _MOUNT_SOURCE.match(f[0]) or (_MOUNT_OPTION.search(f[3]) if "aname=drvfs" in f[3] else None)
        if m is not None and (f[2] == "drvfs" or f[2] == "9p"):
            out[f[1].replace("\\040", " ").rstrip("/") or "/"] = m.group(1).lower()
    return out


def _abs_parts(p: PurePath, flavor: Flavor, wsl_mounts: "Mapping[str, str] | None") -> "list[str]":
    if flavor == "windows":
        w = PureWindowsPath(p)
        drive = w.drive
        if drive.startswith("\\\\"):                                         # \\host\share
            host, _, share = drive[2:].partition("\\")
            return ["unc", host.lower(), share.lower(), *w.parts[1:]]
        if len(drive) == 2 and drive[1] == ":":
            return [drive[0].lower(), *w.parts[1:]]
        raise NamesError(f"{p} has no drive: give the full path", "use a path that starts with a drive letter")
    parts = list(p.parts[1:])
    on_a_mount = bool(wsl_mounts) and any(m != "/" and (str(p) == m or str(p).startswith(m + "/")) for m in (wsl_mounts or {}))
    if parts and not on_a_mount and ((len(parts[0]) == 1 and parts[0].isascii() and parts[0].isalpha()) or parts[0].lower() == "unc"):      # a file ``/e`` too, and not ``/é``
        raise NamesError(f"{p}: a top-level folder called {parts[0]!r} would share its stored name with a Windows {'drive' if len(parts[0]) == 1 else 'network path'}",
                         "put it from a root instead: sfblob root NAME FOLDER")
    if wsl_mounts:
        best = max((m for m in wsl_mounts if m != "/" and (str(p) == m or str(p).startswith(m + "/"))), key=len, default=None)
        if best is not None:
            return [wsl_mounts[best], *str(p)[len(best):].split("/")[1:]]
    return parts


def name_of(path: str, *, flavor: Flavor, home: str, read_marker: "Callable[[PurePath], str | None]" = default_reader,
            wsl_mounts: "Mapping[str, str] | None" = None) -> str:
    """The stored name of *path* (a real, absolute path).  Nobody is named in the store: a shared library is one namespace, and who wrote what is the server's record (``modifier_*``)."""
    pure = _pure(flavor)
    path = strip_extended(path, flavor)
    p = pure(path)
    if not p.is_absolute():
        raise NamesError(f"{path} is not an absolute path")
    found = root_of(path, flavor=flavor, read_marker=read_marker)
    if found is not None:
        name, folder = found
        rel = _under(p, folder, flavor) or []
        parts = [f"+{name}", *rel]
    else:
        rel_home = _under(p, pure(home), flavor)
        if rel_home is not None:
            if rel_home and rel_home[0].startswith("+"):
                raise NamesError(f"a folder directly under home cannot start with '+': {rel_home[0]}", f"rename it: {pure(home) / rel_home[0]}")
            parts = list(rel_home)
        else:
            parts = ["+abs", *_abs_parts(p, flavor, wsl_mounts)]
    out = [unicodedata.normalize("NFC", c) for c in parts]
    for c in out:
        check_storable(c)
    return "/".join(out)


# ---- where a stored name may be restored -------------------------------------------------------------------------------------------------------------
def anchor_length(parts: "list[str]") -> int:
    """How many leading components of a name are the *place* and not the thing: ``+abs/e`` 2, ``+abs/unc/h/s`` 4, ``+work`` 1, a bare name 0."""
    if not parts or not parts[0].startswith("+"):
        return 0
    if parts[0] == "+abs":
        if len(parts) > 1 and parts[1] == "unc":
            return 4 if len(parts) > 4 else len(parts) - 1
        return min(2, max(1, len(parts) - 1))                          # ``+abs/foo.txt`` (a file at the top of a POSIX root) keeps its leaf
    return 1


def own_base(name: str, *, flavor: Flavor, home: str, roots: "Mapping[str, str] | None" = None) -> "tuple[PurePath, list[str]] | None":
    """The folder this machine restores *name* under by itself and the parts of the name below it (the safe root and the rest): home for a bare name, the folder
    this machine knows for a ``+root/...``.  ``None`` for anything else (``+abs/...``, an unknown root): the person says where with ``-o DIR``."""
    parts = name.split("/")
    for c in parts:
        check_storable(c)
    pure = _pure(flavor)
    if parts[0] == "+abs":
        return None
    if parts[0].startswith("+"):
        folder = (roots or {}).get(parts[0][1:])
        return None if folder is None else (pure(folder), parts[1:])
    return pure(home), parts


def long_path(path: str) -> str:
    """*path* in Windows' extended-length form when it is near the 260-character limit (a machine that has not opted in to long paths fails on it otherwise); unchanged elsewhere."""
    if os.name != "nt" or len(path) < 248:
        return path
    from ..winpaths import OsPath, to_extended
    return str(to_extended(OsPath(path)))


def file_by_a_short_name(path: str) -> "str | None":
    """The file Windows opens for *path* when the last part of that is its short name.  A folder may be typed so (``%TEMP%`` often is)."""
    if os.name != "nt" or not re.search(r"~\d", os.path.basename(path)) or not os.path.isfile(path):
        return None
    return reached_by_a_short_name(os.path.dirname(path), path)


def listed_name(path: str) -> str:
    """The name the folder's own listing has for the last part of *path*, a link's own and not that of what it points at (W816); as it was given where Windows does not say."""
    if sys.platform != "win32":
        return os.path.basename(path)
    import ctypes
    out = ctypes.create_unicode_buffer(32768)
    size = ctypes.windll.kernel32.GetLongPathNameW(ctypes.c_wchar_p(long_path(path)), out, len(out))
    return os.path.basename(out.value if 0 < size < len(out) else path)


def reached_by_a_short_name(root: str, target: str) -> "str | None":
    """The first entry on the way from *root* to *target* that is there under another name: Windows opens ``longfilename.txt`` for the ``LONGFI~1.TXT`` a name from Linux may spell (W792)."""
    if os.name != "nt":
        return None
    here = Path(root)
    for part in Path(target).relative_to(here).parts:
        here = here / part
        if re.search(r"~\d", part) and os.path.lexists(here):
            listed = listed_name(str(here))
            if fold(listed) != fold(part):
                return str(here.with_name(listed))
    return None


def check_leaf(component: str, flavor: Flavor) -> None:
    """``check_component`` as a ``NamesError``: for the one name a person types as ``-o FILE`` or a typed path."""
    why = check_component(component, flavor)
    if why:
        raise NamesError(f"{component!r} cannot be written on this system: {why}", "restore it under another name: sfblob get NAME -o FILE")


def make_dirs_under(root: str, directory: "str | os.PathLike[str]") -> None:
    """Create *directory* below *root* **one level at a time**, refusing a link or a junction at any level (a symlinked folder would send the write elsewhere: round 24, N5), and never
    creating anything above *root* but *root* itself."""
    base = Path(root)
    base.mkdir(parents=True, exist_ok=True)
    try:
        rel = Path(directory).relative_to(base)
    except ValueError:
        raise NamesError(f"{directory} is not under {root}") from None
    here = base
    for part in rel.parts:
        here = here / part
        if os.path.lexists(here):
            if is_link_or_junction(here):
                raise NamesError(f"{here} is a link: nothing is written through it", "restore it somewhere else: sfblob get NAME -o DIR")
            if not here.is_dir():
                raise NamesError(f"{here} is a file where a folder is needed", "restore it somewhere else: sfblob get NAME -o DIR")
        else:
            here.mkdir()


def own_place(name: str, *, flavor: Flavor, home: str, roots: "Mapping[str, str] | None" = None) -> "PurePath | None":
    """Where this machine restores *name* by itself: a bare name into home, ``+root/...`` into the folder this machine knows for the root.  ``None`` for anything else
    (``+abs/...``, a root this machine does not know): the person says where with ``-o DIR``.  A component this OS cannot write raises ``NamesError``."""
    found = own_base(name, flavor=flavor, home=home, roots=roots)
    if found is None:
        return None
    base, rest = found
    return restore_path(rest, str(base), flavor)


def relative_to_leaf(stored: str, requested: str, *, contents: bool = False) -> "list[str]":
    """The parts of the stored path *stored* below what ``-o DIR`` keeps of *requested*: **the leaf**, never the chain above it (``get +abs/e/work/photos -o D:\\back`` writes ``D:\\back\\photos\\...``);
    with *contents* (a trailing ``/`` on the name) the folder's contents go straight into DIR.  The place a name starts with (``+abs/e``, ``+u/alice``, ``+work``) is never kept."""
    want, got = requested.rstrip("/").split("/"), stored.split("/")
    if got[: len(want)] != want:
        raise NamesError(f"{stored} is not under {requested}")
    keep = max(len(want) if contents else len(want) - 1, anchor_length(want))
    return got[keep:]


def restore_path(rel: "list[str]", dest: str, flavor: Flavor) -> PurePath:
    """``dest / rel``, after every component passes ``check_component`` and the join is checked to stay under *dest* (the writer still resolves links before it writes).  Raises ``NamesError`` naming the
    component; ``get`` reports that name, skips it and restores the rest (exit 4)."""
    pure = _pure(flavor)
    for c in rel:
        why = check_component(c, flavor)
        if why:
            raise NamesError(f"{'/'.join(rel)} cannot be restored on this system: {why} ({c!r})", "restore it under another name: sfblob get NAME -o FILE")
    base = pure(dest)
    target = base.joinpath(*rel)
    if _under(target, base, flavor) is None or len(target.parts) != len(base.parts) + len(rel):
        raise NamesError(f"{'/'.join(rel)} would leave the destination {dest}")
    return target


def ensure_contained(dest: str, target: str) -> None:
    """The check at write time: the real path of *target* is under the real path of *dest* (a link in between would say otherwise)."""
    d, t = os.path.normcase(os.path.realpath(dest)), os.path.normcase(os.path.realpath(target))
    try:
        inside = os.path.commonpath([d, t]) == d
    except ValueError:                                      # another drive on Windows
        inside = False
    if not inside:
        raise NamesError(f"{target} resolves outside the destination {dest}")


#: Reparse tags of entries without content of their own: an app alias, a Unix socket, and WSL's pipe, character and block device.
_NOT_A_FILE = frozenset((0x8000001B, 0x80000023, 0x80000024, 0x80000025, 0x80000026))


def is_link_or_junction(path: Path) -> bool:
    """A symbolic link, a Windows junction (which ``is_symlink`` does not report), or a Windows entry that is no file at all (a socket, a pipe, a device, an app alias)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return leads_elsewhere(st) or getattr(st, "st_reparse_tag", 0) in _NOT_A_FILE
