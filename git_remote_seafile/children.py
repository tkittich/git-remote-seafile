"""Child processes: the one place that starts one, waits for it and stops it, with whatever it started itself.

Three loops waited in three ways, and each was wrong in its own (W499).  What they have to get right:

* the child has ended when **it** has ended, not when its pipes close: a process it left behind (``git gc --auto``) may hold those for hours;
* what it wrote is read while it runs, or it blocks on a full pipe; what it is given is written from a thread, or both block (W497);
* to stop it is to stop what it started too: ``git push`` starts the remote helper, and on Windows ``git.exe`` starts the real git;
* what it started gets the same time to end: the remote helper tidies up (its lock, an entry of the log) after git itself has gone;
* a git that is asked to end takes its lock files away; one that is killed leaves them for the next command to trip over.
"""

from __future__ import annotations

import errno
import io
import locale
import os
import signal
import subprocess
import threading
import time
from typing import Any, Callable

from . import still

class GitError(Exception):
    pass


class GitNotFound(GitError, FileNotFoundError):
    """``git`` could not be started at all (not installed, or not on ``PATH``).  Both kinds, so a caller that catches ``OSError`` or ``GitError`` still does, and the words say what is missing
    instead of a bare "[WinError 2]" (round 12, P5-13)."""


#: How long a child may take to end by itself once it was asked to (Ctrl-C reaches it from the terminal; elsewhere it is sent SIGTERM).
GRACE = 5.0
#: How long the pipes are read on after the child has ended: what it wrote is in them already.
_AFTER_THE_END = 2.0
#: The longest one wait: on Windows Ctrl-C is seen only between two.
_SLICE = 0.5


class InputNotGiven(OSError):
    """Part of the input could not be written: the child took what came for all of it, so its exit status says nothing."""


