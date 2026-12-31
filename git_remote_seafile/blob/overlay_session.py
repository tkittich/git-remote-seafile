"""The one session opener of the overlay commands: **every verb opens its store through here**.  So the store handle, the answer to "what does the server say about this
account and library", the record cache (keyed by the store's marker id) and the writer are made once per command and are the same for every verb.  Before this, ``status`` read the
marker before the cache was keyed and ``put`` did not, and the two keys never met.

``open_session(m, given)`` is for a verb that takes ``--store``; ``session_of(m, name, entry)`` is for a loop over every store (``status``).  ``Session.access`` asks the server once;
``Session.require_write()`` is every refusal a write deserves (before any prompt or dry run); ``Session.writer`` is one ``OverlayWriter`` over the cached store."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..client import SeafileAPIError
from ..url import mask_url, shell_quote, without_password
from .metacache import SCHEMA, MetaCache, store_key
from .overlay_put import OverlayWriter
from .store import Store, StoreError

if TYPE_CHECKING:
    from .overlay_cli import Machine, Printer

CONFIG_FILE = "overlay.json"
EXIT_REFUSED = 1


class Refusal(Exception):
    """Something this command will not do, with the command that works.  ``code`` is a short stable word for scripts."""

    def __init__(self, code: str, reason: str, hint: str = "", exit_code: int = EXIT_REFUSED, *, diagnosed: bool = False) -> None:
        super().__init__(reason)
        self.code, self.reason, self.hint, self.exit_code = code, reason, hint, exit_code
        self.diagnosed = diagnosed          # the cause behind a lost connection is known (a full quota cuts it): not "run it again" (``store.lost_connection``)


@dataclass
class Access:
    """What the server says about this account and the library: the owner, whether this account owns it, its permission (``rw`` or ``r``) and who else it is shared with.
    Nothing is configured here: sharing is Seafile's own, done in its web UI.  Unknown (a server that did not answer) is "no restriction": the server still refuses what it refuses."""

    owner: "str | None" = None
    mine: bool = True
    permission: "str | None" = None
    shared_with: int = 0                  # other accounts the library is shared with
    shared_groups: int = 0                # groups it is shared with
    group_owned: bool = False             # a department library: the group owns it

    def notes(self, store: Store, address: str) -> "list[str]":
        out = []
        base = address.rsplit("/", 1)[0]
        if not self.mine and self.owner:
            out.append(f"this library belongs to {self.owner} and is shared with you ({'read-only' if self.permission == 'r' else 'read-write'}); a name such as docs/a.txt is common to everyone who "
                       f"uses this store; to keep yours apart use a folder of your own: sfblob init {shell_quote(f'{base}/YOURFOLDER')}")
        elif self.shared_with or self.shared_groups:
            who = " and ".join(x for x in (_n(self.shared_with, "other account") if self.shared_with else "", _n(self.shared_groups, "group") if self.shared_groups else "") if x)
            out.append(f"this library is shared with {who}; a name such as docs/a.txt is common to everyone who uses this store; "
                       f"to keep yours apart use a folder of your own: sfblob init {shell_quote(f'{base}/YOURFOLDER')}")
        return out


def library_access(store: Store) -> Access:
    """What the server says about this library and this account: asked **once per command** (the answer is kept on the store handle), not once per check."""
    kept = getattr(store, "_sfblob_access", None)
    if isinstance(kept, Access):
        return kept
    ask = getattr(store.client, "_json_or_none", None)
    if ask is None:
        return Access()
    basic = ask(f"/api2/repos/{store.repo_id}/", lost_raises=True)
    detail = ask(f"/api/v2.1/repos/{store.repo_id}/", lost_raises=True)
    owner_raw = (detail.get("owner_email") if isinstance(detail, dict) else None) or (basic.get("owner") if isinstance(basic, dict) else None)
    group_owned = isinstance(owner_raw, str) and ("seafile_group" in owner_raw or "@seafile_group" in str((basic or {}).get("owner", "") if isinstance(basic, dict) else ""))
    mine = not (isinstance(basic, dict) and basic.get("owner") == "share") and not group_owned
    name = detail.get("owner_name") if isinstance(detail, dict) else None
    owner = name if isinstance(name, str) and name else (owner_raw if isinstance(owner_raw, str) else None)      # Seafile 13's owner_email is an opaque id: say the name
    perm = detail.get("permission") if isinstance(detail, dict) else (basic.get("permission") if isinstance(basic, dict) else None)
    users = groups = 0
    if mine:
        for kind in ("user", "group"):
            rows = ask(f"/api2/repos/{store.repo_id}/dir/shared_items/?p=/&share_type={kind}", lost_raises=True)
            n = len(rows) if isinstance(rows, list) else 0
            users, groups = (users + n, groups) if kind == "user" else (users, groups + n)
    acc = Access(owner, mine, perm if isinstance(perm, str) else None, users, groups, group_owned)
    try:
        store._sfblob_access = acc                                      # type: ignore[attr-defined]
    except AttributeError:
        pass
    return acc


