"""lock.py - Cooperative mutex locking for git-remote-seafile."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import socket
import sys
import time
import uuid
from pathlib import Path
from typing import Any
from .client import SeafileClient, is_listed_file
from .config import MAX_LEASE_SECONDS, RemoteConfig, default_lock_settle, get_git_config_int
from .refs import CONFLICT_MARKER


class RepositoryLockedError(Exception):
    pass


#: Outcome of re-verifying the lease.  Both non-HELD values fence destructive
#: steps, but they are different events and the user must be told which one
#: happened: LEASE_LOST means another client provably holds the lock (our
#: ticket is gone or carries a foreign nonce), while LEASE_UNKNOWN means we
#: could not read or rewrite our own ticket, so ownership is merely unproven.
#: Reporting a network blip as "lost lock ownership" sends the user hunting for
#: a competing push that never happened.
LEASE_HELD = "held"
LEASE_LOST = "lost"
LEASE_UNKNOWN = "unknown"
#: Our own ticket is still in the queue and still ours, but another active
#: ticket has been granted the lock ahead of it.  Kept distinct from LEASE_LOST
#: on purpose: LOST means our ticket is *gone*, so the user should go looking
#: for the client that reaped it, while PREEMPTED means our ticket is still
#: there and the queue says someone else holds -- an ordering failure, not a
#: lapse, and the two send an operator to different places.
LEASE_PREEMPTED = "preempted"


def describe_ownership_failure(state: str) -> str:
    """Phrase a failed ownership re-check in terms of what actually happened."""
    if state == LEASE_LOST:
        return "another client took over the lock"
    if state == LEASE_PREEMPTED:
        return "another client was granted the lock while this ticket was still held"
    if state == LEASE_UNKNOWN:
        return "the lock ticket could not be read or rewritten, so ownership is unproven"
    return "lock ownership could not be verified"


#: ``unlock --force`` watches the queue for the tickets' lease, at most this long
#: (a running push renews every 20 s or less), looking again every step.
_FORCE_WATCH_CAP_SECONDS = 600.0
_FORCE_WATCH_STEP_SECONDS = 5.0

#: How often a *waiting* client re-sends its ticket to keep the lease fresh.
#: Bounded by a third of the lease, so a queue that is slow to drain cannot let
#: a waiter's own ticket expire out from under it.
_TICKET_REFRESH_SECONDS = 20.0

#: How long a queue scan stays good for the fence in verify_ownership().
#:
#: The fence runs before *every* destructive step, and the delete path calls it
#: once per deleted ref, so re-listing the queue on each call turns an N-ref
#: `push --delete` into N listings.  Rate-limiting the scan costs the fence
#: nothing that matters: the takeover it exists to catch is one where another
#: client holds while our own ticket is still alive, and that condition lasts
#: as long as the other client holds it -- a scan from under a second ago
#: answers it.  The lease itself is still re-proven on every single call, since
#: renew() reads and rewrites the ticket; a ticket that has been *reaped* is
#: therefore caught immediately rather than once per window.
_FENCE_REUSE_SECONDS = 1.0

#: The longest the settlement window is stretched to follow this client's own ticket
#: upload (ROADMAP Z28).  The window is how long an in-flight peer is given to land; a
#: peer on the same link takes about as long to upload as this client just did, so on a
#: slow link a fixed second reads the queue before the peer's ticket exists.  Bounded so a
#: very slow upload cannot hold a push for ever.
_SETTLE_CAP_SECONDS = 10.0


def _queue_key(ticket: dict[str, Any]) -> tuple:
    """Sort key for the ticket queue: granted holders first, then FIFO.

    The holder rank has to be the *primary* key rather than one more element of
    the FIFO tuple.  ``order_ts`` is a client-side estimate of server time
    (local clock + the median offset implied by the ``Date`` header, which has
    one-second resolution), which is all an expiry check needs -- approximate
    shared time -- but it cannot decide who *holds*, because two estimates half
    a second apart are indistinguishable from a genuinely earlier arrival.  A
    newcomer whose estimate came out behind an active holder's therefore sorted
    ahead of it and acquired the lock while the holder was mid-push.

    Among tickets at the same rank the FIFO tuple still decides, so the order
    stays total and every client sorts the same set the same way.
    """
    return (0 if ticket.get("holding") else 1, *ticket.get("_order_key", (0.0, 0.0, "")))


def _f(val: Any) -> float:
    """Coerce a JSON value to float, treating garbage as 0.0 (never raise)."""
    try:
        return float(val)
    except (TypeError, ValueError):
        return 0.0


_LOCAL_MACHINE_ID: str = hex(uuid.getnode())

#: The per-install token, read or created lazily by :func:`_local_install_id`.
_LOCAL_INSTALL_ID: str | None = None


def _local_install_id() -> str:
    """A per-install random token, persisted in the user's home directory.

    Hostname plus the MAC (``uuid.getnode``) used to be the whole machine
    identity, and two containers on one bridge share both: either could look
    at the other's live lock, find the holding PID absent from its own PID
    namespace, and reap it as stale.  The token is one random value per home
    directory, created on first use, so installs differ even when every
    observable property of the "machine" matches.

    An empty return -- a home directory that can be neither read nor written
    -- means "unknown", and the callers fall back to the hostname+MAC
    behavior.  The failure mode of not matching is a lock that waits out its
    lease; the failure mode of a wrongful match is a live lock reaped, so
    only a provable match may reclaim, and the token is cached (including the
    empty one) rather than minted afresh per call.
    """
    global _LOCAL_INSTALL_ID
    if _LOCAL_INSTALL_ID is None:
        path = Path.home() / ".git-remote-seafile" / "install-id"
        token = ""
        try:
            token = path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            token = ""
        if not token:
            token = secrets.token_hex(16)
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(token + "\n", encoding="utf-8")
            except OSError:
                token = ""
        _LOCAL_INSTALL_ID = token
    return _LOCAL_INSTALL_ID


def _is_pid_alive(pid: int) -> bool:
    """Check if a process with the given PID is currently running."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes
            # A dedicated WinDLL instance with use_last_error=True is the
            # documented way to read the failing call's error code:
            # ctypes.windll.kernel32.GetLastError() can return a stale value
            # because ctypes' own internal foreign calls between OpenProcess
            # and this call may clobber the thread's last error -- and a stale
            # read here misclassifies a *live* holder as dead, which lets the
            # fast-reclaim path steal an active lock.  Proper prototypes also
            # matter: without restype, HANDLE (64-bit) truncates to c_int and
            # a truncated handle can read as 0 (same steal) or close an
            # unrelated kernel object in CloseHandle.
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            ERROR_ACCESS_DENIED = 5
            ERROR_INVALID_PARAMETER = 87
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.OpenProcess.argtypes = (
                wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
            )
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.GetExitCodeProcess.argtypes = (
                ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD),
            )
            kernel32.CloseHandle.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
            handle = kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION, False, wintypes.DWORD(pid)
            )
            if not handle:
                err = ctypes.get_last_error()
                # Access denied means the process exists but is protected --
                # alive for our purposes.  An invalid PID reads as dead.
                if err == ERROR_ACCESS_DENIED:
                    return True
                if err == ERROR_INVALID_PARAMETER:
                    return False
                # Unknown failure: answer "alive" and let the lease expire
                # rather than reclaim on a guess.
                return True
            try:
                exit_code = wintypes.DWORD()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == STILL_ACTIVE
                return False
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return True
    else:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except (OverflowError, ValueError):
            # A pid beyond the OS's pid_t cannot name a live process; reading
            # it as "alive" kept such a ticket (and my fixtures) unreclaimable.
            return False
        except Exception:
            return True


