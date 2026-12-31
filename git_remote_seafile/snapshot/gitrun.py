"""How the snapshot tool runs git: the environment, the limits, the progress line, and what an answer or a failure means."""

from __future__ import annotations

import contextlib
from typing import Iterator

import os
import re
import shutil
import stat
import subprocess
import sys
import sysconfig
import time
from pathlib import Path
from typing import Any
from typing import Callable

from .. import STARTED_WITH, children, git_util
from . import common


#: How long one git subprocess may run before it is killed.  A snapshot holds
#: its vault lock for the whole run, so a git child that never returns blocks
#: every *other* local snapshot as well -- a credential-helper prompt on a
#: scheduled machine, or a server that accepts the connection and then stalls.
#: Long enough for a first push of a large tree, bounded so a hang is an error
#: rather than a wait.  Not a config key, for the same reason the library's own
#: ``GIT_TIMEOUT`` is not one.
GIT_TIMEOUT = 600

#: Long-running steps (staging a large tree, the first push of a large vault,
#: cloning it for a restore) would otherwise be silent for tens of minutes and
#: read as a hang: git prints progress only to a terminal, and this tool runs
#: under schedulers.  While a child marked with ``status=`` is still running,
#: one line per this many seconds goes to stderr instead -- enough to show the
#: step is alive and how far it has got without chattering on short runs.
STATUS_INTERVAL = 60
#: The same for a child whose stderr is echoed as it comes.
LIVE_STEP = 0.5

#: A status-marked step is killed when it shows no measurable progress for this
#: long: bytes newly present under its ``measure_dir``.  That replaces a flat
#: wall-clock timeout, which cannot tell "hashing a 130 GB tree" (fine) from "dead
#: disk" (not): the first keeps making objects appear for an hour, the second
#: makes none.  The limit is a *sliding* one -- every observed growth restarts it.
#:
#: Steps with no measurable progress -- above all the push, whose upload phase
#: is silent while it runs -- are passed ``stall_limit=None`` and are never
#: killed: they get the heartbeat only, and a dead link fails on its own through
#: the helper's per-request HTTP timeout.
#:
#: Overridable with ``SEAFILE_SNAPSHOT_STALL_LIMIT`` (seconds) for a machine whose
#: disks are slow enough that half an hour without a new object is normal.
STALL_LIMIT = 1800


#: The largest number of seconds a typed bound may name (about 115 days): ``subprocess`` and
#: ``threading`` refuse a larger one with an ``OverflowError``, and nobody means it.
_MAX_TYPED_SECONDS = 10_000_000.0


_WARNED_SECONDS: set[tuple[str, str]] = set()      # a name is complained about once per process


def _typed_seconds(name: str, raw: str, default: float) -> float:
    """The positive, finite number of seconds in *raw*, the value of environment variable *name*, or *default*.

    ``inf`` and ``nan`` passed a bare ``value <= 0`` test: ``inf`` crashed ``subprocess`` with an
    ``OverflowError`` and ``nan`` made the stall comparison never true, so a guard stopped
    guarding without a word (review 8eb416b, four reports).  Any value that is not a finite
    number above zero is warned about and replaced by *default*; one above
    ``_MAX_TYPED_SECONDS`` is clamped to it.
    """
    raw = raw.strip()
    if not raw:
        return float(default)
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if not (value > 0) or value == float("inf") or value != value:
        if (name, raw) not in _WARNED_SECONDS:
            _WARNED_SECONDS.add((name, raw))
            print(
                f"Warning: {name}={raw!r} is not a positive number of seconds; using {default}.",
                file=sys.stderr,
            )
        return float(default)
    return min(value, _MAX_TYPED_SECONDS)


def _stall_limit_from_env() -> float:
    return _typed_seconds(
        "SEAFILE_SNAPSHOT_STALL_LIMIT", os.environ.get("SEAFILE_SNAPSHOT_STALL_LIMIT", ""), STALL_LIMIT
    )


def git_timeout() -> float:
    """The wall-clock bound on a plain git child: ``GIT_TIMEOUT``, or what a person typed.

    A first run over a very large tree can spend longer than ten minutes in a single
    ``ls-files``, ``update-index`` or ``write-tree`` (about 0.5 ms a file measured on NVMe, so
    roughly 1.3 million files, and more on a slow disk; ROADMAP W4).  Those calls carry no
    progress to measure, so the limit is a wall clock; ``SEAFILE_SNAPSHOT_GIT_TIMEOUT`` raises
    it, in seconds, and the error that kills a child names it.
    """
    return _typed_seconds(
        "SEAFILE_SNAPSHOT_GIT_TIMEOUT", os.environ.get("SEAFILE_SNAPSHOT_GIT_TIMEOUT", ""), GIT_TIMEOUT
    )


_TIMEOUT_HINT = (
    " (a tree of over a million files, or a slow disk, may need longer: "
    "SEAFILE_SNAPSHOT_GIT_TIMEOUT=<seconds>)"
)


class _UnsetStall:
    """Sentinel meaning "use the stall limit" (distinct from ``None``, which is "never kill")."""

    __slots__ = ()


