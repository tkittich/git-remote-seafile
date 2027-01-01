"""What keeps older versions of this tool out of a repository in format 2 (DESIGN_0.12_REDESIGN.md 3.5).

Releases before 0.12 read and write ``refs/`` and ``objects/pack/``.  A repository in format 2 keeps its state in the
log, so an old client that finds nothing, or something stale, must *fail* and not report an empty repository (its
``fetch --prune`` would then delete every tracking branch).  Four things make it fail, measured against v0.3.3 to
v0.10.23 and 0.11.3 (``keep_probes/review_draft5``) and every release (``tools/upgrade_matrix.py``):

* a lock ticket that never expires, which 0.4.3 and later helpers obey;
* a lock *file* that never expires, the one lock of 0.1, 0.2 and 0.4.0 to 0.4.2 (their pushes and gc stop; 0.1 and 0.2 still read the repository as empty; 0.7 and 0.8 delete it as clutter, but the ticket stops them,
  and the next push of this version writes it again);
* an **empty** file under ``refs/heads`` whose name is a Seafile conflict copy: old clients skip it by name, so
  ``refs/`` reads as empty, and an old payload gc (which takes no lock) refuses to act on a ``refs/`` that holds a
  conflict copy.  A marker with text in it is listed as a ref by v0.3.3;
* a **valid** pack of no objects in ``objects/pack/``: with no pack there, old clients report an empty repository.  A
  junk file instead breaks their ``gc`` and every later fetch.

Nothing here deletes, and only a lock file that nobody holds any more is overwritten.  Whoever writes the log puts back what is missing.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
import struct
import sys
import time
from typing import TYPE_CHECKING, Any, Iterable

from . import numbering
from .client_base import STORE_MARKER
from .client import ListedButUnreadableError, SeafileAPIError, SeafileClient
from .listing import Absent, agreed_entries, entries_of, judged, Present, probe_file, Unknown

if TYPE_CHECKING:
    from . import repolog

MARKER_NAME = "UPGRADED do not delete (SFConflict upgrade 2026-12-11-00-00-00)"
#: The name git gives a pack of no objects: the SHA-1 of an empty object list.
PLACEHOLDER_STEM = "pack-da39a3ee5e6b4b0d3255bfef95601890afd80709"
TICKET_NONCE = "0" * 32
TICKET_FOLDER = ".git-lock.d"
LOCK_FILE = ".git-lock.json"
#: constant, so a listing tells it from any other lock without a download; the time it names is in the year 2286
LOCK_BODY = json.dumps({"owner": "upgraded to format 2 (0.12): do not remove", "machine": "format-2", "nonce": TICKET_NONCE, "timestamp": 9999999999, "lease": 900}).encode("utf-8")
#: a lock is never taken to be held longer than this past its time stamp
_LEASE_CAP = 900.0


class UnreadableLock(ValueError):
    """The old lock file holds something that is not a lock, so it cannot be told whether somebody holds it."""


def empty_pack() -> bytes:
    body = b"PACK" + struct.pack(">II", 2, 0)
    return body + hashlib.sha1(body).digest()


def empty_index() -> bytes:
    """The version 2 index of :func:`empty_pack`: no objects, the pack's own checksum, then its own."""
    body = b"\xfftOc" + struct.pack(">I", 2) + b"\x00" * (256 * 4) + empty_pack()[-20:]
    return body + hashlib.sha1(body).digest()


def ticket_body(now: "float | None" = None) -> bytes:
    """A lock ticket whose lease does not run out: the owner says why, and 0.4 and later helpers wait for it."""
    now = time.time() if now is None else now
    body: dict[str, Any] = {
        "owner": "upgraded to format 2 (0.12): do not remove", "machine": "format-2", "machine_id": "0", "install_id": "0",
        "nonce": TICKET_NONCE, "timestamp": now + 3e9, "order_ts": 1.0, "lease": 900, "pid": 0, "holding": True, "held_since": now,
    }
    return json.dumps(body).encode("utf-8")


