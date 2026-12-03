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
import re
import socket
import stat
import time
import sys
import threading
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Any, TextIO

import requests

from ..client import SeafileAPIError, SeafileConnectionError
from ..snapshot.common import SnapshotError
from . import cache as cache_mod
from . import hashcache
from . import progress
from . import pins as pins_mod
from . import format_v1 as fmt
from . import names, overlay_hk as hk_mod, overlay_ops, recover, refs, settings as settings_mod
from . import record as record_mod
from . import overlay as ov
from . import runs as runs_mod
from .names import Flavor, NamesError
from .metacache import MetaCache
from .overlay_put import FileSpec, OverlayWriter, sha256_file
from .overlay_session import (CONFIG_FILE, EXIT_REFUSED, Access, Refusal, Session, _n, library_access, load_config, open_address, open_session, read_warning,  # noqa: F401
                              require_write, session_of)
from .store import Store, StoreError, StoreTransportError, lost_connection
from .tree import is_link_or_junction

EXIT_USAGE, EXIT_TRANSPORT, EXIT_PARTIAL = 2, 3, 4


class Printer:
    """The one place output is made: plain lines, or (``--json``) one document."""

    def __init__(self, as_json: bool, out: TextIO, err: TextIO) -> None:
        self.json, self.out, self.err = as_json, out, err
        self.lines: "list[str]" = []
        self._noted: "set[str]" = set()
        self._lock = threading.Lock()                # the progress thread writes notes while the command writes

    def line(self, text: str) -> None:
        if not self.json:
            self.out.write(text + "\n")
        self.lines.append(text)

    def note(self, text: str) -> None:
        with self._lock:
            if not self.json and text not in self._noted:                # the same sentence twice in one command is said once (a non-owner's status said it three times)
                self._noted.add(text)
                self.err.write(text + "\n")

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


def replaced_versions(store: Store, st: Any, specs: "list[FileSpec]", me: "str | None", limit: int = 5, known: "dict[Path, tuple[str, int]] | None" = None) -> "list[str]":
    """Warnings for the paths this put replaces whose newest stored version another account wrote (a shared library is one namespace: told, not blocked; history keeps both).
    Round 25: the layer that gave each path its current version is found in **one pass** over the layers, and the server is asked once per such layer, never once per path."""
    if me is None:
        return []
    view = st.view_entries()
    changed: "dict[str, str]" = {}                                      # path -> the hash the view shows now
    for spec in specs:
        old = view.get(spec.path)
        if old is None or (spec.source is not None and old[1] == spec.source.stat().st_size and old[2] == spec.mtime_ns
                           and (known[spec.source][0] if known and spec.source in known else _sha256(spec.source)) == old[0]):      # the put's own hash: not read again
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


def cmd_init(m: Machine, p: Printer, args: argparse.Namespace) -> int:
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
        if e["address"] == args.address:
            p.line(f"store {n} is already set up here ({args.address})")
            p.result({"store": n, "created": False})
            return 0
    base = parsed.library_name
    name = args.store or (base if base not in stores else f"{base}-{parsed.repo_path.strip('/').replace('/', '-') or 'store'}")
    if name in stores:
        raise Refusal("name-taken", f"a store called {name!r} is already set up here ({stores[name]['address']})", "pick another name: sfblob init ADDRESS --store NAME")
    if args.dry_run:
        p.line(f"store {name}: would be set up here ({args.address}); nothing is written")
        p.result({"store": name, "created": False, "dry_run": True})
        return 0
    store.made_here = False
    store.check_root(create=True)
    if store.made_here:
        store.lock()                                    # a new store: no 0.11 object can be in it
    entry: "dict[str, Any]" = {"address": args.address}
    stores[name] = entry
    _save(m, data)
    home = m.realpath(m.home)
    p.line(f"store {name}: files under {home} are named from there")
    acc = library_access(store)
    for note in acc.notes(store, args.address):
        p.note(f"Note: {note}")
    old = _store_made_by_011(store)
    if old:
        p.line(f"this is a 0.11 store ({old}): `sfblob migrate` names what it holds under migrated/ (it changes and frees nothing)")
    p.line("next: sfblob put PATH   (stores files and folders)   or   sfblob ls")
    p.result({"store": name, "created": True, "owner": acc.owner, "mine": acc.mine, "permission": acc.permission, "shared_with": acc.shared_with})
    return 0


# ---- migrate ------------------------------------------------------------------------------------------------------------------------------------------
def cmd_migrate(m: Machine, p: Printer, args: argparse.Namespace) -> int:
    """A 0.11 store becomes readable here (BLOB_FOR_A_PERSON.md section 11): one layer per pin, one for what no pin holds; additive, nothing is freed."""
    from . import overlay_migrate
    sess = open_session(m, args.store)
    name, store = sess.name, sess.store
    sess.require_write()                                                # before a dry run too: it must not predict a success the real run refuses
    store.check_root(create=False)
    if args.from_payload_vault:
        if args.record:
            raise Refusal("usage", "--record names files of a 0.11 store and does not go with --from-payload-vault", "sfblob migrate --from-payload-vault seafile://LIBRARY/VAULT")
        return _migrate_payload(m, p, args, sess)
    if args.snapshot or args.name:
        raise Refusal("usage", "--snapshot and --name go with --from-payload-vault", "sfblob migrate --from-payload-vault seafile://LIBRARY/VAULT --snapshot REV")
    st = sess.writer.read_store()
    for given in args.record:                                           # a flag typed on the command line is checked strictly (round 27, Gemini 4.2.4): a typo must not write sha256- names with exit 0
        try:
            record_mod.parse(Path(given).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, record_mod.RecordError) as exc:
            raise Refusal("bad-record", f"{given} is not a record file ({exc})", "name a record file 0.11 wrote (its `put -r DIR --record FILE`), or leave --record out") from None
    plan = overlay_migrate.make_plan(store, st, [Path(x) for x in args.record])
    for note in plan.notes:
        p.note(f"Note: {note}")
    todo = [x for x in plan.layers if not x.already]
    if args.dry_run:
        for layer in plan.layers:
            p.line(f"{layer.folder}/: {_n(len(layer.files), 'file')}" + (" (already there)" if layer.already else ""))
        p.line(f"store {name}: would migrate {_n(len(todo), 'folder')}, {_n(sum(len(x.files) for x in todo), 'file')}"
               + ("" if store.locked else " and then stop 0.11 machines from writing to it") + "; nothing is written")
        p.result({"store": name, "dry_run": True, "folders": len(todo), "files": sum(len(x.files) for x in todo), "holes": len(plan.holes)})
        return 0
    written = 0
    failed: "list[str]" = []

    def write(what: "overlay_migrate.Plan") -> None:
        nonlocal written
        for layer, result in overlay_migrate.write_plan(sess.writer, what):
            if result.outcome == "stored":
                written += 1
                p.line(f"{layer.folder}/: {_n(len(layer.files), 'file')}")
            else:
                failed.append(layer.folder)
                p.note(f"Note: {layer.folder}/ was not written: {result.why or result.outcome}")

    write(plan)
    if not failed and not store.locked:
        # Everything is named: keep 0.11 writers out, then name once more what a 0.11 machine added while this ran (one already past its marker check can still be writing).
        store.lock()
        write(overlay_migrate.make_plan(store, sess.writer.read_store(), [Path(x) for x in args.record], every=True))
        p.line("0.11 machines can still read this store and can no longer write to it (stop any that is writing now, and run `sfblob migrate` once more if one was)")
    if plan.holes:
        by_pin: "dict[str, int]" = {}
        for pin, _h in plan.holes:
            by_pin[pin] = by_pin.get(pin, 0) + 1
        p.note("Note: pins that name objects the store does not hold (0.11 allowed it): " + ", ".join(f"{pin} ({_n(k, 'object')})" for pin, k in sorted(by_pin.items())))
    if plan.empty_pins:
        p.note("Note: empty pins, nothing to name: " + ", ".join(plan.empty_pins))
    p.line(f"store {name}: migrated {_n(written, 'folder')}" + (f", {_n(len(plan.layers) - len(todo), 'folder')} already there" if len(plan.layers) != len(todo) else "")
           + f"; {_n(plan.files, 'file')} in all, {plan.named} named from a record or the put log, the rest sha256-NAME")
    if todo:
        p.line("0.11 kept no times: every migrated file has the time of this migration and is not executable; nothing was changed or freed")
    p.line("next: sfblob ls migrated")
    p.result({"store": name, "folders": written, "already": len(plan.layers) - len(todo), "files": plan.files, "holes": len(plan.holes), "failed": failed})
    return 1 if failed else 0


def _open_vault(m: Machine, url: str) -> Store:
    if m.open_vault is not None:
        return m.open_vault(url)
    from . import cli as blob_cli
    blob_cli._PAYLOAD_VAULT = True
    try:
        return blob_cli.open_store(url, str(m.objects_dir) if m.objects_dir else None)
    finally:
        blob_cli._PAYLOAD_VAULT = False