_UNSET_STALL = _UnsetStall()


def _dir_size(path: Path) -> int:
    """Total bytes of regular files under *path*; unreadable entries count as zero."""
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for name in filenames:
            try:
                total += os.stat(os.path.join(dirpath, name)).st_size
            except OSError:
                pass
    return total


def _fmt_elapsed(seconds: float) -> str:
    if seconds >= 3600:
        hours, rem = divmod(int(seconds), 3600)
        return f"{hours}h{rem // 60:02d}m"
    if seconds >= 60:
        minutes, secs = divmod(int(seconds), 60)
        return f"{minutes}m{secs:02d}s"
    return f"{seconds:.1f}s"


def _status_line(
    status: str, elapsed: float, growth: int, measure_dir: "Path | None", expect_bytes: int
) -> str:
    """The heartbeat line: what is running, for how long, how much it has written."""
    from . import remote_ops
    line = f"still {status} ... {_fmt_elapsed(elapsed)}"
    if measure_dir is not None and growth > 0:
        detail = f"{remote_ops.human_bytes(growth)} written to {measure_dir.name}"
        if expect_bytes > growth:
            rate = growth / max(elapsed, 1e-9)
            detail += (f"; up to about {remote_ops.human_bytes(expect_bytes)} expected, at most "
                       f"{_fmt_elapsed((expect_bytes - growth) / rate)} left")
        line += f" ({detail})"
    return line


#: Config reads kept for the rest of a run (``_config``, ``_read_local_config_map``).
#: Every ``git config`` is its own process, ~60 ms on Windows before git does
#: anything, and a run read about a dozen keys one at a time: 42 git processes for
#: a 21-file tree, measured.  A kept read is used only while the repository's config
#: file is unchanged (``config_file_signature``), so any writer is seen at once; the
#: whole cache is also dropped at the start of every ``main()``.
_CONFIG_READS: dict[tuple[str, str], Any] = {}

#: Branch tips read this run (``current_tip``), kept until a git call that is not
#: a known read runs: three ``rev-parse`` of one ref per run, measured.
_TIP_READS: dict[tuple[str, str], "str | None"] = {}
#: Manifests by commit id (``load_manifest``): a commit never changes.
_MANIFEST_TEXT: dict[tuple[str, str], "bytes | None"] = {}
#: git commands that move no ref (anything else clears ``_TIP_READS``).
_READS_NO_REF = frozenset({
    "rev-parse", "ls-files", "ls-tree", "cat-file", "show", "config", "diff",
    "count-objects", "hash-object", "write-tree", "commit-tree", "update-index", "add",
    "status", "merge-base", "for-each-ref", "check-ignore", "log", "rev-list",
    "verify-pack", "check-ref-format", "var", "version", "mktree", "ls-remote",
})


def _git_subcommand(cmd: list[str]) -> str | None:
    """The git subcommand of *cmd* (``None`` when it is not git or has none)."""
    if not cmd or not str(cmd[0]).lower().replace("\\", "/").rsplit("/", 1)[-1].startswith("git"):
        return None
    args = [str(a) for a in cmd[1:]]
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") else 1
    return args[i] if i < len(args) else None


def config_file_signature(repo: Path) -> "tuple | None":
    """Identity, size and time of *repo*'s own config file; ``None`` when it cannot be
    found (``.git`` is a file, or not there), and then nothing is kept for it.

    A cached read is good only while this is unchanged: git writes config by renaming
    a new file into place, so any writer -- the tool, the user, a test between two
    calls -- changes it.  The global and system files are not watched: nothing
    rewrites them in the middle of a run.
    """
    for candidate in (repo / ".git" / "config", repo / "config"):
        try:
            info = candidate.stat()
        except OSError:
            continue
        if candidate.parent.name == ".git" or (repo / "HEAD").is_file():
            return (str(candidate), info.st_ino, info.st_size, info.st_mtime_ns)
    return None


def forget_config_reads() -> None:
    _CONFIG_READS.clear()
    _TIP_READS.clear()


_OWNER_GIT_TIMEOUT: bool | None = None


def _owner_set_git_timeout() -> bool:
    """Whether the system or global git config sets ``seafile.gittimeout`` (the trusted scopes).

    Asked once: this is consulted for every git child.  Neither scope can be the repository
    being snapshotted, so a value here is the machine owner's.
    """
    global _OWNER_GIT_TIMEOUT
    if _OWNER_GIT_TIMEOUT is None:
        found = False
        for scope in ("--system", "--global"):
            try:
                probe = children.run(
                    ["git", "config", scope, "--get", "seafile.gittimeout"],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30, check=False,
                )
            except (OSError, subprocess.SubprocessError):
                continue
            if probe.returncode == 0 and probe.stdout.strip():
                found = True
                break
        _OWNER_GIT_TIMEOUT = found
    return _OWNER_GIT_TIMEOUT


