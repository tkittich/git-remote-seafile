"""What every overlay command shares: the printer, the machine, the housekeeping run a command starts, and small helpers."""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import time
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Any, TextIO


from ..client import SeafileAPIError, SeafileConnectionError
from . import format_v1 as fmt
from . import names, overlay_hk as hk_mod, overlay_ops, recover, settings as settings_mod
from . import overlay as ov
from . import runs as runs_mod
from .names import Flavor, NamesError
from .metacache import MetaCache
from .overlay_session import (CONFIG_FILE, EXIT_REFUSED, Access, Refusal, Session, _n, library_access, load_config, open_address, open_session, read_warning,  # noqa: F401
                              require_write, session_of)
from .store import Store, StoreError, StoreTransportError


EXIT_USAGE, EXIT_TRANSPORT, EXIT_PARTIAL = 2, 3, 4


#: C0 (but tab and newline), DEL and C1: a stored file name or a server's words must not drive the terminal that shows them (THREAT_MODEL.md row 3)
_CONTROLS = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _shown(text: str) -> str:
    return _CONTROLS.sub(lambda m: f"\\x{ord(m.group()):02x}", text)


class Printer:
    """The one place output is made: plain lines, or (``--json``) one document."""

    def __init__(self, as_json: bool, out: TextIO, err: TextIO) -> None:
        self.json, self.out, self.err = as_json, out, err
        self.lines: "list[str]" = []
        self._noted: "set[str]" = set()
        self._lock = threading.Lock()                # the progress thread writes notes while the command writes

    def line(self, text: str) -> None:
        if not self.json:
            self.out.write(_shown(text) + "\n")
        self.lines.append(text)

    def note(self, text: str) -> None:
        with self._lock:
            if not self.json and text not in self._noted:                # the same sentence twice in one command is said once (a non-owner's status said it three times)
                self._noted.add(text)
                self.err.write(_shown(text) + "\n")

    def progress(self, text: str) -> None:
        """A "still working" line: for a person at a terminal only, never into a pipe or a log (round 34, Opus E3)."""
        if getattr(self.err, "isatty", lambda: False)():
            self.note(text)

    def result(self, payload: "dict[str, Any]") -> None:
        if self.json:
            self._doc: "dict[str, Any] | None" = payload               # written by ``finish`` once the exit code is known

    def finish(self, code: int) -> None:
        """The one JSON document of a command that did not refuse: ``ok`` says whether the exit code is 0 (round 27, Gemini Cut 2 #5: ``status --verify`` with a missing object, a partial ``get`` and a
        failed ``undo`` said ``"ok": true`` beside a non-zero exit)."""
        doc = getattr(self, "_doc", None)
        if self.json and doc is not None:
            self.out.write(json.dumps({"schema": 1, "ok": code == 0, **doc}, sort_keys=True) + "\n")
            self._doc = None

    def refusal(self, r: Refusal) -> None:
        if self.json:
            self.out.write(json.dumps({"schema": 1, "ok": False, "code": r.code, "reason": r.reason, "hint": r.hint}, sort_keys=True) + "\n")
        else:
            self.err.write(f"Error: {r.reason}\n" + (f"Hint: {r.hint}\n" if r.hint else ""))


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
    info = store.client._json_or_none("/api2/account/info/") if hasattr(store.client, "_json_or_none") else None
    email = info.get("email") if isinstance(info, dict) else None
    if not isinstance(email, str) or not email:
        raise Refusal("no-account", "the server did not say which account this is", "check the login, or: sfblob init ADDRESS")
    return email


def _quota_full(store: Store) -> "str | None":
    """``"X of Y used"`` when the account's quota is nearly used up (the owner's: the one that counts), else ``None``."""
    from ..snapshot import payload_guards
    if not library_access(store).mine:
        return None                                                     # a shared writer's bytes count against the owner's quota, which this account cannot read: say nothing it does not know
    try:
        q = payload_guards._account_quota(store.client)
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
    """Who the server says wrote the newest stored version of *path* (the layer whose entry has hash *h*): ``get`` says it when it leaves a different local file alone (round 25)."""
    for layer in sorted(st.valid_layers(), key=lambda x: x.key, reverse=True):
        ent = ov.entries_of(layer).get(path)
        if ent is not None and ent[0] == h:
            return _modifier_of(store, layer)
    return None