def _listed(what: str) -> "list[list[str]]":
    """One row for each process (POSIX, from ``ps``); none when it cannot be asked."""
    try:
        said = subprocess.run(["ps", "-A", "-o", what], capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [line.split() for line in said.split("\n")]


def _signal(pid: int, number: int) -> bool:
    try:
        os.kill(pid, number)
        return True
    except OSError:
        return False


def _running(pids: "list[int]") -> "list[int]":
    """Those of *pids* that still run.  One that has ended and that nobody waited for (a container without an init) is not running."""
    there = [pid for pid in pids if _signal(pid, 0)]
    if not there:
        return []
    ended = {parts[0] for parts in _listed("pid=,stat=") if len(parts) == 2 and parts[1].startswith("Z")}
    return [pid for pid in there if str(pid) not in ended]


def _wait_for(pids: "list[int]", until: float) -> bool:
    """Wait until none of *pids* runs; ``True`` when one still does at *until*."""
    while _running(pids):
        if time.monotonic() >= until:
            return True
        time.sleep(0.1)
    return False


def _started_by(pid: int) -> "list[int]":
    """The processes *pid* started, and theirs (POSIX; none when it cannot be told)."""
    children: "dict[int, list[int]]" = {}
    for parts in _listed("pid=,ppid="):
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    found: "list[int]" = []
    pending = [pid]
    while pending:
        for child in children.get(pending.pop(), ()):
            found.append(child)
            pending.append(child)
    return found


class _Reader(threading.Thread):
    """Reads one pipe to its end.  A daemon, and it owns the pipe: closing one that is being read waits for the read, and something the child left behind may hold it open."""

    def __init__(self, pipe: Any, each_line: "Callable[[bytes], None] | None") -> None:
        super().__init__(name="grs-read-pipe", daemon=True)
        self._pipe, self._each_line = pipe, each_line
        self._parts: "list[bytes]" = []
        self._unsaid = b""          # the start of a line that has not ended yet
        self._lock = threading.Lock()

    def run(self) -> None:
        with self._pipe:
            while True:
                try:
                    part = os.read(self._pipe.fileno(), 1 << 16)
                except OSError:
                    return
                if not part:
                    return
                with self._lock:
                    self._parts.append(part)
                    if self._each_line is not None:
                        whole, newline, self._unsaid = (self._unsaid + part).rpartition(b"\n")
                        self._say(whole + newline)

    def _say(self, lines: bytes) -> None:
        for line in io.BytesIO(lines):
            if self._each_line is not None:
                try:
                    self._each_line(line)
                except (OSError, ValueError):          # nobody reads our own output any more: go on reading, or the child blocks
                    self._each_line = None

    def result(self) -> bytes:
        """All that came; nothing that comes later is echoed."""
        with self._lock:
            self._say(self._unsaid)
            self._each_line = None
            return b"".join(self._parts)


class Child:
    """A started process.  ``with Child(...) as child``: leaving the block while it runs (an error, Ctrl-C, a limit) stops it and what it started."""

    def __init__(self, cmd: "list[str]", *, input: "bytes | None" = None, each_error_line: "Callable[[bytes], None] | None" = None, **kwargs: Any) -> None:
        if input is not None:
            kwargs["stdin"] = subprocess.PIPE
        program = os.path.splitext(os.path.basename(str(cmd[0])))[0]
        self._told = None if kwargs.get("stderr") is None else still.doing(lambda seconds: f"{program} has been running for {seconds:.0f} s")          # else it speaks for itself
        self._own_group = os.name != "nt" and bool(kwargs.get("start_new_session"))
        try:
            self.proc = subprocess.Popen(cmd, **kwargs)
        except FileNotFoundError as exc:
            where = kwargs.get("cwd")
            if program != "git" or (where is not None and not os.path.isdir(where)):          # the folder to start it in is what is missing
                raise
            raise GitNotFound(f"{cmd[0]!r} could not be started: git is not installed, or is not on PATH ({exc}). Install git, or put its folder on PATH, and run the command again") from None
        self._fed: "OSError | None" = None
        self._out = self._reader(self.proc.stdout, None)
        self._err = self._reader(self.proc.stderr, each_error_line)
        self.proc.stdout = self.proc.stderr = None          # the readers' own now
        self._feeder: "threading.Thread | None" = None
        if input is not None:
            self._feeder = threading.Thread(target=self._feed, args=(self.proc.stdin, input), name="grs-feed-stdin", daemon=True)
            self.proc.stdin = None
            self._feeder.start()

    @staticmethod
    def _reader(pipe: Any, each_line: "Callable[[bytes], None] | None") -> "_Reader | None":
        if pipe is None:
            return None
        reader = _Reader(pipe, each_line)
        reader.start()
        return reader

    def _feed(self, pipe: Any, data: bytes) -> None:
        try:
            with pipe:
                pipe.write(data)
        except (OSError, ValueError, MemoryError) as exc:
            if getattr(exc, "errno", None) not in (errno.EPIPE, errno.EINVAL):          # those two: the child ended without reading it all, and its exit status says so
                self._fed = InputNotGiven(f"its input could not be written to the end ({type(exc).__name__}: {exc})")

    def __enter__(self) -> "Child":
        if self._told is not None:
            self._told.__enter__()
        return self

    def __exit__(self, kind: "type[BaseException] | None", *exc: object) -> None:
        if self._told is not None:
            self._told.__exit__(None, None, None)
        if self.proc.poll() is not None:
            return
        if os.name == "nt" and kind is not None and issubclass(kind, Exception):
            self.kill()          # a limit: Windows has no way to ask a child to end, so there is nothing to wait for
        else:
            self.stop()

    def _join(self, until: float) -> bool:
        """Wait for the pipes to close; ``False`` when that takes longer."""
        for reader in (self._out, self._err):
            if reader is not None:
                reader.join(max(0.0, until - time.monotonic()))
                if reader.is_alive():
                    return False
        return True

    def wait(self, seconds: float) -> bool:
        """Wait up to *seconds*; whether the child has ended."""
        end = time.monotonic() + seconds
        while True:
            part = min(end, time.monotonic() + _SLICE)
            if self._join(part):          # the usual end: the pipes close with the child, and this is seen at once
                try:
                    self.proc.wait(max(0.001, part - time.monotonic()))
                    return True
                except subprocess.TimeoutExpired:
                    pass
            if self.proc.poll() is not None:
                return True
            if time.monotonic() >= end:
                return False

    def stop(self) -> None:
        """Ask it to end, give it and what it started ``GRACE`` seconds (its pipes are still read), then ask what is left of that, and kill what still runs.  A second Ctrl-C cuts the wait
        short and still kills.

        What the child started is not asked at once: at a Ctrl-C the terminal has asked it already, and asked twice it would stop tidying up; without one it ends when the child does."""
        mine = [] if os.name == "nt" else _started_by(self.proc.pid)          # before it ends: what it started is not its own afterwards
        try:
            if os.name != "nt":          # Windows has no way to ask: only a terminal's Ctrl-C, which both get by themselves
                self.proc.terminate()
            until = time.monotonic() + GRACE
            self.wait(GRACE)
            if _wait_for(mine, until):
                for pid in _running(mine):
                    _signal(pid, signal.SIGTERM)
                _wait_for(mine, time.monotonic() + GRACE)
        finally:          # a second Ctrl-C too
            self.kill(mine)

    def kill(self, mine: "list[int] | None" = None) -> None:
        if os.name == "nt":
            if self.proc.poll() is None:
                try:
                    subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"], capture_output=True, timeout=15)
                except (OSError, subprocess.SubprocessError):
                    pass
        else:
            hard = getattr(signal, "SIGKILL", signal.SIGTERM)
            if self._own_group:
                try:
                    getattr(os, "killpg")(self.proc.pid, hard)          # noqa: B009 - not on Windows
                except OSError:
                    pass
            for pid in _started_by(self.proc.pid) if mine is None else _running(mine):
                _signal(pid, hard)
        try:
            self.proc.kill()
            self.proc.wait(5)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def result(self) -> "subprocess.CompletedProcess[bytes]":
        """What an ended child wrote, and its exit status.  Raises :class:`InputNotGiven`."""
        self._join(time.monotonic() + _AFTER_THE_END)
        if self._feeder is not None:
            self._feeder.join(_AFTER_THE_END)
            if self._fed is not None:
                raise self._fed
        out, err = (None if reader is None else reader.result() for reader in (self._out, self._err))
        return subprocess.CompletedProcess(self.proc.args, self.proc.returncode, out, err)


def run(cmd: "list[str]", *, input: Any = None, timeout: "float | None" = None, check: bool = False, capture_output: bool = False,
        text: bool = False, encoding: "str | None" = None, errors: "str | None" = None, **kwargs: Any) -> "subprocess.CompletedProcess[Any]":
    """``subprocess.run`` by :class:`Child`: the same arguments, answers and exceptions, and a limit or a Ctrl-C that ends what the child started too."""
    if capture_output:
        kwargs["stdout"] = kwargs["stderr"] = subprocess.PIPE
    text = text or encoding is not None or errors is not None
    encoding, errors = encoding or locale.getpreferredencoding(False), errors or "strict"
    if isinstance(input, str):
        input = input.encode(encoding, errors)
    with Child(cmd, input=input, **kwargs) as child:
        end = None if timeout is None else time.monotonic() + timeout
        while not child.wait(60.0 if end is None else max(0.0, end - time.monotonic())):
            if end is not None and time.monotonic() >= end:
                raise subprocess.TimeoutExpired(cmd, timeout or 0.0)
    done: "subprocess.CompletedProcess[Any]" = child.result()
    if text:
        done.stdout, done.stderr = (None if s is None else s.decode(encoding, errors).replace("\r\n", "\n").replace("\r", "\n") for s in (done.stdout, done.stderr))
    if check:
        done.check_returncode()
    return done


__all__ = ["GRACE", "Child", "InputNotGiven", "run"]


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
            return bool(ctypes.get_last_error() != error_invalid_parameter)  # type: ignore[attr-defined,unused-ignore]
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