#: The git commands that delete objects no snapshot reaches: they judged that before the next run wrote its own (W756).
_DELETES_OBJECTS = frozenset({"repack", "prune", "gc", "maintenance"})
#: In the vault's git folder: the process of the one that runs now.  A killed run's git goes on by itself, and :class:`lock.VaultLock` is not taken while it does.
DELETER = "seafile-snapshot.git"


@contextlib.contextmanager
def _known_as_deleter(record: "Path | None", pid: int, machine: str) -> "Iterator[None]":
    if record is None:
        yield
        return
    from . import lock

    token = lock.process_start_token(pid)
    if token not in (None, lock.ENDED):          # None: it has ended already, or this system does not say
        for attempt in range(5):
            try:
                record.write_text(f"{pid} {token} {machine}", encoding="ascii")
                break
            except OSError as exc:          # a Windows scanner holds a new file for a moment
                if attempt == 4:          # git is ended by the caller
                    raise common.SnapshotError(f"could not record git's process in {record}: {exc}") from exc
                time.sleep(0.05)
    try:
        yield
    finally:
        with contextlib.suppress(OSError):          # one that stays names a process that has ended, and holds nobody up
            record.unlink()


def _run(
    cmd: list[str],
    *,
    status: str | None = None,
    measure_dir: Path | None = None,
    stall_limit: "float | None | _UnsetStall" = _UNSET_STALL,
    expect_bytes: int = 0,
    live_stderr: bool = False,
    each_look: "Callable[[], bool] | None" = None,
    deleter: "Path | None" = None,
    **kwargs: Any,
) -> subprocess.CompletedProcess[Any]:
    """``subprocess.run`` for git, failing as a ``SnapshotError`` when it hangs.

    Without ``status`` this is a plain run bounded by ``GIT_TIMEOUT``.

    With ``status`` the child runs under a *no-progress* watchdog instead of a
    wall-clock one.  ``children.Child`` reads and writes the pipes; each
    time the interval passes without the child exiting:

    * one line goes to stderr ("still staging the tree ... 4m12s (9.0 GiB written
      to objects; up to about 28.6 GiB expected, at most 9m30s left)"), because
      nothing else speaks during such a step.  The expectation comes from
      ``expect_bytes`` (an upper bound: what staging is estimated to add) and is
      left out when there is none or the step has already passed it;
    * bytes newly present under ``measure_dir`` count as progress and restart the
      stall clock;
    * if nothing has grown for ``STALL_LIMIT`` seconds the child (and, on
      Windows, its process tree) is killed and a ``SnapshotError`` raised.

    ``each_look`` is called at each of these times, before anything is killed, and in the first seconds until it returns ``True``.

    ``stall_limit=None`` is heartbeat-only mode, for steps with no measurable
    progress (a push's silent upload, a verification that re-reads every file
    and writes nothing): the lines keep coming and nothing is ever killed.

    With ``live_stderr`` the child's stderr is piped to one reader thread that
    echoes every line through *Python's* ``sys.stderr`` the moment it arrives.
    That keeps the live stream (git's progress, the remote helper's own
    warnings) *and* puts it through whatever ``sys.stderr`` currently is --
    under ``--json --exit-warnings`` that is the run-report tap, so the
    helper's ``Warning:`` lines count for exit 3 and reach the document's
    ``warnings`` instead of bypassing both on an inherited file descriptor
    (REVIEW.sonnet-5.5 D9, reproduced).  The reader is joined before the call
    returns, and outlives it only while a process the child left behind holds the pipe.
    """
    if cmd and cmd[0] == "git" and kwargs.get("env") is None:
        # The raw ``_run(["git", "-C", ...])`` calls did not scrub an inherited GIT_DIR (a hook of
        # a linked worktree sets an absolute one), so they operated on the caller's repository:
        # ``git()`` always did (review c305b0a, fable-S1-1).
        kwargs["env"] = {k: v for k, v in os.environ.items() if k not in _REPO_ENV_VARS}
    sub = _git_subcommand(cmd)
    if sub is not None and sub not in _READS_NO_REF:
        _TIP_READS.clear()
    how: "dict[str, Any]" = {"status": status, "measure_dir": measure_dir, "stall_limit": stall_limit,
                            "expect_bytes": expect_bytes, "live_stderr": live_stderr, "each_look": each_look, "deleter": deleter}
    if kwargs.get("text"):
        return _as_text(cmd, **how, **kwargs)
    return _spawn(cmd, **how, **kwargs)