def _migrate_payload(m: Machine, p: Printer, args: argparse.Namespace, sess: Session) -> int:
    """``migrate --from-payload-vault URL``: copy the snapshot's payload objects inside the library (server-side) and name them under ``payload/NAME/``; the vault is never changed (PLAN_0.12 D1)."""
    from . import cli as blob_cli
    from . import overlay_migrate, overlay_payload, payload_view
    name, store = sess.name, sess.store
    st = sess.writer.read_store()
    url = args.from_payload_vault
    folder = args.name or (re.sub(r"[^A-Za-z0-9._-]", "-", url.rstrip("/").rsplit("/", 1)[-1]) or "vault")
    try:
        vault = _open_vault(m, url)
        vault.check_root(create=False)
        manifest, other = blob_cli._manifest_of_vault(url, args.snapshot)
        entries = payload_view.records_from_manifest(manifest)
        plan = overlay_payload.make_plan(store, vault, st, entries, folder)
    except (StoreError, SeafileAPIError, blob_cli.UsageError, record_mod.RecordError, OSError, SnapshotError, refs.RefError) as exc:
        raise Refusal("payload-vault", str(exc), "name a vault in the store's own library: seafile://LIBRARY/VAULT; the snapshot must have a payload manifest") from None
    if other:
        p.note(f"Note: {other} other file(s) of this snapshot are kept in git, not in the payload, and are not named here")
    for path, h in plan.gone[:5]:
        p.note(f"Note: {path} ({h[:12]}) is in the snapshot's manifest but the vault no longer holds its object (a payload gc pruned it): not named")
    for path, h in plan.wrong_size[:5]:
        p.note(f"Note: {path} ({h[:12]}) is not the size the manifest says: not named")
    if plan.gone or plan.wrong_size:
        p.note(f"Note: {_n(len(plan.gone), 'file')} gone from the vault, {_n(len(plan.wrong_size), 'file')} of the wrong size")
    quota = f"{_n(plan.copy_count, 'object')} to copy, {_size(plan.copy_bytes)}: Seafile counts a server-side copy against the account's quota in full, though the disk shares the blocks"
    if args.dry_run:
        p.line(f"store {name}: would name {_n(len(plan.layer.files), 'file')} under {plan.layer.folder}/" + (" (already there)" if plan.layer.already else ""))
        p.line(f"  {quota}")
        p.result({"store": name, "dry_run": True, "files": len(plan.layer.files), "copy": plan.copy_count, "copy_bytes": plan.copy_bytes, "gone": len(plan.gone)})
        return 0
    if not plan.layer.files:
        raise Refusal("nothing", f"nothing to name: {_n(len(plan.gone), 'file')} gone from the vault, {_n(len(plan.wrong_size), 'file')} of the wrong size, and the snapshot holds no other payload file", "check the snapshot with --snapshot REV")
    if plan.copy_count:
        _ask(m, f"store {name}: {quota}. Copy?", bool(args.yes))
        failed = overlay_payload.copy_objects(store, vault, plan)
        if failed:                                                       # round 28 (Gemini 3.1, DeepSeek R28-7): nothing is named from a copy that did not finish, and an earlier snapshot's names are not replaced by a partial one
            p.line(f"store {name}: {_n(len(failed), 'object')} of {plan.copy_count} did not arrive at the right size: nothing was named; run the command again (the {plan.copy_count - len(failed)} that arrived are kept)")
            p.result({"store": name, "folder": plan.layer.folder, "files": 0, "copied": plan.copy_count - len(failed), "failed": len(failed), "gone": len(plan.gone), "wrong_size": len(plan.wrong_size)})
            return 1
    written = overlay_migrate.write_plan(sess.writer, overlay_migrate.Plan(layers=[plan.layer]))
    ok = all(r.outcome == "stored" for _l, r in written)
    p.line(f"store {name}: named {_n(len(plan.layer.files), 'file')} under {plan.layer.folder}/" + (" (already there)" if plan.layer.already else "") + f"; copied {_n(plan.copy_count, 'object')}; the vault is unchanged")
    p.line(f"next: sfblob ls {plan.layer.folder}")
    p.result({"store": name, "folder": plan.layer.folder, "files": len(plan.layer.files), "copied": plan.copy_count, "failed": 0, "gone": len(plan.gone), "wrong_size": len(plan.wrong_size)})
    return 0 if ok else 1


# ---- free ----------------------------------------------------------------------------------------------------------------------------------------------
def cmd_free(m: Machine, p: Printer, args: argparse.Namespace) -> int:
    """``sfblob free``: housekeeping run after run until nothing is due (round 28).  Each run is the ordinary one (bounded by its time budget, every guard kept, a run that dies is adopted by
    the next); this only asks for the next without waiting for the next command or the next day.  It stops when nothing is due, when a run makes no progress (and says why), at ``--max-time``,
    or at Ctrl-C."""
    sess = open_session(m, args.store)
    sess.require_write()
    store, writer = sess.store, sess.writer
    store.check_root(create=False)
    st = writer.read_store()
    mode = _setting_now(st, "housekeeping")[0]
    if mode != "auto":
        raise Refusal("not-auto", f"housekeeping is {mode}: `free` frees nothing until it is `auto`", "sfblob config housekeeping auto   (read the guide's section 4 first)")
    limit = parse_duration(args.max_time)
    clock = m.now or time.time
    started = clock()
    runs: "list[dict[str, Any]]" = []
    total_objects = total_bytes = 0
    why = "nothing is due"
    try:
        while True:
            report = hk_mod.Housekeeper(store, m.label, local_now=clock, writer=writer).report()
            deleted = len(report.deleted)
            total_objects += deleted
            total_bytes += report.freed_bytes
            left = max(len(report.due) - len(report.tombstoned), 0)
            runs.append({"run": report.run, "due": len(report.due), "deleted": deleted, "bytes": report.freed_bytes, "left": left})
            p.line(f"run {len(runs)}: freed {_n(deleted, 'object')} ({_size(report.freed_bytes)}); {left} still due" + (f"; {report.refused}" if report.refused else ""))
            for note in report.notes:
                p.note(f"Note: {note}")
            if report.refused or report.blocked:
                why = report.refused or report.blocked_why or "a guard refused"
                break
            progress = deleted + len(report.tombstoned) + len(report.adopted)
            if not report.due and not progress:
                break
            if progress == 0:
                why = "a run made no progress: see the notes above"
                break
            if clock() - started >= limit:
                why = f"--max-time {args.max_time} reached; run `sfblob free` again for the rest"
                break
    except KeyboardInterrupt:
        why = "interrupted: what a run left is adopted by the next one"
    p.line(f"store {sess.name}: freed {_n(total_objects, 'object')} ({_size(total_bytes)}) in {_n(len(runs), 'run')}; {why}")
    p.result({"store": sess.name, "runs": runs, "objects": total_objects, "bytes": total_bytes, "stopped": why})
    if why.startswith("interrupted"):
        return 130
    return 0 if why == "nothing is due" or why.startswith("--max-time") else 1


# ---- root ---------------------------------------------------------------------------------------------------------------------------------------------
def cmd_root(m: Machine, p: Printer, args: argparse.Namespace) -> int:
    if args.remove:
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


# ---- put ----------------------------------------------------------------------------------------------------------------------------------------------
@dataclass
class _Plan:
    specs: "list[FileSpec]" = field(default_factory=list)
    complete: "list[str]" = field(default_factory=list)
    lines: "list[str]" = field(default_factory=list)
    skipped: "list[str]" = field(default_factory=list)
    special: "set[str]" = field(default_factory=set)                      # of those skipped: not links but pipes, devices or sockets (the note says which)
    nested: "list[str]" = field(default_factory=list)
    bytes: int = 0
    excluded: "list[str]" = field(default_factory=list)


def _is_place(name: str) -> bool:
    """A name that is a place (home, a root, ``+abs/e``): its own folder is never complete (draft 12 section 5, rule 2)."""
    parts = name.split("/") if name else []
    if not parts:
        return True
    if parts[0] == "+abs":                                              # round 27 (Gemini C2): stated here, not read off ``anchor_length`` (which keeps the leaf of ``+abs/foo.txt``)
        if len(parts) == 1:
            return True
        if parts[1] == "unc":
            return len(parts) <= 4                                      # +abs/unc, +abs/unc/host, +abs/unc/host/share
        return len(parts) == 2 and len(parts[1]) == 1 and parts[1].isascii() and parts[1].isalpha()      # +abs/e: a whole drive; +abs/foo.txt is a file
    return parts[0].startswith("+") and len(parts) == 1                 # +work


def anchor_len(parts: "list[str]") -> int:
    return names.anchor_length(parts)


def _excluded(patterns: "list[str]", leaf: str, stored: str) -> bool:
    """``put --exclude PATTERN``: a pattern (``*``, ``?``) matches a file or folder by its own name or by its stored path."""
    import fnmatch
    nfc = lambda s: unicodedata.normalize("NFC", s)  # noqa: E731  - a macOS tree walks names in NFD; the pattern the person types is usually NFC (A11)
    leaf, stored = nfc(leaf), nfc(stored)
    return any(fnmatch.fnmatchcase(leaf, nfc(pat)) or fnmatch.fnmatchcase(stored, nfc(pat)) for pat in patterns)


def _already_there(view: "dict[str, tuple[str, int, int, bool]]", plan: "_Plan", known: "dict[Path, tuple[str, int]]") -> bool:
    """The view already holds exactly what this put would store (the same size, time and executable bit for every file, and nothing more under a folder it is complete for): no layer is written."""
    for sp in plan.specs:
        v = view.get(sp.path)
        if sp.source is None or v is None or v[1] != sp.source.stat().st_size or v[2] != sp.mtime_ns or v[3] != sp.executable:
            return False
        if (known[sp.source][0] if sp.source in known else _sha256(sp.source)) != v[0]:          # size and time can agree for different bytes (round 25: an in-place edit inside one mtime tick, two machines' exports)
            return False
    for c in set(plan.complete):
        stored = {x for x in view if x == c or x.startswith(c + "/")}
        mine = {sp.path for sp in plan.specs if sp.path == c or sp.path.startswith(c + "/")}
        if stored != mine:
            return False
    return bool(plan.specs)                                             # a new empty folder is something to store


def _put_in_flight(store: Store, st: Any) -> bool:
    """Whether another put has an unexpired pending file: what it lands may replace what the view shows now, so "already there" would leave this put without a say (round 13 F5; round 33)."""
    now = overlay_ops.server_now(store, st, local_fallback=True)
    return any(pf.obj["for"] == "put" and now <= pf.mtime + pf.obj["ttl"] + ov.DRIFT for pf in st.pending)