def require_write(store: Store) -> Access:
    """Every refusal a write deserves, **before** any prompt, dry run or request that writes: a read-only share (the server would refuse with a 403 later) and, on Seafile Professional, a
    non-owner whose view of the library may be cut by a folder permission (the pins/objects guard).  One place for both, so ``--dry-run`` and a question to the person never
    predict a success the real run refuses."""
    acc = library_access(store)
    if acc.permission == "r":
        raise Refusal("read-only", f"this library is shared with you read-only{f' by {acc.owner}' if acc.owner else ''}", "ask its owner for read-write, or use a library of your own: sfblob init seafile://LIBRARY/FOLDER")
    risk = store.client.hidden_history_risk(store.repo_id, "objects", lost_raises=True) if hasattr(store.client, "hidden_history_risk") else None
    if risk:
        raise Refusal("risk", risk, "put into a library of your own: sfblob init seafile://LIBRARY/FOLDER")
    return acc


def read_warning(store: Store, p: "Printer") -> None:
    """A Pro non-owner may be shown a library with parts left out (folder permissions): a read still works, but the person is told that what it shows may be incomplete."""
    risk = store.client.hidden_history_risk(store.repo_id, "objects", lost_raises=True) if hasattr(store.client, "hidden_history_risk") else None
    if risk:
        p.note(f"Warning: {risk}; what is listed or restored here may be incomplete")


def load_config(m: Machine) -> "dict[str, Any]":
    """This machine's stores; none when there is no file yet.  A file that is there and cannot be read refuses: ``init`` would write over the others."""
    path = m.config_dir / CONFIG_FILE
    hint = "repair it, or move it aside and run `sfblob init seafile://LIBRARY/FOLDER` for each store again"
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {"v": 1, "stores": {}}
    except (OSError, ValueError, RecursionError) as exc:
        raise Refusal("config", f"the list of stores {path} cannot be read ({exc})", hint) from None
    if not (isinstance(data, dict) and isinstance(data.get("stores"), dict)):
        raise Refusal("config", f"the list of stores {path} holds no stores", hint)
    if data.get("v", 1) != 1:          # it was read, and written back as a file of this version
        raise Refusal("config", f"the list of stores {path} was written by a later version of git-remote-seafile", "upgrade git-remote-seafile on this machine")
    for name, entry in data["stores"].items():
        if not (isinstance(entry, dict) and isinstance(entry.get("address"), str)):
            raise Refusal("config", f"the list of stores {path} holds no address for {name}", hint)
        entry["address"] = without_password(entry["address"])
    return data


def _dry(store: Store, m: Machine) -> None:
    """Every store a command opens is told whether this is a dry run: the client then refuses to write (``client.WriteRefused``), whatever the command forgets."""
    refuse = getattr(store.client, "refuse_writes", None)
    if refuse is not None:
        refuse(bool(getattr(m, "dry_run", False)))


def open_address(m: Machine, address: str) -> Store:
    if m.open_store is not None:
        store = m.open_store(address)
        store.overlay_writer = True
        _dry(store, m)
        return store
    from . import opening
    try:
        store = opening.open_store(address, str(m.objects_dir) if m.objects_dir else None)
        store.overlay_writer = True
        _dry(store, m)
        return store
    except opening.UsageError as exc:
        raise Refusal("bad-address", str(exc), "sfblob init seafile://LIBRARY/FOLDER") from None


