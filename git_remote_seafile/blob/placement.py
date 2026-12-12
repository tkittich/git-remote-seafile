"""Where a ``get`` without ``-o`` puts a file **another account wrote** (the planted-file problem of a shared store, ISSUES_0.12 A1).

A shared store is one namespace.  ``sfblob get .`` writes the home names back where they were put; if another account could put ``.bashrc`` or ``.ssh/authorized_keys``, a restore
would plant it.  The rule is stateless (it is worked out from the store each time, nothing is kept or trusted on this machine):

* A file this account wrote is restored in place, as always.
* A file another account wrote is restored in place only when **its top folder is one this account has also put to**, no part of its path starts with a dot, and no part is a system
  startup folder.  Everything else goes under ``~/<store>-from-<account>/`` with its own path below; the person moves what they want by hand.
* A file another account wrote never gets the execute bit.
* A file whose writer the server did not say is restored in place, and the ``get`` says how many.

``-o DIR`` is the person's own choice of a place and is not changed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ..client import SeafileAPIError
from . import overlay as ov
from .store import Store, StoreError

#: folders an operating system or a desktop runs things from, whatever they are called in a store (compared case-folded)
STARTUP_FOLDERS = frozenset({"appdata", "library", "start menu", "startup", "launchagents", "launchdaemons", "windowspowershell", "powershell", "bin"})


UNKNOWN_ACCOUNT = "unknown-writer"


def top_of(path: str) -> str:
    """The top folder of a stored path: its first part, and for ``+root/...`` the part after the root too (a root is where this machine put it, not a folder of its own)."""
    parts = path.split("/")
    return "/".join(parts[:2]) if parts[0].startswith("+") and len(parts) > 1 else parts[0]


def risky(path: str) -> bool:
    """A path some part of which starts with a dot, or is a startup folder: another account's file is never written there by itself."""
    return any(c.startswith(".") or c.casefold() in STARTUP_FOLDERS for c in path.split("/"))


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
    my_tops: "set[str]" = field(default_factory=set)
    unknown: "set[str]" = field(default_factory=set)                  # stored paths whose writer the server did not say
    other_account: "dict[str, str]" = field(default_factory=dict)     # stored path -> account, for the paths that go elsewhere
    foreign: "set[str]" = field(default_factory=set)                  # stored paths another account wrote (execute bit never set)

    def from_folder(self, account: str) -> str:
        return f"{_safe_account(self.store_name)}-from-{_safe_account(account)}"

    def apart(self, path: str) -> "str | None":
        """The account whose folder *path* goes into, or ``None`` when it is restored in place."""
        who = self.writer_of.get(path)
        if path in self.unknown:                     # the server did not say who wrote it: that is not "this account" (round 3, F6)
            return UNKNOWN_ACCOUNT
        if who is None or who == self.me:
            return None
        if top_of(path) in self.my_tops and not risky(path):
            return None
        return who


def read(store: Store, st: Any, view: "dict[str, Any]", me: str, store_name: str) -> Placement:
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

    for layer in sorted(st.valid_layers(), key=lambda x: x.key, reverse=True):
        who = writer(layer)
        entries = ov.entries_of(layer)
        for path, ent in entries.items():
            if path in view and path not in found.writer_of and path not in found.unknown and ent[0] == view[path][0]:
                if who is None:
                    found.unknown.add(path)
                else:
                    found.writer_of[path] = who
    found.my_tops = {top_of(p) for p, w in found.writer_of.items() if w == me}          # a top folder counts while this account still has a file in it, not for ever
    for path in found.unknown:
        found.foreign.add(path)
        found.other_account[path] = UNKNOWN_ACCOUNT
    for path, who in found.writer_of.items():
        if who != me:
            found.foreign.add(path)
            apart = found.apart(path)
            if apart is not None:
                found.other_account[path] = apart
    return found