def _hides(view: "dict[str, tuple[str, int, int, bool]]", plan: "_Plan") -> "list[str]":
    """A folder put is complete for its folder: what the view holds there and this put does not is hidden from the view (still shown by ``ls --at``).  Said when it is half or more."""
    out = []
    for c in sorted(set(plan.complete)):
        stored = {x for x in view if x == c or x.startswith(c + "/")}
        mine = {sp.path for sp in plan.specs if sp.path == c or sp.path.startswith(c + "/")}
        gone = stored - mine
        if gone and len(gone) * 2 >= len(stored):
            out.append(f"{c}: this put hides {len(gone)} of {len(stored)} stored paths of {c} from the view; they are still there: sfblob ls PATH --at 30d")
    return out


def _quote(path: str) -> str:
    """A path in a hint a person can paste: quoted when it holds a space."""
    return f'"{path}"' if " " in path else path


def _check_child(m: Machine, entry: "dict[str, Any]", here: str, component: str, full: str) -> None:
    """A walked entry is checked like the typed top: a stored name must be storable, and in a personal store nothing directly under home may start with ``+`` (that is the tool's: round 24, C1)."""
    try:
        names.check_storable(component)
    except NamesError as exc:
        raise Refusal("name", f"{full}: {exc}", "rename it; nothing was uploaded") from None
    if here == "" and component.startswith("+"):
        raise Refusal("name", f"a folder directly under home cannot start with '+': {component}", f"rename it: {_quote(full)}")


def _plan_put(m: Machine, entry: "dict[str, Any]", typed: "list[str]", exclude: "list[str] | None" = None) -> _Plan:
    plan = _Plan()
    patterns = list(exclude or [])
    missing = [t for t in typed if not os.path.lexists(os.path.join(m.cwd(), t))]
    if missing:
        raise Refusal("missing", f"{missing[0]} does not exist" + (f" (and {len(missing) - 1} more)" if len(missing) > 1 else ""), "check the path; nothing was uploaded")
    exec_bits = m.flavor == "posix"
    roots_seen: "dict[str, str]" = {}
    done: "set[str]" = set()
    for t in typed:
        path = os.path.join(m.cwd(), t)
        if os.path.islink(path) or is_link_or_junction(Path(path)):
            target = os.path.realpath(path)
            raise Refusal("symlink", f"{t} is a symlink to {_quote(target)}", f"sfblob put {_quote(target)}" if os.path.exists(target) else "sfblob put PATH   (the link points at nothing)")
        real = m.realpath(path)
        if os.path.normcase(real) in done:
            continue                                                    # the same path typed twice is one path
        done.add(os.path.normcase(real))
        top = _name_of(m, entry, real)
        try:
            found_root = names.root_of(real, flavor=m.flavor)
        except NamesError as exc:
            raise Refusal("marker", str(exc), exc.hint) from None
        if found_root is not None:
            old = roots_seen.setdefault(found_root[0], str(found_root[1]))
            if os.path.normcase(old) != os.path.normcase(str(found_root[1])):
                raise Refusal("same-root-name", f"{old} and {found_root[1]} are both the root +{found_root[0]}", f"put them one at a time, or give one another name: sfblob root OTHER {_quote(str(found_root[1]))}")
        if os.path.isdir(real):
            own_root = found_root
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
                    if _excluded(patterns, d, sub):
                        plan.excluded.append(sub)
                        continue
                    _check_child(m, entry, here, d, full)
                    if os.path.islink(full) or is_link_or_junction(Path(full)):
                        plan.skipped.append(sub)
                        continue
                    try:
                        inner = names.default_reader(PurePath(full))
                        nested = names.parse_marker(inner) if inner is not None else None
                    except NamesError as exc:
                        raise Refusal("marker", f"{full}: {exc}", "fix or remove that .sfblob file; nothing was uploaded") from None
                    if inner is not None:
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
                    if f == names.MARKER:
                        continue                                        # a root's marker belongs to this machine's folder: restoring it elsewhere would make that folder a root (round 25)
                    if _excluded(patterns, f, sub):
                        plan.excluded.append(sub)
                        continue
                    _check_child(m, entry, here, f, full)
                    if os.path.islink(full) or is_link_or_junction(Path(full)):
                        plan.skipped.append(sub)
                        continue
                    st = os.stat(full)
                    if not stat.S_ISREG(st.st_mode):
                        plan.skipped.append(sub)                        # a pipe, a device, a socket: skipped and named (a pipe would hang the hash)
                        plan.special.add(sub)
                        continue
                    plan.bytes += st.st_size
                    plan.specs.append(FileSpec(sub, Path(full), st.st_mtime_ns, bool(exec_bits and st.st_mode & stat.S_IXUSR)))
                    count += 1
            plan.lines.append(f"{t}: {top or '(home)'}  ({_n(count, 'file')})")
        else:
            st = os.stat(real)
            if not stat.S_ISREG(st.st_mode):
                raise Refusal("not-a-file", f"{t} is not a regular file or a folder", "name a file or a folder")
            plan.bytes += st.st_size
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


def _more_to_do(store: Store, runs: "dict[str, Any]", last: int) -> bool:
    """Did the newest finished run say it left work (``more`` in its done body)?  One request, asked only inside the day's wait."""
    try:
        newest = next(name for name, r in runs.items() if r.finished == last)
        data = store.client.get_file_bytes(store.repo_id, f"{store.root}/gc/runs/{newest}.done")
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


def cmd_put(m: Machine, p: Printer, args: argparse.Namespace) -> int:
    sess = open_session(m, args.store)
    name, entry, store = sess.name, sess.entry, sess.store
    plan = _plan_put(m, entry, args.paths, args.exclude)
    for n in plan.nested:
        p.note(f"Note: {n}")
    if plan.excluded:
        p.note(f"Note: left out by --exclude: {', '.join(plan.excluded[:5])}" + (f" and {len(plan.excluded) - 5} more" if len(plan.excluded) > 5 else ""))
    outside = sorted({s.path.split("/")[1] if s.path.count("/") else s.path for s in plan.specs if s.path.startswith("+abs/")})
    if outside:
        p.note("Note: some paths are in no root, so their names depend on this machine's layout (" + ", ".join("+abs/" + o for o in outside[:3]) + "); "
               "`sfblob root NAME FOLDER` names a folder the same on every machine")
    acc = require_write(store)                                          # before a dry run too: it must not predict a success the real run refuses
    if args.dry_run:
        p.line(f"store {name}: would put {_n(len(plan.specs), 'file')}")
        for ln in plan.lines:
            p.line(ln)
        p.result({"store": name, "files": len(plan.specs), "dry_run": True})
        return 0
    if not plan.specs and not plan.complete:
        raise Refusal("nothing", "there is nothing to put", "name a file or a folder with files in it")
    writer = sess.writer
    if acc.mine:
        from . import cli as blob_cli
        warning = blob_cli.quota_warning(store.client, plan.bytes)       # the quota that counts is the owner's: 0.11's own check, reused
        if warning:
            p.note(warning)
    # each source is hashed once, from the cache where it cannot have changed (BACKLOG 11n): the "already there" check and the put share the answers
    hash_all = hashcache.hasher(m.cache_dir / hashcache.CACHE_NAME if m.cache_dir else None, bool(getattr(args, "rehash", False)), sha256_file)
    known: "dict[Path, tuple[str, int]]" = {}
    with progress.Heartbeat(p.progress) as beat:
        try:
            st0 = writer.read_store()
        except (StoreError, SeafileAPIError):
            st0 = None
        if st0 is not None:
            view0 = st0.view_entries()
            beat.set(f"reading {_n(len(plan.specs), 'file')}, {_size(plan.bytes)}")
            known = hash_all([sp.source for sp in plan.specs if sp.source is not None])
            if _already_there(view0, plan, known) and not _put_in_flight(store, st0):
                p.line(f"store {name}: already there: nothing new to store ({_n(len(plan.specs), 'file')}, {_size(plan.bytes)})")
                ran = _housekeep_daily(m, p, sess)                          # round 27 (Gemini C8): a cron that puts an unchanged folder every night is a command like any other
                p.result({"store": name, "files": len(plan.specs), "bytes": plan.bytes, "already_there": True, "layer": None, "skipped": plan.skipped, **({"housekeeping": ran} if ran else {})})
                return 0
            if not st0.layers and not st0.pending:
                old = _store_made_by_011(store)
                if old:
                    p.note(f"Note: this store was made by 0.11 ({old}): its objects have no names here yet, and this put is the first name; `sfblob migrate` names them (nothing of theirs is lost or changed)")
            for w in _hides(view0, plan):
                p.note(f"Warning: {w}")
            try:                                                            # say whose version this put replaces (told, not blocked): two machines of one account stay silent, another account is named
                for w in replaced_versions(store, st0, plan.specs, _me(store), known=known):
                    p.note(f"Warning: {w}")
            except (StoreError, SeafileAPIError):
                pass
        beat.set(f"storing {_n(len(plan.specs), 'file')}")
        writer.status = beat.set
        try:
            writer.hasher = (lambda paths: {path: known[path] if path in known else hash_all([path])[path] for path in paths}) if known else hash_all
            result = writer.put(plan.specs, complete=tuple(sorted(set(plan.complete))), skipped=tuple(plan.skipped))
        except (SeafileConnectionError, StoreTransportError):
            full = _quota_full(store)
            if full:                                                        # a library over its quota cuts the upload: the server aborts the connection (measured), which is not a network fault
                raise Refusal("quota", f"the upload was cut and the library's quota looks full ({full})", "free space (sfblob delete PATH) or ask for more quota, then run the same command again; what was stored is kept", diagnosed=True) from None
            raise
        except (StoreError, SeafileAPIError) as exc:
            raise Refusal("put", str(exc)) from None
    if not result.stored:
        if result.outcome == "unknown":                       # nobody can tell whether it landed: that is "run it again", not "refused"
            raise Refusal("unknown", result.why or "it is not known whether the put was stored", "run the same command again: it says `already there` if it was", EXIT_TRANSPORT)
        raise Refusal("put", result.why or "the put was not stored", "run it again")
    total = plan.bytes
    for w in writer.notes:
        p.note(w)
    new_bytes = sum(writer.new_objects.values())
    p.line(f"store {name}: {_n(len(plan.specs), 'file')}, {_size(total)}" + (f" ({_size(new_bytes)} new)" if new_bytes < total else ""))
    for ln in plan.lines:
        p.line(ln)
    for sk in plan.skipped[:5]:
        p.note(f"Note: {sk} is " + ("not a regular file (a pipe, device or socket)" if sk in plan.special else "a symlink") + " and was skipped")
    if result.hidden_by:
        p.note(f"Warning: the layer is stored, but a delete made while this put ran hides {_n(len(result.hidden_by), 'record')} of it: sfblob undo brings it back")
    layer = result.layer.id if result.layer else ""
    p.line(f"layer {layer[:12]}   (the id of this put)")
    hk_done = _housekeep_daily(m, p, sess)
    p.result({"store": name, "files": len(plan.specs), "bytes": total, "new_bytes": new_bytes, "layer": layer, "skipped": plan.skipped, "names": [s.path for s in plan.specs], **({"housekeeping": hk_done} if hk_done else {})})
    return 0


