"""The lock of a vault, and whether the process that holds it still runs on this machine."""

from __future__ import annotations

from typing import Any

import hashlib
import os
import socket
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from . import common


_KERNEL32: "object | None" = None


def _win_kernel32() -> Any:
    """Build (once) a properly prototyped kernel32 for the pid probe."""
    global _KERNEL32
    if _KERNEL32 is None:
        import ctypes

        kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)          # noqa: B009 - Windows only, and unknown to a type checker elsewhere
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = (
            ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong,
        )
        kernel32.GetExitCodeProcess.restype = ctypes.c_int
        kernel32.GetExitCodeProcess.argtypes = (
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong),
        )
        kernel32.CloseHandle.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
        kernel32.GetProcessTimes.restype = ctypes.c_int
        kernel32.GetProcessTimes.argtypes = (
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_ulonglong),
            ctypes.POINTER(ctypes.c_ulonglong),
            ctypes.POINTER(ctypes.c_ulonglong),
            ctypes.POINTER(ctypes.c_ulonglong),
        )
        _KERNEL32 = kernel32
    return _KERNEL32


def process_start_token(pid: int) -> str | None:
    """An opaque value that changes if ``pid`` is later given to another process.

    A pid alone cannot say whether the run that took the lock is the process
    now holding that number: Windows recycles them quickly, so a crashed
    nightly run's pid soon belongs to something long-lived, which then looked
    "alive" and blocked every later run.  The process's creation time is what
    tells them apart.  ``None`` where it cannot be read (the lock then behaves
    as before).
    """
    try:
        if os.name == "nt":
            import ctypes

            kernel32 = _win_kernel32()
            handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
            if not handle:
                return None
            try:
                created, exited, kernel, user = (ctypes.c_ulonglong() for _ in range(4))
                ok = kernel32.GetProcessTimes(
                    handle, ctypes.byref(created), ctypes.byref(exited),
                    ctypes.byref(kernel), ctypes.byref(user),
                )
                return str(created.value) if ok else None
            finally:
                kernel32.CloseHandle(handle)
        if sys.platform == "darwin":
            started = _run_text(["ps", "-o", "lstart=", "-p", str(pid)])          # macOS has no /proc: the start time ps prints tells a recycled pid
            # one word: the lock record is split on spaces, and a date in it moved the month into the machine's place, so no lock was ever reclaimed
            return "_".join(started.split()) or None
        stat_line = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        # the command name is in parentheses and may hold spaces: split after it
        fields = stat_line.rpartition(")")[2].split()
        return fields[19]  # field 22 of proc(5): start time in clock ticks since boot
    except (OSError, ValueError, IndexError, AttributeError):
        return None


def _tool(name: str) -> str:
    """*name* where it is searched for, or where macOS keeps it: ``ioreg`` and ``sysctl`` are in ``/usr/sbin``, which a cron or launchd job's PATH (``/usr/bin:/bin``) does not name,
    so the machine part of the lock went missing for scheduled runs only (review of the classes H, W164)."""
    import shutil

    return shutil.which(name) or f"/usr/sbin/{name}"