def _spawn(
    cmd: list[str],
    *,
    status: "str | None",
    measure_dir: "Path | None",
    stall_limit: "float | None | _UnsetStall",
    expect_bytes: int,
    live_stderr: bool,
    each_look: "Callable[[], bool] | None" = None,
    deleter: "Path | None" = None,
    **kwargs: Any,
) -> subprocess.CompletedProcess[Any]:
    """The child itself, under the watch :func:`_run` describes."""
    given = kwargs.pop("timeout", None)
    limit: "float | None" = None
    if status is not None or live_stderr:          # isinstance, not ``is``: mypy narrows the union on it
        limit = _stall_limit_from_env() if isinstance(stall_limit, _UnsetStall) else stall_limit
    wall = given or git_timeout() if status is None and limit is None else None
    if live_stderr:
        kwargs["stderr"] = subprocess.PIPE
        kwargs.setdefault("stdout", subprocess.PIPE)
    step = LIVE_STEP if live_stderr else STATUS_INTERVAL
    machine = ""
    if deleter is not None:          # before git starts: a kill between the two leaves no record
        from . import lock

        machine = lock.machine_token() or "-"
    with children.Child(cmd, each_error_line=_echo if live_stderr else None, **kwargs) as child, _known_as_deleter(deleter, child.proc.pid, machine):
        baseline = _dir_size(measure_dir) if measure_dir is not None else 0
        start = last_progress = time.monotonic()
        last_seen = 0
        next_line = start
        for _early in range(20 if each_look is not None else 0):          # the first of the usual looks is a minute away
            if child.wait(LIVE_STEP) or each_look is None or each_look():
                break
        while not child.wait(step if wall is None else max(0.0, min(step, start + wall - time.monotonic()))):
            now = time.monotonic()
            if each_look is not None:
                each_look()
            growth = max(0, _dir_size(measure_dir) - baseline) if measure_dir is not None else 0
            if growth > last_seen:
                last_seen, last_progress = growth, now
            if status is not None and now >= next_line:
                next_line = now + (STATUS_INTERVAL if live_stderr else 0.0)
                line = _status_line(status, now - start, growth, measure_dir, expect_bytes)
                sys.stderr.write(line + "\n")
                sys.stderr.flush()
            said = f"git {' '.join(cmd[1:])}"
            if limit is not None and now - last_progress >= limit:
                raise common.SnapshotError(f"{said} made no measurable progress for {limit:g}s and was killed (stalled?)")
            if wall is not None and now >= start + wall:
                raise common.SnapshotError(f"{said} did not finish within {wall:g}s and was killed" + _TIMEOUT_HINT)
    try:
        done: "subprocess.CompletedProcess[Any]" = child.result()
    except children.InputNotGiven as exc:
        raise common.SnapshotError(f"git {' '.join(cmd[1:])}: {exc}") from exc
    if live_stderr:
        done.stderr = done.stderr.decode("utf-8", "surrogateescape").replace("\r\n", "\n")
        done.stderr_echoed = True          # type: ignore[attr-defined]  # its stderr was written line by line as it came: a caller must not write it again
    return done


def _echo(line: bytes) -> None:
    sys.stderr.write(line.decode("utf-8", "surrogateescape").replace("\r\n", "\n"))    # the tap under --json; the term otherwise
    sys.stderr.flush()


def _as_text(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
    """:func:`_spawn` for a caller that wants str.  Never ``text=True`` on the pipe itself: Python's text mode turns a
    carriage return into a newline, and a carriage return is a legal byte of a file name, so ``ls-files -z`` named a
    file that is not there and the snapshot left it out, or kept its old content, and said nothing (W339)."""
    kwargs.pop("text")
    encoding = kwargs.pop("encoding", None) or "utf-8"
    errors = kwargs.pop("errors", None) or "strict"
    if kwargs.get("input") is not None:
        kwargs["input"] = kwargs["input"].encode(encoding, errors)
    done = _spawn(cmd, **kwargs)
    if isinstance(done.stdout, bytes):
        done.stdout = done.stdout.decode(encoding, errors)
    if isinstance(done.stderr, bytes):          # messages, not names: the line ends are made plain
        done.stderr = done.stderr.decode(encoding, errors).replace("\r\n", "\n")
    return done


#: Variables git uses to pick the repository it operates on; a run launched from
#: a hook or CI step inherits them, and they override --git-dir.  A copy of
#: ``git_remote_seafile.git_util._GIT_REPO_ENV_VARS`` (this file must run
#: without the package installed); tests/test_git_util.py fails if they differ.
_REPO_ENV_VARS = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_NAMESPACE",
    "GIT_PREFIX", "GIT_CEILING_DIRECTORIES", "GIT_IMPLICIT_WORK_TREE",
)


#: What the machine's git configuration must not decide for a vault or for a read of the source:
#: a global hook ran in the source and could fail every run, ``core.ignoreStat`` left edits out for
#: good, a global fsmonitor started daemons inside the source (review r55).
#: ``core.fsmonitor`` is empty, not "false": git before 2.36 would run a hook command of that name.
_PINNED_GIT_CONFIG = (
    ("core.hooksPath", git_util.NO_HOOKS),
    ("core.fsmonitor", ""), ("core.untrackedCache", "false"),
    ("core.ignoreStat", "false"), ("core.checkStat", "default"),
    ("core.trustctime", "true"),          # off, a rewrite of the same size that kept its time was never read again (W373)
    ("core.splitIndex", "false"), ("index.skipHash", "false"),
    # git tidies a repository after a fetch, since 2.54 after nearly every one, in a process of its own that goes on when the fetch has ended: it removed folders of the
    # object store under the next command (W536).  Here the fetch waits for it.
    ("maintenance.autoDetach", "false"), ("gc.autoDetach", "false"),
    # a signed push the helper cannot take, a file of orders that is not there, and no reading of a repository on this computer: each stopped every snapshot
    ("push.gpgSign", "false"), ("diff.orderFile", "/dev/null"), ("protocol.file.allow", "always"),
)
#: The environment the tool was started in, for the one command that is the user's own: the push of
#: the source repository, whose hooks must run.
_CALLER_ENVIRONMENT: dict[str, str] = {}