# ---- reading a name -----------------------------------------------------------------------------------------------------------------------------------
@dataclass
class _Target:
    typed: str
    name: str
    route: str                                  # "path" or "name"
    base: "str | None"                          # the typed absolute path (route "path")
    contents: bool = False
    top: bool = False                           # ``/``: the whole store, every form (``""`` otherwise means home: the names that do not start with ``+``)


def _under(view: "dict[str, Any]", name: str, home: bool = True) -> "list[str]":
    """The stored paths that are *name* or below it.  ``""`` is **home** (every name that does not start with ``+``) unless *home* is false, which is the whole store (``/``)."""
    if name == "":
        return sorted(p for p in view if not (home and p.startswith("+")))
    pre = name + "/"
    return sorted(p for p in view if p == name or p.startswith(pre))


def _resolve(m: Machine, entry: "dict[str, Any]", view: "dict[str, Any]", typed: str) -> _Target:
    contents = typed.endswith("/") or typed.endswith("\\") or typed == "."
    trimmed = typed.rstrip("/\\") if typed not in ("/", "\\") else ""
    absolute = m.realpath(os.path.join(m.cwd(), typed))
    try:
        as_path = names.name_of(absolute, flavor=m.flavor, home=m.realpath(m.home), wsl_mounts=m.wsl_mounts)
    except NamesError:
        as_path = None
    if as_path is not None and typed not in ("/",) and _under(view, as_path) and not (typed.startswith("+") and not os.path.exists(absolute)):
        return _Target(typed, as_path, "path", absolute, contents)
    nm = trimmed.replace("\\", "/")
    if nm == "" and typed in ("/", "\\"):
        return _Target(typed, "", "name", None, True, True)
    if _under(view, nm):
        return _Target(typed, nm, "name", None, contents)
    raise Refusal("not-found", f"{typed} is not in the store", f"sfblob ls {_quote(typed.rstrip('/').rstrip(chr(92)))}   (searches the names for it; `sfblob ls` lists what is stored)")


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


def _rescue_any(store: Store, sha: str) -> bool:
    """A tombstone first, then the library's own trash (draft 12 section 4 (6) and round 24)."""
    return _rescue(store, sha) or recover.restore_from_trash(store, sha)


def _folds_case(m: Machine) -> bool:
    return m.flavor == "windows" or sys.platform == "darwin"


def _destination(m: Machine, entry: "dict[str, Any]", tgt: "_Target", args: argparse.Namespace, stored: str, single: bool,
                 own: "tuple[PurePath, list[str]] | None") -> "tuple[str, PurePath]":
    """**The one place a ``get`` decides where a file goes** (round 24, A1): ``(safe root, target)`` for the typed path, a typed name (into this machine's own place) and ``-o DIR`` / ``-o FILE``
    alike.  Every component of what is below the root passes ``names.restore_path``; the root is where the person said, or home, or the folder of a known root, never a link-resolved parent."""
    flavor = m.flavor
    suffix = stored.split("/") if tgt.name == "" else ([] if stored == tgt.name else stored[len(tgt.name):].lstrip("/").split("/"))
    if args.output:
        out = m.realpath(os.path.join(m.cwd(), args.output))
        if single and not os.path.isdir(out) and not args.output.endswith(("/", "\\")):         # ``-o FILE``: this one file under the name the person gives it
            names.check_leaf(os.path.basename(out), flavor)
            return os.path.dirname(out), _pure(flavor)(out)
        rel = stored.split("/") if tgt.top else _restore_rel(stored, tgt.name, tgt.contents)
        return out, names.restore_path(rel, out, flavor)
    if tgt.route == "path":
        base = tgt.base or ""
        if stored == tgt.name:                                                                        # one file typed by its path: its own folder is the root
            names.check_leaf(os.path.basename(base), flavor)
            return os.path.dirname(base), _pure(flavor)(base)
        return base, names.restore_path(suffix, base, flavor)
    assert own is not None
    base_dir, rest = own
    return str(base_dir), names.restore_path([*rest, *suffix], str(base_dir), flavor)


def _fetch(store: Store, p: Printer, stored: str, h: str, tpath: Path, overwrite: bool) -> None:
    """Download and prove *h* into *tpath*.  An existing file is replaced **only after** the new one is proved (``--overwrite`` used to unlink first and lose the file when the download failed)."""
    ref = refs.full(f"sha256:{h}")
    dest = tpath
    if tpath.exists() or tpath.is_symlink():
        dest = tpath.with_name(f".sfblob-new-{os.urandom(6).hex()}")
    try:
        try:
            store.get_to(ref, dest)
        except StoreError as exc:
            if "not in the store" in str(exc) and _rescue_any(store, h):
                p.note(f"Note: {stored}: housekeeping had quarantined the object; it was brought back")
                store.get_to(ref, dest)
            else:
                raise
        if dest != tpath:
            os.replace(dest, tpath)
    finally:
        if dest != tpath:
            try:
                dest.unlink()
            except OSError:
                pass


