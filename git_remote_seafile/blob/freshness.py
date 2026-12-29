"""The freshness proof ``gc`` needs before it decides anything from a listing (PROTOCOL.md I9, sections 9 and 10; STORE.md D6).

Behind a caching proxy a listing can be answered from before a write (F16, measured).  A nonce on the request defeats a cache keyed on
the URL; a cache that ignores the nonce is caught by two checks that together are the proof:

* **the id chain:** every folder's listing carries its own id in the ``oid`` response header, and it must equal the id the parent's entry
  gave (root, then ``pins/``, then each pin folder).  A stale child under a fresh parent fails here (section 10, M6);
* **the witness:** a file with a unique name is written under ``gc/`` and the root listing must lead, through the chain, to a ``gc/``
  listing that shows it.  A listing taken before the witness existed cannot show it, so a *consistently* stale chain fails here.

A missing ``oid`` header, a mismatch, a vanished folder, or a witness that is not shown all raise ``NotFresh``: nothing is decided from
what could not be proved (I6).  ``gc`` writes the witness (``--apply``); a read-only ``--plan`` runs the chain without one and says so.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Callable

from ..client import SeafileAPIError
from ..listing import Listing
from .store import StoreError, _failure

if TYPE_CHECKING:
    from .store import Store

GC = "gc"
PINS = "pins"


class NotFresh(StoreError):
    """A listing could not be proved fresh: nothing is decided from it (I6)."""


def _root(store: "Store") -> Listing:
    listing = store._listing(store.root or "/", fresh=True)
    if listing is None:
        raise NotFresh(f"the store's root {store.root or '/'} is gone; nothing is decided from it")
    if listing.oid is None:
        raise NotFresh(f"the server sent no oid header with the listing of {store.root or '/'}: a listing cannot be proved fresh without "
                       "it, so nothing is decided from it (a proxy that removes the header, or a server that does not send it)")
    return listing


def _child(store: "Store", parent: Listing, name: str, what: str) -> Listing:
    entry = parent.entry(name)
    if entry is None or entry.get("type") != "dir":
        raise NotFresh(f"{what} is not in the listing of {parent.path}: it was removed while this ran; nothing is decided from it")
    wanted = entry.get("id")
    if not isinstance(wanted, str) or not wanted:
        raise NotFresh(f"the listing of {parent.path} gives no id for {what}: its listing cannot be proved fresh")
    path = f"{parent.path.rstrip('/')}/{name}"
    listing = store._listing(path, fresh=True)
    if listing is None:
        raise NotFresh(f"{what} ({path}) was listed a moment ago and is gone; nothing is decided from it")
    if listing.oid is None:
        raise NotFresh(f"the server sent no oid header with the listing of {path}: it cannot be proved fresh, so nothing is decided from it")
    if listing.oid != wanted:
        raise NotFresh(f"the listing of {path} is not the folder {parent.path} named (its oid {listing.oid} is not {wanted}): "
                       "something changed this folder while it was being read, or a cache or a lagging replica answered from before a change; nothing is decided from it")
    return listing


def require_shown(store: "Store", root: Listing, folder: str, is_it: "Callable[[str], bool]", refusal: str) -> Listing:
    """The listing of *folder*, reached from *root* through the id chain, when it shows a file this run wrote (*is_it* knows the name); ``NotFresh`` with *refusal* otherwise.

    The one place that says "this root is newer than my write": five callers had each written it (P8), and one of them had no test (rounds 32, 33)."""
    at, path = root, ""
    for name in folder.split("/"):
        path = f"{path}/{name}".lstrip("/")
        at = _child(store, at, name, path if "/" in path else f"the {name} folder")
    if not any(is_it(name) for name in at.names()):
        raise NotFresh(refusal)
    return at


def write_witness(store: "Store", run: str) -> str:
    """Write a file with a unique name under ``gc/`` and return the name; the root listing a run decides from must show it."""
    store.require_writable(removes_old=True)
    name = f"witness-{run}-{os.urandom(8).hex()}"
    try:
        store.client.upload_file(store.repo_id, f"{store.root}/{GC}", name, os.urandom(16).hex().encode("ascii"), replace=False)
    except SeafileAPIError as exc:
        raise _failure(f"could not write the freshness witness: {exc}", exc) from None
    return name


def fresh_root(store: "Store", witness: "str | None" = None) -> Listing:
    """The store's root listing, proved as far as it can be: with *witness* it must show the witness file (through ``gc/``)."""
    root = _root(store)
    if witness is not None:
        require_shown(store, root, GC, lambda name: name == witness, f"the listing of the store's root is not proved fresh: the witness file {witness} written a moment ago is not "
                      "in it (a cache or a lagging replica answered); nothing is decided from it")
    return root


def pin_view(store: "Store", root: Listing, pin: str) -> Listing:
    """A missing folder cannot prove that its previously observed files are safe to remove."""
    parent = _child(store, root, PINS, "the pins folder")
    return _child(store, parent, pin, "the pin folder")


def remaining_pin_files(store: "Store", root: Listing, pin: str) -> set[str]:
    """A server can omit empty directories. Require absence in a witnessed parent."""
    if root.entry(PINS) is None:
        return set()
    parent = _child(store, root, PINS, "the pins folder")
    if parent.entry(pin) is None:
        return set()
    folder = _child(store, parent, pin, "the pin folder")
    return {str(e.get("name")) for e in folder.entries if e.get("type") != "dir"}


def any_object_copy(store: "Store", root: Listing, wanted: set[str]) -> bool:
    """Include numbered copies, tombstones and unknown spellings. List each fan-out folder once."""
    if wanted and root.entry("blobs") is not None:
        blobs = _child(store, root, "blobs", "the blobs folder")
        for xx in {digest[:2] for digest in wanted}:
            if blobs.entry(xx) is not None:
                fanout = _child(store, blobs, xx, "the object folder")
                if any(name[:64] in wanted for name in fanout.names()):
                    return True
    return False


def object_folder(store: "Store", root: Listing, name: str, blobs: "Listing | None" = None) -> "Listing | None":
    """``blobs/`` (*name* is ``""``; ``None`` when the root has none) or the folder *name* in it, reached from *root*.  *blobs*: that folder, when it was listed through this root already."""
    if blobs is None and root.entry("blobs") is not None:
        blobs = _child(store, root, "blobs", "the blobs folder")
    if not name:
        return blobs
    if blobs is None:
        raise NotFresh("the blobs folder was listed a moment ago and is gone; nothing is decided from it (run it again)")
    return _child(store, blobs, name, f"the object folder {name}")


def pins_view(store: "Store", root: Listing) -> "dict[str, Listing]":
    """Every pin folder's listing, each proved against its parent's id.  No ``pins/`` folder in a proved root is no pins."""
    if root.entry(PINS) is None:
        return {}
    pins = _child(store, root, PINS, "the pins folder")
    view: "dict[str, Listing]" = {}
    for entry in pins.entries:
        name = str(entry.get("name", ""))
        if entry.get("type") == "dir":
            view[name] = _child(store, pins, name, f"the pin folder {name}")
    return view