def _names(client: SeafileClient, repo_id: str, folder: str) -> "set[str]":
    return {e["name"] for e in entries_of(client, repo_id, folder)}


def _ends(lock: "dict[str, Any]") -> float:
    """When a lock (a ticket or the lock file) stops holding, by the time stamp it carries: the one place this is read, so the check before the upgrade's ticket and the wait after it cannot differ."""
    return float(lock["timestamp"]) + min(float(lock.get("lease", _LEASE_CAP)), _LEASE_CAP)


@dataclass(frozen=True)
class _Lock:
    data: bytes
    holding: bool
    ends: float


def _as_lock(data: bytes) -> _Lock:
    said = json.loads(data)
    return _Lock(data, bool(said.get("holding")), _ends(said))


def _read_lock(client: SeafileClient, repo_id: str, path: str) -> "_Lock | None":
    """What the lock (a ticket or the lock file) at *path* says; ``None`` when it was given back.  The one reader of an old version's lock.

    :class:`UnreadableLock`, after which a person is told to delete the file, only when two downloads agree on it at the size the folder lists.  One garbled answer (a proxy's sign-in page) is
    :class:`ListedButUnreadableError`: it says nothing about the file, and the lock it hides may be held."""
    try:
        return judged(client, repo_id, path, _as_lock, (ValueError, KeyError, TypeError, AttributeError), max_bytes=65536)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise UnreadableLock(f"{path} cannot be read as a lock ({type(exc).__name__})") from exc


@dataclass(frozen=True)
class OldLocks:
    """What older versions' locks say now: ``wait`` seconds until the last one runs out (0 when none is held), or the ``problem`` that makes it impossible to tell."""

    wait: float = 0.0
    problem: "str | None" = None


def old_locks(client: SeafileClient, repo_id: str, repo_path: str, now: "float | None" = None) -> OldLocks:
    """Read every older version's lock (the tickets in ``.git-lock.d`` and the single lock file) and judge them, writing nothing.

    The one judgement asked before the upgrade's ticket locks anybody out, by ``upgrade --dry-run``, and by the wait that follows the ticket (``upgrade2._wait_for_old_clients``; round 8, Opus F1):
    what it refuses before, the wait cannot refuse after.
    """
    base = repo_path.rstrip("/")
    folder = f"{base}/{TICKET_FOLDER}"
    now = client.get_server_time() if now is None else now
    wait = 0.0
    for name in sorted(_names(client, repo_id, folder)):
        if name == f"{TICKET_NONCE}.json" or numbering.is_numbered_copy(f"{TICKET_NONCE}.json", name):
            continue          # the fence's own ticket, or a copy two first pushers left of it
        try:
            ticket = _read_lock(client, repo_id, f"{folder}/{name}")
        except UnreadableLock as exc:
            return OldLocks(problem=f"the lock ticket {exc}, so it cannot be told whether an older version is pushing now; if it is stale "
                                    "(an older push that died), delete that ticket file in the library's web interface, then upgrade again")
        if ticket is None:          # given back since the folder was listed
            continue
        if ticket.holding and not client.server_time_measured:          # this machine's clock must not decide that an older push is over
            return OldLocks(problem=f"the server sends no Date header, so it cannot be told whether the lock ticket {folder}/{name} is still held; if no older version is running, "
                                    "delete that ticket file in the library's web interface, then upgrade again")
        if ticket.holding and ticket.ends > now:
            wait = max(wait, ticket.ends - now)
    # the lock file is judged every time, a held ticket or not: what it refuses must be refused before our ticket, never after the wait (round 9, Opus F3)
    path = f"{base}/{LOCK_FILE}"
    if LOCK_FILE not in _names(client, repo_id, base or "/"):
        return OldLocks(wait=wait)
    try:
        lock = _read_lock(client, repo_id, path)
    except UnreadableLock as exc:
        return OldLocks(problem=f"{exc}, so it cannot be told whether an older version is pushing now; if none is, delete that file in the library's "
                                "web interface, then upgrade again")
    if lock is None or lock.data == LOCK_BODY:          # given back since the folder was listed, or the fence's own
        return OldLocks(wait=wait)
    if not client.server_time_measured:
        return OldLocks(problem=f"the server sends no Date header, so it cannot be told whether {path} is still held; if no older version is running, delete that file in the library's web interface, then upgrade again")
    return OldLocks(wait=max(wait, lock.ends - now))