def _ask_on_a_terminal(question: str) -> bool:
    return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")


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
    objects_dir: "Path | None" = None                              # the 0.11 object cache (``None``: its default, which ``$SFBLOB_CACHE`` moves); NOT the record cache ``cache_dir`` (round 28, Gemini 4.4)
    open_vault: "Callable[[str], Store] | None" = None            # address -> a vault's payload, read-only (``migrate --from-payload-vault``); ``None``: the 0.11 opener
    now: "Callable[[], float] | None" = None
    wsl_mounts: "dict[str, str] | None" = None
    git_config: "Callable[[str], str | None] | None" = None   # a key of this machine's git config (``machine_here`` sets it: a test never reads the real one)
    dry_run: bool = False                    # set by ``run`` from the command line; every store opened gets it
    open_caches: "list[MetaCache]" = field(default_factory=list)  # the record caches a command opened: closed when it ends (a locked file on Windows otherwise)
    confirm: "Callable[[str], bool] | None" = None                # asks one yes/no question; ``None``: no terminal, so ``--yes`` is required
    libraries: "Callable[[], list[str]] | None" = None            # the names of the libraries the login can see (``init`` with no address)

    @property
    def roots(self) -> "names.Roots":
        return names.Roots(self.config_dir / "roots.json")

    def realpath(self, path: str) -> str:
        return os.path.realpath(path)


# ---- the machine's list of stores ---------------------------------------------------------------------------------------------------------------------
def _save(m: Machine, data: "dict[str, Any]") -> None:
    m.config_dir.mkdir(parents=True, exist_ok=True)
    tmp = m.config_dir / (CONFIG_FILE + ".tmp")
    tmp.write_text(json.dumps(data, sort_keys=True, indent=1), encoding="utf-8", newline="\n")
    os.replace(tmp, m.config_dir / CONFIG_FILE)


def _name_of(m: Machine, entry: "dict[str, Any]", real: str) -> str:
    try:
        return names.name_of(real, flavor=m.flavor, home=m.realpath(m.home), wsl_mounts=m.wsl_mounts)
    except NamesError as exc:
        raise Refusal("name", str(exc), exc.hint) from None


# ---- init ---------------------------------------------------------------------------------------------------------------------------------------------
def _store_made_by_011(store: Store) -> "str | None":
    """Say what a 0.11 store looks like (round 27, DeepSeek 7.7: only a store with pins was recognised, and a bare 0.11 ``put`` writes none): pins, or objects and no ``layers/`` or ``pending/``.
    Costs one or two listings; ``None`` for an overlay store, an empty store, or when the server does not answer."""
    try:
        names_here = {str(e.get("name")) for e in store._list(store.root)}
        if "layers" in names_here or "pending" in names_here:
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
    """A path in a hint a person can paste: quoted when it holds a space."""
    return f'"{path}"' if " " in path else path


def _more_to_do(store: Store, runs: "dict[str, Any]", last: int) -> bool:
    """Did the newest finished run say it left work (``more`` in its done body)?  One request, asked only inside the day's wait."""
    try:
        newest = next(name for name, r in runs.items() if r.finished == last)
        data = store.client.get_file_bytes(store.repo_id, f"{store.root}/gc/runs/{newest}.done", max_bytes=fmt.MAX_COMPRESSED)
        return bool(isinstance(json.loads(data.decode("utf-8")), dict) and json.loads(data.decode("utf-8")).get("more"))
    except (StopIteration, ValueError, AttributeError, UnicodeDecodeError, SeafileAPIError, StoreError):
        return False


def _housekeep_daily(m: Machine, p: Printer, sess: Session) -> "dict[str, Any] | None":
    """Round 25 (A8): the housekeeper runs by itself, **at most once a day, at the end of a put or a delete**, and only when the store's setting is ``tombstone`` or ``auto`` (the default,
    ``report-only``, and ``off`` run nothing).  "A day" is by the store's own listed times (the newest finished run against the newest record), never this machine's clock.  A failure is a
    note, never a failure of the command that was asked for."""
    try:
        store, writer = sess.store, sess.writer
        st = writer.read_store()
        mode = _setting_now(st, "housekeeping")[0]
        if mode not in ("tombstone", "auto"):
            return None
        if not st.layers and not st.pending:
            return None                                                 # round 27 (Gemini 3.2.2): a store with nothing in it has nothing to housekeep, and is "not an overlay store" until its first put
        runs = runs_mod.runs(store)
        last = max((r.finished for r in runs.values() if r.finished is not None), default=None)
        now_hint = overlay_ops.server_now(store, st, local_fallback=True)       # only decides whether to *try*; the run's own decisions use its run file's listed time
        if last is not None and last > now_hint + hk_mod.DAY:
            p.note("Note: the newest housekeeping run is listed in the future (the server's clock was ahead?): it is ignored")
            last = None                                                 # round 27 (Opus 2c): a done file stamped ahead would shut the gate until then
        if last is not None and now_hint - last < hk_mod.DAY - ov.DRIFT:        # a day less the drift: the done file is written seconds after the command started, so "the same time every day" is a day minus those seconds (Opus 2a)
            if not (now_hint - last >= hk_mod.CATCH_UP and _more_to_do(store, runs, last)):
                return None                                             # ... unless the last run left work: then an hour is enough
        report = hk_mod.Housekeeper(store, m.label, local_now=m.now or time.time, writer=writer).report()
    except (StoreError, SeafileAPIError, SeafileConnectionError, StoreTransportError) as exc:
        p.note(f"Note: housekeeping did not run: {exc}")
        return None
    if report.refused:
        p.note(f"Note: housekeeping did not run: {report.refused}")
        return None
    for n in report.notes:
        p.note(f"Note: {n}")
    done = {"tombstoned": len(report.tombstoned), "rescued": len(report.rescued), "deleted": len(report.deleted), "freed_bytes": report.freed_bytes, "mode": report.mode}
    if report.tombstoned or report.deleted or report.rescued:
        p.line(f"housekeeping ({report.mode}): set aside {_n(len(report.tombstoned), 'object')}, deleted {_n(len(report.deleted), 'quarantined object')}, {_size(report.freed_bytes)} freed"
               + (f", brought back {_n(len(report.rescued), 'object')} that something still names" if report.rescued else ""))
    return done


