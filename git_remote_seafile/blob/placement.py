"""Where a ``get`` without ``-o`` puts a file **another account wrote** (the planted-file problem of a shared store, ISSUES_0.12 A1).

A shared store is one namespace.  ``sfblob get .`` writes the home names back where they were put; if another account could put ``.bashrc`` or ``.ssh/authorized_keys``, a restore
would plant it.  The rule is stateless (worked out from the store at every ``get``; nothing is kept or trusted on this machine) and follows what the person typed:

* A file this account wrote is restored in place, as always.
* ``get .`` (the whole of home) restores **only this account's files** in place.  Everything another account wrote goes under ``~/<store>-from-<account>/``.
* ``get NAME`` (a folder or a root the person named) restores another account's files in place, **except** a path with a part that starts with a dot or is a startup, profile or
  program folder, and a bare file at the top of home that was not named: those go under ``~/<store>-from-<account>/`` too.
* A file whose writer the server did not name counts as another account's.  A file another account wrote never gets the execute bit, with ``-o DIR`` too.

``-o DIR`` is the person's own choice of a place and is not changed.  When the server does not say which account this is, a ``get`` without ``-o`` is refused: nobody's file could be told apart.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ..client import SeafileAPIError
from . import overlay as ov
from .store import Store, StoreError

#: folders an operating system or a desktop runs things from, whatever they are called in a store (compared case-folded)
STARTUP_FOLDERS = frozenset({"appdata", "application data", "library", "start menu", "startup", "launchagents", "launchdaemons", "windowspowershell", "powershell", "autostart", "bin", "sbin", "desktop"})


UNKNOWN_ACCOUNT = "unknown-writer"


#: how Windows spells the short (8.3) name of a longer one: ``WINDOW~1`` opens ``WindowsPowerShell``, so such a part says nothing about where it leads
_SHORT_NAME = re.compile(r"[^.]{1,6}~[0-9]+(\.[^.]{0,3})?")
#: code points HFS+ ignores in a name (``payload_manifest._HFS_IGNORABLE``)
_HFS_IGNORABLE = dict.fromkeys([*range(0x200C, 0x2010), *range(0x202A, 0x202F), *range(0x206A, 0x2070), 0xFEFF])


def risky(path: str) -> bool:
    """A path some part of which starts with a dot, is a startup folder, or is spelled like a Windows short name: another account's file is never written there by itself."""
    parts = path.split("/")
    for c in parts:
        clean = c.translate(_HFS_IGNORABLE)
        if clean.startswith(".") or clean.rstrip(". ").casefold() in STARTUP_FOLDERS or _SHORT_NAME.fullmatch(clean.rstrip(". ")):
            return True
    return False


def account(store: Store) -> "str | None":
    """The account of the token as the server says it, or ``None`` when it does not say."""
    from .cli_common import account_of
    from .overlay_session import Refusal
    try:
        return account_of(store)
    except Refusal:
        return None


def _safe_account(account: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", account).strip("-.") or "account"


@dataclass
class Placement:
    """Who wrote what, from the layers of a store; ``other(path)`` is the account to put the file under, or ``None`` for restoring it in place."""

    store_name: str
    me: str
    writer_of: "dict[str, str]" = field(default_factory=dict)         # stored path -> the account that wrote the version the view shows
    unknown: "set[str]" = field(default_factory=set)                  # stored paths whose writer the server did not say
    foreign: "set[str]" = field(default_factory=set)                  # stored paths another account wrote (execute bit never set)

    def from_folder(self, account: str) -> str:
        return f"{_safe_account(self.store_name)}-from-{_safe_account(account)}"

    def apart(self, path: str, *, explicit: bool, single: bool = False) -> "str | None":
        """The account whose folder *path* goes into, or ``None`` when it is restored in place.  *explicit*: the person named a folder or a root (not ``.``); *single*: they named this file."""
        who = self.writer_of.get(path)
        if path in self.unknown:                     # the server did not say who wrote it: that is not "this account" (round 3, F6)
            return UNKNOWN_ACCOUNT
        if who is None or who == self.me:
            return None
        if not explicit or risky(path) or ("/" not in path and not single):
            return who
        return None


def read(store: Store, st: Any, view: "dict[str, Any]", me: str, store_name: str,
         winners: "dict[str, Any] | None" = None) -> Placement:
    """Work out the placement of every path of *view*: one listing a layer folder (fresh), never one a path."""
    found = Placement(store_name, me)
    folders: "dict[str, dict[str, str] | None]" = {}

    def writer(layer: Any) -> "str | None":
        folder, _, leaf = layer.path.rpartition("/")
        if folder not in folders:
            try:
                listing = store.list_folder(f"{store.root}/{folder}", fresh=True)
                folders[folder] = {str(e["name"]): str(e["modifier_email"]) for e in (listing.entries if listing is not None else []) if e.get("modifier_email")}
            except (StoreError, SeafileAPIError):
                folders[folder] = None
        names = folders[folder]
        return None if names is None else names.get(leaf)

    if winners is not None:
        for path, layer in winners.items():
            if path in view:
                who = writer(layer)
                if who is None:
                    found.unknown.add(path)
                else:
                    found.writer_of[path] = who
    else:
        for layer in sorted(st.valid_layers(), key=lambda x: x.key, reverse=True):
            who = writer(layer)
            entries = ov.entries_of(layer)
            for path, ent in entries.items():
                if path in view and path not in found.writer_of and path not in found.unknown and ent[0] == view[path][0]:
                    if who is None:
                        found.unknown.add(path)
                    else:
                        found.writer_of[path] = who
    found.foreign.update(found.unknown)
    found.foreign.update(path for path, who in found.writer_of.items() if who != me)
    return found