def _process_creation_time(pid: int) -> str | None:
    """Creation time of process *pid*, or None if unavailable/unreadable.

    Differentiates an active process from a recycled PID: on Windows, a killed
    process's PID may soon belong to an unrelated long-lived process.
    """
    if pid <= 0:
        return None
    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.OpenProcess.argtypes = (
                wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
            )
            kernel32.GetProcessTimes.restype = wintypes.BOOL
            kernel32.GetProcessTimes.argtypes = (
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_ulonglong),
                ctypes.POINTER(ctypes.c_ulonglong),
                ctypes.POINTER(ctypes.c_ulonglong),
                ctypes.POINTER(ctypes.c_ulonglong),
            )
            kernel32.CloseHandle.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
            handle = kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION, False, wintypes.DWORD(pid)
            )
            if not handle:
                return None
            try:
                created, exited, kernel, user = (ctypes.c_ulonglong() for _ in range(4))
                ok = kernel32.GetProcessTimes(
                    handle,
                    ctypes.byref(created),
                    ctypes.byref(exited),
                    ctypes.byref(kernel),
                    ctypes.byref(user),
                )
                return str(created.value) if ok else None
            finally:
                kernel32.CloseHandle(handle)
        stat_line = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        fields = stat_line.rpartition(")")[2].split()
        return fields[19]
    except (OSError, ValueError, IndexError, AttributeError):
        return None