def _housekeep_when_due(m: Machine, p: Printer, given: "str | None", sess: "Session | None" = None) -> "dict[str, Any] | None":
    """Round 26: a plain ``status`` runs the daily housekeeper too (not ``ls``, which only reads; the guide: "from any command when due, but only when the account can write").  A person who deletes and walks away
    must still get the quota back: the run at the end of the ``delete`` found nothing due (the wait had not passed), so without this nothing would run until the next ``put`` or ``delete``.
    A read-only share, a store that is not set up, or a failure is silence: the command that was asked for is not this one's to fail."""
    try:
        sess = sess or open_session(m, given)
        sess.require_write()
    except (Refusal, StoreError, SeafileAPIError, SeafileConnectionError, StoreTransportError):
        return None
    return _housekeep_daily(m, p, sess)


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


def _rescue_any(store: Store, sha: str) -> bool:
    """A tombstone first, then the library's own trash (draft 12 section 4 (6) and round 24)."""
    return _rescue(store, sha) or recover.restore_from_trash(store, sha)


def _folds_case(m: Machine) -> bool:
    return m.flavor == "windows" or sys.platform == "darwin"


def _pure(flavor: Flavor) -> "type[PurePath]":
    return names._pure(flavor)


# ---- delete and undo ----------------------------------------------------------------------------------------------------------------------------------
def _candidates(m: Machine, entry: "dict[str, Any]", typed: str) -> "list[str]":
    """The stored names a typed word may mean, the path reading first (``delete`` and ``undo`` look for records, not for files, so they cannot tell by what is on disk)."""
    trimmed = typed.rstrip("/\\")
    out: "list[str]" = []
    try:
        out.append(names.name_of(m.realpath(os.path.join(m.cwd(), typed)), flavor=m.flavor, home=m.realpath(m.home), wsl_mounts=m.wsl_mounts))
    except NamesError:
        pass
    nm = trimmed.replace("\\", "/")
    if nm and nm not in out:
        out.append(nm)
    return out


def _ask(m: Machine, question: str, yes: bool) -> None:
    if yes:
        return
    if m.confirm is None:
        raise Refusal("needs-yes", "this asks a question and there is no terminal to answer it", "run it again with --yes")
    if not m.confirm(question):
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
    """The namespace as ``--at`` says: a **layer id** (6 or more hex digits: that layer and the layers it had seen), an **age** (``30d``, ``2w``, ``6h``, ``90min``: by the server's own newest
    listed time, never the client's clock) or an **ISO date** (a date alone is the end of that day).  Every delete record applies in every reading (delete removes from history)."""
    if text is None:
        return st.view_entries()
    if overlay_ops.ID_PREFIX.match(text):
        try:
            return st.view_entries(upto=overlay_ops.resolve_layer(st, text))
        except overlay_ops.OpsRefusal as exc:
            raise Refusal(exc.code, exc.reason, exc.hint) from None
    age = _AGE.match(text)
    if age:
        return st.view_entries(at_date=int((now if now is not None else overlay_ops.server_floor(st)) - int(age.group(1)) * {"d": 86400, "w": 7 * 86400, "h": 3600, "min": 60}[age.group(2)]))
    try:
        from datetime import datetime, time as dtime
        when = datetime.fromisoformat(text.replace(" ", "T"))
        if len(text) == 10:
            when = datetime.combine(when.date(), dtime(23, 59, 59))
        return st.view_entries(at_date=int(when.timestamp()))
    except ValueError:
        raise Refusal("bad-at", f"{text!r} is not a layer id, an age or a date", "an id is 6 or more hex digits (the id put printed); an age is 30d, 2w, 6h or 90min; a date is 2026-11-01 or 2026-11-01T10:30") from None


def _what(rec: Any) -> str:
    return rec.obj["path"] if rec.obj["path"] is not None else "layer " + str(rec.obj["layer"])[:12]


# ---- config -------------------------------------------------------------------------------------------------------------------------------------------
_DURATION = re.compile(r"^(\d+)(d|w|h|min)$")


STORE_SETTINGS = ("housekeeping", "wait")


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
    return (settings_mod.DEFAULT_WAIT if name == "wait" else "report-only"), False


_SUBSET = re.compile(r"^(\d{1,4})/(\d{1,4})$")
