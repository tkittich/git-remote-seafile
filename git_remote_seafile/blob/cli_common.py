"""What every overlay command shares: the printer, the machine, and small helpers."""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePath
from typing import Any, TextIO


from ..client import SeafileAPIError
from ..git_util import write_atomic
from ..url import shell_quote
from ..units import parse_iso_time
from . import names, overlay_ops, settings as settings_mod
from . import overlay as ov
from .names import Flavor, NamesError
from .format_v1 import OUR_FOLDERS
from .metacache import MetaCache
from .overlay_session import (CONFIG_FILE, EXIT_REFUSED, Access, Refusal, Session, _n, library_access, load_config, open_address, open_session, read_warning,  # noqa: F401
                              require_write, session_of)
from .store import Store, StoreError
from .store_base import open_regular_ro


NOT_OPENED = "Windows cannot open a name that ends in a dot or a blank, and opens the one without it instead"
EXIT_USAGE, EXIT_TRANSPORT, EXIT_PARTIAL = 2, 3, 4


#: C0 (but tab and newline), DEL and C1: a stored file name or a server's words must not drive the terminal that shows them (THREAT_MODEL.md row 3)
_CONTROLS = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _shown(text: str) -> str:
    return _CONTROLS.sub(lambda m: f"\\x{ord(m.group()):02x}", text)


class Printer:
    """The one place output is made: plain lines, or (``--json``) one document."""

    def __init__(self, as_json: bool, out: TextIO, err: TextIO) -> None:
        self.json, self.out, self.err = as_json, out, err
        self.view_incomplete = False
        self.typed_store: "Callable[[], str]" = lambda: ""          # the ``--store`` the person typed, once it names a store here: repeated in advised commands (``names.with_store``)
        self.lines: "list[str]" = []
        self.notes: "list[str]" = []
        self._noted: "set[str]" = set()
        self._lock = threading.Lock()                # the progress thread writes notes while the command writes

    def line(self, text: str) -> None:
        text = names.with_store(text, self.typed_store())
        if not self.json:
            self.out.write(_shown(text) + "\n")
        self.lines.append(text)

    def note(self, text: str) -> None:
        text = names.with_store(text, self.typed_store())
        with self._lock:
            if text in self._noted:                                       # the same sentence twice in one command is said once (a non-owner's status said it three times)
                return
            self._noted.add(text)
            if self.json:
                self.notes.append(text)                                   # into the document: a script is told what a person is told
            else:
                self.err.write(_shown(text) + "\n")

    def progress(self, text: str) -> None:
        """A "still working" line: for a person at a terminal only, never into a pipe or a log."""
        if not self.json and getattr(self.err, "isatty", lambda: False)():
            self.note(text)

    def result(self, payload: "dict[str, Any]") -> None:
        if self.json:
            self._doc: "dict[str, Any] | None" = payload               # written by ``finish`` once the exit code is known

    def _details(self) -> "dict[str, Any]":
        details: dict[str, Any] = {"messages": self.notes} if self.notes else {}
        if self.view_incomplete:
            details["view_incomplete"] = True
        return details

    def finish(self, code: int) -> None:
        """The one JSON document of a command that did not refuse: ``ok`` says whether the exit code is 0 (round 27, Gemini Cut 2 #5: ``status --verify`` with a missing object, a partial ``get`` and a
        failed ``undo`` said ``"ok": true`` beside a non-zero exit)."""
        doc = getattr(self, "_doc", None)
        if self.json and doc is not None:
            said = self._details()
            self.out.write(json.dumps({"schema": 1, "ok": code == 0, **doc, **said}, sort_keys=True) + "\n")
            self._doc = None

    def refusal(self, r: Refusal) -> None:
        store = self.typed_store()
        r = Refusal(r.code, names.with_store(r.reason, store), names.with_store(r.hint, store), r.exit_code, diagnosed=r.diagnosed)
        if self.json:
            said = self._details()
            if self.lines:          # what was done before it stopped: a person has read it by now
                said["lines"] = self.lines
            self.out.write(json.dumps({"schema": 1, "ok": False, "code": r.code, "reason": r.reason, "hint": r.hint, **said}, sort_keys=True) + "\n")
        else:
            self.err.write(f"Error: {_shown(r.reason)}\n" + (f"Hint: {_shown(r.hint)}\n" if r.hint else ""))


def default_label() -> str:
    """This machine's label for the records: the host name made into what the format accepts (letters, digits, ``.``, ``_``, ``-``; at most 32)."""
    clean = re.sub(r"[^A-Za-z0-9._-]+", "-", socket.gethostname()).strip("-.")[:32]
    return clean or "machine"