class RemoteLock:
    """Cooperative distributed lease lock stored on Seafile.

    Prevents race conditions if multiple machines attempt to push to the
    same repository concurrently. Includes automatic lease expiration so
    stale locks from crashed processes do not permanently block pushes.
    Uses the ticket-based distributed protocol (.git-lock.d/<nonce>.json)
    with server-side timestamp ordering and fast stale-lock reclamation for
    dead local processes.

    A win is confirmed by a second read of the queue one settlement window
    later (one second; not a user setting), so a peer that is still
    uploading during the first read cannot win a lock this client also
    claims.

    This protocol coordinates exclusively through the ticket queue.  The
    v0.1–v0.3 single-file mirror (.git-lock.json) is gone, and a helper that
    old cannot see these tickets at all: do not mix versions on one repository.
    """

    def __init__(
        self,
        client: SeafileClient,
        repo_id: str,
        repo_path: str,
        timeout: int | None = None,
        lease: int | None = None,
        config: RemoteConfig | None = None,
        settle: float | None = None,
    ):
        self.client = client
        self.repo_id = repo_id
        self.repo_path = repo_path.rstrip("/")
        self.lock_dir = f"{self.repo_path}/.git-lock.d"
        if config is not None:
            if timeout is None:
                timeout = config.lock_timeout
            if lease is None:
                lease = config.lock_lease
            if settle is None:
                settle = config.lock_settle
        if timeout is None:
            timeout = get_git_config_int("seafile.locktimeout", 60)
        if lease is None:
            lease = get_git_config_int("seafile.locklease", 60)
        if settle is None:
            settle = default_lock_settle()
        self.timeout = timeout
        self._said_no_clock = False
        if lease > MAX_LEASE_SECONDS:
            sys.stderr.write(
                f"Warning: seafile.locklease={lease} is above the {MAX_LEASE_SECONDS} second limit, "
                f"so it is lowered to {MAX_LEASE_SECONDS}.\n"
            )
            lease = MAX_LEASE_SECONDS
        self.lease = lease
        #: Settlement window in seconds; 0 disables the confirming re-scan.
        self.settle = max(0.0, float(settle))
        self.acquired = False
        self._identity: tuple[str, str] | None = None
        self._nonce: str | None = None
        #: Conflict copies of this client's own ticket that a scan has seen (ROADMAP Z47); the
        #: release deletes them with the ticket.
        self._own_copies: set[str] = set()
        #: ``name -> (file id, body)`` of tickets already read.  The id a listing gives is a hash
        #: of the content, so an unchanged id needs no second download: without this every look at
        #: a queue of N cost 2N requests, and each waiter made every other one slower.
        self._ticket_bodies: dict[str, tuple[str, str]] = {}
        self._last_renewed: float = 0.0
        #: When this machine last *proved* the lease (an acquire or a renewal that
        #: wrote the ticket), on its own monotonic clock; see verify_ownership().
        self._last_proven: float = 0.0
        #: The wall clock at that moment: ``time.monotonic`` stops during a suspend on
        #: Linux and macOS, so a laptop that slept past the lease would still look fresh
        #: (AA11).  Either clock saying "lapsed" is enough; a wall clock set back only
        #: makes the age smaller, so it cannot hide a lapse the monotonic clock sees.
        self._last_proven_wall: float | None = None
        #: Why the last renew()/verify_ownership() held or failed; see
        #: ownership_state() and describe_ownership_failure().
        self._last_ownership_state: str = LEASE_UNKNOWN
        # FIFO key captured once at acquire time and preserved by renew():
        # renewal rewrites the ticket file, which bumps its mtime, so the queue
        # must not be ordered on mtime for tickets that carry this field.
        self._order_ts: float = 0.0
        #: True once acquire() has been granted the lock and published the
        #: ``holding`` marker on our ticket.  Every renewal preserves it: the
        #: renewal rewrites the ticket body, so a marker dropped there would
        #: disappear exactly when the fence needs it.
        self._holding: bool = False
        #: Cache for verify_ownership()'s queue scan, so a delete loop that
        #: fences once per ref does not list the queue once per ref.
        self._preemptor_cached: dict[str, Any] | None = None
        self._preemptor_checked_at: float | None = None

    def _owner_id(self) -> str:
        """A stable, non-secret identifier for the credentials in use."""
        tok = getattr(self.client, "token", None)
        if not tok:
            return "user"
        return hashlib.sha256(str(tok).encode("utf-8")).hexdigest()[:8]

    def _get_server_time(self) -> float:
        if isinstance(self.client, SeafileClient):
            return self.client.get_server_time()
        return time.time()

    def _ticket_payload(self, now: float, holding: bool) -> dict[str, Any]:
        """The body of our lock ticket.

        One builder for all three writers -- the upload that enters the queue,
        the rewrite that marks the winner, and every renewal.  They each used to
        carry their own copy of this dict, and that is exactly how a field can
        be added to the winning ticket and then silently dropped by the next
        renewal: the marker would be gone by the time the fence read it, and no
        single-shot test would notice, because the ticket still looks perfectly
        well-formed.
        """
        owner, machine = (
            self._identity if self._identity else (self._owner_id(), socket.gethostname())
        )
        payload = {
            "owner": owner,
            "machine": machine,
            "machine_id": _LOCAL_MACHINE_ID,
            "install_id": _local_install_id(),
            "nonce": self._nonce,
            "timestamp": now,
            "order_ts": self._order_ts,
            "lease": self.lease,
            "pid": os.getpid(),
            "holding": holding,
            "held_since": now if holding else 0.0,
        }
        start_time = _process_creation_time(os.getpid())
        if start_time is not None:
            payload["start_time"] = start_time
        return payload

    def _is_lock_active(self, info: dict[str, Any], now: float, quiet: bool = False) -> bool:
        """Check if lock payload is active. Returns False if expired or dead local PID.

        ``quiet`` suppresses the dead-PID reclaim notice.  That message belongs
        to *acquire*, which is about to take the lock over and should say so;
        verify_ownership() only asks whether a ticket still counts, and it asks
        once per destructive step, so announcing a reclaim there would print
        the same line over and over for a decision nobody is making.
        """
        lock_machine = info.get("machine", "")
        lock_machine_id = info.get("machine_id")
        lock_pid = info.get("pid")
        try:
            lock_pid_int = int(lock_pid) if lock_pid is not None else 0
        except (ValueError, TypeError):
            lock_pid_int = 0

        # Reclaim a lock whose owner is provably gone: same machine, and a PID
        # that is no longer alive or has been recycled by the OS. Both the hostname
        # *and* machine_id (when available) are checked, so a container, or a fleet
        # of machines sharing a default hostname, cannot make another host's live lock
        # look dead here.  A third check catches what those two cannot: two
        # containers on one bridge share the MAC *and* can be given the same
        # hostname, so a ticket naming a different install id is another PID
        # namespace whatever the "machine" fields say, and its lock waits out
        # its lease instead of being reaped on a dead PID that proves nothing.
        same_machine = (lock_machine == socket.gethostname())
        if same_machine and lock_machine_id is not None:
            same_machine = (str(lock_machine_id) == _LOCAL_MACHINE_ID)
        lock_install_id = info.get("install_id")
        if same_machine and lock_install_id and lock_install_id != _local_install_id():
            same_machine = False

        if same_machine and lock_pid_int > 0:
            lock_start_time = info.get("start_time")
            if not _is_pid_alive(lock_pid_int):
                if not quiet:
                    sys.stderr.write(
                        f"Reclaiming stale lock from dead local process (PID {lock_pid_int}).\n"
                    )
                    sys.stderr.flush()
                return False
            elif lock_start_time is not None:
                cur_start = _process_creation_time(lock_pid_int)
                if cur_start is not None and cur_start != str(lock_start_time):
                    if not quiet:
                        sys.stderr.write(
                            f"Reclaiming stale lock from dead local process with recycled PID {lock_pid_int}.\n"
                        )
                        sys.stderr.flush()
                    return False

        try:
            lock_time = float(info.get("timestamp", 0))
            lock_lease = min(float(info.get("lease", self.lease)), float(MAX_LEASE_SECONDS))
        except (ValueError, TypeError):
            lock_time = 0.0
            lock_lease = 0.0

        expires_at = lock_time + lock_lease
        if now < expires_at:
            return True
        # It looks expired.  Without the server's time that judgment rests on this machine's clock, and
        # a clock running ahead would remove a holder that is alive: another client's ticket stays
        # (class E).  A malformed one (zeroed above) is removed as before, and so is our own judged here.
        if (getattr(self.client, "server_time_measured", None) is False and info.get("nonce") != self._nonce
                and lock_time > 0 and lock_lease > 0):
            if not quiet and not self._said_no_clock:
                self._said_no_clock = True
                sys.stderr.write(
                    "Warning: the server sent no Date header, so a lock ticket that looks expired on this "
                    "machine's clock is left in place. If no push is running, "
                    "'git-remote-seafile unlock --force <url>' removes it."
                    "\n"
                )
                sys.stderr.flush()
            return True
        return False

    def _body_is_active(self, body: str, now: float) -> bool:
        try:
            return self._is_lock_active(json.loads(body), now, quiet=True)
        except Exception:
            return False

    def _scan_tickets(
        self, now: float, reap: bool = True, *, strict: bool = False
    ) -> list[dict[str, Any]]:
        """With *strict*, an unreadable ticket is an error, not an absent holder."""

        active_tickets: list[dict[str, Any]] = []
        entries = self.client.list_dir(self.repo_id, self.lock_dir)
        if not isinstance(entries, list):
            entries = []

        for entry in entries:
            if not isinstance(entry, dict):
                continue
            name = entry.get("name", "")
            if not name.endswith(".json"):
                continue
            if self._nonce and name.startswith(f"{self._nonce}{CONFLICT_MARKER}"):
                self._own_copies.add(name)
            ticket_path = f"{self.lock_dir}/{name}"
            file_id = entry.get("id")
            known = self._ticket_bodies.get(name)
            raw: str | None
            # A body that would get its ticket reaped is read again: a listing served old
            # must not delete a holder that has renewed since.
            if file_id and known and known[0] == file_id and self._body_is_active(known[1], now):
                raw = known[1]
            else:
                raw = self.client.get_file_text(self.repo_id, ticket_path)
                if isinstance(raw, str) and raw and isinstance(file_id, str):
                    self._ticket_bodies[name] = (file_id, raw)
            if not raw:
                # The listing just named it.  A ticket released in between reads as
                # absent and is gone from a second listing; one the file host would
                # not serve (a 404 for one file, an empty body) is still listed, and
                # reading that as "no holder" is the same failure as a truncated body
                # below (review 4f1cdd4, opus-5.5 C1).
                if strict and (raw == "" or any(
                    isinstance(e, dict) and e.get("name") == name
                    for e in self.client.list_dir(self.repo_id, self.lock_dir)
                )):
                    raise RuntimeError(
                        f"the lock ticket {ticket_path} is listed but could not be read, so "
                        "the queue cannot be trusted. This blocks every push to this repository. "
                        "If no push is running, run 'git-remote-seafile unlock --force <url>': it "
                        "watches the queue for up to 600 s and deletes nothing if the ticket changes"
                    )
                continue
            try:
                t_info = json.loads(raw)
            except Exception:
                t_info = None
            if not isinstance(t_info, dict):
                # A ticket that exists and is non-empty but unreadable is a
                # read failure, not an absent holder: a 2xx that carried a
                # truncated body would otherwise read a *live* holder out of
                # the queue, and a second client would acquire mid-push.
                # Verification paths fail closed on it (strict, below);
                # acquisition stays lenient, because a planted unreadable
                # file must not block the lock for ever -- the holder
                # discovers the damage itself at its next renewal, which
                # refuses on exactly this condition.
                if strict:
                    raise RuntimeError(
                        f"the lock ticket {ticket_path} exists but is unreadable, so the "
                        "queue cannot be trusted; the holder's next renewal will fail "
                        "on it. This blocks every push to this repository. If no push is running, "
                        "run 'git-remote-seafile unlock --force <url>': it watches the queue for up "
                        "to 600 s and deletes nothing if the ticket changes"
                    )
                continue

            t_nonce = t_info.get("nonce") or name[:-5]
            t_info["nonce"] = t_nonce

            if reap and t_nonce != self._nonce:
                if not self._is_lock_active(t_info, now):
                    # Stale or dead local PID; clean up ticket file
                    try:
                        self.client.delete_entry(self.repo_id, ticket_path)
                    except Exception:
                        pass
                    continue

            t_info["_mtime"] = _f(entry.get("mtime"))
            t_info["_path"] = ticket_path
            active_tickets.append(t_info)

        # FIFO ordering: each ticket's own acquisition time (``order_ts``).
        # renew() rewrites the ticket file, so an mtime-ordered queue would move
        # a healthy holder to the back of the queue on every refresh.  A ticket
        # with no ``order_ts`` (written by a client older than v0.6.3, which the
        # docs say must not be mixed with this one) falls back, *for that
        # ticket*, to its own timestamp and then its mtime -- there is no
        # queue-wide mode switch to reason about.
        #
        # The nonce is the final tie-break, and for our own ticket it is a
        # random uuid4.  That is safe -- the key is total, and once both
        # tickets are visible (the settlement window's job) every contender
        # sorts the same set the same way and so agrees on the winner -- but it
        # is not fair, and on Windows through Python 3.12 it is reached far
        # more often than the clock's 15.625 ms granularity suggests: two
        # acquisitions inside one tick tie on order_ts *and* on the integer
        # mtime, leaving the nonce to decide.  Fairness below the clock's
        # resolution is not on offer, so the tie-break stays; what must not
        # change is the determinism, because that is what stops a tie from
        # producing two winners.
        for t in active_tickets:
            mtime = _f(t.get("_mtime"))
            stamp = _f(t.get("order_ts")) or _f(t.get("timestamp")) or mtime
            t["_order_key"] = (stamp, mtime, t["nonce"])

        return active_tickets

    def _candidates(
        self,
        tickets: list[dict[str, Any]],
        lock_payload: dict[str, Any],
        nonce: str,
        now: float,
    ) -> list[dict[str, Any]]:
        """The queue with our own ticket merged in, ordered earliest-first.

        Our ticket is merged rather than trusted to the scan: the upload has
        already succeeded, so we *know* it exists, and a scan that does not
        show it (a listing that has not caught up, a mock that returns
        nothing) must not be read as "we are not in the queue" -- that would
        send the caller round the retry loop for a ticket that is already
        there.
        """
        if not any(t.get("nonce") == nonce for t in tickets):
            my_ticket = dict(lock_payload)
            my_ticket["_mtime"] = 0.0
            my_ticket["_order_key"] = (self._order_ts, 0.0, nonce)
            my_ticket["_path"] = f"{self.lock_dir}/{nonce}.json"
            tickets.append(my_ticket)
        tickets.sort(key=_queue_key)
        return tickets

    def acquire(self) -> None:
        start_time = time.monotonic()
        hostname = socket.gethostname()
        owner = self._owner_id()
        nonce = uuid.uuid4().hex
        self._identity = (owner, hostname)
        self._nonce = nonce
        self._order_ts = self._get_server_time()

        # The wait is bounded by `timeout` *since the queue last moved*, not
        # since this call began.  Measured against a real server, six clients
        # pushing at once each wait for the ones ahead of them: the sixth waited
        # 13.4 s of a 15 s budget, and a seventh would have been told "locked"
        # while the queue was draining normally.  A holder changing, or this
        # ticket moving up, is progress and restarts the clock; a queue that is
        # stuck behind one holder still times out after `timeout`.  An absolute
        # cap keeps a pathological queue from holding a push forever.
        anchor = start_time
        last_winner: str | None = None
        last_stamp: Any = None
        last_said = 0.0
        last_position: int | None = None
        hard_cap = max(self.timeout * 10, 120.0) if self.timeout > 0 else 0.0
        last_upload: float | None = None
        upload_seconds = 0.0
        refresh = min(_TICKET_REFRESH_SECONDS, max(1.0, self.lease / 3.0))

        def timed_out() -> bool:
            mono = time.monotonic()
            if mono - anchor >= self.timeout:
                return True
            return bool(hard_cap) and mono - start_time >= hard_cap

        try:
            while True:
                now = self._get_server_time()

                # 1. Upload ticket.  We are not a holder yet: the marker is
                # published only once the queue agrees we won (below), so that
                # "holding" always means "granted" and never "asked".
                self._holding = False
                lock_payload = self._ticket_payload(now, holding=False)
                # Uploaded once, and again only to keep the lease from lapsing
                # while queued.  Every upload is a commit in the library's
                # history, so re-sending an unchanged ticket on every poll made a
                # waiting client the loudest thing in the queue.
                if last_upload is None or time.monotonic() - last_upload >= refresh:
                    payload_bytes = json.dumps(lock_payload).encode("utf-8")
                    upload_began = time.monotonic()
                    try:
                        self.client.upload_file(
                            self.repo_id,
                            self.lock_dir,
                            f"{nonce}.json",
                            payload_bytes,
                            replace=True,
                        )
                    except Exception as ex:
                        if isinstance(ex, RepositoryLockedError):
                            raise
                        if timed_out():
                            raise RepositoryLockedError(f"Failed to acquire lock: {ex}") from ex
                        time.sleep(2)
                        continue
                    last_upload = time.monotonic()
                    upload_seconds = last_upload - upload_began

                # 3. Check candidate tickets in .git-lock.d
                try:
                    tickets = self._scan_tickets(now)
                except Exception as ex:
                    if isinstance(ex, RepositoryLockedError):
                        raise
                    if timed_out():
                        raise RepositoryLockedError(f"Failed to scan lock tickets: {ex}") from ex
                    sys.stderr.write(f"Transient error scanning lock tickets ({ex}); retrying...\n")
                    sys.stderr.flush()
                    time.sleep(2)
                    continue

                queue = self._candidates(tickets, lock_payload, nonce, now)
                winner = queue[0]

                if winner.get("nonce") == nonce and self.settle > 0:
                    # D21 settlement window.  A single scan cannot be trusted:
                    # a peer that starts before us can still be uploading when
                    # we read the queue, so we can see only ourselves and win,
                    # while the peer commits a moment later with an *earlier*
                    # order_ts, reads the queue (now showing both), wins too,
                    # and we both push.  order_ts is captured before the upload
                    # precisely so that the queue order is stable once both
                    # tickets are visible -- so wait one round-trip's worth of
                    # time for any in-flight peer to land, then read it again
                    # and let the same comparison decide for both of us.
                    time.sleep(max(self.settle, min(upload_seconds, _SETTLE_CAP_SECONDS)))
                    try:
                        settled = self._scan_tickets(self._get_server_time())
                    except Exception as ex:
                        if timed_out():
                            raise RepositoryLockedError(
                                f"Failed to confirm lock ownership: {ex}"
                            ) from ex
                        sys.stderr.write(
                            f"Transient error confirming lock ownership ({ex}); retrying...\n"
                        )
                        sys.stderr.flush()
                        continue
                    queue = self._candidates(settled, lock_payload, nonce, now)
                    winner = queue[0]

                if winner.get("nonce") == nonce:
                    # Publish the holding marker before claiming anything.  This
                    # is the fix for the ordering race: from here on the queue
                    # sorts us ahead of every newcomer, because "was granted"
                    # now outranks "estimated an earlier server time".  A
                    # rewrite that fails leaves us unmarked, which is exactly
                    # the pre-fix behaviour and no worse, so retry rather than
                    # push with a marker no other client can see.
                    try:
                        self.client.upload_file(
                            self.repo_id,
                            self.lock_dir,
                            f"{nonce}.json",
                            json.dumps(self._ticket_payload(now, holding=True)).encode("utf-8"),
                            replace=True,
                        )
                    except Exception as ex:
                        if isinstance(ex, RepositoryLockedError):
                            raise
                        if timed_out():
                            raise RepositoryLockedError(
                                f"Failed to publish lock ownership marker: {ex}"
                            ) from ex
                        sys.stderr.write(
                            f"Transient error publishing lock ownership marker ({ex}); retrying...\n"
                        )
                        sys.stderr.flush()
                        time.sleep(2)
                        continue
                    self._holding = True
                    self._preemptor_cached = None
                    self._preemptor_checked_at = None
                    self.acquired = True
                    self._last_renewed = time.monotonic()
                    self._mark_proven()
                    return
                else:
                    # Another ticket won
                    winner_owner = winner.get("owner", "another user")
                    winner_mach = winner.get("machine", "another machine")
                    try:
                        w_time = float(winner.get("timestamp", 0))
                        w_lease = min(float(winner.get("lease", self.lease)), float(MAX_LEASE_SECONDS))
                    except (ValueError, TypeError):
                        # Cannot fire while acquire() only scans with reap=True,
                        # and that is worth stating rather than leaving a reader
                        # to wonder: _is_lock_active parses these same two
                        # fields with the same call, and its single `except`
                        # zeroes *both* on any failure -- so a ticket with a
                        # malformed field is already reaped and never becomes a
                        # winner.  Verified: a ticket with a future timestamp
                        # and a garbage lease is reaped, not treated as active.
                        #
                        # Kept because the premise is real one call away:
                        # _scan_tickets(reap=False) -- the lock_status path --
                        # appends tickets *without* the active check, so a
                        # malformed one does come back that way.  This is the
                        # only thing between such a ticket and a ValueError
                        # escaping acquire() if the scan is ever reused here.
                        w_time = 0.0
                        w_lease = 0.0
                    winner_exp = w_time + w_lease
                    position = next(
                        (i for i, t in enumerate(queue) if t.get("nonce") == nonce), len(queue)
                    )
                    winner_nonce = winner.get("nonce")
                    changed = last_winner is not None and winner_nonce != last_winner
                    # A holder that renews its ticket is at work: a large push on a slow link is
                    # progress too, not a stuck queue.  A dead one stops renewing and expires.
                    renewed = winner_nonce == last_winner and winner.get("timestamp") != last_stamp
                    if changed or renewed or (last_position is not None and position < last_position):
                        anchor = time.monotonic()
                    new_holder = winner_nonce != last_winner
                    last_winner, last_position, last_stamp = winner_nonce, position, winner.get("timestamp")
                    if timed_out():
                        held_for = f"Lock expires in {max(0, int(winner_exp - now))}s."
                        if winner_exp <= now and getattr(self.client, "server_time_measured", None) is False:
                            held_for = (
                                "The ticket looks expired, but the server sends no Date header, so it is not "
                                "removed. If no push is running, run 'git-remote-seafile unlock --force <url>'."
                            )
                        raise RepositoryLockedError(
                            f"Repository is locked by '{winner_owner}' on '{winner_mach}'. {held_for}"
                        )
                    if new_holder or time.monotonic() - last_said >= 15.0:
                        last_said = time.monotonic()
                        sys.stderr.write(f"Repository locked by ticket from {winner_mach}; waiting for lock...\n")
                        sys.stderr.flush()
                    time.sleep(2)
                    continue
        finally:
            if not self.acquired:
                self._delete_own_tickets()

    def renew_state(self) -> str:
        """Re-verify and refresh the lease, returning why it held or failed.

        Returns LEASE_HELD, LEASE_LOST or LEASE_UNKNOWN.  The ticket is read
        back before it is rewritten.  The nonce names the ticket file and only
        this process ever writes it, so a ticket that is gone or carries a
        foreign nonce means this lease lapsed and was reaped -- most plausibly by
        another client that now holds the lock.  Re-uploading anyway would
        resurrect the ticket and claim ownership we no longer have, so this
        fails closed.  A read or write *failure* is reported as UNKNOWN, not
        LOST: we cannot prove either way, and the two send the user to different
        places.
        """
        if not self.acquired or not self._nonce:
            state = LEASE_LOST
        else:
            state = self._refresh_lease()
        self._last_ownership_state = state
        return state

    def _own_ticket_is_listed(self) -> bool:
        try:
            return is_listed_file(self.client, self.repo_id, f"{self.lock_dir}/{self._nonce}.json")
        except Exception:
            return False

    def _refresh_lease(self) -> str:
        try:
            current = self.client.get_file_text(self.repo_id, f"{self.lock_dir}/{self._nonce}.json")
            if not current and self._own_ticket_is_listed():
                # Listed but unreadable is UNKNOWN, never "gone": the folder still shows the ticket,
                # so a 404 or an empty body from the file host proves nothing about the lease, and
                # calling it LOST failed a push over the very hiccup Z2 fixed everywhere else
                # (review 8eb416b, deepseek G2.1).  ``_lapsed_if_unknown`` then judges it by this
                # machine's clock.  A 404 that nothing contradicts (the listing fails too, or does
                # not show the ticket) stays LOST: a reaped ticket, Z5.
                sys.stderr.write(
                    "Warning: the lock ticket is listed but could not be read; ownership unproven.\n"
                )
                sys.stderr.flush()
                return LEASE_UNKNOWN
        except Exception as ex:
            sys.stderr.write(f"Warning: could not re-read lock ticket ({ex}); ownership unproven.\n")
            sys.stderr.flush()
            return LEASE_UNKNOWN

        if not current:
            sys.stderr.write(
                "Warning: Lock ticket is gone; this lease lapsed and another client may hold the lock. "
                "Not renewing.\n"
            )
            sys.stderr.flush()
            return LEASE_LOST

        try:
            current_nonce = json.loads(current).get("nonce")
        except Exception:
            sys.stderr.write(
                "Warning: Lock ticket is unreadable; refusing to renew rather than guess at ownership.\n"
            )
            sys.stderr.flush()
            return LEASE_UNKNOWN

        if current_nonce != self._nonce:
            sys.stderr.write("Warning: Lock ticket was taken over; not renewing.\n")
            sys.stderr.flush()
            return LEASE_LOST

        now = self._get_server_time()
        # An expired ticket nobody reaped is not a lease.  Rewriting it with a
        # fresh timestamp and the grant marker would put the stalled holder back
        # ahead of a peer that lawfully took over (its order_ts is older), and
        # the peer would be fenced out while the zombie carried on.  A holder
        # that merely ran long with nobody waiting still renews: only a *live*
        # foreign ticket makes the expiry decisive.
        try:
            own = json.loads(current)
            expired = not self._is_lock_active(own, now, quiet=True)
        except Exception:
            expired = False
        if expired:
            try:
                others = [
                    t for t in self._scan_tickets(now, reap=False, strict=True)
                    if t.get("nonce") != self._nonce and self._is_lock_active(t, now, quiet=True)
                ]
            except Exception as ex:
                sys.stderr.write(
                    f"Warning: lease expired and the queue could not be read ({ex}); ownership unproven.\n"
                )
                sys.stderr.flush()
                return LEASE_UNKNOWN
            if others:
                sys.stderr.write(
                    "Warning: this lease expired and another client is queued behind it; "
                    "not renewing.\n"
                )
                sys.stderr.flush()
                return LEASE_LOST
        # Built by the one builder, with `holding` carried through.  A renewal
        # that rewrote this ticket without the marker would quietly un-grant the
        # lock while we still hold it, and the next newcomer's scan would be
        # free to take it.
        payload_bytes = json.dumps(self._ticket_payload(now, holding=self._holding)).encode("utf-8")
        try:
            self.client.upload_file(
                self.repo_id,
                self.lock_dir,
                f"{self._nonce}.json",
                payload_bytes,
                replace=True,
            )
            self._last_renewed = time.monotonic()
            self._mark_proven()
            return LEASE_HELD
        except Exception as ex:
            sys.stderr.write(f"Warning: Failed to renew lock lease: {ex}\n")
            sys.stderr.flush()
            return LEASE_UNKNOWN

    def renew(self) -> bool:
        """True iff the lease is still held.  See renew_state() for the reason."""
        return self.renew_state() == LEASE_HELD

    def ownership_state(self) -> str:
        """The outcome of the most recent renew()/verify_ownership().

        One of LEASE_HELD / LEASE_LOST / LEASE_UNKNOWN; LEASE_UNKNOWN before any
        check has run.
        """
        return self._last_ownership_state

    def maybe_renew(self, interval: float = 20.0) -> bool:
        """Renew the held lock lease if at least `interval` seconds have elapsed."""
        if not self.acquired or not self._nonce:
            return False
        # Never slower than a third of the lease: a lease shorter than the
        # caller's 20 s would otherwise lapse between renewals.
        interval = min(interval, max(1.0, self.lease / 3.0))
        now_mono = time.monotonic()
        if now_mono - self._last_renewed >= interval:
            # The attempt is what is paced, not the success.  Recording only a
            # success meant that after a failed or LOST renewal *every* upload
            # block (one per 16 KiB) re-checked the ticket and printed a
            # warning -- hundreds of requests and lines for one transfer.
            self._last_renewed = now_mono
            return self.renew()
        return False

    def _queue_preemptor(self) -> dict[str, Any] | None:
        """The ticket that has been granted the lock ahead of ours, if any.

        Read-only: the queue is listed, but nothing here is reaped or rewritten.
        A *verification* step that deleted a ticket would be doing acquisition's
        job, and reaping from inside a push is how a fence turns into a second
        way to lose a lock.

        Only tickets that are still active count, so a holder that crashed
        cannot fence anyone out: the next acquire() would reap that same ticket,
        and a dead lease must not read as a live preemption.

        The answer is cached for ``_FENCE_REUSE_SECONDS``; see that constant for
        why the window costs the fence nothing that matters.
        """
        now_mono = time.monotonic()
        if (
            self._preemptor_checked_at is not None
            and now_mono - self._preemptor_checked_at < _FENCE_REUSE_SECONDS
        ):
            return self._preemptor_cached

        now = self._get_server_time()
        tickets = self._scan_tickets(now, reap=False, strict=True)
        active = [t for t in tickets if self._is_lock_active(t, now, quiet=True)]
        mine = next((t for t in active if t.get("nonce") == self._nonce), None)
        if mine is None:
            # Our ticket is gone, or its lease has run out.  Neither is an
            # ordering failure and neither is something this scan can name: the
            # lease read in renew() is the authority on both, and it reports
            # LEASE_LOST for the first and re-takes the ticket for the second.
            result = None
        else:
            first = min(active, key=_queue_key)
            result = None if first.get("nonce") == self._nonce else first

        self._preemptor_cached = result
        self._preemptor_checked_at = now_mono
        return result

    def verify_ownership(self, *, fresh: bool = False) -> bool:
        """Verify that this process still actively holds the lock on the remote.

        ``fresh=True`` ignores the cached queue scan: the fence after a ref write or delete is the
        one that decides "ok", so it reads the queue itself (one listing per ref, which the push
        already pays for the write; review dfd2269, gemini-4-hydrogen-2-B1).

        Two questions, and the second is the one a ticket read cannot answer.
        Reading our own ticket back proves the *lease* is ours -- it is gone or
        carries a foreign nonce once another client reaps it, so a lapsed lease
        cannot be resurrected here.  It says nothing about whether some other
        client has since been *granted* the lock: our ticket would still read
        back as ours, intact and unexpired, while the queue had already given
        the lock away.  So the queue is scanned too, and a ticket that sorts
        ahead of ours fails this with LEASE_PREEMPTED.

        Callers must fence destructive steps (gc pack deletion, push ref writes)
        on this result; when it is False they should read ownership_state() to
        tell the three cases apart -- a takeover, a preemption, or an unreadable
        ticket -- and report the right one.
        """
        if not self.acquired or not self._nonce:
            self._last_ownership_state = LEASE_LOST
            return False

        if fresh:
            self._preemptor_checked_at = None
        try:
            preemptor = self._queue_preemptor()
        except Exception as ex:
            # Fail closed.  A queue we could not read proves nothing about who
            # holds the lock -- but our own ticket still can: a reaped one reads as
            # LOST.  Reporting UNKNOWN without asking let a takeover after a
            # suspend pass as "unproven", which a push after a read-back write
            # reports as ok (review 06cc623, opus G2.1).
            sys.stderr.write(
                f"Warning: could not re-read the lock queue ({ex}); ownership unproven.\n"
            )
            sys.stderr.flush()
            state = self.renew_state()
            if state == LEASE_HELD:
                state = LEASE_UNKNOWN   # the lease is ours; the queue order is not proven
            self._last_ownership_state = self._lapsed_if_unknown(state)
            return False

        if preemptor is not None:
            self._last_ownership_state = LEASE_PREEMPTED
            sys.stderr.write(
                f"Warning: lock preempted by '{preemptor.get('owner', 'another user')}' on "
                f"'{preemptor.get('machine', 'another machine')}'; not continuing.\n"
            )
            sys.stderr.flush()
            return False

        held = self.renew()
        self._last_ownership_state = self._lapsed_if_unknown(self._last_ownership_state)
        return held

    def _mark_proven(self) -> None:
        self._last_proven = self._last_renewed
        self._last_proven_wall = time.time()

    def _lapsed_if_unknown(self, state: str) -> str:
        """UNKNOWN becomes LOST once this machine's own clock says the lease ran out.

        The network could not prove the lease either way, but the monotonic time
        since it was last proven can: a lease older than its length may have been
        reaped and taken over, and "unproven" then hides exactly the takeover the
        fence exists for (review 06cc623, gemini A5).  Within the lease, a
        transport failure stays UNKNOWN, as DESIGN §4.1 settles.
        """
        age = time.monotonic() - self._last_proven
        if self._last_proven_wall is not None:
            age = max(age, time.time() - self._last_proven_wall)
        if state == LEASE_UNKNOWN and age >= self.lease:
            sys.stderr.write(
                "Warning: the lease ran out by this machine's clock while ownership could not "
                "be read; another client may have taken the lock.\n"
            )
            sys.stderr.flush()
            return LEASE_LOST
        return state

    def release(self) -> None:
        """Release the lock by deleting this client's own ticket.

        Only the ticket named by our nonce is ever deleted, so if the lease
        lapsed and another client reaped it, this is a no-op and their lock
        state is untouched.

        Unlike ``unlock()`` this stays best-effort: it runs at the end of a
        push that has already succeeded, so a ticket that could not be deleted
        is a warning, not an error.  Raising here would turn a completed push
        into a reported failure, which trades a real result for a tidier queue.
        """
        if not self.acquired:
            return
        self.acquired = False
        # Drop the grant with the ticket, and the cached scan with it: both
        # describe a lock we no longer hold, and a later acquire() on this
        # instance must not read a stale "no preemptor" answer.
        self._holding = False
        self._preemptor_cached = None
        self._preemptor_checked_at = None
        self._delete_own_tickets()

    def _delete_own_tickets(self) -> None:
        """Delete this client's ticket and the conflict copies of it a scan has seen (Z47).

        Simultaneous writers of one ticket leave ``<nonce> (SFConflict ...).json`` beside it
        (measured on a real server).  Only the owner may delete them: another client cannot tell
        a copy of a released holder's ticket from a live holder whose original was reaped, and
        guessing wrong lets a second holder in.  A copy made after the last scan is not known
        here and ends with its lease, as it did before (a push that saw no copy lists nothing
        extra, so the common case costs no request).  Best effort, like release(): what could not be deleted is warned about.
        """
        if not self._nonce:
            return
        if self._own_copies:
            # Copies were seen, so more were probably made since (every refresh of the ticket
            # collides the same way): one listing catches them.  A push that saw none pays nothing.
            try:
                entries = self.client.list_dir(self.repo_id, self.lock_dir)
                prefix = f"{self._nonce}{CONFLICT_MARKER}"
                self._own_copies.update(
                    str(e.get("name")) for e in entries
                    if isinstance(e, dict) and str(e.get("name", "")).startswith(prefix)
                    and str(e.get("name", "")).endswith(".json")
                )
            except Exception:
                pass
        left: list[str] = []
        why = "the server refused"
        for name in [f"{self._nonce}.json", *sorted(self._own_copies)]:
            try:
                if not self.client.delete_entry(self.repo_id, f"{self.lock_dir}/{name}"):
                    left.append(name)
            except Exception as ex:
                left.append(name)
                why = " ".join(str(ex).split()) or type(ex).__name__
        self._own_copies.clear()
        if left:
            self._warn_tickets_left(left, why)

    def _warn_tickets_left(self, names: list[str], why: str) -> None:
        """Say that other pushes will have to wait for a ticket this run could not delete."""
        try:
            listed = {str(e.get("name")) for e in self.client.list_dir(self.repo_id, self.lock_dir)
                      if isinstance(e, dict)}
        except Exception:
            listed = set(names)  # cannot tell, so say it
        still = [n for n in names if n in listed]
        if not still:
            return  # already gone: another client reaped it, and a delete of nothing was refused
        sys.stderr.write(
            f"Warning: could not remove this run's lock file {self.lock_dir}/{still[0]} ({why}). "
            f"Other pushes may wait up to {self.lease} s for it to expire; if none is running, "
            "'git-remote-seafile unlock --force <url>' removes it now.\n"
        )
        sys.stderr.flush()

    def get_status(self) -> dict[str, Any]:
        """Inspect current repository lock status.

        Read-only: tickets are neither reaped nor rewritten.  The winner is
        the earliest ticket whose lease is *still active*; if every ticket has
        expired (or its local PID is dead) the earliest one is still reported,
        but flagged ``stale`` -- a plain push would reap it and take the lock,
        and ``lock-status`` should say so rather than present a dead lock as a
        live one that happens to expire in 0 seconds.

        A ticket that has been *granted* the lock (``holding``) outranks every
        ticket that has merely asked for it, so the reported winner is the
        client that actually holds it rather than whichever contender happens to
        carry the earliest server-time estimate.  ``holding`` is reported too,
        because "locked, but by a ticket that was never granted" is the shape of
        a queue that needs ``--force``.

        A listing failure is reported as ``{"locked": None}`` rather than
        ``{"locked": False}``: the two send an operator to different places,
        and a transient server error silently reading as "UNLOCKED" is exactly
        the false confidence ``unlock --force`` feeds on.  Callers must treat
        ``None`` as "could not tell" (the CLI exits non-zero on it).
        """
        now = self._get_server_time()
        try:
            tickets = self._scan_tickets(now, reap=False, strict=True)
        except Exception as ex:
            return {"locked": None, "error": str(ex)}
        if tickets:
            tickets.sort(key=_queue_key)
            active = [t for t in tickets if self._is_lock_active(t, now, quiet=True)]
            stale = not active
            winner = active[0] if active else tickets[0]
            try:
                w_time = float(winner.get("timestamp", 0))
                w_lease = min(float(winner.get("lease", self.lease)), float(MAX_LEASE_SECONDS))
            except (ValueError, TypeError):
                w_time = 0.0
                w_lease = 0.0
            exp = w_time + w_lease
            return {
                "locked": True,
                "protocol": "ticket",
                "owner": winner.get("owner", "unknown"),
                "machine": winner.get("machine", "unknown"),
                "machine_id": winner.get("machine_id"),
                "install_id": winner.get("install_id"),
                "pid": winner.get("pid"),
                "nonce": winner.get("nonce"),
                # The file the ticket was read from: a conflict copy carries the original's nonce
                # but has another name, and deleting by nonce missed it (review dfd2269, fable-B9).
                "ticket_name": str(winner.get("_path") or "").rsplit("/", 1)[-1] or None,
                "expires_in": max(0, int(exp - now)),
                "expires_at": exp,
                "stale": stale,
                "holding": bool(winner.get("holding")),
            }
        return {"locked": False}

    def unlock(self, force: bool = False) -> bool:
        """Break or release the lock on the repository.

        Returns True when a lock actually existed and was cleared, False when
        there was nothing to release -- so the CLI can say "nothing to
        release" instead of reporting success for a no-op.

        A release that was *attempted and failed* is neither of those, and
        raises ``RepositoryLockedError``.  ``delete_entry`` answers a refused
        delete with ``False`` rather than an exception, so checking only for
        exceptions is not enough; both are checked.  The failure this guards
        against is an operator being told "Forcibly unlocked" over a queue
        that is still there, whose next move is to push.

        What is deleted depends on ``force``.  Without it, the caller has
        proven ownership of the winning ticket, and only that ticket is
        deleted: the rest of the queue belongs to other clients -- a waiter
        whose next scan would otherwise conclude its lease lapsed -- and the
        nonce discipline this module keeps everywhere else ("only our own
        ticket is ever deleted") is preserved.  ``--force`` is the emergency
        break-the-glass path: it clears the whole queue, which is what
        recovering from an abandoned one requires -- after watching it (see
        ``_watch_queue``), so that a ticket somebody is still renewing stops
        the sweep instead of relying on the operator having checked.
        """
        if force:
            # No status check first: it is strict, so one unreadable ticket made ``--force``
            # fail with advice to use ``--force``.  The watch below is the check.
            names = self._watch_queue()
            if not names:
                return False
            self._delete_tickets(names)
            self.acquired = False
            return True

        status = self.get_status()
        if status.get("locked") is None:
            # "Could not tell" must not read as "nothing to release": the
            # caller (the CLI) reports the error and exits non-zero.
            raise RepositoryLockedError(
                f"Could not inspect the lock queue ({status.get('error', 'unknown error')}); "
                "refusing to unlock on an unverifiable state. Retry, or use "
                "--force to clear the queue without a status check."
            )
        if not status.get("locked"):
            return False

        owner = self._owner_id()
        hostname = socket.gethostname()
        if status.get("owner") != owner or status.get("machine") != hostname:
            raise RepositoryLockedError(
                f"Repository is locked by '{status.get('owner')}' on '{status.get('machine')}'. "
                "Use --force to break the lock."
            )
        # "Release a stale lock" is the promise; acquire() reclaims a
        # ticket whose local process is gone, and so must this.  A live
        # holder on this machine (a scheduled push mid-flight) loses its
        # ticket to a plain unlock otherwise, and fails at its next fence.
        try:
            holder_pid = int(status.get("pid") or 0)
        except (TypeError, ValueError):
            holder_pid = 0
        holder_mid = status.get("machine_id")
        same_machine = holder_mid is None or str(holder_mid) == _LOCAL_MACHINE_ID
        holder_install = status.get("install_id")
        if holder_install and holder_install != _local_install_id():
            # A ticket naming an install id other than ours was written
            # from another PID namespace even if hostname and MAC match
            # (the shared-bridge container case): liveness here proves
            # nothing, so a plain unlock refuses rather than delete a
            # live lock it cannot judge.  --force is the deliberate
            # override, exactly as for a lock on another machine.
            raise RepositoryLockedError(
                "The lock was taken by a different install of git-remote-seafile "
                "on a machine that reports this hostname, so it cannot be "
                "verified stale from here. Use --force to break the lock."
            )
        if (
            not status.get("stale")
            and same_machine
            and holder_pid > 0
            and holder_pid != os.getpid()
            and _is_pid_alive(holder_pid)
        ):
            raise RepositoryLockedError(
                f"The lock is held by a live process (PID {holder_pid}) on this machine, "
                "so it is not stale. Wait for it, stop it, or use --force to break the lock."
            )
        # Owner proven: delete only the winning ticket, not the queue.
        winner_nonce = status.get("nonce")
        if not winner_nonce:
            # The queue reports a holder but names no ticket to delete.
            # Saying "unlocked" here would be a claim with nothing behind
            # it, which is the whole point of this method's contract.
            raise RepositoryLockedError(
                "The lock queue reports a holder but names no ticket, so there is "
                "nothing to delete. Use --force to clear the queue."
            )
        self._delete_tickets([status.get("ticket_name") or f"{winner_nonce}.json"])
        self.acquired = False
        return True

    def _read_queue(self) -> dict[str, str]:
        """``name -> body`` for every ticket; raises when that cannot be read."""
        try:
            entries = self.client.list_dir(self.repo_id, self.lock_dir)
            if not isinstance(entries, list):
                raise RuntimeError("unexpected response")
            queue: dict[str, str] = {}
            for entry in entries:
                name = str(entry.get("name", "")) if isinstance(entry, dict) else ""
                if name.endswith(".json"):
                    body = self.client.get_file_text(self.repo_id, f"{self.lock_dir}/{name}")
                    if not body:
                        # Listed and unreadable: the listing entry stands for the content.  A holder
                        # that renews changes it; one that cannot read its own ticket stops by itself.
                        if not entry.get("id") or entry.get("mtime") is None:
                            raise RuntimeError(f"the lock ticket {name} is listed but could not be read")
                        body = f"unreadable {entry['id']} {entry['mtime']} {entry.get('size')}"
                    queue[name] = str(body)
        except Exception as ex:
            raise RepositoryLockedError(
                f"Could not list the lock queue to force-unlock ({ex}); nothing was deleted."
            ) from ex
        return queue

    def _watch_seconds(self, queue: dict[str, str]) -> float:
        """The longest lease among the tickets still in force; 0 when none is."""
        now = self._get_server_time()
        longest = 0.0
        for body in queue.values():
            try:
                info = json.loads(body)
                if self._is_lock_active(info, now, quiet=True):
                    longest = max(longest, float(info.get("lease", self.lease)))
            except Exception:
                longest = _FORCE_WATCH_CAP_SECONDS     # unreadable: its lease is unknown
        return min(longest, _FORCE_WATCH_CAP_SECONDS)

    def _watch_queue(self) -> list[str]:
        """The ticket names ``unlock --force`` may delete.

        A push renews its ticket as it works and a queued push re-sends its own, so a
        ticket that changes, or one that appears, within a full lease means somebody is
        there: nothing is deleted.  Tickets whose lease is over (or whose local process is
        gone) are not waited for: a plain push reaps them.  This narrows the risk and does
        not remove it: a push stalled for a whole lease renews nothing and looks abandoned.
        """
        first = self._read_queue()
        wait = self._watch_seconds(first)
        latest = first
        if wait > 0:
            sys.stderr.write(
                f"Watching the lock for {int(wait)}s before breaking it: nothing is deleted "
                "if a push renews its ticket or another one queues.\n"
            )
            sys.stderr.flush()
        waited = 0.0
        while waited < wait:
            step = min(_FORCE_WATCH_STEP_SECONDS, wait - waited)
            time.sleep(step)
            waited += step
            latest = self._read_queue()
            if any(first.get(name) != seen for name, seen in latest.items()):
                raise RepositoryLockedError(
                    "A lock ticket was renewed or a new one appeared, so a push is running or "
                    "waiting; nothing was deleted. Wait for it, or stop it and run this again."
                )
        return list(latest)

    def _delete_tickets(self, names: list[str]) -> None:
        """Delete lock tickets by name, raising if any of them survives.

        ``delete_entry`` reports a refused delete by returning ``False``
        instead of raising, so a bare ``try/except`` around it is not enough:
        the return value has to be checked too.  Every failure is collected
        rather than raised on the first one, because a *partial* sweep is the
        state an operator most needs described -- some tickets gone, others
        still holding the lock.
        """
        failed: list[tuple[str, str]] = []
        for name in names:
            try:
                deleted = self.client.delete_entry(self.repo_id, f"{self.lock_dir}/{name}")
            except Exception as ex:
                failed.append((name, str(ex)))
                continue
            if not deleted:
                failed.append((name, "the server refused the delete"))

        still_failed: list[str] = []
        for name, reason in failed:
            # A refused delete and a ticket another client already removed are
            # indistinguishable from ``delete_entry``'s answer -- both are
            # False.  Ask the queue instead of guessing: if the ticket is gone
            # the lock really is released, and reporting a failure there would
            # send the operator to ``--force`` on a repository that is already
            # free.
            if self._ticket_is_gone(name):
                continue
            still_failed.append(f"{name} ({reason})")

        if still_failed:
            raise RepositoryLockedError(
                f"Unlock removed {len(names) - len(still_failed)} of {len(names)} lock "
                f"ticket(s); {len(still_failed)} could not be deleted: "
                + "; ".join(still_failed)
            )

    def _ticket_is_gone(self, name: str) -> bool:
        """True when the ticket is no longer in the queue.

        An unreadable queue is *not* evidence that the ticket is gone, so a
        failure to read keeps the caller's failure: this method only ever
        turns a reported failure into a success, never the other way round.
        """
        # The listing decides, not a download: a ticket the file host will not serve
        # is still there, and reading it as gone made `unlock --force` say "not
        # locked" over a live ticket (review 06cc623, gemini G2.1b).
        try:
            return not is_listed_file(self.client, self.repo_id, f"{self.lock_dir}/{name}")
        except Exception:
            return False

    def __enter__(self) -> RemoteLock:
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.release()
