"""Bring an object back from the copies that were set aside, or from the library's trash.

``free`` sets an object aside before it deletes it, under ``<sha>.gc-<run>`` (a tombstone); a numbered or a damaged copy is set aside under ``<sha>.dup-<run>-<k>``.  ``get``, ``status --verify``
and the weekly run give an object that is needed its name back.  What an answer to a rename says is not believed (F3, F4, F9): the folder is listed.  Nothing here deletes an object: what is damaged
is set aside too, and ``free`` deletes it once it has read the object under its own name.
"""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..client import SeafileAPIError
from ..listing import holds_the_object
from .names import with_store
from .store_base import StoreError

if TYPE_CHECKING:
    from .store import Store

#: ``<sha>.gc-<run>``, or ``<sha> (n).gc-<run>`` when a rename landed on a taken name (the server numbers before the last dot: PROTOCOL F2, F19; round 18, DeepSeek 13).
TOMBSTONE = re.compile(r"^([0-9a-f]{64})(?: \((\d+)\))?\.gc-([0-9a-f]+)$")
#: A numbered copy, or a damaged object, set aside under a name that is used once: ``<sha>.dup-<run>-<k>``.  Nothing is known of its bytes until they are read.
DUP = re.compile(r"([0-9a-f]{64})\.dup-([^ /()]+)-(\d+)")
#: The copy the server numbered when an upload or a rename met a taken name.
COPY = re.compile(r"([0-9a-f]{64}) \((\d+)\)")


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
    failed: "list[str]" = field(default_factory=list)           # none to choose, or a rename whose outcome the listing did not confirm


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


def restore_from_trash(store: "Store", sha: str, *, damaged: bool = False) -> bool:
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
            m = TOMBSTONE.fullmatch(str(i.get("obj_name", ""))) if isinstance(i, dict) else None
            if m and m.group(1) == sha and not i.get("is_dir") and i.get("commit_id"):
                hits.append(i)
            by_hand = by_hand or isinstance(i, dict) and str(i.get("obj_name", "")) == sha
        scan_stat = data.get("scan_stat") if isinstance(data, dict) else None
        if not (isinstance(data, dict) and data.get("more") and scan_stat):
            break
    else:                                                                # the ceiling, not the end of the trash: said, so "not found" is not read as "gone"
        sys.stderr.write(f"Note: the library's trash was read to its limit ({TRASH_MAX_PAGES * 50:,} items) without finding {sha[:12]}; it may still be deeper in the trash: restore it in the web interface\n")
        sys.stderr.flush()
    back = any(_revert_one(store, folder, sha, hit, damaged=damaged) for hit in hits[:TRASH_TRIES])        # an entry that does not hash right does not end the search
    if by_hand and not back:
        sys.stderr.write(f"Note: the library's trash holds a file named {sha[:12]}... that was deleted by hand or because it was damaged: restore `blobs/{sha[:2]}/` from the trash "
                                    f"in the web interface, then `{with_store('sfblob status --verify --deep', store.typed_store)}`\n")
        sys.stderr.flush()
    return back


def _revert_one(store: "Store", folder: str, sha: str, hit: dict, *, damaged: bool = False) -> bool:
    client = store.client
    name = str(hit["obj_name"])
    try:
        resp = client.session.put(f"{client.server_url}/api2/repos/{store.repo_id}/file/revert/", params={"p": f"{folder}/{name}"},
                                  data={"commit_id": hit["commit_id"], "p": f"{folder}/{name}"}, timeout=client.timeout)
    except Exception as exc:  # noqa: BLE001 - a second chance only; said, so the caller's "could not be brought back" is not read as "lost"
        sys.stderr.write(f"Note: restoring {name} from the library's trash failed ({type(exc).__name__}); it may still be there: run it again\n")
        sys.stderr.flush()
        return False
    if resp.status_code != 200:          # said like the request that failed (W569): the caller's "not in the store" alone reads as "lost"
        sys.stderr.write(f"Note: the server refused to restore {name} from the library's trash (HTTP {resp.status_code}); it may still be there: run it again, or restore it in the web interface\n")
        sys.stderr.flush()
        return False
    listing = store._listing(folder, fresh=True)
    entry = next((e for e in (listing.entries if listing else ()) if e.get("name") == name and e.get("type") != "dir"), None)
    if entry is None or listing is None:
        sys.stderr.write(f"Note: the server answered that it restored {name} from the library's trash, and does not list it: run it again\n")
        sys.stderr.flush()
        return False
    present = next((e for e in listing.entries if e.get("name") == sha), None)
    if present is not None and (not damaged or present.get("type") == "dir"):          # something is under the object's own name: not ours to replace
        return False
    try:
        whole = _holds(store, f"{folder}/{name}", sha)
    except Exception as exc:  # noqa: BLE001 - not proved: the tombstone stays where it is, and the reason is said
        sys.stderr.write(f"Note: {name}, restored from the library's trash, could not be read back to be checked ({type(exc).__name__}); it stays where it is: run it again\n")
        sys.stderr.flush()
        return False
    if not whole:
        # Read whole (a short body raises) and wrong: left here, the next rescue would give it the object's name unread.  It goes back to the trash it came from.
        client.remove_leftover(store.repo_id, f"{folder}/{name}", file_only=True)          # one that stays is found by ``status --verify --deep``
        return False
    return _take_the_name(store, folder, name, sha, entry, present)


def _holds(store: "Store", path: str, sha: str) -> bool:
    """Whether the file at *path* is the object *sha*: downloaded and hashed, written nowhere.  A file that did not arrive is an error, never "it is not"."""
    found = holds_the_object(store.client, store.repo_id, path, sha)
    if found is None:
        raise SeafileAPIError(f"{path} was listed a moment ago and is gone")
    return found