def _holds_helper(folder: str) -> bool:
    """Whether git, looking in *folder*, finds a ``git-remote-seafile`` it can run."""
    if not folder:
        return False
    if os.name != "nt":
        return shutil.which("git-remote-seafile", path=folder) is not None
    # Git for Windows runs a script as well as an .exe, and never a .bat, which is what ``which`` would find.
    return any(os.path.isfile(os.path.join(folder.strip('"'), name)) for name in ("git-remote-seafile", "git-remote-seafile.exe"))


def _checkout_scripts() -> str:
    """The launchers of a source checkout, which is where this package may be running from."""
    return str(Path(__file__).resolve().parents[2] / "bin")


def _own_script_folders() -> "Iterator[str]":
    """Where the programs installed with this package can be: beside the one that was started (as uv and pipx link it, then where
    the link leads), a checkout's ``bin``, and the interpreter's own script folders (``python -m``, a venv)."""
    started = os.path.abspath(sys.argv[0]) if sys.argv and sys.argv[0] else ""
    if started:
        yield os.path.dirname(started)
    yield _checkout_scripts()
    if started:
        yield os.path.dirname(os.path.realpath(started))
    if sys.executable:          # not resolved: a venv's python is a link out of the venv
        yield os.path.dirname(os.path.abspath(sys.executable))
    yield sysconfig.get_path("scripts") or ""
    yield sysconfig.get_path("scripts", f"{os.name}_user") or ""


def path_with_helper(path: str) -> str:
    """*path*, with the folder of this installation's own ``git-remote-seafile`` after it when no folder of it has one.

    git finds a remote helper on ``PATH`` alone, and so does git-lfs its transfer agent.  A scheduler's ``PATH`` (cron: ``/usr/bin:/bin``)
    does not name the folder uv, pipx or a venv put the programs in, so a job that named this tool in full still failed with
    "'remote-seafile' is not a git command", every night.  Last, so that nothing else in that folder (a venv's ``python``) hides a program of the user's.
    """
    if any(_holds_helper(folder) for folder in path.split(os.pathsep)):
        return path
    for folder in _own_script_folders():
        if _holds_helper(folder):
            return f"{path or os.defpath}{os.pathsep}{folder}"
    return path


@contextlib.contextmanager
def pinned_git_environment() -> "Iterator[None]":
    """Every child of a run -- git, and the remote helper's git -- sees the pinned settings, a ``PATH`` the remote
    helper is on, and no replace refs or graft file, either of which would narrow what history is read."""
    saved = dict(os.environ)
    _CALLER_ENVIRONMENT.clear()
    before = {**saved, **{name: value or "" for name, value in STARTED_WITH.items()}}
    _CALLER_ENVIRONMENT.update(before, PATH=path_with_helper(before.get("PATH", "")))
    for name in (name for name, value in STARTED_WITH.items() if value is None):
        _CALLER_ENVIRONMENT.pop(name, None)
    pinned = " ".join(git_util.sq_quote(f"{key}={value}") for key, value in _PINNED_GIT_CONFIG)
    # Last wins, so these follow whatever the caller passed with ``git -c``.
    os.environ["GIT_CONFIG_PARAMETERS"] = " ".join(filter(None, [saved.get("GIT_CONFIG_PARAMETERS"), pinned]))
    os.environ["GIT_NO_REPLACE_OBJECTS"] = "1"
    os.environ["PATH"] = path_with_helper(saved.get("PATH", ""))
    for var in ("GIT_GRAFT_FILE", "GIT_SHALLOW_FILE", "GIT_REPLACE_REF_BASE", "GIT_ICASE_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ATTR_SOURCE", "GIT_CONFIG"):
        os.environ.pop(var, None)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


#: stale ``.git`` pointers already warned about, so that one is said once a run
_STALE_POINTERS_SAID: set[str] = set()


def _mode_at(path: Path) -> int:
    """``st_mode`` of *path*, 0 when nothing is there.  Anything else raises: ``Path.is_file`` answers False for it on Python 3.14,
    and "cannot look" is not "nothing there"."""
    from . import payload_restore          # which imports this module
    try:
        if os.name == "nt":          # the long-path form takes ".." literally, so it goes first
            path = payload_restore.extended_path(Path(os.path.abspath(path)))
        return os.stat(payload_restore.extended_path(path)).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return 0


def _is_git_folder(folder: Path) -> bool:
    return stat.S_ISREG(_mode_at(folder / "HEAD")) and stat.S_ISDIR(_mode_at(folder / "objects")) and stat.S_ISDIR(_mode_at(folder / "refs"))