def _me(store: Store) -> "str | None":
    """The token's account, or ``None`` when the server does not say (then no warning about another account's version is made)."""
    try:
        return account_of(store)
    except Refusal:
        return None


def account_of(store: Store) -> str:
    """The Seafile account of the token (``/api2/account/info/``): the server vouches for it."""
    info = store.client._json_or_none("/api2/account/info/", lost_raises=True) if hasattr(store.client, "_json_or_none") else None
    email = info.get("email") if isinstance(info, dict) else None
    if not isinstance(email, str) or not email:
        raise Refusal("no-account", "the server did not say which account this is", "check the login, or: sfblob init ADDRESS")
    return email


def _quota_full(store: Store) -> "str | None":
    """``"X of Y used"`` when the account's quota is nearly used up (the owner's: the one that counts), else ``None``."""
    from .. import quota
    if not library_access(store).mine:
        return None                                                     # a shared writer's bytes count against the owner's quota, which this account cannot read: say nothing it does not know
    try:
        q = quota.account_quota(store.client)
    except Exception:  # noqa: BLE001 - informational
        return None
    if q is None or q[0] < q[1] * 0.98:
        return None
    return f"{_size(q[0])} of {_size(q[1])} used"


def _modifier_of(store: Store, layer: Any) -> "tuple[str, str, int] | None":
    """Who the server says wrote this layer's file: ``(account, name, listed time)`` from the entry of the layer in its folder (every directory entry carries ``modifier_*``)."""
    folder, _, leaf = layer.path.rpartition("/")
    try:
        listing = store._listing(f"{store.root}/{folder}", fresh=True)
    except (StoreError, SeafileAPIError):
        return None
    for e in (listing.entries if listing is not None else []):
        if e.get("name") == leaf and e.get("modifier_email"):
            return str(e["modifier_email"]), str(e.get("modifier_name") or e["modifier_email"]), int(e.get("mtime") or 0)
    return None


def _who_wrote(store: Store, st: Any, path: str, h: str) -> "tuple[str, str, int] | None":
    """Who the server says wrote the newest stored version of *path* (the layer whose entry has hash *h*): ``get`` says it when it leaves a different local file alone."""
    for layer in sorted(st.valid_layers(), key=lambda x: x.key, reverse=True):
        ent = ov.entries_of(layer).get(path)
        if ent is not None and ent[0] == h:
            return _modifier_of(store, layer)
    return None


def _ask_on_a_terminal(question: str) -> "bool | None":
    """The answer, or ``None`` when none can be had."""
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:          # Windows reports the NUL device as a terminal (W361): nobody is there, which is not the same as a no
        print()
        return None


@dataclass
class Machine:
    """What the commands need from this machine; the tests build one over temporary folders and the stub."""

    home: str
    config_dir: Path
    cache_dir: "Path | None" = None
    flavor: Flavor = "windows" if os.name == "nt" else "posix"
    cwd: "Callable[[], str]" = field(default=os.getcwd)
    env: "dict[str, str]" = field(default_factory=lambda: dict(os.environ))
    label: str = field(default_factory=default_label)
    open_store: "Callable[[str], Store] | None" = None            # address -> Store; ``None``: the 0.11 opener (a real server)
    objects_dir: "Path | None" = None                              # the 0.11 object cache (``None``: its default, which ``$SFBLOB_CACHE`` moves); NOT the record cache ``cache_dir``
    now: "Callable[[], float] | None" = None
    wsl_mounts: "dict[str, str] | None" = None
    git_config: "Callable[[str], str | None] | None" = None   # a key of this machine's git config (``machine_here`` sets it: a test never reads the real one)
    dry_run: bool = False                    # set by ``run`` from the command line; every store opened gets it
    open_caches: "list[MetaCache]" = field(default_factory=list)  # the record caches a command opened: closed when it ends (a locked file on Windows otherwise)
    no_cache: str = ""                       # why a cache this machine should have could not be had at all
    confirm: "Callable[[str], bool | None] | None" = None         # asks one yes/no question (``None``: no answer); unset: no terminal, so ``--yes`` is required
    libraries: "Callable[[], list[str]] | None" = None            # the names of the libraries the login can see (``init`` with no address)

    @property
    def roots(self) -> "names.Roots":
        return names.Roots(self.config_dir / "roots.json")

    def realpath(self, path: str) -> str:
        return os.path.realpath(path)

    def typed(self, path: str, *, to_write: bool = False) -> str:
        """The full path of a word a person typed for a file or folder on this disk.  Refused when Windows would open the entry beside it (W786, W792); *to_write*: also when none is there."""
        full = os.path.join(self.cwd(), path)
        if to_write and (listed := names.file_by_a_short_name(full)):
            raise Refusal("name", f"{_quote(full)} is a short name of {_quote(listed)}; nothing was changed", "type the long name")
        if odd := names.opened_as_another(full) or (full if to_write and self.flavor == "windows" and ends_in_a_dot(path) else None):
            raise Refusal("name", f"{_quote(odd)}: {NOT_OPENED}", "rename it where it was made (WSL or Linux); nothing was changed")
        return full