def whole_copy(store: "Store", folder: str, sha: str, names: "dict[str, dict]", size: "int | None" = None, *, read: bool = True, unread: bool = True, sure: bool = False) -> "str | None":
    """Which of the tombstones of *sha* in *names* (name -> listed entry) to rename back.  **The one place that chooses**: the first by name was taken, and where that copy was cut short and another
    was whole, the short one took the object's name (W509).  ``None``: no copy, none is the object, or it could not be told.

    One file id is one content: when a single id is left at the wanted *size* (or at any, when the caller does not know the size) it is taken unread, as every reader hashes what it gets.
    Everything else is read, or with ``read=False`` (a run with a time budget) left where it is for ``get`` and ``status --verify``.  With ``unread=False`` nothing is taken unread: it is to replace
    something.  *sure*: a copy that could not be read is an error, so ``None`` means that every one was read and is damaged."""
    copies = [n for n, e in sorted(names.items()) if (m := TOMBSTONE.fullmatch(n)) and m.group(1) == sha and e.get("type") != "dir"]
    likely = [n for n in copies if size is None or names[n].get("size") == size]
    ids = {names[n].get("id") for n in likely}
    if unread and (len(likely) == 1 or (len(ids) == 1 and None not in ids)):
        return likely[0]
    # What nobody has looked into is only ever read: the only good copy may be a numbered one beside a damaged object.
    copies += [n for n, e in sorted(names.items()) if (m := DUP.fullmatch(n) or COPY.fullmatch(n)) and m.group(1) == sha and e.get("type") != "dir"]
    failed: "Exception | None" = None
    for name in [*likely, *(n for n in copies if n not in likely)] if read else ():          # the size a layer gives may be the wrong one, so the others are read too
        try:
            if _holds(store, f"{folder}/{name}", sha):
                return name
        except (SeafileAPIError, OSError) as exc:          # requests' own errors are OSErrors
            failed = exc
    if failed is not None and sure:
        raise failed
    if failed is not None:          # not judged, so nothing is renamed, and the caller reports the object as not brought back
        sys.stderr.write(f"Note: of {len(copies)} copies of {sha[:12]}... none that could be read is whole, and one could not be read ({type(failed).__name__}); they stay where they are: run it again\n")
        sys.stderr.flush()
    return None


def rename_whole_back(store: "Store", folder: str, sha: str, names: "dict[str, dict]", report: Recovery, size: "int | None" = None, *, read: bool = True) -> None:
    """Give *sha* its name back from the tombstone :func:`whole_copy` chooses; none to choose is a failure, recorded under the hash."""
    name = whole_copy(store, folder, sha, names, size, read=read)
    if name is None:
        report.failed.append(sha)
        return
    rename_back(store, folder, name, sha, names[name], report)


def _take_the_name(store: "Store", folder: str, name: str, sha: str, entry: "dict", present: "dict | None") -> bool:
    """Give the copy *name* the object's name.  *present*, the damaged file that has it now, is set aside first; the caller has read *name* and it is the object.  Listed again just before: another
    machine may have mended it since, and setting its good file aside would leave the object without a name."""
    if present is not None:
        now = store._listing(folder, fresh=True)
        ids = {str(e.get("name")): e.get("id") for e in (now.entries if now else ())}
        if ids.get(sha) != present.get("id") or ids.get(name) != entry.get("id"):
            return False
        try:
            store.client.rename_entry_result(store.repo_id, f"{folder}/{sha}", f"{sha}.dup-{os.urandom(8).hex()}-0")
        except (SeafileAPIError, OSError):
            pass          # refused, or the answer was lost: the listing says which
        now = store._listing(folder, fresh=True)
        if now is None or any(e.get("name") == sha for e in now.entries):
            return False
    report = Recovery()
    rename_back(store, folder, name, sha, entry, report)
    return sha in report.renamed_back


def rescue(store: "Store", sha: str, size: "int | None" = None, *, damaged: bool = False) -> bool:
    """Bring an object back from the copies set aside, then from the library's trash.  *damaged*: the caller read what is under the object's name and it is not the object; without it a name that is
    taken is left alone.  Two looks: another machine may be mending the same object, and what one of them leaves the other finds."""
    folder = f"{store.root}/blobs/{sha[:2]}"
    judged: Any = None
    for _look in range(2):
        listing = store._listing(folder, fresh=True)
        if listing is None:
            break
        names = {str(e.get("name")): e for e in listing.entries}
        present = names.get(sha)
        if present is not None and (not damaged or present.get("type") == "dir"):
            return False
        try:
            if present is not None:
                if judged is not None and present.get("id") != judged:          # not the file the caller read: another machine put it there since
                    return _holds(store, f"{folder}/{sha}", sha)
                judged = present.get("id")
                names = {n: e for n, e in names.items() if e.get("id") != judged}          # its own bytes are what was read
            name = whole_copy(store, folder, sha, names, size, unread=not damaged)
            if name is None:
                break
            if _take_the_name(store, folder, name, sha, names[name], present):
                return True
        except (StoreError, SeafileAPIError, OSError) as exc:
            sys.stderr.write(f"Note: {sha[:12]}... could not be brought back from the copies set aside ({type(exc).__name__}); the library's trash is searched next\n")
            sys.stderr.flush()
            break
    return restore_from_trash(store, sha, damaged=damaged)


def rename_back(store: "Store", folder: str, name: str, sha: str, entry: "dict", report: Recovery) -> None:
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