def _prefetch_small(m: Machine, entry: "dict[str, Any]", store: Store, tgt: "_Target", args: argparse.Namespace, matched: "list[str]", view: "dict[str, Any]", single: bool,
                    own: "tuple[PurePath, list[str]] | None") -> None:
    """Round 29, slice 2b: the small objects this ``get`` will fetch come into the cache by zip task first (about a task a fan-out folder instead of three requests an object); every object is then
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


def cmd_get(m: Machine, p: Printer, args: argparse.Namespace) -> int:
    sess = open_session(m, args.store)
    name, entry, store = sess.name, sess.entry, sess.store
    read_warning(store, p)
    st = sess.writer.read_store()
    view = _view_at(st, args.at, overlay_ops.server_now(store, st))
    flavor = m.flavor
    home = m.realpath(m.home)
    restored = skipped = failed = 0
    total = 0
    transport = False
    problems: "list[str]" = []
    results: "list[dict[str, Any]]" = []
    folded: "dict[str, str]" = {}
    fold = _folds_case(m)
    plans = [(typed, _resolve(m, entry, view, typed)) for typed in args.paths]           # every typed word is resolved before anything is written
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
                first = tgt.name.split("/")[0]                          # a root whose registered folder is gone (moved or renamed): never recreate the old path (round 25)
                raise Refusal("root-moved", f"the folder this machine registered for {first} is not there ({own[0]})", f"sfblob root {first[1:]} NEWFOLDER   or   sfblob get {tgt.typed} -o DIR")
            if own is None:
                first = tgt.name.split("/")[0]
                if first.startswith("+") and first != "+abs":
                    raise Refusal("unknown-root", f"this machine has no folder for {first}", f"sfblob root {first[1:]} FOLDER   or   sfblob get {tgt.typed} -o DIR")
                raise Refusal("needs-output", f"{tgt.name} is a name from outside your own place: it is not written anywhere by itself", f"sfblob get {tgt.typed} -o DIR")
        matched = _under(view, tgt.name, home=not tgt.top)
        single = len(matched) == 1 and matched[0] == tgt.name
        if not args.dry_run and len(matched) >= 2:
            _prefetch_small(m, entry, store, tgt, args, matched, view, single, own)
        for stored in matched:
            h, size, mtime_ns, executable = view[stored]
            try:
                dest_root, target = _destination(m, entry, tgt, args, stored, single, own)
            except NamesError as exc:
                problems.append(f"{stored}: {exc}")
                failed += 1
                continue
            tpath = Path(str(target))
            line = f"restoring {stored} -> {tpath}"
            if args.dry_run:
                p.line("would " + line)
                continue
            key = str(tpath).casefold() if fold else str(tpath)
            if key in folded and folded[key] != stored:
                problems.append(f"{stored}: would replace {folded[key]} (the names differ only by case and this volume does not tell them apart): -o DIR puts it elsewhere")
                failed += 1
                results.append({"path": stored, "to": str(tpath), "status": "case clash"})
                continue
            folded[key] = stored
            if tpath.exists() or tpath.is_symlink():
                if tpath.is_file() and not tpath.is_symlink() and _sha256(tpath) == h and not args.overwrite:
                    skipped += 1
                    results.append({"path": stored, "to": str(tpath), "status": "already there"})
                    continue
                if not args.overwrite:
                    who = _who_wrote(store, st, stored, h)
                    by = f"; the stored version was written by {who[1]} ({overlay_ops.iso(who[2])})" if who is not None else ""
                    problems.append(f"{tpath}: skipped, differs{by} (--overwrite replaces it, -o DIR puts the copy elsewhere)")
                    failed += 1
                    results.append({"path": stored, "to": str(tpath), "status": "skipped, differs"})
                    continue
                if tpath.is_dir() and not tpath.is_symlink():
                    problems.append(f"{tpath}: is a folder here and a file in the store: -o DIR puts the copy elsewhere")
                    failed += 1
                    continue
            try:
                names.make_dirs_under(dest_root, tpath.parent)
                names.ensure_contained(dest_root, str(tpath.parent))
                _fetch(store, p, stored, h, tpath, bool(args.overwrite))
                names.ensure_contained(dest_root, str(tpath))                               # re-checked after the download, not only before
                try:
                    os.utime(tpath, ns=(mtime_ns, mtime_ns))
                except (OverflowError, ValueError):                                          # a record may carry any integer (round 33)
                    p.note(f"Note: {stored}: its stored time is not one this system can set; the file is restored with the time of now")
                if executable and flavor == "posix":
                    tpath.chmod(tpath.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            except (SeafileConnectionError, StoreTransportError) as exc:
                problems.append(f"{stored}: the connection failed: {exc}")
                failed += 1
                transport = True
                break
            except (NamesError, StoreError, OSError, SeafileAPIError) as exc:
                problems.append(f"{stored}: {exc}" + ("   (close the program that is using it, or put the copy elsewhere: -o DIR)" if isinstance(exc, PermissionError) else ""))
                failed += 1
                results.append({"path": stored, "to": str(tpath), "status": "failed"})
                continue
            p.line(line)
            restored += 1
            total += size
            results.append({"path": stored, "to": str(tpath), "status": "restored"})
        if transport:
            break
    for pr in problems:
        p.note(f"Skipped: {pr}")
    if transport:
        p.note("Hint: check your network connection and run the same command again; what is already there is skipped")
    if not args.dry_run:
        p.line(f"proved {_n(restored, 'file')}, {_size(total)}" + (f"; {skipped} already there" if skipped else "") + (f"; {failed} not restored" if failed else ""))
    p.result({"store": name, "restored": restored, "already_there": skipped, "failed": failed, "bytes": total, "files": results})
    return EXIT_TRANSPORT if transport else (EXIT_PARTIAL if failed else 0)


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


def cmd_delete(m: Machine, p: Printer, args: argparse.Namespace) -> int:
    sess = open_session(m, args.store)
    name, entry, store = sess.name, sess.entry, sess.store
    require_write(store)
    writer = sess.writer
    st = writer.read_store()
    view = st.view_entries()
    paths: "list[str]" = []
    layers: "list[str]" = []
    if args.at and args.paths:
        raise Refusal("usage", "--at takes a layer id and no path", "sfblob delete --at ID")
    for typed in args.paths:
        tgt = _resolve(m, entry, view, typed)
        if tgt.name == "" or _is_place(tgt.name):
            raise Refusal("whole-place", f"{typed} is the top of a place: name what to delete", "sfblob ls   (lists what is stored)")
        paths.append(tgt.name)
    if args.at:
        try:
            layers.append(overlay_ops.resolve_layer(st, args.at))
        except overlay_ops.OpsRefusal as exc:
            raise Refusal(exc.code, exc.reason, exc.hint) from None
    if not paths and not layers:
        raise Refusal("usage", "delete needs a path, or --at ID", "sfblob delete PATH")
    wait = overlay_ops.store_wait(st)
    freed = overlay_ops.freed_by(st, paths, layers, wait)
    count = sum(1 for x in view if any(x == t or x.startswith(t + "/") for t in paths)) + sum(len(ov.files_of(x)) for x in st.valid_layers() if x.id in layers)
    what_all = ", ".join([*paths, *[f"layer {i[:12]}" for i in layers]])
    plan = f"delete {what_all}: {_n(count, 'file')}; the bytes only they hold ({_size(freed)}) may be freed after {_show_wait(wait)}"
    if args.yes or args.dry_run or m.confirm is None:
        p.line(f"store {name}: {plan}")                                  # with a question the plan is the question: printed once
    if args.dry_run:
        p.result({"store": name, "paths": paths, "layers": layers, "dry_run": True, "freed_bytes": freed})
        return 0
    _ask(m, f"store {name}: {plan}?", bool(args.yes))
    try:
        done = overlay_ops.delete(writer, paths=paths, layers=layers, machine=m.label)
    except overlay_ops.OpsRefusal as exc:
        raise Refusal(exc.code, exc.reason, exc.hint) from None
    mode = st.setting("housekeeping")
    mode_name = str(mode.obj["value"]) if mode is not None else "report-only"
    out_docs = []
    for d in done:
        what = f"layer {d.target[:12]}" if d.layer else d.target
        cmd = f"sfblob undo --at {d.target[:12]}" if d.layer else f"sfblob undo {d.target}"
        if d.tied:
            p.line(f"NOT confirmed: {what} may still be in the view (a layer listed in the same second as the delete shows it, and that cannot be told from another machine's put a moment later): run `sfblob ls` and delete again if it is there")
        elif d.hidden and not d.proved:                       # success is said only of what was proved (round 34, Gemini D7)
            p.line(f"NOT confirmed: the delete of {what} is written, and the store could not be read back to prove it is hidden: run `sfblob ls`; undo until {overlay_ops.iso(d.undo_until)}: {cmd}")
        elif d.hidden:
            p.line(f"deleted {what}; undo until {overlay_ops.iso(d.undo_until)}: {cmd}")
        else:
            p.line(f"NOT deleted: {what} is still in the view after the delete was written twice (a layer listed before it still shows it): run " + (f"`sfblob ls --at {d.target[:12]}`" if d.layer else f"`sfblob ls {_quote(what)}`") + " and try again")
        out_docs.append({"target": d.target, "layer": d.layer, "record": d.record.id, "undo_until": int(d.undo_until), "free_after": int(d.free_after), "hidden": d.hidden, "retried": d.retried, "proved": d.proved, "tied": d.tied})
    can_free, why_not = hk_mod.history_allows(store.client.get_history_limit(store.repo_id), wait)
    if mode_name == "auto" and not can_free:
        p.line(f"the bytes cannot be freed from this account yet: {why_not}")           # round 28 (DeepSeek R28-3, Gemini 5.1): never a date for a promise nothing keeps
    elif mode_name == "auto":
        p.line(f"space may come back from {overlay_ops.iso(min(d.free_after for d in done) + ov.DRIFT)} at the earliest (the bytes go at the first housekeeping run after it, and your quota returns as soon as they are deleted)")
    else:
        p.line(f"housekeeping is {mode_name}: nothing is freed until `sfblob config housekeeping auto`; the files are hidden and `undo` brings them back until the date above")
    hk_done = _housekeep_daily(m, p, sess)
    p.result({"store": name, "deleted": out_docs, "housekeeping": mode_name, **({"ran": hk_done} if hk_done else {})})
    return 0 if all(d.hidden and d.proved and not d.tied for d in done) else 1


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
        if overlay_ops.ID_PREFIX.match(args.at):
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
            cands = _candidates(m, entry, typed)
            for cand in cands:
                found = overlay_ops.targets_for(st, name=cand)
                if found:
                    break
            if not found:
                under = [x for cand in cands for x in overlay_ops.below(st, cand)]
                if under:
                    raise Refusal("nothing", f"nothing was deleted at {typed} itself; deleted below it: {', '.join(under[:5])}", f"sfblob undo {under[0]}")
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
    bad = 0
    docs = []
    returned = {r.target for r in results if not r.late and r.back}      # a path that came back through one record is not failed by an older record past its deadline
    for r in results:
        if r.late and r.target in returned:
            p.note(f"Note: an older delete of {r.target} was past its undo window; what is stored now is back")
        elif r.late or not r.back:
            bad += 1
            p.note(f"Skipped: {r.note or 'nothing came back for ' + r.target}")
        else:
            p.line(f"back: {r.target} ({_n(len(r.back), 'file')})")
        docs.append({"target": r.target, "record": r.record_id, "back": r.back, "late": r.late})
    p.result({"store": name, "undone": docs})
    if bad and bad == len(results):
        return EXIT_REFUSED
    return EXIT_PARTIAL if bad else 0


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
    try:
        overlay_ops._gate(writer)
        rec = {"v": 1, "kind": "setting", "nonce": writer.token(), "seq": writer.read_store().next_seq(), "name": args.name, "value": value, "machine": m.label}
        writer.write_record("setting", rec)
        now = writer.read_store().setting(args.name)
    except (StoreError, SeafileAPIError) as exc:
        raise Refusal("setting", str(exc)) from None
    if now is None or now.obj["value"] != value:
        raise Refusal("setting-lost", f"another setting of {args.name} was written at the same moment and wins", f"run it again: sfblob config {args.name} {args.value}")
    p.line(f"{args.name} = {args.value}")
    if args.name == "housekeeping" and value == "auto":
        p.note("Note: auto frees only what a delete made free-able and housekeeping can prove; `sfblob status` says what it did and when it last ran")
    p.result({"store": name, "name": args.name, "value": value})
    return 0


# ---- status -------------------------------------------------------------------------------------------------------------------------------------------
def _staging(store: Store) -> "dict[str, int]":
    """The folders under ``staging/`` and the bytes in them (round 30: a killed batched put leaves one, and nothing else showed it).  A listing that cannot be had counts as none."""
    folders = size = 0
    try:
        for e in store.client.list_dir_checked(store.repo_id, f"{store.root}/staging", fresh=True) or []:
            if e.get("type") != "dir":
                continue
            folders += 1
            size += sum(int(f.get("size") or 0) for f in store.client.list_dir_checked(store.repo_id, f"{store.root}/staging/{e['name']}", fresh=True) or [])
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
    mode, _set = _setting_now(st, "housekeeping")
    wait = overlay_ops.store_wait(st)
    days = store.client.get_history_limit(store.repo_id) if hasattr(store.client, "get_history_limit") else None
    ok, why = hk_mod.history_allows(days, max([wait] + [d.obj["wait"] for d in live]))
    space = mode == "auto" and ok                                       # round 27 (Gemini 3.2.7): no space date while the history guard blocks freeing
    dates = hk_mod.Housekeeper._dates(st, lambda hs: {}, int(now), space=space)
    by_record = {d["record"]: d for d in dates}
    rows = []
    for d in live:
        row = by_record.get(d.id, {})
        rows.append({"id": d.id, "target": _what(d), "cmd": f"sfblob undo --at {d.id[:12]}" if d.obj["path"] is None else f"sfblob undo {_quote(d.obj['path'])}", "deleted": d.mtime, "undo_until": d.mtime + d.obj["wait"] - ov.DRIFT, "space_back": row.get("space_back")})
    keep, due_now = st.keep_set(int(now))                               # round 27 (Gemini Cut 2 #4, Opus 5a): what a run would free now, from the records already read
    sizes = {h: size for layer in st.valid_layers() for h, size, _m, _x in ov.entries_of(layer).values()}
    due = {h: sizes[h] for h in due_now if h in sizes}
    try:                                                                # round 28 (Gemini 4.3): the records say an object is due for ever, so what an ``auto`` run already deleted is dropped: only objects still listed under their own name are due
        present: "set[str]" = set()
        for xx in sorted({h[:2] for h in due}):
            listing = store._listing(f"{store.root}/blobs/{xx}", fresh=True)
            present |= {str(e.get("name")) for e in (listing.entries if listing is not None else [])}
        due = {h: size for h, size in due.items() if h in present}
    except (StoreError, SeafileAPIError):
        pass                                                            # not listable now: the records' answer stands
    try:
        runs = runs_mod.runs(store)
    except (StoreError, SeafileAPIError):
        runs = {}
    last = max((r.finished for r in runs.values() if r.finished is not None), default=None)
    dead = sum(1 for r in runs.values() if r.finished is None)
    expired = sum(1 for pf in st.pending if now > pf.mtime + pf.obj["ttl"] + ov.DRIFT)
    from ..snapshot import payload_guards
    try:
        quota = payload_guards._account_quota(store.client) if library_access(store).mine else None
    except Exception:  # noqa: BLE001 - informational
        quota = None
    try:
        reverted = hk_mod.last_revert(store.client, store.repo_id, since=now - settings_mod.RESTORE_QUIET)
    except hk_mod.HistoryUnanswered:
        reverted = None                                                 # status is information; the housekeeper's run is the one that fails closed
    if reverted is not None and reverted < now - settings_mod.RESTORE_QUIET:
        reverted = None                                                 # old news: only a restore inside RESTORE_QUIET (a week) is said
    return {"store": name, "address": entry["address"], "staging": _staging(store), "files": len(view), "objects": len(unique), "bytes": sum(unique.values()),
            "quota": quota, "reverted": reverted, "due": {"objects": len(due), "bytes": sum(due.values())}, "largest": sorted(by_top.items(), key=lambda kv: -kv[1])[:3], "layers": len(st.valid_layers()), "late": len(st.late_layers()), "deleted": rows, "housekeeping": mode,
            "wait": wait, "history_days": days, "history_ok": ok, "history_note": "" if ok else why, "last_run": last, "dead_runs": dead, "pending": len(st.pending), "pending_expired": expired,
            "invalid": [{"path": pth, "size": size, "listed": t, "ours": fmt.parse_path(pth) is not None} for pth, size, t in st.invalid_files], "too_new": st.too_new, "_st": st, "_store": store, "_writer": writer, "_sess": sess}


_SUBSET = re.compile(r"^(\d{1,4})/(\d{1,4})$")


def _subset_of(text: "str | None") -> "tuple[int, int] | None":
    """``--subset K/N``: the K-th of N parts of the objects, by the first four hex digits of the hash (so a part is the same every day, and N days of K = 1..N cover every object)."""
    if text is None:
        return None
    m = _SUBSET.match(text)
    if not m or not 1 <= int(m.group(1)) <= int(m.group(2)):
        raise Refusal("bad-subset", f"{text!r} is not K/N with 1 <= K <= N", "for example sfblob status --verify --subset 3/30")
    return int(m.group(1)), int(m.group(2))


def _verify(m: Machine, p: Printer, doc: "dict[str, Any]", deep: bool, subset: "tuple[int, int] | None" = None, dry_run: bool = False) -> "list[str]":
    """Every object a valid layer names **and the keep set still protects** is stored (history and live deletes included, not only the current view), and with ``deep`` hashes right.  An object
    only housekeeping's tombstone holds is renamed back first (section 4 (6))."""
    store: Store = doc["_store"]
    st = doc["_st"]
    keep, _cand = st.keep_set(int(overlay_ops.server_now(store, st)))   # the server's time (its listed records, its ``Date`` header), never this machine's clock (round 25: a clock 30 days fast hid a lost object undo still promises); round 27 (Gemini C1): not the newest record alone, or an object ``auto`` freed on a quiet store was "still kept" and ``--verify`` pulled it back out of the trash
    where: "dict[str, str]" = {}
    objs: "dict[str, int]" = {}
    for layer in st.valid_layers():
        for path, (h, size, _m2, _x) in ov.entries_of(layer).items():
            if h in keep and (subset is None or int(h[:4], 16) % subset[1] == subset[0] - 1):
                objs[h] = size
                where.setdefault(h, path)
    present: "dict[str, int]" = {}
    for xx in sorted({h[:2] for h in objs}):
        listing = store._listing(f"{store.root}/blobs/{xx}", fresh=True)
        for e in (listing.entries if listing is not None else []):
            n = str(e.get("name"))
            if len(n) == 64 and e.get("type") != "dir":
                present[n] = int(e.get("size") or 0)
    problems: "list[str]" = []
    rescued = 0
    for h, size in sorted(objs.items()):
        if h not in present:
            if dry_run:                                       # a rescue renames or restores on the server
                problems.append(f"not under its name: {where[h]} ({h[:12]}); a run without --dry-run brings back what the quarantine or the trash holds")
                continue
            if _rescue_any(store, h):
                rescued += 1
                continue
            problems.append(f"an object a layer names is gone: {where[h]} ({h[:12]})")
        elif present[h] != size:
            problems.append(f"{where[h]} is stored with {present[h]} bytes and the layer says {size}")
    if deep:
        for h in sorted(objs):
            if any(h[:12] in x for x in problems):
                continue
            try:
                got, _cached = store.get(refs.full(f"sha256:{h}"), keep=False, use_cache=False)
                Path(got).unlink(missing_ok=True)
            except (StoreError, SeafileAPIError) as exc:
                problems.append(f"{where[h]} ({h[:12]}) does not read back right: {exc}")
    p.line(f"  verified {_n(len(objs), 'object')}" + (f" (part {subset[0]} of {subset[1]})" if subset else "") + (" (their bytes too)" if deep else "") + (f"; {rescued} brought back from housekeeping's quarantine" if rescued else "") + (f"; {len(problems)} problems" if problems else ""))
    late = doc["late"]
    if late:
        p.line(f"  {_n(late, 'late layer')} (listed after their deadline: no reader counts them)")
    return problems