def repository_at(path: Path) -> bool:
    """Would git find a repository at *path* or above it?  Asked of the folders, so that git's refusal to read one is not taken for there being none.

    As git looks: a ``.git`` pointer file ends the search (at a repository only if what it names is one: a stale pointer is none, and is said),
    and so does a filesystem boundary (not on Windows, where git reports no device numbers and so crosses it).  What cannot be looked at counts
    as there: git is asked, and what git cannot read stops the run.
    """
    try:
        path = Path(os.path.abspath(path))
        device = path.stat().st_dev
        cross = os.environ.get("GIT_DISCOVERY_ACROSS_FILESYSTEM", "").strip().lower() not in ("", "0", "false", "no", "off")
        for folder in (path, *path.parents):
            if os.name != "nt" and folder.stat().st_dev != device and not cross:
                return False
            dot = folder / ".git"
            if stat.S_ISREG(_mode_at(dot)):
                text = dot.read_text(encoding="utf-8", errors="surrogateescape").strip()
                target = text[len("gitdir:"):].strip() if text.startswith("gitdir:") else ""
                if target and stat.S_ISREG(_mode_at(folder / target / "HEAD")):
                    return True
                if str(dot) not in _STALE_POINTERS_SAID:
                    _STALE_POINTERS_SAID.add(str(dot))
                    print(f"Warning: {dot} names no repository that is there, so what it tracked and its remotes are not known to this run", file=sys.stderr)
                return False
            if stat.S_ISREG(_mode_at(dot / "HEAD")) or _is_git_folder(folder):
                return True
    except OSError:
        return True
    return False