def take_lock_file(client: SeafileClient, repo_id: str, repo_path: str) -> "bool | None":
    """Make the old single lock file the fence's: ``True`` if it was written now, ``False`` if it already was, ``None`` while an old version holds it (nothing is written then).
    A lock nobody holds any more is overwritten; what is written is read back before it is believed.  What the file says is judged by :func:`old_locks`, which is asked first."""
    base = repo_path.rstrip("/")
    path = f"{base}/{LOCK_FILE}"
    lock = _read_lock(client, repo_id, path) if LOCK_FILE in _names(client, repo_id, base) else None
    if lock is not None:
        if lock.data == LOCK_BODY:
            return False
        if not client.server_time_measured or client.get_server_time() < lock.ends:          # this machine's clock must not decide that an old push is over
            return None
    client.upload_file(repo_id, base or "/", LOCK_FILE, LOCK_BODY, replace=lock is not None)
    ans = probe_file(client, repo_id, path, max_bytes=65536)
    if isinstance(ans, Unknown):
        raise ans.error or SeafileAPIError(ans.reason)
    if isinstance(ans, Absent):
        return None
    assert isinstance(ans, Present)
    return True if ans.value == LOCK_BODY else None


def put_ticket(client: SeafileClient, repo_id: str, repo_path: str) -> bool:
    """Write the lock ticket if it is not there; ``True`` if it was written now."""
    base = repo_path.rstrip("/")
    if f"{TICKET_NONCE}.json" in _names(client, repo_id, f"{base}/{TICKET_FOLDER}"):
        return False
    client.upload_file(repo_id, f"{base}/{TICKET_FOLDER}", f"{TICKET_NONCE}.json", ticket_body(), replace=False)
    return True


def put_back(client: SeafileClient, repo_id: str, repo_path: str, state: "repolog.State | None") -> list[str]:
    """Write whatever of the four is missing (over nothing but a dead lock file); return what was written.

    *state*: what the log says (``None``: there is no log yet).  When it names packs, or branches whose packs were taken out of use, an ``objects`` folder that is not there was deleted by somebody, and the placeholder waits until it is back: the library's trash does not
    list a deleted folder once one of that name exists again (CE and Pro 13.0, ``tools/recovery_drill.py``), so ``doctor`` itself took the way back away."""
    base = repo_path.rstrip("/")
    written: list[str] = []
    heads = _names(client, repo_id, f"{base}/refs/heads")
    if MARKER_NAME not in heads:
        client.upload_file(repo_id, f"{base}/refs/heads", MARKER_NAME, b"", replace=False)
        written.append("the marker under refs/heads")
    packs = _names(client, repo_id, f"{base}/objects/pack")
    deleted = not {f"{PLACEHOLDER_STEM}.idx", f"{PLACEHOLDER_STEM}.pack"} <= packs and state is not None and bool(state.packs or state.broken) and \
        not all("objects" in {str(e.get("name")) for e in entries_of(client, repo_id, base)} for _look in range(2))          # one old listing showed it still, and it was made anew (W808)
    for suffix, data in () if deleted else ((".idx", empty_index()), (".pack", empty_pack())):
        if f"{PLACEHOLDER_STEM}{suffix}" not in packs:
            client.upload_file(repo_id, f"{base}/objects/pack", f"{PLACEHOLDER_STEM}{suffix}", data, replace=False)
            written.append(f"the placeholder pack{suffix}")
    tickets = _names(client, repo_id, f"{base}/{TICKET_FOLDER}")
    if f"{TICKET_NONCE}.json" not in tickets:
        client.upload_file(repo_id, f"{base}/{TICKET_FOLDER}", f"{TICKET_NONCE}.json", ticket_body(), replace=False)
        written.append("the lock ticket")
    try:
        if take_lock_file(client, repo_id, base):          # held by an old version (``None``): its write, if any, is found by ``strays``
            written.append("the lock file older versions obey")
    except UnreadableLock as exc:
        sys.stderr.write(f"Note: {exc}, so it was left as it is; versions 0.1 to 0.4.2 are not held off by it. If no older version is running, delete it in the library's web interface.\n")
    except ListedButUnreadableError as exc:          # an obsolete file must not stop a push, a cleanup or a repair
        sys.stderr.write(f"Note: {exc}. It was left as it is; versions 0.1 to 0.4.2 may not be held off until a later run reads it.\n")
    return written