def _repair(m: Machine, p: Printer, doc: "dict[str, Any]", yes: bool, dry_run: bool = False) -> int:
    """Delete by exact name the unreadable files whose names are ours (they stop all freeing): never a name that does not parse (a later version may own it)."""
    ours = [x for x in doc["invalid"] if x["ours"]]
    left = [x for x in doc["invalid"] if not x["ours"]]
    for x in left:
        p.note(f"Note: {x['path']} is not a name this version knows: left alone")
    if not ours:
        p.line("  nothing to repair")
        return 0
    for x in ours:
        p.line(f"  unreadable: {x['path']} ({_size(x['size'])})")
    writer: OverlayWriter = doc["_writer"]
    require_write(doc["_store"])                                        # before a dry run too (round 27, Gemini 6.3): it must not predict a success the real run refuses
    if dry_run:
        p.line(f"  would delete {_n(len(ours), 'unreadable file')} by name")
        return 0
    try:
        overlay_ops._gate(writer)
    except overlay_ops.OpsRefusal as exc:
        raise Refusal(exc.code, exc.reason, exc.hint) from None
    _ask(m, f"delete {_n(len(ours), 'unreadable file')} by name?", yes)
    for x in ours:
        writer.client.delete_file_checked(writer.repo, writer._folder(x["path"]))
        p.line(f"  deleted {x['path']}")
    return len(ours)


def _paths(m: Machine, p: Printer) -> int:
    """``status --paths``: where this machine keeps what it needs (``git_remote_seafile/appdirs.py``)."""
    from .. import appdirs
    rows = [("config", str(m.config_dir), "the list of stores and the named roots; worth backing up"),
            ("cache", str(m.cache_dir) if m.cache_dir else "", "the record cache; disposable"),
            ("objects", str(m.objects_dir or cache_mod.default_dir()), "the object cache and the put log (the raw commands); disposable; $SFBLOB_CACHE moves it"),
            ("credentials", appdirs.describe()[2][1], "")]
    for what, where, note in rows:
        p.line(f"{what:12s} {where}" + (f"   ({note})" if note else ""))
    p.line("override: GIT_REMOTE_SEAFILE_HOME (both, as config/ and cache/ under it), GIT_REMOTE_SEAFILE_CONFIG_DIR, GIT_REMOTE_SEAFILE_CACHE_DIR")
    p.result({"paths": {what: where for what, where, _n2 in rows}})
    return 0


def _address_011(m: Machine) -> "str | None":
    """The store address 0.11's commands would use here (its variable, else its git config), so that a machine coming from 0.11 is not told it has nothing."""
    given = m.env.get("SFBLOB_STORE") or ""
    if not given.startswith("seafile://") and m.git_config is not None:
        given = m.git_config("seafile.blob.store") or ""
    return given if given.startswith("seafile://") else None