def ask_repository(path: Path, args: list[str], *, no: "tuple[int, ...]" = (), of_the_work_tree: bool = False, only_here: bool = False) -> "str | None":
    """Ask the repository at (or above) *path*; *only_here*: never one above.  Its answer; ``None`` when there is no repository, or git gives its own "no" (an exit code in *no*).

    Anything else is "could not tell" and stops the run: an empty answer here once let a vault be pushed to the code remote of a source git
    refused to read (another account's folder, a disk that records no owner), with the files ``.gitignore`` keeps out of it.
    """
    if not path.is_dir() or not repository_at(path):
        return None
    if only_here:          # not GIT_CEILING_DIRECTORIES: a list, which a folder with a colon in its name breaks
        below = _run(["git", "-C", str(path), "rev-parse", "--show-prefix"], text=True, encoding="utf-8", errors="surrogateescape", stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if below.returncode == 0 and str(below.stdout).strip("\r\n"):
            raise common.SnapshotError(f"git could not read the repository at {path} (it answers for the one around it): look at its .git, and make `git -C <that folder> status` work")
    proc = _run(["git", "-C", str(path), *args], text=True, encoding="utf-8", errors="surrogateescape", stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode == 0:
        return str(proc.stdout)
    if proc.returncode in no:
        return None
    if of_the_work_tree:          # a bare repository, or a folder inside one, was read fine: it has no work tree to ask about
        inside = _run(["git", "-C", str(path), "rev-parse", "--is-inside-work-tree"], text=True, encoding="utf-8", errors="surrogateescape", stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if inside.returncode == 0 and str(inside.stdout).strip() == "false":
            return None
    said = " ".join((proc.stderr or "").split())[:600]
    raise common.SnapshotError(f"git could not read the repository at {path}: {said or f'exit {proc.returncode}'}. What it says decides what may be pushed and what is left out, "
                               "so the run stops; make `git -C <that folder> status` work, then run again")


def _refuse_ignored_paths(stderr: "str | None") -> None:
    """``update-index`` leaves out a path git will not store (``git~1``, ``.git.``), says so on stderr and exits 0: the file was missing from the snapshot and the run succeeded (W372)."""
    ignored = [line[len("Ignoring path "):] for line in git_util.lines(stderr or "") if line.startswith("Ignoring path ")]
    if ignored:
        raise common.SnapshotError(
            f"git will not store {len(ignored)} path(s), so no snapshot is made without them:\n  " + "\n  ".join(ignored[:10])
            + (f"\n  ... and {len(ignored) - 10} more" if len(ignored) > 10 else "")
            + "\nRename them, or leave them out on purpose with --exclude.")


def config_said(git_dir: Path, work_tree: "Path | None", args: list[str], *, cwd: "Path | None" = None) -> str:
    """What ``git config ARGS`` prints: ``""`` **only** when the setting is not there (git's exit 1).  A config git could not read is not an unset setting."""
    proc = git(git_dir, work_tree, ["config", *args], cwd=cwd or work_tree or git_dir, check=False)
    if proc.returncode not in (0, 1):
        raise common.SnapshotError(f"the git configuration of {git_dir} could not be read: {(proc.stderr or '').strip()}")
    return proc.stdout if proc.returncode == 0 else ""


def holds(git_dir: Path, rev: str, path: str) -> bool:
    """Whether *rev* holds the file *path*; raises when git cannot say."""
    listed = _run(["git", *git_util.inside(git_dir), "ls-tree", "-z", "--full-tree", rev, "--", path], stdout=subprocess.PIPE, stderr=subprocess.PIPE)          # empty means no such file; a failure is not that
    if listed.returncode != 0:
        raise common.SnapshotError(f"could not list '{rev}' in {git_dir} (rc={listed.returncode})\n{listed.stderr.decode('utf-8', errors='replace').strip()}")
    return bool(listed.stdout)


def _damaged(git_dir: Path, rev: str, path: str, said: str) -> common.SnapshotError:
    return common.SnapshotError(f"{path} of {rev[:12]} is there and git could not read it: the repository in {git_dir} may be damaged ('git fsck' says what)\n{said.strip()}".strip())


def answer_in(git_dir: Path, args: "list[str]", input_bytes: "bytes | None" = None) -> "tuple[bytes, bytes, int]":
    """``git_util.run_git`` for the repository *git_dir*: what the shared readers (``payload2``) take, and judge the exit code of."""
    done = _run(["git", *git_util.inside(git_dir), *args], input=input_bytes, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return done.stdout, done.stderr, done.returncode


def read_file(git_dir: Path, rev: str, path: str) -> "bytes | None":
    """The bytes of *path* in *rev*; ``None`` when *rev* holds no such file, and an error when git cannot say or cannot read it.

    The one reader of a file of a snapshot: "it has none" and "git failed" lead to different actions, and each of six readers had to remember that for itself."""
    if not holds(git_dir, rev, path):          # asked first: most snapshots have none of what is asked for, and then it is one process
        return None
    shown = _run(["git", *git_util.inside(git_dir), "show", f"{rev}:{path}"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if shown.returncode != 0:
        raise _damaged(git_dir, rev, path, shown.stderr.decode("utf-8", errors="replace"))
    return shown.stdout


def lock_hint(said: str) -> str:
    """What to do about a lock file of git that git itself, killed, left in the vault: of the index, a branch, ``HEAD`` or the settings (W653).  Git names the
    settings file, not its lock."""
    found = re.search(r"Unable to create '(.+\.lock)': File exists|could not lock config file (.+): File exists", said)
    if not found:
        return ""
    return (f"\nA git process left its lock behind (the earlier run was probably killed). If no git process is running on this vault, delete the file "
            f"{found.group(1) or found.group(2) + '.lock'} and run again; the vault itself is not damaged.")


def git(
    git_dir: Path,
    work_tree: Path | None,
    args: list[str],
    *,
    cwd: Path,
    check: bool = True,
    stdin: str | None = None,
    status: str | None = None,
    measure_dir: Path | None = None,
    live_stderr: bool = False,
    stall_limit: "float | None | _UnsetStall" = _UNSET_STALL,
    expect_bytes: int = 0,
    extra_env: "dict[str, str] | None" = None,
) -> subprocess.CompletedProcess[str]:
    """Run git against an explicit --git-dir/--work-tree pair.

    Passing both explicitly is what keeps this out of the source repository's
    own ``.git``: git never consults it, and never writes to it -- but
    ``--git-dir`` alone does not guarantee that.  A run launched from a git
    hook, alias, or CI step inherits ``GIT_INDEX_FILE``/``GIT_DIR`` in the
    environment, and ``GIT_INDEX_FILE`` has *no* command-line override: index
    operations would go to the caller's index, writing the whole tree
    (ignored files included) into whatever repository launched us.  The
    library's own ``clean_git_env`` exists for exactly this and gc.py uses
    it; the snapshot tool does the same scrubbing here.

    ``GIT_TERMINAL_PROMPT=0`` plus a detached stdin turn a credential prompt
    under a scheduler into a fast, clean failure instead of a hang holding
    the vault lock.

    ``status``/``measure_dir``/``stall_limit`` are passed to :func:`_run` for
    steps that run long enough to look dead (staging, pushing, restoring).  With
    ``live_stderr`` the child's stderr is echoed line-by-line through Python's
    ``sys.stderr`` as it arrives, so a push shows git's and the remote helper's
    own output when it happens *and* the run-report tap sees it -- an inherited
    file descriptor did the first and silently skipped the second.
    """
    cmd = ["git", f"--git-dir={git_dir}"]
    if work_tree is not None:
        cmd.append(f"--work-tree={work_tree}")
    cmd.extend(args)
    env = dict(os.environ)
    for var in _REPO_ENV_VARS:
        env.pop(var, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.update(extra_env or {})
    # Every path this tool hands git is meant literally.  Without this, the
    # entries fed through `--pathspec-from-file` are *pathspecs*: a file named
    # `a[b].txt` also matches an unrelated `ab.txt` and both get staged, and a
    # name that reads as magic (`*.log`, `:x`) can make `git add` fail outright
    # rather than stage the file.  The exclude pre-filter has already decided
    # exactly which paths may be staged, so glob semantics can only add
    # mistakes -- and a mistake here means an excluded file's bytes reaching the
    # vault, which is the one thing the pre-filter exists to prevent.
    env["GIT_LITERAL_PATHSPECS"] = "1"
    # Two guards read git's English stderr (an unreadable directory, an index
    # lock).  git translates its messages, so under another locale those
    # matches would silently stop firing -- the very hole they close.  LC_ALL
    # outranks LC_MESSAGES, so it is overridden only when the user set it.
    env["LANGUAGE"] = "C"
    env["LC_MESSAGES"] = "C"
    if "LC_ALL" in env:
        env["LC_ALL"] = "C"
    # A child that runs the remote helper (push, fetch, clone) inherits the
    # helper's own per-command ceiling, which defaults to 300 s and is meant for
    # an interactive `git push`.  This tool's no-progress watchdog is the guard
    # for long steps, so the helper's wall-clock ceiling is lifted to the same
    # horizon -- unless the user set one, which always wins: the variable, or the same key the
    # helper reads from the system or global git config (the helper reads the variable first,
    # so injecting here lowered a machine owner's ``seafile.gittimeout 7200`` to 1800 inside
    # every snapshot run; review 9fe723f, fable-G11.1).
    if "SEAFILE_GIT_TIMEOUT" not in env and not _owner_set_git_timeout():
        env["SEAFILE_GIT_TIMEOUT"] = str(max(1, int(_stall_limit_from_env())))
    proc = _run(
        cmd,
        cwd=str(cwd),
        env=env,
        deleter=git_dir / DELETER if args[:1] and args[0] in _DELETES_OBJECTS else None,
        text=True,
        encoding="utf-8",
        # Not "replace": a file name that is not UTF-8 (legal on POSIX) came
        # back from `ls-files` as U+FFFD, and the exclude pass and the
        # pathspec file then named a path that does not exist -- `git add`
        # stopped with "did not match any files" (reproduced in Debian with
        # `bad_\xff.txt` and `--exclude`).  surrogateescape round-trips the
        # raw bytes through str and back to git's stdin unchanged.
        errors="surrogateescape",
        input=stdin,
        stdin=subprocess.DEVNULL if stdin is None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        status=status,
        measure_dir=measure_dir,
        stall_limit=stall_limit,
        expect_bytes=expect_bytes,
        live_stderr=live_stderr,
    )
    if args[:1] == ["update-index"]:
        _refuse_ignored_paths(proc.stderr)
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        hint = lock_hint(detail)
        if re.search(r"index file (smaller than expected|corrupt)|bad (index file sha1 signature|signature 0x)|unknown index entry format", detail):
            hint = "\nThe vault's index is damaged; the snapshots are not. Run the command again with --rebuild-index: it makes a new one and reads every git-stored file again."
        if args[:1] == ["write-tree"] and "invalid object" in detail:          # every later run failed the same way, and no word said what helps (W756)
            hint = "\nThe vault has lost an object that its index names. Run the command again with --rebuild-index: it makes a new index and reads every git-stored file again."
        if "unstable object source data" in detail:
            hint = (
                "\nA file was rewritten while git was reading it (git does not say which). "
                "Nothing was snapshotted; run again. If it keeps happening, something is "
                "writing to the tree all the time (a database, a log): --exclude it."
            )
        # The same race as above, caught by a different check: the file shrank
        # (or was replaced) between git's stat and its read.  Unlike the
        # "unstable" message this one names the file, and it was seen 27 minutes
        # into staging a 222,000-file tree, so the hint says what was lost.
        short = re.search(r"short read while indexing (.+)", detail)
        if short:
            hint = (
                f"\n{short.group(1).strip()} changed while git was reading it. Nothing was "
                "snapshotted and this staging pass is not kept, so a long run starts over; "
                "objects already written are reused, which makes the next pass faster. "
                "If that file is always being written (a scratch file, a log, a database), "
                "--exclude it, or run when the tool that writes it is stopped."
            )
        # A file git could not open (on Windows one that another program holds open without sharing: a mail store, a password database, a SQLite file; on
        # Linux one nobody may read).  The sibling cases say what to do (an unreadable folder, ``sfblob put``'s hint): so does this (round 11b, Opus B3; class AB).
        unopened = re.search(r"(?:unable to index file '|Unable to process path )(.+?)'?$", detail, re.M)          # ``add`` and ``update-index``
        if unopened and not short and "unstable object source data" not in detail and re.search(r"open\(.*\): (Permission denied|Device or resource busy|Text file busy)", detail):
            hint = (
                f"\n{unopened.group(1)} could not be opened: another program may hold it open, or this account may not read it. Nothing was snapshotted. "
                f"Close what holds it and run again, or leave it out on purpose with --exclude '{unopened.group(1)}'."
            )
        if unopened and re.search(r"open\(.*\): Function not implemented", detail):          # a link made by WSL on an NTFS folder (W405)
            hint = (f"\n{unopened.group(1)} is a link Windows cannot read (WSL makes such links on NTFS folders). Nothing was snapshotted. "
                    f"Leave it out with --exclude '{unopened.group(1)}', or snapshot from WSL.")
        raise common.SnapshotError(
            f"git {' '.join(args)} failed (rc={proc.returncode})\n{detail}{hint}"
        )
    return proc