def _run_text(command: "list[str]") -> str:
    """The trimmed output of a short read-only command, or "" when it cannot be run or fails.  Run in one language and time zone: what it prints is compared
    between runs, and ``ps`` under cron and in a terminal print one start time two ways."""
    import subprocess

    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=10, check=False, env={**os.environ, "LC_ALL": "C", "TZ": "UTC0"})
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def pid_is_alive(pid: int) -> bool:
    """Whether ``pid`` is a running process *on this machine*.

    ``os.kill(pid, 0)`` is the POSIX idiom, but on Windows ``os.kill`` is
    ``TerminateProcess`` for every signal except the two console events -- so
    probing a pid that way would *kill* it.  Windows goes through the documented
    API instead, and treats "cannot tell" as alive so a lock is never stolen on
    a guess.
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        # Same prototype discipline as git_remote_seafile.lock._is_pid_alive:
        # ctypes.windll.kernel32.GetLastError() can return a stale value
        # (ctypes' own foreign calls may clobber the thread's last error
        # between OpenProcess failing and this read), and without restype the
        # 64-bit HANDLE truncates to c_int -- either defect can read a *live*
        # lock holder as dead and let a concurrent run steal its lock.  Built
        # and prototyped once at import, not per call (SNAP-10): every probe
        # was paying the four function-pointer reconfigurations.
        kernel32 = _win_kernel32()
        process_query_limited_information = 0x1000
        still_active = 259
        error_invalid_parameter = 87
        handle = kernel32.OpenProcess(
            process_query_limited_information, False, pid
        )
        if not handle:
            # A live process owned by another (elevated) user denies
            # OpenProcess outright; treating that as "dead" would let a
            # concurrent run steal its lock.  Only "no such process" proves
            # death -- anything else reads as alive (see the docstring).
            return ctypes.get_last_error() != error_invalid_parameter  # type: ignore[attr-defined,unused-ignore]
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OverflowError, ValueError):
        # A pid too large for the OS's pid_t (the stale-lock fixture uses
        # 2**32-1 to mean "certainly dead") cannot name a live process.  This
        # killed every POSIX CI run at v0.8.0 with an OverflowError before the
        # reclaim could happen; Windows masked it, because OpenProcess takes a
        # DWORD and simply fails for such a pid.
        return False
    return True


def machine_token() -> str | None:
    """What tells this machine, or this container, from another with the same host name.

    A pid is only meaningful where it was taken.  The host name did not say where: two containers
    started with one name, or two machines sharing a vault over a share, each found the other's pid
    "not running" and took its live lock (EDGE_CASES P28).  Windows' MachineGuid; on Linux three
    parts, machine id, boot id and pid namespace, joined by dots so that :func:`lock_from_here` can
    tell a reboot from another place.  ``None`` where nothing can be read (the host name then
    decides, as before).
    """
    def short(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()[:16] if text else "-"

    if os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(  # type: ignore[attr-defined,unused-ignore]
                winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography",  # type: ignore[attr-defined,unused-ignore]
                0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY,  # type: ignore[attr-defined,unused-ignore]
            ) as key:
                guid = str(winreg.QueryValueEx(key, "MachineGuid")[0])  # type: ignore[attr-defined,unused-ignore]
        except (ImportError, OSError):
            return None
        return short(guid) if guid else None

    def read(*names: str) -> str:
        for name in names:
            try:
                return Path(name).read_text(encoding="ascii").strip()
            except (OSError, UnicodeDecodeError):
                continue
        return ""

    if sys.platform == "darwin":
        # macOS: the platform UUID and the boot time stand for the machine id and the boot id; there is no pid namespace
        uuid = ""
        for line in _run_text([_tool("ioreg"), "-rd1", "-c", "IOPlatformExpertDevice"]).splitlines():
            if "IOPlatformUUID" in line:
                uuid = line.split("=", 1)[-1].strip().strip('"')
        parts = [short(uuid), short(_run_text([_tool("sysctl"), "-n", "kern.boottime"])), short("")]
        return ".".join(parts) if any(p != "-" for p in parts) else None
    try:
        namespace = os.readlink("/proc/self/ns/pid")
    except OSError:
        namespace = ""
    parts = [short(read("/etc/machine-id", "/var/lib/dbus/machine-id")),
             short(read("/proc/sys/kernel/random/boot_id")), short(namespace)]
    return ".".join(parts) if any(p != "-" for p in parts) else None


def _in_container() -> bool:
    return any(os.path.exists(marker) for marker in ("/.dockerenv", "/run/.containerenv"))


def lock_from_here(recorded: str, mine: str) -> bool:
    """Whether a lock's machine token means a pid can be judged here.

    The same token does.  So does the same machine id after a reboot, outside a container: every
    process of the earlier boot is gone (a WSL distribution gets a new pid namespace each time, and
    without this its scheduled snapshot stayed locked for good after one killed run).  A container's
    machine id comes from its image, so there nothing but an exact match counts.
    """
    if recorded == mine:
        return True
    then, now = recorded.split("."), mine.split(".")
    if len(then) != 3 or len(now) != 3 or "-" in (then[0], then[1], now[1]):
        return False
    return then[0] == now[0] and then[1] != now[1] and not _in_container()


class VaultLock:
    """An exclusive lock so two snapshots cannot interleave.

    The lock records the pid and hostname that took it, so one left behind by a
    killed run can be recognised and reclaimed instead of deadlocking the vault
    until someone deletes the file by hand.  Reclamation only happens when the
    recorded host is *this* host (name, and :func:`machine_token` where the file
    has one): a pid from another machine means nothing here, and guessing would
    be worse than refusing.
    """

    #: Lock files of this process that could not be deleted when it was done with them: they still name it, so they are its own to take again.  A run takes the lock more than
    #: once, and was refused by the file its own earlier step had left (W628).
    _left: "set[Path]" = set()

    def __init__(self, git_dir: Path) -> None:
        self.path = git_dir / "seafile-snapshot.lock"
        self._fd: int | None = None

    def holder(self) -> tuple[str, int, str | None] | None:
        """The lock file's recorded holder, read without touching it (status)."""
        return self._holder()

    def _holder(self) -> tuple[str, int, str | None] | None:
        try:
            text = self.path.read_text(encoding="utf-8", errors="replace").strip()
        except FileNotFoundError:
            return None
        except OSError as exc:          # there, and not readable (another account's): held, never stale
            return f"unknown: the lock file cannot be read, {exc.strerror}", 0, None
        parts = text.split()
        if len(parts) < 2:
            return None
        try:
            return parts[0], int(parts[1]), (parts[2] if len(parts) > 2 else None)
        except ValueError:
            return None

    def _from_elsewhere(self) -> bool:
        """The lock names a machine, and it is not this one, or that cannot be told now."""
        return self._names_another_machine() is not False

    def _names_another_machine(self) -> "bool | None":
        """``None``: cannot be told.  An older version's lock names no machine."""
        try:
            parts = self.path.read_text(encoding="utf-8", errors="replace").split()
        except FileNotFoundError:
            return False
        except OSError:          # held or refused for a moment: whose it is cannot be told, and "this machine's" would let a live run's lock be taken away
            return None
        mine = machine_token()
        return len(parts) > 3 and mine is not None and not lock_from_here(parts[3], mine)

    @contextmanager
    def _reclaim_guard(self) -> Iterator[None]:
        from ..blob import cache

        with (self.path.parent / "seafile-snapshot.reclaim").open("a+b") as guard:
            cache._try_lock(guard.fileno())
            yield

    def _remove_if_still(self, holder: "tuple[str, int, str | None] | None") -> bool:
        """Serialize stale removals and compare in place. Moving a live file
        leaves its name free for a third writer, and some volumes cannot
        link it back at all. A creator still needs exclusive creation.
        Never remove the guard file. A process dying releases the kernel lock.
        """
        try:
            with self._reclaim_guard():
                text = self.path.read_text(encoding="utf-8", errors="replace").split()
                if holder is None:
                    same = (len(text) < 2 or not text[1].isdigit()) and time.time() - self.path.stat().st_mtime >= common._UNPARSEABLE_LOCK_GRACE_SECONDS
                else:
                    same = len(text) >= 2 and (text[0], int(text[1]), text[2] if len(text) > 2 else None) == holder
                    if same and self._from_elsewhere():
                        return False
                if not same:
                    return False
                self.path.unlink()
                return True
        except (OSError, ValueError):
            return False

    def _reclaim_if_stale(self) -> bool:
        holder = self._holder()
        if holder is None:
            # A lock file with nothing usable in it is a run that died between
            # creating it and writing its identity.  A *live* run's lock is
            # written immediately after creation, so a fresh unparseable lock
            # may be a run mid-write -- require some age before reclaiming.
            try:
                age = time.time() - self.path.stat().st_mtime
            except OSError:
                return False
            if age < common._UNPARSEABLE_LOCK_GRACE_SECONDS:
                return False
            if not self._remove_if_still(None):          # a Windows scanner's transient read lock is a "not this time": the next run tries again
                return False
            print("reclaiming an unparseable lock file left behind earlier "
                  f"(that run is gone): {self.path}")
            return True
        host, pid, started = holder
        if host != socket.gethostname():
            return False
        if self._from_elsewhere():
            return False
        if pid_is_alive(pid):
            # A live pid is the holder only if it is the *same process*: one
            # whose start time differs is a recycled pid, and the run that took
            # this lock is gone.  Without a recorded or readable start time we
            # keep the old, cautious answer.
            now = process_start_token(pid) if started else None
            if not started or now is None or now == started:
                return False
        if not self._remove_if_still(holder):
            return False
        print(
            f"reclaiming a stale lock left by pid {pid} on this machine "
            f"(that run is gone)"
        )
        return True

    def __enter__(self) -> "VaultLock":
        for attempt in (1, 2):
            try:
                # A creator can be suspended past the grace period before
                # recording its identity. Do not let a reclaimer pass it.
                with self._reclaim_guard():
                    self._fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    self._record_holder()
                    self._left.discard(self.path)          # the one that stayed is gone, by another hand
                    return self
            except FileExistsError:
                if self.path in self._left and self._names_this_process():
                    self._left.discard(self.path)          # held again: a second one inside this is refused
                    return self
                if attempt == 2 or not self._reclaim_if_stale():
                    holder = self._holder()
                    who = (
                        f"{holder[0]} pid {holder[1]}"
                        if holder
                        else "an unknown run"
                    )
                    if holder and holder[0] == socket.gethostname() and self._names_another_machine():
                        who += (", on another machine or container with this host name "
                                "(or this container before it was restarted)")
                    raise common.SnapshotError(
                        f"another snapshot is running ({who}); lock: {self.path}.\n"
                        "It may be tidying the vault after its snapshot, which can take hours in a large one.\n"
                        f"If you are certain that run is dead, delete the lock "
                        f"file and retry."
                    ) from None
            except OSError as exc:
                raise common.SnapshotError(f"could not take the lock: {self.path} ({exc})") from exc
        raise common.SnapshotError(f"could not take the lock: {self.path}")  # pragma: no cover

    def _names_this_process(self) -> bool:
        return self._holder() == (socket.gethostname(), os.getpid(), process_start_token(os.getpid())) and not self._from_elsewhere()

    def _record_holder(self) -> None:
        assert self._fd is not None
        token = process_start_token(os.getpid())
        # The machine goes fourth, so only after a start time: an older version reads the third
        # word as one.
        machine = machine_token() if token else None
        record = " ".join(
            str(part) for part in (socket.gethostname(), os.getpid(), token, machine) if part
        )
        try:
            os.write(self._fd, record.encode())
            os.fsync(self._fd)
        except OSError as exc:
            # A full disk or a failing share: without this the descriptor
            # leaked and an empty lock file stayed behind until its grace
            # period ran out, blocking the next run for that long.
            os.close(self._fd)
            self._fd = None
            try:
                self.path.unlink()
            except OSError:
                pass
            raise common.SnapshotError(
                f"could not record the lock holder in {self.path}: {exc}"
            ) from exc

    def __exit__(self, *exc: object) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
        # A Windows scanner can hold the just-closed file for a moment, and a
        # sharing violation here would report a *successful* run as failed.
        # Retry briefly; if it still will not unlink, leave it -- the stale
        # reclaim above recognises it on the next run.
        for _ in range(5):
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                time.sleep(0.05)
                continue
            self._left.discard(self.path)
            return
        self._left.add(self.path)