def cmd_status(m: Machine, p: Printer, args: argparse.Namespace) -> int:
    if args.paths:
        return _paths(m, p)
    stores = load_config(m)["stores"]
    if args.store and args.store not in stores:
        raise Refusal("unknown-store", f"no store named {args.store!r} on this machine", "use one of: " + ", ".join(sorted(stores)) if stores else "sfblob init seafile://LIBRARY/FOLDER")
    chosen = [args.store] if args.store else sorted(stores)
    if not chosen:
        p.line("no store is set up on this machine")
        old = _address_011(m)
        if old:
            p.line(f"0.11's commands use {old}: set the new ones up with that address, then `sfblob migrate` names what it holds")
        p.line("next: sfblob init seafile://LIBRARY/FOLDER" if not old else "next: `sfblob init` with that address")
        p.result({"stores": [], "roots": m.roots.load()})
        return 0
    problem = False
    lost: "list[str]" = []                       # stores this run could not reach
    docs = []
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
            space = f"; quota back after {overlay_ops.iso(r['space_back'])} at the earliest" if r["space_back"] else ""
            if r["undo_until"] < now_ts:
                p.line(f"  deleted: {r['target']} (the undo window ended {overlay_ops.iso(r['undo_until'])}{space})")
            else:
                p.line(f"  deleted: {r['target']} (undo until {overlay_ops.iso(r['undo_until'])}{space}): {r['cmd']}")
        if doc["quota"] is not None:
            p.line(f"  quota: {_size(doc['quota'][0])} of {_size(doc['quota'][1])} used")
        if doc["reverted"] is not None:
            p.note(f"Note: the library was restored to an older state on {overlay_ops.iso(doc['reverted'])}: housekeeping frees nothing for a week after that")
        last = overlay_ops.iso(doc["last_run"]) if doc["last_run"] else "never"
        p.line(f"  housekeeping: {doc['housekeeping']} (last run {last}); wait {_show_wait(doc['wait'])}; the library keeps history for "
               + ("all time" if doc["history_days"] == -1 else ("an unknown time" if doc["history_days"] is None else f"{doc['history_days']} days")))
        if doc["history_note"]:
            p.note(f"Note: {doc['history_note']}")
        if doc["due"]["objects"]:
            how = "" if doc["housekeeping"] == "auto" else ": housekeeping is " + doc["housekeeping"] + ", so they stay; `sfblob config housekeeping auto` frees them"
            if doc["housekeeping"] == "auto" and doc.get("last_run"):          # round 28 (Gemini, Opus): say when the next automatic run may come, so "due" is not a mystery
                nxt = doc["last_run"] + hk_mod.DAY - ov.DRIFT
                plain = not (args.dry_run or args.verify or args.deep or args.repair or args.accept_revert)          # this very command may run it, below
                how = (f": the next automatic run may come after {overlay_ops.iso(nxt)} (a run that left work: an hour after it)" if nxt > now_ts
                       else (": a run is due" if plain else ": the next command that can write runs it")) + "; `sfblob free` frees them now"
            if pins_mod.read_all(doc["_store"]):                  # the same meaning of "has pins" as the housekeeper's: an empty pin folder is none
                how = ": they stay while the store has 0.11 pins (remove them once no 0.11 machine uses this store: the guide, section 7)"
            p.line(f"  due to free now: {_n(doc['due']['objects'], 'object')} ({_size(doc['due']['bytes'])}){how}")
        if doc["dead_runs"]:
            p.line(f"  {_n(doc['dead_runs'], 'housekeeping run')} ended without finishing; a later run takes over what they left")
        if doc["pending_expired"]:
            p.line(f"  {_n(doc['pending_expired'], 'put')} that never finished (their bytes are freed once a week has passed)")
        if doc["staging"]["folders"]:
            p.line(f"  {_n(doc['staging']['folders'], 'staging folder')} ({_size(doc['staging']['bytes'])}) of a put that is running or did not finish: `housekeeping auto` removes one once its put is gone")
        if doc["too_new"]:
            p.note("Warning: this store was written by a newer version: this one only reads it")
        bad = [x for x in doc["invalid"]]
        wrong = bool(bad)                       # what is wrong with **this** store: another store's repair never clears it (round 34, Gemini D6)
        if bad:
            for x in bad[:5]:
                p.line(f"  unreadable file: {x['path']} ({_size(x['size'])}, listed {overlay_ops.iso(x['listed'])})")
            p.line("  next: sfblob status --repair   (deletes the unreadable files that are ours, by name, after a yes)")
        if args.accept_revert:
            cache = doc["_writer"].cache
            if cache is None:
                p.line("  this machine keeps no memory of the layers it has seen: there is nothing to forget")
            elif args.dry_run:
                p.line("  would forget the layers this machine has seen; nothing is changed")        # round 27 (Gemini C5)
            else:
                _ask(m, f"forget the layers this machine has seen of store {name}? (use it only when the library was reverted on purpose)", bool(args.yes))
                cache.forget_layers()
                p.line("  this machine forgot the layers it has seen: the next put takes the library as it is")
        if args.subset and not (args.verify or args.deep):
            raise Refusal("usage", "--subset goes with --verify or --deep", "sfblob status --verify --subset 3/30")
        if args.verify or args.deep:
            problems = _verify(m, p, doc, bool(args.deep), _subset_of(args.subset), bool(args.dry_run))
            for pr in problems:
                p.line(f"  PROBLEM: {pr}")
            wrong = wrong or bool(problems)
            doc["problems"] = problems
        if args.repair:
            doc["repaired"] = _repair(m, p, doc, bool(args.yes), bool(args.dry_run))
            if doc["repaired"] and doc["repaired"] >= len(bad) and not doc.get("problems"):
                wrong = False                                                   # everything that was wrong was unreadable files, and they are gone: the run's exit says so
        problem = problem or wrong
        if not args.dry_run and not (args.verify or args.deep or args.repair or args.accept_revert):
            ran = _housekeep_when_due(m, p, name, doc["_sess"])                      # a plain status: the commands that check or repair are not the ones that free
            if ran:
                doc["ran"] = ran
        docs.append({k: v for k, v in doc.items() if not k.startswith("_")})
    roots = m.roots.load()
    if roots:
        p.line("roots on this machine: " + ", ".join(f"+{k} -> {v}" for k, v in sorted(roots.items())))
    p.result({"stores": docs, "roots": roots})
    return EXIT_TRANSPORT if lost else EXIT_REFUSED if problem else 0


# ---- ls -----------------------------------------------------------------------------------------------------------------------------------------------
def cmd_ls(m: Machine, p: Printer, args: argparse.Namespace) -> int:
    sess = open_session(m, args.store)
    name, entry, store = sess.name, sess.entry, sess.store
    read_warning(store, p)
    st = sess.writer.read_store()
    if args.deleted:
        rows = []
        now_ts = overlay_ops.server_now(store, st)
        for d in overlay_ops.restorable(st, now_ts):
            until = d.mtime + d.obj["wait"] - ov.DRIFT
            window = f"undo until {overlay_ops.iso(until)}" if until >= now_ts else f"undo window ended {overlay_ops.iso(until)}"
            p.line(f"{d.id[:12]}  {_what(d)}  deleted {overlay_ops.iso(d.mtime)}  {window}")
            rows.append({"id": d.id, "target": _what(d), "deleted": d.mtime, "undo_until": until})
        if not rows:
            p.line("nothing deleted can be undone")
        p.result({"store": name, "deleted": rows})
        return 0
    view = _view_at(st, args.at, overlay_ops.server_now(store, st))
    typed = args.path or "."
    if args.history:
        return _ls_history(m, p, entry, st, name, args.path)
    top = typed in ("/", "\\")
    if top:
        base = ""
    else:
        try:
            tgt = _resolve(m, entry, view, typed)
            base = tgt.name
            top = tgt.top
        except Refusal as exc:
            if args.path is None:                                       # a bare ``ls`` outside every place lists the top, never searches for "."
                base, top = "", True
            else:
                hits = sorted(x for x in view if typed.lower() in x.lower())
                if not hits:
                    raise Refusal(exc.code, exc.reason, "`sfblob ls` lists what is stored") from None          # (the resolver's own hint is this very command)
                p.line(f"no path {typed}; names containing it:")
                for h in hits[:200]:
                    p.line(h)
                if len(hits) > 200:
                    p.line(f"... and {len(hits) - 200} more: type more of the name")
                p.result({"store": name, "matched": hits[:200], "more": max(0, len(hits) - 200)})
                return 0
    kids: "dict[str, str]" = {}
    pre = base + "/" if base else ""
    if base and base in view:
        h, size, mtime_ns, _x = view[base]
        p.line(f"{base}  {_size(size)}" + (f"  {overlay_ops.iso(mtime_ns / 1e9)}" if args.long else ""))
        if args.long:
            freed = overlay_ops.freed_by(st, [base], [], overlay_ops.store_wait(st))
            p.line(f"deleting it frees {_size(freed)} of the library's quota once its wait is over; the server's disk follows its own history expiry")
        p.result({"store": name, "entries": [base]})
        return 0
    if not view:
        p.line(f"store {name} is empty: sfblob put PATH")
    for stored in view:
        if not top and base == "" and stored.startswith("+"):
            continue                                                    # home does not list the tool's forms (``+abs``, ``+work``): ``ls /`` does
        if stored.startswith(pre):
            rest = stored[len(pre):]
            first, _, tail = rest.partition("/")
            kids[first] = "dir" if tail else stored
    for k in sorted(kids):
        if kids[k] == "dir":
            p.line(f"{k}/")
        elif args.long:
            _h, size, mtime_ns, _x = view[kids[k]]
            p.line(f"{k}  {_size(size)}  {overlay_ops.iso(mtime_ns / 1e9)}")
        else:
            p.line(f"{k}  {_size(view[kids[k]][1])}")
    if base and args.long:
        freed = overlay_ops.freed_by(st, [base], [], overlay_ops.store_wait(st))
        p.line(f"deleting {base} frees {_size(freed)} of the library's quota once its wait is over; the server's disk follows its own history expiry")
    p.result({"store": name, "entries": sorted(kids)})
    return 0