# ---- the machine's list of stores ---------------------------------------------------------------------------------------------------------------------
def _save(m: Machine, data: "dict[str, Any]") -> None:
    m.config_dir.mkdir(parents=True, exist_ok=True, mode=0o700)          # file names and addresses: not for other accounts on this machine
    write_atomic(m.config_dir / CONFIG_FILE, json.dumps(data, sort_keys=True, indent=1).encode("utf-8"))


def _name_of(m: Machine, entry: "dict[str, Any]", real: str) -> str:
    try:
        return names.name_of(real, flavor=m.flavor, home=m.realpath(m.home), wsl_mounts=m.wsl_mounts)
    except NamesError as exc:
        raise Refusal("name", str(exc), exc.hint) from None


# ---- init ---------------------------------------------------------------------------------------------------------------------------------------------
def _store_made_by_011(store: Store) -> "str | None":
    """Say what a 0.11 store looks like: pins, or objects and no ``layers/`` or ``pending/``.
    Costs one or two listings; ``None`` for an overlay store, an empty store, or when the server does not answer."""
    try:
        names_here = {str(e.get("name")) for e in store._list(store.root)}
        if names_here & set(OUR_FOLDERS):          # any of them: a 0.12 store whose ``layers`` somebody deleted was called a 0.11 one
            return None
        pins_here = [e for e in store._list(f"{store.root}/pins") if e.get("type") == "dir"]
        if pins_here:
            return _n(len(pins_here), "pin")
        if "blobs" in names_here and any(store._list(f"{store.root}/blobs")):
            return "objects and no pins"
    except (StoreError, SeafileAPIError):
        return None
    return None


def _quote(path: str) -> str:
    """A path in a hint a person can paste."""
    return shell_quote(path)


def undo_command(name: str) -> str:
    """``sfblob undo NAME`` as a person can paste it."""
    return f"sfblob undo {'-- ' if name.startswith('-') else ''}{shell_quote(name)}"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open_regular_ro(path) as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _pure(flavor: Flavor) -> "type[PurePath]":
    return names._pure(flavor)


# ---- delete and undo ----------------------------------------------------------------------------------------------------------------------------------
def _rewritten(spelled: str, on_disk: str, windows: bool) -> bool:
    """Whether a disk gives one path for both names.  Windows ignores more than case: dots and blanks at the end, and a short name (``LONGFI~1.TXT``) is another file's (W766)."""
    one, two = spelled.split("/"), on_disk.split("/")
    return len(one) == len(two) and all(names.fold(a) == names.fold(b) or windows and (names.fold(a.rstrip(". ")) == names.fold(b) or re.search(r"~\d", a) is not None) for a, b in zip(one, two, strict=True))


def _through_a_link(path: str, windows: bool) -> bool:
    """Whether a folder of *path*, or its end, is a link: it then names another place, however alike the two are spelled."""
    at = Path(os.path.normpath(path) if windows else path)          # Windows takes the ``..`` out before it looks at the disk
    return any(names.is_link_or_junction(part) for part in (at, *at.parents))


def ends_in_a_dot(typed: str) -> bool:
    """Whether a part of the typed path ends in a dot or a blank: Windows never opens an entry of that name, whatever it answers."""
    return _dotted(typed) > 0


def _dotted(path: str) -> int:
    return sum(part[-1:] in (".", " ") and part not in (".", "..") for part in re.split(r"[\\/]", path))


def another_answers(m: Machine, typed: str, on_disk: str) -> bool:
    """Whether Windows dropped a dot or a blank of *typed*, so that *on_disk* is the entry beside it.  Then the word is a stored name or nothing: the same ``delete`` a second time took the
    neighbour (W792).  Where there is no neighbour the disk gives the word back whole, and it means the file of this folder, not one of that name in home."""
    return m.flavor == "windows" and _dotted(os.path.normpath(typed)) > _dotted(on_disk)