def is_marker(name: str) -> bool:
    """*name* (a leaf or a path) is the fence's marker or a copy the server numbered (two first pushers, or an upload sent twice, leave ``<marker> (1)``).

    **The one test of it**: seven places spelled it as ``== MARKER_NAME`` or ``endswith(MARKER_NAME)``, and the three that missed a numbered copy
    made ``doctor`` fail for good on a state ``gc`` and the push accept (round 11, Opus O2; class AB)."""
    leaf = name.rpartition("/")[2]
    return leaf == MARKER_NAME or numbering.is_numbered_copy(MARKER_NAME, leaf)


class HoldsAnother(SeafileAPIError):
    """Another repository or an ``sfblob`` store stands in a folder that this repository keeps for its own files."""


def refuse_another(client: SeafileClient, repo_id: str, entries: "Iterable[dict[str, Any]]", folder: str) -> None:
    """Raise :class:`HoldsAnother` when *folder*, with these *entries*, is a repository or a store.  Two names are no proof: ``fix/refs`` and ``fix/objects/x`` are branches; a pack is.  It was taken for what an older version wrote, and the ``upgrade`` that this advised
    said to remove its files, one after another (W669)."""
    kinds = {str(e.get("name")): e.get("type") for e in entries}

    def packs(place: str) -> bool:
        return any(str(e.get("name")).endswith(".pack") for e in entries_of(client, repo_id, place))

    if kinds.get(STORE_MARKER, "dir") != "dir" or kinds.get("objects") == "dir" and (kinds.get("refs") == "dir" or kinds.get("log") == "dir") and (packs(f"{folder}/objects/pack") or packs(f"{folder}/objects/pack2")):
        raise HoldsAnother(f"{folder} is another repository or sfblob store, in a folder that this repository keeps its own files in: move the whole folder to another place in the library's web interface, "
                           "use its new address from then on, and run this again. Remove none of its files")


def another_inside(client: SeafileClient, repo_id: str, folder: str) -> "str | None":
    """Why *folder* is not deleted: a repository or a store is in it, or is it.  ``gc`` judged a folder of its own by the name alone, and deleted one that was pushed into it (W674)."""
    entries = entries_of(client, repo_id, folder)
    try:
        refuse_another(client, repo_id, entries, folder)
    except HoldsAnother as exc:
        return str(exc)
    return next((why for e in entries if e.get("type") == "dir" and (why := another_inside(client, repo_id, f"{folder}/{e['name']}")) is not None), None)


