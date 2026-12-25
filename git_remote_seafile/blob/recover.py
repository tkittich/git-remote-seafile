"""``gc --recover``: finish what a crashed or interrupted ``gc`` left (STORE.md D6 rule 9, PROTOCOL.md section 4 and 5).

A tombstone is ``<sha>.gc-<run>`` beside where ``<sha>`` was.  This renames one back when **its object is absent and a pin names it**
(safe: the name only ever held committed bytes, and ``get`` still hashes, R3).  It never deletes a tombstone that nothing proves is a
duplicate and never uses RESUME.md D1's three-case rule, because a tombstone is whatever was due, possibly damaged:

* ``<sha>`` absent and pinned: rename the tombstone to ``<sha>``, then **read the folder** (never trust the answer: F3, F4, F9) and
  require ``<sha>`` listed at the tombstone's size and file id, with the tombstone gone;
* ``<sha>`` present and its **file id equals the tombstone's** (F8, I7): the tombstone is a duplicate, deleted (typed: never a folder);
* ``<sha>`` present with another file id: reported and left alone;
* not pinned: left to the housekeeper (the run that made it deletes it, or a later run adopts it).

What the pins say is read through the freshness chain (``pins.read_all_verified``) and anything that cannot be proved stops the run.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..client import NotAFileError, SeafileAPIError
from . import pins
from .names import with_store
from .store import StoreError, _failure

if TYPE_CHECKING:
    from .store import Store

#: ``<sha>.gc-<run>``, or ``<sha> (n).gc-<run>`` when a rename landed on a taken name (the server numbers before the last dot: PROTOCOL F2, F19; round 18, DeepSeek 13).
TOMBSTONE = re.compile(r"^([0-9a-f]{64})(?: \((\d+)\))?\.gc-([0-9a-f]+)$")
FANOUT = re.compile(r"^[0-9a-f]{2}$")


def run_of(suffix: str) -> str:
    """The run that made a tombstone.  Since round 36 the suffix is the run id (16 hex) and two more for **which of the run's renames of that object** it was; before, the run id alone."""
    return suffix[:16] if len(suffix) == 18 else suffix


def tombstone_name(sha: str, run: str, send: int) -> str:
    """A name used by one rename request and no other: a request that lands late cannot recreate a name its run, having seen another one, is about to delete."""
    if not 0 <= send <= 255:
        raise ValueError(f"send {send}: a name is never used twice, so there is none left")
    return f"{sha}.gc-{run}{send:02x}"


@dataclass
class Recovery:
    renamed_back: "list[str]" = field(default_factory=list)
    duplicates_deleted: "list[str]" = field(default_factory=list)
    differs: "list[str]" = field(default_factory=list)          # object present under another file id: left, reported
    unpinned: "list[str]" = field(default_factory=list)         # left to the quarantine
    failed: "list[str]" = field(default_factory=list)           # a rename whose outcome the listing did not confirm

    @property
    def clean(self) -> bool:
        return not self.differs and not self.failed


def _fanout_folders(store: "Store") -> "list[str]":
    blobs = store._listing(f"{store.root}/blobs", fresh=True)
    return sorted(str(e.get("name")) for e in (blobs.entries if blobs else ()) if e.get("type") == "dir" and FANOUT.match(str(e.get("name", ""))))


def recover(store: "Store", witness: "str | None" = None) -> Recovery:
    """Rename back every pinned tombstone whose object is absent; report the rest (see the module text)."""
    store.require_writable(removes_old=True)
    held = pins.read_all_verified(store, witness)
    pinned = {r.hex for wanted in held.values() for r in wanted}
    report = Recovery()
    for fan in _fanout_folders(store):
        folder = f"{store.root}/blobs/{fan}"
        listing = store._listing(folder, fresh=True)
        if listing is None:          # ``blobs/`` listed it a moment ago: passing over it would report a recovery that looked at less than all
            raise StoreError(f"{folder} was listed a moment ago and is gone; nothing more is decided (run it again)")
        by_name = {str(e.get("name")): e for e in listing.entries}
        for name, entry in sorted(by_name.items()):
            match = TOMBSTONE.match(name)
            if not match or entry.get("type") == "dir":
                continue
            sha = match.group(1)
            if sha not in pinned:
                report.unpinned.append(name)
                continue
            present = by_name.get(sha)
            if present is not None:
                if present.get("type") != "dir" and present.get("id") and present.get("id") == entry.get("id"):
                    _delete_duplicate(store, folder, name, report)
                    by_name.pop(name, None)
                else:
                    report.differs.append(name)
                continue
            done = len(report.renamed_back)
            _rename_back(store, folder, name, sha, entry, report)
            if len(report.renamed_back) > done:                          # ``<sha>`` is taken now: a second tombstone of the same object is a duplicate, not a rename onto it
                by_name.pop(name, None)
                by_name[sha] = entry
    return report