def _ls_history(m: Machine, p: Printer, entry: "dict[str, Any]", st: Any, name: str, typed: "str | None") -> int:
    """Every layer that touched a path, newest first, with its id (what ``--at ID`` takes), its listed time and its machine: the order the view uses."""
    if typed is None:
        raise Refusal("usage", "ls --history needs a path", "sfblob ls --history PATH")
    rows = []
    for cand in _candidates(m, entry, typed):
        for layer in sorted(st.valid_layers(), key=lambda x: x.key, reverse=True):
            hit = {pth: v for pth, v in ov.entries_of(layer).items() if pth == cand or pth.startswith(cand + "/")}
            if hit:
                rows.append({"layer": layer.id, "listed": layer.mtime, "machine": layer.obj.get("machine"), "files": len(hit), "bytes": sum(v[1] for v in hit.values())})
        if rows:
            break
    if not rows:
        raise Refusal("not-found", f"no layer has touched {typed}", f"sfblob ls {_quote(typed)}   (searches the names for it)")
    for r in rows:
        p.line(f"{r['layer'][:12]}  {overlay_ops.iso(r['listed'])}  {r['machine']}  {_n(r['files'], 'file')}, {_size(r['bytes'])}")
    p.line("a version comes back with: sfblob get PATH --at ID")
    p.result({"store": name, "history": rows})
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
    a = sub.add_parser("migrate", parents=[common], help="name what a 0.11 store holds under migrated/ (changes and frees nothing)")
    a.add_argument("--record", metavar="FILE", action="append", default=[], help="a record file of 0.11 (``put --record``) that names files")
    a.add_argument("--from-payload-vault", metavar="URL", default=None, help="name a git vault's payload files (a snapshot's manifest): copies the objects inside the library, the vault is unchanged")
    a.add_argument("--snapshot", metavar="REV", default=None, help="with --from-payload-vault: the vault's revision (default: the newest branch)")
    a.add_argument("--name", metavar="NAME", default=None, help="with --from-payload-vault: the folder under payload/ (default: the vault's folder name)")
    a.add_argument("--yes", action="store_true")
    a = sub.add_parser("root", parents=[common], help="make a folder a root: one name on every machine")
    a.add_argument("name")
    a.add_argument("folder", nargs="?")
    a.add_argument("--remove", action="store_true")
    a = sub.add_parser("put", parents=[common], help="store files and folders")
    a.add_argument("paths", nargs="+")
    a.add_argument("--exclude", metavar="PATTERN", action="append", default=[])
    a.add_argument("--rehash", action="store_true", help="read every file again, also one that looks unchanged")
    a = sub.add_parser("get", parents=[common], help="restore what you put")
    a.add_argument("paths", nargs="+")
    a.add_argument("-o", "--output", metavar="DIR", default=None)
    a.add_argument("--overwrite", action="store_true")
    a.add_argument("--at", metavar="ID|AGE|DATE", default=None)
    a = sub.add_parser("delete", parents=[common], help="hide paths now and free their bytes after the wait")
    a.add_argument("paths", nargs="*")
    a.add_argument("--at", metavar="ID", default=None)
    a.add_argument("--yes", action="store_true")
    a = sub.add_parser("undo", parents=[common], help="bring back what delete hid, until its undo date")
    a.add_argument("paths", nargs="*")
    a.add_argument("--at", metavar="ID", default=None)
    a = sub.add_parser("config", parents=[common], help="show or change a setting of a store")
    a.add_argument("name", nargs="?")
    a.add_argument("value", nargs="?")
    a = sub.add_parser("free", parents=[common], help="free the space of what is deleted, now (run after run)")
    a.add_argument("--max-time", metavar="DURATION", default="1h", help="stop after this long (default 1h; 30min, 2h)")
    a = sub.add_parser("status", parents=[common], help="how every store is, and what to do next")
    a.add_argument("--verify", action="store_true")
    a.add_argument("--deep", action="store_true")
    a.add_argument("--subset", metavar="K/N", default=None, help="verify only the K-th of N parts of the objects (a big store: one part a day)")
    a.add_argument("--repair", action="store_true")
    a.add_argument("--accept-revert", action="store_true")
    a.add_argument("--paths", action="store_true", help="where this machine keeps its settings and caches")
    a.add_argument("--yes", action="store_true")
    a = sub.add_parser("ls", parents=[common], help="list what is stored")
    a.add_argument("path", nargs="?")
    a.add_argument("--deleted", action="store_true")
    a.add_argument("--long", action="store_true")
    a.add_argument("--history", action="store_true")
    a.add_argument("--at", metavar="ID|AGE|DATE", default=None)
    return ap


@dataclass(frozen=True)
class Command:
    """What a command promises; ``run`` enforces it for every one, so no command tests these flags for safety itself."""
    run: "Callable[[Machine, Printer, argparse.Namespace], int]"
    dry_run: bool = True            # it has a dry run, which writes nothing (``client.WriteRefused`` stops a write it forgot); otherwise ``--dry-run`` is refused


COMMANDS = {"init": Command(cmd_init), "migrate": Command(cmd_migrate), "free": Command(cmd_free, dry_run=False), "root": Command(cmd_root), "put": Command(cmd_put), "get": Command(cmd_get),
            "delete": Command(cmd_delete), "undo": Command(cmd_undo), "config": Command(cmd_config), "status": Command(cmd_status), "ls": Command(cmd_ls)}
VERBS = tuple(COMMANDS)


def run(argv: "list[str]", m: Machine, out: "TextIO | None" = None, err: "TextIO | None" = None) -> int:
    out, err = out or sys.stdout, err or sys.stderr
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return EXIT_USAGE if exc.code else 0
    p = Printer(bool(args.json), out, err)
    try:
        command = COMMANDS[args.verb]
        if args.dry_run and not command.dry_run:
            raise Refusal("no-dry-run", f"`{args.verb}` has no --dry-run: nothing was done", "`sfblob status` shows what is due to be freed", EXIT_USAGE)
        m.dry_run = bool(args.dry_run)
        code = command.run(m, p, args)
        p.finish(code)
        return code
    except Refusal as r:
        if not r.diagnosed and lost_connection(r):      # a handler worded it: the exit is still the network's
            r = Refusal("transport", r.reason, "check your network connection and run the same command again", EXIT_TRANSPORT)
        p.refusal(r)
        return r.exit_code
    except (SeafileConnectionError, StoreTransportError, requests.RequestException) as exc:
        p.refusal(Refusal("transport", f"the connection failed: {exc}", "check your network connection and run the same command again", EXIT_TRANSPORT))
        return EXIT_TRANSPORT
    except fmt.FormatError as exc:
        p.refusal(Refusal("format", f"this does not fit the store's format: {exc}", "see `sfblob config` for the limits"))
        return EXIT_REFUSED
    except (StoreError, SeafileAPIError) as exc:
        if lost_connection(exc):
            p.refusal(Refusal("transport", f"the connection failed: {exc}", "check your network connection and run the same command again", EXIT_TRANSPORT))
            return EXIT_TRANSPORT
        p.refusal(Refusal("store", str(exc)))
        return EXIT_REFUSED
    except OSError as exc:                              # this machine's own files: locked, gone, no space (round 34, Opus E1).  After the network's clauses: their errors are OSErrors too
        p.refusal(Refusal("local", f"a file on this machine could not be used: {exc}", "close what holds it or check the folder, then run the same command again"))
        return EXIT_REFUSED
    except KeyboardInterrupt:
        p.refusal(Refusal("interrupted", "interrupted", "run the same command again: what was already stored is kept", 130))
        return 130
    finally:
        while m.open_caches:
            m.open_caches.pop().close()


def _libraries_here() -> "list[str]":
    """The libraries the stored login can see (``GET /api2/repos/``), by name; empty when there is no login or no answer."""
    from ..client import SeafileClient
    try:
        client = SeafileClient()
        resp = client.session.get(f"{client.server_url}/api2/repos/", timeout=client.timeout)
        rows = resp.json() if resp.status_code == 200 else []
    except Exception:  # noqa: BLE001 - a listing is a convenience
        return []
    return sorted(str(r.get("name")) for r in rows if isinstance(r, dict) and r.get("name") and not r.get("encrypted"))


def _git_config_here(key: str) -> "str | None":
    from ..git_util import get_git_config
    return get_git_config(key)


def machine_here() -> Machine:
    """The real machine: home, the config and cache folders, a terminal to ask on, the account, the WSL mounts."""
    from .. import appdirs
    home = str(Path.home())
    cfg = appdirs.config_dir()
    said = appdirs.adopt_legacy_config(cfg, appdirs.legacy_config_dirs())
    if said:
        sys.stderr.write(f"Note: {said}\n")
    mounts: "dict[str, str] | None" = None
    if os.name != "nt" and Path("/proc/mounts").exists():
        try:
            mounts = names.parse_wsl_mounts(Path("/proc/mounts").read_text(encoding="utf-8", errors="replace")) or None
        except OSError:
            mounts = None
    return Machine(git_config=_git_config_here, home=home, config_dir=cfg, cache_dir=appdirs.cache_dir() / "meta", wsl_mounts=mounts, libraries=_libraries_here,
                   confirm=_ask_on_a_terminal if sys.stdin.isatty() else None)


def main(argv: "list[str] | None" = None) -> int:
    return run(list(sys.argv[1:] if argv is None else argv), machine_here())


if __name__ == "__main__":
    raise SystemExit(main())