def _meta_cache(m: Machine, store: Store, entry: "dict[str, Any] | None" = None) -> "MetaCache | None":
    """The machine's record cache for this store: one file per schema (``meta-v2.sqlite``: two installed versions never rebuild each other's), keyed by server,
    library, folder and marker id (the key's account is empty: no entry names one).  A convenience: missing, locked or wrong costs requests and never correctness.  ``None`` when the machine names no cache folder."""
    if m.cache_dir is None:
        return None
    try:
        m.cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not getattr(store, "marker", None):          # it starts empty
            try:
                store.check_root(create=False)                          # every verb keys the cache by the store's marker id: status read it first and put did not, and the two never met
            except (StoreError, SeafileAPIError):
                pass
        marker = getattr(store, "marker", None)
        key = store_key(str(getattr(store.client, "server_url", "") or ""), store.repo_id, store.root, str(marker.get("id", "")) if isinstance(marker, dict) else "", str((entry or {}).get("user") or ""))
        cache = MetaCache(str(m.cache_dir / f"meta-v{SCHEMA}.sqlite"), key)
        m.open_caches.append(cache)
        return cache
    except (OSError, sqlite3.Error) as exc:
        m.no_cache = f"its cache cannot be made ({exc})"
        return None


def _n(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


@dataclass
class Session:
    """One command's view of one store."""

    m: "Machine"
    name: str
    entry: "dict[str, Any]"
    store: Store
    _writer: "OverlayWriter | None" = field(default=None, repr=False)

    @property
    def access(self) -> Access:
        return library_access(self.store)

    def require_write(self) -> Access:
        return require_write(self.store)

    def read_warning(self, p: "Printer") -> None:
        read_warning(self.store, p)

    @property
    def writer(self) -> OverlayWriter:
        if self._writer is None:
            kw: "dict[str, Any]" = {}
            if self.m.now is not None:
                kw["now"] = self.m.now
            self._writer = OverlayWriter(self.store, self.m.label, cache=_meta_cache(self.m, self.store, self.entry), **kw)
        return self._writer


def session_of(m: "Machine", name: str, entry: "dict[str, Any]") -> Session:
    store = open_address(m, entry["address"])
    try:
        store._sfblob_access = None                                     # type: ignore[attr-defined]  # what the server says is asked once per command, never kept between two
    except AttributeError:
        pass
    store.ask_the_marker()          # here and not in each command: `ls` and `config` never asked, and showed a store of a later version as if it were whole
    return Session(m, name, entry, store)


def open_session(m: "Machine", given: "str | None") -> Session:
    stores = load_config(m)["stores"]
    name = given or m.env.get("SFBLOB_STORE")
    if not given and name and name.startswith("seafile://"):          # 0.11 reads the variable as the store's address: here it picks the store set up for that address
        name = without_password(name)
        found = [n for n, e in stores.items() if e["address"] == name]
        if not found:
            raise Refusal("unknown-store", f"SFBLOB_STORE names {mask_url(name)}, which is not set up on this machine", f"sfblob init {shell_quote(mask_url(name))}")
        name = found[0]
    name = name or (next(iter(stores)) if len(stores) == 1 else None)
    if name is None:
        if not stores:
            raise Refusal("no-store", "no store is set up on this machine", "sfblob init seafile://LIBRARY/FOLDER")
        raise Refusal("which-store", "which store?", "add " + " or ".join(f"--store {n}" for n in sorted(stores)) + " to the command")
    if name not in stores:
        said = "of the name given (not shown here, for it may hold a password)" if "@" in name or "%40" in name else f"named {name!r}"
        raise Refusal("unknown-store", f"no store {said} on this machine", "sfblob init seafile://LIBRARY/FOLDER" if not stores else "use one of: " + ", ".join(sorted(stores)))
    sess = session_of(m, name, stores[name])
    if given:
        sess.store.typed_store = given          # for the few warnings the writer and ``recover`` write themselves
    return sess