def by_a_short_name(m: Machine, typed: str, name: str) -> bool:
    """Whether a part of *typed* is a short name (``LONGFI~1.TXT``) of the same part of the stored *name*.  A command that hides or replaces does not take one: a second ``delete`` of a stored
    ``longfi~1.txt`` took the long-named file (W792).  The parts are compared from the end, so a short name on the way to home or to a root changes nothing.  Names outside home
    (``+abs/...``) have every part compared, for another machine stores there too (W817); only the way to %TEMP% may be short, for Windows itself often spells it so."""
    if m.flavor != "windows":
        return False
    temp = os.path.normcase(os.path.join(tempfile.gettempdir(), ""))
    at = os.path.normpath(os.path.join(m.cwd(), typed))
    for kept in reversed(name.split("/")[1 if name.startswith("+") else 0:]):
        if name.startswith("+abs/") and temp.startswith(os.path.normcase(os.path.join(at, ""))):
            return False
        if names.is_link_or_junction(Path(at)):          # a name of its own unless that is short too (W816), and what stands before it is another path
            return names.fold(names.listed_name(at)) != names.fold(os.path.basename(at))
        at, part = os.path.split(at)
        if re.search(r"~\d", part) is not None and names.fold(part) != names.fold(kept):
            return True
    return False


def as_typed(m: Machine, typed: str, on_disk: str) -> "str | None":
    """The name of the path *typed* as it was typed, where the disk spells it *on_disk* and it is the same path: that may be another stored file (W713).  Not through a link: ``put`` stored
    what is behind a link ``Docs -> docs`` as ``docs``, and an older ``Docs`` was given back for it (W776)."""
    full = os.path.join(m.realpath(m.cwd()), typed)
    if _through_a_link(full, m.flavor == "windows"):
        return None
    try:
        spelled = names.name_of(os.path.normpath(full), flavor=m.flavor, home=m.realpath(m.home), wsl_mounts=m.wsl_mounts)
    except NamesError:          # typed through a link whose own name is none (``/c`` for ``/mnt/c``): the path it leads to has one, and that is what `put` stored (W730)
        return None
    return spelled if spelled != on_disk and _rewritten(spelled, on_disk, m.flavor == "windows") else None


def _candidates(m: Machine, entry: "dict[str, Any]", typed: str, known: "Callable[[str], object]") -> "list[str]":
    """The stored names a typed word may mean, the path reading first (``delete`` and ``undo`` look for records, not for files, so they cannot tell by what is on disk).
    *known*: whether there is a record of a name; the path is read as it was typed when there is one of that, else as the disk spells it."""
    trimmed = typed.rstrip("/\\")
    out: "list[str]" = []
    try:
        full = os.path.join(m.cwd(), typed)
        on_disk = names.name_of(m.realpath(full), flavor=m.flavor, home=m.realpath(m.home), wsl_mounts=m.wsl_mounts)
        spelled = as_typed(m, typed, on_disk)
        if spelled is not None and known(spelled):
            out.append(spelled)
        elif not another_answers(m, typed, on_disk):
            out.append(on_disk)
    except NamesError:
        pass
    nm = trimmed.replace("\\", "/")
    if nm and nm not in out:
        out.append(nm)
    return out


def _ask(m: Machine, question: str, yes: bool) -> None:
    if yes:
        return
    answer = None if m.confirm is None else m.confirm(question)
    if answer is None:
        raise Refusal("needs-yes", "this asks a question and there is no terminal to answer it", "run it again with --yes")
    if not answer:
        raise Refusal("declined", "nothing was changed")