def strays(client: SeafileClient, repo_id: str, repo_path: str, taken_in: "tuple[str, ...]" = (), *, sure: bool = False) -> list[str]:
    """What an older client left where only the marker belongs: files under ``refs/``, or an upgrade's renamed folder the log does not name.

    *taken_in* is what the head the caller read says; when something is found, the head is read again: another machine may have taken it in since.  With *sure* each folder is asked
    until its answers agree: `upgrade` says "nothing to do" from it, where a push or a gc merely looks again the next time."""
    from . import repolog          # which imports ``packs``, which imports this module

    found = _strays(client, repo_id, repo_path, taken_in, sure)
    if found:
        later = repolog.read_head(client, repo_id, repo_path)
        if later is not None and later.state.taken_in != taken_in:
            found = _strays(client, repo_id, repo_path, later.state.taken_in, sure)
    for name in found:
        folder, _, leaf = f"{repo_path.rstrip('/')}/{name}".rpartition("/")
        try:
            is_folder = any(e.get("name") == leaf and e.get("type") == "dir" for e in entries_of(client, repo_id, folder))
            why = another_inside(client, repo_id, f"{folder}/{leaf}") if is_folder else None
        except ListedButUnreadableError:          # what is found stops the caller either way, and the upgrade that it advises reads it again and says so
            continue
        if why is not None:
            raise HoldsAnother(why)
    return found


def _holds_a_file(client: SeafileClient, repo_id: str, folder: str, name: str, sure: bool) -> bool:
    """Whether *name* in *folder* is a file, or a folder with one in it.  An empty folder is no branch: what is left when a branch file is deleted in the web interface stopped every ``gc`` and
    ``push``, and the ``upgrade`` they advised found nothing to take in."""
    if not any(e.get("type") == "dir" for e in (agreed_entries if sure else entries_of)(client, repo_id, folder) if e["name"] == name):
        return True
    path = f"{folder}/{name}"
    return any(_holds_a_file(client, repo_id, path, inner, sure) for inner in sorted(str(e["name"]) for e in (agreed_entries if sure else entries_of)(client, repo_id, path)))


def _strays(client: SeafileClient, repo_id: str, repo_path: str, taken_in: "tuple[str, ...]", sure: bool) -> list[str]:
    base = repo_path.rstrip("/")

    def names(folder: str) -> "set[str]":
        return {str(e["name"]) for e in (agreed_entries if sure else entries_of)(client, repo_id, folder)}
    found: list[str] = []
    for name in sorted(names(f"{base}/refs")):
        if name != "heads" and _holds_a_file(client, repo_id, f"{base}/refs", name, sure):          # an empty numbered copy is what two first pushers leave
            found.append(f"refs/{name}")
    for name in sorted(names(f"{base}/refs/heads")):
        if not is_marker(name) and _holds_a_file(client, repo_id, f"{base}/refs/heads", name, sure):          # two first pushers at once leave a copy (F6 of the 0.12 review)
            found.append(f"refs/heads/{name}")
    for name in sorted(names(base)):
        if name.startswith("refs.pre2-") and name not in taken_in:
            found.append(name)
    return found


class WorkWaiting(RuntimeError):
    """An older version wrote something the log does not know: until it is taken in, nothing is known to be unused."""


def waiting_text(found: "list[str]") -> str:
    """The one sentence for what :func:`strays` found."""
    return f"an older version of git-remote-seafile wrote into this repository ({', '.join(found[:3])})"


def require_nothing_waiting(client: SeafileClient, repo_id: str, repo_path: str, state: "repolog.State") -> None:
    """Raise :class:`WorkWaiting` when an older version left work the log does not know.  A listing that fails raises too: "don't know" deletes nothing.

    **Every deleter asks this, at its start and again right before each delete or each entry that takes something out of use** (upgrade review 2026-12-25, 2).  An older version pushes a thin pack
    against the packs in ``objects/pack``, which are the very ones a cleanup deletes a month after the upgrade: its waiting branch then loses its history, and the take-in records it as broken."""
    found = strays(client, repo_id, repo_path, state.taken_in)
    if found:
        raise WorkWaiting(f"{waiting_text(found)}, and it may need what looks unused here: run 'git-remote-seafile upgrade <url>' to take it in, then run again")


__all__ = ["HoldsAnother", "MARKER_NAME", "PLACEHOLDER_STEM", "WorkWaiting", "another_inside", "empty_index", "empty_pack", "is_marker", "put_back", "refuse_another", "require_nothing_waiting", "strays", "ticket_body", "waiting_text"]