def _delete_duplicate(store: "Store", folder: str, name: str, report: Recovery) -> None:
    try:
        store.client.delete_file_checked(store.repo_id, f"{folder}/{name}")
    except NotAFileError:
        report.differs.append(name)
        return
    except SeafileAPIError as exc:
        raise _failure(f"could not delete the duplicate tombstone {name}: {exc}", exc) from None
    report.duplicates_deleted.append(name)


def trash_answers(store: "Store") -> bool:
    """Does the library's trash answer for this account?  The trash is the safety net of every delete a housekeeper makes: a library whose trash route does not answer (another edition, a
    non-owner, a server that dropped the route) must not be freed from, so the history guard asks once per run and fails closed.  One request, the smallest page."""
    from urllib.parse import quote
    ask = getattr(store.client, "_json_or_none", None)
    if ask is None:
        return True                                                     # a client with no such route (a test double) is not a refusal here
    data = ask(f"/api/v2.1/repos/{store.repo_id}/trash/?path={quote(store.root + '/blobs')}&per_page=1")
    return isinstance(data, dict) and isinstance(data.get("data"), list)


#: How many chunks of the library's trash a restore reads (the server's ``scan_stat`` cursor; 50 items a chunk or one whole commit: 10,000 or more of the newest deleted items).  An object older than that is still in the server's trash for its owner to restore on the web.
#: The newest entries of one object in the trash that are reverted and hashed before giving up (each revert is a commit).
TRASH_TRIES = 3
TRASH_MAX_PAGES = 200


def restore_from_trash(store: "Store", sha: str) -> bool:
    """Bring an object back from the library's own **trash** when nothing else holds it (a tombstone is the first way; this is the second: the server keeps a deleted file until its history
    expires, and ``file/revert`` puts it back: measured on CE and Pro 13.0.29, tools/probe_reuse.py).

    Housekeeping deletes **tombstones** (``<sha>.gc-<run>``), so those are what the trash holds; a trash item named ``<sha>`` itself is an object a put deleted
    *because it was damaged*, and is never brought back.  The tombstone is reverted **under its own name**, its bytes are streamed and hashed, and only a file whose sha256 is ``sha`` is renamed
    to ``<sha>`` (the same rename as ``recover``).  ``True`` when ``<sha>`` is listed again afterwards."""
    from urllib.parse import quote
    client = store.client
    ask = getattr(client, "_json_or_none", None)
    if ask is None:
        return False
    folder = f"{store.root}/blobs/{sha[:2]}"
    hits: "list[dict]" = []
    by_hand = False          # listed under the plain hash: deleted in the web interface, or a damaged one a put removed; a person decides (W400)
    scan_stat: "str | None" = None
    for _page in range(1, TRASH_MAX_PAGES + 1):                           # the newest first; the server answers 50 an item page whatever per_page says and does not filter by path (CE 13.0.29: a 2,000-file delete left the first 700 beyond 10 pages)
        # The next page is named by the ``scan_stat`` the last answer carried; a ``page`` number is ignored (CE 13.0.29: every page answered the first chunk, and a delete of 1,200 files in
        # a few commits could not be read past its first answer).  A chunk may hold more than ``per_page`` items: one commit's items come whole.
        data = ask(f"/api/v2.1/repos/{store.repo_id}/trash/?path={quote(folder)}&per_page=100" + (f"&scan_stat={quote(str(scan_stat))}" if scan_stat else ""))
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list):          # no answer is not "nothing there": said, so that what the caller reports as gone is not read as proof
            sys.stderr.write(f"Note: the library's trash could not be searched for {sha[:12]} (no answer, or this account may not read it): it may still be there; run it again\n")
            sys.stderr.flush()
            break
        for i in items:
            m = TOMBSTONE.match(str(i.get("obj_name", ""))) if isinstance(i, dict) else None
            if m and m.group(1) == sha and not i.get("is_dir") and i.get("commit_id"):
                hits.append(i)
            by_hand = by_hand or isinstance(i, dict) and str(i.get("obj_name", "")) == sha
        scan_stat = data.get("scan_stat") if isinstance(data, dict) else None
        if not (isinstance(data, dict) and data.get("more") and scan_stat):
            break
    else:                                                                # the ceiling, not the end of the trash: said, so "not found" is not read as "gone"
        sys.stderr.write(f"Note: the library's trash was read to its limit ({TRASH_MAX_PAGES * 50:,} items) without finding {sha[:12]}; it may still be deeper in the trash: restore it in the web interface\n")
        sys.stderr.flush()
    back = any(_revert_one(store, folder, sha, hit) for hit in hits[:TRASH_TRIES])        # an entry that does not hash right does not end the search
    if by_hand and not back:
        sys.stderr.write(f"Note: the library's trash holds a file named {sha[:12]}... that was deleted by hand or because it was damaged: restore `blobs/{sha[:2]}/` from the trash "
                                    f"in the web interface, then `{with_store('sfblob status --verify --deep', store.typed_store)}`\n")
        sys.stderr.flush()
    return back