def _size(n: int) -> str:
    value = float(n)
    for unit in ("bytes", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return (f"{int(value)} byte{'' if int(value) == 1 else 's'}") if unit == "bytes" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{n} byte{'' if n == 1 else 's'}"


_AGE = re.compile(r"^(\d{1,4})(d|w|h|min)$")


def _view_at(st: Any, text: "str | None", now: "int | None" = None) -> "dict[str, tuple[str, int, int, bool]]":
    return reading_at(st, text, now)[0]


def reading_at(st: Any, text: "str | None", now: "int | None" = None) -> "tuple[dict[str, tuple[str, int, int, bool]], dict[str, int]]":
    """The namespace as ``--at`` says: a **layer id** (6 or more hex digits: that layer and the layers it had seen), an **age** (``30d``, ``2w``, ``6h``, ``90min``: by the server's own newest
    listed time, never the client's clock) or an **ISO date** (a date alone is the end of that day).  Every delete record applies in every reading (delete removes from history)."""
    result: tuple[dict[str, tuple[str, int, int, bool]], dict[str, int]] = st.reading(**_moment(st, text, now))
    return result


def layers_at(st: Any, text: "str | None", now: "int | None" = None) -> "dict[str, Any]":
    """The winning layer for each visible path in the reading ``--at`` names."""
    result: dict[str, Any] = st.view_layers(**_moment(st, text, now))
    return result


def deleted_since(st: Any, text: "str | None", view: "dict[str, Any]", now: "int | None" = None) -> "list[str]":
    """The files of the version *text* names that *view*, its reading, does not give back as they were, and those it gives that were not in it, because of a ``delete`` made after it.  The reading itself leaves them out by
    design (a delete removes from history); without a word a part of a version was taken for the whole of it, while the time to undo ran out (W682)."""
    when = _moment(st, text, now)
    if not when:
        return []
    if "upto" in when:
        seq = next(x.obj["seq"] for x in st.valid_layers() if x.id == when["upto"])
        before = [d for d in st.deletes if d.obj["seq"] < seq]
    else:
        before = [d for d in st.deletes if d.mtime <= when["at_date"]]
    if len(before) == len(st.deletes):
        return []
    whole = replace(st, deletes=before).reading(**when)[0]
    return sorted(path for path in whole.keys() | view.keys() if view.get(path) != whole.get(path))


def say_deleted_since(p: Printer, gone: "list[str]", at: str, view: "dict[str, Any]") -> None:
    """*gone* as :func:`deleted_since` gives it, of what the command showed.  With one layer deleted (``delete --at``) an older version is there in its place, with files the deleted one did not hold."""
    end = "`sfblob ls --deleted` lists what `sfblob undo` can still bring back"
    if left := [path for path in gone if path not in view]:
        p.note(f"Note: {_n(len(left), 'file')} of the version of {at} {'was' if len(left) == 1 else 'were'} deleted since and {'is' if len(left) == 1 else 'are'} left out (first: {left[0]}): {end}")
    if older := [path for path in gone if path in view]:
        p.note(f"Note: what the version of {at} held was deleted since in part, and an older version is given of {_n(len(older), 'file')} (first: {older[0]}): {end}")


def _moment(st: Any, text: "str | None", now: "int | None") -> "dict[str, Any]":
    """What ``--at`` *text* means, as the arguments of ``Store.reading``."""
    if text is None:
        return {}
    if overlay_ops.ID_PREFIX.fullmatch(text):
        try:
            return {"upto": overlay_ops.resolve_layer(st, text)}
        except overlay_ops.OpsRefusal as exc:
            raise Refusal(exc.code, exc.reason, exc.hint) from None
    age = _AGE.match(text)
    if age:
        return {"at_date": int((now if now is not None else overlay_ops.server_floor(st)) - int(age.group(1)) * {"d": 86400, "w": 7 * 86400, "h": 3600, "min": 60}[age.group(2)])}
    try:
        from datetime import datetime, time as dtime
        when = parse_iso_time(text.replace(" ", "T"))
        if len(text) == 10:
            when = datetime.combine(when.date(), dtime(23, 59, 59))
        return {"at_date": int(when.timestamp())}
    except ValueError:
        raise Refusal("bad-at", f"{text!r} is not a layer id, an age or a date", "an id is 6 or more hex digits (the id put printed); an age is 30d, 2w, 6h or 90min; a date is 2026-11-01 or 2026-11-01T10:30") from None


def _what(rec: Any) -> str:
    return rec.obj["path"] if rec.obj["path"] is not None else "layer " + str(rec.obj["layer"])[:12]


# ---- config -------------------------------------------------------------------------------------------------------------------------------------------
_DURATION = re.compile(r"^(\d+)(d|w|h|min)$")


STORE_SETTINGS = ("wait",)


def parse_duration(text: str) -> int:
    """``7d``, ``2w``, ``6h``, ``90min`` in seconds (no months or years: they are not fixed lengths)."""
    mt = _DURATION.match(text.strip())
    if mt is None:
        raise Refusal("bad-value", f"{text!r} is not a length of time", "write it as 7d, 2w, 12h or 90min")
    return int(mt.group(1)) * {"d": 86400, "w": 7 * 86400, "h": 3600, "min": 60}[mt.group(2)]


def _show_wait(seconds: int) -> str:
    return f"{seconds // 86400} days" if seconds % 86400 == 0 else (f"{seconds // 3600} hours" if seconds % 3600 == 0 else f"{seconds} seconds")


def _setting_now(st: Any, name: str) -> "tuple[Any, bool]":
    rec = st.setting(name)
    if rec is not None:
        return rec.obj["value"], True
    return settings_mod.DEFAULT_WAIT, False


_SUBSET = re.compile(r"^(\d{1,4})/(\d{1,4})$")