def _revert_one(store: "Store", folder: str, sha: str, hit: dict) -> bool:
    import hashlib
    import os
    client = store.client
    name = str(hit["obj_name"])
    try:
        resp = client.session.put(f"{client.server_url}/api2/repos/{store.repo_id}/file/revert/", params={"p": f"{folder}/{name}"},
                                  data={"commit_id": hit["commit_id"], "p": f"{folder}/{name}"}, timeout=client.timeout)
    except Exception as exc:  # noqa: BLE001 - a second chance only; said, so the caller's "could not be brought back" is not read as "lost"
        sys.stderr.write(f"Note: restoring {name} from the library's trash failed ({type(exc).__name__}); it may still be there: run it again\n")
        sys.stderr.flush()
        return False
    if resp.status_code != 200:
        return False
    listing = store._listing(folder, fresh=True)
    entry = next((e for e in (listing.entries if listing else ()) if e.get("name") == name and e.get("type") != "dir"), None)
    if entry is None or listing is None:
        return False
    if any(e.get("name") == sha for e in listing.entries):               # something is under the object's own name: not ours to replace
        return False
    h = hashlib.sha256()
    try:
        ok = client.download_file_to(store.repo_id, f"{folder}/{name}", os.devnull, hasher=h)         # hashed as it arrives, written nowhere
    except Exception as exc:  # noqa: BLE001 - not proved: the tombstone stays where it is, and the reason is said
        sys.stderr.write(f"Note: {name}, restored from the library's trash, could not be read back to be checked ({type(exc).__name__}); it stays where it is: run it again\n")
        sys.stderr.flush()
        return False
    if not ok:
        return False
    if h.hexdigest() != sha:
        # Read whole (a short body raises) and wrong: left here, the next rescue would give it the object's name unread.  It goes back to the trash it came from.
        client.remove_leftover(store.repo_id, f"{folder}/{name}", file_only=True)          # one that stays is found by ``status --verify --deep``
        return False
    report = Recovery()
    _rename_back(store, folder, name, sha, entry, report)
    return sha in report.renamed_back


def _rename_back(store: "Store", folder: str, name: str, sha: str, entry: "dict", report: Recovery) -> None:
    try:
        store.client.rename_entry_result(store.repo_id, f"{folder}/{name}", sha)
    except SeafileAPIError:
        pass          # an answer, or the lack of one, is not an outcome (F3, F4, F9): the listing below decides
    after = store._listing(folder, fresh=True)
    if after is None:
        raise StoreError(f"{folder} is gone after renaming {name}: nothing more is decided")
    names = {str(e.get("name")): e for e in after.entries}
    back = names.get(sha)
    # ``<sha>`` listed with the tombstone's id means the bytes are under their own name.  A ``<sha> (N)`` a rename landed as is **not deleted here**: it is a name the server gave and a later
    # write may give again, so a delete of it can land on a newer file.  ``free`` sets it aside under a name of its own and decides it from a proved listing (ISSUES_0.12 A10).
    same = back is not None and back.get("id") == entry.get("id") and back.get("type") != "dir"
    if same and back is not None and back.get("size") == entry.get("size") and name not in names:
        report.renamed_back.append(sha)
        return
    report.failed.append(name)
