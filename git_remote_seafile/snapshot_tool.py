#!/usr/bin/env python3
# GENERATED FILE -- do not edit.  The source is tools/_snapshot/*.py;
# run `python tools/build_snapshot.py` after changing it.
"""Snapshot a working tree -- including gitignored files -- into a Seafile remote.

Why this exists
===============
``git push`` transfers *commits*.  Anything matched by ``.gitignore`` never
enters a commit, so no remote helper -- this project's included -- can carry it.

The obvious workaround is "rename ``.gitignore`` away, ``git add .``, push,
rename it back".  That is both unnecessary and unsafe:

* **Unnecessary.**  Renaming tracks nothing.  Ignored files merely become
  *visible* as untracked; you still have to ``git add`` them.  ``git add -f``
  stages ignored files directly, with no rename at all.
* **Unsafe.**  It mutates user-visible state -- the working tree *and* the
  repository's own index -- for the duration of the run.  A crash, a Ctrl-C, or
  a concurrent editor/IDE leaves the repository with no ``.gitignore`` and a
  fully-staged index.  There is no way to make that atomic, because the
  intermediate state is on disk and observable.

What this does instead
======================
A **vault**: a separate Git repository whose ``--work-tree`` points at your
source directory.  It records a full snapshot -- ignored files included -- as
ordinary commits and pushes them to Seafile::

    source dir  --(--work-tree)-->  vault repo  --git push-->  seafile://...
    (untouched)                     own .git, own index

Nothing in the source directory is modified: not ``.gitignore``, not ``.git``,
not the index.  Your code repository stays small, so ``git clone`` on a second
machine stays fast -- the snapshot never enters its history.

Atomicity
=========
* The snapshot is built in the vault's **own index**.  An interrupted run leaves
  at worst a stale index, which the next run overwrites.  The source is never at
  risk, because it is only ever read.
* The branch moves via ``git update-ref`` with an **expected old value**, so a
  concurrent snapshot loses loudly instead of silently clobbering.
* A vault-local lock file keeps two runs from interleaving.  It records the
  holding host and pid, so a lock left behind by a killed run is reclaimed
  automatically once that process is gone -- but only on the *same* host, since
  a pid from another machine means nothing here.
* The push is a single ref update, guarded by the helper's distributed lease.
* A **failed push rolls the local branch back** to what the remote actually has,
  so the vault never claims a snapshot the remote never took.  Without this, a
  rejected push left the branch advanced and every later run re-pushed the same
  doomed commit.

Updates
=======
Each run is a commit on top of the previous one, so the vault is a linear chain
of snapshots.  Only changed blobs are uploaded: Git is content-addressed, so a
snapshot that changed one file in a 486 KB tree pushed 31 KB, and a snapshot
that changed nothing pushes nothing at all (no commit is created).  The vault's
index keeps a stat cache, so unchanged files are not re-hashed either.

Several machines
================
When ``--remote`` is given the remote tip is fetched **before** the snapshot is
built, and the new commit is based on that tip, so several machines can append
to one shared vault.  A machine that is behind fast-forwards first; one that is
ahead (snapshots taken offline) simply pushes.  If the two have genuinely
diverged the run stops with an explanation and no changes -- pass
``--reset-to-remote`` to adopt the remote chain deliberately.  A push that loses
a race with another machine is re-parented on the new tip and retried once.

Because it is ordinary Git history, "roll back to last Tuesday" is ``git show``,
``git diff``, or a checkout of an older commit -- not a restore from a
proprietary archive format.

Restoring
=========
::

    python tools/seafile_snapshot.py --restore \
        --remote seafile://code/myproject-vault \
        --into C:/restore/myproject

    # any revision works -- e.g. roll back three snapshots
    ... --ref snapshot~3

The snapshot holds the *whole* tree, tracked files included, so this one command
reconstitutes the working directory.  Clone the code repository separately only
if you want its branches and history.

Every restore re-hashes the checked-out files against the snapshot's blobs and
fails loudly on any difference.  The check is byte-level on purpose: on a mangled
checkout ``git status`` reports a clean tree and a plain ``git hash-object``
matches, because both normalise the difference away.  Add ``--verify`` to run
``git fsck`` over the clone as well.

Do **not** simply ``git clone`` the vault and check out.  On Windows the clone
inherits ``core.autocrlf=true`` from Git for Windows' system config, and the
vault's ``info/attributes`` -- the thing that makes it byte-exact -- is not
carried by a clone, while the source's own ``.gitattributes`` is.  The result is
a restore with LF rewritten to CRLF.  ``--restore`` applies the byte-exact
settings to the clone *before* checking out, so the files match the originals.

Usage
=====
::

    # the whole thing, from inside the project -- no arguments at all
    cd C:/code/myproject
    python tools/seafile_snapshot.py

    # what that run would do: nothing is pushed, the branch does not move, and
    # the remembered settings are left alone -- but the vault is initialised if
    # missing and the snapshot is built into its index, so the diff is real
    python tools/seafile_snapshot.py --dry-run

    # the same, said explicitly
    python tools/seafile_snapshot.py --source C:/code/myproject \
        --vault C:/code/myproject-vault \
        --remote seafile://code/myproject-vault

    # also push the code repo itself first, in one command
    python tools/seafile_snapshot.py --code-remote origin

Defaults
========
Every option has one, so a bare run is a complete run.  They are resolved most
specific first:

1. **the flag you passed** -- always wins;
2. **what the vault remembered** from its last run (its own git config, under
   ``snapshot.*``);
3. **the source repository** -- a single ``seafile://`` remote names the vault's
   destination (``seafile://code/app`` -> ``seafile://code/app-vault``);
4. **the current directory** for the source, ``'<source>-vault'`` for the vault.

A snapshot is of a whole repository, as ``git push`` is.  Run from a subfolder
of a git repository, the source becomes the repository root (with a note); an
explicit ``--source`` that is a subfolder is refused, naming the root.

So the first run is the only one that needs an argument, and every explicit flag
is written back to the vault for next time.  ``--no-push`` overrides the
remembered or derived remote *for that run* -- it pushes nothing (the vault and
the code repo alike) and leaves the vault's memory alone, so a one-off local run
does not unhook a scheduled job; ``--dry-run`` previews the run (the vault is
initialised if missing and the snapshot is built into its index) without moving
the branch, pushing, or touching the remembered settings.

The recommended exclusions are **never applied silently**.  A snapshot is a
backup, and the one failure that cannot be forgiven is a backup that quietly
omitted the file that mattered -- ``node_modules`` is reproducible, ``.env`` is
not, and this tool cannot tell them apart.  It captures everything, then points
at the reproducible bulk it noticed::

    --exclude node_modules --exclude venv --exclude .venv \
    --exclude __pycache__ --exclude '*.pyc' --exclude dist --exclude build

``--default-excludes`` adds exactly that set.  A pattern with no slash matches
that name at *any* depth, so ``--exclude node_modules`` also drops
``packages/*/node_modules``.  Quote a wildcard so your own shell does not expand
it first.

Secrets
=======
This tool will happily back up ``.env``, keys and credentials -- that is what a
*full* backup means -- and Git history is permanent.  A run therefore lists
the captured paths that look like credentials the first time, and again whenever
that set changes, so the choice of remote is made with that in view.  Push the vault to a library only you can read; never point
the vault at a public remote.

A snapshot contains exactly the files ``.gitignore`` keeps *out* of the code
repository, so ``--remote`` is refused when it names a place the source
repository already pushes to -- ``--allow-shared-remote`` overrides that
deliberately.

Guarding against mistakes
==========================
The failures this tool can cause are quiet ones, so it refuses rather than
guesses wherever a guess would be silent:

* **A vault belongs to one source.**  It records the source directory it first
  saw, and refuses a run pointing a *different* tree at it -- mixing two trees
  into one linear chain of snapshots is not something a later reader could undo.
* **Neither the source nor the vault may live in a Seafile-synced folder** --
  the sync client rewrites files underneath it and competes with git for every
  path, which is the exact problem this tool exists to avoid.  Checked at
  startup, before anything is written.  Two states make a containing library
  harmless and are let through with an explanatory note: its auto sync is
  disabled in the client, or the path is covered by that library's
  seafile-ignore.txt.  ``--allow-synced`` overrides every remaining refusal.
* **``--code-remote`` must name a real remote** of the source, so a typo fails
  before the snapshot instead of after it.
* **Flags that would be ignored are errors, not no-ops.**  ``--ref`` without
  ``--restore`` is the sharp one: a run meant to restore an *old* snapshot would
  otherwise quietly take a *new* one.
* **``--no-push`` and ``--remote`` together** are contradictory and refused.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import fnmatch
import hashlib
import json
import os
import random
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import zlib
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, NamedTuple, TypedDict

DEFAULT_BRANCH = "snapshot"

#: How old an unparseable lock file must be before it is reclaimed: a live run
#: writes its identity immediately after creating the file, so a fresh one may
#: simply be mid-write.
_UNPARSEABLE_LOCK_GRACE_SECONDS = 30.0

RECOMMENDED_EXCLUDES = (
    "node_modules",
    "venv",
    ".venv",
    "__pycache__",
    "*.pyc",
    "dist",
    "build",
)

# Settings a run remembers in the vault, so a bare re-run repeats the last one.
# ``source`` is recorded too, and a mismatch is refused (``remembered_settings``)
# -- the vault names, and belongs to, exactly one source directory.
_REMEMBERED_KEYS = ("source", "remote", "coderemote", "excludes", "branch")


class SnapshotError(RuntimeError):
    """A failure the operator can act on."""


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
    line = f"still {status} ... {_fmt_elapsed(elapsed)}"
    if measure_dir is not None and growth > 0:
        detail = f"{human_bytes(growth)} written to {measure_dir.name}"
        if expect_bytes > growth:
            rate = growth / max(elapsed, 1e-9)
            detail += (f"; up to about {human_bytes(expect_bytes)} expected, at most "
                       f"{_fmt_elapsed((expect_bytes - growth) / rate)} left")
        line += f" ({detail})"
    return line


def _kill_tree(proc: "subprocess.Popen[Any]") -> None:
    """Kill *proc* and, where the platform lets us, what it started.

    ``git push`` spawns the remote helper, which holds the pipes open; killing
    only the parent would leave ``communicate`` waiting on a child nobody can
    see.  Windows has ``taskkill /T``; elsewhere the parent is killed and the
    pipe drain below is bounded.
    """
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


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
_MANIFEST_TEXT: dict[tuple[str, str], "tuple[int, str]"] = {}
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
                probe = subprocess.run(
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


def _feed(proc: "subprocess.Popen[Any]", data: Any) -> "Callable[[], None]":
    """Write *data* to the child's stdin from a thread and close it.  Call the answer once the child has ended.

    Not through ``communicate`` where the wait is retried: on Linux and macOS what its first call had not
    written was never written, and the child waited for ever.  Input not written to the end raises.
    """
    pipe: Any = proc.stdin
    proc.stdin = None
    if pipe is None:
        return lambda: None
    if isinstance(data, str):  # here and not in the thread: a name that cannot be encoded is an error
        try:
            data = data.replace("\n", os.linesep).encode(pipe.encoding, pipe.errors)
        except ValueError:
            proc.kill()
            raise
    failed: "list[Exception]" = []

    def write() -> None:
        try:
            with pipe:
                getattr(pipe, "buffer", pipe).write(data or b"")
        except (OSError, ValueError, MemoryError) as exc:  # EPIPE, EINVAL: the child ended first
            if getattr(exc, "errno", None) not in (errno.EPIPE, errno.EINVAL):
                failed.append(exc)

    thread = threading.Thread(target=write, daemon=True)
    thread.start()

    def finish() -> None:
        thread.join(timeout=10)
        if failed:
            raise SnapshotError(f"the input of a git command could not be written to the end ({failed[0]})")

    return finish


def _run(
    cmd: list[str],
    *,
    status: str | None = None,
    measure_dir: Path | None = None,
    stall_limit: "float | None | _UnsetStall" = _UNSET_STALL,
    expect_bytes: int = 0,
    live_stderr: bool = False,
    **kwargs: Any,
) -> subprocess.CompletedProcess[Any]:
    """``subprocess.run`` for git, failing as a ``SnapshotError`` when it hangs.

    Without ``status`` this is a plain run bounded by ``GIT_TIMEOUT``.

    With ``status`` the child runs under a *no-progress* watchdog instead of a
    wall-clock one, driven from this thread by retrying
    ``communicate(timeout=STATUS_INTERVAL)`` -- which keeps stdout and stderr
    intact across the timeouts, but not stdin (see :func:`_feed`).  Each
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
    returns; it is not a daemon and never outlives the child.
    """
    if cmd and cmd[0] == "git" and kwargs.get("env") is None:
        # The raw ``_run(["git", "-C", ...])`` calls did not scrub an inherited GIT_DIR (a hook of
        # a linked worktree sets an absolute one), so they operated on the caller's repository:
        # ``git()`` always did (review c305b0a, fable-S1-1).
        kwargs["env"] = {k: v for k, v in os.environ.items() if k not in _REPO_ENV_VARS}
    sub = _git_subcommand(cmd)
    if sub is not None and sub not in _READS_NO_REF:
        _TIP_READS.clear()
    if live_stderr:
        return _run_live(
            cmd, status=status, measure_dir=measure_dir, stall_limit=stall_limit,
            expect_bytes=expect_bytes, **kwargs,
        )
    if status is None:
        limit_s = git_timeout()
        kwargs.setdefault("timeout", limit_s)
        try:
            return subprocess.run(cmd, **kwargs)
        except subprocess.TimeoutExpired:
            raise SnapshotError(
                f"git {' '.join(cmd[1:])} did not finish within {limit_s:g}s and was killed"
                + _TIMEOUT_HINT
            ) from None

    # isinstance, not ``is``: mypy narrows the union on the former, and the
    # sentinel's type is as good a discriminator as its identity.
    limit = _stall_limit_from_env() if isinstance(stall_limit, _UnsetStall) else stall_limit

    stdin_data = kwargs.pop("input", None)
    if stdin_data is not None and kwargs.get("stdin") != subprocess.PIPE:
        # communicate() can only feed a pipe we opened ourselves.
        kwargs["stdin"] = subprocess.PIPE
    kwargs.pop("timeout", None)
    proc = subprocess.Popen(cmd, **kwargs)
    fed = _feed(proc, stdin_data)

    baseline = _dir_size(measure_dir) if measure_dir is not None else 0
    start = last_progress = time.monotonic()
    last_seen = 0
    while True:
        try:
            out, err = proc.communicate(timeout=STATUS_INTERVAL)
            break
        except subprocess.TimeoutExpired:
            pass
        now = time.monotonic()
        growth = max(0, _dir_size(measure_dir) - baseline) if measure_dir is not None else 0
        if growth > last_seen:
            last_seen, last_progress = growth, now
        line = _status_line(status, now - start, growth, measure_dir, expect_bytes)
        sys.stderr.write(line + "\n")
        sys.stderr.flush()
        if limit is not None and now - last_progress >= limit:
            _kill_tree(proc)
            try:
                proc.communicate(timeout=5)
            except (subprocess.TimeoutExpired, OSError, ValueError):
                pass
            raise SnapshotError(
                f"git {' '.join(cmd[1:])} made no measurable progress for "
                f"{limit:g}s and was killed (stalled?)"
            ) from None
    fed()
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def _run_live(
    cmd: list[str],
    *,
    status: str | None,
    measure_dir: Path | None,
    stall_limit: "float | None | _UnsetStall",
    expect_bytes: int,
    **kwargs: Any,
) -> subprocess.CompletedProcess[Any]:
    """A run whose stderr is echoed line-by-line through ``sys.stderr``.

    Same watchdog contract as the status loop above (wall-clock ``GIT_TIMEOUT``
    when there is nothing to measure, no-progress stall kill when there is),
    but the wait is a poll loop because the stderr pipe belongs to the reader
    thread -- ``communicate`` would race it for the same pipe.
    """
    limit = _stall_limit_from_env() if isinstance(stall_limit, _UnsetStall) else stall_limit
    wall = None if limit is not None or status is not None else git_timeout()

    stdin_data = kwargs.pop("input", None)
    if stdin_data is not None and kwargs.get("stdin") != subprocess.PIPE:
        kwargs["stdin"] = subprocess.PIPE
    kwargs.pop("timeout", None)
    kwargs["stderr"] = subprocess.PIPE
    kwargs.setdefault("stdout", subprocess.PIPE)
    proc = subprocess.Popen(cmd, **kwargs)
    collected: list[str] = []

    def _pump() -> None:
        try:
            for raw in proc.stderr:      # type: ignore[union-attr]
                collected.append(raw)
                sys.stderr.write(raw)    # the tap under --json; the term otherwise
                sys.stderr.flush()
        except (OSError, ValueError):
            pass

    reader = threading.Thread(target=_pump, name="grs-live-stderr")
    reader.start()
    # stdout is read while the child runs, not after it exits: a child that wrote more than the
    # pipe holds (about 64 KiB) before exiting blocked on the write and this loop waited for it
    # forever; ``input=`` was never written either (review 134c8af, gemini-4-hydrogen-E4).
    taken: list[Any] = []

    def _take_stdout() -> None:
        try:
            taken.append(proc.stdout.read())     # type: ignore[union-attr]
        except (OSError, ValueError):
            pass

    side_threads = []
    if proc.stdout is not None:
        side_threads.append(threading.Thread(target=_take_stdout, name="grs-live-stdout"))
    for thread in side_threads:
        thread.start()
    fed = _feed(proc, stdin_data)
    try:
        baseline = _dir_size(measure_dir) if measure_dir is not None else 0
        start = last_progress = time.monotonic()
        last_seen = 0
        next_line = start
        deadline = start + wall if wall is not None else None
        killed = False
        while proc.poll() is None:
            time.sleep(0.5)
            now = time.monotonic()
            growth = max(0, _dir_size(measure_dir) - baseline) if measure_dir is not None else 0
            if growth > last_seen:
                last_seen, last_progress = growth, now
            if status is not None and now >= next_line:
                next_line = now + STATUS_INTERVAL
                line = _status_line(status, now - start, growth, measure_dir, expect_bytes)
                sys.stderr.write(line + "\n")
                sys.stderr.flush()
            if limit is not None and now - last_progress >= limit:
                _kill_tree(proc)
                killed = True
                break
            if deadline is not None and now >= deadline:
                _kill_tree(proc)
                killed = True
                break
        proc.wait()
        reader.join(timeout=10)
        for thread in side_threads:
            thread.join(timeout=10)
        if not killed:
            fed()
        out = taken[0] if taken else (None if proc.stdout is None else "")
        if killed:
            reason = (
                f"made no measurable progress for {limit:g}s and was killed (stalled?)"
                if limit is not None and (deadline is None or now - last_progress >= limit)
                else f"did not finish within {git_timeout():g}s and was killed" + _TIMEOUT_HINT
            )
            raise SnapshotError(f"git {' '.join(cmd[1:])} {reason}") from None
    finally:
        if reader.is_alive():
            reader.join(timeout=5)
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except (OSError, ValueError):
                    pass
    return subprocess.CompletedProcess(cmd, proc.returncode, out, "".join(collected))



#: Variables git uses to pick the repository it operates on; a run launched from
#: a hook or CI step inherits them, and they override --git-dir.  A copy of
#: ``git_remote_seafile.git_util._GIT_REPO_ENV_VARS`` (this file must run
#: without the package installed); tests/test_git_util.py fails if they differ.
_REPO_ENV_VARS = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_NAMESPACE",
    "GIT_PREFIX", "GIT_CEILING_DIRECTORIES",
)


#: What the machine's git configuration must not decide for a vault or for a read of the source:
#: a global hook ran in the source and could fail every run, ``core.ignoreStat`` left edits out for
#: good, a global fsmonitor started daemons inside the source (review r55).
#: ``core.fsmonitor`` is empty, not "false": git before 2.36 would run a hook command of that name.
#: ``core.hooksPath`` is added per run: an empty folder this run owns.  Never "/dev/null": on Windows
#: that is a real path at the root of the drive, where another user could put programs (review r57).
_PINNED_GIT_CONFIG = (
    ("core.fsmonitor", ""), ("core.untrackedCache", "false"),
    ("core.ignoreStat", "false"), ("core.checkStat", "default"),
)
#: The environment the tool was started in, for the one command that is the user's own: the push of
#: the source repository, whose hooks must run.
_CALLER_ENVIRONMENT: dict[str, str] = {}


@contextlib.contextmanager
def pinned_git_environment() -> "Iterator[None]":
    """Every child of a run -- git, and the remote helper's git -- sees the pinned settings and no
    replace refs or graft file, either of which would narrow what history is read."""
    saved = dict(os.environ)
    _CALLER_ENVIRONMENT.clear()
    _CALLER_ENVIRONMENT.update(saved)
    with tempfile.TemporaryDirectory(prefix="grs-no-hooks-", ignore_cleanup_errors=True) as no_hooks:
        settings = (("core.hooksPath", Path(no_hooks).as_posix()), *_PINNED_GIT_CONFIG)
        # Quoted as git's own sq_quote does: a user name with an apostrophe is in the temporary path.
        pinned = " ".join("'" + f"{key}={value}".replace("'", "'\\''") + "'" for key, value in settings)
        # Last wins, so these follow whatever the caller passed with ``git -c``.
        os.environ["GIT_CONFIG_PARAMETERS"] = " ".join(filter(None, [saved.get("GIT_CONFIG_PARAMETERS"), pinned]))
        os.environ["GIT_NO_REPLACE_OBJECTS"] = "1"
        for var in ("GIT_GRAFT_FILE", "GIT_SHALLOW_FILE", "GIT_REPLACE_REF_BASE"):
            os.environ.pop(var, None)
        try:
            yield
        finally:
            os.environ.clear()
            os.environ.update(saved)


def ask_repository(path: Path, args: list[str], *, no: "tuple[int, ...]" = (), of_the_work_tree: bool = False) -> "str | None":
    """Ask the repository at (or above) *path*.  Its answer; ``None`` when there is no repository, or git gives its own "no" (an exit code in *no*).

    Anything else is "could not tell" and stops the run: an empty answer here once let a vault be pushed to the code remote of a source git
    refused to read (another account's folder, a disk that records no owner).
    """
    if not path.is_dir() or not repository_at(path):
        return None
    proc = _run(["git", "-C", str(path), *args], text=True, encoding="utf-8", errors="replace", stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode == 0:
        return str(proc.stdout)
    if proc.returncode in no:
        return None
    if of_the_work_tree:          # a bare repository, or a folder inside one, was read fine: it has no work tree to ask about
        inside = _run(["git", "-C", str(path), "rev-parse", "--is-inside-work-tree"], text=True, encoding="utf-8", errors="replace", stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if inside.returncode == 0 and str(inside.stdout).strip() == "false":
            return None
    said = " ".join((proc.stderr or "").split())[:600]
    raise SnapshotError(f"git could not read the repository at {path}: {said or f'exit {proc.returncode}'}. What it says decides what may be pushed and what is left out, "
                        "so the run stops; make `git -C <that folder> status` work, then run again")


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
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        hint = ""
        if "index.lock" in detail and "exist" in detail:
            hint = (
                "\nA git process left its lock behind (the earlier run was probably killed). "
                "If no git process is running on this vault, delete the lock file named "
                "above and re-run; the vault itself is not damaged."
            )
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
        raise SnapshotError(
            f"git {' '.join(args)} failed (rc={proc.returncode})\n{detail}{hint}"
        )
    return proc


def expand_path(path: Path) -> Path:
    """``path`` with ``~`` and ``~user`` expanded and resolved; an unknown user is a message, not a RuntimeError."""
    try:
        resolved = path.expanduser().resolve()
    except RuntimeError as exc:
        raise SnapshotError(f"cannot expand {path}: {exc}") from exc
    if os.name != "nt":
        return resolved
    # A source typed with the extended-length prefix stayed prefixed: the walks yield plain paths, and
    # ``relpath`` of a plain path from a prefixed root raised ValueError (a traceback; fable-G0.4).  Every
    # stat adds the prefix itself (``extended_path``), so the plain form is the one to carry.
    text, bs = str(resolved), chr(92)
    if text.startswith(bs * 2 + "?" + bs + "UNC" + bs):
        return Path(bs + text[7:])
    if text.startswith(bs * 2 + "?" + bs):
        return Path(text[4:])
    return resolved


def resolve_paths(source: Path, vault: Path) -> tuple[Path, Path]:
    source = expand_path(source)
    vault = expand_path(vault)

    if not source.is_dir():
        raise SnapshotError(f"source directory does not exist: {source}")
    if vault == source:
        raise SnapshotError("vault and source must be different directories")
    if source in vault.parents:
        raise SnapshotError(
            f"vault must live outside the source directory, or the snapshot "
            f"would swallow itself:\n  vault:  {vault}\n  source: {source}"
        )
    if vault in source.parents:
        raise SnapshotError(
            f"source must not live inside the vault:\n"
            f"  source: {source}\n  vault:  {vault}"
        )
    return source, vault


#: How long to wait before the one retry of a `git init` that failed silently.
_INIT_RETRY_SECONDS = 1.0


def ensure_vault(vault: Path, branch: str) -> Path:
    """Create the vault repository if it does not exist yet."""
    git_dir = vault / ".git"
    if git_dir.is_dir():
        return git_dir

    vault.mkdir(parents=True, exist_ok=True)
    for attempt in (1, 2):
        proc = _run(
            ["git", "init", "-q", str(vault)],
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        detail = (proc.stderr or proc.stdout).strip()
        # `git init` is safe to repeat.  Once, under the load of a full test run
        # on Windows, it exited 1 and printed nothing (ROADMAP W7); with nothing
        # said there is nothing to act on, so it is tried again after a pause.
        if proc.returncode == 0 or detail or attempt == 2:
            break
        time.sleep(_INIT_RETRY_SECONDS)
    if proc.returncode != 0:
        raise SnapshotError(
            f"git init failed in {vault} (rc={proc.returncode})\n"
            + (detail or "git printed nothing, even on a second try; another process (a virus "
               "scanner, a sync client) may be holding the directory. Run again.")
        )
    # Name the branch with `symbolic-ref`, not `git init -b`.  `-b` is Git 2.28
    # and this tool is documented to run on Git 2.20 (USER_GUIDE section 5); the
    # initial branch is only an unborn-HEAD symref, so pointing it is the same
    # operation on every version, and it keeps the documented floor honest
    # instead of raising it to match an implementation detail.  For the same
    # reason `init.defaultBranch` (also 2.28) cannot be the mechanism here.
    proc = _run(
        ["git", "-C", str(vault), "symbolic-ref", "HEAD", f"refs/heads/{branch}"],
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        raise SnapshotError(
            f"could not name the vault's initial branch {branch!r} "
            f"(rc={proc.returncode})\n{(proc.stderr or proc.stdout).strip()}"
        )
    return git_dir


def _config_key(key: str) -> str:
    """*key* as ``git config --list`` prints it: section and name lower case, a
    subsection as written."""
    section, dot, rest = key.partition(".")
    middle, dot2, name = rest.rpartition(".")
    if not dot:
        return key.lower()
    return f"{section.lower()}.{middle}.{name.lower()}" if dot2 else f"{section.lower()}.{rest.lower()}"


def _config(path: Path, key: str) -> str:
    """Read a git config value, with the usual global/system fallbacks.

    The last value of *key* across every scope, as ``git config --get`` answers --
    from one ``--null --list`` per directory, kept until a git call may write config
    (``_CONFIG_READS``).  A listing that fails falls back to asking for the key.
    """
    signature = config_file_signature(path)
    cache_key = ("all", str(path))
    kept = _CONFIG_READS.get(cache_key)
    values = kept[1] if kept is not None and signature is not None and kept[0] == signature else None
    if values is None:
        listing = _run(
            ["git", "-C", str(path), "config", "--null", "--list"],
            text=True, encoding="utf-8", errors="replace",
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        if listing.returncode == 0:
            values = {}
            for entry in listing.stdout.split("\0"):
                if entry:
                    name, _sep, value = entry.partition("\n")
                    values[name] = value
            if signature is not None:
                _CONFIG_READS[cache_key] = (signature, values)
    if values is not None:
        return values.get(_config_key(key), "").strip()
    proc = _run(
        ["git", "-C", str(path), "config", "--get", key],
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    return proc.stdout.strip()


def ensure_identity(
    vault: Path,
    source: Path,
    vault_config: dict[str, list[str]] | None = None,
    write_identity: bool = True,
) -> None:
    """Give the vault a committer identity, inheriting the source repo's.

    A vault created by ``git init`` has none of its own, so it falls back to the
    global identity.  When that is missing too, ``commit-tree`` dies with a bare
    "Author identity unknown" -- so resolve it up front and prefer the source
    repository's own identity, which is whose code this is.

    Only the repositories' *own* config is consulted when deciding whether to
    inherit.  ``_config`` cannot be used for that decision: it reads through to
    the global file, so it reports an identity for a vault that has none, and
    the source repository is then never consulted.  That was a real bug -- the
    inheritance worked only in the test, which cleared the global config.

    Both configs are read in one call each (see :func:`_read_local_config_map`),
    and a value that is already correct is not rewritten -- the common case
    after the first run is that there is nothing to do.  Pass ``vault_config``
    (a map already read for this vault) to avoid a second read of it.
    """
    if vault_config is None:
        vault_config = _read_local_config_map(vault)
    source_config = _read_local_config_map(source)
    for key in ("user.name", "user.email"):
        have = vault_config.get(key) or []
        if have and have[0]:
            continue
        inherited = (source_config.get(key) or [""])[0]
        if not inherited:
            # No local identity anywhere.  A global one is fine -- git resolves
            # it at commit time -- but if there is none either, fail here with
            # an actionable message rather than inside commit-tree.
            if _config(vault, key):
                continue
            raise SnapshotError(
                f"no git identity is configured for the vault.\n"
                f"Set one and retry:\n"
                f"  git -C \"{vault}\" config user.name  \"Your Name\"\n"
                f"  git -C \"{vault}\" config user.email \"you@example.com\""
            )
        if not write_identity:
            # A --dry-run validates the identity is resolvable without
            # writing any: a preview must not mutate the vault, but
            # surfacing a missing identity early is part of the preview.
            continue
        proc = _run(
            ["git", "-C", str(vault), "config", key, inherited],
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if proc.returncode != 0:
            raise SnapshotError(
                f"could not set {key} on the vault (rc={proc.returncode})\n"
                f"{(proc.stderr or proc.stdout).strip()}"
            )


BYTE_EXACT_MARKER = "* -text -filter -ident -working-tree-encoding"

BYTE_EXACT_ATTRIBUTES = (
    "# Written by seafile_snapshot.py.  The vault exists to hold byte-exact\n"
    "# copies of the source tree, so every path is marked non-text and\n"
    "# filter-free.  info/attributes has the highest precedence in Git's\n"
    "# attribute chain, so this outranks any .gitattributes in the source tree.\n"
    "#\n"
    "#   -text    end-of-line conversion, on add and on checkout.\n"
    "#   -filter  clean/smudge filters -- Git LFS above all.  Without this, a\n"
    "#            source 'filter=lfs' attribute makes `git add` store a ~130\n"
    "#            byte pointer instead of the file, and the real bytes are\n"
    "#            uploaded nowhere, because the vault has no LFS remote.\n"
    "#            Silent data loss in a tool whose job is a full backup.\n"
    "#   -ident   $Id$ keyword expansion.\n"
    "#   -working-tree-encoding\n"
    "#            a source '*.txt working-tree-encoding=UTF-16LE' makes `git add`\n"
    "#            store the file re-encoded as UTF-8, and a restore then differs\n"
    "#            from the original.\n"
    "* -text -filter -ident -working-tree-encoding\n"
)


def ensure_byte_exact(
    vault: Path,
    git_dir: Path,
    vault_config: dict[str, list[str]] | None = None,
) -> None:
    """Stop git from rewriting line endings inside the vault.

    Git for Windows ships ``core.autocrlf=true`` in its *system* config, so a
    freshly initialised vault converts LF to CRLF on checkout even though
    ``git config --global core.autocrlf`` reports nothing.  The stored blob is
    correct; the *restored* file is not -- and a backup whose restore differs
    from the original is not a backup.

    Both levers are pulled: the config, and an ``info/attributes`` override that
    outranks any ``.gitattributes`` in the source tree.

    The config values are only written when they are not already correct,
    so a vault that has been snapshotted before costs no *writes* here (one
    config read -- see :func:`_read_local_config_map`).  Reading the *local*
    config is what makes that safe: a global ``core.autocrlf`` is irrelevant,
    because the vault has to pin its own.
    """
    if vault_config is None:
        vault_config = _read_local_config_map(vault)
    # core.longpaths is not a line-ending lever: Git for Windows refuses a path
    # over 260 characters unless it is set, and a deep source tree (or a restore
    # into a deep destination) would otherwise fail for a reason unrelated to
    # the data.  Harmless where the limit does not exist.
    # core.quotepath=false ensures international / UTF-8 filenames (e.g. Thai,
    # CJK, accented Latin) are displayed cleanly in git status and diff output
    # rather than C-quoted with octal escapes (\340\270...).
    # core.fsmonitor/core.untrackedCache: the vault inherits the *global*
    # config, and a global fsmonitor=true left a detached fsmonitor--daemon
    # watching the source tree after the tool exited (measured on Windows) --
    # the source is meant to be only ever read.  Both watchers are pinned off
    # for the vault's own commands; a user who wants them for their own git
    # still has them everywhere else.
    for key, wanted in (("core.autocrlf", "false"), ("core.safecrlf", "false"),
                        ("core.longpaths", "true"), ("core.quotepath", "false"),
                        ("core.fsmonitor", "false"), ("core.untrackedCache", "false")):
        # The map's keys are as `config --list` prints them, lower case: looking up
        # `core.untrackedCache` as written never matched, and every run rewrote it.
        have = (vault_config.get(_config_key(key)) or [""])[0]
        if have == wanted:
            continue
        git(git_dir, vault, ["config", key, wanted], cwd=vault)

    # ``ls-files -v`` lowers the letter of an "assume unchanged" entry: git would never look at that
    # file again, whatever the configuration says now.
    listed = git(git_dir, vault, ["ls-files", "-v", "-z"], cwd=vault, check=False).stdout
    marked = [line[2:] for line in listed.split("\0") if line[:1].islower()]
    if marked:
        git(git_dir, vault, ["update-index", "--no-assume-unchanged", "-z", "--stdin"], cwd=vault,
            stdin="\0".join(marked) + "\0")

    attributes = git_dir / "info" / "attributes"
    attributes.parent.mkdir(parents=True, exist_ok=True)
    existing = attributes.read_text(encoding="utf-8") if attributes.exists() else ""
    # Checked on the marker line, not on "-text": a vault created by an earlier
    # version carries only "* -text", and appending is safe because a later line
    # overrides an earlier one within the same attributes file.
    if BYTE_EXACT_MARKER not in existing:
        attributes.write_text(existing + BYTE_EXACT_ATTRIBUTES, encoding="utf-8")


#: Written once the vault's index is known to hold what the files hold (the same key 0.12 uses).
INDEX_CHECKED_KEY = "snapshot.indexchecked"


def _stored_with_another_size(git_dir: Path, source: Path) -> "tuple[list[str], bool]":
    """The staged files whose stored bytes are not as many as the file on the disk: a converted line ending, a git-lfs pointer, or simply a file that changed since (staging reads that one
    anyway).  Sizes only, so no file is opened: dropping the whole index instead made a large vault read for longer than the stall limit allows, and one locked file stop every run.
    The second answer is whether every file could be looked at."""
    staged: "dict[str, str]" = {}
    for record in git(git_dir, source, ["ls-files", "-s", "-z"], cwd=source).stdout.split("\0"):
        head, tab, path = record.partition("\t")
        if tab and head[:6] in ("100644", "100755"):          # a symlink or a submodule is never converted
            staged[path] = head.split()[1]
    if not staged:
        return [], True
    specs = "".join(f"{sha}\n" for sha in sorted(set(staged.values())))
    stored: "dict[str, int]" = {}
    for line in git(git_dir, source, ["cat-file", "--batch-check"], cwd=source, stdin=specs).stdout.split("\n"):
        words = line.split()
        if len(words) == 3:          # "<sha> missing" is for the staging and the commit to say
            stored[words[0]] = int(words[2])
    found, all_seen = [], True
    for path, sha in staged.items():
        try:
            size = os.lstat(extended_path(source / path)).st_size
        except (FileNotFoundError, NotADirectoryError, ValueError):          # deleted meanwhile, or the tool's own record, which no file on the disk holds
            continue
        except OSError:          # a folder that cannot be entered now: nothing is known of this file, so the check is not done yet
            all_seen = False
            continue
        if stored.get(sha, size) != size:
            found.append(path)
    return found, all_seen


def rebuild_index_if_asked_or_due(vault: Path, git_dir: Path, source: Path, vault_config: dict[str, list[str]], *, asked: bool) -> None:
    """With ``--rebuild-index``, drop the vault's index, so that staging reads every file again: an edit that left the stat cache's fields untouched (a memory-mapped writer, a volume with
    no change time) is caught by the bytes.

    Once for a vault from before 0.10.25, forget only the files staged with other bytes than the disk holds: a preview that was a vault's first run staged before the vault was made
    byte-exact, and every run since kept what it staged (W369).
    """
    index = git_dir / "index"
    if asked and index.exists():
        index.unlink()
        print("rebuilding the vault index: every git-stored file is re-read")
    if vault_config.get(INDEX_CHECKED_KEY):
        return
    again, all_seen = _stored_with_another_size(git_dir, source) if index.exists() else ([], True)
    if again:
        drop_from_index(git_dir, source, again)
        print(f"reading {len(again)} file(s) again, once: they changed, or a `--dry-run` before the vault's first snapshot stored them converted")
    if all_seen:
        git(git_dir, vault, ["config", INDEX_CHECKED_KEY, "true"], cwd=vault)


#: Off only in tests that set ``core.ignorecase`` by hand to run the folding code on a
#: case-sensitive disk; a real run always lets the source decide.
_SOURCE_CASE_PROBE = True


def _ascii_swapcase(name: str) -> str:
    return "".join(c.swapcase() if c.isascii() else c for c in name)


def source_folds_case(source: Path, limit: int = 64, max_folders: int = 2000) -> bool | None:
    """Whether the filesystem holding *source* treats ``a`` and ``A`` as one name.

    git sets ``core.ignorecase`` by probing the folder it initialises -- the vault --
    and the tool then staged the *source* by that answer.  A case-sensitive source
    (a folder WSL created under ``/mnt/c``, or one with Windows' per-directory flag)
    beside a vault on ordinary NTFS recorded one of ``d/x.txt`` and ``D/x.txt`` and
    exited 0 (review 06cc623, opus G1.1 and gemini G1.1).  So the source is asked: an
    entry whose name holds an ASCII letter is looked up with that letter's case
    flipped.  Two listed spellings, or a flipped name that does not resolve to the
    same file, mean case-sensitive.  ``None`` when no entry near the root has a
    letter to flip (then the vault's own answer stands).

    *limit* bounds the entries tried that have a letter to flip; names without one (a dated
    archive's ``2020/01``) are only queued, bounded by *max_folders* listings.  Counting them
    spent the whole limit before the first ``IMG_0001.jpg`` at depth three, the probe said
    nothing, the vault kept ``core.ignorecase=true`` and one file of every case pair was left
    out with exit 0 (review dfd2269, fable-G1.1).
    """
    folders = [source]
    seen = 0
    listed = 0
    while folders and seen < limit and listed < max_folders:
        listed += 1
        folder = folders.pop(0)
        try:
            with os.scandir(folder) as it:
                entries = list(it)
        except OSError:
            continue
        names = {entry.name for entry in entries}
        for entry in entries:
            flipped = _ascii_swapcase(entry.name)
            if flipped == entry.name:
                if entry.is_dir(follow_symlinks=False) and entry.name != ".git":
                    folders.append(Path(entry.path))
                continue
            seen += 1
            if flipped in names:
                return False
            # Only "the flipped name is not there" says case-sensitive.  Any other failure -- the
            # probed entry itself vanishing from a live source, a permission error, a name too
            # long for a Windows without long paths -- says nothing about case, so the next entry
            # is tried; the old catch-all set ``core.ignorecase=false`` on a folding source and
            # flipped it back on the next quiet run (review 9fe723f, fable-G1.2).
            try:
                mine = os.lstat(extended_path(Path(entry.path)))
            except OSError:
                continue
            try:
                theirs = os.lstat(extended_path(folder / flipped))
            except FileNotFoundError:
                return False
            except OSError:
                continue
            return os.path.samestat(mine, theirs)
    return None


def folder_with_case_pair(source: Path, excludes: "list[str] | tuple[str, ...]" = ()) -> "tuple[str, str, str] | None":
    """``(folder, name, other name)`` of the first folder under *source* that lists two names differing only in case.

    The probe above answers for the first folder it can ask.  On Windows and macOS one source can
    mix the two kinds (a folder WSL made, or one with the per-directory flag), and under
    ``core.ignorecase`` git records one file of such a pair and says nothing (EDGE_CASES P19,
    reproduced).  Names only, no file is read.  Compared as git compares them.
    """
    root = str(source)
    for dirpath, dirnames, filenames in walk_long(root):
        rel = os.path.relpath(dirpath, root).replace(os.sep, "/")
        rel = "" if rel == "." else rel + "/"
        names: dict[str, str] = {}
        keep: list[str] = []
        # Excludes are asked about folders (to leave them unentered) and about a pair that was found,
        # not about every file: matching each name against each pattern doubled the walk.
        def left_out(name: str, here: str = rel) -> bool:
            return any(exclude_matches(here + name, pat) for pat in excludes)

        for name, is_dir in [(d, True) for d in dirnames] + [(f, False) for f in filenames]:
            if name == ".git" or (is_dir and left_out(name)):
                continue
            # git precomposes names on macOS before it compares them.
            key = ignorecase_key(name if name.isascii() else unicodedata.normalize("NFC", name))
            if key not in names:
                names[key] = name
            elif left_out(names[key]):
                names[key] = name
            elif not left_out(name):
                return rel.rstrip("/") or ".", names[key], name
            if is_dir:
                try:     # a junction is not followed, as git does not follow it
                    if getattr(os.lstat(extended_path(Path(dirpath, name))), "st_file_attributes", 0) & 0x400:
                        continue
                except OSError:
                    continue
                keep.append(name)
        dirnames[:] = keep
    return None


def _source_case_rule(source: Path, vault_config: dict[str, list[str]],
                      excludes: "list[str] | tuple[str, ...]") -> "tuple[bool | None, tuple[str, str, str] | None]":
    """``(does the source fold case, a pair found just now)``.

    Once a pair has been seen the vault stays case-sensitive: with one of the two deleted
    later, a vault that folded again would keep the deleted name in every snapshot.
    """
    if vault_config.get("snapshot.casepairs") == ["true"]:
        return False, None
    folds = source_folds_case(source)
    if folds is False:
        return False, None
    pair = folder_with_case_pair(source, excludes)
    return (False, pair) if pair else (folds, None)


def _case_pair_note(pair: "tuple[str, str, str]", preview: bool = False) -> str:
    folder, first, second = pair
    then = ("A real run records both, and the vault then keeps names apart by case. " if preview else
            "Both are recorded, and this vault keeps names apart by case from now on. ")
    return (f"Note: the folder {folder!r} holds both {first!r} and {second!r}, names that differ only "
            "in case. " + then +
            "An ordinary Windows or macOS folder cannot hold both, so restore into a case-sensitive one.")


def note_case_rule_unapplied(vault: Path, source: Path,
                             vault_config: dict[str, list[str]] | None = None,
                             excludes: "list[str] | tuple[str, ...]" = ()) -> None:
    """A preview writes no config, so it cannot apply the source's case rule (AA9).

    Over a case-sensitive source and a fresh case-insensitive vault the real run sets
    ``core.ignorecase`` to false and records both ``d/x.txt`` and ``D/x.txt``; the
    preview stages by the vault's own answer and would count one.  Say so.
    """
    if not _SOURCE_CASE_PROBE:
        return
    if vault_config is None:
        vault_config = _read_local_config_map(vault)
    folds, pair = _source_case_rule(source, vault_config, excludes)
    if pair:
        print(_case_pair_note(pair, preview=True), file=sys.stderr, flush=True)
    if folds is None:
        return
    wanted = "true" if folds else "false"
    if (vault_config.get("core.ignorecase") or [""])[0] != wanted:
        print("Note: A real run sets core.ignorecase to " + wanted + " for this source; "
              "the preview does not, so its file count may differ from the real run's.",
              file=sys.stderr, flush=True)


def ensure_case_rule(vault: Path, git_dir: Path, source: Path,
                     vault_config: dict[str, list[str]] | None = None,
                     excludes: "list[str] | tuple[str, ...]" = ()) -> None:
    """Set the vault's ``core.ignorecase`` to how the *source* folds names."""
    if not _SOURCE_CASE_PROBE:
        return
    if vault_config is None:
        vault_config = _read_local_config_map(vault)
    folds, pair = _source_case_rule(source, vault_config, excludes)
    if pair:
        git(git_dir, vault, ["config", "snapshot.casepairs", "true"], cwd=vault)
        vault_config["snapshot.casepairs"] = ["true"]
        print(_case_pair_note(pair), file=sys.stderr, flush=True)
    if folds is None:
        return
    wanted = "true" if folds else "false"
    if (vault_config.get("core.ignorecase") or [""])[0] != wanted:
        git(git_dir, vault, ["config", "core.ignorecase", wanted], cwd=vault)


def disable_object_compression(vault: Path, git_dir: Path) -> None:
    """Set ``core.compression=0`` so new objects skip real deflation.

    Level 0 keeps zlib's wrapper but stores the content in uncompressed blocks:
    nothing shrinks, yet git reads it back byte-identical.  Measured on a tree
    dominated by already-compressed archives, that traded zero bytes for 3x the
    staging speed (41 -> 126 MiB/s).  Existing objects keep the form they were
    written in -- a blob SHA covers content, not storage encoding -- so flipping
    this either way is safe at any point.
    """
    if _read_local_config_map(vault).get("core.compression") == ["0"]:
        return
    git(git_dir, vault, ["config", "core.compression", "0"], cwd=vault)


def _object_store_stats(git_dir: Path, work_tree: Path) -> dict[str, int]:
    """The numbers from ``git count-objects -v``, as ints."""
    proc = git(git_dir, None, ["count-objects", "-v"], cwd=work_tree)
    stats: dict[str, int] = {}
    for line in proc.stdout.splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        try:
            stats[key.strip()] = int(value.strip())
        except ValueError:
            pass  # newer git versions add non-numeric lines; the ones we print are ints
    return stats


# The automatic incremental repack gates itself on the size of the loose tier:
# below it, a pass over the object directory is not worth it; above it, packing
# is cheap next to the push that follows.  Only *bytes* are gated.  An object
# *count* trigger already exists in git itself -- `git fetch`, which this tool
# runs every time a remote is configured, launches `gc --auto` once roughly
# 6,700 loose objects exist -- whereas nothing in git looks at size, and a vault
# of a few dozen huge files never trips a count.
_REPACK_MIN_LOOSE_BYTES = 256 * 1024 * 1024


def auto_incremental_repack(git_dir: Path, work_tree: Path) -> None:
    """Pack the loose tier after a snapshot commit; never fail the snapshot.

    ``repack -d`` moves reachable loose objects into packs (existing packs are
    untouched and serve as delta bases); unreachable ones stay loose so the
    following ``prune`` can delete them -- dead space is never sealed into a
    pack.  Git swaps in packfiles atomically, so even an interrupted run leaves
    the repository intact; that is what entitles this step to be best-effort.
    """
    stats = _object_store_stats(git_dir, work_tree)
    loose_bytes = stats.get("size", 0) * 1024
    count = stats.get("count", 0)
    if loose_bytes < _REPACK_MIN_LOOSE_BYTES:
        return
    print(f"consolidating {count} loose object(s), {human_bytes(loose_bytes)}, "
          f"before the push ...")
    try:
        git(git_dir, None, ["repack", "-d"], cwd=work_tree,
            status="packing the vault's loose objects", measure_dir=git_dir / "objects")
        git(git_dir, None, ["prune"], cwd=work_tree)
    except SnapshotError as exc:
        print(f"Note: incremental repack failed ({str(exc).splitlines()[0]}); "
              f"the snapshot itself succeeded", file=sys.stderr)


# -- Large-payload profile --------------------------------------------------------
#
# Two git costs scale with *raw* bytes and buy nothing on data that does not
# compress or deltify, and both showed up on a 20 GB+ tree that timed out:
#
#   * staging (`git add`) deflates every blob: 42 MB/s on incompressible data,
#     131 MB/s at core.compression=0;
#   * `pack-objects` -- the helper's push, and the vault's own background
#     `gc --auto` -- runs a delta search over every blob below
#     core.bigFileThreshold (default 512 MiB): 8-10 MB/s regardless of the
#     compression level, against 320 MB/s when the big blobs are streamed.
#
# The profile is decided once, from a small sample taken before the first
# staging, and then remembered in the vault's config (`snapshot.profile`).
# Nothing here changes content: object *storage encoding* and *packing
# strategy* only, both of which are safe to flip at any time.

#: Below this much raw data neither cost is worth a decision.
_PROFILE_MIN_TREE_BYTES = 2 * 1024 ** 3
#: A file this big is "payload"; smaller ones (source, config) stay as they are.
_PROFILE_BIG_FILE_BYTES = 1024 ** 2
#: How many of the largest files are sampled, and how much of each.
_PROFILE_SAMPLE_FILES = 32
_PROFILE_SAMPLE_CHUNK = 256 * 1024
#: Sampled data that keeps at least this fraction of its size under a fast
#: deflate is treated as not worth compressing.  This is a break-even, not a
#: purity test: deflate costs ~1/45 s per MiB on one core against ~1/186 raw
#: (an extra ~0.017 s/MiB), and the bytes it saves are worth (1 - ratio)/32
#: s/MiB at the ~32 MiB/s upload measured on the real server.  The two meet
#: near a ratio of 0.45, so anything above 0.5 is faster raw end to end --
#: measured on the flood tree, whose sample kept 85 %: deflating staged it at
#: ~45 MiB/s (about 50 minutes for 131 GiB) where raw takes about 11.  The old
#: 0.9 cut-off sent exactly such mixed data down the slow path.
_PROFILE_INCOMPRESSIBLE_RATIO = 0.5
#: What to set for a raw payload.  The threshold is the one measured in
#: git_remote_seafile.git_util.PACK_BIG_FILE_THRESHOLD (kept as a literal so
#: this file does not need the package just to name a string).
_PROFILE_BIG_FILE_THRESHOLD = "50m"


def apply_large_payload_profile(vault: Path, git_dir: Path) -> None:
    """Store new objects uncompressed and stream big blobs past delta search.

    Idempotent.  Both settings are repo-local, so they travel with the vault and
    are read by every git process that touches it -- the helper's push-time
    ``pack-objects`` and the vault's own background ``gc --auto`` included, which
    is why the profile is applied here and not only on the helper's command
    line.
    """
    disable_object_compression(vault, git_dir)
    if _read_local_config_map(vault).get("core.bigfilethreshold") != [_PROFILE_BIG_FILE_THRESHOLD]:
        git(git_dir, vault, ["config", "core.bigFileThreshold", _PROFILE_BIG_FILE_THRESHOLD], cwd=vault)
    git(git_dir, vault, ["config", "snapshot.profile", "raw"], cwd=vault)


def _walk_sizes(
    source: Path, excludes: list[str], skip: "frozenset[str] | None" = None
) -> list[tuple[int, str]]:
    """``(size, relative posix path)`` for every regular file under *source*.

    Stat only -- no content is read.  ``.git`` directories are skipped (a source
    that is itself a repository), and excluded paths are skipped, so the
    decision describes what will actually be staged.
    """
    found: list[tuple[int, str]] = []
    root = str(source)

    def _keep(d: str) -> bool:
        if d == ".git":
            return False
        try:
            return not (getattr(os.lstat(extended_path(Path(dirpath, d))), "st_file_attributes", 0) & 0x400)
        except OSError:
            # Vanished between the listing and the stat: nothing to walk.
            return False

    for dirpath, dirnames, filenames in walk_long(root):
        # A junction or mount point is a directory to os.walk but not a symlink,
        # and git does not follow it: neither may a walk that decides what is
        # uploaded, or one junction to a drive root would hash the drive.
        dirnames[:] = [d for d in dirnames if _keep(d)]
        for name in filenames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            if excludes and any(exclude_matches(rel, pat) for pat in excludes):
                continue
            if skip and rel in skip:
                continue
            try:
                st = os.lstat(extended_path(Path(full)))
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                found.append((st.st_size, rel))
    return found


def sample_payload(
    source: Path, excludes: list[str], skip: "frozenset[str] | None" = None
) -> dict[str, float]:
    """Measure what staging this tree will cost, from a small sample.

    Returns ``total`` (bytes of all files), ``payload`` (bytes in files of at
    least ``_PROFILE_BIG_FILE_BYTES``), ``sampled`` (bytes actually read) and
    ``ratio`` (compressed / raw over the sample; 0.0 when nothing was sampled).
    At most ``_PROFILE_SAMPLE_FILES`` of the largest files are read, three
    chunks of ``_PROFILE_SAMPLE_CHUNK`` each (start, middle, end), so the cost
    is bounded by ~24 MiB of reads however large the tree is.
    """
    files = _walk_sizes(source, excludes, skip)
    total = sum(size for size, _ in files)
    big = sorted(((s_, r) for s_, r in files if s_ >= _PROFILE_BIG_FILE_BYTES), reverse=True)
    payload = sum(size for size, _ in big)
    raw = comp = 0
    for size, rel in big[:_PROFILE_SAMPLE_FILES]:
        try:
            with open(extended_path(source / rel), "rb") as fh:
                for offset in sorted({0, max(0, size // 2 - _PROFILE_SAMPLE_CHUNK // 2),
                                       max(0, size - _PROFILE_SAMPLE_CHUNK)}):
                    fh.seek(offset)
                    chunk = fh.read(_PROFILE_SAMPLE_CHUNK)
                    if chunk:
                        raw += len(chunk)
                        comp += len(zlib.compress(chunk, 1))
        except OSError:
            continue
    return {
        "total": float(total),
        "payload": float(payload),
        "sampled": float(raw),
        "ratio": (comp / raw) if raw else 0.0,
    }


def decide_profile(measure: dict[str, float]) -> str:
    """``"raw"`` or ``"default"`` from :func:`sample_payload`'s numbers.

    A raw-data profile needs all three: a tree big enough for the costs to
    matter, a payload that dominates it (so small source files are not being
    deprived of delta compression for the sake of a few large ones), and a
    sample that really does not compress.
    """
    if measure["total"] < _PROFILE_MIN_TREE_BYTES:
        return "default"
    if measure["payload"] < 0.5 * measure["total"]:
        return "default"
    if measure["sampled"] <= 0 or measure["ratio"] < _PROFILE_INCOMPRESSIBLE_RATIO:
        return "default"
    return "raw"


def _use_profile_for_this_process_only() -> None:
    """Give this process's git children the raw-payload settings, writing nothing.

    A preview stages the whole tree -- that is how it can report the diffstat,
    the secrets and the gitlinks -- and until this was added it did so with
    git's defaults while the real run would use the raw profile.  Measured on
    the flood tree: deflating incompressible zips ran at ~46 MiB/s on one core
    (the machine looked idle: 1 of 24 threads busy) against ~186 MiB/s with
    ``core.compression=0``, so the preview took four times as long as the run
    it was previewing.  The settings go in through git's own environment
    channel, so no config file is touched and the vault stays exactly as a dry
    run promises.
    """
    base = int(os.environ.get("GIT_CONFIG_COUNT", "0") or 0)
    settings = (("core.compression", "0"), ("core.bigFileThreshold", _PROFILE_BIG_FILE_THRESHOLD))
    for offset, (key, value) in enumerate(settings):
        os.environ[f"GIT_CONFIG_KEY_{base + offset}"] = key
        os.environ[f"GIT_CONFIG_VALUE_{base + offset}"] = value
    os.environ["GIT_CONFIG_COUNT"] = str(base + len(settings))


def choose_profile(
    vault: Path, git_dir: Path, source: Path, excludes: list[str],
    vault_config: dict[str, list[str]], *, write: bool, recheck: bool = False,
    skip: "frozenset[str] | None" = None,
) -> None:
    """Decide the vault's storage profile on the first run that needs it.

    Skipped when the profile is already ``raw``, or when the user pinned
    ``core.compression`` themselves -- a vault someone tuned by hand is not
    second-guessed.  A ``default`` verdict stands until the tree has doubled
    since it was made (:func:`profile_recheck_due`), or *recheck* is set: a vault
    that began small and became a 20 GB payload would otherwise stay on the slow
    settings forever.  That test runs here, *before* staging, from the same stat
    walk the sample uses.  It once ran after staging, so the run that grew the
    tree still deflated all of it (8 minutes of a 30 GB run, then the verdict
    arrived for the next one).  Under ``--dry-run`` (``write=False``) the sample
    is still taken and reported, but nothing is written.
    """
    profile = (vault_config.get("snapshot.profile") or [""])[0]
    if profile == "raw" or vault_config.get("core.compression"):
        return
    if profile and not recheck:
        total = sum(size for size, _ in _walk_sizes(source, excludes, skip))
        if not profile_recheck_due(vault_config, total):
            return
    measure = sample_payload(source, excludes, skip)
    verdict = decide_profile(measure)
    if verdict == "raw":
        what = (
            f"large raw payload detected ({human_bytes(measure['payload'])} in big files of "
            f"{human_bytes(measure['total'])}; the sample keeps {measure['ratio']:.0%} of its "
            f"size under deflate)"
        )
        if write:
            apply_large_payload_profile(vault, git_dir)
            print(f"{what}: storing objects uncompressed and skipping delta search for big "
                  f"blobs (core.compression=0, core.bigFileThreshold={_PROFILE_BIG_FILE_THRESHOLD}). "
                  f"Undo with `git -C {vault} config --unset core.compression` and "
                  f"`--unset core.bigFileThreshold`.")
        else:
            _use_profile_for_this_process_only()
            print(f"dry run -- {what}: a real run would store objects uncompressed and "
                  f"skip delta search for big blobs (applied to this preview only, "
                  f"so it stages at the speed a real run would).")
    elif write:
        git(git_dir, vault, ["config", "snapshot.profile", "default"], cwd=vault)
        git(git_dir, vault, ["config", "snapshot.profilebytes", str(int(measure["total"]))], cwd=vault)


#: Head-room kept free after staging: the index, the repack's temporary
#: packfile and whatever else the volume is doing.
_FREE_SPACE_MARGIN_BYTES = 1024 ** 3


def estimate_staging_bytes(
    git_dir: Path, vault: Path, source: Path, excludes: list[str],
    vault_config: dict[str, list[str]], skip: "frozenset[str] | None" = None,
) -> tuple[int, int]:
    """``(tree_bytes, new_bytes)``: the tree's size and what staging will add.

    The estimate is deliberately an upper bound on the *new* data: the tree's
    size, scaled by the sampled compressibility unless objects are stored
    uncompressed, minus what the vault's object store already holds.  A second
    run of an unchanged tree therefore estimates ~0; a first run of a 130 GiB
    tree estimates ~130 GiB.  It can over-estimate (renamed files hash to
    objects the vault already has) but not by enough to matter against a
    refusal that is one flag to override.
    """
    measure = sample_payload(source, excludes, skip)
    total = measure["total"]
    uncompressed = (
        (vault_config.get("snapshot.profile") or [""])[0] == "raw"
        or (vault_config.get("core.compression") or [""])[0] == "0"
        or decide_profile(measure) == "raw"
    )
    ratio = measure["ratio"]
    factor = 1.0 if (uncompressed or not 0.0 < ratio < 1.0) else ratio
    stats = _object_store_stats(git_dir, vault)
    held = (stats.get("size", 0) + stats.get("size-pack", 0)) * 1024
    return int(total), max(0, int(total * factor) - held)


def check_free_space(
    git_dir: Path, vault: Path, source: Path, excludes: list[str],
    vault_config: dict[str, list[str]], *, allow_low_disk: bool = False,
    skip: "frozenset[str] | None" = None,
) -> int:
    """Refuse to start staging a tree the vault's volume cannot hold; else return
    the bytes staging is estimated to add (an upper bound, for the heartbeat).

    ``git add`` writes every new object before anything can be undone, and a
    full volume does not fail cleanly: the vault is left with a partial object
    store and everything else on that disk -- including the Seafile client's
    own data -- starts failing too.  Staging a 130 GiB tree onto a volume with
    60 GiB free is exactly that, and a dry run stages as much as a real one.
    """
    tree, need = estimate_staging_bytes(
        git_dir, vault, source, excludes, vault_config, skip
    )
    free = shutil.disk_usage(vault).free
    if need + _FREE_SPACE_MARGIN_BYTES <= free or allow_low_disk:
        return need
    raise SnapshotError(
        f"refusing to stage: the tree is {human_bytes(tree)} and staging it needs about "
        f"{human_bytes(need)} of new object storage in {vault}, but only {human_bytes(free)} is free "
        f"on that volume (and {human_bytes(_FREE_SPACE_MARGIN_BYTES)} is kept in reserve). "
        "Put the vault on a larger volume with --vault, narrow the tree with --exclude, "
        "or pass --allow-low-disk if the data is far more compressible than the sample "
        "suggests."
    )


def profile_recheck_due(vault_config: dict[str, list[str]], tree_bytes: int) -> bool:
    """Whether a ``default`` vault has grown enough to be worth sampling again.

    True only for a vault decided ``default`` whose tree is now past the size
    where the profile matters and at least twice what it was when last sampled,
    so a large-but-compressible tree is sampled once per doubling, not per run.
    """
    if (vault_config.get("snapshot.profile") or [""])[0] != "default":
        return False
    if tree_bytes < _PROFILE_MIN_TREE_BYTES:
        return False
    try:
        last = int((vault_config.get("snapshot.profilebytes") or ["0"])[0])
    except ValueError:
        last = 0
    return tree_bytes >= 2 * last


#: A temporary pack younger than this may belong to a git process that is still
#: writing it; older ones were abandoned.
_TEMP_PACK_MIN_AGE_SECONDS = 3600


def sweep_temp_packs(git_dir: Path, *, min_age: float = _TEMP_PACK_MIN_AGE_SECONDS) -> int:
    """Delete ``tmp_pack_*`` files an interrupted run left in the object store.

    ``git pack-objects`` and ``repack`` write ``objects/pack/tmp_pack_<random>``
    and rename it when complete; a run that is killed mid-write leaves the file
    behind, and git never removes it (``count-objects`` reports it as "garbage").
    On the flood vault one such file was 22.5 GiB -- nearly half the free space
    on its volume -- and nothing in the tool mentioned it.  Called with the
    vault lock held, so no other snapshot run can be writing one; the age
    threshold covers a git process the user started by hand.  Returns bytes
    freed.
    """
    freed = 0
    cutoff = time.time() - min_age
    pack_dir = git_dir / "objects" / "pack"
    try:
        entries = list(pack_dir.glob("tmp_pack_*"))
    except OSError:
        return 0
    failed: list[str] = []
    for path in entries:
        try:
            st = path.stat()
            if st.st_mtime > cutoff:
                continue
            size = st.st_size
            try:
                path.unlink()
            except PermissionError:
                # Windows refuses to delete a read-only file, and git leaves its
                # temporary packs read-only.  Clear the attribute and retry; if
                # that fails too, something still has the file open.
                os.chmod(path, stat.S_IWRITE)
                path.unlink()
            freed += size
        except OSError as exc:
            failed.append(f"{path.name} ({exc.strerror or exc})")
    if freed:
        print(f"removed leftover temporary pack file(s) from an interrupted run "
              f"({human_bytes(freed)} freed)")
    if failed:
        print("Warning: could not remove leftover temporary pack file(s): " + "; ".join(failed))
    return freed


def maintain_vault(vault: Path, *, full_repack: bool = False) -> int:
    """Housekeep the vault's object store locally.

    Everything here works on ``.git/objects`` alone -- the worktree and the
    source tree are never read for content or written at all, which is what
    makes this safe beside a live snapshot job: the part that deletes holds the
    vault lock, so a snapshot started meanwhile is refused.  A full repack reads every object once and writes the new packfile
    next to the old one until it is swapped in, so the free-space check below
    uses the whole store size as the headroom it needs.

    Without *full_repack* this is pure reporting: what is loose vs packed, how
    much that is, and whether a full repack would fit on this volume.  Snapshot
    runs maintain the same store incrementally (loose tier only) before each
    push; this command's ``--full-repack`` is the one-shot reset of it.
    """
    git_dir = vault / ".git"
    if not git_dir.is_dir():
        raise SnapshotError(f"no vault repository at {vault} -- nothing to maintain")

    stats = _object_store_stats(git_dir, vault)
    loose_kb = stats.get("size", 0)
    packed_kb = stats.get("size-pack", 0)
    store_bytes = (loose_kb + packed_kb) * 1024
    free = shutil.disk_usage(vault).free

    print(f"vault object store: {stats.get('count', 0)} loose object(s), "
          f"{human_bytes(loose_kb * 1024)} loose, {human_bytes(packed_kb * 1024)} "
          f"in {stats.get('packs', 0)} packfile(s)")
    if stats.get("garbage", 0):
        print(f"Note: {stats['garbage']} leftover temporary file(s) from an interrupted run "
              f"hold {human_bytes(stats.get('size-garbage', 0) * 1024)} in objects/pack; "
              "a snapshot run (or --maintain --full-repack) removes them")

    profile = _read_config_key(git_dir, "snapshot.profile")
    if profile:
        print(f"storage profile: {profile}"
              + (" (core.compression=0, core.bigFileThreshold="
                 f"{_PROFILE_BIG_FILE_THRESHOLD})" if profile == "raw" else ""))

    if not full_repack:
        need = human_bytes(store_bytes)
        have = human_bytes(free)
        verdict = "fits" if free >= store_bytes else "does NOT fit -- free space first"
        print(f"a full repack would need roughly {need} of headroom; this volume has {have} ({verdict}).")
        print("re-run with --maintain --full-repack to consolidate the whole store.")
        return 0

    if free < store_bytes:
        raise SnapshotError(
            f"refusing to repack: the object store is {human_bytes(store_bytes)} but only "
            f"{human_bytes(free)} is free on this volume; a repack keeps the old packfiles "
            "until the new ones are complete, so it needs roughly that much headroom"
        )

    # All of it under the lock: a prune beside a running snapshot removed the commit that
    # run had made and not yet named (review r61).
    with VaultLock(git_dir):
        sweep_temp_packs(git_dir)

        print("repacking (this reads every object once; large vaults take a while) ...")
        git(
            git_dir, None, ["repack", "-a", "-d"], cwd=vault,
            status="repacking the vault's object store", measure_dir=git_dir / "objects",
        )
        git(git_dir, None, ["prune"], cwd=vault)

    after = _object_store_stats(git_dir, vault)
    print(f"done: {after.get('count', 0)} loose object(s), "
          f"{human_bytes(after.get('size-pack', 0) * 1024)} in "
          f"{after.get('packs', 0)} packfile(s).")
    return 0


_KERNEL32: "object | None" = None


def _win_kernel32():
    """Build (once) a properly prototyped kernel32 for the pid probe."""
    global _KERNEL32
    if _KERNEL32 is None:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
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
        stat_line = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        # the command name is in parentheses and may hold spaces: split after it
        fields = stat_line.rpartition(")")[2].split()
        return fields[19]  # field 22 of proc(5): start time in clock ticks since boot
    except (OSError, ValueError, IndexError, AttributeError):
        return None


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

    def __init__(self, git_dir: Path) -> None:
        self.path = git_dir / "seafile-snapshot.lock"
        self._fd: int | None = None

    def holder(self) -> tuple[str, int, str | None] | None:
        """The lock file's recorded holder, read without touching it (--status)."""
        return self._holder()

    def _holder(self) -> tuple[str, int, str | None] | None:
        try:
            text = self.path.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        parts = text.split()
        if len(parts) < 2:
            return None
        try:
            return parts[0], int(parts[1]), (parts[2] if len(parts) > 2 else None)
        except ValueError:
            return None

    def _from_elsewhere(self) -> bool:
        """The lock names a machine, and it is not this one.  An older version's lock names none."""
        try:
            parts = self.path.read_text(encoding="utf-8").split()
        except OSError:
            return False
        mine = machine_token()
        return len(parts) > 3 and mine is not None and not lock_from_here(parts[3], mine)

    def _remove_if_still(self, holder: tuple[str, int, str | None]) -> bool:
        """Remove the lock file only if it is still the one that was judged dead.

        Two runs that start together over one stale lock both read the dead holder; the first reclaims
        and takes the lock, and a plain ``unlink`` by the second then removed the first's *live* file
        and both held the lock (POSIX; review c305b0a fable-S1-8).  The file is moved aside by an atomic
        rename, read again, and deleted only if it still names the dead holder; otherwise it is linked
        back and the reclaim is refused.  A sharing violation is a "not this time", not a crash.
        """
        aside = self.path.with_name(f"{self.path.name}.stale.{os.getpid()}")
        try:
            os.replace(self.path, aside)
        except OSError:
            return False
        try:
            text = aside.read_text(encoding="utf-8").strip().split()
            same = len(text) >= 2 and (text[0], int(text[1]), text[2] if len(text) > 2 else None) == holder
        except (OSError, ValueError):
            same = False
        if not same:
            try:
                os.link(aside, self.path)       # fails if a third run has already taken the name
            except OSError:
                pass
        try:
            aside.unlink()
        except OSError:
            pass
        return same

    def _reclaim_if_stale(self) -> bool:
        holder = self._holder()
        if holder is None:
            # An empty or unreadable lock file is a run that died between
            # creating it and writing its identity.  A *live* run's lock is
            # written immediately after creation, so a fresh unparseable lock
            # may be a run mid-write -- require some age before reclaiming.
            try:
                age = time.time() - self.path.stat().st_mtime
            except OSError:
                return False
            if age < _UNPARSEABLE_LOCK_GRACE_SECONDS:
                return False
            try:
                self.path.unlink()
            except OSError:
                # Not just FileNotFoundError: a Windows scanner holding a
                # transient read lock raises PermissionError, and crashing the
                # reclaim over it would defeat the point of reclaiming.  Leave
                # the file; the next run tries again.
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
                self._fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                break
            except FileExistsError:
                if attempt == 2 or not self._reclaim_if_stale():
                    holder = self._holder()
                    who = (
                        f"{holder[0]} pid {holder[1]}"
                        if holder
                        else "an unknown run"
                    )
                    if holder and holder[0] == socket.gethostname() and self._from_elsewhere():
                        who += (", on another machine or container with this host name "
                                "(or this container before it was restarted)")
                    raise SnapshotError(
                        f"another snapshot is running ({who}); lock: {self.path}.\n"
                        f"If you are certain that run is dead, delete the lock "
                        f"file and retry."
                    ) from None
        else:  # pragma: no cover - the loop always breaks or raises
            raise SnapshotError(f"could not take the lock: {self.path}")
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
            raise SnapshotError(
                f"could not record the lock holder in {self.path}: {exc}"
            ) from exc
        return self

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
                return
            except FileNotFoundError:
                return
            except OSError:
                time.sleep(0.05)


def current_tip(git_dir: Path, work_tree: Path, branch: str) -> str | None:
    """The commit ``refs/heads/<branch>`` names, or ``None``; kept until a git call
    that may move a ref (``_TIP_READS``)."""
    key = (str(git_dir), branch)
    if key in _TIP_READS:
        return _TIP_READS[key]
    proc = git(
        git_dir,
        work_tree,
        ["rev-parse", "-q", "--verify", f"refs/heads/{branch}"],
        cwd=work_tree,
        check=False,
    )
    tip = proc.stdout.strip() or None
    _TIP_READS[key] = tip
    return tip


def is_ancestor(git_dir: Path, work_tree: Path, older: str, newer: str) -> bool:
    """True iff ``older`` is an ancestor of ``newer`` (equal counts).

    ``merge-base --is-ancestor`` answers 0 (yes) or 1 (no); anything else is git
    failing -- an unknown commit, a damaged object -- and is *not* "no".  Reading
    it as "no" told users their history had diverged and pointed them at
    ``--reset-to-remote``, the one flag that drops snapshots.
    """
    proc = git(
        git_dir,
        work_tree,
        ["merge-base", "--is-ancestor", older, newer],
        cwd=work_tree,
        check=False,
    )
    if proc.returncode not in (0, 1):
        detail = (proc.stderr or "").strip() or f"exit {proc.returncode}"
        raise SnapshotError(
            f"could not compare {older[:12]} with {newer[:12]}: {detail}"
        )
    return proc.returncode == 0


def set_branch(
    git_dir: Path, work_tree: Path, branch: str, commit: str, expected: str | None
) -> None:
    """Point ``refs/heads/<branch>`` at ``commit``.

    ``expected`` is the compare-and-swap guard: when given, the update only
    happens if the branch still points there, so a racing writer loses loudly
    instead of being clobbered.  ``None`` means an unconditional update, used
    when deliberately adopting the remote's history.
    """
    args = ["update-ref", f"refs/heads/{branch}", commit]
    if expected:
        args.append(expected)
    git(git_dir, work_tree, args, cwd=work_tree)


def delete_branch(git_dir: Path, work_tree: Path, branch: str, expected: str) -> bool:
    """Delete the branch only if it still points at *expected*; say whether it did.

    A compare-and-swap that lost (the branch moved) leaves the branch where it
    is and exits non-zero; that is not an error here, but a caller that reports
    the rollback must not claim a deletion that did not happen.
    """
    proc = git(
        git_dir,
        work_tree,
        ["update-ref", "-d", f"refs/heads/{branch}", expected],
        cwd=work_tree,
        check=False,
    )
    return proc.returncode == 0


def fetch_remote_tip(
    git_dir: Path, work_tree: Path, remote: str, branch: str
) -> str | None:
    """Fetch ``refs/heads/<branch>`` from ``remote`` and return its commit.

    ``None`` means the remote simply has no such branch yet -- a brand-new
    vault remote, which is not an error.  Any *other* fetch failure is raised:
    carrying on after a network error would build a snapshot on a stale base
    and have it rejected at push time, with the reason buried in the push.
    """
    proc = git(
        git_dir,
        work_tree,
        ["fetch", "--quiet", "--no-tags", remote, f"refs/heads/{branch}"],
        cwd=work_tree,
        check=False,
        # The no-progress watchdog and heartbeat, not the plain wall clock: a vault that takes over ten
        # minutes to download could never be joined (review c305b0a fable-S1-5).
        status="fetching the vault's history",
        measure_dir=git_dir / "objects",
    )
    if proc.returncode != 0:
        # "No such branch on the remote" is the not-an-error case, but it
        # is decided by asking the remote, not by matching words in git's
        # output: the rejection text is locale-dependent (and differs
        # between git transports), the same reason push_snapshot refuses
        # to sniff it.  An ls-remote that succeeds and finds no ref names
        # the branch as absent; an ls-remote failure is a transport
        # problem and is raised.
        listing = git(
            git_dir,
            work_tree,
            ["ls-remote", "--heads", remote, f"refs/heads/{branch}"],
            cwd=work_tree,
            check=False,
        )
        if listing.returncode == 0 and not listing.stdout.strip():
            return None
        raise SnapshotError(
            f"could not fetch '{branch}' from {remote} (rc={proc.returncode})\n"
            f"{(proc.stderr or proc.stdout).strip()}"
        )
    out = git(
        git_dir,
        work_tree,
        ["rev-parse", "--verify", "FETCH_HEAD^{commit}"],
        cwd=work_tree,
        check=False,
    )
    return out.stdout.strip() or None


DIVERGENCE_HELP = (
    "the local vault and the remote have diverged: each holds snapshots the "
    "other does not.\n"
    "That happens when this machine snapshot while offline and another machine "
    "pushed to the same remote in the meantime.\n"
    "Nothing has been changed.  To resolve, either:\n"
    "  * keep the remote chain and re-snapshot this tree on top of it --\n"
    "    re-run with --reset-to-remote (the local-only snapshots are dropped,\n"
    "    but the current tree is captured again by the new snapshot); or\n"
    "  * keep this machine's chain -- push it to a different --remote, or to a\n"
    "    different --branch."
)


def reconcile_with_remote(
    git_dir: Path,
    work_tree: Path,
    branch: str,
    tip: str | None,
    *,
    reset_to_remote: bool,
    move: bool,
) -> str | None:
    """Decide which commit the next snapshot should extend, after a fetch.

    The vault is an append-only log of tree states, so the correct base is the
    *remote* tip whenever this machine can fast-forward to it.  Building on the
    local branch instead is what breaks a shared vault: a second machine starts
    from its own unrelated genesis, its push is rejected as non-fast-forward,
    and because the rejection never moves its branch back it is rejected again
    on every later run.

    Returns the commit to use as the new snapshot's parent, and (unless ``move``
    is false, as in a dry run) brings the local branch in line with it.
    """
    local = current_tip(git_dir, work_tree, branch)

    if tip is None:
        # Nothing on the remote yet: the local branch is all there is.
        return local

    if local is None or local == tip:
        if move and local is None:
            set_branch(git_dir, work_tree, branch, tip, None)
        return tip

    if is_ancestor(git_dir, work_tree, local, tip):
        # This machine is behind: fast-forward, then extend the remote chain.
        if move:
            set_branch(git_dir, work_tree, branch, tip, local)
        return tip

    if is_ancestor(git_dir, work_tree, tip, local):
        # This machine is ahead -- snapshots taken while offline.  Keep them;
        # the push fast-forwards.
        return local

    if not reset_to_remote:
        raise SnapshotError(DIVERGENCE_HELP)
    if move:
        counted = git(git_dir, work_tree, ["rev-list", "--count", f"{tip}..{local}"], cwd=work_tree, check=False)
        print(f"Notice: --reset-to-remote leaves {counted.stdout.strip() or 'some'} local snapshot(s) that the remote "
              f"does not have. Their newest is {local}; the vault's reflog keeps it for 30 days.", flush=True)
        set_branch(git_dir, work_tree, branch, tip, None)
    return tip


#: A vault joining a chain whose source shares less than this fraction of the
#: previous snapshot's git-stored paths is probably not the same tree.
_SAME_TREE_OVERLAP = 0.5

#: Below this many git-stored paths in the previous snapshot an overlap says
#: nothing (a payload-only tree, a handful of files).
_SAME_TREE_MIN_PATHS = 5


def warn_if_foreign_chain(
    git_dir: Path, work_tree: Path, base: str, tree: str, remote: str, branch: str
) -> None:
    """Say what a fresh vault is about to continue, and warn when it looks like another tree.

    A vault that does not hold the branch builds on whatever the remote has --
    that is how a second machine joins one backup (MultiMachineTests), and it is
    also how a *different* project pointed at the same ``--remote`` ends up on
    top of the first one's history, silently (REVIEW.sonnet-5.5-v0.9.14 E2: the
    chain's newest tree was the other project's, and a later ``--payload-keep``
    expires the first project's snapshots).  Nothing travels with the chain that
    names its source, so the comparison is the only evidence there is: how many
    of the previous snapshot's paths this source still has.
    """
    meta = git(
        git_dir, work_tree, ["show", "-s", "--format=%cI%x00%s", base], cwd=work_tree, check=False
    ).stdout
    when, _sep, subject = meta.partition("\x00")

    def paths(rev: str) -> set[str]:
        listing = git(
            git_dir, work_tree, ["ls-tree", "-r", "--name-only", "-z", rev], cwd=work_tree,
            check=False,
        ).stdout
        return {
            p for p in listing.split("\0")
            if p and p != PAYLOAD_RESERVED_DIR and not p.startswith(PAYLOAD_RESERVED_DIR + "/")
        }

    before, now = paths(base), paths(tree)
    shared = len(before & now)
    if len(before) >= _SAME_TREE_MIN_PATHS and shared < _SAME_TREE_OVERLAP * len(before):
        print(
            f"\nWarning: this vault is new, so it will continue the snapshot chain already on "
            f"{remote} ({branch}), last written {when.strip()} -- \"{subject.strip()}\" -- but "
            f"only {shared} of its {len(before)} files exist in this source.  This does not look "
            "like the same tree.  If it is a different project, stop: put it on another --remote "
            "or --branch, or the two trees share one history (and a --payload-keep run would "
            "expire the first one's snapshots).",
            flush=True,
        )
    else:
        print(
            f"Note: this vault is new, so it continues the snapshot chain already on {remote} "
            f"({branch}), last written {when.strip()} -- \"{subject.strip()}\".  That is how a "
            "second machine joins one backup; for a different tree use another --remote or "
            "--branch.",
            flush=True,
        )


def commit_tree(
    git_dir: Path, work_tree: Path, tree: str, parent: str | None, message: str
) -> str:
    """Write a commit object for ``tree`` on top of ``parent``."""
    args = ["commit-tree", tree]
    if parent:
        args += ["-p", parent]
    args += ["-m", message]
    return git(git_dir, work_tree, args, cwd=work_tree).stdout.strip()


#: Less than this to hash and the serial loop is done in about a second, so a
#: search for the right parallelism would only add start-up cost.
_HASH_MIN_BYTES = 512 * 1024 * 1024

#: The most files hashed at once.  Measured on a 24-core NVMe machine (page
#: cache, so CPU only): 906, 1579, 2815, 4209 and 5140 MiB/s at 1, 2, 4, 8 and
#: 16 threads.  A disk slower than that is found by the search, not assumed.
_HASH_MAX_WORKERS = 16

#: Hashing is steady and its files are quick, so a reading needs far less time
#: than an upload's ten-second window; a 6 GiB tree is hashed in under five
#: seconds, which the upload's 14 seconds per level would never have measured.
_HASH_SETTLE_SECONDS = 1.0
_HASH_WINDOW_SECONDS = 3.0


def hash_workers() -> "tuple[int, bool]":
    """``(ceiling, typed)`` for hashing: ``SEAFILE_SNAPSHOT_HASH_WORKERS`` or the CPU count.

    ``1`` is the plain serial loop, exactly as before the search existed.
    """
    return env_workers(
        "SEAFILE_SNAPSHOT_HASH_WORKERS", os.environ.get("SEAFILE_SNAPSHOT_HASH_WORKERS", ""),
        max(1, min(_HASH_MAX_WORKERS, os.cpu_count() or 1)),
    )


def run_hashing(
    todo: "list[str]",
    sizes: "dict[str, int]",
    work: "Callable[[str], None]",
    meter: _ByteMeter,
    cancel: threading.Event,
    *,
    quiet: bool = False,
    clock: "Callable[[], float]" = time.monotonic,
) -> None:
    """Call ``work(rel)`` for each path in *todo*, hashing several at a time where that pays.

    A first run over a large tree is hours of ``sha256`` on one core when the
    disk could feed several.  Whether it can is a property of the disk, so the
    number of files in flight is searched for (:func:`run_climbing`), starting
    at one: on a spinning disk the search finds that more only seeks, and costs
    a few ten-second windows of a run that is disk-bound anyway.  Below
    ``_HASH_MIN_BYTES``, with one file, or with ``SEAFILE_SNAPSHOT_HASH_WORKERS=1``
    this is the plain loop in the order given.  The manifest does not depend on
    any of it: the caller assembles its entries in path order afterwards.

    ``clock`` is the time the search measures windows with; a test hands it a virtual
    one so that the readings it describes are exact (ROADMAP Z48).
    """
    ceiling, typed = hash_workers()
    total = sum(sizes[rel] for rel in todo)
    if ceiling < 2 or len(todo) < 2 or total < _HASH_MIN_BYTES:
        for rel in todo:
            work(rel)
        return

    def say(line: str) -> None:
        if not quiet:
            print(line, flush=True)

    ceiling = min(ceiling, len(todo))
    say(
        f"payload: hashing {len(todo)} file(s) ({human_bytes(total)}) with "
        + (f"{ceiling} parallel hashers" if typed
           else f"up to {ceiling} parallel hashers, found by measuring")
    )

    # Largest first: the last file in flight is then a small one, not a 100 GiB
    # tail that leaves every other core idle.
    run_climbing(
        sorted(todo, key=lambda rel: (-sizes[rel], rel)), work,
        ceiling=ceiling, meter=meter, exhausted=lambda *_: None,
        start=1, noun="hasher", forced=typed, say=say, abort=cancel.set,
        settle=_HASH_SETTLE_SECONDS, window_seconds=_HASH_WINDOW_SECONDS, clock=clock,
    )


#: A step up in parallelism is kept only if throughput grew by this factor over
#: the best level so far.
_RAMP_GAIN = 1.15

#: How many levels in a row may fail to beat the best before the search stops.
#: One was not enough on the real server: 2 -> 4 writers gained 3-15% (inside
#: the run-to-run noise) and 8 then gained 30% more, so a search that gave up
#: at the first flat step would have stopped at 2 with 50% of the link unused.
_RAMP_PATIENCE = 2

#: Parallel uploads: the old fixed default is now the first guess, so a short
#: upload is no slower than it was, and the ceiling is what 12 writers showed
#: still helping a little (63-69 MiB/s against 61-63 at 8).
_UPLOAD_START_JOBS = 3
_UPLOAD_MAX_JOBS = 16

#: A window ignores this long after a level change (slots filling, TCP slow
#: start), then reads throughput over this long.  Bytes over time, not files
#: completed: the queue is largest-first, and three completions of a 4 GiB file
#: would take an hour to arrive.
_CLIMB_SETTLE_SECONDS = 4.0
_CLIMB_WINDOW_SECONDS = 10.0

#: What a server says when it is being asked for too much at once.
_THROTTLE_STATUS = re.compile(r"HTTP (429|502|503|504)\b")

#: After a push-back the queue pauses this long, and further push-backs inside
#: this long are the same episode (several requests were in flight together).
_THROTTLE_PAUSE_SECONDS = 3.0
_THROTTLE_EPISODE_SECONDS = 10.0


class _Climber:
    """Decides how much parallelism a machine, a disk or a link can use.

    Fed one reading per level (``result``), it doubles the level while the
    reading beats the best so far by ``_RAMP_GAIN``, stops after
    ``_RAMP_PATIENCE`` levels in a row that did not, and settles on the best
    level seen -- never on the last one tried.  Nothing here reads a clock or a
    disk: the driver supplies the readings, so a test can describe any machine.
    """

    def __init__(self, ceiling: int, start: int = 1, forced: bool = False) -> None:
        self.ceiling = max(1, ceiling)
        self.level = min(max(1, start), self.ceiling)
        if forced:
            self.level = self.ceiling
        self.settled = forced
        self.forced = forced
        self.gave_up = False
        self.best_level = self.level
        self.best_rate = 0.0
        self.rates: dict[int, float] = {}
        self._misses = 0
        self._throttled_at = -1e9

    def result(self, rate: float) -> None:
        """The throughput measured at the current level."""
        self.rates[self.level] = rate
        if rate >= self.best_rate * _RAMP_GAIN:
            self.best_level, self.best_rate = self.level, rate
            self._misses = 0
        else:
            self._misses += 1
        if self._misses >= _RAMP_PATIENCE or self.level >= self.ceiling:
            self.level = self.best_level
            self.settled = True
            self.gave_up = self.best_level <= 1
        else:
            self.level = min(self.level * 2, self.ceiling)

    def throttled(self, now: float) -> bool:
        """The server pushed back at this level: halve it, stop searching.

        Several requests in flight answer together, so a second signal within a
        few seconds is the same episode and changes nothing.  Returns whether
        the level changed.  A typed level (``forced``) is never changed: the item
        is still tried again after the pause, at the level the person chose.
        """
        if self.forced:
            return False
        if now - self._throttled_at < _THROTTLE_EPISODE_SECONDS or self.level <= 1:
            return False
        self._throttled_at = now
        self.ceiling = max(1, self.level // 2)
        self.level = self.best_level = self.ceiling
        self.settled = True
        return True


class _RateWindow:
    """Turns ``(time, bytes so far)`` samples into one throughput reading per level."""

    def __init__(self, settle: "float | None" = None, window: "float | None" = None) -> None:
        # Resolved when used, not at import: a test (or a caller) can still change the module's.
        self._settle_for, self._window_for = settle, window
        self.reset(0.0)

    def reset(self, now: float) -> None:
        self._since = now
        self._armed_at: "float | None" = None
        self._armed_total = 0

    def sample(self, now: float, total: int, saturated: bool) -> "float | None":
        """Bytes per second once a full window has run, else ``None``.

        ``saturated`` is whether every slot is busy and more work is queued; a
        reading taken while slots sit empty (the tail of the queue) says
        nothing about the level, so such a window starts over.
        """
        if not saturated:
            self.reset(now)
            return None
        if self._armed_at is None:
            settle = _CLIMB_SETTLE_SECONDS if self._settle_for is None else self._settle_for
            if now - self._since >= settle:
                self._armed_at, self._armed_total = now, total
            return None
        window = _CLIMB_WINDOW_SECONDS if self._window_for is None else self._window_for
        if now - self._armed_at >= window:
            return (total - self._armed_total) / (now - self._armed_at)
        return None


class _ByteMeter:
    """A running total of bytes handed to the network, shared by every worker."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.total = 0

    def add(self, nbytes: int) -> None:
        with self._lock:
            self.total += nbytes


def throttle_status(text: str) -> "str | None":
    """``"502"`` (or 429, 503, 504) when an error message says the server pushed back."""
    found = _THROTTLE_STATUS.search(text)
    return found.group(1) if found else None


def env_workers(name: str, raw: str, default: int) -> "tuple[int, bool]":
    """``(count, typed)`` from *raw*, the value of environment variable *name*, else the default.

    The caller reads the variable itself, with the name spelled out where it is
    read, so the docs guard that cross-checks documented against consulted
    variables can see it.

    A typed number is a setting, so it beats any measurement (exactly that many,
    no search; ``1`` is the plain serial path).  A bad value falls back to the
    default with a warning, because a setting from the environment must never
    fail a run that works.
    """
    raw = raw.strip()
    if not raw:
        return default, False
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        print(
            f"Warning: {name}={raw!r} is not a whole number of at least 1; using {default}.",
            file=sys.stderr,
        )
        return default, False
    return value, True


def climb_line(climber: _Climber, noun: str) -> str:
    """What the search found, in one line (the run's record of what it chose)."""
    by_count = ", ".join(f"{n}: {r / 1048576:.0f}" for n, r in climber.rates.items())
    head = (f"settled on {climber.level}" if climber.settled
            else f"finished while still measuring, at {climber.level}")
    return f"payload: {head} parallel {noun}(s) (MiB/s by count: {by_count})"


def run_climbing(
    items: "list[str]",
    work: "Callable[[str], tuple[str, str] | None]",
    *,
    ceiling: int,
    meter: _ByteMeter,
    exhausted: "Callable[[str, str], None]",
    start: int = _UPLOAD_START_JOBS,
    noun: str = "upload",
    clock: "Callable[[], float]" = time.monotonic,
    poll: float = 1.0,
    forced: bool = False,
    say: "Callable[[str], None] | None" = None,
    abort: "Callable[[], None] | None" = None,
    settle: "float | None" = None,
    window_seconds: "float | None" = None,
) -> _Climber:
    """Run ``work(item)`` over *items*, with a parallelism that is searched for.

    ``work`` returns ``None`` when it is done with the item (success or a
    failure it recorded itself) or ``("throttled", message)`` when the server
    pushed back.  A throttled item goes to the front of the queue again, at most
    twice, and the level is halved for the rest of the run (when it was above
    one); once the tries are spent ``exhausted(item, message)`` is called.
    One line (to *say*, default ``print``) tells what was found, so a slow run
    can be read afterwards.  ``forced`` runs exactly *ceiling* workers with no
    search.  An exception from ``work`` stops the run: *abort* is called first, so
    workers still running can stop at their next block instead of finishing a
    file that may take minutes.
    """
    if say is None:
        def say(line: str) -> None:
            print(line, flush=True)
    climber = _Climber(ceiling, start, forced)
    window = _RateWindow(settle, window_seconds)
    window.reset(clock())
    queue = list(reversed(items))      # pop() from the end = the front of the order
    running: "dict[Any, str]" = {}
    tries: dict[str, int] = {}
    resume_at = 0.0
    said = False
    pool = ThreadPoolExecutor(max_workers=climber.ceiling, thread_name_prefix=f"grs-{noun}")
    try:
        while queue or running:
            now = clock()
            while queue and len(running) < climber.level and now >= resume_at:
                item = queue.pop()
                running[pool.submit(work, item)] = item
            # Judged here, with the slots just filled: after reaping, a finished
            # upload leaves its slot empty for an instant, and judging then made
            # every completion look like an idle tail and reset the window (the
            # first real run never took a reading).
            saturated = bool(queue) and len(running) >= climber.level
            if running:
                done, _ = wait(set(running), timeout=poll, return_when="FIRST_COMPLETED")
            else:
                time.sleep(min(poll, max(0.01, resume_at - now)))
                done = set()
            now = clock()
            for future in done:
                item = running.pop(future)
                outcome = future.result()
                if outcome is None:
                    continue
                if tries.get(item, 0) < 2:
                    tries[item] = tries.get(item, 0) + 1
                    queue.append(item)
                    if climber.throttled(now):
                        say(
                            f"Note: the server pushed back ({outcome[1][:80]}); "
                            f"limiting this run to {climber.level} parallel {noun}s"
                        )
                        window.reset(now)
                    resume_at = now + _THROTTLE_PAUSE_SECONDS
                else:
                    exhausted(item, outcome[1])
            if not climber.settled:
                rate = window.sample(now, meter.total, saturated=saturated)
                if rate is not None:
                    climber.result(rate)
                    window.reset(now)
                    if climber.settled and not said:
                        said = True
                        say(climb_line(climber, noun))
    except BaseException:
        if abort is not None:
            abort()
        raise
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    if climber.rates and not said:
        say(climb_line(climber, noun))
    return climber


#: Fewer files than this and the serial ``git add`` is quick enough that the
#: extra processes would only add start-up cost.
_PREWRITE_MIN_FILES = 2000

#: One ``hash-object`` process gets at most this many files or bytes.  Batches
#: are handed out as workers free up, so one slow batch does not hold the rest,
#: they are small enough for :class:`_Ramp` to take a reading every few seconds
#: on a slow disk, and a batch stays well inside ``GIT_TIMEOUT``.
_PREWRITE_BATCH_FILES = 500
_PREWRITE_BATCH_BYTES = 128 * 1024 * 1024

#: The most writers the ramp may try.  On a 24-core NVMe machine 16 and 24 took
#: the same time; the disk, not the CPU, is the limit by then.
_PREWRITE_MAX_WORKERS = 16


def prewrite_workers() -> "tuple[int, bool]":
    """``(ceiling, forced)``: how many ``git hash-object`` processes may write at once.

    Unset, the ceiling is the CPU count (at most 16) and :class:`_Ramp` finds
    the right number below it.  ``SEAFILE_SNAPSHOT_STAGE_WORKERS=N`` is a
    typed setting, so it wins over the measurement: exactly N, no ramp; ``1``
    turns the step off.  A bad value falls back to the default with a warning,
    because a setting from the environment must never fail a run that works.
    """
    default = max(1, min(_PREWRITE_MAX_WORKERS, os.cpu_count() or 1))
    return env_workers("SEAFILE_SNAPSHOT_STAGE_WORKERS",
                       os.environ.get("SEAFILE_SNAPSHOT_STAGE_WORKERS", ""), default)


class _Ramp:
    """How many writers to run: grow while it pays, stop when it does not.

    More writers helped a lot on an NVMe drive (41.6 s to 17 s for 20,000
    files) and nothing was measured on a spinning disk, where parallel writers
    and readers can only make the head seek -- and the files are then read a
    second time by ``git add``.  So the count is found on the disk in front of
    us, by :class:`_Climber`: one writer first, then doubling while the rate
    grows.  If no level beats one writer, parallelism buys nothing here and the
    step stops (``gave_up``), leaving the rest to ``git add`` -- the price of
    finding out was about ten thousand files read twice.

    This driver takes a reading from a window of ``2 * level + 1`` finished
    batches (files per second between the first and last completion).  Only
    batches *started* inside a window count towards it, so work left over from
    the previous level cannot flatter the new one.  All times are passed in, so
    a test can feed it any disk it can describe.
    """

    def __init__(self, ceiling: int, forced: bool, now: float) -> None:
        self._climber = _Climber(ceiling, 1, forced)
        self._reset(now)

    level = property(lambda self: self._climber.level)
    ceiling = property(lambda self: self._climber.ceiling)
    settled = property(lambda self: self._climber.settled)
    gave_up = property(lambda self: self._climber.gave_up)
    best_rate = property(lambda self: self._climber.best_rate)
    rates = property(lambda self: self._climber.rates)

    def _reset(self, now: float) -> None:
        self._window_start = now
        self._files = 0
        self._batches = 0
        self._first_end = now

    def finished(self, started: float, files: int, ended: float) -> None:
        if self.settled or started < self._window_start:
            return
        # The rate is read between the first and the last completion of the
        # window, not from its start: the first batches of a level are still
        # filling the new writers, and timing from the start made 4 writers
        # look no better than 2 on a drive where 8 were 2.3x faster than 1.
        if self._batches == 0:
            self._first_end = ended
        else:
            self._files += files
        self._batches += 1
        if self._batches < 2 * self.level + 1:
            return
        self._climber.result(self._files / max(ended - self._first_end, 1e-9))
        self._reset(ended)


def stall_limit_after_prewrite(seconds: float) -> float:
    """The no-progress limit for the ``git add`` that follows a pre-write.

    The watchdog counts bytes newly present under ``objects``.  After a
    pre-write that final ``add`` writes nothing -- every object is already
    there (measured: the object store is byte-identical before and after) -- so
    on a disk where reading the tree back takes longer than the limit, a
    healthy run would be killed as stalled.  Reading and hashing what was just
    written cannot take much longer than writing it did, so the limit is the
    larger of the usual one and three times the write pass.
    """
    usual = _stall_limit_from_env()
    limit = max(usual, 3.0 * seconds)
    if limit > usual:
        # DESIGN section 3.5: say what was chosen.  A run killed by this limit on a
        # disk nobody has measured is otherwise indistinguishable from a hung one.
        print(
            f"staging: the write pass took {seconds:.0f} s, so the final add may go "
            f"{limit:.0f} s without writing anything (the usual limit is {usual:g} s; "
            "SEAFILE_SNAPSHOT_STALL_LIMIT sets it)",
            file=sys.stderr,
        )
    return limit


def _listed_changes(git_dir: Path, work_tree: Path) -> "dict[str, None]":
    """Untracked (ignored ones included) and modified paths, as ``ls-files`` spells them.

    A nested repository comes back with its trailing slash.  Deleted files are
    listed as modified; whoever uses the result drops them against a list of what
    exists.
    """
    found: dict[str, None] = {}
    for flag in ("-o", "-m"):
        listing = git(git_dir, work_tree, ["ls-files", "-z", flag], cwd=work_tree).stdout
        for entry in listing.split("\0"):
            if entry:
                found[entry] = None
    return found


def paths_to_stage(git_dir: Path, work_tree: Path, kept: list[str]) -> list[str]:
    """The members of *kept* that ``git add`` has anything to do for, in *kept*'s order.

    Handing ``git add`` a path list makes it match every path of the list against
    every path of the index, so the cost grows with the square of the tree:
    measured with every path of an unchanged tree listed, 20,000 files took 3.9 s,
    40,000 took 18 s and 80,000 took 76 s, against 0.1 s for ``git add .`` -- and
    222,000 files, 2,600 of them new, took 22 minutes.  An unchanged tracked file
    needs nothing from ``add`` (its stat data in the index already says so), so
    only the untracked and modified ones are listed.

    ``update-index --refresh`` goes first: a file that was only touched (new
    modification time, same bytes) is brought up to date in the index, as ``add``
    would have, instead of being read again by every later run.
    """
    git(git_dir, work_tree, ["update-index", "-q", "--refresh"], cwd=work_tree, check=False)
    changed = {entry.rstrip("/") for entry in _listed_changes(git_dir, work_tree)}
    return [path for path in kept if path in changed]


#: From this many paths the list goes to ``update-index`` instead of ``add``.  Both
#: gave the same blobs, modes and trees in every comparison (``ExoticReplacementTests``,
#: ``SpecialFileAndNameTests``), but ``add`` matches every listed path against the
#: index and ``update-index --stdin`` does not.  With the objects already written, a first run
#: on scratch trees took 14.1 s with ``add`` and 10.1 s with ``update-index`` for
#: 20,000 files, and 121.5 s against 43.0 s for 80,000 (identical trees); the
#: first grows faster than the file count, the second with it.
_INDEX_ROUTE_MIN_PATHS = 10_000

#: ...and from this many *path x index entry* pairs, whatever the path count: ``add``'s
#: matching costs both, so a short list into a large index is slow too.  Measured
#: (be01e37 review, DS G2.1): 2,600 changed paths into a 30,000-entry index took 3.82 s
#: with ``add`` and 1.74 s with ``update-index``; that product, 78 million, is the
#: switch.  A 222,000-file vault with a few hundred changes crosses it; the usual
#: small run on a small tree does not.
_INDEX_ROUTE_MIN_WORK = 2_600 * 30_000


def index_entry_count(git_dir: Path) -> int:
    """The number of entries the index records, read from its 12-byte header; 0 if unknown.

    ``DIRC``, a version, then the count, big-endian -- the same in index versions 2 to 4.
    No git process: the answer only chooses between two routes that give the same index.
    """
    try:
        with open(git_dir / "index", "rb") as fh:
            header = fh.read(12)
    except OSError:
        return 0
    if len(header) < 12 or header[:4] != b"DIRC":
        return 0
    return int.from_bytes(header[8:12], "big")


#: How git compares names under ``core.ignorecase``: ASCII letters only (its name hash
#: and ``fspathcmp`` fold A-Z and nothing else).  ``str.casefold`` is wider -- sharp s
#: (U+00DF) is ``ss``, the ligature U+FB01 is ``fi`` -- and NTFS keeps those as
#: different names, so a fold that wide respelled a new ``stra<U+00DF>e/b.txt`` onto
#: ``strasse/b.txt``, which does not exist, and the file was dropped from the snapshot
#: without a word (review 4f1cdd4, opus-5.5 G3.1).
_GIT_CASE_FOLD = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def ignorecase_key(path: str) -> str:
    """*path* as git compares it under ``core.ignorecase``: ASCII letters folded, nothing else."""
    return path.translate(_GIT_CASE_FOLD)


def spell_like_index(paths: list[str], indexed: list[str], work_tree: Path) -> list[str]:
    """*paths*, each spelled the way the index already spells it or its directories.

    Only for a vault where git ignores case (``core.ignorecase``).  There ``git add``
    files a new path under the spelling the index already has for its directory:
    after ``d`` -> ``D`` on disk, ``D/new.txt`` is recorded as ``d/new.txt``.
    ``update-index`` takes the path as given, so the long-list route recorded
    ``D/new.txt`` beside ``d/x.txt`` -- two directories in the tree, and two on a
    restore to a filesystem that keeps case (ROADMAP X2).  Spelling the list the
    way ``add`` would makes the two routes record the same tree.

    Names are compared the way git compares them (:func:`ignorecase_key`), and a
    respelling is kept only when the respelled path is there on disk under *work_tree*: a
    spelling the filesystem does not resolve to the same file would name a path that
    does not exist, and staging drops a path that does not exist.
    """
    files = {ignorecase_key(path): path for path in indexed}
    folders: dict[str, str] = {}
    for path in indexed:
        parts = path.split("/")[:-1]
        for depth in range(1, len(parts) + 1):
            folder = "/".join(parts[:depth])
            folders.setdefault(ignorecase_key(folder), folder)
    def resolves(respelled: str) -> bool:
        # The extended-length form: a plain stat past 260 characters answers False
        # on a Windows without LongPathsEnabled (review 06cc623, glm G1.1).
        return os.path.lexists(extended_path(work_tree / respelled))

    spelled = []
    for path in paths:
        known = files.get(ignorecase_key(path))
        if known is not None and (known == path or resolves(known)):
            spelled.append(known)
            continue
        parts = path.split("/")
        respelled = path
        for depth in range(len(parts) - 1, 0, -1):
            known_folder = folders.get(ignorecase_key("/".join(parts[:depth])))
            if known_folder is not None:
                candidate = known_folder + "/" + "/".join(parts[depth:])
                if candidate == path or resolves(candidate):
                    respelled = candidate
                break
        spelled.append(respelled)
    return spelled


def staging_commands(
    paths: list[str], work_tree: Path, index_entries: int = 0,
    spell: "Callable[[list[str]], list[str]] | None" = None,
) -> "tuple[list[tuple[list[str], str]], list[str]]":
    """``([(git arguments, stdin), ...], drop_first)``: how to record *paths* in the index.

    A short list is one ``add`` with every path, as it always was.  From
    ``_INDEX_ROUTE_MIN_PATHS`` paths on -- or when the paths times the
    *index_entries* already recorded reach ``_INDEX_ROUTE_MIN_WORK`` -- the files go
    to ``update-index`` and
    **a path that is a directory on disk still goes to ``add``**: a tracked file
    that was replaced by a directory, which is rare, so that list is short.
    ``update-index`` refuses a directory, and skipping it was worse than refusing:
    ``add`` records a directory that holds its own ``.git`` as a gitlink, which
    the embedded-repository step then replaces with the repository's files, and an
    empty directory (or one holding only excluded files) is how ``add`` learns
    that the old file entry is gone.  Leaving the directory out lost the files of
    a nested repository that took a file's place, and kept the old file for an
    empty directory (both found by running the two routes through the same history
    in ``ExoticReplacementTests``).  The directories run first, so the entries they
    displace are gone before the files are added.

    ``--replace`` is what ``add`` passes too: a file that took the place of a
    directory (or the reverse) drops the entries it displaces.

    A path that no longer exists is left out and returned in *drop_first*, for the
    caller to remove from the index before staging.  The list is made before the
    pre-write, which can run for many minutes, and a scratch file deleted in that
    time failed the whole run (measured: ``add`` stops with ``pathspec 'x' did not
    match any files``, ``update-index`` with ``does not exist and --remove not
    passed``, rc 128 either way).  A file deleted from the tree is a file deleted
    from the snapshot.  ``update-index`` is also given ``--remove``, so one that
    vanishes in the few milliseconds after this check is dropped the same way.
    No path left means no command: ``add`` stops on an empty list.
    """
    use_index = (
        len(paths) >= _INDEX_ROUTE_MIN_PATHS
        or len(paths) * max(0, index_entries) >= _INDEX_ROUTE_MIN_WORK
    )
    files: list[str] = []
    directories: list[str] = []
    drop_first: list[str] = []
    for path in paths:
        try:
            mode = os.lstat(extended_path(work_tree / path)).st_mode
        except (FileNotFoundError, NotADirectoryError):
            drop_first.append(path)
            continue
        except OSError:
            files.append(path)  # unreadable is git's to report, not ours to hide
            continue
        (directories if use_index and stat.S_ISDIR(mode) else files).append(path)
    add = ["add", "-A", "-f", "--pathspec-from-file=-", "--pathspec-file-nul"]
    commands: list[tuple[list[str], str]] = []
    if not use_index:
        if files:
            commands.append((add, "\0".join(files) + "\0"))
        return commands, drop_first
    if directories:
        commands.append((add, "\0".join(directories) + "\0"))
    if files:
        # *spell* respells a path the way a folding vault's index already spells its folder: right
        # for ``update-index``, which takes a path as given.  ``git add`` does that respelling
        # itself, and a pathspec already respelled matched nothing once a second pathspec made it
        # walk from the root: a new file in a folder renamed by case was left out, exit 0 (review
        # c305b0a, fable-S1-9; shipped since 0.9.23).
        listed = spell(files) if spell is not None else files
        commands.append((["update-index", "--add", "--remove", "--replace", "-z", "--stdin"],
                         "\0".join(listed) + "\0"))
    return commands, drop_first


#: ``git add`` fails when a file shrinks or is replaced between its stat and its
#: read.  A file that was being written a moment ago is usually still when the
#: run is a minute old, so the same add is tried again before the run is given up.
_CHANGED_WHILE_READ = ("short read while indexing", "unstable object source data")
_READ_RETRIES = 2
_READ_RETRY_PAUSE_SECONDS = 2.0


def add_retrying(run: "Callable[[], Any]") -> Any:
    """``run()``, tried again (twice, after a pause) when git saw a file change mid-read.

    Only that failure is retried.  The first attempt left no index behind, and
    the objects it wrote are reused, so a retry costs little; a file that is
    still changing on the last try fails the run with git's own message.
    """
    for attempt in range(_READ_RETRIES + 1):
        try:
            return run()
        except SnapshotError as exc:
            text = str(exc)
            if attempt == _READ_RETRIES or not any(m in text for m in _CHANGED_WHILE_READ):
                raise
            named = re.search(r"short read while indexing (.+)", text)
            print(
                f"staging: {named.group(1).strip() if named else 'a file'} changed while git was "
                f"reading it; trying again in {_READ_RETRY_PAUSE_SECONDS:g} s "
                f"({attempt + 1} of {_READ_RETRIES})",
                file=sys.stderr,
            )
            time.sleep(_READ_RETRY_PAUSE_SECONDS)


def _prewrite_candidates(
    git_dir: Path, work_tree: Path, only: "set[str] | None"
) -> list[tuple[str, int]]:
    """``(path, size)`` of the files ``git add`` would have to read and write.

    Untracked files (ignored ones included -- ``add -f`` takes them) and files
    git sees as modified.  An unchanged tracked file is left out: the stat cache
    already knows it, and hashing it here would re-read the whole tree on every
    incremental run.  Only regular files go in: ``hash-object`` follows a
    symlink and would store the target's bytes where ``add`` stores the link's
    text, and a FIFO would hang it.  A name ``--stdin-paths`` cannot carry (a
    newline, or a leading quote it would unquote) is left to ``add``.
    """
    out: list[tuple[str, int]] = []
    for path in _listed_changes(git_dir, work_tree):
        if path.endswith("/"):
            continue
        if only is not None and path not in only:
            continue
        if "\n" in path or "\r" in path or path.startswith('"'):
            continue
        try:
            info = os.lstat(extended_path(work_tree / path))
        except OSError:
            continue  # vanished since the listing; add will say so if it matters
        if stat.S_ISREG(info.st_mode):
            out.append((path, info.st_size))
    return out


def _prewrite_batches(files: list[tuple[str, int]]) -> list[list[str]]:
    batches: list[list[str]] = []
    current: list[str] = []
    size = 0
    for path, nbytes in files:
        if current and (
            len(current) >= _PREWRITE_BATCH_FILES or size + nbytes > _PREWRITE_BATCH_BYTES
        ):
            batches.append(current)
            current, size = [], 0
        current.append(path)
        size += nbytes
    if current:
        batches.append(current)
    return batches


def prewrite_objects(
    git_dir: Path,
    work_tree: Path,
    only: "set[str] | None" = None,
    expect_bytes: int = 0,
) -> "tuple[int, float]":
    """Write the loose objects ``git add`` is about to write, several at a time.

    ``git add`` hashes, deflates and writes one file after another.  Measured on
    20,000 files (254 MiB) on NVMe: 41.6 s alone; 21.5 s with 8 processes
    writing the objects first and ``add`` after; 17 s with 16.  The writing is
    most of the cost and parallelises *where the disk allows it* (see
    :class:`_Ramp`); the index update stays in ``add``, which still reads each
    file (and finds its object already there), because only ``add`` records the
    stat data that makes the next run cheap.  The tree it produces is
    byte-identical (compared by ``write-tree``).

    This is an optimisation and nothing depends on it: a batch that fails (a
    file changed or vanished under ``hash-object``) is dropped without a word,
    the unwritten files are written by the ``add`` that follows, and that
    ``add`` owns every error message.  ``only`` limits the step to the paths the
    caller has already decided to stage, so an excluded file is never opened.
    Returns ``(files handed to workers, seconds spent)``; ``(0, 0.0)`` when the step
    was skipped.
    """
    ceiling, forced = prewrite_workers()
    if ceiling < 2:
        return 0, 0.0
    files = _prewrite_candidates(git_dir, work_tree, only)
    if len(files) < _PREWRITE_MIN_FILES:
        return 0, 0.0
    batches = _prewrite_batches(files)
    total = sum(n for _, n in files)
    ceiling = min(ceiling, len(batches))
    print(
        f"staging: writing {len(files)} file(s) ({human_bytes(total)}) with "
        + (f"{ceiling} parallel git processes" if forced
           else f"up to {ceiling} parallel git processes, found by measuring"),
        file=sys.stderr,
    )
    stop = threading.Event()

    def write(batch: list[str]) -> None:
        if stop.is_set():
            return
        try:
            git(
                git_dir, work_tree, ["hash-object", "-w", "--stdin-paths"],
                cwd=work_tree, check=False, stdin="\n".join(batch) + "\n",
            )
        except SnapshotError:
            pass  # a timed-out batch is the serial add's to redo

    objects = git_dir / "objects"
    baseline = _dir_size(objects)
    start = last_line = time.monotonic()
    ramp = _Ramp(ceiling, forced, start)
    queue = list(reversed(batches))
    running: "dict[Any, tuple[float, int]]" = {}
    written = 0
    pool = ThreadPoolExecutor(max_workers=ceiling, thread_name_prefix="grs-prewrite")
    try:
        while running or (queue and not ramp.gave_up):
            while queue and not ramp.gave_up and len(running) < ramp.level:
                batch = queue.pop()
                running[pool.submit(write, batch)] = (time.monotonic(), len(batch))
            done, _ = wait(set(running), timeout=1.0, return_when="FIRST_COMPLETED")
            now = time.monotonic()
            for future in done:
                began, count = running.pop(future)
                written += count
                ramp.finished(began, count, now)
            if now - last_line >= STATUS_INTERVAL:
                last_line = now
                growth = max(0, _dir_size(objects) - baseline)
                sys.stderr.write(
                    _status_line("staging the tree", now - start, growth, objects, expect_bytes)
                    + "\n"
                )
                sys.stderr.flush()
    except BaseException:
        stop.set()
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    pool.shutdown()
    if ramp.gave_up:
        tried = ", ".join(f"{n}: {r:.0f}" for n, r in ramp.rates.items())
        print(
            f"staging: parallel writing did not help on this disk (files/s by process count: "
            f"{tried}); the remaining {len(files) - written} file(s) are left to git add",
            file=sys.stderr,
        )
    elif not forced:
        tried = ", ".join(f"{n}: {r:.0f}" for n, r in ramp.rates.items())
        print(
            f"staging: {'settled on' if ramp.settled else 'was still trying, at'} "
            f"{ramp.level} parallel git process(es) (files/s by process count: {tried})",
            file=sys.stderr,
        )
    return written, time.monotonic() - start


def retyped_to_directory(git_dir: Path, work_tree: Path) -> tuple[list[str], list[str]]:
    """Tracked files that are now directories, and which of those hold their own ``.git``.

    ``ls-files -c`` still names the old file and ``-o`` does not repeat the path, so it went to ``git add``,
    which walks into the directory.  If a repository without a commit sits in it, ``add`` stopped every rerun
    with "does not have a commit checked out": for the directory itself (review c305b0a fable-S1-4) and for a
    plain folder that holds one (found by the widened differential fuzz).  A type change shows in ``-m``; the
    folder's own files are listed by ``-o`` and the stale pass drops the old file, and a repository among them
    is left to the walk of embedded repositories.
    """
    listed = git(git_dir, work_tree, ["ls-files", "-z", "-m"], cwd=work_tree).stdout.split("\0")
    folders, repositories = [], []
    for path in filter(None, listed):
        here = Path(work_tree) / path
        if os.path.islink(extended_path(here)) or not os.path.isdir(extended_path(here)):
            continue
        folders.append(path)
        if os.path.exists(extended_path(here / ".git")):
            repositories.append(path)
    return folders, repositories


def release_links_that_became_files(git_dir: Path, work_tree: Path) -> list[str]:
    """Drop the index entry of a link that is a regular file now, when git has no symlinks.

    With ``core.symlinks`` off (a Windows git without the privilege, a FAT volume) git ignores a change
    from link to file and keeps mode ``120000`` for the new bytes, so the tree recorded a link whose target
    is the file's content and a restore on another machine made that link (found by the exotic differential
    fuzz, seed 11019).  The entry goes out of the index and ``add`` writes it again as the file it is.
    Returns the paths released.
    """
    setting = git(git_dir, work_tree, ["config", "--bool", "core.symlinks"], cwd=work_tree, check=False)
    if setting.stdout.strip() != "false":
        return []
    listing = git(git_dir, work_tree, ["ls-files", "-s", "-z"], cwd=work_tree).stdout
    released = []
    for entry in filter(None, listing.split("\0")):
        meta, _, path = entry.partition("\t")
        if not meta.startswith("120000"):
            continue
        here = Path(work_tree) / path
        if (os.path.lexists(extended_path(here)) and not os.path.islink(extended_path(here))
                and not os.path.isdir(extended_path(here))):
            released.append(path)
    if released:
        index_info = "".join(f"0 {'0' * 40}\t{path}\0" for path in released)
        git(git_dir, work_tree, ["update-index", "-z", "--index-info"], cwd=work_tree, stdin=index_info)
    return released


def unstattable_entries(git_dir: Path, work_tree: Path) -> list[str]:
    """Index paths git calls deleted although the file system did not say they are gone.

    ``ls-files --deleted`` lists a path for any ``lstat`` error and exits 0, so a folder that lost
    its search bit, or a share that answers with an I/O error, dropped its files from the snapshot
    (or kept their old content) with exit 0 (review r55)."""
    listed = git(git_dir, work_tree, ["ls-files", "-z", "--deleted"], cwd=work_tree).stdout
    return [path for path in filter(None, listed.split("\0")) if lstat_says(work_tree / path) == "unreadable"]


class AnchoredExclude(str):
    """A directory the tool found itself: it names that one, never others of the same name deeper.
    A pattern a person typed keeps meaning "at any depth": narrowing one would start uploading what
    it left out until now, a ``.env`` among them (review r57)."""


def lstat_says(path: Path) -> str:
    """``"there"``, ``"gone"`` or ``"unreadable"``: only the file system saying so makes a file gone."""
    try:
        os.lstat(extended_path(path))
    except (FileNotFoundError, NotADirectoryError):
        return "gone"
    except OSError as exc:
        return "gone" if getattr(exc, "winerror", None) == 123 else "unreadable"   # 123: no such name here
    return "there"


def links_leaving_the_source(git_dir: Path, work_tree: Path) -> list[str]:
    """Captured symlinks to a folder outside the source: the link is stored, nothing under it."""
    inside = os.path.join(os.path.realpath(work_tree), "")
    found: list[str] = []
    for entry in git(git_dir, work_tree, ["ls-files", "-s", "-z"], cwd=work_tree).stdout.split("\0"):
        if entry.startswith("120000 "):
            path = entry.split("\t", 1)[1]
            full = extended_path(work_tree / path)
            if os.path.isdir(full) and not os.path.join(os.path.realpath(work_tree / path), "").startswith(inside):
                found.append(path)
    return found


#: How many paths to hand to a single ``update-index`` invocation.  A tree can
#: hold far more matches than one command line can carry, and Windows' limit is
#: the smallest of the platforms this runs on.
_INDEX_BATCH = 500


def exclude_matches(path: str, pattern: str) -> bool:
    """Whether ``path`` (a slash-separated index path) matches ``pattern``.

    Deliberately *not* ``git rm``'s pathspec semantics, which are the wrong
    shape here and fail silently.  A literal pathspec is anchored at the tree
    root, so ``--exclude node_modules`` removes the top-level ``node_modules/``
    and leaves ``packages/api/node_modules/`` in the snapshot -- measured on a
    tree holding ``node_modules/x.js``, ``pkg/node_modules/y.js`` and
    ``a/b/node_modules/z.js``, where it removed one of the three.

    The rule used instead is the one people expect:

    * the pattern as a path *prefix* -- ``--exclude packages/web/build``
      excludes everything under it, and matches case-insensitively so one
      command line excludes the same set on every platform;
    * ``fnmatch`` against the whole path, which is what makes a wildcard work
      (``*.pyc`` matches ``a/b/c.pyc``: fnmatch's ``*`` crosses ``/``); or
      * any single path *component* equal to the pattern (case-insensitively),
      which is what makes a bare name mean "a directory by that name, at any
      depth".

    Both sides are compared in Unicode Normalization Form C: a source holding a
    decomposed name (``cafe\\u0301.txt``, the spelling a macOS tool or an HFS+
    volume writes) against the composed pattern a user types does not match
    byte-for-byte, and the file sailed into the snapshot behind the user's back
    (REVIEW.iq3_s E3, reproduced on Linux).  The comparison already ignores
    case; normalisation is the same concession to humans typing patterns.
    """
    # The pattern travels the same road as the index: forward slashes, no
    # trailing slash, and -- so one command line means one snapshot -- a case
    # comparison that does not depend on the OS (T-11/SNAP-06; index paths are
    # case-sensitive data, and fnmatch's normcase would make Windows behave
    # differently from every other platform).
    anchored = isinstance(pattern, AnchoredExclude)       # found by the tool: that folder only (r55)
    pattern = pattern.strip().replace("\\", "/").rstrip("/")
    # ``./x`` and ``/x`` are read as ``x``; they matched nothing once, and the file was committed (S1-3).
    while pattern.startswith("./"):
        pattern = pattern[2:]
    pattern = pattern.lstrip("/")
    if not pattern:
        return False
    path = unicodedata.normalize("NFC", path)
    pattern = unicodedata.normalize("NFC", pattern)
    # A pattern naming a directory prefix (--exclude packages/web/build)
    # excludes everything inside it -- the more-precise spelling must exclude
    # at least as much as the bare name it refines (SNAP-03).
    if path == pattern or path.startswith(pattern + "/"):
        return True
    # Folded here, not by ``fnmatch``: its ``normcase`` folds on Windows and nowhere else, so
    # ``*.pyc`` excluded ``FOO.PYC`` on one platform only (review 134c8af, gemini-4-hydrogen-E3).
    if fnmatch.fnmatchcase(path.lower(), pattern.lower()):
        return True
    # Wildcard patterns keep their fnmatch shape, so match the prefix form of
    # those too; the component check is exact (and case-sensitive both ways)
    # so a bare name still means "a directory by that name, at any depth".
    if any(ch in pattern for ch in "*?[") and fnmatch.fnmatchcase(path.lower(), pattern.lower() + "/*"):
        return True
    parts = [component.lower() for component in path.split("/")]
    pattern_parts = [component.lower() for component in pattern.split("/")]
    # Multi-segment patterns match the path's leading components (the
    # prefix rule, case-insensitively); single-segment ones match any
    # component.
    if anchored or len(pattern_parts) > 1:
        return parts[: len(pattern_parts)] == pattern_parts
    return pattern_parts[0] in parts


def drop_from_index(git_dir: Path, work_tree: Path, paths: list[str]) -> None:
    """Remove *paths* from the vault index, in batches.

    ``update-index --force-remove`` with NUL-separated paths on stdin, rather
    than one ``git rm`` per path: the matching is ours (see
    :func:`exclude_matches`), and batching keeps the argument list short -- a
    tree with a large ``node_modules`` holds far more paths than one command
    line can carry, and Windows' limit is the smallest of the platforms this
    runs on.
    """
    for start in range(0, len(paths), _INDEX_BATCH):
        batch = paths[start : start + _INDEX_BATCH]
        git(
            git_dir,
            work_tree,
            ["update-index", "--force-remove", "-z", "--stdin"],
            cwd=work_tree,
            stdin="\0".join(batch) + "\0",
        )


def apply_excludes(git_dir: Path, work_tree: Path, excludes: list[str]) -> list[str]:
    """Drop index paths matching *excludes*; return what was dropped.

    This is the post-staging **safety net**, not the mechanism: staging already
    skips excluded paths (see :func:`stageable_paths`), so a non-empty return
    means a path reached the index that the pre-filter did not account for --
    worth knowing about, and worth not letting into a snapshot.
    """
    if not excludes:
        return []
    listing = git(git_dir, work_tree, ["ls-files", "-z"], cwd=work_tree).stdout
    dropped = [
        path
        for path in listing.split("\0")
        if path and any(exclude_matches(path, pat) for pat in excludes)
    ]
    if dropped:
        drop_from_index(git_dir, work_tree, dropped)
    return dropped


#: What git prints (and exits 0 after) for a directory it cannot read.  An
#: unreadable *file* is an error and stops the run; an unreadable *directory*
#: is only this warning, and everything under it silently missing from the
#: snapshot is exactly the failure a backup must not have.
_UNREADABLE_DIR = re.compile(r"could not open directory '([^']+)'")


def unreadable_directories(*stderr_texts: "str | None") -> list[str]:
    """Directories git said it could not open, from the stderr of staging commands."""
    found: list[str] = []
    for text in stderr_texts:
        for match in _UNREADABLE_DIR.finditer(text or ""):
            path = match.group(1).rstrip("/")
            if path not in found:
                found.append(path)
    return found


def stageable_paths(
    git_dir: Path,
    work_tree: Path,
    nested_out: "list[str] | None" = None,
    warnings_out: "list[str] | None" = None,
) -> list[str]:
    """Every path ``git add -A -f .`` would consider, as the index spells it.

    ``ls-files -c -o`` *without* ``--exclude-standard``: ``-c`` is what is
    already staged and ``-o`` everything untracked **including ignored files**,
    which is exactly the set ``-f`` forces in -- adding ``--exclude-standard``
    would silently drop the ignored files that ``-f`` exists to capture.

    Two adjustments make the list safe to hand back as literal pathspecs (the
    git environment sets ``GIT_LITERAL_PATHSPECS=1``, so these names are never
    read as globs).  A nested repository is reported as ``nested/`` while the
    index records it as ``nested``, so the trailing slash goes.  And
    ``--deleted`` entries are dropped: they are in the index but gone from disk,
    and a pathspec naming a missing file makes ``git add`` fail outright ("did
    not match any files") rather than staging the deletion.
    """
    listed = git(git_dir, work_tree, ["ls-files", "-z", "-c", "-o"], cwd=work_tree)
    listing = listed.stdout
    if warnings_out is not None:
        warnings_out.extend(unreadable_directories(listed.stderr))
    deleted = {
        path.rstrip("/")
        for path in git(
            git_dir, work_tree, ["ls-files", "-z", "--deleted"], cwd=work_tree
        ).stdout.split("\0")
        if path
    }
    entries = [entry for entry in listing.split("\0") if entry]
    if nested_out is not None:
        # A trailing slash marks a directory with its own .git.  The caller
        # captures those by walking them; handing them to ``git add`` is what
        # failed for one with no commit.
        nested_out.extend(e.rstrip("/") for e in entries if e.endswith("/"))
        entries = [e for e in entries if not e.endswith("/")]
        retyped, repos = retyped_to_directory(git_dir, work_tree)
        if retyped:
            nested_out.extend(repos)
            entries = [e for e in entries if e not in set(retyped)]
    return [
        path
        for path in (entry.rstrip("/") for entry in entries)
        if path not in deleted
    ]


def build_snapshot(
    git_dir: Path,
    work_tree: Path,
    parent: str | None,
    excludes: list[str],
    message: str,
    make_commit: bool = True,
    skip_paths: "frozenset[str] | None" = None,
    manifest: "dict[str, Any] | None" = None,
    capture_embedded: bool = True,
    embedded_report: "list[tuple[str, int]] | None" = None,
    record_mtimes: bool = False,
    staging_bytes: int = 0,
) -> tuple[str, str | None, list[str]]:
    """Stage the tree into the vault index and write a commit object.

    ``staging_bytes`` is the estimate of what staging will add to the object
    store; it only lets the heartbeat say how much is expected.

    Excluded paths are filtered out **before** staging.  ``git add -A -f .``
    reads, hashes and writes a loose object for every file in the tree and only
    then lets :func:`apply_excludes` drop the matching entries, so excluded bulk
    -- a 2 GB ``node_modules``, say -- is read, compressed and left in the
    object store on every run; and because the excluded paths never reach the
    index, the stat cache cannot help, so each run re-reads them (B2).  The file
    list is enumerated instead and the survivors handed to git, so an excluded
    path is never opened.  With no exclusions there is nothing to filter and the
    plain ``add`` is used unchanged.

    Returns ``(tree, commit, excluded)``, where ``commit`` is ``None`` when the
    tree is identical to ``parent`` -- an unchanged run should not pile up empty
    commits -- or when ``make_commit`` is false: a preview stops at the tree,
    because a commit would need an identity the preview has deliberately not
    written, and every report the preview prints is derived from the tree
    alone.  ``parent`` is passed in rather than read from the branch, because
    the caller may have just re-based on the remote tip.  The branch is *not*
    moved here: that is the caller's job, so a dry run can stop one step short.

    An embedded repository is captured as its files (:func:`inline_embedded_repositories`)
    unless ``capture_embedded`` is false; each one is appended to ``embedded_report``.
    """
    release_links_that_became_files(git_dir, work_tree)
    reserved = (work_tree / PAYLOAD_RESERVED_DIR).exists()
    # A clock probe a killed run left at the root must not be captured.
    probe_debris = any(is_clock_probe_debris(p.name) for p in work_tree.glob(_PROBE_PREFIX + "*"))
    # Windows: git follows a junction and the walks that decide payload and
    # embedded-repository capture do not, so the three would disagree about
    # what the tree is.  Paths behind a junction are left out and reported; that
    # needs the candidate list, hence the filtered route on Windows.
    behind_junction = _junction_filter(work_tree) if os.name == "nt" else None
    filtered = bool(excludes or skip_paths or reserved or probe_debris or behind_junction)
    excluded: list[str] = []
    unreadable: list[str] = unstattable_entries(git_dir, work_tree)
    prewritten = False
    # After a pre-write the final add writes no object, so growth cannot show it
    # is alive; its limit follows the time the write pass took.
    stall: "float | None | _UnsetStall" = _UNSET_STALL
    # What the final add is still expected to write.  After a pre-write that is nothing:
    # the heartbeat extrapolates from growth, and growth near zero against the whole
    # tree's size read "at most 11h27m left" on a run that finished in two minutes.
    add_expects = staging_bytes
    if not filtered:
        wrote, spent = prewrite_objects(git_dir, work_tree, expect_bytes=staging_bytes)
        prewritten = bool(wrote)
        if prewritten:
            stall = stall_limit_after_prewrite(spent)
            add_expects = 0
        try:
            added = add_retrying(lambda: git(
                git_dir,
                work_tree,
                ["add", "-A", "-f", "."],
                cwd=work_tree,
                status="staging the tree",
                measure_dir=git_dir / "objects",
                expect_bytes=add_expects,
                stall_limit=stall,
            ))
            unreadable.extend(unreadable_directories(added.stderr))
        except SnapshotError as exc:
            # A directory with its own .git and no commit cannot be recorded
            # as a commit id; the filtered route captures its files instead.
            if "does not have a commit checked out" not in str(exc):
                raise
            filtered = True
    if filtered:
        nested: list[str] = []
        candidates = stageable_paths(
            git_dir, work_tree, nested_out=nested if capture_embedded else None,
            warnings_out=unreadable,
        )
        if behind_junction is not None:
            dropped = [p for p in candidates if behind_junction(p)] + [
                d for d in nested if behind_junction(d, True)
            ]
            if dropped:
                gone = set(dropped)
                candidates = [p for p in candidates if p not in gone]
                nested = [p for p in nested if p not in gone]
                print(
                    f"\nWarning: {len(dropped)} path(s) are behind a Windows junction and were not "
                    f"captured (git would follow the junction, the payload walk does not, so "
                    f"neither is done):\n  " + "\n  ".join(dropped[:10])
                    + (f"\n  ... and {len(dropped) - 10} more" if len(dropped) > 10 else "")
                    + "\nMove what they point at inside the tree, or --exclude the junction."
                )
        if os.name == "nt":
            candidates, nested = leave_out_unaddressable(candidates, nested, unreadable)
        excluded = [
            path
            for path in candidates
            if any(exclude_matches(path, pat) for pat in excludes)
        ]
        excluded_set = set(excluded)
        # Payload files are not excluded in the user's sense -- they are
        # recorded in the manifest and live on the server -- so they are
        # kept out of the index without being reported as excluded.
        # The two sides' Unicode forms are compared only for one file (macOS):
        # see payload_skip_matcher.
        skipped = payload_skip_matcher(work_tree, skip_paths)
        kept = [
            path for path in candidates
            if path not in excluded_set
            and not skipped(path)
            and path != PAYLOAD_RESERVED_DIR
            and not path.startswith(PAYLOAD_RESERVED_DIR + "/")
            and not is_clock_probe_debris(path)
        ]
        kept_set = set(kept)
        # Only the new and modified paths go to `add` (see paths_to_stage): the
        # rest of `kept` is already in the index, and listing it all made a run
        # on 222,000 files spend 22 minutes matching paths.
        to_stage = paths_to_stage(git_dir, work_tree, kept) if kept else []
        if kept:
            print(
                f"staging: {len(to_stage)} of {len(kept)} path(s) are new or changed; "
                "the rest are already in the vault index",
                file=sys.stderr,
            )
        if to_stage and not prewritten:
            wrote, spent = prewrite_objects(
                git_dir, work_tree, only=set(to_stage), expect_bytes=staging_bytes
            )
            if wrote:
                stall = stall_limit_after_prewrite(spent)
                add_expects = 0
        folded = git(git_dir, work_tree, ["config", "--bool", "core.ignorecase"],
                     cwd=work_tree, check=False).stdout.strip() == "true"
        if to_stage:
            # Respelled only for ``update-index`` (see staging_commands); the index is listed
            # only when that route is taken on a vault that folds case.
            commands, drop_first = staging_commands(
                to_stage, work_tree, index_entry_count(git_dir),
                spell=(lambda listed: spell_like_index(listed, index_paths(git_dir, work_tree), work_tree))
                if folded else None,
            )
            if drop_first:
                drop_from_index(git_dir, work_tree, drop_first)
            for stage_args, stage_stdin in commands:
                def stage_once(a: list[str] = stage_args, i: str = stage_stdin) -> Any:
                    return git(
                        git_dir,
                        work_tree,
                        a,
                        cwd=work_tree,
                        stdin=i,
                        status="staging the tree",
                        measure_dir=git_dir / "objects",
                        expect_bytes=add_expects,
                        stall_limit=stall,
                    )

                try:
                    added = add_retrying(stage_once)
                    unreadable.extend(unreadable_directories(added.stderr))
                except SnapshotError as exc:
                    if "does not have a commit checked out" not in str(exc):
                        raise
                    raise SnapshotError(
                        "a directory in the source is a git repository with no commit, which cannot "
                        "be recorded as a commit id (--no-embedded-repos). Leave that flag out to "
                        "capture its files, or --exclude the directory.\n" + str(exc)
                    ) from None
        # `git add` stages no deletion through a pathspec, and this index
        # persists between runs, so anything it still holds that is not in
        # `kept` -- a file deleted from the source, or one an exclude now
        # covers -- has to be dropped explicitly.
        indexed = git(git_dir, work_tree, ["ls-files", "-z"], cwd=work_tree).stdout
        # Where git ignores case (Windows, macOS: core.ignorecase) the index keeps the
        # spelling it first met, so a new file in a directory renamed `d` -> `D` is
        # indexed as `d/new.txt` while the listing says `D/new.txt`.  Compared as
        # written, the file just staged was "stale" and was dropped, on every run.
        # The comparison is git's own (ASCII letters only, `ignorecase_key`):
        # `casefold` kept an indexed `STRASSE.txt` for a disk that holds only the
        # sharp-s spelling, a different file there.
        kept_known = {ignorecase_key(p) for p in kept_set} if folded else kept_set
        stale = [
            path for path in indexed.split("\0")
            if path and (ignorecase_key(path) if folded else path) not in kept_known
        ]
        stale += [p for p in case_twins(work_tree, kept) if p not in set(stale)]  # only ever one file twice
        if stale:
            drop_from_index(git_dir, work_tree, stale)
        # The pre-filter above is the mechanism; this is the net under it, so a
        # path that reached the index anyway is reported rather than shipped.
        missed = apply_excludes(git_dir, work_tree, excludes)
        if missed:
            excluded = sorted(set(excluded) | set(missed))
        extra_dirs = [
            d for d in nested
            if not any(exclude_matches(d, pat) for pat in excludes)
        ]
    else:
        extra_dirs = []
        drop_twin_spellings(git_dir, work_tree)

    # Embedded repositories: their files (the default), or their commit id.
    # Decided from the *directories* that hold a .git, not from gitlinks in the
    # index: from the second run on the index already holds the files, so a
    # gitlink-based test saw nothing and silently ignored the flag.  The walk
    # appends to ``unreadable``: git cannot warn about a directory inside a
    # repository it refuses to enter, so its stderr guard is blind there.
    handle_embedded_repositories(
        git_dir, work_tree, excludes, skip_paths,
        capture=capture_embedded, extra_dirs=extra_dirs, report=embedded_report,
        unreadable=unreadable,
    )

    unreadable = [
        d for d in dict.fromkeys(unreadable)
        if not any(exclude_matches(d, pat) for pat in excludes)
    ]
    if unreadable:
        raise SnapshotError(
            f"{len(unreadable)} path(s) could not be "
            "read, so what they are, or hold, "
            "is not in the snapshot:\n  "
            + "\n  ".join(unreadable[:10])
            + (f"\n  ... and {len(unreadable) - 10} more" if len(unreadable) > 10 else "")
            + "\nMake them readable, or leave them out on purpose with --exclude."
        )

    if record_mtimes:
        record_mtimes_in_index(git_dir, work_tree, parent)

    if manifest is not None:
        add_manifest_to_index(git_dir, work_tree, manifest)
    tree = git(git_dir, work_tree, ["write-tree"], cwd=work_tree).stdout.strip()

    if not make_commit:
        return tree, None, excluded

    if parent:
        parent_tree = git(
            git_dir, work_tree, ["rev-parse", f"{parent}^{{tree}}"], cwd=work_tree
        ).stdout.strip()
        if parent_tree == tree:
            return tree, None, excluded

    return tree, commit_tree(git_dir, work_tree, tree, parent, with_tool_trailer(message)), excluded


def describe_tree(git_dir: Path, work_tree: Path, tree: str) -> tuple[int, int]:
    """Return ``(file_count, total_bytes)`` for a tree."""
    listing = git(
        git_dir, work_tree, ["ls-tree", "-r", "-l", "--full-tree", tree], cwd=work_tree
    ).stdout
    count = 0
    total = 0
    for line in listing.splitlines():
        if not line.strip():
            continue
        count += 1
        meta = line.split("\t", 1)[0].split()
        if len(meta) >= 4 and meta[3].isdigit():
            total += int(meta[3])
    return count, total


def find_gitlinks(git_dir: Path, work_tree: Path, tree: str) -> list[str]:
    """Paths recorded as gitlinks -- embedded repositories whose contents are absent.

    ``git add`` records a directory that contains its own ``.git`` as a single
    reference to that repository's commit, and the commit is *not* copied.  A
    restore therefore produces a broken directory rather than the files, which
    is silent data loss in something sold as a full backup.
    """
    # ``-z``: without it a non-ASCII path comes back C-quoted under the default core.quotepath.
    listing = git(git_dir, work_tree, ["ls-tree", "-r", "-z", tree], cwd=work_tree).stdout
    return [
        entry.split("\t", 1)[1]
        for entry in listing.split("\0")
        if entry.startswith("160000 commit ")
    ]


#: Names that mean "this file is a credential".  Matched against the basename,
#: except for the ones containing a slash, which are matched against the path.
SECRET_PATTERNS = (
    ".env",
    ".env.*",
    "*.env",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "id_rsa*",
    "id_dsa*",
    "id_ecdsa*",
    "id_ed25519*",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    "credentials",
    "credentials.json",
    "secrets.*",
    "*.secret",
    ".aws/credentials",
    ".ssh/*",
)


def find_secrets(paths: list[str]) -> list[str]:
    """Return the captured paths that look like credentials.

    The tool backs up ``.env`` and private keys quite happily -- that is what a
    *full* backup means.  But Git history is permanent, so the moment before the
    first push is the last moment the user can still choose a different remote.
    Saying so costs one line; not saying so is how secrets end up in a library
    someone else can read.

    A pattern with a slash (``.ssh/*``) names a location, not a filename, so it
    is matched against the whole path -- but anchored at any depth, not just
    the tree root: ``deploy/.ssh/known_hosts`` must be caught as readily as a
    top-level ``.ssh`` directory.

    Files of installed packages (``site-packages``, ``node_modules``) are not the
    user's credentials: certifi's ``cacert.pem`` is a public CA bundle, and a
    warning that cries wolf on every virtualenv teaches people to ignore it.
    """
    found: list[str] = []
    for path in paths:
        parts = path.split("/")
        if "site-packages" in parts[:-1] or "node_modules" in parts[:-1]:
            continue
        name = parts[-1]
        for pattern in SECRET_PATTERNS:
            if "/" in pattern:
                if fnmatch.fnmatchcase(path.lower(), pattern.lower()) or fnmatch.fnmatchcase(
                    path.lower(), f"*/{pattern}".lower()
                ):
                    found.append(path)
                    break
            elif fnmatch.fnmatchcase(name.lower(), pattern.lower()):
                found.append(path)
                break
    return found


#: The last ``index_paths`` answer, by the index file it was read from.  A run asked
#: for it three times over an index that had not changed (three ``ls-files`` of the
#: whole index, seconds each on a 222,910-file vault).  git replaces the index by
#: renaming a new file into place, so a write changes its identity and size or time.
_INDEX_LISTING: "dict[tuple, list[str]]" = {}


def index_paths(git_dir: Path, work_tree: Path) -> list[str]:
    """Every path staged in the vault's index."""
    try:
        info = (git_dir / "index").stat()
        key: "tuple | None" = (str(git_dir), str(work_tree), info.st_ino, info.st_size,
                               info.st_mtime_ns)
    except OSError:
        key = None
    if key is not None and key in _INDEX_LISTING:
        return list(_INDEX_LISTING[key])
    listing = git(git_dir, work_tree, ["ls-files", "-z"], cwd=work_tree).stdout
    paths = [path for path in listing.split("\0") if path]
    if key is not None:
        _INDEX_LISTING.clear()
        _INDEX_LISTING[key] = list(paths)
    return paths


def source_tracked_paths(source: Path) -> list[str]:
    """Paths the source's own git repository tracks (a plain folder: those of the repositories under it).

    Read-only (``ls-files`` writes nothing).  Used so that a *recommended*
    exclude never drops source the user has committed: ``build`` also names
    ``tools/build/make.py``.
    """
    if not repository_at(source):
        return embedded_tracked_paths_walk(source)
    said = ask_repository(source, ["ls-files", "-z"], of_the_work_tree=True) or ""
    return [p for p in said.split("\0") if p] + embedded_tracked_paths(source)


def find_virtualenvs(source: Path, excludes: list[str]) -> list[str]:
    """Directories under *source* that are Python virtualenvs, as index-style paths.

    A virtualenv is a directory holding ``pyvenv.cfg``; the name says nothing
    (``.venv-audit``, ``env``, ``py312``).  The walk does not descend into one, into
    ``.git``, into anything *excludes* already covers, or through a Windows
    junction (git does not follow it either).  The source's own ``pyvenv.cfg`` is
    not a virtualenv *inside* it, so the root is never reported.
    """
    found: list[str] = []
    root = str(source)
    for dirpath, dirnames, filenames in walk_long(root):
        rel = os.path.relpath(dirpath, root).replace(os.sep, "/")
        if rel != "." and "pyvenv.cfg" in filenames:
            found.append(rel)
            dirnames[:] = []
            continue
        keep = []
        for name in dirnames:
            child = name if rel == "." else f"{rel}/{name}"
            if name == ".git" or any(exclude_matches(child, pat) for pat in excludes):
                continue
            try:
                if getattr(os.lstat(extended_path(Path(dirpath, name))), "st_file_attributes", 0) & 0x400:
                    continue
            except OSError:
                continue  # vanished between the listing and the stat; not a venv either way
            keep.append(name)
        dirnames[:] = keep
    return sorted(found)


def excluded_summary(excluded: list[str], excludes: "list[str] | tuple[str, ...]" = (),
                     limit: int = 30) -> str:
    """What an exclude left out, by name: a count, then each excluded directory with its files.

    A count alone let ``--default-excludes`` drop a never-committed ``src/build``
    without the person ever seeing the name.  Each path is credited to the
    shallowest directory an exclude pattern matches (so ``node_modules`` is one line,
    not one per package), to the glob when a file matched one (``*.pyc``), and
    otherwise to its own directory.
    """
    def label(path: str) -> str:
        parts = path.split("/")
        for n in range(1, len(parts) + 1):
            prefix = "/".join(parts[:n])
            for pattern in excludes:
                if exclude_matches(prefix, pattern):
                    if n == len(parts) and any(ch in pattern for ch in "*?["):
                        return pattern
                    return prefix
        return "/".join(parts[:-1]) or path

    counts: dict[str, int] = {}
    for path in excluded:
        name = label(path)
        counts[name] = counts.get(name, 0) + 1
    lines = [f"excluded: {len(excluded)} path(s) left out:"]
    for name in sorted(counts)[:limit]:
        lines.append(f"  {name}  ({counts[name]} file(s))")
    if len(counts) > limit:
        lines.append(f"  ... and {len(counts) - limit} more")
    return chr(10).join(lines)


def suggest_excludes(
    git_dir: Path, work_tree: Path, excluded: list[str]
) -> list[str]:
    """Name reproducible junk that was captured, and how to leave it out.

    Deliberately a *suggestion* and not a default.  A snapshot is a backup; the
    one failure that cannot be forgiven is a backup that quietly omitted the file
    that mattered.  ``node_modules`` is reproducible and ``.env`` is not, and the
    tool cannot tell them apart -- so it captures everything, and points at what
    is merely bulky.

    Returns the patterns found (for testing); prints the advice.
    """
    present = {pattern for pattern in RECOMMENDED_EXCLUDES} - set(excluded)
    listing = git(
        git_dir, work_tree, ["ls-files", "-z"], cwd=work_tree
    ).stdout
    paths = [p for p in listing.split("\0") if p]
    found: list[str] = []
    for pattern in sorted(present):
        hit = any(exclude_matches(path, pattern) for path in paths)
        if hit:
            found.append(pattern)
    # A virtualenv under any name (``.venv-audit``, ``env``, ``py312``): ``pyvenv.cfg``
    # is what makes it one, and it is rebuilt from a requirements file.  Not named
    # when an exclude already covers it.
    for path in paths:
        if path.endswith("/pyvenv.cfg"):
            venv = path[: -len("/pyvenv.cfg")]
            if not any(exclude_matches(venv, pat) for pat in [*excluded, *found]):
                found.append(venv)
    if not found:
        return []
    flags = " ".join(f"--exclude {p!r}" for p in found)
    print(
        f"\nWarning: the snapshot includes reproducible build output that is "
        f"usually not worth\nbacking up.  Leave it out next time with "
        f"--default-excludes, or explicitly:\n  {flags}"
    )
    return found


# -- Embedded repositories (see 70_stage.py) ---------------------------------------


def embedded_repositories(git_dir: Path, work_tree: Path) -> list[str]:
    """Paths the vault index holds as gitlinks (``160000``): a repository, not its files."""
    listing = git(git_dir, work_tree, ["ls-files", "-s", "-z"], cwd=work_tree).stdout
    found: list[str] = []
    for entry in listing.split("\0"):
        meta, _sep, path = entry.partition("\t")
        if path and meta.startswith("160000 "):
            found.append(path)
    return found


def _files_of_repository(
    root: Path, prefix: str, unreadable: "list[str] | None" = None, excludes: "list[str] | None" = None
) -> list[str]:
    """Index paths for everything under *root* except ``.git`` itself.

    ``os.walk`` rather than ``git ls-files``: git treats a directory holding a
    ``.git`` as one opaque thing and will not list what is inside it, which is
    the very reason the contents were missing.  A symlink is its own entry (git
    stores the link, not its target), and a junction is not followed, as in
    :func:`_walk_sizes`.  A repository nested inside this one is walked on the
    same terms, so depth does not matter.

    ``unreadable`` collects directories the walk cannot open.  git cannot warn
    about a directory it refuses to enter, so its stderr guard (70_stage)
    covers the rest of the tree but is structurally blind here; without this,
    an unreadable directory inside an embedded repository left a hole in a
    "full" backup with exit 0 (REVIEW.iq3_s E1, reproduced on Linux).
    """
    found: list[str] = []

    def _deny(err: OSError) -> None:
        if unreadable is not None:
            # The directory that could not be opened, so --exclude on it (as the error says) can match it.
            named = os.fspath(err.filename) if getattr(err, "filename", None) else ""
            try:
                rel = os.path.relpath(named, root).replace(os.sep, "/") if named else ""
            except ValueError:
                rel = ""
            unreadable.append(
                f"{prefix}/{rel}".rstrip("/") if rel and not rel.startswith("..") else prefix.rstrip("/")
            )

    for dirpath, dirnames, filenames in walk_long(root, onerror=_deny):
        keep: list[str] = []
        for name in dirnames:
            full = os.path.join(dirpath, name)
            if name == ".git":
                continue
            if excludes and any(
                exclude_matches(f"{prefix}/{os.path.relpath(full, root)}".replace(os.sep, "/"), pat)
                for pat in excludes
            ):
                continue  # left out on purpose: do not open it, and do not fail on it (gemini-S1-2)
            try:
                is_link = os.path.islink(extended_path(Path(full)))
                is_reparse = bool(
                    getattr(os.lstat(extended_path(Path(full))), "st_file_attributes", 0) & 0x400
                )
            except OSError:
                # Not "vanished": a path the stat cannot reach (past 260 characters without
                # long-path support) read so dropped the folder and everything under it with
                # exit 0 (fable-G0.2).  A real vanish is also reported; running again settles it.
                if unreadable is not None:
                    unreadable.append(f"{prefix}/{os.path.relpath(full, root)}".replace(os.sep, "/"))
                continue
            if is_link:
                found.append(f"{prefix}/{os.path.relpath(full, root)}".replace(os.sep, "/"))
            elif not is_reparse:
                keep.append(name)
        dirnames[:] = keep
        for name in filenames:
            if name == ".git":  # a submodule's or linked worktree's pointer file
                continue
            full = os.path.join(dirpath, name)
            if _is_special_file(full):  # git skips a FIFO or socket; update-index refuses one (fable-S1-7)
                continue
            found.append(f"{prefix}/{os.path.relpath(full, root)}".replace(os.sep, "/"))
    return found


def _is_special_file(path: str) -> bool:
    """A FIFO, socket or device node: not something git records, so not something to hand ``update-index``."""
    try:
        mode = os.lstat(extended_path(Path(path))).st_mode
    except OSError:
        return False  # unreadable here is reported where it is read; do not hide it as "special"
    return stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode) or stat.S_ISCHR(mode) or stat.S_ISBLK(mode)


def _one_directory(work_tree: Path, a: str, b: str) -> bool:
    """Whether two spellings name the same directory (a folding disk: ``G.BIN`` and ``g.bin``).

    A file replaced by a repository is listed under the index's old spelling and found under the disk's
    new one; capturing both put every file in twice, as ``G.BIN/x`` and ``g.bin/x``, and the next run's
    ``git add`` refused the alias.  Same folded key and ``samestat``, so two real directories on a case-sensitive
    disk are never merged.
    """
    if _skip_key(a) != _skip_key(b):
        return False
    try:
        return os.path.samestat(os.lstat(extended_path(work_tree / a)), os.lstat(extended_path(work_tree / b)))
    except OSError:
        return False


def inline_embedded_repositories(
    git_dir: Path,
    work_tree: Path,
    excludes: list[str],
    skip_paths: "frozenset[str] | None" = None,
    extra_dirs: "list[str] | None" = None,
    unreadable: "list[str] | None" = None,
) -> list[tuple[str, int]]:
    """Replace each gitlink in the index by the files under it; ``[(path, files)]``.

    ``git add`` records a directory that has its own ``.git`` as a pointer to that
    repository's commit and copies nothing, so a restore produced an empty
    directory in something sold as a *full* backup.  The working tree is what a
    snapshot is for, so the files go in -- ignored ones too, like everywhere else
    in the tree, and subject to ``--exclude`` and to payload mode.  The nested
    ``.git`` is not captured: the snapshot has the files as they were, not the
    repository's history, and the report says so.

    The index is written with ``update-index`` rather than ``add`` because
    ``add`` goes through the same directory scan that refuses to look inside.
    """
    links = embedded_repositories(git_dir, work_tree)
    for extra in extra_dirs or ():
        if extra not in links and not any(_one_directory(work_tree, extra, link) for link in links):
            links.append(extra)  # a repository with no commit has no gitlink
    if not links:
        return []
    skipped = payload_skip_matcher(work_tree, skip_paths)
    drop_from_index(git_dir, work_tree, links)
    report: list[tuple[str, int]] = []
    for link in links:
        root = work_tree / link
        # extended_path: a plain is_dir past 260 characters answers False on a Windows without
        # LongPathsEnabled and the repository vanished from the snapshot, exit 0 (fable-G0.1).
        files = _files_of_repository(root, link, unreadable, excludes) if extended_path(root).is_dir() else []
        files = [
            path for path in files
            if not any(exclude_matches(path, pat) for pat in excludes)
            and not skipped(path)
        ]
        for start in range(0, len(files), _INDEX_BATCH):
            batch = files[start : start + _INDEX_BATCH]
            git(
                git_dir,
                work_tree,
                ["update-index", "--add", "-z", "--stdin"],
                cwd=work_tree,
                stdin="\0".join(batch) + "\0",
                # It hashes and writes the objects, so growth is measurable: the watchdog, not the plain
                # wall clock, bounds a batch of large files (review c305b0a fable-S1-6).
                status="staging an embedded repository",
                measure_dir=git_dir / "objects",
            )
        report.append((link, len(files)))
    return report


def embedded_note(report: list[tuple[str, int]]) -> str:
    """The notice printed when embedded repositories were captured as plain files."""
    lines = [
        "\nNote: these paths are embedded git repositories.  Their files were captured "
        "as ordinary\nfiles; their .git directories (history, branches, stashes) were not:"
    ]
    lines += [f"  {path} ({count} file(s))" for path, count in report]
    lines.append("  Back the history up separately, or pass --no-embedded-repos to record "
                 "only each repository's commit id.")
    return "\n".join(lines)


def _junction_filter(work_tree: Path) -> Any:
    """A predicate: is this index path behind a Windows junction (a reparse-point directory)?

    Symlinks are not junctions (git stores a symlink as itself); only a
    directory reparse point that is not a symlink is followed by git for
    Windows and by nothing else here.
    """
    cache: dict[str, bool] = {}

    def is_junction(directory: str) -> bool:
        if directory not in cache:
            try:
                st = os.lstat(extended_path(work_tree / directory))
                cache[directory] = bool(
                    getattr(st, "st_file_attributes", 0) & 0x400 and not stat.S_ISLNK(st.st_mode)
                )
            except OSError:
                cache[directory] = False
        return cache[directory]

    def behind(rel: str, self_too: bool = False) -> bool:
        # ``self_too`` is for a directory that is itself the thing being
        # considered (a nested repository): a junction *to* a repository is
        # followed just as one above it is.
        parent = rel if self_too else rel.rpartition("/")[0]
        while parent:
            if is_junction(parent):
                return True
            parent = parent.rpartition("/")[0]
        return False

    return behind


def leave_out_unaddressable(
    candidates: list[str], nested: list[str], unreadable: list[str],
) -> tuple[list[str], list[str]]:
    """*candidates* and *nested* without the paths Windows cannot address, which are named in a warning.

    A tree that came from Linux, an archive or a share can hold ``CON``, ``aux.txt``, ``dir.`` or a folder whose
    name ends in a space.  Win32 cannot open them under that name, so ``git add`` stopped the whole run on the
    first one with ``unable to index file 'CON'`` (rc=128), and a rerun stopped the same way.  The rest of the
    tree is still a snapshot; these paths are left out and listed, as a path behind a junction is.  A folder git
    could not open for that reason (``dir.``) is in *unreadable*: it moves from there to the warning, since the
    rename is the remedy, and what is in it is not listed.
    """
    gone = {path for path in (*candidates, *nested) if windows_name_problem(path.rstrip("/")) is not None}
    for folder in [d for d in unreadable if windows_name_problem(d) is not None]:
        unreadable.remove(folder)
        gone.add(folder + "/")
    if not gone:
        return candidates, nested
    listed = sorted(gone)
    print(
        f"\nWarning: {len(listed)} path(s) have a name Windows cannot open (a reserved device name, or a name "
        "ending in a dot or a space), so they were not captured:\n  " + "\n  ".join(listed[:10])
        + (f"\n  ... and {len(listed) - 10} more" if len(listed) > 10 else "")
        + "\nRename them to have them captured."
    )
    return [p for p in candidates if p not in gone], [p for p in nested if p not in gone]


def embedded_roots(paths: list[str], work_tree: Path) -> list[str]:
    """The directories (never the source root) that hold their own ``.git`` and contain *paths*."""
    exists: dict[str, bool] = {}
    roots: set[str] = set()
    for path in paths:
        prefix = ""
        for part in path.split("/")[:-1]:
            prefix = f"{prefix}/{part}" if prefix else part
            if prefix not in exists:
                exists[prefix] = os.path.lexists(extended_path(work_tree / prefix / ".git"))
            if exists[prefix]:
                roots.add(prefix)
    return sorted(roots)


def handle_embedded_repositories(
    git_dir: Path,
    work_tree: Path,
    excludes: list[str],
    skip_paths: "frozenset[str] | None",
    *,
    capture: bool,
    extra_dirs: "list[str] | None" = None,
    report: "list[tuple[str, int]] | None" = None,
    unreadable: "list[str] | None" = None,
) -> None:
    """Leave the index holding every embedded repository the way the run asked.

    With ``capture`` (the default) the files go in, gitlinks and repositories
    with no commit included.  Without it each embedded repository is recorded
    as its commit id again, and any files an earlier run captured are removed,
    so the flag means the same on the second run as on the first.  ``report``
    receives ``(directory, files)`` for every embedded repository whose files
    are in the snapshot, on every run (the note that their history is not
    captured used to be printed on the first run only).  ``unreadable`` is the
    list build_snapshot's refusal reads: a directory inside an embedded
    repository the walk cannot open lands there, because git's own warning
    cannot see inside one.
    """
    if capture:
        inline_embedded_repositories(
            git_dir, work_tree, excludes, skip_paths, extra_dirs, unreadable
        )
    paths = index_paths(git_dir, work_tree)
    if capture and embedded_roots(paths, work_tree):
        # A repository renamed by case is staged under its new name only now, after the run's own
        # clean-up of old spellings: without this its files were recorded twice.
        drop_twin_spellings(git_dir, work_tree)
        paths = index_paths(git_dir, work_tree)
    # Outermost repositories only: a repository inside another is part of that
    # one's files, and its own gitlink would make "a file and a directory".
    outer: list[str] = []
    for root in embedded_roots(paths, work_tree):
        if not any(root.startswith(kept + "/") for kept in outer):
            outer.append(root)
    if not outer:
        return
    under: dict[str, list[str]] = {root: [] for root in outer}
    outer_set = set(outer)
    for path in paths:  # one pass: the nearest enclosing root claims the path
        ancestor = path.rpartition("/")[0]
        while ancestor:
            if ancestor in outer_set:
                under[ancestor].append(path)
                break
            ancestor = ancestor.rpartition("/")[0]
    if capture:
        if report is not None:
            for root in outer:
                report.append((root, len(under[root])))
        return
    # Opt-out: the commit id, not the files -- of the *nested* repository.  The
    # vault's own git directory must not be consulted for it: ``git()`` always
    # passes --git-dir, so a ``-C`` through it names the vault's HEAD.
    env = dict(os.environ)
    for var in _REPO_ENV_VARS:
        env.pop(var, None)
    for root in outer:
        if not under[root]:
            continue
        # The directory is asked, not its ancestors: a ``.git`` that is not a repository (an
        # empty folder left by an interrupted clone) made ``rev-parse`` walk up and answer with
        # the *source's* HEAD, which was then recorded as the directory's commit (fable-S1-2).
        env["GIT_CEILING_DIRECTORIES"] = str((work_tree / root).parent)
        head = _run(
            ["git", "-C", str(work_tree / root), "rev-parse", "--verify", "-q", "HEAD"],
            text=True, encoding="utf-8", errors="replace",
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
        )
        sha = head.stdout.strip() if head.returncode == 0 else ""
        if not sha:
            raise SnapshotError(
                f"{root} is a git repository with no commit, which cannot be recorded as a "
                "commit id (--no-embedded-repos). Leave that flag out to capture its files, "
                "or --exclude the directory."
            )
        drop_from_index(git_dir, work_tree, under[root])
        git(
            git_dir, work_tree,
            ["update-index", "--add", "--cacheinfo", f"160000,{sha},{root}"],
            cwd=work_tree,
        )


def _skip_key(path: str) -> str:
    """The spelling two names of one file share: NFC, case folded (every letter, not only ASCII).

    NTFS and APFS fold more than ASCII, so ``Über.dat`` renamed to ``über.dat`` is one file there
    (review 134c8af, fable-G1.1).  A key that is too wide only asks ``samestat`` more often: it
    alone decides whether two names are one file.
    """
    return unicodedata.normalize("NFC", path).casefold()


def embedded_tracked_paths(source: Path) -> list[str]:
    """Paths tracked by the repositories embedded directly in the source's own repository.

    The outer repository lists a nested one as a single untracked directory, so a recommended exclude such
    as ``node_modules`` was held against its own tracked list only and dropped what the nested repository
    had committed (the sibling of review c305b0a fable-S4-1).  Only a nested repository that git reports as
    a directory of its own is read, one level deep.
    """
    said = ask_repository(source, ["ls-files", "-z", "-o", "--exclude-standard", "--directory"], of_the_work_tree=True) or ""
    found: list[str] = []
    for entry in said.split("\0"):
        rel = entry.rstrip("/")
        if not rel or not entry.endswith("/") or not extended_path(source / rel / ".git").exists():
            continue
        found.extend(f"{rel}/{path}" for path in _tracked_of_nested(source / rel, rel))
    return found


def _tracked_of_nested(folder: Path, rel: str) -> list[str]:
    """What a repository inside the source tracks.  One git cannot read is said, not fatal: a stale worktree link must not stop every backup."""
    try:
        said = ask_repository(folder, ["ls-files", "-z"], of_the_work_tree=True) or ""
    except SnapshotError as exc:
        print(f"Warning: git cannot list what {rel} tracks, so a recommended exclude may leave out files it has committed. {exc}", file=sys.stderr, flush=True)
        return []
    return [p for p in said.split("\0") if p]


def embedded_tracked_paths_walk(source: Path) -> list[str]:
    """Paths tracked by the repositories found under a source that is not itself a repository.

    The same question as ``embedded_tracked_paths``, asked of a plain folder: there is no outer repository
    to list the nested ones, so the folder is walked (not into ``.git``, ``node_modules`` or a repository
    already found: that one lists its own).  Without it the fixed excludes were held against nothing and
    dropped what a nested repository had committed (AA73, the non-repository variant of fable-S4-1).
    """
    root = str(source)
    found: list[str] = []
    for dirpath, dirnames, _files in walk_long(root):
        if dirpath != root and extended_path(Path(dirpath) / ".git").exists():
            dirnames[:] = []
            rel = os.path.relpath(dirpath, root).replace(os.sep, "/")
            found.extend(f"{rel}/{path}" for path in _tracked_of_nested(Path(dirpath), rel))
            continue
        dirnames[:] = [name for name in dirnames if name not in (".git", "node_modules")]
    return found


def old_spellings(work_tree: Path, paths: "list[str]") -> list[str]:
    """Of *paths*, the ones that are the old spelling of a file the disk lists under another.

    NTFS and APFS fold every letter, git folds A-Z only (and APFS folds more than NTFS: ``straße.txt`` answers
    ``lstat`` as ``STRASSE.TXT``), so a file renamed by case leaves its old index entry answering ``lstat``.  Names of
    one folded spelling are twins; the live one is the spelling its folder lists (NFC, as macOS lists NFD); the others
    go when ``samestat`` says they are the same file.  Not "staged now": a rename makes both spellings look new to
    git, so both were staged and neither was old (fuzz seed 2094 on macOS).  Only groups of two or more are looked
    at, so a tree without twins costs nothing.
    """
    groups: dict[str, list[str]] = {}
    for path in paths:
        groups.setdefault(_skip_key(path), []).append(path)
    twins = [members for members in groups.values() if len(members) > 1]
    if not twins:
        return []
    listings: dict[str, set[str]] = {}

    def spelled_as_on_disk(path: str) -> bool:
        folder = ""
        for part in path.split("/"):
            if folder not in listings:
                try:
                    listings[folder] = {unicodedata.normalize("NFC", n) for n in os.listdir(extended_path(work_tree / folder))}
                except OSError:
                    return True    # cannot tell: keep
            if unicodedata.normalize("NFC", part) not in listings[folder]:
                return False
            folder = f"{folder}/{part}" if folder else part
        return True

    old: list[str] = []
    for members in twins:
        live = [m for m in members if spelled_as_on_disk(m)]
        for path in (m for m in members if m not in live) if live else ():
            try:
                here = os.lstat(extended_path(work_tree / path))
                if any(os.path.samestat(here, os.lstat(extended_path(work_tree / new))) for new in live):
                    old.append(path)
            except OSError:
                continue
    return old


def deeper_exclude_note(excluded: "list[str]", excludes: "list[str] | tuple[str, ...]") -> str:
    """What a pattern typed with a leading ``/`` left out below the top folder, or ``""``.

    ``/private`` reads as "the top folder's private" and means every ``private`` at any depth.  The
    meaning stays (narrowing it would start uploading what is left out today, r57); it is said.
    """
    lines: list[str] = []
    for pattern in excludes:
        name = pattern.replace("\\", "/").rstrip("/")
        if isinstance(pattern, AnchoredExclude) or not name.startswith("/"):
            continue
        name = name.lstrip("/").lower()
        if not name or "/" in name:
            continue      # two parts or more already match from the top only
        deeper: set[str] = set()
        for path in excluded:
            parts = path.split("/")
            if fnmatch.fnmatchcase(parts[0].lower(), name):
                continue
            for n in range(1, len(parts)):
                if fnmatch.fnmatchcase(parts[n].lower(), name):
                    deeper.add("/".join(parts[: n + 1]))
                    break
        if deeper:
            shown = ", ".join(sorted(deeper)[:5]) + (f" and {len(deeper) - 5} more" if len(deeper) > 5 else "")
            lines.append(
                f"Note: --exclude {pattern!r} also left out {shown}: the leading '/' does not limit "
                "it to the top folder. To exclude one folder only, give its path with two parts or "
                "more, for example 'parent/name'."
            )
    return chr(10).join(lines)


def case_twins(work_tree: Path, kept: list[str]) -> list[str]:
    """Index entries that are the old spelling of a file kept under a new one (the filtered route).

    A file renamed by the case of a non-ASCII letter (``Über.txt`` -> ``über.txt``) is one file to NTFS and
    APFS and two to git: the old entry still answers ``lstat``, so it stayed in every snapshot beside the new
    name (review c305b0a fable-S1-10).  ``old_spellings`` says which is old.
    """
    return old_spellings(work_tree, kept)


def drop_twin_spellings(git_dir: Path, work_tree: Path) -> None:
    """After staging: drop an index entry that is the old spelling of a file.

    ``case_twins`` does this for the filtered route; the unfiltered route (every run on macOS and Linux with no
    exclude) never read the index, so ``Über.txt`` renamed to ``über.txt`` stayed in every snapshot beside the new
    name on APFS (review c305b0a fable-S1-10, reproduced on macOS CI).  Only index entries sharing a folded name are
    looked at, so a tree without twins costs one ``ls-files``.
    """
    # Also in a vault made case-sensitive for one folder of a folding source: a file renamed by case
    # elsewhere still answers to its old name.  Two real files are never one `samestat`, so both stay.
    # One call for both: a run's git calls are budgeted (GitCallBudgetTests).
    rules = git(git_dir, work_tree, ["config", "--bool", "--get-regexp", r"^(core\.ignorecase|snapshot\.casepairs)$"],
                cwd=work_tree, check=False).stdout
    if not any(line.endswith(" true") for line in rules.splitlines()):
        return
    entries = [p for p in git(git_dir, work_tree, ["ls-files", "-z"], cwd=work_tree).stdout.split("\0") if p]
    old = old_spellings(work_tree, entries)
    if old:
        drop_from_index(git_dir, work_tree, old)


def payload_skip_matcher(work_tree: Path, skip_paths: Any) -> Any:
    """``skipped(path)``: is *path* one of the payload files kept out of the index?

    macOS hands the walk decomposed (NFD) names while git reports them precomposed,
    so the two are compared in one form -- but only when they are one file.  On NTFS
    and ext4 ``cafe\u0301.bin`` and ``caf\u00e9.bin`` are two files, and comparing
    their NFC forms alone dropped the small one from git while only the large one
    was in the manifest: lost, exit 0 (review 06cc623, gemini E1).

    The same for case: under ``core.ignorecase`` git reports a tracked file by its *index*
    spelling and the payload walk by the disk's, so ``model.dat`` renamed to ``Model.dat``
    and grown past the size went into git and the manifest both (review 9fe723f, fable-G1.1).
    The key folds ASCII case as git does; ``samestat`` still decides whether they are one file,
    so two files that differ only by case on a case-sensitive disk stay two.
    """
    exact = set(skip_paths or ())
    by_form: dict[str, list[str]] = {}
    for path in exact:
        by_form.setdefault(_skip_key(path), []).append(path)

    def skipped(path: str) -> bool:
        if path in exact:
            return True
        others = by_form.get(_skip_key(path))
        if not others:
            return False
        try:
            # The long-path form: a plain lstat past 260 characters fails on a Windows
            # without LongPathsEnabled and the file stayed in git too (AA17, Z13's sibling).
            here = os.lstat(extended_path(work_tree / path))
            return any(os.path.samestat(here, os.lstat(extended_path(work_tree / other)))
                       for other in others)
        except OSError:
            return False   # kept: at worst a file in git and the manifest, never in neither

    return skipped


# -- Payload safeguards: provenance, preflight, markers (see PAYLOAD.md D13) --------
#
# Everything here is advisory or a refusal *before* something expensive or
# destructive starts; none of it changes what a snapshot contains.  The tool
# version goes in the commit message (a trailer), never in the tree, so a tree
# that did not change still commits nothing after an upgrade.

TOOL_TRAILER = "Git-Remote-Seafile"
#: The oldest tool that reads the payload manifests this tool writes correctly.
#: Raised only when a change to the manifest's meaning needs it, never per release.
PAYLOAD_MIN_TOOL = "0.9.0"
_VERIFIED_NAME = "verified.json"
_SEEN_NAME = "gc-seen.json"
_VERSION_RE = re.compile(r"^\s*v?(\d+(?:\.\d+)*)")


def tool_version() -> str:
    try:
        from git_remote_seafile import __version__
    except Exception:  # a copy of this file run on its own
        return "unknown"
    return str(__version__)


def _version_tuple(text: str | None) -> tuple[int, ...] | None:
    match = _VERSION_RE.match(text or "")
    return tuple(int(part) for part in match.group(1).split(".")) if match else None


def with_tool_trailer(message: str) -> str:
    """The snapshot message with the writing tool's version as a git trailer."""
    return f"{message.rstrip()}\n\n{TOOL_TRAILER}: {tool_version()}\n"


def tool_of_commit(git_dir: Path, work_tree: Path, rev: str | None) -> str | None:
    """The tool version recorded in a snapshot commit, or ``None`` (older tool)."""
    if not rev:
        return None
    proc = git(git_dir, work_tree, ["show", "-s", "--format=%B", rev], cwd=work_tree, check=False)
    if proc.returncode != 0:
        return None
    for line in reversed(proc.stdout.splitlines()):
        key, sep, value = line.partition(":")
        if sep and key.strip() == TOOL_TRAILER:
            return value.strip() or None
    return None


def warn_if_newer_tool(git_dir: Path, work_tree: Path, rev: str | None) -> None:
    """Say so when the snapshot this run builds on was written by a newer tool."""
    theirs, ours = tool_of_commit(git_dir, work_tree, rev), tool_version()
    a, b = _version_tuple(theirs), _version_tuple(ours)
    if a is not None and b is not None and a > b:
        print(
            f"Warning: the snapshot this run builds on was written by git-remote-seafile {theirs}; this is "
            f"{ours}. A newer tool may have changed what a vault holds -- upgrade before "
            "relying on this run.",
            file=sys.stderr,
            flush=True,
        )


def check_min_tool(manifest: dict[str, Any], where: str) -> None:
    """Refuse a manifest that says it needs a newer tool than this one."""
    needed = manifest.get("min_git_remote_seafile")
    need, have = _version_tuple(needed if isinstance(needed, str) else None), \
        _version_tuple(tool_version())
    if need is not None and have is not None and need > have:
        raise SnapshotError(
            f"{where} needs git-remote-seafile {needed} or newer (this is {tool_version()}). "
            "Upgrade it before restoring or running retention"
        )


# -- preflight: say it before hours of upload, not after -------------------------


def _account_quota(client: Any) -> tuple[int, int] | None:
    """``(usage, total)`` bytes of the signed-in account, or ``None`` if unknown/unlimited."""
    resp = client.session.get(f"{client.server_url}/api2/account/info/", timeout=client.timeout)
    if resp.status_code != 200:
        return None
    data = resp.json()
    usage, total = data.get("usage"), data.get("total")
    if isinstance(usage, bool) or isinstance(total, bool):
        return None
    if not isinstance(usage, int) or not isinstance(total, int) or total <= 0:
        return None
    return usage, total


def quota_note(client: Any, need_bytes: int, *, action: str = "uploads") -> str | None:
    """A warning when the upload would not fit the account's quota.

    *action* names what the run does with the bytes: a payload view copies
    server-side and moves nothing, but the quota counts each copy at its full
    size, so "uploads" would be the wrong word there.

    A warning, not a refusal: the quota that counts is the library owner's, which
    is not necessarily this account.
    """
    try:
        quota = _account_quota(client)
    except Exception:  # informational only
        return None
    if quota is None:
        return None
    usage, total = quota
    free = total - usage
    if need_bytes <= free:
        return None
    return (
        f"Warning: this run {action} {human_bytes(need_bytes)} but the account has "
        f"{human_bytes(max(free, 0))} of quota left ({human_bytes(usage)} of "
        f"{human_bytes(total)} used); it will probably fail partway. Free space, or "
        "ask for more, first -- already stored objects are kept and the next run resumes."
    )


def synced_payload_library_note(rid: str) -> str | None:
    """A warning when this machine's Seafile client syncs the library holding the payload."""
    try:
        import git_remote_seafile.safety as _safety
        libraries = _safety.discover_local_synced_libraries()
    except Exception:
        return None
    for lib in libraries:
        if lib.get("repo_id") == rid and lib.get("auto_sync", True):
            return (
                f"Warning: the library holding the payload is synced on this machine "
                f"({lib.get('worktree')}). The desktop client will download every payload "
                "object and fight over the vault directory. Sync a different library, turn "
                "auto sync off for this one, or add the vault's path to seafile-ignore.txt."
            )
    return None


def payload_preflight(client: Any, rid: str, need_bytes: int, *, action: str = "uploads") -> None:
    for note in (synced_payload_library_note(rid), quota_note(client, need_bytes, action=action)):
        if note:
            print(note, file=sys.stderr, flush=True)


def restore_space_problem(
    files: list[dict[str, Any]], into: Path, *, allow_low_disk: bool
) -> str | None:
    """A reason the payload would not fit where it is being restored, or ``None``."""
    need = 0
    for item in files:
        dest = into / item["path"]
        try:
            if dest.is_file() and dest.stat().st_size == item["size"]:
                continue
        except OSError:
            pass
        need += item["size"]
    try:
        free = shutil.disk_usage(into).free
    except OSError:
        return None
    if need <= free or allow_low_disk:
        return None
    return (
        f"the payload needs {human_bytes(need)} and {into} has {human_bytes(free)} free; "
        "free space or restore elsewhere (--allow-low-disk to try anyway)"
    )


# -- server-side markers ----------------------------------------------------------


def _read_json_marker(client: Any, rid: str, base: str, name: str) -> dict[str, Any]:
    try:
        text = client.get_file_text(rid, f"{base}/{name}")
        data = json.loads(text) if text else {}
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _write_json_marker(client: Any, rid: str, base: str, name: str, data: dict[str, Any]) -> bool:
    """Write a small JSON file; ``True`` only when it reads back as written."""
    try:
        client.mkdir_p(rid, base)
        body = json.dumps(data, sort_keys=True).encode("ascii")
        client.upload_file(rid, base, name, body, replace=True)
    except Exception as exc:  # a marker must never fail the run that has just succeeded
        print(f"Warning: could not write {name}: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
        return False
    # Read the marker back (ROADMAP S3, write half): the upload's 2xx is not
    # evidence the bytes are there, and a baseline that never landed erases
    # the history-rewrite fence exactly like a torn one.  The markers are
    # written rarely (once per delete or verify run), so the read costs
    # nothing that matters.
    try:
        landed = client.get_file_text(rid, f"{base}/{name}")
        # None is a 404: a 2xx upload that did not land (gemini-S2-4), not a read that proved nothing.
        if landed is None or landed.strip() != body.decode("ascii"):
            print(f"Warning: {name} did not read back as what was written; a later "
                  "run may re-decide from an empty or stale marker",
                  file=sys.stderr, flush=True)
            return False
    except Exception:
        return False  # not proven; a caller that deletes on the strength of the file must not go on
    return True


def record_verification(client: Any, rid: str, base: str, checked: int, total: int) -> None:
    _write_json_marker(client, rid, base, _VERIFIED_NAME,
                       {"at": int(time.time()), "checked": checked, "of": total})


def verification_note(client: Any, rid: str, base: str) -> str:
    data = _read_json_marker(client, rid, base, _VERIFIED_NAME)
    at = data.get("at")
    if isinstance(at, bool) or not isinstance(at, int):
        return "last --payload-verify: never (stored objects are not re-checked by a snapshot run)"
    days = max(0, int((time.time() - at) // 86400))
    return (f"last --payload-verify: {days} day(s) ago "
            f"({data.get('checked', '?')} of {data.get('of', '?')} object(s))")


def read_seen_tips(client: Any, rid: str, base: str) -> dict[str, str]:
    """The ref tips the last delete run saw, or ``{}`` for a first run.

    A marker that is *there* but unreadable or unparseable is an error, not an
    empty history: treating it as ``{}`` erased the history-rewrite fence, and
    a delete run then marked objects that rewritten snapshots still need
    (ROADMAP S3, read half).  The remedy names the file.  "There" is what the folder lists: a listed
    file the file host answers 404 for, or serves empty, raises too (review
    06cc623: it read as a first run, and even a report-only run rewrote it).
    """
    from git_remote_seafile.client import read_listed_text

    try:
        text = read_listed_text(client, rid, f"{base}/{_SEEN_NAME}")
    except Exception as exc:
        raise SnapshotError(
            f"could not read {base}/{_SEEN_NAME} ({type(exc).__name__}: {exc}); the "
            "history-rewrite fence cannot be checked. Retry. Removing the file starts a "
            "fresh baseline: any ref lost since the last delete run then goes unnoticed"
        ) from None
    if not text:
        # A first run, or the file was removed: the two read alike, so it is said either way.
        print(f"Note: there is no record of the branches and tags from an earlier delete run "
              f"({base}/{_SEEN_NAME}). Expected the first time; otherwise a branch or tag deleted "
              "or rewritten since the last one cannot be noticed.", flush=True)
        return {}
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        raise SnapshotError(
            f"{base}/{_SEEN_NAME} is unreadable; the history-rewrite fence cannot be "
            "checked. Remove the file to start a fresh baseline; "
            "any ref lost since the last delete run then goes unnoticed"
        ) from None
    if not isinstance(data, dict):
        raise SnapshotError(
            f"{base}/{_SEEN_NAME} is not an object; the history-rewrite fence cannot "
            "be checked. Remove the file to start a fresh baseline; "
            "any ref lost since the last delete run then goes unnoticed"
        )
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}


def say_undated(unused: "set[str]", changed: "dict[str, float]") -> None:
    """An unused object the listing gave no time for is never old enough; say that it stays."""
    undated = len(unused - set(changed))
    if undated:
        print(f"Warning: the server gave no modification time for {undated} unused object(s), so "
              "their age is unknown and they are never set aside or deleted. A proxy that rewrites "
              "directory listings can do this.", flush=True)


def write_seen_tips(client: Any, rid: str, base: str, tips: dict[str, str]) -> bool:
    return _write_json_marker(client, rid, base, _SEEN_NAME, tips)


def change_time_ns(path: Path, st: os.stat_result) -> int:
    """The inode's change time, which an in-place edit moves even when the
    modification time is put back.

    On POSIX that is ``st_ctime``.  On Windows ``st_ctime`` is the *creation*
    time (Python 3.12 deprecated it for exactly that reason): it never moves, so
    a same-size in-place write followed by ``utime`` left size, mtime, inode and
    "ctime" all unchanged and the cache vouched for the old hash (measured on
    NTFS, Python 3.14).  NTFS keeps a real change time, reachable through
    ``GetFileInformationByHandleEx(FileBasicInfo)``; it moved in the same
    experiment.  Where it cannot be read the creation time is returned, which is
    what the key held before -- a cache entry written then differs in this field
    and is hashed once more, deliberately.
    """
    if os.name != "nt":
        return st.st_ctime_ns
    try:
        import ctypes
        from ctypes import wintypes

        class _Basic(ctypes.Structure):
            _fields_ = [
                ("CreationTime", ctypes.c_longlong), ("LastAccessTime", ctypes.c_longlong),
                ("LastWriteTime", ctypes.c_longlong), ("ChangeTime", ctypes.c_longlong),
                ("FileAttributes", wintypes.DWORD),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined,unused-ignore]
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        kernel32.GetFileInformationByHandleEx.argtypes = [
            wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
        ]
        kernel32.GetFileInformationByHandleEx.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        # FILE_READ_ATTRIBUTES, all sharing, OPEN_EXISTING, BACKUP_SEMANTICS |
        # OPEN_REPARSE_POINT (the file itself, as lstat saw it).
        handle = kernel32.CreateFileW(
            str(extended_path(path)), 0x80, 7, None, 3, 0x02000000 | 0x00200000, None
        )
        if handle is None or handle == wintypes.HANDLE(-1).value:
            return st.st_ctime_ns
        try:
            info = _Basic()
            if not kernel32.GetFileInformationByHandleEx(
                handle, 0, ctypes.byref(info), ctypes.sizeof(info)
            ):
                return st.st_ctime_ns
            return int(info.ChangeTime) * 100
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return st.st_ctime_ns


def change_time_is_not_its_own(ctime_ns: int, mtime_ns: int) -> bool:
    """True when a volume's change time says nothing the mtime does not: 0 or below (the FAT family's
    Windows driver) or the modification time reported back.

    ``change_time_ns`` returns the 1601-based Windows change time, so on Windows ``ctime == mtime``
    cannot hold, and that is right: NTFS answers a file whose last change was an ordinary write with a
    change time equal to its modification time, so comparing in a common epoch made the guard fire on
    normal files (a Note on every run, an hour-wide racy window; review c305b0a, fable-S2-2).  My
    earlier "fix" of fable-G4.1 did that and is reverted.
    """
    return ctime_ns <= 0 or ctime_ns == mtime_ns


def require_complete_history(repo: Path, *, walk: bool) -> None:
    """Refuse to decide what is unreferenced from a history that has holes.

    Retention deletes whatever no manifest in the history names, so a history
    that is missing some of its manifests makes live objects look dead.  A
    ``git fetch`` of a remote is connectivity-checked by git itself; the case it
    does not cover is a vault read *in place*, which a person may have made
    shallow (``--depth``), partial (``--filter``) or damaged (an object file
    deleted).  This tool never creates one of those -- ``cat-file --batch-check``
    cannot tell a commit with no manifest from one whose manifest blob is gone,
    so the holes are looked for directly.  A shallow or promisor repository is
    refused outright; with *walk* every reachable object is listed and a
    missing one refuses too (ROADMAP V7).
    """
    problems: list[str] = []
    if (repo / "shallow").exists():
        problems.append("it is a shallow repository")
    config = git(repo, None, ["config", "--get-regexp", r"^(extensions\.partialclone|remote\..*\.promisor)$"],
                 cwd=repo, check=False).stdout
    if config.strip():
        problems.append("it is a partial clone")
    if walk and not problems:
        listing = git(repo, None, ["rev-list", "--all", "--objects", "--missing=print"],
                      cwd=repo, check=False)
        absent = sum(1 for line in listing.stdout.splitlines() if line.startswith("?"))
        if absent or listing.returncode != 0:
            problems.append(f"{absent or 'some'} object(s) it refers to are not in its object store")
    if problems:
        raise SnapshotError(
            f"the history to read is incomplete ({'; '.join(problems)}), and retention decides what is "
            "unreferenced from the whole history, so it refuses rather than guess. Use a full clone "
            "of the vault (no --depth, no --filter) or repair it with 'git fsck'"
        )


def _require_whole_history(client: Any, rid: str, delete: bool, *, check: bool = True) -> bool:
    """Refuse a deletion by an account that may not see the whole history (ROADMAP B2).

    On Seafile Professional an ``invisible`` folder permission hides the folder from
    a non-owner's listing (measured, 13.0.29), so a branch or tag under it would
    read as gone and its objects as unused.  A report goes on (it deletes nothing) but
    says its count may be too high (Z34); ``--payload-allow-non-owner`` says no folder
    permission applies to this account, and *check* False skips the question.  Asked before the
    history is downloaded, so a non-owner is not made to pay for it to be told no (fable-E1).

    True when a report went on although the account may not see the whole history: what it read
    is not a baseline to write down (gemini-4-hydrogen-E6).
    """
    risk = client.hidden_history_risk(rid) if check else None
    if isinstance(risk, str) and risk and not delete:
        print(f"Note: {risk}. This report may count live objects as unused; delete nothing "
              "from it, and run --payload-gc as the library's owner for a count to rely on.")
        return True
    if isinstance(risk, str) and risk:
        from git_remote_seafile.client import owner_advice

        raise SnapshotError(
            f"{risk}; snapshots under a hidden folder would look unreferenced and their "
            "objects would be deleted. Nothing was deleted. For --payload-delete, "
            + owner_advice(risk, "--payload-allow-non-owner")
        )
    return False


def _rule_text(rule: Any, min_size: Any, ratio: Any) -> str:
    if rule == "auto":
        return "auto" + (f", ratio {float(ratio):g}" if isinstance(ratio, (int, float)) else "")
    return f"--payload-min-size {min_size}"


def _rule_differs(previous: dict[str, Any], rule: str, min_size: Any, ratio: Any) -> bool:
    """Whether this run's payload rule would place files differently from *previous*'s."""
    if previous.get("rule", "size") != rule:
        return True
    if rule != "auto":
        return previous.get("min_size") != min_size
    theirs = previous.get("ratio")
    return (isinstance(theirs, (int, float)) and not isinstance(theirs, bool)
            and isinstance(ratio, (int, float)) and abs(float(theirs) - float(ratio)) > 1e-9)


# -- Modification times of the files git stores (see 70_stage.py) ------------------
#
# Git records content and a mode, not a timestamp, so a restore used to give
# every git-tracked file the time of the checkout.  Payload files already carry
# their mtime in the manifest.  This records the rest in one more file inside
# the reserved directory, ``.seafile-payload/mtimes.json``, and a restore puts
# the times back.

_MTIMES_NAME = "mtimes.json"
_MTIMES_FORMAT = 1


def mtimes_path() -> str:
    """Where the record lives in a snapshot tree."""
    return f"{PAYLOAD_RESERVED_DIR}/{_MTIMES_NAME}"


def add_mtimes_arguments(parser: Any) -> None:
    parser.add_argument(
        "--record-mtimes",
        action="store_true",
        help="record the modification time of every git-stored file in "
        ".seafile-payload/mtimes.json so a restore can put them back (default for a run "
        "that pushes to a seafile:// remote; remembered by the vault)",
    )
    parser.add_argument(
        "--no-record-mtimes",
        action="store_true",
        help="do not record modification times (the vault remembers this; a restore then "
        "gives git-stored files the time of the checkout, as before 0.9.2)",
    )


def mtimes_conflicts(args: argparse.Namespace) -> list[str]:
    problems: list[str] = []
    if args.record_mtimes and args.no_record_mtimes:
        problems.append("--record-mtimes and --no-record-mtimes contradict each other")
    if (args.record_mtimes or args.no_record_mtimes) and (
        args.restore or args.maintain or args.payload_gc or args.payload_verify is not None
        or args.payload_view is not None
    ):
        problems.append(
            "--record-mtimes and --no-record-mtimes only apply to a snapshot run"
        )
    return problems


def parent_has_mtimes(git_dir: Path, work_tree: Path, parent: str | None) -> bool:
    """Whether snapshot ``parent`` carries a times record."""
    if not parent:
        return False
    proc = git(
        git_dir, work_tree, ["cat-file", "-e", f"{parent}:{mtimes_path()}"],
        cwd=work_tree, check=False,
    )
    return proc.returncode == 0


def resolve_record_mtimes(
    args: argparse.Namespace, vault: Path, *, remote: str | None, no_push: bool,
    parent_has_record: bool = False,
) -> bool:
    """The flag as typed, else what the vault remembered, else what the last snapshot did,
    else on for a run that pushes to a Seafile remote.

    A default is not a request, and neither is a run's route: a ``--no-push``
    run on a vault whose last snapshot has a record keeps recording, rather
    than dropping the record (and committing the difference) until the next
    pushing run rebuilds it.  With no seafile:// remote and no such history it
    stays off, so nothing that worked before changes.
    """
    if args.no_record_mtimes:
        return False
    if args.record_mtimes:
        return True
    if (vault / ".git").exists():
        remembered = _config(vault, "snapshot.mtimes")
        if remembered in ("0", "1"):
            return remembered == "1"
    return parent_has_record or payload_by_default_possible(remote, no_push)


def remember_record_mtimes(vault: Path, args: argparse.Namespace, *, dry_run: bool) -> None:
    """Remember an explicit choice after a complete real run (never a default)."""
    if dry_run or not (args.record_mtimes or args.no_record_mtimes):
        return
    write_vault_setting(vault, "snapshot.mtimes", "0" if args.no_record_mtimes else "1")


def _blobs_of_tree(git_dir: Path, work_tree: Path, rev: str) -> dict[str, str]:
    """``{path: blob id}`` for every file in snapshot ``rev``."""
    listing = git(git_dir, work_tree, ["ls-tree", "-r", "-z", rev], cwd=work_tree).stdout
    found: dict[str, str] = {}
    for entry in listing.split("\0"):
        meta, _sep, path = entry.partition("\t")
        parts = meta.split()
        if path and len(parts) == 3 and parts[1] == "blob":
            found[path] = parts[2]
    return found


def _recorded_mtimes(git_dir: Path, work_tree: Path, rev: str | None) -> dict[str, int]:
    """The times recorded in snapshot ``rev``; empty when it has none or they are unusable."""
    if not rev:
        return {}
    proc = git(
        git_dir, work_tree, ["show", f"{rev}:{mtimes_path()}"], cwd=work_tree, check=False
    )
    if proc.returncode != 0:
        return {}
    try:
        data = json.loads(proc.stdout)
        files = data["files"]
    except (ValueError, KeyError, TypeError, RecursionError):
        return {}
    if not isinstance(files, dict) or data.get("format") != _MTIMES_FORMAT:
        return {}  # a record of another format is not read here either (apply_recorded_mtimes refuses it)
    return {
        path: value for path, value in files.items()
        if isinstance(path, str) and isinstance(value, int) and not isinstance(value, bool)
        and 0 <= value < _MAX_MTIME_NS
    }


def has_usable_mtimes(git_dir: Path, work_tree: Path, rev: str | None) -> bool:
    """Whether snapshot ``rev`` carries a times record this tool reads, even one with no files in it.

    ``_recorded_mtimes`` answers ``{}`` both for "no record" and for a record of an empty tree; a tree that
    holds only payload files has the second, and ``--status`` then called every new file uncomparable
    (review c305b0a, gemini-S3-3).
    """
    if not rev:
        return False
    proc = git(git_dir, work_tree, ["show", f"{rev}:{mtimes_path()}"], cwd=work_tree, check=False)
    if proc.returncode != 0:
        return False
    try:
        data = json.loads(proc.stdout)
    except (ValueError, RecursionError):
        return False
    return isinstance(data, dict) and data.get("format") == _MTIMES_FORMAT and isinstance(data.get("files"), dict)


def _recorded_sizes(git_dir: Path, work_tree: Path, rev: str | None) -> dict[str, int]:
    """The sizes recorded in snapshot ``rev`` beside the times; empty for a snapshot that has none.

    An additive key of the same document (``"sizes"``), so a tool that does not
    know it reads ``"files"`` as before.  Only regular files carry one: a
    symlink's own size is its target's length and says nothing about content.
    """
    if not rev:
        return {}
    proc = git(
        git_dir, work_tree, ["show", f"{rev}:{mtimes_path()}"], cwd=work_tree, check=False
    )
    if proc.returncode != 0:
        return {}
    try:
        data = json.loads(proc.stdout)
        sizes = data["sizes"]
    except (ValueError, KeyError, TypeError, RecursionError):
        return {}
    if not isinstance(sizes, dict) or data.get("format") != _MTIMES_FORMAT:
        return {}
    return {
        path: value for path, value in sizes.items()
        if isinstance(path, str) and isinstance(value, int) and not isinstance(value, bool)
        and value >= 0
    }


def record_mtimes_in_index(git_dir: Path, work_tree: Path, parent: str | None) -> int:
    """Write ``.seafile-payload/mtimes.json`` into the vault index; return how many times.

    The times are the real ones.  Only when nothing in the tree changed since
    the parent snapshot is the parent's record reused unchanged: a touch is not
    a change (a build that rewrites a generated file with the same bytes must
    not make a new snapshot every night).  Carrying times forward per file was
    tried and is wrong: a source reverted to an older version kept its old
    time, which could sort it *before* an object built from the version it
    replaced, so ``make`` kept the stale object.
    """
    listing = git(git_dir, work_tree, ["ls-files", "-s", "-z"], cwd=work_tree).stdout
    current: dict[str, str] = {}
    for entry in listing.split("\0"):
        meta, _sep, path = entry.partition("\t")
        parts = meta.split()
        if path and len(parts) == 3 and parts[0] != "160000":
            current[path] = parts[1]
    wanted = {
        path: blob for path, blob in current.items()
        if path != PAYLOAD_RESERVED_DIR and not path.startswith(PAYLOAD_RESERVED_DIR + "/")
    }
    if parent and wanted == {
        path: blob for path, blob in _blobs_of_tree(git_dir, work_tree, parent).items()
        if path != PAYLOAD_RESERVED_DIR and not path.startswith(PAYLOAD_RESERVED_DIR + "/")
    }:
        previous = git(
            git_dir, work_tree, ["rev-parse", "--verify", "-q", f"{parent}:{mtimes_path()}"],
            cwd=work_tree, check=False,
        )
        if previous.returncode == 0 and previous.stdout.strip():
            git(
                git_dir, work_tree,
                ["update-index", "--add", "--cacheinfo",
                 f"100644,{previous.stdout.strip()},{mtimes_path()}"],
                cwd=work_tree,
            )
            return len(_recorded_mtimes(git_dir, work_tree, parent))

    times: dict[str, int] = {}
    sizes: dict[str, int] = {}
    for path in wanted:
        try:
            info = os.lstat(extended_path(work_tree / path))
        except OSError:
            continue
        stamp = info.st_mtime_ns
        if 0 <= stamp < _MAX_MTIME_NS:
            times[path] = stamp
            if stat.S_ISREG(info.st_mode):
                sizes[path] = info.st_size
    if not times:
        return 0
    record: dict[str, Any] = {"format": _MTIMES_FORMAT, "files": times}
    if sizes:
        # Beside the times, not instead of them: `--status` compares size too, so a
        # rewrite that restores the mtime no longer reads as "unchanged".
        record["sizes"] = sizes
    document = json.dumps(record, sort_keys=True, separators=(",", ":"))
    blob_id = git(
        git_dir, work_tree, ["hash-object", "-w", "--no-filters", "--stdin"],
        cwd=work_tree, stdin=document,
    ).stdout.strip()
    git(
        git_dir, work_tree,
        ["update-index", "--add", "--cacheinfo", f"100644,{blob_id},{mtimes_path()}"],
        cwd=work_tree,
    )
    return len(times)


def _without_extended_prefix(text: str) -> str:
    """*text* without the ``\\\\?\\`` (or ``\\\\?\\UNC\\``) prefix, so it compares with a plain root."""
    bs = chr(92)
    if text.startswith(bs * 2 + "?" + bs + "UNC" + bs):
        return bs * 2 + text[8:]
    if text.startswith(bs * 2 + "?" + bs):
        return text[4:]
    return text


def apply_recorded_mtimes(into: Path) -> tuple[int, int]:
    """Set the recorded times on a restored tree; ``(applied, skipped)``.

    Best effort and bounded to *into*: the record came from a remote, so each
    path goes through the same checks as a manifest path, and a time that does
    not fit is skipped rather than written.
    """
    record = into / PAYLOAD_RESERVED_DIR / _MTIMES_NAME
    try:
        data = json.loads(record.read_text(encoding="utf-8"))
        files = data["files"]
        if not isinstance(files, dict):
            raise TypeError("files is not a mapping")
        # A record of another format is not read as this one: its stamps may mean something else
        # (the manifest is held to the same rule; review dfd2269, gemini-4-hydrogen-2-E2).  The
        # times are best effort, so they are counted as skipped, not applied.
        if data.get("format") != _MTIMES_FORMAT:
            return 0, len(files)
    except FileNotFoundError:
        return 0, 0
    except (OSError, ValueError, KeyError, TypeError, RecursionError, AttributeError) as exc:
        print(f"Warning: the record of file times cannot be read ({exc}); no modification time was restored", file=sys.stderr, flush=True)
        return 0, 0
    root = into.resolve()
    applied = skipped = 0
    for rel, stamp in files.items():
        if (
            not isinstance(rel, str) or isinstance(stamp, bool) or not isinstance(stamp, int)
            or not 0 <= stamp < _MAX_MTIME_NS or path_security_problem(rel) is not None
            or (os.name == "nt" and windows_name_problem(rel) is not None)
            # A record entry is remote data like a manifest entry, so on Windows it gets the same
            # name check: `.git::$INDEX_ALLOCATION/config` passed the security check and moved
            # .git/config's time (REVIEW.sonnet-5.5 D10, reproduced).  Only there: on Linux and macOS
            # a `:` or a trailing dot is a legal name and lost its time for it (gemini-S2-6).
        ):
            skipped += 1
            continue
        plain = into / rel
        target = extended_path(plain)  # past 260 characters on Windows too
        try:
            # Resolved in the extended-length form: a plain ``resolve`` of a folder past 260 characters raised on
            # a Windows without LongPathsEnabled and the time was skipped (review c305b0a gemini-S2-6 b).
            parent = os.path.normcase(_without_extended_prefix(str(extended_path(plain.parent).resolve())))
            if os.path.commonpath([os.path.normcase(str(root)), parent]) != os.path.normcase(str(root)):
                skipped += 1
                continue
            # A committed link (``tool -> .git``) must not carry an entry into the repository's own files or
            # the reserved directory; validate_manifest refuses the same shape (review c305b0a, fable-S2-5).
            if any(parent == guarded or parent.startswith(guarded + os.sep)
                   for guarded in (os.path.normcase(str(root / ".git")),
                                   os.path.normcase(str(root / PAYLOAD_RESERVED_DIR)))):
                skipped += 1
                continue
            if target.is_symlink():
                # A platform that cannot set a link's own time (Windows) is not a
                # failure to report: the link is restored, only its time is not.
                if os.utime in os.supports_follow_symlinks:
                    os.utime(target, ns=(stamp, stamp), follow_symlinks=False)
                    applied += 1
            elif target.is_file():
                os.utime(target, ns=(stamp, stamp))
                applied += 1
            else:
                skipped += 1
        except (OSError, ValueError, OverflowError):
            skipped += 1
    return applied, skipped


# -- Payload manifests and the per-machine hash cache (see 75_payload.py) ----------

# -- manifests ---------------------------------------------------------------


#: The snapshot id this tool writes into a manifest: derived, never user text.
_SNAPSHOT_ID_RE = re.compile(r"p-[0-9a-f]{16}")


def check_manifest_shape(manifest: Any, where: str = "the payload manifest") -> list[dict[str, Any]]:
    """The manifest's file entries, if it is a manifest this tool understands.

    Structure only (types, hash format, bounds): path *safety* is
    :func:`validate_manifest`'s job.  Anything unreadable raises -- a reader that
    treats "cannot parse" as "references nothing" turns a version skew into
    deleted data.
    """
    if not isinstance(manifest, dict):
        raise SnapshotError(f"{where} is not an object")
    fmt = manifest.get("format")
    if isinstance(fmt, bool) or not isinstance(fmt, int) or fmt < 2:
        raise SnapshotError(f"{where} has no usable format")
    if fmt > PAYLOAD_FORMAT:
        raise SnapshotError(
            f"{where} is format {fmt}; this tool understands up to {PAYLOAD_FORMAT}. "
            "Upgrade it before restoring or running retention"
        )
    check_min_tool(manifest, where)
    ratio = manifest.get("ratio")
    if ratio is not None and (
        isinstance(ratio, bool) or not isinstance(ratio, (int, float)) or not 0 < ratio <= 1
    ):
        # The field feeds the cross-machine cut-off guard, so a hostile or
        # hand-written value is refused rather than compared.
        raise SnapshotError(f"{where} has a bad ratio {ratio!r}")
    files = manifest.get("files")
    if not isinstance(files, list):
        raise SnapshotError(f"{where} has no file list")
    ident = manifest.get("snapshot")
    if ident is not None and not (isinstance(ident, str) and _SNAPSHOT_ID_RE.fullmatch(ident)):
        # The field is a name this tool derives, never user text; a value that
        # is not the derived shape is a manifest someone wrote by hand, and it
        # reaches a server-side directory name in --payload-view.  Refused as
        # unparseable rather than trusted (REVIEW.iq3_s E2).
        raise SnapshotError(f"{where} has a snapshot id that is not one this tool writes: {ident!r}")
    for item in files:
        if not isinstance(item, dict):
            raise SnapshotError(f"{where} holds an entry that is not an object")
        rel, sha, size, mtime = item.get("path"), item.get("sha256"), item.get("size"), item.get("mtime_ns")
        if not isinstance(rel, str) or not rel:
            raise SnapshotError(f"{where} has an entry with no path")
        if not isinstance(sha, str) or not _SHA256_RE.fullmatch(sha):
            raise SnapshotError(f"{where} has a bad SHA-256 for {rel!r}")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise SnapshotError(f"{where} has a bad size for {rel!r}")
        if item.get("mode") not in ("100644", "100755"):
            raise SnapshotError(f"{where} has a bad mode for {rel!r}")
        if isinstance(mtime, bool) or not isinstance(mtime, int) or not 0 <= mtime < _MAX_MTIME_NS:
            raise SnapshotError(f"{where} has a bad mtime for {rel!r}")
    return files


def load_manifest(git_dir: Path, work_tree: Path, rev: str | None) -> dict[str, Any] | None:
    """The manifest recorded in snapshot ``rev``, or ``None`` when it has none.

    A manifest that is there but unusable raises: it came from a remote, and
    carrying on as though the vault had never used payload mode is exactly how
    large files would end up in git.
    """
    if not rev:
        return None
    # A commit id names one manifest for ever, so its text is kept (a run read it
    # twice); a ref name moves and is read each time.  The text, not the parsed
    # object, so a caller that changes what it got cannot change the next answer.
    key = (str(git_dir), rev)
    immutable = len(rev) in (40, 64) and all(c in "0123456789abcdef" for c in rev)
    if immutable and key in _MANIFEST_TEXT:
        returncode, text = _MANIFEST_TEXT[key]
    else:
        proc = git(
            git_dir, work_tree, ["show", f"{rev}:{PAYLOAD_MANIFEST}"], cwd=work_tree, check=False
        )
        returncode, text = proc.returncode, proc.stdout
        if immutable:
            _MANIFEST_TEXT[key] = (returncode, text)
    if returncode != 0:
        return None
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        raise SnapshotError(
            f"the payload manifest in {rev[:12]} is not valid JSON; refusing to continue"
        ) from None
    check_manifest_shape(data, f"the payload manifest in {rev[:12]}")
    return data


#: Code points HFS+ ignores in a name (the set git's own ``.git`` check strips):
#: ``.git<U+200C>`` is ``.git`` there.
_HFS_IGNORABLE = dict.fromkeys(
    [*range(0x200C, 0x2010), *range(0x202A, 0x202F), *range(0x206A, 0x2070), 0xFEFF]
)


def _component_is_git(part: str) -> bool:
    # An NTFS stream suffix is stripped first: Windows resolves
    # `.git::$INDEX_ALLOCATION/x` and `.git:$I30:x` to the real `.git`, and
    # those spellings passed this test as strings (REVIEW.sonnet-5.5 D10).
    # Everything before the first colon is what the filesystem reads.
    part = part.split(":", 1)[0]
    folded = part.translate(_HFS_IGNORABLE).rstrip(". ").casefold()
    # ``GIT~1`` is NTFS's short name for ``.git``; a name that merely starts ``git~`` (``git~notes.zip``)
    # is nobody's alias.  Refusing it refused the whole manifest at restore while capture had taken
    # the file without a word: a snapshot that succeeded and could not be restored (review 853a7a2,
    # sonnet E1).
    return folded == ".git" or re.fullmatch(r"git~[0-9]+", folded) is not None


def path_security_problem(rel: str) -> str | None:
    """Why *rel* may never be written by a restore, or ``None``.

    These are refusals of the whole manifest: a path that leaves the destination,
    or reaches ``.git`` (a ``core.fsmonitor`` or a hook there runs code on the
    next ``git status``) or the reserved payload directory.
    """
    if "\0" in rel:
        return "contains a NUL"
    parts = rel.split("/")
    if os.name == "nt":
        parts = [piece for part in parts for piece in part.split("\\")]
    for part in parts:
        if part in ("", ".", ".."):
            return "is absolute or has an empty, '.' or '..' component"
        if _component_is_git(part):
            return "reaches .git"
    if parts[0].translate(_HFS_IGNORABLE).rstrip(". ").casefold() == PAYLOAD_RESERVED_DIR:
        return f"is inside the reserved {PAYLOAD_RESERVED_DIR} directory"
    return None


def windows_name_problem(rel: str) -> str | None:
    """Why Windows cannot hold *rel* under that name, or ``None``.

    Legal on Linux, so not a security refusal: a restore on Windows skips and
    reports these, and a restore anywhere else is not affected.
    """
    for part in rel.split("/"):
        if re.search(r'[<>:"|?*\\\x00-\x1f]', part):
            return "has a character Windows forbids"
        if part != part.rstrip(". "):
            return "ends with a dot or a space (Windows would drop it)"
        if _WIN_RESERVED.match(part):
            return "is a reserved device name"
    return None


def validate_manifest(manifest: Any, into: Path) -> list[dict[str, Any]]:
    """The manifest's file entries, or ``SnapshotError`` if any is unsafe.

    A restore writes wherever a manifest entry says, and a manifest arrives from
    a remote that anyone with write access to the library could have altered.
    """
    files = check_manifest_shape(manifest)
    root = into.resolve()
    for item in files:
        rel = item["path"]
        problem = path_security_problem(rel)
        if problem is not None:
            raise SnapshotError(f"the payload manifest names a path that {problem}: {rel!r}")
        if os.name == "nt" and ":" in rel:
            continue      # never written there (windows_name_problem), and "Q: x" would resolve to a drive
        resolved = (into / rel).resolve()
        try:
            resolved.relative_to(root)
        except ValueError:
            raise SnapshotError(
                f"the payload manifest names a path outside the restore: {rel!r}"
            ) from None
        # A symlink the checkout created (``tool -> .git``) makes a path with no
        # ".git" in it land inside the repository: ``tool/hooks/post-checkout``
        # would be an executable hook.  Inside the tree is not enough; the
        # protected directories are refused after links are followed.
        folded = os.path.normcase(str(resolved))
        for guarded in (root / ".git", root / PAYLOAD_RESERVED_DIR):
            prefix = os.path.normcase(str(guarded))
            if folded == prefix or folded.startswith(prefix + os.sep):
                raise SnapshotError(
                    f"the payload manifest names a path that reaches {guarded.name} "
                    f"through a link: {rel!r}"
                )
    return files


def manifest_bytes(manifest: dict[str, Any]) -> bytes:
    # One line, ASCII, no trailing newline: nothing between here and the object
    # store (text-mode pipes, filters) has a newline to translate.
    return json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("ascii")


# What someone finds when they clone a vault with plain git: the large files are
# not in it, and nothing else says where they are.  Recorded beside the manifest.
PAYLOAD_README_TEXT = (
    "This snapshot keeps its large files outside git.\n"
    "\n"
    "manifest.json lists each of them (path, size, SHA-256); the bytes are stored on\n"
    "the Seafile server by hash, in the payload/objects directory next to this vault's\n"
    "remote. A plain `git clone` or `git checkout` therefore does not contain them.\n"
    "\n"
    "To get the complete tree back, verified file by file:\n"
    "\n"
    "    git seafile-snapshot --restore --remote <the vault's seafile:// URL> --into <dir>\n"
    "\n"
    "Do not edit or delete this directory; a restore and the payload tools read it.\n"
)


def add_manifest_to_index(
    git_dir: Path, work_tree: Path, manifest: dict[str, Any]
) -> None:
    """Record the manifest, and a note on reading it, in the vault index."""
    # The note has newlines, which a text-mode pipe would translate on Windows and
    # so give the same tree a different blob on each platform; hand git a file.
    note = git_dir / "payload-readme.tmp"
    note.write_bytes(PAYLOAD_README_TEXT.encode("ascii"))
    try:
        readme = git(
            git_dir, work_tree, ["hash-object", "-w", "--no-filters", str(note)],
            cwd=work_tree,
        ).stdout.strip()
    finally:
        note.unlink(missing_ok=True)
    blob = git(
        git_dir, work_tree, ["hash-object", "-w", "--no-filters", "--stdin"],
        cwd=work_tree, stdin=manifest_bytes(manifest).decode("ascii"),
    ).stdout.strip()
    for path, sha in ((PAYLOAD_MANIFEST, blob), (PAYLOAD_README, readme)):
        git(
            git_dir, work_tree,
            ["update-index", "--add", "--cacheinfo", f"100644,{sha},{path}"],
            cwd=work_tree,
        )


# -- the per-machine hash cache ------------------------------------------------
#
# Kept in the vault's own git dir and never read from a remote: a hash that came
# from a manifest anyone with write access could have written is not a hash this
# machine computed.  An entry is keyed by path and is only trusted while size,
# mtime *and inode* are unchanged -- a rename keeps size and mtime, and tiles
# extracted from one archive share both, so (size, mtime) alone would hand a
# renumbered file the hash of its predecessor.


def _machine_id() -> str:
    """A stable per-installation identifier for the hash cache's provenance.

    The cache is documented as per-machine (PAYLOAD D6), but the file lives in
    the vault, which two machines can share (a source on a NAS with the vault
    beside it): an entry's validity depends on the writing machine's clock and
    its probe of the share clock, so a reader on another machine cannot vouch
    for it (REVIEW.iq3_s D5).
    """
    import uuid

    return f"{socket.gethostname()}/{hex(uuid.getnode())}"


def load_machine_hash_cache(git_dir: Path) -> tuple[dict[str, dict[str, int | str]], str | None]:
    """The hash cache entries and the machine that wrote them.

    ``(entries, None)`` for a cache without a stamp (an older tool wrote it;
    its entries are adopted, as before), ``(entries, this machine)`` when the
    stamp matches, and ``({}, other machine)`` when it does not -- a reader
    cannot vouch for another machine's clock, so every file is hashed again.
    """
    try:
        data = json.loads((git_dir / _CACHE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}, None
    if not isinstance(data, dict):
        return {}, None
    if "entries" in data and isinstance(data["entries"], dict):
        machine = data.get("machine")
        if not isinstance(machine, str):
            return data["entries"], None
        return (data["entries"] if machine == _machine_id() else {}), machine
    return data, None


def load_hash_cache(git_dir: Path) -> dict[str, dict[str, int | str]]:
    """The hash cache entries, whatever machine wrote them (legacy reader)."""
    entries, _machine = load_machine_hash_cache(git_dir)
    return entries


def save_hash_cache(git_dir: Path, cache: dict[str, dict[str, int | str]]) -> None:
    tmp = git_dir / (_CACHE_NAME + ".tmp")
    document = json.dumps({"machine": _machine_id(), "entries": cache},
                          separators=(",", ":"))
    try:
        tmp.write_text(document, encoding="utf-8")
        os.replace(tmp, git_dir / _CACHE_NAME)
    except OSError:
        pass  # a cache that cannot be written only costs a rehash


#: Filesystem types whose clock is another machine's.
_NETWORK_FS_TYPES = frozenset(
    {"nfs", "nfs4", "cifs", "smb3", "smbfs", "afpfs", "webdav", "9p", "davfs", "fuse.sshfs",
     "fuse.rclone"}
)
#: A share whose clock is *ahead* by less than this is treated as in step: its
#: files then look newer than they are, which only costs a rehash.
_CLOCK_SKEW_NOISE_NS = 5_000_000_000
#: A share *behind* by more than this is applied.  Ignoring it is the unsafe
#: side (an edit looks older than it is), and the racy window is 2 s, so a
#: floor wider than a small fraction of it let a 4 s skew through.
_CLOCK_BEHIND_NOISE_NS = 250_000_000


_DARWIN_MOUNT_LINE = re.compile(r"^(?P<src>.+?) on (?P<mp>/.*) \((?P<opts>[^)]*)\)\s*$")


def _darwin_mount_is_network(resolved: str, mount_output: str | None = None) -> bool:
    """Whether the longest mount point containing *resolved* is a network filesystem.

    macOS has no ``/proc``; ``mount`` prints ``//user@host/share on /Volumes/x
    (smbfs, nodev, ...)``, the filesystem type being the first option.
    """
    if mount_output is None:
        try:
            mount_output = subprocess.run(
                [shutil.which("mount") or "/sbin/mount"],
                capture_output=True, text=True, timeout=5, check=False,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return False
    best, kind = "", ""
    for line in mount_output.splitlines():
        m = _DARWIN_MOUNT_LINE.match(line)
        if not m:
            continue
        mount = m.group("mp")
        inside = resolved == mount or resolved.startswith(mount.rstrip("/") + "/")
        if inside and len(mount) >= len(best):
            best, kind = mount, m.group("opts").split(",")[0].strip()
    return kind in _NETWORK_FS_TYPES


def _is_network_fs(path: Path) -> bool:
    """Whether ``path`` lives on a filesystem another machine's clock stamps."""
    text = str(path)
    if os.name == "nt":
        if text.startswith(chr(92) * 2) and not text.startswith(chr(92) * 2 + "?" + chr(92)):
            return True
        try:
            import ctypes

            anchor = Path(text).anchor
            dll = "windll"  # a name, not an attribute: ctypes has none off Windows
            kernel32 = getattr(ctypes, dll).kernel32
            return bool(anchor) and kernel32.GetDriveTypeW(anchor) == 4
        except (OSError, AttributeError, ValueError):
            return False
    if sys.platform == "darwin":
        return _darwin_mount_is_network(os.path.realpath(text))
    try:
        best, kind = "", ""
        resolved = os.path.realpath(text)
        for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines():
            head, _sep, tail = line.partition(" - ")
            fields = head.split()
            if len(fields) < 5 or not tail:
                continue
            mount = fields[4].replace("\\040", " ")
            inside = resolved == mount or resolved.startswith(mount.rstrip("/") + "/")
            if inside and len(mount) >= len(best):
                best, kind = mount, tail.split()[0]
        return kind in _NETWORK_FS_TYPES
    except (OSError, ValueError):
        return False


#: The probe file's name prefix.  A run killed between creating and removing it
#: leaves one behind, and the next snapshot would capture it as content.
_PROBE_PREFIX = ".grs-clock-probe-"
#: Debris older than this is removed by the next probe (generous: a clock that
#: is hours off must not make a live probe look stale).
_PROBE_DEBRIS_AGE_S = 6 * 3600


#: The exact shape of a probe's name: ``<prefix><pid>-<time_ns>``.  A prefix alone also matched a
#: person's own ``.grs-clock-probe-notes`` at the source root, which was then left out of every
#: snapshot and, on a share, deleted by the next probe once six hours old (review dfd2269, fable-E2).
_CLOCK_PROBE_NAME = re.compile(re.escape(_PROBE_PREFIX) + r"\d+-\d+")


def is_clock_probe_debris(rel: str) -> bool:
    """True for a probe file at the source root, which never belongs in a snapshot."""
    return "/" not in rel and _CLOCK_PROBE_NAME.fullmatch(rel) is not None


def _probe_fs_clock(directory: Path) -> int | None:
    """The filesystem's own "now", from a file created and removed at once; ``None`` if it cannot be."""
    try:
        for stale in directory.glob(_PROBE_PREFIX + "*"):
            if _CLOCK_PROBE_NAME.fullmatch(stale.name) is None:
                continue
            try:
                if abs(time.time() - stale.stat().st_mtime) > _PROBE_DEBRIS_AGE_S:
                    stale.unlink()
            except OSError:
                pass
    except OSError:
        pass
    name = directory / f"{_PROBE_PREFIX}{os.getpid()}-{time.time_ns()}"
    try:
        fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError:
        return None
    try:
        os.close(fd)
        return os.stat(name).st_mtime_ns
    except OSError:
        return None
    finally:
        try:
            os.unlink(name)
        except OSError:
            pass


#: The racy window used where the clock cannot be trusted to be this machine's:
#: a share that cannot be probed, or a different device under the source.  A
#: file edited within this long of being hashed is hashed again (a cost), so a
#: clock that is off by less than this cannot hide an edit (a risk).
_UNPROBED_WINDOW_NS = 3600 * 1_000_000_000


def fs_clock_offset_ns(
    source: Path,
    *,
    is_network: Any = _is_network_fs,
    probe: Any = _probe_fs_clock,
    note: Any = print,
) -> int:
    """Just the offset of :func:`fs_clock_probe` (for callers that need nothing else)."""
    return int(fs_clock_probe(source, is_network=is_network, probe=probe, note=note)[0])


def fs_clock_probe(
    source: Path,
    *,
    is_network: Any = _is_network_fs,
    probe: Any = _probe_fs_clock,
    note: Any = print,
) -> tuple[int, bool]:
    """``(offset_ns, unprobed)``: the source filesystem's clock minus this machine's.

    ``unprobed`` is True on a network share whose clock could not be measured
    (no write access): the machine-clock rule is then the one thing known to be
    wrong there, so the caller widens the racy window instead of using it.

    The racy rule (D6) needs "now" in the clock that stamps the files.  On a
    local disk that is this machine's; on a share it is the server's, and a
    server running an hour behind makes every freshly edited file look old
    enough to trust -- a same-size edit within one timestamp granule then keeps
    its stale hash.  A probe file measures the difference; it is made only on a
    network filesystem, so a local source tree is never written to.
    """
    if not is_network(source):
        return 0, False
    before = time.time_ns()
    stamp = probe(source)
    if stamp is None:
        note("Note: the source is on a network share and its clock could not be measured "
             "(no write access); a file is trusted from the hash cache only when it is more "
             "than an hour older than its hash, and --payload-rehash re-checks everything")
        return 0, True
    offset = int(stamp) - before
    return (0 if -_CLOCK_BEHIND_NOISE_NS < offset < _CLOCK_SKEW_NOISE_NS else offset), False


def manifest_snapshot_id(entries: list[dict[str, Any]]) -> str:
    """The derived id of a file list: path, size, mode and hash, never a time or user text."""
    ident = hashlib.sha256()
    for item in entries:
        ident.update(f"{item['path']}\0{item['size']}\0{item['mode']}\0{item['sha256']}\n".encode("utf-8", "surrogateescape"))
    return "p-" + ident.hexdigest()[:16]


def build_manifest(
    candidates: dict[str, Candidate],
    source: Path,
    cache: dict[str, dict[str, int | str]],
    min_size: int,
    *,
    quiet: bool = False,
    rule: str = "size",
    ratio: float | None = None,
    clock_offset_ns: int = 0,
    racy_window_ns: int | None = None,
    root_dev: int | None = None,
    checkpoint: Callable[[dict[str, dict[str, int | str]]], None] | None = None,
) -> tuple[dict[str, Any], dict[str, dict[str, int | str]]]:
    """Hash every payload file; return ``(manifest, updated cache)``.

    ``checkpoint`` receives the cache so far about once a minute, so a pass that
    is killed (not merely interrupted) keeps what it hashed: a 131 GiB tree takes
    minutes to hash and the result is only useful as a whole.

    ``clock_offset_ns`` is the source filesystem's clock minus this machine's
    (:func:`fs_clock_offset_ns`).  The racy rule compares a file's mtime with the
    moment it was hashed, and an mtime is written by the *filesystem's* clock, so
    the moment is recorded in that clock's domain.  ``racy_window_ns`` is how much
    older than its hash a file must be to be trusted; a file on a device other
    than ``root_dev`` (a mount under the source) gets the wide window, because
    its clock was not probed.  The cache key also holds the device and the
    inode change time, so an in-place edit that puts the old mtime back (which
    still moves ``ctime``) is a new file, not a trusted one.
    """
    entries: list[dict[str, Any]] = []
    fresh: dict[str, dict[str, int | str]] = {}
    total = len(candidates)
    stale = 0
    # Files whose filesystem reports no change time distinct from the mtime
    # (the FAT family; any volume that answers the query with the mtime).
    coarse: set[str] = set()      # counted once per file: ``vouched`` runs twice for each

    def vouched(rel: str) -> tuple[dict[str, int | str], bool]:
        """The cache entry for *rel* and whether it may stand in for a fresh hash."""
        size, mtime_ns, _mode, ino, *rest = candidates[rel]
        dev = rest[0] if rest else None
        ctime_ns = rest[1] if len(rest) > 1 else None
        old = cache.get(rel)
        if not isinstance(old, dict):
            old = {}    # a cache that was edited or damaged: hash afresh (review c305b0a, fable-S2-6)
        hashed_at = old.get("at")
        window = _RACY_WINDOW_NS if racy_window_ns is None else racy_window_ns
        if root_dev is not None and dev is not None and dev != root_dev:
            window = max(window, _UNPROBED_WINDOW_NS)
        if mtime_ns % 1_000_000_000 == 0:
            # A whole second is a coarse clock (FAT's two seconds, HFS+'s one):
            # an edit can share the stamp of the one that was hashed, so the
            # margin doubles rather than the entry being distrusted forever,
            # which re-read the whole tree on every run of such a volume.
            window *= 2
        # Windows' FAT driver reports a change time of 0 rather than the mtime
        # (review 06cc623, gemini E2): no change time either way.
        if ctime_ns is not None and change_time_is_not_its_own(ctime_ns, mtime_ns):
            # The filesystem has no change time of its own: the FAT family
            # keeps one timestamp in the directory entry, and a volume or API
            # that reports the modification time back as the change time does
            # the same.  A same-size in-place rewrite with the mtime put back
            # then leaves *every* field of the key unchanged and the cache
            # vouches for the old hash (measured on vfat, REVIEW.iq3_s D2).
            # Treat it like an unprobed share: the one-hour margin, so a
            # scheduled run in steady state re-hashes nothing but an edit
            # inside the hour cannot hide.
            window = max(window, _UNPROBED_WINDOW_NS)
            coarse.add(rel)
        trusted = (
            old.get("size") == size
            and old.get("mtime_ns") == mtime_ns
            and old.get("ino") == ino
            and isinstance(old.get("sha256"), str)
            and isinstance(hashed_at, int)
            and mtime_ns < hashed_at - window
            # A timestamp taken in this machine's clock says nothing about a
            # skewed share's, so it cannot vouch for a file there.
            and (not clock_offset_ns or old.get("fs") is True)
            # ctime and device are new to the key: an entry written before them
            # adopts the current values (below); one that has them must match.
            and (ctime_ns is None or old.get("ctime") in (None, ctime_ns))
            and (dev is None or old.get("dev") in (None, dev))
        )
        return old, trusted

    # What will really be read, so the progress line's rate and estimate describe
    # the hashing and not the files the cache vouches for.
    to_hash = 0 if quiet else sum(
        candidates[rel][0] for rel in candidates if not vouched(rel)[1]
    )
    hashed = [0]
    started_at = time.monotonic()
    pulse = [started_at, started_at]       # when the last progress line / checkpoint went out
    order = sorted(candidates)
    position = {rel: n for n, rel in enumerate(order, 1)}
    meter = _ByteMeter()
    cancel = threading.Event()
    lock = threading.Lock()
    todo: list[str] = []
    renumbered = 0
    for rel in order:
        size_now, mtime_now, _mode, ino_now, *rest = candidates[rel]
        dev = rest[0] if rest else None
        ctime_ns = rest[1] if len(rest) > 1 else None
        old, trusted = vouched(rel)
        if trusted:
            fresh[rel] = dict(old)
            if ctime_ns is not None:
                fresh[rel]["ctime"] = ctime_ns
            if dev is not None:
                fresh[rel]["dev"] = dev
        else:
            had_hash = isinstance(old.get("sha256"), str)
            stale += had_hash
            # Size and stamp unchanged, the inode not: a volume that renumbers its files
            # (FAT and exFAT on a remount, a replug or a trimmed cache, measured; any copy
            # to another disk) makes every cached hash look new (ROADMAP Z43).
            renumbered += (had_hash and old.get("size") == size_now
                           and old.get("mtime_ns") == mtime_now
                           and old.get("ino") is not None and old.get("ino") != ino_now)
            todo.append(rel)

    def hash_one(rel: str) -> None:
        size, mtime_ns, _mode, ino, *rest = candidates[rel]
        dev = rest[0] if rest else None
        ctime_ns = rest[1] if len(rest) > 1 else None
        if not quiet:
            with lock:
                print(f"hashing [{position[rel]}/{total}] {rel} ({human_bytes(size)})", flush=True)
        started = time.time_ns() + clock_offset_ns
        try:
            digest = _sha256_file(source / rel, meter, cancel)
        except SnapshotError:
            if lstat_says(source / rel) != "gone":
                raise
            print(f"Note: {rel} was deleted while the run read the tree; it is not in this snapshot", flush=True)
            return
        entry: dict[str, int | str] = {
            "size": size, "mtime_ns": mtime_ns, "ino": ino, "sha256": digest, "at": started,
        }
        if ctime_ns is not None:
            entry["ctime"] = ctime_ns
        if dev is not None:
            entry["dev"] = dev
        if clock_offset_ns:
            entry["fs"] = True
        with lock:
            fresh[rel] = entry
            hashed[0] += size
            now = time.monotonic()
            if not quiet and now - pulse[0] >= _PULSE_SECONDS:
                pulse[0] = now
                print(_progress_line(hashed[0], to_hash, now - started_at, "hashed"), flush=True)
            if checkpoint is not None and now - pulse[1] >= _CHECKPOINT_SECONDS:
                pulse[1] = now
                checkpoint({**cache, **fresh})

    run_hashing(
        todo, {rel: candidates[rel][0] for rel in todo}, hash_one, meter, cancel, quiet=quiet
    )
    for rel in (r for r in order if r in fresh):
        size, mtime_ns, mode, _ino, *_rest = candidates[rel]
        entries.append(
            {"path": rel, "size": size, "mode": mode, "sha256": fresh[rel]["sha256"],
             "mtime_ns": mtime_ns}
        )
    if coarse and not quiet:
        print(
            f"Note: {len(coarse)} file(s) are on a filesystem with no change time of its own "
            "(FAT/exFAT, or a volume that answers with the modification time); a cached hash "
            "for them is trusted only after an hour, and --payload-rehash re-checks everything",
            flush=True,
        )
    if stale and not quiet:
        print(
            f"Note: {stale} file(s) were hashed again because their size, timestamp or inode "
            "changed since the last run (or are too recent to trust); a copy tool that resets "
            "timestamps does this to every file",
            flush=True,
        )
    if renumbered and not quiet:
        print(
            f"Note: {renumbered} file(s) were hashed again only because their inode number "
            "changed (size and modification time are the same). FAT and exFAT volumes renumber "
            "inodes when remounted or when the system trims its cache, and a copy to another "
            "disk changes them too; the contents are not in doubt, they were only read again",
            flush=True,
        )
    manifest = {
        "format": PAYLOAD_FORMAT,
        "snapshot": manifest_snapshot_id(entries),
        "min_size": min_size,
        "min_git_remote_seafile": PAYLOAD_MIN_TOOL,
        "rule": rule,
        "files": entries,
    }
    if rule == "auto" and ratio is not None:
        # Which cut-off produced this snapshot, recorded beside the rule it
        # belongs to: two machines whose cut-offs differ move files in the
        # 4-64 MiB band between git and the payload on alternate runs, and
        # the fresh-vault guard can only see the difference if it is here
        # (ROADMAP T6).  check_manifest_shape validates it.
        manifest["ratio"] = ratio
    return manifest, fresh


# -- Payload mode --------------------------------------------------------------
#
# Large immutable files do not go through git at all.  Each one is stream-hashed
# (SHA-256) and stored on the server *by its hash*:
#
#     <path>/payload/objects/<first two hex>/<sha256>
#
# inside the vault's own remote directory (the helper ignores what it does not
# know; measured against its push, clone, doctor, gc --tail and gc).  The vault
# commit carries a *manifest* -- path, mode, size, SHA-256, mtime -- so git keeps
# what git is good at (the file list, the checksums, the history of both) and
# Seafile keeps what Seafile is good at (big files, shared blocks).
#
# Why by hash: an object is never replaced by different bytes, so a snapshot is
# just a manifest and costs nothing to keep; a rename or a duplicate uploads
# nothing; concurrent writers cannot conflict (the same name always has the same
# content); and what the server holds depends on no file name, so the server's
# name rules (NFC, ``"`` -> ``%22``, 255 bytes) never apply.
#
# What makes "the same name always has the same content" true is that an object
# is written under a temporary name, hashed *as it is sent*, and renamed to its
# hash only when the bytes that went out are the bytes the name promises.
#
# Specification, requirements and the review that shaped this: PAYLOAD.md.

#: Where the manifest lives inside the snapshot tree.  The directory is reserved:
#: nothing under it is ever staged from the source.
PAYLOAD_RESERVED_DIR = ".seafile-payload"
PAYLOAD_MANIFEST = PAYLOAD_RESERVED_DIR + "/manifest.json"
PAYLOAD_README = PAYLOAD_RESERVED_DIR + "/README.txt"
PAYLOAD_FORMAT = 2
_PAYLOAD_HASH_BLOCK = 8 * 1024 * 1024
#: A cached hash is trusted only if the file's mtime is at least this much older
#: than the moment *this machine* hashed it (git's "racily clean" rule): a
#: same-size edit inside the timestamp granularity would otherwise look untouched.
_RACY_WINDOW_NS = 2_000_000_000
_CACHE_NAME = "payload-cache.json"
#: Objects are uploaded under ``<sha>.part-<token>`` and renamed; retention
#: collects an interrupted run's temporaries through its two phases (D9).
_PART_SUFFIX = ".part-"
#: The ``auto`` selection rule (PAYLOAD.md D1): a file is payload when it is at
#: least ``_AUTO_UPPER`` bytes, or at least ``_AUTO_LOWER`` bytes *and* a sample
#: of it does not compress.
_AUTO_UPPER = 64 * 1024 ** 2
_AUTO_LOWER = 4 * 1024 ** 2
_AUTO_INCOMPRESSIBLE = 0.9
_AUTO_SAMPLE_CHUNK = 256 * 1024
#: Seconds between progress lines while objects upload (an upload of a large tree
#: runs for an hour, and a line per file says nothing about how much is left).
_PULSE_SECONDS = 60.0
#: Seconds between saves of the hash cache while a tree is hashed: what a killed pass
#: loses is at most this much work.
_CHECKPOINT_SECONDS = 60.0
_SIZE_RE = re.compile(r"^\s*(\d+)\s*([kmgt]?)(?:i?b)?\s*$", re.IGNORECASE)
_SIZE_UNITS = {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3, "t": 1024 ** 4}
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_WIN_RESERVED = re.compile(r"^(con(in\$|out\$)?|prn|aux|nul|com[1-9\u00b9\u00b2\u00b3]|lpt[1-9\u00b9\u00b2\u00b3]) *([.:].*)?$", re.IGNORECASE)
_MAX_MTIME_NS = 2 ** 62


def payload_mtime(ns: int) -> int:
    """A file's mtime as the manifest may hold it: 0 up to ``_MAX_MTIME_NS - 1``.

    A time before 1970 or past 2**62 ns is real on a disk, but the manifest's shape check refuses it:
    written as it was, the vault commit was made and the pre-push check then failed on it on every
    run (review c305b0a, gemini-S2-1).  Every comparison of a stat with a manifest entry clamps too.
    """
    return min(max(ns, 0), _MAX_MTIME_NS - 1)

#: ``(size, mtime_ns, mode, inode, device, ctime_ns)`` for one candidate payload file.
Candidate = tuple[int, int, str, int, int, int]


def parse_size(text: str) -> int:
    """``"64M"``, ``"1g"``, ``"500k"`` or ``"1048576"`` as a byte count (0 = off).

    Whole numbers only: ``-1`` would select every file (empty ones too) and
    ``0.5`` would read as "off" without saying so.
    """
    match = _SIZE_RE.match(text)
    if not match:
        raise SnapshotError(
            f"not a size: {text!r} (examples: 64M, 1G, 500k, 1048576, or auto). A bare "
            "--payload-min-size takes the next argument as its value: put SOURCE first, "
            "or write --payload-min-size=auto"
        )
    return int(match.group(1)) * _SIZE_UNITS[match.group(2).lower()]


def payload_location(remote: str) -> tuple[str, str, str | None]:
    """``(library, payload_dir, server_url)`` for a vault remote URL."""
    from git_remote_seafile.url import parse_seafile_url

    try:
        parsed = parse_seafile_url(remote)
    except ValueError as exc:
        raise SnapshotError(f"payload mode needs a seafile:// remote: {exc}") from None
    return parsed.library_name, parsed.repo_path.rstrip("/") + "/payload", parsed.server_url


def object_dir(sha: str) -> str:
    return f"objects/{sha[:2]}"


def _open_client(server_url: str | None) -> Any:
    try:
        from git_remote_seafile.client import SeafileClient
    except ImportError as exc:  # pragma: no cover - environment problem
        raise SnapshotError(f"payload mode needs the git_remote_seafile package: {exc}") from None
    return SeafileClient(server_url=server_url)


def _api(call: Any, what: str) -> Any:
    """Run a server call, turning transport and API errors into a snapshot error."""
    try:
        return call()
    except SnapshotError:
        raise
    except Exception as exc:  # SeafileAPIError, requests errors, JSON errors
        raise SnapshotError(f"{what} failed: {type(exc).__name__}: {exc}") from None


def _sha256_file(
    path: Path, meter: "_ByteMeter | None" = None, cancel: "threading.Event | None" = None
) -> str:
    """SHA-256 of *path*.  *meter* counts the bytes as they are read (the search for
    how many files to hash at once reads it); *cancel*, once set, stops the read
    between blocks so a run that has already failed does not finish a 100 GiB file."""
    digest = hashlib.sha256()
    try:
        with open(extended_path(path), "rb") as fh:
            while True:
                if cancel is not None and cancel.is_set():
                    raise SnapshotError(f"hashing of {path} was stopped")
                block = fh.read(_PAYLOAD_HASH_BLOCK)
                if not block:
                    break
                digest.update(block)
                if meter is not None:
                    meter.add(len(block))
    except OSError as exc:
        # A file another process holds open exclusively (a database, a GIS
        # project on Windows) cannot be read; a backup that skipped it quietly
        # would be worse than one that stops and says which.
        raise SnapshotError(f"cannot read {path}: {exc}") from None
    return digest.hexdigest()


class _HashingFile:
    """A read-only file object that hashes the bytes handed to the uploader.

    The uploader reads the file itself, possibly in chunks and possibly twice
    (a retried chunk seeks back).  Only a *forward-contiguous* first read is
    hashed, so the digest is that of the bytes the server received, in order.
    ``complete`` says whether every byte passed through.
    """

    def __init__(self, fh: Any, size: int, meter: "_ByteMeter | None" = None) -> None:
        self._fh = fh
        self._size = size
        self._meter = meter
        self._hash = hashlib.sha256()
        self._hashed = 0
        #: True once any byte was read a second time (a retried chunk).  The
        #: digest then describes the *first* attempt, not what the server kept.
        self.rewound = False

    def read(self, size: int = -1) -> bytes:
        at = self._fh.tell()
        data = self._fh.read(size)
        if data and self._meter is not None:
            self._meter.add(len(data))
        if data and at < self._hashed:
            self.rewound = True
        if data and at == self._hashed:
            self._hash.update(data)
            self._hashed += len(data)
        return data

    def seek(self, offset: int, whence: int = 0) -> int:
        return int(self._fh.seek(offset, whence))

    def tell(self) -> int:
        return int(self._fh.tell())

    @property
    def complete(self) -> bool:
        return self._hashed == self._size

    def hexdigest(self) -> str:
        return self._hash.hexdigest()


def _sample_ratio(path: Path, size: int) -> float | None:
    """Compressed / raw over three 256 KiB chunks of *path* under a fast deflate.

    ``None`` when nothing could be read: unreadable here is unreadable later, and
    git reports it.  Incompressible data comes out a little *above* 1 (stored
    blocks cost bytes), up to about 1.06.
    """
    raw = comp = 0
    try:
        with open(extended_path(path), "rb") as fh:
            for offset in sorted({0, max(0, size // 2 - _AUTO_SAMPLE_CHUNK // 2),
                                  max(0, size - _AUTO_SAMPLE_CHUNK)}):
                fh.seek(offset)
                chunk = fh.read(_AUTO_SAMPLE_CHUNK)
                raw += len(chunk)
                comp += len(zlib.compress(chunk, 1))
    except OSError:
        return None
    return comp / raw if raw > 0 else None


def _incompressible(path: Path, size: int, ratio: float = _AUTO_INCOMPRESSIBLE) -> bool:
    """Whether a sample of *path* keeps at least *ratio* of its size under deflate
    (``--payload-auto-ratio``; 0.9 unless tuned)."""
    measured = _sample_ratio(path, size)
    return measured is not None and measured >= ratio


def new_survey() -> dict[str, Any]:
    """An empty record for :func:`find_payload_files`: ``small`` and ``big`` are
    ``[count, bytes]``; ``mid`` is ``(size, sample ratio, path)`` per 4-64 MiB file."""
    return {"small": [0, 0], "big": [0, 0], "mid": []}


_CLOUD_PLACEHOLDER_ATTRS = 0x1000 | 0x400000  # OFFLINE | RECALL_ON_DATA_ACCESS


def find_payload_files(
    source: Path, excludes: list[str], min_size: int, auto: bool = False,
    ratio: float = _AUTO_INCOMPRESSIBLE, survey: dict[str, Any] | None = None,
    sampled: dict[str, float] | None = None,
) -> dict[str, Candidate]:
    """``{relative path: (size, mtime_ns, mode, inode)}`` for every payload file.

    A payload file is a *regular* file that no ``--exclude`` removes and that the
    rule selects: size alone (``size >= min_size``), or with *auto* the rule in
    PAYLOAD.md D1.  Symlinks stay with git (they are a few bytes and git stores
    them exactly), as does everything the rule leaves out.  A Windows cloud
    placeholder (OneDrive "files on demand") is refused by name: reading it would
    download it.

    With *auto* and a *survey* (see :func:`new_survey`) it also records what the
    rule saw -- the files under the floor and the sample of every file in the
    4-64 MiB band, not only those it kept -- so the placement report and its
    what-if cost no second pass over the tree.
    """
    found: dict[str, Candidate] = {}
    placeholders: list[str] = []
    floor = _AUTO_LOWER if auto else min_size
    for size, rel in _walk_sizes(source, excludes):
        if rel == PAYLOAD_RESERVED_DIR or rel.startswith(PAYLOAD_RESERVED_DIR + "/"):
            continue
        try:
            st = os.lstat(extended_path(source / rel))
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if getattr(st, "st_file_attributes", 0) & _CLOUD_PLACEHOLDER_ATTRS:
            # Before the size floor (ROADMAP S4): a placeholder below the
            # floor used to fall through to `git add`, which hydrates it (or
            # fails) on a tree whose operator was told placeholders are
            # refused.  One extra lstat per file -- the walk already did one.
            placeholders.append(rel)
            continue
        if size < floor:
            if survey is not None and auto:
                survey["small"][0] += 1
                survey["small"][1] += size
            continue
        if auto and size < _AUTO_UPPER:
            # *sampled* carries an earlier pass's ratios, so choosing a new cut-off
            # does not read the band again.
            measured = sampled[rel] if sampled and rel in sampled else _sample_ratio(source / rel, size)
            if survey is not None and measured is not None:
                survey["mid"].append((size, measured, rel))
            if measured is None or measured < ratio:
                continue
        if survey is not None and auto and size >= _AUTO_UPPER:
            survey["big"][0] += 1
            survey["big"][1] += size
        mode = "100755" if st.st_mode & stat.S_IXUSR else "100644"
        found[rel] = (st.st_size, payload_mtime(st.st_mtime_ns), mode, st.st_ino, st.st_dev,
                      change_time_ns(source / rel, st))
    if placeholders:
        shown = ", ".join(placeholders[:5]) + (" ..." if len(placeholders) > 5 else "")
        raise SnapshotError(
            f"{len(placeholders)} payload file(s) are cloud placeholders (not stored locally), "
            f"and reading them would download them: {shown}. Make them available offline, "
            "or --exclude them"
        )
    return found


# -- the server side -----------------------------------------------------------


def _remote_objects(client: Any, rid: str, base: str, shas: set[str]) -> dict[str, int]:
    """``{sha: size}`` of the objects among *shas* the server already holds.

    Lists only the fan-out directories those hashes fall in (at most 256).
    """
    held: dict[str, int] = {}
    for prefix in sorted({sha[:2] for sha in shas}):
        entries = _api(
            lambda p=prefix: client.list_dir(rid, f"{base}/objects/{p}"),
            f"listing {base}/objects/{prefix}",
        )
        for entry in entries:
            name = entry.get("name")
            if isinstance(name, str) and name in shas and entry.get("type") != "dir":
                size = entry.get("size", -1)
                held[name] = size if isinstance(size, int) and not isinstance(size, bool) else -1
    return held


def _unchanged(source: Path, rel: str, size: int, mtime_ns: int) -> bool:
    try:
        st = os.lstat(extended_path(source / rel))
    except OSError:
        return False
    return st.st_size == size and payload_mtime(st.st_mtime_ns) == mtime_ns


def _commit_object(client: Any, rid: str, directory: str, temp: str, sha: str, size: int) -> bool:
    """Give the verified temporary file its hash name, and say whether the object is stored.

    A rename onto a taken name makes ``<sha> (1)`` (CE 13.0.28): that copy is left alone, like every
    other name this code did not just create.  Stored means the listing, after the rename, shows
    a **file** named ``<sha>`` at the expected size (RESUME.md D1 step 5: no reply names anything).
    A name held at another size is damage: the next run repairs it by overwriting (:func:`_repair_object`);
    nothing is deleted or renamed here.
    """
    temp_path = f"{directory}/{temp}"
    renamed = bool(client.rename_entry(rid, temp_path, sha))
    stored = _holds_object(client.list_dir(rid, directory), sha, size)
    if stored and not renamed:
        client.delete_entry(rid, temp_path)          # our own part file: the object was put there by another writer
    return stored


def _progress_line(done: int, total: int, elapsed: float, verb: str = "uploaded") -> str:
    """``progress: 41.2 GiB of 292.0 GiB uploaded (14%), 52 MiB/s, about 1h20m left``.

    *verb* names the work (uploaded, downloaded, hashed, checked), so every long
    phase reports in the same words.
    """
    rate = done / 1048576 / elapsed if elapsed > 0 else 0.0
    left = f", about {_fmt_elapsed((total - done) / 1048576 / rate)} left" if rate > 0 else ""
    percent = done * 100 // total if total else 100
    return (f"progress: {human_bytes(done)} of {human_bytes(total)} {verb} ({percent}%), "
            f"{rate:.0f} MiB/s{left}")


def _upload_all(
    client: Any, rid: str, server_url: str | None, base: str, source: Path,
    todo: dict[str, dict[str, Any]], jobs: int | None, skip_changing: bool = False,
) -> list[str]:
    """Upload each object in *todo* (``sha -> manifest entry``), *jobs* at once.

    ``jobs=None`` (nothing typed) searches for the number the link can use: it
    starts at 3, the old fixed default, and climbs while the aggregate rate
    grows (:func:`run_climbing`).  A typed number is used exactly, as before.

    Returns the paths left out because they changed (always empty unless
    *skip_changing*, which turns "a file changed" from an error into a list the
    caller drops from the snapshot; a failed upload is still an error).

    Largest first.  Measured on the real server (2026-11-05, 32 MiB files): 1
    writer 27 MiB/s, 2 about 40, 4 about 45, 8 about 62, 12 about 65 -- a shelf at
    3-4 and a rise after it, which is why the search has patience.  Directories are created up front in this thread; each worker
    thread then uses a client of its own (a ``requests`` session is not meant to
    be shared).  The first *server* failure stops the queue and is raised once the
    running uploads have finished -- the next run resumes from what landed.  A file
    that changed (or vanished) after it was hashed is that file's problem, not the
    server's: the rest of the queue still goes up, so one live file, such as a
    database something keeps writing, does not throw away hours of upload, and the
    run then fails naming every such file.

    Each object goes up under a temporary name through a hashing reader and is
    renamed to its hash only if the bytes sent are the bytes the name promises.
    A file edited after it was hashed (or rewritten in place without touching its
    mtime, which a memory-mapped writer on Windows can do) therefore never ends up
    under another content's name -- the failure that otherwise survives every
    later run, because "present at the right size" is all a listing can prove.
    """
    for prefix in sorted({sha[:2] for sha in todo}):
        _api(lambda p=prefix: client.mkdir_p(rid, f"{base}/objects/{p}"),
             f"creating {base}/objects/{prefix}")
    order = sorted(todo, key=lambda sha: (-todo[sha]["size"], todo[sha]["path"]))
    damaged = set(_remote_objects(client, rid, base, set(todo)))      # listed, and not at the right size (todo is what is not whole): repaired by overwriting
    local = threading.local()
    lock = threading.Lock()
    counter = [0]
    failed: list[str] = []
    changed: list[str] = []
    changed_paths: list[str] = []
    total_bytes = sum(todo[sha]["size"] for sha in order)
    uploaded = [0]
    started = time.monotonic()
    last_pulse = [started]
    meter = _ByteMeter()
    seen: set[str] = set()

    def one(sha: str) -> "tuple[str, str] | None":
        if failed:
            return None
        item = todo[sha]
        rel, size = item["path"], item["size"]
        if not _unchanged(source, rel, size, item["mtime_ns"]):
            changed.append(f"{rel}: changed since it was hashed; run again")
            changed_paths.append(rel)
            return None
        with lock:
            if sha not in seen:      # a throttled retry is the same object, not a new one
                seen.add(sha)
                counter[0] += 1
                print(
                    f"uploading [{counter[0]}/{len(order)}] {rel} ({human_bytes(size)})",
                    flush=True,
                )
        directory = f"{base}/{object_dir(sha)}"
        temp = f"{sha}{_PART_SUFFIX}{os.urandom(4).hex()}"
        try:
            worker = getattr(local, "client", None)
            if worker is None:
                worker = local.client = _open_client(server_url)
            if sha in damaged:
                verdict = _repair_object(worker, rid, directory, source, rel, sha, size, meter)
                if verdict == "changed":
                    changed.append(f"{rel}: changed while it was being copied for a repair; run again")
                    changed_paths.append(rel)
                    return None
                if verdict.startswith("failed:"):
                    failed.append(f"{rel}: {verdict[7:]}")
                    return None
                if verdict == "stored":
                    with lock:
                        uploaded[0] += size
                    return None
            try:
                fh = open(extended_path(source / rel), "rb")
            except OSError as exc:
                changed.append(f"{rel}: cannot be read any more ({exc}); run again")
                changed_paths.append(rel)
                return None
            with fh:
                reader = _HashingFile(fh, size, meter)
                ok = worker.upload_file(rid, directory, temp, reader, replace=True)
            if not ok:
                failed.append(f"{rel}: the server did not accept the upload")
                return None
            # A retried chunk means the digest describes the first attempt, not the
            # bytes the server kept: only a fresh read of the whole file, equal to the
            # name and with an unchanged stat, vouches for the object then.
            if reader.rewound:
                clean = (_sha256_file(source / rel) == sha
                         and _unchanged(source, rel, size, item["mtime_ns"]))
            else:
                clean = reader.complete and reader.hexdigest() == sha
            if not clean:
                worker.delete_entry(rid, f"{directory}/{temp}")
                changed.append(f"{rel}: changed while it was being uploaded; run again")
                changed_paths.append(rel)
                return None
            if not _commit_object(worker, rid, directory, temp, sha, size):
                worker.delete_entry(rid, f"{directory}/{temp}")
                failed.append(f"{rel}: the server does not list the object under its name at its size; the next run repairs it")
            else:
                with lock:
                    uploaded[0] += size
                    now = time.monotonic()
                    if now - last_pulse[0] >= _PULSE_SECONDS:
                        last_pulse[0] = now
                        print(_progress_line(uploaded[0], total_bytes, now - started), flush=True)
        except OSError as exc:
            failed.append(f"{rel}: {exc}")
        except Exception as exc:  # SeafileAPIError, requests errors: reported once, below
            text = f"{rel}: {type(exc).__name__}: {exc}"
            if throttle_status(text):
                try:     # the half-sent temporary; best effort, the next run sweeps it anyway
                    cleaner = getattr(local, "client", None)
                    if cleaner is not None:
                        cleaner.delete_entry(rid, f"{directory}/{temp}")
                except Exception:
                    pass
                return ("throttled", text)
            failed.append(text)
        return None

    if jobs is None:
        print(f"payload: uploading {len(order)} object(s) with up to {_UPLOAD_MAX_JOBS} parallel "
              f"uploads, found by measuring (starting at {_UPLOAD_START_JOBS})", flush=True)
        run_climbing(order, one, ceiling=_UPLOAD_MAX_JOBS, meter=meter,
                     exhausted=lambda _sha, msg: failed.append(msg))
    else:
        # A typed number is exact (DESIGN 3.5), but a push-back is still worth a second
        # try: the object goes back in the queue, at most twice, at the same level (T19).
        run_climbing(order, one, ceiling=max(1, jobs), meter=meter, forced=True,
                     exhausted=lambda _sha, msg: failed.append(msg))
    if failed:
        more = (f"; {len(changed)} file(s) also changed while the run was in progress"
                if changed else "")
        raise SnapshotError(
            f"{len(failed)} payload upload(s) failed (the next run resumes); first: {failed[0]}{more}"
        )
    if changed and not skip_changing:
        raise SnapshotError(
            f"{len(changed)} payload file(s) changed while the run was in progress; every "
            f"other file was uploaded and the next run resumes. First: {changed[0]}. Stop "
            "whatever writes them, leave them out with --exclude, or pass "
            "--payload-skip-changing to snapshot the rest without them"
        )
    return sorted(set(changed_paths))


def verify_payload_before_push(
    git_dir: Path,
    source: Path,
    remote: str,
    remote_tip: str | None,
    tip: str,
    manifest: dict[str, Any] | None,
    jobs: int | None = None,
) -> dict[str, tuple[int, str]]:
    """Make sure every object a commit about to be pushed names is on the server.

    A run lists the server once, near its start; hours later (or, for an
    earlier un-pushed snapshot, days) the objects it relied on may be gone.  This
    re-lists, just before the push, every object named by every manifest in
    ``remote_tip..tip``.  Missing ones that the current manifest names are
    re-uploaded from the source; anything else is a snapshot that could not be
    restored, and the push is refused naming it.

    Returns those objects (``sha256`` to size and a path), for the look after
    the push.
    """
    span = f"{remote_tip}..{tip}" if remote_tip else tip
    listed = git(git_dir, source, ["rev-list", span], cwd=source, check=False)
    if listed.returncode != 0:
        # An error is not "no commits": this is the guard that stops a push from
        # naming an object the server lost, and it must not fail open.
        detail = (listed.stderr or "").strip() or f"exit {listed.returncode}"
        raise SnapshotError(
            f"could not list the commits about to be pushed ({detail}); refusing to push "
            "without checking their payload objects on the server"
        )
    commits = [c for c in listed.stdout.split() if c]
    if not commits:
        return {}
    specs = "".join(f"{c}:{PAYLOAD_MANIFEST}\n" for c in commits)
    checked = git(git_dir, source, ["cat-file", "--batch-check"], cwd=source, stdin=specs).stdout
    needed: dict[str, int] = {}
    owners: dict[str, str] = {}
    for line in checked.splitlines():
        parts = line.split()
        if len(parts) != 3 or parts[1] != "blob":
            continue
        body = git(git_dir, source, ["cat-file", "blob", parts[0]], cwd=source).stdout
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            raise SnapshotError(
                f"a payload manifest ({parts[0][:12]}) in the commits about to be pushed is "
                "unreadable; refusing to push it"
            ) from None
        for item in check_manifest_shape(data):
            needed[item["sha256"]] = item["size"]
            owners.setdefault(item["sha256"], item["path"])
    if not needed:
        return {}
    named = {sha: (size, owners[sha]) for sha, size in needed.items()}
    library, base, server_url = payload_location(remote)
    client = _api(lambda: _open_client(server_url), "opening the Seafile client")
    rid = _api(lambda: client.get_repo_id(library), f"finding library {library!r}")
    held = _remote_objects(client, rid, base, set(needed))
    missing = {sha for sha, size in needed.items() if held.get(sha) != size}
    missing -= take_back_aside(client, rid, base, {sha: needed[sha] for sha in missing})
    if not missing:
        return named
    current = {item["sha256"]: item for item in (manifest or {}).get("files", [])}
    redo = {
        sha: current[sha] for sha in missing
        if sha in current and _unchanged(source, current[sha]["path"],
                                         current[sha]["size"], current[sha]["mtime_ns"])
    }
    if redo:
        print(f"re-uploading {len(redo)} payload object(s) that went missing before the push",
              flush=True)
        _upload_all(client, rid, server_url, base, source, redo, jobs)
        after = _remote_objects(client, rid, base, set(redo))
        missing -= {sha for sha, item in redo.items() if after.get(sha) == item["size"]}
    if missing:
        sample = ", ".join(sorted(owners[sha] for sha in missing)[:5])
        raise SnapshotError(
            f"{len(missing)} payload object(s) named by snapshots about to be pushed are "
            f"missing from the server and the source no longer has them (e.g. {sample}); a "
            "restore of those snapshots would fail. Not pushing"
        )
    return named


def verify_payload_after_push(
    source: Path,
    remote: str,
    manifest: dict[str, Any] | None,
    pushed: dict[str, tuple[int, str]],
    jobs: int | None = None,
) -> None:
    """Look once more, after the push, for every object the pushed snapshots name.

    The check before the push cannot see a ``--payload-delete`` on another
    machine that removes an object between that listing and the ref landing: the
    retention run takes no remote lock, and a lock would not help, because the
    push verifies before it takes the lock.  The window is a few minutes at
    most, so one more listing here finds what it took.  An object the source
    still holds as it was is uploaded again; anything else is reported, because
    a snapshot just pushed cannot be restored without it.  ``pushed`` covers the
    older snapshots the same push carried, which ``manifest`` does not name.
    """
    current = {item["sha256"]: item for item in (manifest or {}).get("files") or []}
    needed = {**pushed, **{sha: (item["size"], item["path"]) for sha, item in current.items()}}
    if not needed:
        return
    library, base, server_url = payload_location(remote)
    client = _api(lambda: _open_client(server_url), "opening the Seafile client")
    rid = _api(lambda: client.get_repo_id(library), f"finding library {library!r}")
    held = _remote_objects(client, rid, base, set(needed))
    missing = {sha for sha, (size, _) in needed.items() if held.get(sha) != size}
    missing -= take_back_aside(client, rid, base, {sha: needed[sha][0] for sha in missing})
    if not missing:
        return
    redo = {
        sha: current[sha] for sha in missing
        if sha in current and _unchanged(source, current[sha]["path"],
                                         current[sha]["size"], current[sha]["mtime_ns"])
    }
    if redo:
        print(f"re-uploading {len(redo)} payload object(s) that went missing during the push "
              "(a --payload-delete on another machine?)", flush=True)
        _upload_all(client, rid, server_url, base, source, redo, jobs)
        after = _remote_objects(client, rid, base, set(redo))
        missing -= {sha for sha, item in redo.items() if after.get(sha) == item["size"]}
    if missing:
        sample = ", ".join(sorted(needed[sha][1] for sha in missing)[:5])
        older = sum(1 for sha in missing if sha not in current)
        which = (f"; {older} of them belong only to an earlier snapshot in this push"
                 if older else "")
        raise SnapshotError(
            f"the snapshot was pushed, but {len(missing)} payload object(s) it names are missing "
            f"from the server and the source no longer has them as they were (e.g. {sample})"
            f"{which}; a restore of the snapshots that name them would fail. Take a new "
            "snapshot once the files are back"
        )


# -- Payload retention ---------------------------------------------------------
#
# A snapshot run never deletes an object.  This is the one place that does, and
# it is built around the one way it could lose data: an object that *looks*
# unreferenced because the reader did not see every manifest that names it, or
# because a run that is about to name it has not pushed yet.
#
# So, in order of how much each guard matters:
#
# 1. **Two runs, and a rename between them.**  A run with ``--payload-delete``
#    does not delete what it finds unreferenced; it renames it aside
#    (``<name>.gc-<run>``).  A later run deletes an aside name only if it was
#    listed **before** that run read the history, the history does not name the
#    object, and it has been aside for the grace period.  So a push that names it
#    either landed before the history was read (it is kept, and renamed back) or
#    checked the server more than a grace period before it wrote its ref.  No ref
#    re-read and no client clock is involved: both times are the server's, on the
#    run files in ``payload/gc-runs/``.
# 2. **Every manifest.**  It reads the manifest of every commit reachable from
#    every ref of the remote -- and of the local vault, whose un-pushed snapshots
#    may name objects already uploaded.  A manifest it cannot read, or whose
#    format it does not know, stops it; it never treats "cannot parse" as "names
#    nothing".
# 3. **No refs it cannot see.**  A ref the helper cannot list (a Seafile conflict
#    copy) would hide a snapshot, so their presence stops it.
# 4. **Only exact object names**, nothing else in the directory.
#
# Deleting frees quota at once; disk is freed only after the library's history
# expires and the server's GC runs (SNAPSHOT.md section 15.1).

_OBJECT_NAME = re.compile(r"^[0-9a-f]{64}$")


#: An object, or the temporary an interrupted upload left beside it.
_COLLECTABLE_NAME = re.compile(r"^[0-9a-f]{64}(\.part-[0-9a-f]+)?$")
DEFAULT_GRACE_DAYS = 7.0
#: A grace period shorter than this is refused: it would let a retention run
#: delete what a snapshot run, started hours earlier, is about to reference.
_MIN_GRACE_DAYS = 1.0
#: ``<object or temporary>.gc-<run>``: set aside by a retention run.  Writers never count it as present.
_ASIDE_NAME = re.compile(r"^([0-9a-f]{64}(?:\.part-[0-9a-f]+)?)\.gc-([0-9a-f]{16})$")
_RUNS_DIR = "gc-runs"
#: ``<ref>=<id>`` as a refusal prints it (``--payload-accept-rewrite``).
_ACCEPT_VALUE = re.compile(r"^(refs/.+)=([0-9a-f]{12,64})$")


class _LostRef(NamedTuple):
    ref: str
    old: str      #: what the last --payload-delete run recorded (an annotated tag: the tag object)
    why: str

    def option(self) -> str:
        """The option to paste.  Windows: cmd keeps single quotes, so double ones where they are safe."""
        value = f"{self.ref}={self.old[:12]}"
        if os.name != "nt" or any(c in value for c in '$`%"'):
            return "--payload-accept-rewrite " + shlex.quote(value)
        return "--payload-accept-rewrite " + (value if re.fullmatch(r"[\w./=-]+", value) else f'"{value}"')


def _unquoted(value: str) -> str:
    """cmd.exe hands single quotes through to the program."""
    return value[1:-1] if len(value) > 1 and value[0] == value[-1] == "'" else value


def _consent_problem(lost: list[_LostRef], accepted: list[str], keep: int | None, expired: int,
                     accept_loss: bool) -> str | None:
    """Why a delete run must not go on, or ``None``.

    The values given must be exactly the losses found: one value left in a scheduled job then stops
    the next run, and cannot cover a loss nobody has seen.  ``--payload-accept-loss`` is the
    consent for ``--payload-keep``'s expiry only; such a job carries it for ever."""
    pairs = [(value, _ACCEPT_VALUE.match(_unquoted(value))) for value in accepted]

    def names(match: Any, item: _LostRef) -> bool:
        return match is not None and match.group(1) == item.ref and item.old.startswith(match.group(2))

    unnamed = [item for item in lost if not any(names(m, item) for _, m in pairs)]
    unused = [value for value, m in pairs if not any(names(m, item) for item in lost)]
    problems: list[str] = []
    if unnamed:
        problems.append(
            f"the remote's history was rewritten since the last --payload-delete run ({len(unnamed)} "
            "ref(s)); if that is intended, add the option listed below for each")
    if unused:
        problems.append(f"--payload-accept-rewrite {unused[0]} matches no lost ref: remove it (a value "
                        "accepts one loss, once)")
    if keep is not None and expired and not accept_loss:
        problems.append(f"--payload-keep {keep} would make {expired} older snapshot(s) unrestorable; if "
                        "that is intended, run again with --payload-accept-loss")
    if not problems:
        return None
    return ("refusing to set aside or delete: " + "; ".join(problems)
            + ". Objects that only those snapshots need would otherwise be deleted after the grace period"
            + "".join(f"\n  {item.option()}    ({item.why})" for item in unnamed))


def _run_times(client: Any, rid: str, base: str) -> dict[str, float]:
    """``{run id: server mtime}`` of the retention runs that left a run file."""
    times: dict[str, float] = {}
    for entry in client.list_dir(rid, f"{base}/{_RUNS_DIR}"):
        name, stamp = entry.get("name"), entry.get("mtime")
        if (entry.get("type") != "dir" and isinstance(name, str) and re.fullmatch(r"[0-9a-f]{16}", name)
                and isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and stamp > 0):
            times[name] = float(stamp)
    return times


def _listed(client: Any, rid: str, path: str) -> bool:
    folder, _, name = path.rpartition("/")
    return any(entry.get("name") == name for entry in client.list_dir(rid, folder))


def _start_run(client: Any, rid: str, base: str) -> tuple[str, dict[str, float]]:
    """Write this run's file; its listed mtime is the only clock a deletion is timed on."""
    run = os.urandom(8).hex()
    client.mkdir_p(rid, f"{base}/{_RUNS_DIR}")
    client.upload_file(rid, f"{base}/{_RUNS_DIR}", run, b"1\n", replace=True)
    times = _run_times(client, rid, base)
    if run not in times:
        raise SnapshotError(f"{base}/{_RUNS_DIR}/{run} was written but is not listed; nothing was deleted")
    return run, times


def add_payload_gc_arguments(parser: Any) -> None:
    parser.add_argument(
        "--payload-gc",
        action="store_true",
        help="payload retention: report the stored objects that no snapshot in the remote's "
        "history (nor the local vault) references. With --payload-delete, set them aside, "
        "and delete those that stayed aside and unreferenced for --payload-grace-days. Needs --remote; "
        "--vault adds the local vault's refs",
    )
    parser.add_argument(
        "--payload-verify",
        nargs="?",
        const="20",
        default=None,
        metavar="N|all",
        help="download N randomly chosen payload objects (default 20, or 'all') of the newest "
        "snapshot of the remote and check each against its SHA-256. The server cannot report a "
        "content hash, so this is the only way to find an object that was damaged after it was "
        "stored. Needs --remote",
    )
    parser.add_argument(
        "--payload-delete",
        action="store_true",
        help="with --payload-gc: act. A run only sets unreferenced objects aside; a "
        "later run deletes those still unreferenced after the grace period",
    )
    parser.add_argument(
        "--payload-keep",
        type=int,
        default=None,
        metavar="N",
        help="with --payload-gc: count only the newest N snapshots of each branch and tag "
        "as using objects. Objects only older snapshots need become unused and, with "
        "--payload-delete, are removed after the grace period -- those older snapshots can "
        "then no longer be restored. Default: keep every snapshot",
    )
    parser.add_argument(
        "--payload-no-vault",
        action="store_true",
        help="with --payload-gc --payload-delete: delete without --vault. Snapshots that "
        "exist only in a vault on some machine (not yet pushed) would then count as "
        "unreferenced, so this must be said out loud",
    )
    parser.add_argument(
        "--payload-accept-loss",
        action="store_true",
        help="with --payload-gc --payload-delete: go on although --payload-keep makes older "
        "snapshots unrestorable. It does not accept a deleted or rewritten branch or tag",
    )
    parser.add_argument(
        "--payload-accept-rewrite",
        action="append",
        default=None,
        metavar="REF=ID",
        help="with --payload-gc --payload-delete: accept the loss of one branch or tag deleted, moved "
        "or force-pushed since the last --payload-delete run, as the refusal prints it. Repeatable; "
        "the values must be exactly the losses found",
    )
    parser.add_argument(
        "--payload-allow-non-owner", action="store_true",
        help="with --payload-gc --payload-delete: delete although this account does not own "
        "the library on Seafile Professional, where a folder permission could hide snapshots "
        "from it; say so only when no folder permission applies to this account",
    )
    parser.add_argument(
        "--payload-grace-days",
        type=float,
        default=DEFAULT_GRACE_DAYS,
        metavar="DAYS",
        help=f"with --payload-gc: how old an unreferenced object must be to be set aside, and "
        f"how long it must stay aside before it is deleted (default {DEFAULT_GRACE_DAYS:g}, minimum {_MIN_GRACE_DAYS:g})",
    )


def payload_gc_conflicts(args: argparse.Namespace) -> list[str]:
    problems: list[str] = []
    if args.payload_verify is not None:
        for flag, value in (("--restore", args.restore), ("--maintain", args.maintain),
                            ("--dry-run", args.dry_run), ("--payload-gc", args.payload_gc),
                            ("--payload-min-size", args.payload_min_size),
                            ("--payload-auto-ratio", args.payload_auto_ratio is not None),
                            ("--no-payload", args.no_payload)):
            if value:
                problems.append(f"{flag} does not apply to --payload-verify")
        if not args.remote:
            problems.append("--payload-verify requires --remote <url>")
        if args.payload_verify != "all" and not args.payload_verify.isdigit():
            problems.append("--payload-verify takes a count or 'all'")
        elif args.payload_verify != "all" and int(args.payload_verify) < 1:
            problems.append("--payload-verify takes a count of at least 1")
    if args.payload_gc:
        for flag, value in (("--restore", args.restore), ("--maintain", args.maintain),
                            ("--dry-run", args.dry_run), ("--payload-min-size", args.payload_min_size),
                            ("--no-payload", args.no_payload),
                            ("--payload-jobs", args.payload_jobs), ("--exclude", args.exclude),
                            ("--no-push", args.no_push)):
            if value:
                problems.append(f"{flag} does not apply to --payload-gc")
        if not args.remote:
            problems.append("--payload-gc requires --remote <url>")
        if args.payload_grace_days < _MIN_GRACE_DAYS:
            problems.append(f"--payload-grace-days must be at least {_MIN_GRACE_DAYS:g}")
        if args.payload_keep is not None and args.payload_keep < 1:
            problems.append("--payload-keep must be at least 1")
        if args.payload_delete and not args.vault and not args.payload_no_vault:
            problems.append(
                "--payload-delete needs --vault <the long-lived vault>: a snapshot that is "
                "only in a vault and was never pushed would look unreferenced. Pass "
                "--payload-no-vault if the remote really is the only copy"
            )
        if not args.payload_delete:
            for flag, value in (("--payload-no-vault", args.payload_no_vault),
                                ("--payload-allow-non-owner", args.payload_allow_non_owner),
                                ("--payload-accept-loss", args.payload_accept_loss),
                                ("--payload-accept-rewrite", args.payload_accept_rewrite)):
                if value:
                    problems.append(f"{flag} only applies to --payload-gc --payload-delete")
        elif args.payload_no_vault and args.vault:
            problems.append("--payload-no-vault and --vault contradict each other")
        for value in args.payload_accept_rewrite or ():
            if not _ACCEPT_VALUE.match(_unquoted(value)):
                problems.append(f"--payload-accept-rewrite takes REF=ID as the refusal prints it "
                                f"(refs/...=12 or more hex digits), not {value!r}")
    else:
        for flag, value in (("--payload-no-vault", args.payload_no_vault),
                            ("--payload-allow-non-owner", args.payload_allow_non_owner),
                            ("--payload-accept-loss", args.payload_accept_loss),
                            ("--payload-accept-rewrite", args.payload_accept_rewrite)):
            if value:
                problems.append(f"{flag} only applies to --payload-gc")
        if args.payload_delete:
            problems.append("--payload-delete only applies to --payload-gc")
        if args.payload_keep is not None:
            problems.append("--payload-keep only applies to --payload-gc")
        if args.payload_grace_days != DEFAULT_GRACE_DAYS:
            problems.append("--payload-grace-days only applies to --payload-gc")
    return problems


class _History(NamedTuple):
    hashes: dict[str, int]       #: every referenced object and its size
    commits: int                 #: commits scanned
    manifests: int               #: distinct manifests found
    tips: dict[str, str]         #: the remote's refs now: ``refs/heads/x`` -> commit
    dropped: list[_LostRef]      #: refs seen by the last --payload-delete that lost history
    expired: int                 #: commits --payload-keep leaves out of the count
    lost_paths: tuple[str, ...] = ()  #: paths only the commits --payload-keep leaves out hold


def _hashes_in_history(
    remote: str | None, vault: Path | None, keep: int | None = None,
    seen: dict[str, str] | None = None, want_lost: bool = True, newest: bool = False,
) -> _History:
    """Every payload object referenced from every ref of *remote* and, when given, of
    the local *vault* (which must be one).  *seen* is the ref tips the last
    --payload-delete run saw: any that the remote no longer contains are reported.
    With ``remote=None`` only the vault is read: nothing is downloaded."""
    if vault is not None and not (vault / ".git").exists():
        raise SnapshotError(
            f"--vault {vault} is not a vault (it has no .git); refusing to run without the "
            "un-pushed snapshots it was meant to protect"
        )
    if vault is not None and remote is not None:
        # The vault is read below through an alternate, which no fetch walks: look for its holes here
        # (review c305b0a, fable-S2-1).  Alone (remote=None) it is walked in place further down.
        require_complete_history(vault / ".git", walk=True)
    with tempfile.TemporaryDirectory(prefix="grs-payload-gc-") as td:
        # Only the vault to read: use it where it is.  Fetching it into a
        # scratch repository copied the whole vault into the temp directory
        # (with no free-space check) to answer a question git can ask in place.
        in_place = remote is None and vault is not None
        repo = (vault / ".git") if in_place and vault is not None else _scratch_history_repo(td)
        if remote is not None:
            # What is deleted is decided from this fetch, so the helper must not
            # advertise a subset of the refs: a ref it can only warn about and
            # skip makes that branch's objects look unreferenced.
            previous = os.environ.get("SEAFILE_STRICT_REFS")
            os.environ["SEAFILE_STRICT_REFS"] = "1"
            try:
                git(
                    repo, None,
                    ["fetch", "-q", "--no-tags", remote,
                     "+refs/heads/*:refs/remotes/remote/*", "+refs/tags/*:refs/remotes/remote-tags/*"],
                    cwd=Path(td), status=f"fetching the history of {remote}", stall_limit=None,
                )
            finally:
                if previous is None:
                    os.environ.pop("SEAFILE_STRICT_REFS", None)
                else:
                    os.environ["SEAFILE_STRICT_REFS"] = previous
        if vault is not None and not in_place:
            # The vault is read where it lies: with its object store as an
            # alternate the fetch below finds every object already present and
            # transfers none, where it used to copy the whole vault into the
            # temp directory (ROADMAP S7).
            alternates = repo / "objects" / "info" / "alternates"
            alternates.parent.mkdir(parents=True, exist_ok=True)
            alternates.write_bytes((vault / ".git" / "objects").as_posix().encode("utf-8") + b"\n")   # LF: write_text wrote CRLF on Windows (fable-S2-3)
            git(
                repo, None,
                ["fetch", "-q", "--no-tags", str(vault),
                 "+refs/heads/*:refs/remotes/local/*", "+refs/tags/*:refs/remotes/local-tags/*"],
                cwd=Path(td),
            )
        require_complete_history(repo, walk=in_place)
        tips: dict[str, str] = {}
        for line in git(
            repo, None, ["for-each-ref", "--format=%(objectname) %(refname)",
                         "refs/remotes/remote/", "refs/remotes/remote-tags/"], cwd=Path(td),
        ).stdout.splitlines():
            oid, _, name = line.partition(" ")
            if name.startswith("refs/remotes/remote-tags/"):
                tips["refs/tags/" + name[len("refs/remotes/remote-tags/"):]] = oid
            elif name.startswith("refs/remotes/remote/"):
                tips["refs/heads/" + name[len("refs/remotes/remote/"):]] = oid
        dropped: list[_LostRef] = []
        for ref, old in sorted((seen or {}).items()):
            now = tips.get(ref)
            if now is None:
                dropped.append(_LostRef(ref, old, "deleted"))
            elif now != old and ref.startswith("refs/tags/"):
                # A tag pins one snapshot.  History is linear, so a pin moved forward still contains
                # the old tip, which --payload-keep would then expire without a word (round 52).
                dropped.append(_LostRef(ref, old, "the tag was moved"))
            elif now != old and git(
                repo, None, ["merge-base", "--is-ancestor", old, now], cwd=Path(td), check=False,
            ).returncode != 0:
                dropped.append(_LostRef(ref, old, f"no longer contains {old[:12]}"))
        expired = 0
        lost: tuple[str, ...] = ()
        if keep is None:
            commits = [c for c in git(repo, None, ["rev-list", "--all"], cwd=Path(td)).stdout.split() if c]
        else:
            refs = git(repo, None, ["for-each-ref", "--format=%(objectname)"], cwd=Path(td)).stdout.split()      # ids: a name may not fit a command line
            refs = _not_only_behind(repo, td, tips, refs) if newest and remote and vault else refs          # what is needed, not what to keep
            kept: set[str] = set()
            for ref in sorted(set(refs)):
                kept.update(git(repo, None, ["rev-list", f"--max-count={keep}", ref],
                                cwd=Path(td)).stdout.split())
            commits = sorted(kept)
            everything = set(git(repo, None, ["rev-list", "--all"], cwd=Path(td)).stdout.split())
            # Only a snapshot that has a manifest can become unrestorable: one taken
            # before payload mode is whole in git and stays restorable.
            older = "".join(f"{c}:{PAYLOAD_MANIFEST}\n" for c in sorted(everything - kept))
            if older:
                listed = git(repo, None, ["cat-file", "--batch-check"], cwd=Path(td),
                             stdin=older).stdout.splitlines()
                expired = sum(1 for line in listed
                              if len(line.split()) == 3 and line.split()[1] == "blob")
            # Only --payload-gc prints it: --payload-verify read every older manifest for a value it
            # never used, and one unreadable old manifest stopped it (review c305b0a, fable-S2-7).
            lost = paths_only_in_older_snapshots(repo, Path(td), kept, everything) if expired and want_lost else ()
        if not commits:
            return _History({}, 0, 0, tips, dropped, expired, lost)
        specs = "".join(f"{c}:{PAYLOAD_MANIFEST}\n" for c in commits)
        checked = git(repo, None, ["cat-file", "--batch-check"], cwd=Path(td), stdin=specs).stdout
        blobs = sorted({
            line.split()[0] for line in checked.splitlines()
            if len(line.split()) == 3 and line.split()[1] == "blob"
        })
        hashes: dict[str, int] = {}
        for oid in blobs:
            body = git(repo, None, ["cat-file", "blob", oid], cwd=Path(td)).stdout
            try:
                data = json.loads(body)
            except (ValueError, RecursionError):
                raise SnapshotError(
                    f"a payload manifest in the history ({oid[:12]}) is unreadable; refusing "
                    "to decide what is unreferenced"
                ) from None
            for item in check_manifest_shape(data, f"the payload manifest {oid[:12]}"):
                hashes[item["sha256"]] = item["size"]
        return _History(hashes, len(commits), len(blobs), tips, dropped, expired, lost)


def _refs_the_helper_cannot_see(client: Any, rid: str, repo_path: str) -> list[str]:
    """Names under ``refs/`` that are copies Seafile made (invisible to git): conflict copies, and numbered
    ones (``snapshot (1)``), which no ref can be called."""
    from git_remote_seafile.refs import is_conflict_copy, is_numbered_copy
    found: list[str] = []
    stack = [f"{repo_path}/refs"]
    while stack:
        directory = stack.pop()
        for entry in client.list_dir(rid, directory):
            name = entry.get("name", "")
            full = f"{directory}/{name}"
            if is_conflict_copy(name) or is_numbered_copy(name):
                found.append(full)
            if entry.get("type") == "dir":
                stack.append(full)
    return found


def payload_verify(
    remote: str, vault: Path | None, *, count: str, allow_low_disk: bool = False
) -> int:
    """Download a sample of the newest snapshot's objects and check their SHA-256."""
    library, base, server_url = payload_location(remote)
    client = _api(lambda: _open_client(server_url), "opening the Seafile client")
    rid = _api(lambda: client.get_repo_id(library), f"finding library {library!r}")
    _require_room_for_history(client, rid, base[: -len("/payload")], allow_low_disk)
    history = _hashes_in_history(remote, vault, 1, want_lost=False, newest=True)
    sizes, manifests = history.hashes, history.manifests
    if manifests == 0:
        raise SnapshotError("found no payload manifest in the newest snapshot of the remote")
    shas = sorted(sizes)
    chosen = shas if count == "all" else sorted(random.sample(shas, min(int(count), len(shas))))
    print(f"verifying {len(chosen)} of {len(shas)} object(s) of the newest snapshot ...", flush=True)
    bad: list[str] = []
    total_bytes = sum(sizes[sha] for sha in chosen)
    checked = 0
    started = last_pulse = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="grs-payload-verify-") as td:
        for index, sha in enumerate(chosen, 1):
            why = _download_verified(
                client, rid, f"{base}/{object_dir(sha)}/{sha}", Path(td) / sha,
                {"size": sizes[sha], "sha256": sha}, Path(td),
            )
            (Path(td) / sha).unlink(missing_ok=True)
            if why is not None:
                bad.append(f"{sha}: {why}")
            checked += sizes[sha]
            now = time.monotonic()
            if index % 10 == 0 or index == len(chosen):
                print(f"checked [{index}/{len(chosen)}]", flush=True)
            if now - last_pulse >= _PULSE_SECONDS:
                last_pulse = now
                print(_progress_line(checked, total_bytes, now - started, "checked"), flush=True)
    if bad:
        shown = "\n  ".join(bad[:20])
        raise SnapshotError(f"{len(bad)} of {len(chosen)} sampled object(s) are damaged:\n  {shown}")
    print(f"verified {len(chosen)} object(s): every sampled object matches its SHA-256")
    record_verification(client, rid, base, len(chosen), len(shas))
    RUN_FACTS.update(checked=len(chosen), objects=len(shas), damaged=0)
    return 0


def history_fetch_space_problem(
    client: Any, rid: str, repo_path: str, scratch: Path, *, allow_low_disk: bool
) -> str | None:
    """A reason the remote's history would not fit in *scratch*, or ``None``.

    The history is read by fetching the remote into a scratch repository, which
    downloads every pack; a full volume stops the run mid-fetch with whatever
    git says about it.  The packs' listed sizes are what the fetch will write.
    """
    need = sum(
        e.get("size", 0) for e in client.list_dir(rid, f"{repo_path}/objects/pack")
        if e.get("type") == "file" and isinstance(e.get("size"), int)
    )
    try:
        free = shutil.disk_usage(scratch).free
    except OSError:
        return None
    if need + _FREE_SPACE_MARGIN_BYTES <= free or allow_low_disk:
        return None
    return (
        f"refusing to fetch the history: the remote's packs are {human_bytes(need)} and "
        f"{scratch} has {human_bytes(free)} free ({human_bytes(_FREE_SPACE_MARGIN_BYTES)} is "
        "kept in reserve). Point TMPDIR (TEMP on Windows) at a larger volume, or pass "
        "--allow-low-disk to try anyway"
    )


def _require_room_for_history(client: Any, rid: str, repo_path: str, allow_low_disk: bool) -> None:
    """Refuse before a command that fetches the remote's history into the temp volume.

    ``--payload-verify`` reads the same history as retention does and is the
    command run after something looked wrong, which is when the volume is
    least likely to have room (REVIEW.af9e9e1 T1.1).
    """
    problem = _api(
        lambda: history_fetch_space_problem(
            client, rid, repo_path, Path(tempfile.gettempdir()), allow_low_disk=allow_low_disk
        ),
        "listing the remote's packs",
    )
    if problem:
        raise SnapshotError(problem)


def payload_gc(
    remote: str, vault: Path | None, *, delete: bool, grace_days: float, keep: int | None = None,
    accept_loss: bool = False, from_vault: bool = False, allow_low_disk: bool = False,
    allow_non_owner: bool = False, accepted: list[str] | None = None,
) -> int:
    """Report, and with *delete* set aside and later delete, unreferenced payload objects.

    ``from_vault`` is for the routine report that follows a push: the history is
    read from the local vault (which a pushing run has just made equal to the
    remote's tip) instead of being downloaded again, and nothing is renamed or
    deleted.  It must not be combined with *delete*.
    """
    if from_vault and delete:
        raise SnapshotError("internal error: a vault-only history cannot back a deletion")
    if grace_days < _MIN_GRACE_DAYS:
        raise SnapshotError(f"the grace period must be at least {_MIN_GRACE_DAYS:g} day(s)")
    library, base, server_url = payload_location(remote)
    repo_path = base[: -len("/payload")]
    client = _api(lambda: _open_client(server_url), "opening the Seafile client")
    rid = _api(lambda: client.get_repo_id(library), f"finding library {library!r}")

    conflicts = _api(lambda: _refs_the_helper_cannot_see(client, rid, repo_path), "listing refs")
    if conflicts:
        raise SnapshotError(
            f"{len(conflicts)} ref(s) are Seafile conflict copies or numbered copies the history reader cannot "
            f"see ({', '.join(conflicts[:5])}); a snapshot reachable only from one would look "
            "unreferenced. In the web interface, give each one that holds snapshots you want a branch name of "
            "its own (such as snapshot-copy), delete the others, and run again"
        )
    partial_view = _require_whole_history(client, rid, delete, check=not (allow_non_owner or from_vault))
    if not from_vault:
        _require_room_for_history(client, rid, repo_path, allow_low_disk)
    seen = {} if from_vault else read_seen_tips(client, rid, base)
    # Listed BEFORE the history is read: only an aside name seen here may be deleted below.
    stored: dict[str, int] = {}
    changed: dict[str, float] = {}
    aside: dict[str, int] = {}
    others = 0
    for prefix in (f"{n:02x}" for n in range(256)):
        entries = _api(
            lambda p=prefix: client.list_dir(rid, f"{base}/objects/{p}"),
            f"listing {base}/objects/{prefix}",
        )
        for entry in entries:
            name = entry.get("name", "")
            if entry.get("type") == "dir" or not isinstance(name, str):
                others += 1
                continue
            size = entry.get("size", 0)
            size = size if isinstance(size, int) and not isinstance(size, bool) else 0
            if _ASIDE_NAME.match(name):
                aside[name] = size
            elif _COLLECTABLE_NAME.match(name):
                stored[name] = size
                stamp = entry.get("mtime")
                if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and stamp > 0:
                    changed[name] = float(stamp)
            else:
                others += 1
    history = _hashes_in_history(None if from_vault else remote, vault, keep, seen)
    sizes_by_hash, commits, manifests = history.hashes, history.commits, history.manifests
    referenced = set(sizes_by_hash)
    if keep is not None:
        print(f"--payload-keep {keep}: only the newest {keep} snapshot(s) of each branch and "
              f"tag count as using objects; {history.expired} older snapshot(s) become "
              f"unrestorable once their objects are deleted")
        print(lost_paths_line(history.lost_paths))
    if history.dropped:
        print("Warning: the remote's history changed since the last --payload-delete run:\n  "
              + "\n  ".join(f"{item.ref}: {item.why}; to accept: {item.option()}" for item in history.dropped)
              + "\n  snapshots only reachable from there no longer count as using objects")
        RUN_FACTS["lost_refs"] = [{"ref": item.ref, "id": item.old} for item in history.dropped]
    print(f"history: {commits} commit(s), {manifests} distinct manifest(s), "
          f"{len(referenced)} referenced object(s)")

    # A temporary is never referenced; the grace period keeps one that a run in
    # progress is still writing.
    unused = {name for name in stored if name[:64] not in referenced or len(name) > 64}
    aside_of = {name: _ASIDE_NAME.match(name).group(1) for name in aside}      # type: ignore[union-attr]
    wanted_back = {name for name, origin in aside_of.items() if len(origin) == 64 and origin in referenced}
    missing = referenced - {name for name in stored if len(name) == 64} - {aside_of[n] for n in wanted_back}
    grace = grace_days * 86400

    def total(names: Any, sizes: dict[str, int]) -> str:
        return human_bytes(sum(sizes[n] for n in names))

    runs = _api(lambda: _run_times(client, rid, base), f"listing {base}/{_RUNS_DIR}")
    estimate = float(client.get_server_time())       # for the report only; a deletion uses a run file's time
    old_aside = {n for n in aside if n not in wanted_back
                 and estimate - runs.get(n.rsplit(".gc-", 1)[1], estimate) >= grace}
    print(f"stored : {len(stored)} object(s), {total(stored, stored)} under {base}/objects")
    print(f"in use : {len(stored) - len(unused)} object(s), {total(set(stored) - unused, stored)}")
    print(f"unused : {len(unused)} object(s), {total(unused, stored)}")
    say_undated(unused, changed)
    print(f"set aside: {len(aside)} object(s), {total(aside, aside)}; for at least {grace_days:g} day(s) "
          f"and unused (deletable): {len(old_aside)}, {total(old_aside, aside)}")
    if wanted_back:
        print(f"  {len(wanted_back)} set-aside object(s) are in use again; a restore (0.10.10 or later) reads "
              "them where they are, and the next --payload-delete run renames them back")
    if others:
        print(f"other  : {others} entry(ies) that are not objects (left alone)")
    if missing:
        print(f"Warning: {len(missing)} object(s) named by a manifest are NOT on the server; "
              f"the snapshots that need them cannot be restored")
    needed_now = missing and missing & set(_hashes_in_history(None if from_vault else remote, vault, keep=1, want_lost=False, newest=True).hashes)
    print(verification_note(client, rid, base))

    if not delete:
        # Seed the history-rewrite fence: a report that read the *remote's*
        # history and found no baseline writes the tips it saw, so the first
        # delete run has something to compare against (ROADMAP S2).  Only
        # when none exists — rewriting an existing baseline to current tips
        # would mask a rewrite that happened since the last delete run — and
        # never on the vault-only weekly report, whose tips may be stale.
        if not seen and not from_vault and history.tips and not partial_view:
            if write_seen_tips(client, rid, base, history.tips):      # a failed save has warned
                print("fence baseline: recorded the ref tips this report saw (the "
                      "first --payload-delete run compares against them)")
        if unused or aside:
            print("\nnothing changed (report only); --payload-delete sets unused objects aside now "
                  "and deletes them once they have stayed aside and unused for the grace period")
        return EXIT_WARNINGS if needed_now else 0          # the newest backup cannot be restored whole
    if manifests == 0:
        raise SnapshotError(
            "found no payload manifest anywhere in the history, so every object would look "
            "unreferenced; refusing to set aside or delete (wrong remote, or a fetch that "
            "returned nothing?)"
        )
    problem = _consent_problem(history.dropped, accepted or [], keep, history.expired, accept_loss)
    if problem:
        raise SnapshotError(problem)
    # The fence goes up before anything moves: a baseline saved after the deletes, and lost, left the next
    # run comparing against older tips, so a rewrite made since was not seen and needed no consent.
    if not write_seen_tips(client, rid, base, history.tips):
        raise SnapshotError(
            f"the record of the ref tips ({base}/{_SEEN_NAME}) could not be saved and read back, so a later "
            "run could miss a rewritten history; nothing was set aside or deleted. Run again"
        )
    run, runs = _api(lambda: _start_run(client, rid, base), "starting the retention run")
    now = runs[run]

    def where(name: str) -> str:
        return f"{base}/{object_dir(name[:64])}/{name}"

    restored = deleted = set_aside = 0
    freed = 0
    still_used: set[str] = set()      # run ids an aside name still carries
    for name in sorted(aside):
        origin, since = aside_of[name], name.rsplit(".gc-", 1)[1]
        if name in wanted_back:
            if origin not in stored and client.rename_entry(rid, where(name), origin):
                restored += 1
            else:
                still_used.add(since)
        elif since not in runs:
            # Its run file is gone, so its age is unknown: it starts again under this run.
            client.rename_entry(rid, where(name), f"{origin}.gc-{run}")
            still_used.add(run)
        elif now - runs[since] >= grace:
            if client.delete_entry(rid, where(name)):
                deleted += 1
                freed += aside[name]
            elif _listed(client, rid, where(name)):          # gone already: another run, or a writer took it back
                raise SnapshotError(f"the server refused to delete {name}")
        else:
            still_used.add(since)
    # Set aside what is unused and older than the grace period: a younger one may belong to a run
    # that is still working.
    for index, name in enumerate(sorted(unused), 1):
        if now - changed.get(name, now) < grace:
            continue
        if not client.rename_entry(rid, where(name), f"{name}.gc-{run}"):
            if _listed(client, rid, where(name)):
                raise SnapshotError(f"the server refused to set aside {name}")
            continue
        set_aside += 1
        still_used.add(run)
        if index % 100 == 0:
            print(f"set aside [{index}/{len(unused)}]", flush=True)
    if set_aside:      # the grace period counts from the last rename, not from the start of a long run
        client.upload_file(rid, f"{base}/{_RUNS_DIR}", run, b"2\n", replace=True)
    # A run file nothing carries any more.  Only an old one: a younger one may be a run in progress.
    for other, stamp in sorted(runs.items()):
        if other not in still_used and (other == run or now - stamp >= grace):
            client.delete_entry(rid, f"{base}/{_RUNS_DIR}/{other}")
    swept = sweep_probe_debris(client, rid, f"{base}/objects")
    if swept:
        print(f"removed {swept} file(s) a killed link probe left in {base}/objects")
    if restored:
        print(f"renamed back {restored} set-aside object(s) that are in use again")
    print(f"set aside {set_aside} unused object(s); deleted {deleted} object(s), "
          f"{human_bytes(freed)}; quota is released at once, disk after the library's history "
          f"expires and the server's GC runs")
    return EXIT_WARNINGS if needed_now else 0


# -- Payload restore (see 75_payload.py) -------------------------------------------

# -- restore -------------------------------------------------------------------


def extended_path(path: Path) -> Path:
    """``path`` in Windows' extended-length form, so 260 characters is not a limit.

    Python reaches past MAX_PATH only when the machine opted in
    (``LongPathsEnabled``); the extended-length prefix works everywhere and costs
    nothing elsewhere.  A relative or already-prefixed path is returned unchanged.
    """
    if os.name != "nt":
        return path
    text = str(path)
    bs = chr(92)
    prefix = bs * 2 + "?" + bs
    if text.startswith(prefix) or not os.path.isabs(text):
        return path
    if text.startswith(bs * 2):
        return Path(prefix + "UNC" + bs + text[2:])
    return Path(prefix + text)


def walk_long(root: "Path | str", onerror: "Callable[[OSError], Any] | None" = None) -> Any:
    """``os.walk(root)``, but a directory past 260 characters is entered on every Windows.

    Without ``LongPathsEnabled`` a plain walk treats such a directory as unreadable and
    skips it with no error the caller sees, so a backup left out everything under it
    (AA24).  The walk runs on the extended-length form and the prefix is taken off what
    it yields, so callers keep plain ``dirpath`` values (and still wrap a path in
    ``extended_path`` before a stat, as they did).  Elsewhere it is ``os.walk``.
    """
    if os.name != "nt":
        yield from os.walk(root, onerror=onerror)
        return
    bs = chr(92)
    prefix = bs * 2 + "?" + bs
    long_root = extended_path(Path(os.path.abspath(str(root))))
    for dirpath, dirnames, filenames in os.walk(long_root, onerror=onerror):
        if dirpath.startswith(prefix + "UNC" + bs):
            dirpath = bs + dirpath[len(prefix) + 3:]
        elif dirpath.startswith(prefix):
            dirpath = dirpath[len(prefix):]
        yield dirpath, dirnames, filenames


def _download_aside(client: Any, rid: str, source_path: str, part: Path, size: int) -> bool:
    """Read a copy a retention run set aside (``<sha>.gc-<run>``).  Read only; the caller checks the bytes."""
    folder, _, sha = source_path.rpartition("/")
    for entry in client.list_dir(rid, folder):
        name = str(entry.get("name", ""))
        match = _ASIDE_NAME.match(name)
        if match and match.group(1) == sha:
            if client.download_file_to(rid, f"{folder}/{name}", part, max_bytes=size):
                return True
    return False


def take_back_aside(client: Any, rid: str, base: str, wanted: dict[str, int]) -> set[str]:
    """Rename back the objects of *wanted* (``{sha: size}``) a retention run set aside; those now stored.

    For a push that names them and has nothing under their name: a snapshot not yet pushed when the
    run looked, whose source may since have changed.  Safe beside a retention run, which only ever
    deletes aside names."""
    for sha, size in wanted.items():
        folder = f"{base}/{object_dir(sha)}"
        for entry in client.list_dir(rid, folder):
            match = _ASIDE_NAME.match(str(entry.get("name", "")))
            if match and match.group(1) == sha and entry.get("size") == size:
                if client.rename_entry(rid, f"{folder}/{entry['name']}", sha):
                    break
    held = _remote_objects(client, rid, base, set(wanted))
    return {sha for sha, size in wanted.items() if held.get(sha) == size}


#: Seconds before each attempt after a failed transfer: a dropped link is back within these.
_DOWNLOAD_WAITS = (0.0, 2.0, 10.0, 30.0)


def _download_verified(
    client: Any, rid: str, source_path: str, dest: Path, item: dict[str, Any], scratch: Path
) -> str | None:
    """Fetch one object to ``dest`` via a temporary file; ``None`` on success, else why not.

    The temporary file is under ``.git`` (``scratch``), never beside ``dest``: a
    ``<name>.part`` next to the payload file collided with a real file of that
    name that git had just restored, which was overwritten and then renamed
    away -- and the restore went on to certify the tree.
    """
    part = scratch / f"{item['sha256']}.{os.getpid()}.part"
    last = ""
    verified = False
    failed_transfer = False
    for wait_seconds in _DOWNLOAD_WAITS:
        if failed_transfer:
            time.sleep(wait_seconds)
        failed_transfer = False
        try:
            if not (client.download_file_to(rid, source_path, part, max_bytes=item["size"])
                    or _download_aside(client, rid, source_path, part, item["size"])):
                part.unlink(missing_ok=True)
                return "object not found on the server"
            if part.stat().st_size != item["size"]:
                last = f"size {part.stat().st_size}, manifest says {item['size']}"
                continue
            if _sha256_file(part) != item["sha256"]:
                last = "SHA-256 does not match the manifest"
                continue
            verified = True
            break
        except SnapshotError as exc:
            last = str(exc)
        except Exception as exc:  # transient network or API error: wait, try again
            if getattr(exc, "errno", None) == errno.ENOSPC:
                part.unlink(missing_ok=True)
                raise SnapshotError(f"the disk is full while downloading into {scratch.parent.parent}") from None
            last = f"{type(exc).__name__}: {exc}"
            # A dropped or busy link; a refused token or a missing right answers the same for ever.
            failed_transfer = isinstance(exc, OSError) or re.search(r"HTTP (429|5\d\d)\b", last) is not None
    if verified:
        # Placing the file is not the transfer: a name this volume refuses or a read-only folder fails
        # the same way every time, and trying again re-downloads the whole object (fable-S3-6).
        try:
            os.replace(part, dest)
            return None
        except OSError as exc:
            last = f"could not place the downloaded file: {type(exc).__name__}: {exc}"
    part.unlink(missing_ok=True)
    return last


#: Set in a restored repository once its git part is verified and its payload is still to come;
#: the value is the commit.  The same command then continues instead of refusing a non-empty folder.
_PENDING_MARK = "seafilesnapshot.restorepending"


def _in_restored(into: Path, *args: str) -> "str | None":
    """The output of git in the restored folder, or ``None`` if it failed.  That folder only, never a parent."""
    if not (into / ".git").is_dir():
        return None
    proc = _run(["git", "--git-dir", str(into / ".git"), *args], text=True, encoding="utf-8", errors="replace",
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    return proc.stdout.strip() if proc.returncode == 0 else None


def pending_restore(into: Path) -> "str | None":
    """The commit an unfinished restore in *into* was restoring, or ``None``."""
    return _in_restored(into, "config", "--local", "--get", _PENDING_MARK) or None


#: What the first run could not restore, kept with the mark so that a continued run does not
#: end by claiming more than the first one would have.
_LEFT_OUT_MARK = "seafilesnapshot.restoreleftout"
#: set beside it when something is not on the disk at all (a link written as its text is)
_NOT_ON_DISK_MARK = "seafilesnapshot.restorenotondisk"


class RestoreRefused(SnapshotError):
    """An unfinished restore that must not be continued: running it again would refuse again."""


def mark_restore_pending(into: Path, rev: str, unholdable: int = 0, as_text: int = 0,
                         names_differ: bool = False) -> None:
    if not (into / PAYLOAD_MANIFEST).is_file():
        return                                      # no large files: nothing to continue
    sha = _in_restored(into, "rev-parse", "--verify", f"{rev}^{{commit}}")
    left_out = [text for count, text in (
        (unholdable, f"{unholdable} file(s) whose names this volume cannot hold"),
        (as_text, f"{as_text} symbolic link(s) written as text files"),
        (names_differ, "name(s) that were not restored as named"),
    ) if count]
    if sha and left_out:
        _in_restored(into, "config", _LEFT_OUT_MARK, "; ".join(left_out))
    if sha and (unholdable or names_differ):
        _in_restored(into, "config", _NOT_ON_DISK_MARK, "true")
    if not sha or _in_restored(into, "config", _PENDING_MARK, sha) is None:
        print("Warning: could not mark this restore as resumable; if it stops while fetching large "
              "files, delete the folder and restore again.", flush=True)
    else:
        print("fetching large files; if this stops, run the same command again to continue.", flush=True)


def clear_restore_pending(into: Path) -> None:
    if not pending_restore(into):
        return
    _in_restored(into, "config", "--unset", _LEFT_OUT_MARK)       # absent unless something was left out
    _in_restored(into, "config", "--unset", _NOT_ON_DISK_MARK)
    if _in_restored(into, "config", "--unset", _PENDING_MARK) is None:
        print(f"Warning: could not clear {_PENDING_MARK} in {into}; running this restore again "
              "would check the large files once more.", flush=True)


def continue_restore(remote: str, into: Path, branch: str, ref: "str | None", branch_explicit: bool,
                     allow_low_disk: bool, verify: bool = False) -> bool:
    """Download what an unfinished restore in *into* still lacks; True when the whole is not restored.

    Deletes and overwrites nothing.
    """
    sha = pending_restore(into) or ""

    def refuse(why: str) -> RestoreRefused:
        return RestoreRefused(f"{into} holds an unfinished restore of {sha[:12]}, but {why}. "
                              "Restore into an empty folder instead.")

    origin = _in_restored(into, "config", "--local", "--get", "remote.origin.url")
    if origin != remote:
        raise refuse(f"it was made from {origin!r}, not from {remote!r}")
    wanted = ref or (branch if branch_explicit else None)
    if wanted and _in_restored(into, "rev-parse", "--verify", f"{wanted}^{{commit}}") != sha:
        raise refuse(f"'{wanted}' is not that commit there")
    if _in_restored(into, "rev-parse", "--verify", "HEAD") != sha:
        raise refuse("another commit has been checked out there since")
    committed = _in_restored(into, "rev-parse", "--verify", f"{sha}:{PAYLOAD_MANIFEST}")
    on_disk = _in_restored(into, "hash-object", "--no-filters", "--", str(into / PAYLOAD_MANIFEST))
    if committed is None or committed != on_disk:
        raise refuse(f"its {PAYLOAD_MANIFEST} is missing or has been changed")
    left_out = _in_restored(into, "config", "--local", "--get", _LEFT_OUT_MARK)
    print(f"continuing the unfinished restore of {sha[:12]} in {into}: only the large files are "
          "fetched.", flush=True)
    if not wanted:
        print("Note: this is the snapshot the first run was restoring, which may not be the newest; for "
              "the newest, restore into an empty folder.", flush=True)
    leftovers = sorted(p.name for p in (into / ".git").glob("grs-restore*") if p.is_dir())
    if leftovers:
        print(f"Note: an earlier run left partial downloads in {into / '.git'} ({', '.join(leftovers[:5])}); "
              "delete them to get the space back, once no other restore is using this folder.", flush=True)
    if verify:
        proc = _run(["git", "-C", str(into), "fsck", "--no-progress", "--no-dangling"], text=True,
                    encoding="utf-8", errors="replace", stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if proc.returncode != 0:
            raise SnapshotError(f"git fsck failed in {into} (rc={proc.returncode})\n{proc.stdout.strip()}")
        print("git fsck: object store intact")
    skipped = restore_payload(remote, into, allow_low_disk=allow_low_disk, rev=sha)
    if skipped or _in_restored(into, "config", "--local", "--get", _NOT_ON_DISK_MARK):          # read before the marks are cleared below
        RUN_FACTS["left_out"] = True
    # The other files were verified by the first run.  What differs from the snapshot now (edited,
    # deleted, or never written) is named, not changed.
    diff = _in_restored(into, "--work-tree", str(into), "-c", "core.quotePath=false",
                        "diff", "--name-status", "--no-renames", sha)
    changed = (diff or "").splitlines()
    if diff is None:
        print("\nWarning: could not compare the other files with the snapshot (git diff failed), so "
              "whether they are all there is not known.", flush=True)
    if changed:
        print(f"\nWarning: {len(changed)} file(s) differ from the snapshot (changed or removed since the "
              "first run, or never written by it); they are left as they are:\n  "
              + "\n  ".join(changed[:10]) + (f"\n  ... and {len(changed) - 10} more" if len(changed) > 10 else ""),
              flush=True)
    clear_restore_pending(into)
    if left_out:
        print(f"\nWarning: the first run could not restore everything: {left_out}.", flush=True)
    whole = not (left_out or changed or diff is None or skipped)
    print(f"restore of {sha[:12]} into {into} is complete" if whole else
          f"restore of {sha[:12]} into {into} is not complete: see the warnings above")
    return bool(left_out or skipped)


def _committed_bytes(repo: Path, rev: str, path: str) -> "bytes | None":
    """The bytes of *path* in *rev*; ``None`` when the snapshot has no such file, an error when git cannot say."""
    listed = _run(["git", "-C", str(repo), "ls-tree", "-z", rev, "--", path], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    shown = _run(["git", "-C", str(repo), "show", f"{rev}:{path}"], stdout=subprocess.PIPE, stderr=subprocess.PIPE) if listed.returncode == 0 and listed.stdout else listed
    if shown.returncode != 0:
        raise SnapshotError(f"could not read {path} of '{rev}' in {repo} (rc={shown.returncode})\n{shown.stderr.decode('utf-8', errors='replace').strip()}")
    return bytes(shown.stdout) if listed.stdout else None


def restore_payload(
    remote: str, into: Path, *, allow_low_disk: bool = False, sample: int | None = None, rev: "str | None" = None
) -> int:
    """Download and verify the payload a restored snapshot's manifest names.

    A security problem in the manifest refuses it whole.  A name this volume cannot
    hold is left out with a ``Warning:``, as a git-stored one is.  An entry that would
    overwrite something already there, or fails to download or verify, is reported --
    the rest is restored -- and the run then fails.  A file already in place that verifies is kept, so
    a rerun into the same directory picks up where it stopped.  With *sample* only
    that many files, chosen at random, are fetched (the restore drill).

    Returns how many files were left out for their names.
    """
    if rev is not None:          # from the commit: a manifest the folder does not show is not a snapshot without large files
        raw = _committed_bytes(into, rev, PAYLOAD_MANIFEST)
    else:
        raw = (into / PAYLOAD_MANIFEST).read_bytes() if (into / PAYLOAD_MANIFEST).is_file() else None
    if raw is None:
        return 0
    try:
        manifest = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise SnapshotError(f"the snapshot's payload manifest is unreadable: {exc}") from None
    files = validate_manifest(manifest, into)
    total_files = len(files)
    if sample is not None and sample < total_files:
        files = random.sample(files, sample)
    problem = restore_space_problem(files, into, allow_low_disk=allow_low_disk)
    if problem is not None:
        raise SnapshotError(problem)
    library, base, server_url = payload_location(remote)
    client = _api(lambda: _open_client(server_url), "opening the Seafile client")
    rid = _api(lambda: client.get_repo_id(library), f"finding library {library!r}")
    of = f" of {total_files}" if len(files) < total_files else ""
    print(f"restoring {len(files)}{of} payload file(s) from {base}/objects ...", flush=True)
    scratch = extended_path(into / ".git" / f"grs-restore-{os.getpid()}")     # one per run
    scratch.mkdir(parents=True, exist_ok=True)
    try:
        return _restore_payload_files(client, rid, base, files, into, scratch)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _claim(owners: dict[tuple[int, int], str], dest: Path, rel: str) -> str | None:
    """Record that *rel* owns the file at *dest*; the path that already owned it, if another did."""
    try:
        info = os.stat(extended_path(dest))
    except OSError:
        return None
    if not info.st_ino:
        return None      # a volume with no file index: nothing to tell two names apart by
    key = (info.st_dev, info.st_ino)
    first = owners.setdefault(key, rel)
    return None if first == rel else first


def _spelled_differently(listings: "dict[Path, set[str]]", dest: Path, rel: str) -> str | None:
    """The name a file already in place goes by, when it is not the manifest's spelling.

    The files git checked out are not in ``owners``, so on a folding volume a manifest name that differs
    from one of them only by case found "its" file already there with the right bytes and was reported
    verified while only the other spelling sat on disk (review c305b0a gemini-S3-5 a).  The directory's own
    listing says which spelling the disk holds; a rerun into the same directory sees the manifest's own.
    """
    names = listings.get(dest.parent)
    if names is None:
        try:
            names = {unicodedata.normalize("NFC", name) for name in os.listdir(dest.parent)}
        except OSError:
            names = set()
        listings[dest.parent] = names
    wanted = unicodedata.normalize("NFC", dest.name)
    if not names or wanted in names:
        return None
    folded = wanted.casefold()
    return next((name for name in sorted(names) if name.casefold() == folded), "another file")


def _restore_payload_files(
    client: Any, rid: str, base: str, files: list[dict[str, Any]], into: Path, scratch: Path
) -> int:
    problems: list[str] = []
    unholdable: list[str] = []
    done = 0
    #: (device, file index) -> the manifest path that owns that file on disk: two entries that
    #: a folding volume maps to one file must not both count as restored (review dfd2269,
    #: gemini-4-hydrogen-2-G1.1: identical bytes made the second one "verified" in silence).
    owners: dict[tuple[int, int], str] = {}
    listings: dict[Path, set[str]] = {}
    # What the volume under *into* refuses, on every platform: a FAT volume mounted on Linux drops a trailing
    # dot (the file then sat under another name and was reported verified) or refuses a colon after the whole
    # object was downloaded (review c305b0a gemini-S3-5 b).  Windows keeps its fixed rules.
    name_problem = destination_name_problem(into)
    total_bytes = sum(item["size"] for item in files)
    fetched = 0
    started = last_pulse = time.monotonic()
    for index, item in enumerate(files, 1):
        rel, sha = item["path"], item["sha256"]
        why = name_problem(rel) if name_problem is not None else None
        if why:
            unholdable.append(f"{rel}: the name {why}")
            continue
        dest = extended_path(into / rel)
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            problems.append(f"{rel}: skipped, cannot create its directory ({exc})")
            continue
        if dest.exists() or dest.is_symlink():
            if dest.is_file() and not dest.is_symlink() and _sha256_file(dest) == sha:
                other = _claim(owners, dest, rel) or _spelled_differently(listings, dest, rel)
                if other is not None:
                    problems.append(f"{rel}: skipped, this filesystem treats the name as the same "
                                    f"file as {other}, which was restored first")
                    continue
                done += 1
                continue
            problems.append(f"{rel}: skipped, something else is already there (a name that "
                            "this filesystem treats as the same as another file's)")
            continue
        print(f"downloading [{index}/{len(files)}] {rel} ({human_bytes(item['size'])})", flush=True)
        why = _download_verified(client, rid, f"{base}/{object_dir(sha)}/{sha}", dest, item, scratch)
        if why is not None:
            problems.append(f"{rel}: {why}")
            continue
        try:
            if item.get("mode") == "100755" and os.name != "nt":
                dest.chmod(dest.stat().st_mode | 0o111)
            os.utime(dest, ns=(item["mtime_ns"], item["mtime_ns"]))
        except (OSError, OverflowError, ValueError):
            pass  # content verified; timestamps and mode are best effort
        _claim(owners, dest, rel)
        done += 1
        fetched += item["size"]
        now = time.monotonic()
        if now - last_pulse >= _PULSE_SECONDS:
            last_pulse = now
            print(_progress_line(fetched, total_bytes, now - started, "downloaded"), flush=True)
    if unholdable:
        print(f"\nWarning: {len(unholdable)} payload file(s) have names this volume cannot hold and were not "
              "restored:\n  " + "\n  ".join(unholdable[:20])
              + (f"\n  ... and {len(unholdable) - 20} more" if len(unholdable) > 20 else "")
              + "\nRestore onto a Linux or macOS file system to get them.", flush=True)
    if problems:
        shown = "\n  ".join(problems[:20])
        more = f"\n  ... and {len(problems) - 20} more" if len(problems) > 20 else ""
        raise SnapshotError(
            f"{len(problems)} of {len(files)} payload file(s) were not restored "
            f"({done} were, and verified):\n  {shown}{more}"
        )
    print(f"payload verified: {done} file(s), SHA-256 matches the manifest")
    return len(unholdable)


def portable_name_warning(paths: list[str]) -> str | None:
    """A warning for payload paths a Windows restore would skip, or ``None``."""
    found = [(p, windows_name_problem(p)) for p in paths]
    bad = [(p, why) for p, why in found if why]
    if not bad:
        return None
    shown = "\n".join(f"  {p}: {why}" for p, why in bad[:10])
    more = f"\n  ... and {len(bad) - 10} more" if len(bad) > 10 else ""
    return (
        f"\nWarning: {len(bad)} payload path(s) cannot be restored on Windows under that "
        f"name (a restore there skips and reports them; elsewhere they restore):\n{shown}{more}"
    )


# -- Payload command line (see 75_payload.py) --------------------------------------

# -- command line ----------------------------------------------------------------


PAYLOAD_EPILOG = (
    "\npayload mode (large files): on by default ('auto') when the vault has a\n"
    "seafile:// remote. Files of 64 MiB or more, and 4 MiB or more that do not\n"
    "compress, go to Seafile by hash instead of through git; a tree with no such\n"
    "file is snapshotted exactly as without it. --no-payload turns it off, and a\n"
    "complete real run remembers the setting. --restore, --payload-verify,\n"
    "--payload-gc and --payload-view act on a remote's payload; see PAYLOAD.md.\n"
)


PAYLOAD_DEFAULT_NOTICE = (
    "payload: on by default (auto: files of 64 MiB or more, or 4 MiB or more that do not "
    "compress, bypass git); --no-payload turns it off and is remembered"
)


def add_payload_groups(parser: argparse.ArgumentParser) -> None:
    """Every payload option, in two help groups: taking a snapshot, and tools."""
    mode_group = parser.add_argument_group(
        "payload mode: large files stored by hash instead of through git",
        "On by default (auto) when there is a seafile:// remote and the run pushes; "
        "--no-payload turns it off. A complete real run remembers the setting in the "
        "vault. See PAYLOAD.md.",
    )
    add_payload_arguments(mode_group)
    add_payload_jobs_argument(mode_group)
    add_payload_report_argument(mode_group)
    tools_group = parser.add_argument_group(
        "payload tools: act on a remote's payload (no snapshot is taken)",
        "Each needs --remote. Reports and verification change nothing; "
        "--payload-delete and --payload-view write only what they say.",
    )
    add_payload_gc_arguments(tools_group)
    add_payload_view_arguments(tools_group)


def add_payload_arguments(parser: Any) -> None:
    parser.add_argument(
        "--payload-min-size",
        metavar="SIZE|auto",
        nargs="?",
        const="auto",
        default=None,
        help="payload mode: files bypass git; they are hashed (SHA-256) and uploaded to "
        "Seafile by hash under <path>/payload/objects, and the snapshot records a manifest "
        "instead. With no value, or 'auto': files of 64 MiB or more, plus files of 4 MiB or "
        "more that do not compress. With SIZE (e.g. 64M, 1G): files of at least SIZE. "
        "Needs a seafile:// remote; a restore downloads and verifies them. Default: what "
        "the vault remembered, else auto; 0 (or --no-payload) turns it off",
    )
    parser.add_argument(
        "--no-payload",
        action="store_true",
        help="payload mode: off for this run, and remembered (the same as "
        "--payload-min-size 0, without its argument parsing); a vault whose last "
        "snapshot used payload mode keeps its large files out of git until it is "
        "turned back on, so this stages them into git instead",
    )
    parser.add_argument(
        "--payload-auto-ratio",
        type=parse_ratio_argument,
        default=None,
        metavar="R|measure",
        help="payload mode, auto rule: a file of 4-64 MiB goes to payload when a sample of it "
        "keeps at least R of its size under a fast deflate (default 0.9, i.e. only data that "
        "barely compresses). Lower it (e.g. 0.5) to send moderately compressible data to "
        "payload instead of deflating it through git: that is faster when deflate is slow "
        "next to the link, and gives up git's delta compression between snapshots. "
        "0 < R <= 1; remembered by a complete real run like --payload-min-size. A new vault "
        "with a gigabyte or more of such data measures this machine and its link once and "
        "remembers the result; 'measure' does that again on demand",
    )


def add_payload_jobs_argument(parser: Any) -> None:
    parser.add_argument(
        "--payload-rehash",
        action="store_true",
        help="payload mode: ignore the hash cache for this run and hash every payload file "
        "again (default: use the cache), e.g. for a tree whose timestamps were restored by a "
        "copy tool, or as a periodic audit",
    )
    parser.add_argument(
        "--payload-skip-changing",
        action="store_true",
        help="payload mode: a payload file that changes while it is being read or uploaded (a "
        "database, a mailbox, a VM disk) is left out of this snapshot, named in a warning, "
        "instead of failing the run and snapshotting nothing; its last stored version stays in the "
        "newest earlier snapshot that has it, until --payload-keep ages that snapshot out "
        "(default: such a file is an error)",
    )
    parser.add_argument(
        "--payload-jobs",
        type=int,
        default=None,
        metavar="N",
        help="payload mode: upload exactly N files at once (default: found by measuring -- "
        "starts at 3 and climbs while the aggregate rate grows, up to 16, and backs off if "
        "the server answers 429/502/503; on one server 1 upload ran ~27 MiB/s and 12 at once "
        "~65 MiB/s)",
    )


def add_payload_report_argument(parser: Any) -> None:
    parser.add_argument(
        "--payload-report-days",
        type=float,
        default=None,
        metavar="N",
        help="payload mode: after a run that pushes, print the report-only --payload-gc "
        "summary (what is stored, in use and reclaimable) when none was printed in the last "
        "N days (default 7; 0 never). It changes nothing on the server; --payload-gc "
        "--payload-delete is still the only thing that deletes",
    )


def payload_conflicts(args: argparse.Namespace) -> list[str]:
    problems: list[str] = []
    if args.payload_report_days is not None:
        if args.no_payload or (
            args.payload_min_size is not None and not _explicit_size(args.payload_min_size)
        ):
            problems.append("--payload-report-days only applies when payload mode is on")
        if args.dry_run:
            problems.append("--payload-report-days does not apply to --dry-run (nothing is pushed)")
        if not (0 <= args.payload_report_days < float("inf")):
            problems.append("--payload-report-days must be 0 or more (a finite number of days)")
        if args.restore or args.maintain or args.payload_gc or args.no_push:
            problems.append("--payload-report-days only applies to a snapshot run that pushes")
    if args.no_payload and args.payload_min_size is not None:
        problems.append("--no-payload and --payload-min-size contradict each other")
    # Only a flag typed on this command line is checked here: a default or a
    # remembered setting must never turn a run that worked into an error.
    if args.payload_min_size is not None and args.no_push:
        problems.append(
            "--payload-min-size cannot be combined with --no-push: payload files exist "
            "only on the server, so a snapshot that is not pushed would reference files "
            "that were never uploaded"
        )
    if args.payload_auto_ratio is not None:
        if isinstance(args.payload_auto_ratio, float) and not 0 < args.payload_auto_ratio <= 1:
            problems.append("--payload-auto-ratio must be above 0 and at most 1")
        if args.no_payload or (
            args.payload_min_size is not None and args.payload_min_size.strip().lower() != "auto"
        ):
            problems.append("--payload-auto-ratio only applies to the auto rule "
                            "(--payload-min-size auto)")
        if args.restore or args.maintain or args.payload_gc:
            problems.append("--payload-auto-ratio only applies to a snapshot run")
    if args.payload_jobs is not None:
        if args.payload_jobs < 1:
            problems.append("--payload-jobs must be at least 1")
        if args.no_payload or (
            args.payload_min_size is not None and not _explicit_size(args.payload_min_size)
        ):
            problems.append("--payload-jobs only applies when payload mode is on")
    if args.restore or args.maintain:
        for flag, given in (("--payload-min-size", args.payload_min_size is not None),
                            ("--no-payload", args.no_payload)):
            if given:
                problems.append(f"{flag} does not apply to --restore or --maintain")
    if args.payload_rehash and (args.restore or args.maintain or args.payload_gc):
        problems.append("--payload-rehash only applies to a snapshot run")
    if args.payload_skip_changing and (args.restore or args.maintain or args.payload_gc):
        problems.append("--payload-skip-changing only applies to a snapshot run")
    return problems


def _explicit_size(value: str) -> bool:
    """True unless the value is a size of zero, which means "off"."""
    text = value.strip().lower()
    if text == "auto":
        return True
    try:
        return parse_size(value) > 0
    except SnapshotError:
        return True  # a malformed size is reported by plan_payload with its own message


def payload_by_default_possible(remote: str | None, no_push: bool) -> bool:
    """Whether payload mode may come on by default: the run pushes to a seafile:// remote."""
    if not remote or no_push:
        return False
    # parse_seafile_url is lenient (it reads a plain path as library/path), so the
    # scheme is checked first: a local path or an ssh URL is never a Seafile remote.
    if not remote.lower().startswith("seafile://"):
        return False
    try:
        payload_location(remote)
    except SnapshotError:
        return False
    return True


def resolve_payload_value(
    value: str | None, vault: Path, *, remote: str | None = None, no_push: bool = False,
    no_payload: bool = False,
) -> tuple[str | None, bool]:
    """``(value, from_default)``: the flag as given, else what this vault remembered
    from its last real run, else ``auto`` when the run pushes to a seafile:// remote.

    So a scheduled bare ``seafile_snapshot.py`` keeps using payload mode (or keeps
    deliberately not using it, if ``0`` was remembered) the way the remote and the
    excludes are kept.  The default quietly stays off where payload mode cannot work
    (no remote, a remote that is not seafile://, ``--no-push``): a default must not
    make a run fail that worked before.
    """
    if no_payload:
        return "0", False
    if value is not None:
        return value, False
    possible = payload_by_default_possible(remote, no_push)
    if (vault / ".git").exists():
        remembered = _config(vault, "snapshot.payload")
        # A remembered value is not a request for *this* run: a vault that
        # remembered payload mode still takes a local --no-push snapshot, or one
        # without a seafile:// remote, without an error (explicit flags are
        # checked in payload_conflicts and plan_payload).
        if remembered and possible:
            return remembered, False
        if remembered:
            return None, False
    if possible:
        return "auto", True
    return None, False


def remember_payload_value(vault: Path, value: str | None, *, dry_run: bool) -> None:
    """Write the setting after a *complete* real run, never from a preview."""
    if value is None or dry_run:
        return
    write_vault_setting(vault, "snapshot.payload", value)


def parse_ratio_argument(text: str) -> float | str:
    """``--payload-auto-ratio``: a ratio above 0 and at most 1, or ``measure``."""
    if text.strip().lower() == "measure":
        return "measure"
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"not a ratio: {text!r} (a number above 0 and at most 1, or 'measure')"
        ) from None
    return value


def resolve_payload_ratio(value: float | str | None, vault: Path) -> float:
    """The auto rule's compressibility cut-off: the flag, else what this vault
    remembered, else the default.  A remembered value that is not a usable ratio
    (a hand edit) is the default, not an error: a default is not a request.
    ``measure`` asks for a new measurement, so what the vault remembered is only
    where this run starts from."""
    if isinstance(value, float):
        return value
    if (vault / ".git").exists():
        try:
            remembered = float(_config(vault, "snapshot.payloadratio"))
        except ValueError:
            return _AUTO_INCOMPRESSIBLE
        if 0 < remembered <= 1:
            return remembered
    return _AUTO_INCOMPRESSIBLE


def vault_remembers_ratio(vault: Path) -> bool:
    """Whether the vault's own config holds a usable auto cut-off.

    The fresh-vault ratio guard fires only when it does not: a remembered
    value is a deliberate choice, and a default is not a request.
    """
    if not (vault / ".git").exists():
        return False
    try:
        remembered = float(_config(vault, "snapshot.payloadratio"))
    except ValueError:
        return False
    return 0 < remembered <= 1


def remember_payload_ratio(vault: Path, value: float | str | None, *, dry_run: bool) -> None:
    """Write a ratio that was typed, after a *complete* real run; never a default."""
    if not isinstance(value, float) or dry_run:
        return
    for key, text in (("snapshot.payloadratio", repr(value)),
                      ("snapshot.payloadratiosource", "typed")):
        write_vault_setting(vault, key, text)


def plan_payload(
    value: str | None, remote: str | None, source: Path, excludes: list[str],
    ratio: float = _AUTO_INCOMPRESSIBLE, ratio_typed: bool = False,
    survey: dict[str, Any] | None = None, sampled: dict[str, float] | None = None,
    size_typed: bool = True,
) -> tuple[int | None, dict[str, Candidate], str]:
    """``(min_size, candidates, rule)``; ``(None, {}, "size")`` when payload mode is off."""
    auto = value is not None and value.strip().lower() == "auto"
    if ratio_typed and not auto and value is not None and value.strip() != "0":
        # The vault remembers a size rule and this run typed only the ratio: the
        # flag would do nothing, and a flag that does nothing should say so.
        raise SnapshotError(
            "--payload-auto-ratio tunes the auto rule, but this vault uses "
            f"--payload-min-size {value}. Pass --payload-min-size auto to switch deliberately"
        )
    # Only a size typed on this command line can have swallowed the SOURCE; ``--no-payload`` (``0``) and a
    # remembered value are not a request, and a folder called ``0`` must not break them (gemini-S3-2).
    if size_typed and value is not None and not auto and value.strip().isdigit() and Path(value).is_dir():
        raise SnapshotError(
            f"--payload-min-size took {value!r} as its size, but that is also a directory: "
            "put SOURCE before the flag, or write --payload-min-size=auto"
        )
    min_size = _AUTO_UPPER if auto else (parse_size(value) if value is not None else None)
    rule = "auto" if auto else "size"
    if not min_size:
        return min_size, {}, rule
    if not remote:
        raise SnapshotError(
            "payload mode needs a remote to upload to: pass --remote "
            "seafile://<library>/<path> (or run from a source with a seafile:// remote)"
        )
    return min_size, find_payload_files(source, excludes, min_size, auto, ratio, survey, sampled), rule


def refuse_flagless_payload_vault(
    git_dir: Path, source: Path, branch: str, min_size: int | None
) -> None:
    """Refuse a run without the flag when the local branch's last snapshot used
    payload mode -- before anything outward happens (a ``--code-remote`` push)."""
    if min_size is not None:
        return
    tip = current_tip(git_dir, source, branch)
    previous = load_manifest(git_dir, source, tip)
    if previous is not None:
        raise SnapshotError(
            "this vault's last snapshot used payload mode, so its large files are not in "
            "git; running without --payload-min-size would stage them into git instead. "
            "Repeat the flag (--payload-min-size "
            f"{'auto' if previous.get('rule') == 'auto' else previous.get('min_size', 'SIZE')}), "
            "or pass --no-payload (--payload-min-size 0) to leave payload mode deliberately. A --no-push snapshot cannot use payload mode, since its files exist only on the server: for a local-only snapshot use --no-payload (the large files then go into git history, and a later push publishes them; the vault keeps its payload setting), or drop --no-push"
        )


#: Lines printed again as the last thing a successful run says, so a scheduler's
#: log ends with them (the NOTICE above scrolls past; the end of a log is read).
#: ``main`` clears it at the start of every run.
END_OF_RUN_NOTES: list[str] = []


def conversion_warning(candidates: dict[str, Candidate], dry_run: bool) -> str:
    """Said *before* any hashing or upload, when the default moves an existing vault's
    large files out of git: a scheduled run cannot be asked, but it can be read."""
    total = sum(item[0] for item in candidates.values())
    verb = "would move" if dry_run else "is moving"
    return (
        f"Notice: payload mode is on by default and this vault has earlier snapshots that "
        f"did not use it. This run {verb} {len(candidates)} file(s) "
        f"({human_bytes(total)}) out of git and uploads them as payload objects (one full "
        f"pass).\n"
        f"  - Copies already in the vault's history stay there, so the server holds them "
        f"twice; the vault does not shrink.\n"
        f"  - Snapshots taken before this one restore as before; this one and later ones "
        f"need the payload (0.8.8 cannot restore them completely).\n"
        f"  - To keep this vault as it was: stop now and run with --no-payload (remembered)."
    )


_CLOCK_NOTE_KEY = "snapshot.clocknote"


def _clock_offset_once_noted(git_dir: Path, source: Path) -> tuple[int, bool]:
    """``(offset, unprobed)``, saying "could not be measured" once per vault, not every run."""
    messages: list[str] = []
    offset, unprobed = fs_clock_probe(source, note=messages.append)
    if messages and not _read_config_key(git_dir, _CLOCK_NOTE_KEY):
        print(messages[0], flush=True)
        _run(
            ["git", "--git-dir", str(git_dir), "config", _CLOCK_NOTE_KEY, "1"],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    return offset, unprobed


def payload_store_line(remote: str) -> str:
    """One line on what the payload store holds, or ``""`` if it cannot be listed.

    Informational: a run is never failed for it.  Snapshots never delete an object,
    so the number only grows until ``--payload-gc`` / ``--payload-keep`` is used.
    """
    try:
        library, base, server_url = payload_location(remote)
        client = _open_client(server_url)
        rid = client.get_repo_id(library)
        count = total = 0
        for entry in client.list_dir(rid, f"{base}/objects"):
            name = entry.get("name")
            if entry.get("type") != "dir" or not isinstance(name, str):
                continue
            for obj in client.list_dir(rid, f"{base}/objects/{name}"):
                oname, size = obj.get("name"), obj.get("size")
                if (obj.get("type") != "dir" and isinstance(oname, str)
                        and len(oname) == 64 and isinstance(size, int)):
                    count += 1
                    total += size
        checked = verification_note(client, rid, base)
    except Exception:  # informational only
        return ""
    return (f"payload store: {count} object(s), {human_bytes(total)} on the server "
            "(snapshots never delete one; --payload-gc reports what no snapshot uses); "
            + checked)


def publish_payload(
    remote: str,
    source: Path,
    manifest: dict[str, Any],
    *,
    dry_run: bool,
    jobs: int | None = None,
    skip_changing: bool = False,
) -> tuple[int, int]:
    """Make the server hold every object the manifest names.

    Uploads the objects (deduplicated by hash) that are missing or the wrong
    size, then lists **every** object the manifest names and requires each at its
    size.  Returns ``(objects_to_upload, bytes_to_upload)``.

    With *skip_changing* a file that changes while it is read is dropped from the
    manifest (and named in a warning) instead of failing the run: one database
    that is always being written otherwise stops every snapshot of everything
    else.  It is opt-in; the default stays an error, because a snapshot that
    quietly lacks a file is the failure a backup cannot afford.

    ``dry_run`` reads the server and changes nothing.
    """
    library, base, server_url = payload_location(remote)
    client = _api(lambda: _open_client(server_url), "opening the Seafile client")
    rid = _api(lambda: client.get_repo_id(library), f"finding library {library!r}")

    by_sha: dict[str, dict[str, Any]] = {}
    for item in sorted(manifest["files"], key=lambda e: e["path"]):
        by_sha.setdefault(item["sha256"], item)
    held = _remote_objects(client, rid, base, set(by_sha))
    todo = {sha: item for sha, item in by_sha.items() if held.get(sha) != item["size"]}
    todo_bytes = sum(item["size"] for item in todo.values())
    if todo:
        payload_preflight(client, rid, todo_bytes)
    if dry_run:
        return len(todo), todo_bytes
    left_out = _upload_all(client, rid, server_url, base, source, todo, jobs, skip_changing) if todo else []
    if left_out:
        left_out, by_sha = drop_changed_files(
            client, rid, server_url, base, source, todo, jobs, manifest, left_out
        )
        manifest["snapshot"] = manifest_snapshot_id(manifest["files"])
        todo = {sha: item for sha, item in todo.items() if sha in by_sha}
        todo_bytes = sum(item["size"] for item in todo.values())
        shown = ", ".join(left_out[:5]) + (" ..." if len(left_out) > 5 else "")
        print(
            f"\nWarning: {len(left_out)} payload file(s) changed while they were being read and "
            f"are NOT in this snapshot (--payload-skip-changing): {shown}.  Their last stored "
            "version is in the newest earlier snapshot that has them, and --payload-keep can age "
            "that snapshot out while they keep being skipped; stop whatever writes them, or "
            "--exclude them, to snapshot them again.",
            flush=True,
        )
    after = _remote_objects(client, rid, base, set(by_sha))
    wrong = [sha for sha, item in by_sha.items() if after.get(sha) != item["size"]]
    if wrong:
        raise SnapshotError(
            f"payload objects are missing or the wrong size on the server: {len(wrong)}, "
            f"first: {by_sha[wrong[0]]['path']}"
        )
    return len(todo), todo_bytes


def run_payload_step(
    git_dir: Path,
    source: Path,
    base: str | None,
    remote: str | None,
    min_size: int | None,
    candidates: dict[str, Candidate],
    *,
    dry_run: bool,
    jobs: int | None = None,
    rule: str = "size",
    ratio: float = 0.9,
    ratio_remembered: bool = False,
    ratio_typed: bool = False,
    rehash: bool = False,
    from_default: bool = False,
    skip_changing: bool = False,
) -> tuple[dict[str, Any] | None, tuple[int, int]]:
    """Hash and upload the payload; ``(manifest, (objects, bytes) to upload)``.

    ``ratio`` is this run's auto cut-off; ``ratio_remembered`` says whether
    the vault chose it and ``ratio_typed`` whether this run typed one -- the
    fresh-vault guard fires only when neither is true, because a default is
    not a request.
    """
    warn_if_newer_tool(git_dir, source, base)
    previous = load_manifest(git_dir, source, base)
    if previous is not None and min_size is None:
        raise SnapshotError(
            "this vault's last snapshot used payload mode, so its large files are not "
            "in git; running without --payload-min-size would stage them into git "
            "instead. Repeat the flag (--payload-min-size "
            f"{'auto' if previous.get('rule') == 'auto' else previous.get('min_size', 'SIZE')}), "
            "or pass --no-payload (--payload-min-size 0) to leave payload mode deliberately. A --no-push snapshot cannot use payload mode, since its files exist only on the server: for a local-only snapshot use --no-payload (the large files then go into git history, and a later push publishes them; the vault keeps its payload setting), or drop --no-push"
        )
    if not min_size:
        return None, (0, 0)
    if from_default and previous is not None and previous.get("rule") != "auto":
        # Two machines on different thresholds would move files between git and
        # the payload on every alternate run: the default must not choose one.
        raise SnapshotError(
            "this remote's snapshots use payload rule --payload-min-size "
            f"{previous.get('min_size', 'SIZE')}, but this vault has no setting yet and the "
            "default is auto. Repeat the flag the remote uses, or pass --payload-min-size "
            "auto to switch deliberately"
        )
    if from_default and previous is not None and previous.get("rule") == "auto" \
            and not ratio_remembered and not ratio_typed:
        # The same guard for the auto cut-off, which 0.9.13 started recording
        # in the manifest (ROADMAP T6): a fresh vault whose default (0.9)
        # differs from the cut-off the remote's snapshots were written with
        # would move files in the 4-64 MiB band between git and the payload
        # on alternate runs.  Only a vault with NO remembered ratio and no
        # typed one is refused -- a remembered or typed value is a deliberate
        # choice, and a default is not a request.
        theirs = previous.get("ratio")
        if isinstance(theirs, (int, float)) and not isinstance(theirs, bool) \
                and 0 < theirs <= 1 and abs(ratio - float(theirs)) > 1e-9:
            raise SnapshotError(
                "this remote's snapshots were written with the auto cut-off "
                f"--payload-auto-ratio {float(theirs):g}, but this vault has no ratio of "
                "its own and the default is "
                f"{ratio:g}: the two would move files in the 4-64 MiB band between git "
                "and the payload on alternate runs. Repeat the flag the remote uses, or "
                "pass --payload-auto-ratio <yours> to differ deliberately"
            )
    if not from_default and previous is not None and _rule_differs(previous, rule, min_size, ratio):
        # The guards above see only a vault with no setting; two established vaults on
        # different settings move files between git and the payload on every
        # alternate run, silently (review 06cc623, gemini D4; triage Q6: warn).
        print(
            "Warning: the last snapshot on this remote used a different payload rule "
            f"({_rule_text(previous.get('rule'), previous.get('min_size'), previous.get('ratio'))}) "
            f"than this run ({_rule_text(rule, min_size, ratio)}); files between the two "
            "thresholds move between git and the payload. If another machine shares this "
            "remote, give both the same --payload-min-size and --payload-auto-ratio",
            file=sys.stderr, flush=True,
        )
    if not candidates and previous is None:
        # Nothing qualifies and the vault never used payload mode: no manifest,
        # so a tree that merely *could* grow payload files is not locked into
        # needing the flag.
        return None, (0, 0)
    if from_default and previous is None and base is not None:
        print(conversion_warning(candidates, dry_run), flush=True)
        if not dry_run:
            END_OF_RUN_NOTES.append(
                f"Notice: this run moved {len(candidates)} large file(s) of an existing vault "
                "out of git into payload mode (on by default). To stay as before, "
                "run once with --no-payload; it is remembered. See PAYLOAD.md D11."
            )
    # A preview writes nothing -- not even a probe file into a share.
    clock_offset, unprobed = (
        _clock_offset_once_noted(git_dir, source) if candidates and not dry_run else (0, False)
    )
    try:
        root_dev: int | None = os.stat(extended_path(source)).st_dev
    except OSError:
        root_dev = None
    entries, cache_machine = load_machine_hash_cache(git_dir)
    if cache_machine is not None and cache_machine != _machine_id():
        # The cache is documented as per-machine (PAYLOAD D6), but the file
        # lives in the vault, which two machines can share: an entry's
        # validity depends on the writing machine's clock and its probe of
        # the share clock, so another machine's entries cannot vouch for
        # anything (REVIEW.iq3_s D5).
        print(
            f"Note: the payload hash cache was written by another machine ({cache_machine}); "
            "every payload file was hashed again",
            flush=True,
        )
        entries = {}
    manifest, cache = build_manifest(
        candidates, source, {} if rehash else entries, min_size, rule=rule, ratio=ratio,
        clock_offset_ns=clock_offset,
        racy_window_ns=_UNPROBED_WINDOW_NS if unprobed else _RACY_WINDOW_NS,
        root_dev=root_dev,
        checkpoint=None if dry_run else (lambda partial: save_hash_cache(git_dir, partial)),
    )
    try:
        todo = publish_payload(
            remote or "", source, manifest, dry_run=dry_run, jobs=jobs,
            skip_changing=skip_changing,
        )
    finally:
        # Hashing is the long half of a run and it is local and repeatable: keep it
        # when an upload then fails (a live file, a dropped connection), or the next
        # run reads the whole tree again.  The cache is only trusted for a file whose
        # size, mtime, inode and ctime still match, exactly as after a clean run.
        if not dry_run:
            save_hash_cache(git_dir, cache)
    return manifest, todo


def payload_summary(
    manifest: dict[str, Any], todo: tuple[int, int], dry_run: bool,
    *, remote: str | None = None, from_default: bool = False,
) -> str:
    total = sum(item["size"] for item in manifest["files"])
    verb = "to upload" if dry_run else "uploaded"
    line = (
        f"payload: {len(manifest['files'])} file(s) ({human_bytes(total)}) bypass git; "
        f"snapshot {manifest['snapshot']}; {verb} {todo[0]} object(s) ({human_bytes(todo[1])})"
    )
    warning = portable_name_warning([item["path"] for item in manifest["files"]])
    text = line + (warning or "")
    if from_default:
        text = PAYLOAD_DEFAULT_NOTICE + "\n" + text
    if remote and todo[0] and not dry_run:
        # Nothing here ever deletes an object, so say how big the store has become.
        store = payload_store_line(remote)
        if store:
            text += "\n" + store
    return text


_REPORT_KEY = "snapshot.payloadgcreport"
_DEFAULT_REPORT_DAYS = 7.0


def maybe_report_payload_gc(
    git_dir: Path, vault: Path, remote: str, days: float | None, *, now: float | None = None
) -> bool:
    """Print the report-only ``--payload-gc`` summary when one is due; never raises.

    Reclaimable space is invisible until someone asks, and a store that only
    grows is the one thing payload mode cannot fix by itself.  Asking costs a
    listing of the object directories and a history scan, so it is rationed to
    once per *days*, and it runs after the push so a slow or failing report can
    never cost a snapshot.  It deletes nothing and writes nothing but the time
    it ran, on this machine.
    """
    period = _DEFAULT_REPORT_DAYS if days is None else days
    if period <= 0:
        return False
    stamp = _read_config_key(git_dir, _REPORT_KEY)
    current = time.time() if now is None else now
    if not stamp:
        # The first run of a vault has just done the heavy part (hashing and
        # uploading everything), and what a report would say is what that run
        # printed.  Start the clock; the first report comes a period later.
        _run(
            ["git", "--git-dir", str(git_dir), "config", _REPORT_KEY, f"{current:.0f}"],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        return False
    try:
        if stamp and current - float(stamp) < period * 86400:
            return False
    except ValueError:
        pass  # an unreadable stamp means "due"
    print("\npayload store report (report only; nothing is deleted):", flush=True)
    try:
        payload_gc(remote, vault, delete=False, grace_days=1.0, from_vault=True)
    except Exception as exc:  # a report must never cost the run that already pushed
        print(f"payload report skipped: {exc}", flush=True)
        return False
    _run(
        ["git", "--git-dir", str(git_dir), "config", _REPORT_KEY, f"{current:.0f}"],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    return True


# -- Payload views -------------------------------------------------------------
#
# A snapshot's payload is stored by hash, which is right for the store and useless
# to a person who wants to look.  A *view* is a directory of real file names built
# on the server by copying and renaming objects: no data moves (a server-side copy
# shares blocks; measured at 20-30 ms for 1,500 entries and 0 bytes on disk), and
# it is a convenience that can be deleted and rebuilt at any time -- the objects
# and the manifest stay the source of truth.
#
# Views are *not* byte-faithful restores: they carry no mode and no mtime, and the
# server's name rules apply (NFC, a double quote becomes %22, 255 bytes), so a file
# whose name cannot be held is reported and left out.  `--restore` is the faithful
# path.

_VIEW_NAME_BYTES = 255

#: A finished view <repo>-view/<name> has a small file <repo>-view/<name>.grs-view beside it, written
#: LAST and naming the vault.  It is the proof for the one delete this tool makes in a view
#: (--payload-view-replace): a folder without it is not known to be a finished view of this vault
#: (another tool's folder, a build that stopped half way) and is never deleted.
_VIEW_MARKER_SUFFIX = ".grs-view"


def _view_marker_text(repo_path: str, snapshot: Any, dir_id: str) -> bytes:
    return (json.dumps({"vault": repo_path, "snapshot": snapshot, "dir_id": dir_id,
                        "tool": "git-seafile-snapshot"}, sort_keys=True) + "\n").encode("utf-8")


def _view_marker(client: Any, rid: str, marker: str) -> "dict[str, Any] | None":
    """The marker file's content as a dict: ``None`` when there is no marker, ``{}`` when it is unreadable."""
    from git_remote_seafile.client import read_listed_text

    text = _api(lambda: read_listed_text(client, rid, marker), f"reading {marker}")
    if not text:
        return None
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _view_dir_id(client: Any, rid: str, root: str) -> "str | None":
    """The server's id of the folder *root* (a hash of everything in it), from its parent's listing."""
    parent, _sep, leaf = root.rpartition("/")
    for entry in _api(lambda: client.list_dir(rid, parent), f"listing {parent}") or []:
        if entry.get("name") == leaf and entry.get("type") == "dir":
            ident = entry.get("id")
            return ident if isinstance(ident, str) and ident else None
    return None


def add_payload_view_arguments(parser: Any) -> None:
    parser.add_argument(
        "--payload-view",
        nargs="?",
        const="snapshot",
        default=None,
        metavar="REF",
        help="build a browsable directory of real file names for a snapshot of --remote "
        "(a branch name, or one like snapshot~2; default: the 'snapshot' branch), beside "
        "the vault as <path>-view/<name>, by server-side copy of the stored objects. "
        "No data is transferred; it is a convenience view, not a restore",
    )
    parser.add_argument(
        "--payload-view-name",
        default=None,
        metavar="NAME",
        help="with --payload-view: the directory name under <path>-view (default: the "
        "snapshot id, which is stable for identical content)",
    )
    parser.add_argument(
        "--payload-view-replace",
        action="store_true",
        help="with --payload-view: delete an existing view of that name first, so "
        "'current' can be rebuilt in place. Only a finished view of this vault is deleted "
        "(it has a <name>.grs-view marker beside it); anything else is left and reported",
    )


def payload_view_conflicts(args: argparse.Namespace) -> list[str]:
    problems: list[str] = []
    if args.payload_view is not None:
        for flag, value in (("--restore", args.restore), ("--maintain", args.maintain),
                            ("--dry-run", args.dry_run), ("--payload-gc", args.payload_gc),
                            ("--payload-verify", args.payload_verify),
                            ("--payload-min-size", args.payload_min_size),
                            ("--payload-auto-ratio", args.payload_auto_ratio is not None),
                            ("--no-payload", args.no_payload)):
            if value:
                problems.append(f"{flag} does not apply to --payload-view")
        if not args.remote:
            problems.append("--payload-view requires --remote <url>")
        name = args.payload_view_name
        if name is not None and (
            not name or "/" in name or "\\" in name or name in (".", "..")
            # A server strips edge spaces and trailing dots from a name, so such a name could address a
            # different folder than the one checked; a control character is no name at all; the
            # marker's own suffix would let a view's name collide with another view's marker.
            or name != name.strip(" ") or name.endswith(".") or any(ord(ch) < 32 or ord(ch) == 127 for ch in name)
            or name.endswith(_VIEW_MARKER_SUFFIX) or name == ".git-lock.d"
            # the marker <name>.grs-view must itself be a nameable file
            or len(name.encode("utf-8")) > _VIEW_NAME_BYTES - len(_VIEW_MARKER_SUFFIX)
        ):
            problems.append("--payload-view-name must be a plain directory name")
    else:
        if args.payload_view_name is not None:
            problems.append("--payload-view-name only applies to --payload-view")
        if args.payload_view_replace:
            problems.append("--payload-view-replace only applies to --payload-view")
    return problems


def _manifest_at(remote: str, ref: str) -> dict[str, Any]:
    """The manifest of snapshot *ref* (``branch`` plus an optional ``~N``/``^``)."""
    cut = min((i for i, ch in enumerate(ref) if ch in "~^@:"), default=len(ref))
    branch, suffix = ref[:cut] or "snapshot", ref[cut:]
    with tempfile.TemporaryDirectory(prefix="grs-payload-view-") as td:
        repo = _scratch_history_repo(td)
        git(
            repo, None,
            ["fetch", "-q", "--no-tags", remote, "+refs/heads/*:refs/remotes/remote/*"],
            cwd=Path(td), status=f"fetching the history of {remote}", stall_limit=None,
        )
        rev = git(
            repo, None,
            ["rev-parse", "--verify", f"refs/remotes/remote/{branch}{suffix}^{{commit}}"],
            cwd=Path(td), check=False,
        )
        if rev.returncode != 0:
            raise SnapshotError(f"cannot resolve {ref!r} in the history of {remote}")
        body = git(
            repo, None, ["show", f"{rev.stdout.strip()}:{PAYLOAD_MANIFEST}"],
            cwd=Path(td), check=False,
        )
        if body.returncode != 0:
            raise SnapshotError(f"{ref!r} is a snapshot with no payload manifest; nothing to view")
        try:
            data = json.loads(body.stdout)
        except (ValueError, RecursionError):
            raise SnapshotError(f"the payload manifest of {ref!r} is unreadable") from None
    check_manifest_shape(data, f"the payload manifest of {ref!r}")
    return data


def _view_name(rel: str) -> str:
    """The name the server will hold for a source path (NFC, quote escaped)."""
    return "/".join(
        unicodedata.normalize("NFC", part).replace('"', "%22") for part in rel.split("/")
    )


def _place_object(client: Any, rid: str, source_dir: str, sha: str, target: str, name: str) -> None:
    """Copy one object into *target* (it keeps its hash name) and rename it."""
    if not client.copy_entries(rid, source_dir, [sha], target):
        raise SnapshotError(f"the server refused to copy object {sha[:12]} into {target}")
    # A file named by its own hash (a content-addressed store) is already in place:
    # renaming it onto its own name made Seafile number it "<sha> (1)" (review
    # 06cc623, gemini G3.1b).
    if name == sha:
        return
    if not client.rename_entry(rid, f"{target}/{sha}", name):
        raise SnapshotError(f"the server would not rename an object to {name!r}")


def hash_name_clashes(made: "list[tuple[str, str, str]]") -> "list[tuple[str, str, str]]":
    """Entries named with the hash of ANOTHER object placed in the same folder.

    A copy lands under its object's hash and is then renamed, so such a name is taken by the first
    copy and the other object's rename would move the wrong file.  (An entry named by its own hash is
    handled by :func:`view_order`.)
    """
    shas_in: dict[str, set[str]] = {}
    for directory, _name, sha in made:
        shas_in.setdefault(directory, set()).add(sha)
    return [(d, n, s) for d, n, s in made if n != s and n in shas_in[d]]


def view_order(made: "list[tuple[str, str, str]]") -> "list[tuple[str, str, str]]":
    """The order a view is built in: within a folder, a file named by its own hash goes last.

    A server-side copy lands under the object's hash and is then renamed.  The file named by its own hash
    needs no rename, so if it were placed first, the copy for a same-bytes file after it would find the name
    taken, be numbered ``<sha> (1)``, and the rename would move the first file instead (review c305b0a
    fable-S3-2).  Placed last, its name is free when the others are done.
    """
    return sorted(made, key=lambda entry: (entry[0], entry[1] == entry[2], entry[1], entry[2]))


def _replace_and_build(
    client: Any, rid: str, library: str, base: str, repo_path: str, root: str, view_name: str,
    manifest: dict[str, Any], files: list[dict[str, Any]], replace: bool, lock: Any,
) -> int:
    """Check, replace and build one view.  The caller holds the view lock: two runs of one view
    name used to interleave their deletes and copies and mark the mixed result finished.  The lease
    is renewed while copies are placed and proven again before each step that deletes or marks."""

    def hold(step: str) -> None:
        if not lock.verify_ownership(fresh=True):
            raise SnapshotError(
                f"the view lock was lost before {step}, so another run may be working on this "
                "vault's views; nothing more was changed. Wait for it, then run this again"
            )

    marker = f"{root}{_VIEW_MARKER_SUFFIX}"
    marker_data = _view_marker(client, rid, marker)
    if not _api(lambda: client.dir_exists(rid, root), f"checking {root}"):
        if marker_data is not None:
            # A marker with no folder: a view deleted by hand, or a replace that stopped between its
            # two deletes.  It describes nothing, and left in place it would make the half-built view
            # about to be made look finished.  Removed only if it names this vault.
            if marker_data.get("vault") != repo_path:
                raise SnapshotError(
                    f"{marker} exists and "
                    + (f"names another vault ({marker_data.get('vault')!r}); " if marker_data else "cannot be read; ")
                    + "nothing was changed. Pick another --payload-view-name"
                )
            hold("removing a stale marker")
            if not _api(lambda: client.delete_entry(rid, marker), f"removing {marker}"):
                raise SnapshotError(f"the server would not remove the stale {marker}; delete it by hand and retry")
    else:
        # The proof is two things together: the marker names this vault, AND the folder is exactly
        # the one the marker was written for (its listed directory id, a hash of everything in it,
        # was recorded when the build finished).  A folder a person emptied and refilled, renamed
        # into place or made themselves under a leftover marker has another id and is never deleted.
        have = _view_dir_id(client, rid, root)
        recorded = marker_data or {}
        ours = recorded.get("vault") == repo_path and bool(recorded.get("dir_id")) \
            and recorded.get("dir_id") == have
        if not replace:
            raise SnapshotError(
                f"{root} already exists; pick another --payload-view-name"
                + (" or pass --payload-view-replace" if ours else
                   " (it is not a finished view of this vault, so --payload-view-replace would "
                   "not remove it: delete it by hand if it is yours)")
            )
        if not ours:
            raise SnapshotError(
                f"{root} exists but is not a finished view of this vault (no {marker} naming "
                f"{repo_path}): a view that stopped half way, one made by an older version, or a "
                "folder that is not a view at all. Nothing was deleted; delete it by hand if it "
                "is yours, or pick another --payload-view-name"
            )
        # The marker goes first: a folder left without one fails safe (never deleted again), whereas a
        # marker left without its folder could make a half-built replacement look finished.
        hold("replacing the old view")
        if not _api(lambda: client.delete_entry(rid, marker), f"removing {marker}"):
            raise SnapshotError(f"the server would not remove {marker}; nothing was deleted")
        # Read the folder's id again, just before the delete: a file added since the first read
        # (web page, sync client) changes it, and then the folder stays (without a marker: never
        # deleted again) rather than losing that file.
        hold("deleting the old view")
        if _view_dir_id(client, rid, root) != have:
            raise SnapshotError(
                f"{root} changed while it was being replaced; it was left as it is. Delete it by hand "
                "if you no longer need it"
            )
        if not _api(lambda: client.delete_entry(rid, root), f"removing the old {root}"):
            # delete_entry answers False for a refusal the server reports as a
            # status, and _api only converts exceptions: swallowing that built
            # the new view into the old one's remains.
            raise SnapshotError(
                f"the server would not remove the old view {root}; delete it by hand or "
                "pick another --payload-view-name"
            )

    skipped: list[str] = []
    seen: set[str] = set()
    made: list[tuple[str, str, str]] = []   # (directory, shown name, sha)
    for item in files:
        shown = _view_name(item["path"])
        parts = shown.split("/")
        if any(len(part.encode("utf-8")) > _VIEW_NAME_BYTES for part in parts):
            skipped.append(f"{item['path']}: a name over {_VIEW_NAME_BYTES} bytes cannot be held")
            continue
        if shown in seen:
            skipped.append(f"{item['path']}: becomes the same name as another file")
            continue
        seen.add(shown)
        made.append(("/".join(parts[:-1]), parts[-1], item["sha256"]))

    # A copy lands under its object's hash and is then renamed.  A file named with the hash of ANOTHER
    # object placed in the same folder would take that name first, and the other object's rename would
    # move this file instead (the wrong bytes under a right-looking name).  Such a file is reported
    # and left out, as one the server cannot name is.
    clashing = hash_name_clashes(made)
    for d, n, _s in clashing:
        skipped.append(f"{d + '/' if d else ''}{n}: its name is the hash of another object in the same folder")
    made = [entry for entry in made if entry not in clashing]

    # A server-side copy adds no blocks, but the library's quota counts each copy
    # at its full size (measured, SNAPSHOT.md 15.1, and again on a real server:
    # a view of one 70 MiB object grew the library by 70.0 MiB): a view of a
    # large snapshot can use what the next backup needs.  Said before anything
    # is built, and again in the closing line.
    sizes = {item["sha256"]: item["size"] for item in files}
    counted = sum(sizes[sha] for _d, _n, sha in made)
    payload_preflight(client, rid, counted, action="copies (counted at full size)")
    print(f"building {root}: {len(made)} file(s) ...", flush=True)
    try:
        _api(lambda: client.mkdir_p(rid, root), f"creating {root}")
        done_dirs: set[str] = set()
        for index, (directory, shown_name, sha) in enumerate(view_order(made), 1):
            lock.maybe_renew(20.0)
            target = root + ("/" + directory if directory else "")
            if target not in done_dirs:
                _api(lambda t=target: client.mkdir_p(rid, t), f"creating {target}")
                done_dirs.add(target)
            source_dir = f"{base}/{object_dir(sha)}"
            _api(
                lambda s=source_dir, h=sha, t=target, n=shown_name:
                _place_object(client, rid, s, h, t, n),
                f"placing {shown_name}",
            )
            if index % 100 == 0 or index == len(made):
                print(f"built [{index}/{len(made)}]", flush=True)
        # Last: only a view that was built to the end carries the marker, and the marker records the
        # folder's directory id as it stands now.
        hold("marking the view finished")
        built_id = _view_dir_id(client, rid, root)
        if not built_id:
            raise SnapshotError(f"the server did not list {root} with an id, so it cannot be marked")
        if not _api(
            lambda: client.upload_file(rid, f"{repo_path}-view", f"{view_name}{_VIEW_MARKER_SUFFIX}",
                                       _view_marker_text(repo_path, manifest.get("snapshot"), built_id),
                                       replace=True),
            f"writing {marker}",
        ):
            raise SnapshotError(f"the server would not take {marker}")
    except SnapshotError as ex:
        raise SnapshotError(
            f"{ex}\nThe view {root} may be unfinished: do not rely on it. "
            "--payload-view-replace only removes a view that was marked finished; delete this one "
            "by hand, then run this again."
        ) from None
    print(
        f"view ready: {library}:{root} ({len(made)} file(s), {human_bytes(counted)}; the server "
        "copied them without moving data, but the library's quota and size now count each "
        f"copy at its full size -- delete the view and its {view_name}{_VIEW_MARKER_SUFFIX} file when "
        "you are done with it)"
    )
    if skipped:
        shown = "\n  ".join(skipped[:20])
        more = f"\n  ... and {len(skipped) - 20} more" if len(skipped) > 20 else ""
        print(f"Warning: {len(skipped)} file(s) were left out of the view:\n  {shown}{more}")
    return 0


def payload_view(
    remote: str, ref: str, *, name: str | None, replace: bool, vault: Path | None = None
) -> int:
    manifest = _manifest_at(remote, ref)
    files = validate_manifest(manifest, Path(tempfile.gettempdir()) / "grs-view-validate")
    library, base, server_url = payload_location(remote)
    repo_path = base[: -len("/payload")]
    client = _api(lambda: _open_client(server_url), "opening the Seafile client")
    rid = _api(lambda: client.get_repo_id(library), f"finding library {library!r}")
    view_name = name or manifest.get("snapshot")
    if view_name:
        # the server holds names in NFC; a decomposed spelling would never match its listing
        view_name = unicodedata.normalize("NFC", view_name)
    if not view_name:
        raise SnapshotError("the manifest names no snapshot id; give the view a name")
    root = f"{repo_path}-view/{view_name}"

    held = _remote_objects(client, rid, base, {item["sha256"] for item in files})
    absent = [item["path"] for item in files if held.get(item["sha256"]) != item["size"]]
    if absent:
        raise SnapshotError(
            f"{len(absent)} object(s) of this snapshot are missing from the server (first: "
            f"{absent[0]}); a view of it would be incomplete"
        )
    from git_remote_seafile.lock import RemoteLock, RepositoryLockedError

    # One lock for the vault's views: a view is checked, deleted, built and marked as one step.
    # Without it two scheduled refreshes of one name mixed their copies and marked the result finished.
    lock = RemoteLock(client, rid, f"{repo_path}-view")
    try:
        lock.acquire()
    except RepositoryLockedError as ex:
        raise SnapshotError(
            f"another run is building a view of this vault ({ex}); wait for it, then run this again. If no run "
            f"is, its lock is at seafile://{server_url.rstrip('/') + '/' if server_url else ''}{library}/{repo_path.strip('/')}-view"
        ) from None
    except Exception as ex:
        raise SnapshotError(f"the lock for this vault's views could not be taken: {ex}") from None
    try:
        return _replace_and_build(
            client, rid, library, base, repo_path, root, view_name, manifest, files, replace, lock
        )
    finally:
        lock.release()


def payload_command(args: argparse.Namespace) -> int | None:
    """Run a payload sub-command (verify, view, retention); ``None`` for a snapshot run."""
    vault = expand_path(args.vault) if args.vault else None
    if args.payload_verify is not None:
        return payload_verify(
            args.remote, vault, count=args.payload_verify, allow_low_disk=args.allow_low_disk
        )
    if args.payload_view is not None:
        return payload_view(
            args.remote, args.payload_view, name=args.payload_view_name,
            replace=args.payload_view_replace, vault=vault,
        )
    if args.payload_gc:
        return payload_gc(
            args.remote, vault, delete=args.payload_delete,
            grace_days=args.payload_grace_days, keep=args.payload_keep,
            accept_loss=args.payload_accept_loss, accepted=args.payload_accept_rewrite,
            allow_low_disk=args.allow_low_disk,
            allow_non_owner=args.payload_allow_non_owner,
        )
    return None


def source_remote_urls(source: Path) -> list[tuple[str, str]]:
    """``(remote_name, url)`` for every URL the source repository can push to.

    Read with ``--local``: a global ``insteadOf`` or a credential helper is not
    what the user means by "my code remote", and a repository that is not a git
    repository at all simply has no remotes.
    """
    said = ask_repository(source, ["config", "--local", "--get-regexp", r"^remote\..*\.(url|pushurl)$"], no=(1,)) or ""
    found: list[tuple[str, str]] = []
    for line in said.splitlines():
        key, _, value = line.partition(" ")
        value = value.strip()
        if not value or not key.startswith("remote."):
            continue
        name = key[len("remote.") :].rsplit(".", 1)[0]
        found.append((name, value))
    return found


def normalise_remote(url: str) -> str:
    """Reduce a remote URL to something two spellings of it agree on.

    Deliberately loose.  A trailing slash, a trailing ``.git`` and the case of
    the scheme are all things that differ between two spellings of one remote,
    and the two error directions are not symmetric: a false *match* produces a
    clear message plus an override flag, while a false *miss* publishes the
    secrets.  So it errs towards matching.
    """
    text = url.strip().rstrip("/")
    if text.lower().endswith(".git"):
        text = text[:-4]
    scheme, sep, rest = text.partition("://")
    if sep:
        text = f"{scheme.lower()}://{rest}"
    return text.rstrip("/").lower()


def _place(url: str) -> "tuple[str, str, str] | None":
    """``(server, library, path)`` of a ``seafile://`` URL as the helper reads it, or ``None``.

    The helper reads many spellings as one place (a bare library with the default path, a ``:443``,
    a ``%20``, a doubled slash, a ``?query``): comparing strings let ``seafile://lib`` and
    ``seafile://lib/git-repo`` through, and the vault, ``.env`` included, was pushed to the code
    remote (review c305b0a, fable-S3-1).  Anything that does not parse is compared as a string.
    """
    try:
        from git_remote_seafile.url import parse_seafile_url

        parsed = parse_seafile_url(url.split("?", 1)[0].split("#", 1)[0])
    except Exception:
        return None
    return (str(parsed.server_url or "").lower().rstrip("/"), parsed.library_name.lower(),
            parsed.repo_path.rstrip("/").lower())


def same_place(a: str, b: str) -> bool:
    """True when two remote URLs may be one place; errs towards "yes" (a missing server counts as any)."""
    if normalise_remote(a) == normalise_remote(b):
        return True
    place_a, place_b = _place(a), _place(b)
    if place_a is None or place_b is None:
        return False
    (server_a, lib_a, path_a), (server_b, lib_b, path_b) = place_a, place_b
    if server_a and server_b and server_a != server_b:
        return False
    return lib_a == lib_b and path_a == path_b


#: Set by ``--restore`` in the clone it leaves in the restored folder.
_RESTORED_MARK = "seafilesnapshot.restored"


def is_restored_snapshot(source: Path) -> bool:
    """True when the source's own ``.git`` is the clone ``--restore`` made: marked, or (restored by an
    older version) its commit holds the tool's own folder."""
    if not (source / ".git").is_dir():
        return False
    return any(
        _run(["git", "-C", str(source), *args], stdout=subprocess.DEVNULL,
             stderr=subprocess.DEVNULL).returncode == 0
        for args in (("config", "--local", "--get", _RESTORED_MARK),
                     ("cat-file", "-e", f"HEAD:{PAYLOAD_RESERVED_DIR}")))


def check_remote_is_not_a_code_remote(
    source: Path, remote: str, *, allowed: bool
) -> None:
    """Refuse to push the vault to a remote the source repository already uses.

    A separate *local* repository keeps the snapshot out of the code
    repository's object database.  It does **not** keep it off the code remote's
    *server*: point the vault at the same library and one push publishes
    ``.env``, keys and everything else the code repository is careful to
    exclude.  Nothing else in the design prevents that -- this check is the only
    thing standing between "a separate repository" and "the same backup".
    """
    if allowed:
        return
    for name, url in source_remote_urls(source):
        if not same_place(url, remote):
            continue
        if is_restored_snapshot(source):
            raise SnapshotError(
                f"refusing to push the vault to '{remote}': {source} is a restored snapshot, and its "
                f".git is the copy of the vault that --restore made.\n"
                f"To go on backing up this folder, move that .git folder somewhere outside it and run "
                f"the snapshot again. The earlier snapshots on the remote stay."
            )
        raise SnapshotError(
            f"refusing to push the vault to '{remote}': that is the same place "
            f"as the source repository's '{name}' remote.\n"
            f"A snapshot contains the files .gitignore keeps *out* of the code "
            f"repository -- .env, keys, credentials -- so pushing it there "
            f"would publish them.\n"
            f"Point the vault at a different library, or pass "
            f"--allow-shared-remote if that is genuinely what you want."
        )


def diff_stat(git_dir: Path, work_tree: Path, parent: str, tree: str) -> str:
    proc = git(
        git_dir,
        work_tree,
        ["diff", "--stat", "--stat-count=35", "--no-color", parent, tree],
        cwd=work_tree,
        check=False,
    )
    return proc.stdout.rstrip()


def human_bytes(n: float) -> str:
    """``1536`` as ``1.5 KiB``: the divisor is 1024, so the label says so.

    The only byte formatter in the tool.  A copy of ``git_remote_seafile.units.
    format_bytes`` (this file must run without the package installed);
    ``tests/test_message_style.py`` fails if the two differ.

    It used to print the same numbers as KB/MB/GB while the staging heartbeat
    said GiB, so one run showed ``292.4 GB`` and ``9 GiB`` for the same kind of
    quantity.
    """
    value = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{n} B"


_PUSHED_KEY = "snapshot.pushed"


def remember_pushed_tip(git_dir: Path, work_tree: Path, branch: str, tip: str, remote: str = "") -> None:
    """Record, in the vault, the snapshot the remote last held after one of *our* pushes.

    ``--status`` never contacts the remote, so this is what lets it say whether
    the newest snapshot has left this machine.  Only a successful push (or a
    remote already at our tip) writes it; a failed write is not worth failing a
    backup for.  The remote is part of the record: a vault pointed at another server has pushed nothing to it
    (review c305b0a, fable-S3-3).
    """
    value = f"{branch} {tip} {remote}" if remote else f"{branch} {tip}"
    git(git_dir, work_tree, ["config", _PUSHED_KEY, value], cwd=work_tree, check=False)


def recorded_pushed_tip(git_dir: Path, work_tree: Path, branch: str, remote: str | None = None) -> str | None:
    """The tip recorded by :func:`remember_pushed_tip` for *branch*, or ``None``."""
    proc = git(git_dir, work_tree, ["config", "--get", _PUSHED_KEY], cwd=work_tree, check=False)
    name, _sep, rest = proc.stdout.strip().partition(" ")
    tip, _sep, recorded_remote = rest.partition(" ")
    if remote and recorded_remote and recorded_remote != remote:
        return None  # an old two-field record keeps its meaning; one for another remote is not this remote's
    return tip if name == branch and tip else None


def push_snapshot(
    git_dir: Path,
    work_tree: Path,
    remote: str,
    branch: str,
    commit: str,
    tree: str,
    base: str | None,
    message: str,
) -> None:
    """Push the snapshot, re-parenting once if the remote moved under us.

    Two machines snapshotting the same vault can race between this run's fetch
    and its push; the helper rejects the loser with a non-fast-forward.  Since
    a snapshot is just a tree, the loser re-commits that tree on top of the new
    remote tip and pushes again -- no data is lost and the chain stays linear.
    Whether the remote actually moved is decided by *fetching the tip again*,
    not by matching words in git's output: the rejection text is
    locale-dependent, and any other failure deserves the same check.

    On any failure the local branch is rolled back to what the remote actually
    has, so the vault never claims a snapshot the remote never took.  That
    rollback is also what makes a plain re-run the correct remedy: the next
    run fetches the true tip and appends to it.  It runs even when the retry
    itself fails -- a fetch dying mid-retry is no reason to leave the branch
    advanced past a commit the server refused.
    """
    spec = f"refs/heads/{branch}:refs/heads/{branch}"
    current = commit
    try:
        for attempt in (1, 2):
            print(f"pushing to {remote} ...")
            # live_stderr: the first push of a large vault runs for hours, and
            # after it succeeds the helper auto-compacts the repository -- its
            # notice goes to stderr, which we stream instead of buffering so a
            # second long silence does not read as a dead run.
            proc = git(
                git_dir,
                work_tree,
                ["push", remote, spec],
                cwd=work_tree,
                check=False,
                status=f"pushing to {remote}",
                live_stderr=True,
                stall_limit=None,
            )
            if proc.returncode == 0:
                print("push complete")
                remember_pushed_tip(git_dir, work_tree, branch, current, remote)
                return

            sys.stdout.write(proc.stdout or "")
            if proc.stderr is not None and proc.stderr:
                sys.stderr.write(proc.stderr)

            if attempt == 1:
                try:
                    tip = fetch_remote_tip(git_dir, work_tree, remote, branch)
                except SnapshotError as fetch_failure:
                    # The remote cannot be re-read; the rollback below still
                    # restores the last state the server is known to have.
                    sys.stderr.write(
                        f"could not re-check the remote tip ({fetch_failure}); "
                        f"rolling the local branch back\n"
                    )
                    break
                if tip == current:
                    # The push landed and only its answer was lost: re-parenting would add a second
                    # commit with the same tree (review c305b0a, fable-S3-5).
                    print("push complete (the remote already has this snapshot)")
                    remember_pushed_tip(git_dir, work_tree, branch, current, remote)
                    return
                # "Moved" means the remote tip is built on what this run started from.  A tip
                # that differs from *base* because it is the older end of this vault's chain (the
                # vault is ahead: snapshots taken under --no-push) is not a race, and re-parenting
                # on it dropped those snapshots from the vault and the remote, with exit 0
                # (review dfd2269, fable-E1).  Any other relation is left to the rollback.
                if tip and tip != base and (base is None or is_ancestor(git_dir, work_tree, base, tip)):
                    print(
                        f"remote moved to {tip[:12]}; re-parenting the snapshot "
                        f"and retrying"
                    )
                    rebased = commit_tree(git_dir, work_tree, tree, tip, message)
                    set_branch(git_dir, work_tree, branch, rebased, current)
                    current, base = rebased, tip
                    continue
            break
    except SnapshotError as retry_failure:
        # A failure while re-parenting (the fetch, commit-tree, or the branch
        # move) must not skip the rollback: the push failed, so the branch is
        # pointing at a commit the remote never took.
        sys.stderr.write(
            f"the push retry failed ({retry_failure}); rolling the local "
            f"branch back\n"
        )

    try:
        if base:
            set_branch(git_dir, work_tree, branch, base, current)
            rolled_back = base[:12]
        else:
            if delete_branch(git_dir, work_tree, branch, current):
                rolled_back = "(deleted)"
            else:
                rolled_back = f"(not deleted: the branch moved and is no longer at {current[:12]})"
    except SnapshotError as rollback_failure:
        raise SnapshotError(
            f"push to {remote} failed, and the rollback failed too "
            f"({rollback_failure}).  The vault branch may point at a commit "
            f"the remote does not have; re-run with --reset-to-remote to "
            f"adopt the remote chain."
        ) from rollback_failure
    raise SnapshotError(
        f"push to {remote} failed.\n"
        f"The local branch was rolled back to {rolled_back} -- the snapshot "
        f"this run attempted was discarded.  The remote may still be ahead "
        f"of that point (it moved during the retry), so re-run to reconcile "
        f"with its tip; the tree itself was never modified."
    )


# -- Where files go: the placement report and its what-if -----------------------------
#
# The auto payload rule (PAYLOAD.md D1) sorts a tree three ways: files under 4 MiB
# stay in git, files of 64 MiB or more go to payload, and the band between is decided
# by how well a sample of the file deflates.  Which side of that last line a band
# file falls on is a *speed* question -- deflating it through git against uploading
# it as it is -- and the answer depends on this machine and this link, so the run
# says what it did and, when a lower cut-off would plainly be faster here, says so
# without doing it.  A default is not a request: nothing moves because of this text.

#: Rates used until a run has measured them (``snapshot.uplink`` / ``snapshot.uplink1``
#: in the vault).  Measured on one server: 3 uploads at once ~53 MiB/s, one ~32 MiB/s;
#: SHA-256 on one core ~2 GiB/s.
_ASSUMED_UPLOAD_MIBS = 53.0
_ASSUMED_GIT_PUSH_MIBS = 32.0
_ASSUMED_HASH_MIBS = 2000.0
#: The cut-off the what-if tries, and how much it must save to be worth a line.
_WHATIF_RATIO = 0.5
_WHATIF_MIN_SECONDS = 60.0
_WHATIF_MIN_BYTES = 1024 ** 3
_DEFLATE_PROBE_FILES = 8


def link_rates(vault_config: dict[str, list[str]]) -> tuple[float, float, bool]:
    """``(upload MiB/s with the default jobs, one stream MiB/s, assumed)``.

    Measured values are what an earlier run stored in the vault; either one
    missing or unusable falls back to the assumed rate for that number.
    """
    def stored(key: str, fallback: float) -> tuple[float, bool]:
        try:
            value = float((vault_config.get(key) or [""])[0])
        except ValueError:
            return fallback, True
        return (value, False) if value > 0 else (fallback, True)

    upload, a1 = stored("snapshot.uplink", _ASSUMED_UPLOAD_MIBS)
    single, a2 = stored("snapshot.uplink1", _ASSUMED_GIT_PUSH_MIBS)
    return upload, single, a1 or a2


def measure_deflate_mibs(source: Path, band: list[tuple[int, float, str]]) -> float | None:
    """Deflate speed (zlib level 6, git's default) on real data from *band*.

    Reads the first 256 KiB of up to eight files spread across the band, so the
    figure is for the data in question and not for a synthetic block; about 2 MiB
    and a few hundredths of a second.  ``None`` when nothing could be read.
    """
    if not band:
        return None
    step = max(1, len(band) // _DEFLATE_PROBE_FILES)
    raw = 0
    spent = 0.0
    for _size, _ratio, rel in band[::step][:_DEFLATE_PROBE_FILES]:
        try:
            with open(extended_path(source / rel), "rb") as fh:
                chunk = fh.read(_AUTO_SAMPLE_CHUNK)
        except OSError:
            continue
        started = time.perf_counter()
        zlib.compress(chunk, 6)
        spent += time.perf_counter() - started
        raw += len(chunk)
    if not raw or spent <= 0:
        return None
    return raw / 1024 ** 2 / spent


def placement_lines(
    survey: dict[str, Any], payload: dict[str, Candidate], ratio: float, source: Path,
    vault_config: dict[str, list[str]],
) -> list[str]:
    """What the auto rule did with this tree, and a cheaper cut-off if there is one."""
    small_n, small_b = survey["small"]
    band = survey["mid"]
    in_git = [m for m in band if m[1] < ratio]
    git_n = small_n + len(in_git)
    git_b = small_b + sum(m[0] for m in in_git)
    pay_b = sum(item[0] for item in payload.values())
    lines = [
        f"placement: {len(payload)} file(s) ({human_bytes(pay_b)}) go to payload; {git_n} "
        f"({human_bytes(git_b)}) stay in git -- {small_n} under {human_bytes(_AUTO_LOWER)} and "
        f"{len(in_git)} of {human_bytes(_AUTO_LOWER)}-{human_bytes(_AUTO_UPPER)} that deflate "
        f"by more than {1 - ratio:.0%}"
    ]
    if ratio <= _WHATIF_RATIO:
        return lines
    moved = [m for m in band if _WHATIF_RATIO <= m[1] < ratio]
    moved_b = sum(m[0] for m in moved)
    if moved_b < _WHATIF_MIN_BYTES:
        return lines
    deflate = measure_deflate_mibs(source, in_git)
    if not deflate:
        return lines
    upload, single, assumed = link_rates(vault_config)
    mib = 1024 ** 2
    # Per MiB: through git it is deflated and the compressed bytes go up one stream
    # at a time; as payload it is hashed and goes up as it is, jobs at once.
    seconds = sum(
        (size / mib) * (1 / deflate + r / single - 1 / upload - 1 / _ASSUMED_HASH_MIBS)
        for size, r, _rel in moved
    )
    if seconds < _WHATIF_MIN_SECONDS:
        return lines
    extra = sum(size * (1 - r) for size, r, _rel in moved)
    lines.append(
        f"Hint: --payload-auto-ratio {_WHATIF_RATIO:g} would move {len(moved)} file(s) "
        f"({human_bytes(moved_b)}) from git to payload: about {seconds / 60:.0f} min faster "
        f"here ({deflate:.0f} MiB/s deflate, {upload:.0f} MiB/s upload"
        f"{', assumed' if assumed else ''}), for about {human_bytes(int(extra))} more on the "
        f"server and without git's delta between snapshots. Not applied."
    )
    return lines


# -- Measuring this machine and its link, once, for a new vault ------------------------
#
# Which cut-off is faster depends on two speeds the tool can measure: how fast this
# machine deflates the data that would stay in git, and how fast the link takes an
# upload.  A *new* vault with a gigabyte or more of such data measures both on its
# first real run and remembers the result (``snapshot.payloadratio``), so the choice
# is made once and stays: a cut-off that changed from run to run would move files
# between git and payload.  An established vault is never re-tuned on its own -- a
# default is not a request -- and neither is one whose remote already holds payload
# objects, because two machines on different cut-offs would move files back and
# forth.  ``--payload-auto-ratio measure`` measures again on request.

#: Each probe file is this big, and the aggregate probe runs this many at once -- the
#: default ``--payload-jobs``.  On the real server 8 MiB was too short: a transfer of
#: ~0.25 s is mostly request latency, and three streams read *slower* than one.
_PROBE_BYTES = 16 * 1024 ** 2
_PROBE_STREAMS = 3
#: What ``probe_link`` names its files, and how old one must be before it counts
#: as left by a killed probe (a probe takes seconds; ROADMAP B4).
_PROBE_NAME = re.compile(r"^probe-[0-9a-f]{8}-\d+\.part-[0-9a-f]{8}$")
_PROBE_DEBRIS_SECONDS = 86400


def sweep_probe_debris(client: Any, rid: str, directory: str, entries: list | None = None) -> int:
    """Delete the ``probe-*`` files a killed link probe left in *directory*; the count.

    A probe file is never referenced by anything -- it lives beside the fan-out
    directories, where no payload tool reads -- so it needs no mark and grace
    period: one a day old is from a probe that died, not one running now.  Its
    age is the listing's ``mtime`` (server-assigned) against the server's clock.
    Best effort: a failure deletes nothing and is not reported.
    """
    try:
        now = float(client.get_server_time())
        listed = client.list_dir(rid, directory) if entries is None else entries
    except Exception:
        return 0
    removed = 0
    for entry in listed:
        name, mtime = entry.get("name"), entry.get("mtime")
        if (entry.get("type") == "dir" or not isinstance(name, str) or not _PROBE_NAME.match(name)
                or not isinstance(mtime, (int, float)) or isinstance(mtime, bool) or mtime <= 0
                or now - mtime < _PROBE_DEBRIS_SECONDS):
            continue
        try:
            removed += bool(client.delete_entry(rid, f"{directory}/{name}"))
        except Exception:
            pass
    return removed


def tuned_ratio(deflate: float, upload: float, single: float) -> float:
    """The cut-off at which payload and git take equally long, kept in [0.5, 0.9].

    Per MiB, git deflates it (``1/deflate``) and sends the compressed share down
    one stream (``ratio/single``); payload hashes it and sends all of it, *jobs* at
    once (``1/upload``).  Payload is faster when ``ratio`` exceeds
    ``single * (1/upload + 1/hash - 1/deflate)``.  On a fast link that is zero or
    negative, which would send everything of 4 MiB or more to payload; the floor
    keeps the highly compressible files in git, where they cost little to store and
    deltas apply, and the ceiling is the old fixed default.
    """
    breakeven = single * (1 / upload + 1 / _ASSUMED_HASH_MIBS - 1 / deflate)
    return min(_AUTO_INCOMPRESSIBLE, max(_WHATIF_RATIO, breakeven))


def probe_link(remote: str, *, force: bool = False) -> dict[str, Any] | None:
    """Upload speed to the payload store: ``{"single", "upload", "in_use"}`` in MiB/s.

    One stream, then ``_PROBE_STREAMS`` at once, each of ``_PROBE_BYTES`` random
    bytes named ``probe-*`` directly in ``objects/``, outside the 256 fan-out
    directories that gc, verify, view and restore read, so no payload tool ever
    sees one; all are deleted again (a crash can leave one, which is safe to delete).
    ``in_use`` is whether the store already holds objects; unless *force*, that
    is reported without uploading anything.  Any failure is ``None``: a
    measurement must never fail a run.
    """
    try:
        library, base, server_url = payload_location(remote)
        client = _open_client(server_url)
        rid = client.get_repo_id(library)
        directory = f"{base}/objects"
        listed = client.list_dir(rid, directory)
        sweep_probe_debris(client, rid, directory, listed)
        in_use = any(e.get("type") == "dir" for e in listed)
        if in_use and not force:
            return {"in_use": True}
        client.mkdir_p(rid, directory)
    except Exception:
        return None
    names: list[str] = []
    mib = _PROBE_BYTES / 1024 ** 2
    try:
        data = os.urandom(_PROBE_BYTES)
        nonce = os.urandom(4).hex()

        def push(index: int, worker: Any) -> bool:
            name = f"probe-{nonce}-{index}{_PART_SUFFIX}{nonce}"
            names.append(name)
            return bool(worker.upload_file(rid, directory, name, data, replace=True))

        started = time.perf_counter()
        if not push(0, client):
            return None
        single = mib / (time.perf_counter() - started)
        workers = [_open_client(server_url) for _ in range(_PROBE_STREAMS)]
        for worker in workers:
            worker.list_dir(rid, directory)  # connect now, so setup is not timed as upload
        started = time.perf_counter()
        with ThreadPoolExecutor(max_workers=_PROBE_STREAMS) as pool:
            done = list(pool.map(lambda i: push(i + 1, workers[i]), range(_PROBE_STREAMS)))
        if not all(done):
            return None
        # Never below one stream: if the server serialises uploads, one is what we get.
        upload = max(single, _PROBE_STREAMS * mib / (time.perf_counter() - started))
        return {"single": single, "upload": upload, "in_use": in_use}
    except Exception:
        return None
    finally:
        for name in names:
            try:
                client.delete_entry(rid, f"{directory}/{name}")
            except Exception:
                pass  # a probe file left behind is ignored by every payload tool


def tuning_mode(
    typed: float | str | None, vault: Path, *, dry_run: bool, auto_rule: bool,
    remote: str | None, has_history: bool,
) -> str | None:
    """``"forced"`` (asked for), ``"new"`` (a vault with nothing remembered yet) or None."""
    if dry_run or not auto_rule or not remote:
        return None
    if typed == "measure":
        return "forced"
    if typed is not None or has_history:
        return None
    if _config(vault, "snapshot.payload") or _config(vault, "snapshot.payloadratio"):
        return None
    return "new"


def tune_payload_ratio(
    remote: str, source: Path, survey: dict[str, Any], *, forced: bool
) -> dict[str, Any] | None:
    """Measure and choose, or ``None`` when there is nothing to decide.

    The result carries ``ratio``, the two measured rates and the deflate speed, and
    a ``message`` to print; with no ``ratio`` the message says why the default was
    kept.  Nothing is written here -- :func:`remember_tuning` does that after a
    complete run.
    """
    in_git = [m for m in survey["mid"] if m[1] < _AUTO_INCOMPRESSIBLE]
    if sum(m[0] for m in in_git) < _WHATIF_MIN_BYTES:
        return None  # too little at stake to touch the server for
    deflate = measure_deflate_mibs(source, in_git)
    if not deflate:
        return None
    probe = probe_link(remote, force=forced)
    if probe is None:
        return {"message": "could not measure the link (payload cut-off stays "
                           f"{_AUTO_INCOMPRESSIBLE:g}); --payload-auto-ratio measure tries again"}
    if probe.get("in_use") and "single" not in probe:
        return {"message": "this remote already holds payload objects, so its cut-off "
                           f"({_AUTO_INCOMPRESSIBLE:g} unless set) is kept: machines must agree. "
                           "--payload-auto-ratio measure chooses one for this vault"}
    ratio = tuned_ratio(deflate, probe["upload"], probe["single"])
    verdict = (f"the default cut-off {ratio:.2f} stands" if ratio >= _AUTO_INCOMPRESSIBLE
               else f"cut-off {ratio:.2f}")
    return {
        "ratio": ratio, "deflate": deflate, "upload": probe["upload"], "single": probe["single"],
        "message": (
            f"tuned: {verdict} -- 4-64 MiB files that deflate by less than {1 - ratio:.0%} go "
            f"to payload (deflate {deflate:.0f} MiB/s here; "
            f"uploads {probe['upload']:.0f} MiB/s with {_PROBE_STREAMS} at once, "
            f"{probe['single']:.0f} MiB/s with one). Remembered for this vault; "
            "--payload-auto-ratio R sets it, --payload-auto-ratio measure measures again"
        ),
    }


def remember_tuning(vault: Path, tuning: dict[str, Any] | None, *, dry_run: bool) -> None:
    """Keep a measured cut-off and the link rates after a *complete* real run."""
    if not tuning or tuning.get("ratio") is None or dry_run:
        return
    for key, value in (("snapshot.payloadratio", repr(float(tuning["ratio"]))),
                       ("snapshot.payloadratiosource", "measured"),
                       # Significant figures, not decimals: a link measured at
                       # 0.03 MiB/s (a loaded machine, a bad connection) stored as
                       # "0.0" read back as "unusable" and was replaced by the
                       # assumed 53 MiB/s -- the opposite of what was measured.
                       ("snapshot.uplink", f"{tuning['upload']:.4g}"),
                       ("snapshot.uplink1", f"{tuning['single']:.4g}")):
        write_vault_setting(vault, key, value)


# -- --status: is my backup current? (read-only) ---------------------------------
#
# Answers "is my backup current?" without staging anything (ROADMAP §1.0).  The
# last snapshot's time and size come from the vault; what changed in the source
# since it is a size-and-mtime comparison against the two records the snapshot
# itself wrote into the tip -- the payload manifest for the large files, and
# ``.seafile-payload/mtimes.json`` for the git-stored ones -- so the baseline
# travels with the snapshot and is not one machine's cache.  The comparison is
# explicitly a heuristic: it is what a stat can see, and the snapshot run
# re-hashes precisely because a change that keeps size and mtime can hide.


def add_status_arguments(parser: Any) -> None:
    parser.add_argument(
        "--status",
        action="store_true",
        help="report the last snapshot's time and size, what changed in the "
        "source since it (a size-and-mtime comparison against the records the "
        "snapshot wrote -- no staging, no hashing, nothing uploaded), the "
        "settings the next run would use, and the vault lock",
    )


def status_conflicts(args: argparse.Namespace) -> list[str]:
    if not args.status:
        return []
    problems: list[str] = []
    if args.restore or args.restore_drill is not None or args.maintain:
        problems.append(
            "--status reports and changes nothing, so it does not combine with "
            "--restore, --restore-drill or --maintain"
        )
    if args.payload_gc or args.payload_verify is not None or args.payload_view is not None:
        problems.append(
            "--status reports and changes nothing, so it does not combine with "
            "the payload commands"
        )
    if args.record_mtimes or args.no_record_mtimes:
        problems.append(
            "--record-mtimes and --no-record-mtimes only apply to a snapshot run"
        )
    if args.no_push or args.dry_run:
        problems.append(
            "--status describes the next run as it would be made with the vault's "
            "remembered settings, so it does not combine with --no-push or --dry-run"
        )
    # Flags that change what a run does to the vault or the server: --status runs nothing, so
    # each would be silently ignored (review dfd2269, gemini-4-hydrogen-2-E3).
    problems += [
        f"{flag} does not apply to --status"
        for flag, value in (
            ("--reset-to-remote", args.reset_to_remote),
            ("--allow-shared-remote", args.allow_shared_remote),
            ("--no-repack", args.no_repack),
            ("--no-object-compression", args.no_object_compression),
            ("--payload-rehash", args.payload_rehash),
            ("--payload-skip-changing", args.payload_skip_changing),
            ("--payload-jobs", args.payload_jobs is not None),
            ("--rebuild-index", args.rebuild_index),
        )
        if value
    ]
    return problems


def _status_examples(paths: list[str], limit: int = 10) -> list[str]:
    """Up to *limit* paths, then one line saying how many more."""
    shown = [p for p in paths[:limit]]
    more = len(paths) - len(shown)
    if more > 0:
        shown.append(f"... and {more} more")
    return shown


def _status_junction_filter(source: Path) -> Any:
    """The run's own junction predicate on Windows (git follows a junction, a run leaves it out)."""
    return _junction_filter(source) if os.name == "nt" else None


def _status_inventory(
    git_dir: Path, source: Path, excludes: list[str]
) -> tuple[list[str], list[str], list[str]]:
    """The files a snapshot would capture now: ``(paths, nested_repos, unreadable_dirs)``.

    ``stageable_paths`` is the run's own list (``git ls-files -c -o`` from the
    vault's index point of view, ignored files included), and the excludes are
    applied with the run's own matcher, so a status cannot disagree with a run
    about what belongs.  Embedded repositories are walked separately, as the
    capture does.  A directory git could not open is returned, not dropped: its
    files are missing from the list, and without the name a status would call
    them deleted while the run it forecasts refuses to start.
    """
    nested: list[str] = []
    unreadable_dirs: list[str] = []
    listed = stageable_paths(git_dir, source, nested_out=nested, warnings_out=unreadable_dirs)
    # The three filters a run applies before staging (70_stage): a status that
    # skipped them would call "new" what no run will ever capture.
    behind = _status_junction_filter(source)
    paths = [
        path for path in listed
        if not any(exclude_matches(path, pat) for pat in excludes)
        and path != PAYLOAD_RESERVED_DIR
        and not path.startswith(PAYLOAD_RESERVED_DIR + "/")
        and not is_clock_probe_debris(path)
        and not (behind is not None and behind(path))
    ]
    nested = [d for d in nested if not (behind is not None and behind(d, True))]
    # The capture's own walk (71_embedded), not a second copy of it: the copy listed a
    # submodule's ``.git`` pointer file as new, missed unreadable folders and dropped
    # folder symlinks the capture records (review 06cc623, gemini E3).
    for repo in nested:
        root = source / repo
        files = (_files_of_repository(root, repo, unreadable_dirs)
                 if extended_path(root).is_dir() else [])
        paths.extend(p for p in files if not any(exclude_matches(p, pat) for pat in excludes))
    return sorted(set(paths)), nested, unreadable_dirs


def _status_tip_facts(git_dir: Path, work_tree: Path, tip: str) -> tuple[str, str, int, int]:
    """``(ISO time, subject, git-stored file count, git-stored bytes)`` of *tip*."""
    meta = git(
        git_dir, work_tree, ["show", "-s", "--format=%cI%x00%s", tip], cwd=work_tree
    ).stdout
    when, _sep, subject = meta.partition("\x00")
    stored = git(
        git_dir, work_tree, ["ls-tree", "-r", "-l", "-z", tip], cwd=work_tree
    ).stdout
    count = 0
    total = 0
    for entry in stored.split("\0"):
        meta_part, _sep, _path = entry.partition("\t")
        parts = meta_part.split()
        if len(parts) == 4 and parts[1] == "blob" and parts[3].isdigit():
            count += 1
            total += int(parts[3])
    return when.strip(), subject.strip(), count, total


def _status_pushed(
    git_dir: Path, source: Path, branch: str, tip: str, remote: str | None
) -> tuple[bool | None, int | None]:
    """Print the ``pushed`` line; ``(pushed?, snapshots taken since)``, ``None`` when unknown.

    What this vault recorded at its last push, not a look at the server: this
    report reads only local state.  A vault with no remote has nothing to say.
    """
    if not remote:
        return None, None
    last = recorded_pushed_tip(git_dir, source, branch, remote)
    if last is not None and last != tip:      # a line --exit-warnings and --json count
        print("Warning: the newest snapshot is not on the remote\n", file=sys.stderr, flush=True)
    if last is None:
        print(
            "pushed        : not recorded -- this vault has not pushed since it began "
            "keeping that record (the next push does)"
        )
        return None, None
    if last == tip:
        print("pushed        : yes -- the newest snapshot is the one this vault last pushed")
        return True, 0
    counted = git(
        git_dir, source, ["rev-list", "--count", f"{last}..{tip}"], cwd=source, check=False
    )
    ahead = int(counted.stdout.strip()) if counted.returncode == 0 and counted.stdout.strip().isdigit() else None
    if ahead:
        print(
            f"pushed        : NO -- {ahead} snapshot(s) were taken after the last push "
            "(a --no-push run, or a push that failed); the next run pushes them"
        )
        return False, ahead
    print("pushed        : NO -- the newest snapshot is not the one this vault last pushed")
    return False, None


def _status_unknown(tip: str | None, **extra: Any) -> dict[str, Any]:
    """The ``--json`` result when nothing can be compared: every key present, the counts null.

    SNAPSHOT.md promises the keys of a mode are only ever added to; a run with no
    vault used to return ``{"snapshots": 0}`` alone, so ``jq -e '.result.status.changed
    == 0'`` read ``null`` and a scheduler could take "no vault" for "all clear".
    Null never equals 0.
    """
    return {
        "tip": tip,
        "comparable": False,
        "changed": None,
        "new": None,
        "deleted": None,
        "unreadable": None,
        "uncompared": None,
        "pushed": None,
        "unpushed": None,
        **extra,
    }


def status_command(
    args: argparse.Namespace,
    source: Path,
    vault: Path,
    remote: str | None,
    code_remote: str | None,
    exclude: list[str],
    branch: str,
) -> int:
    """Print the status report; never stage, hash or upload anything."""
    payload_value, payload_from_default = resolve_payload_value(
        args.payload_min_size, vault, remote=remote, no_push=False,
        no_payload=args.no_payload,
    )
    if payload_value is None:
        payload_mode = "off"
    elif payload_value == "auto":
        payload_mode = f"auto (ratio {resolve_payload_ratio(args.payload_auto_ratio, vault):.2f})"
    elif parse_size(payload_value) == 0:
        payload_mode = "off"      # --no-payload, a size of 0, or a remembered 0 (gemini-S3-4); junk raises
    else:
        payload_mode = f"files of {payload_value} or more"
    if payload_from_default and payload_mode != "off":
        payload_mode += " -- the default for a run that pushes to a seafile:// remote"
    mtimes_on = resolve_record_mtimes(args, vault, remote=remote, no_push=False)

    print(f"source        : {source}")
    print(f"vault         : {vault} (branch {branch})")
    print(f"remote        : {remote or 'none (a run would be local-only)'}")
    if code_remote:
        print(f"code remote   : {code_remote}")
    print(f"payload mode  : {payload_mode}")
    print(f"excludes      : {', '.join(exclude) if exclude else '(none)'}")
    print(f"mtimes record : {'on' if mtimes_on else 'off'}")

    git_dir = vault / ".git"
    if not git_dir.is_dir():
        print(
            f"no vault at {vault} yet -- nothing has been snapshotted; "
            "a first run creates it"
        )
        RUN_FACTS.update(status=_status_unknown(None, snapshots=0))
        return 0
    holder = VaultLock(git_dir).holder()
    if holder is None:
        print("lock          : free")
    else:
        host, pid, _start = holder
        alive = " (alive)" if host == socket.gethostname() and pid_is_alive(pid) else ""
        print(f"lock          : held by {host}, pid {pid}{alive}")

    tip = current_tip(git_dir, source, branch)
    if tip is None:
        print(f"last snapshot : none -- branch {branch} has no commits yet")
        RUN_FACTS.update(status=_status_unknown(None, snapshots=0))
        return 0

    when, subject, stored_count, stored_bytes = _status_tip_facts(git_dir, source, tip)
    print(f"last snapshot : {when}  \"{subject}\"")
    print(f"  git-stored  : {stored_count:,} file(s), {human_bytes(stored_bytes)}")

    pushed, unpushed = _status_pushed(git_dir, source, branch, tip, remote)
    manifest = load_manifest(git_dir, source, tip)
    payload_by_path: dict[str, dict[str, Any]] = {}
    if manifest is not None:
        for item in manifest.get("files") or []:
            path = item.get("path")
            if isinstance(path, str):
                payload_by_path[path] = item
        payload_bytes = sum(
            int(e.get("size") or 0) for e in payload_by_path.values()
        )
        print(
            f"  payload     : {len(payload_by_path):,} file(s), {human_bytes(payload_bytes)}"
        )
    recorded = _recorded_mtimes(git_dir, source, tip)
    recorded_sizes = _recorded_sizes(git_dir, source, tip)
    has_record = bool(recorded) or has_usable_mtimes(git_dir, source, tip)

    if manifest is None and not has_record:
        print(
            "  the last snapshot carries no change records (a snapshot taken by an "
            "older tool, or with --no-record-mtimes and no payload), so what changed "
            "since it cannot be compared; the next snapshot re-establishes them"
        )
        RUN_FACTS.update(status=_status_unknown(tip))
        return 0

    inventory, _nested, unreadable_dirs = _status_inventory(git_dir, source, exclude)
    inventory_set = set(inventory)
    changed: list[str] = []
    new: list[str] = []
    unreadable: list[str] = []
    uncompared = 0
    for path in inventory:
        try:
            st = os.lstat(extended_path(source / path))
        except OSError:
            unreadable.append(path)
            continue
        entry = payload_by_path.get(path)
        if entry is not None:
            if (
                st.st_size != int(-1 if entry.get("size") is None else entry["size"])
                or payload_mtime(st.st_mtime_ns) != int(-1 if entry.get("mtime_ns") is None else entry["mtime_ns"])
            ):
                changed.append(path)
        elif path in recorded:
            if st.st_mtime_ns != recorded[path] or (
                path in recorded_sizes and stat.S_ISREG(st.st_mode)
                and st.st_size != recorded_sizes[path]
            ):
                changed.append(path)
        elif has_record:
            new.append(path)
        else:
            # A payload snapshot taken without the mtimes record: no baseline
            # exists for the git-stored files, and "everything is new" would be
            # the report's only possible answer for every one of them.
            uncompared += 1
    known = set(payload_by_path) | set(recorded)
    # What is under an unreadable directory is missing from the listing, not
    # deleted: it stays out of that count and the directory is named instead.
    prefixes = tuple(d.rstrip("/") + "/" for d in unreadable_dirs)
    deleted = sorted(
        p for p in known - inventory_set if not (prefixes and p.startswith(prefixes))
    )
    unreadable.extend(d.rstrip("/") + "/" for d in unreadable_dirs)

    print(
        "Note: the counts below are a size-and-mtime comparison against the records "
        "the last snapshot wrote; they err on both sides -- a change that keeps its "
        "recorded stats hides from this report (size and mtime, for a payload file and for "
        "a git-stored one whose snapshot recorded sizes; mtime alone for an older "
        "snapshot's), and a file "
        "whose time changed without its content shows as changed though the next run "
        "would find nothing new. The snapshot itself re-hashes what it stages. This "
        "report reads only local state and does not contact the remote: the pushed line is "
        "what this vault recorded at its last push, not a look at the server."
    )
    if uncompared:
        print(
            f"  {uncompared:,} git-stored file(s) could not be compared: the last "
            "snapshot has a payload manifest but no mtimes record (--no-record-mtimes); "
            "the next snapshot re-establishes it"
        )
    print(f"  changed since: {len(changed)} file(s), {len(new)} new, {len(deleted)} deleted")
    for line in _status_examples(sorted(changed)):
        print(f"  changed: {line}")
    for line in _status_examples(sorted(new)):
        print(f"  new: {line}")
    for line in _status_examples(deleted):
        print(f"  deleted: {line}")
    for line in _status_examples(sorted(unreadable)):
        print(f"  unreadable: {line}")
    if unreadable_dirs:
        count = len(unreadable_dirs)
        print(
            f"Warning: {count} director{'y' if count == 1 else 'ies'} could not be read, "
            "so what is under it is in none of the counts above; a snapshot run "
            "stops until it can be read or is left out with --exclude"
        )
    print(
        "quota        : not reported -- --status reads only local state; "
        "the library's page on the server names it"
    )
    RUN_FACTS.update(status={
        "tip": tip,
        "comparable": True,
        "last_snapshot": when,
        "changed": len(changed),
        "new": len(new),
        "deleted": len(deleted),
        "unreadable": len(unreadable),
        "uncompared": uncompared,
        "pushed": pushed,
        "unpushed": unpushed,
    })
    return 0


# -- Repair of a damaged object, without deleting or renaming anything -----------
#
# Bytes proven here to hash to ``<sha>`` may overwrite a damaged ``<sha>`` (``replace=1``, one server
# operation); an upload never deletes or renames an object (DESIGN_REPAIR_WITHOUT_DELETE.md).


#: A repair of this size or more would be a chunked overwrite, measured unsafe beside a second writer (M2).
_REPAIR_MAX_BYTES = 1 << 30


def _holds_object(entries: list, sha: str, size: int) -> bool:
    return any(isinstance(e, dict) and e.get("name") == sha and e.get("type") != "dir"
               and e.get("size") == size for e in entries)


def _scratch_copy(source: Path, rel: str, sha: str, size: int) -> "Path | None":
    """Copy a payload file to a private scratch file while hashing it; ``None`` when what was read is not *sha*.

    The source can change while it is read, so it may not be streamed onto a name that promises its hash:
    only this copy, whose digest was just proven, is uploaded.  Needs one object of scratch space.
    """
    folder = Path(tempfile.mkdtemp(prefix="grs-repair-"))
    try:
        if shutil.disk_usage(folder).free < size + (64 << 20):
            raise SnapshotError(
                f"not enough free space in {folder.parent} to repair {rel} ({human_bytes(size)} needed "
                "for a private copy); free some, or set TMPDIR / TEMP to a bigger disk"
            )
        target = folder / "object"
        digest = hashlib.sha256()
        copied = 0
        with open(extended_path(source / rel), "rb") as src, open(target, "wb") as out:
            while True:
                block = src.read(1 << 20)
                if not block:
                    break
                digest.update(block)
                out.write(block)
                copied += len(block)
        if copied != size or digest.hexdigest() != sha:
            shutil.rmtree(folder, ignore_errors=True)
            return None
        return target
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def _repair_object(
    client: Any, rid: str, directory: str, source: Path, rel: str, sha: str, size: int,
    meter: "_ByteMeter | None",
) -> str:
    """Overwrite a damaged ``<sha>`` with bytes proven to hash to it.  One of ``stored``, ``changed``, ``failed:<why>``, ``fresh``.

    ``fresh`` means nothing is held under the name any more, so the caller publishes the ordinary way.
    One server operation (``replace=1``) with the same bytes every honest writer sends: the name is never
    empty, and nothing is deleted or renamed; the old content stays in library history (measured: M9, M10).
    A folder under the name is never overwritten (an upload with ``replace=1`` would take it away).
    """
    entry = next((e for e in client.list_dir(rid, directory) if isinstance(e, dict) and e.get("name") == sha), None)
    if entry is None:
        return "fresh"
    if entry.get("type") == "dir":
        return "failed:a folder holds the object's name; nothing was replaced or deleted"
    if entry.get("size") == size:
        return "stored"                              # another writer repaired it a moment ago
    if size >= _REPAIR_MAX_BYTES:
        return ("failed:the object is damaged on the server (another size) and is 1 GiB or more, which is not "
                "repaired in place (a chunked overwrite is unsafe beside another writer); delete that file by "
                "hand in the library and run again")
    scratch = _scratch_copy(source, rel, sha, size)
    if scratch is None:
        return "changed"
    try:
        # The copy took a while: judge the name again right before the overwrite (a folder is taken away by it).
        entry = next((e for e in client.list_dir(rid, directory) if isinstance(e, dict) and e.get("name") == sha), None)
        if entry is None:
            return "fresh"
        if entry.get("type") == "dir":
            return "failed:a folder holds the object's name; nothing was replaced or deleted"
        if entry.get("size") == size:
            return "stored"
        with open(scratch, "rb") as fh:
            if not client.upload_file(rid, directory, sha, _HashingFile(fh, size, meter), replace=True):
                return "failed:the server did not accept the repair"
    finally:
        shutil.rmtree(scratch.parent, ignore_errors=True)
    if _holds_object(client.list_dir(rid, directory), sha, size):
        return "stored"
    return "failed:the server accepted the repair but does not list the object at its size"


#: The fixed headroom a restore or drill asks of the destination volume
#: before cloning: the vault's git size cannot be known before the transfer,
#: and a checkout roughly doubles the cloned bytes, so this is a floor, not
#: an estimate.
_CLONE_FLOOR_BYTES = 1024 ** 3


def _unrepresentable_paths(repo: Path, rev: str) -> list[str]:
    """Paths in *rev* whose names the destination volume cannot hold (probed off Windows)."""
    problem = destination_name_problem(repo)
    if problem is None:
        return []
    listing = _run(
        ["git", "-C", str(repo), "ls-tree", "-r", "-z", "--name-only", "--full-tree", rev],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if listing.returncode != 0:
        # Not ``[]``: "nothing is unholdable" on a listing that failed let a plain checkout run,
        # and on Windows that stops at git's first ``invalid path`` and writes nothing, the very
        # failure this probe exists to prevent (review 853a7a2, sonnet G7.4).  The branch is made
        # local by ``_checkout`` first, so a listing that still fails is a revision git cannot read.
        raise SnapshotError(
            f"could not list '{rev}' in {repo} (rc={listing.returncode})\n"
            f"{listing.stderr.decode('utf-8', errors='replace').strip()}"
        )
    names = (p.decode("utf-8", errors="surrogateescape") for p in listing.stdout.split(b"\0") if p)
    return [name for name in names if problem(name) is not None]


def _checkout_around(repo: Path, rev: str, skipped: list[str], *, detach: bool) -> None:
    """Check *rev* out without the paths in *skipped*.

    ``git checkout`` refuses a whole tree for one name Windows cannot hold
    ("error: invalid path 'a:b.txt'") and writes nothing, and relaxing
    ``core.protectNTFS`` to get past it would also lift git's defence against
    hostile NTFS names (8.3 aliases of ``.git``).  So the index is built from
    the revision's own entries minus those paths and written with
    ``checkout-index``; HEAD is pointed at the revision by hand.
    """
    listing = _run(
        ["git", "-C", str(repo), "ls-tree", "-r", "-z", "--full-tree", rev],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if listing.returncode != 0:
        raise SnapshotError(
            f"could not list '{rev}' in {repo} (rc={listing.returncode})\n"
            f"{listing.stderr.decode('utf-8', errors='replace').strip()}"
        )
    drop = set(skipped)
    entries = bytearray()
    for entry in listing.stdout.split(b"\0"):
        if not entry:
            continue
        meta, _, path = entry.partition(b"\t")
        if path.decode("utf-8", errors="surrogateescape") in drop:
            continue
        fields = meta.split()
        entries += fields[0] + b" " + fields[2] + b"\t" + path + b"\0"
    steps = [
        (["read-tree", "--empty"], None),
        (["update-index", "-z", "--add", "--index-info"], bytes(entries)),
        (["update-ref", "--no-deref", "HEAD", rev] if detach
         else ["symbolic-ref", "HEAD", f"refs/heads/{rev}"], None),
        (["-c", "core.longpaths=true", "checkout-index", "-a", "-f"], None),
    ]
    for args, stdin in steps:
        slow = "checkout-index" in args
        proc = _run(
            ["git", "-C", str(repo), *args],
            input=stdin,
            stdin=subprocess.DEVNULL if stdin is None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            status=f"restoring files into {repo}" if slow else None,
            measure_dir=repo if slow else None,
        )
        if proc.returncode != 0:
            raise SnapshotError(
                f"checkout of '{rev}' failed (rc={proc.returncode})\n"
                f"{proc.stdout.decode('utf-8', errors='replace').strip()}"
            )


def links_written_as_text(repo: Path, rev: str, mismatched: list[str]) -> list[str]:
    """The *mismatched* paths that are symbolic links the checkout could only write as text.

    Without ``core.symlinks`` (Windows outside Developer Mode) git checks a link out
    as a regular file holding its target.  That is a platform that cannot represent
    the entry, the same class as a name Windows cannot hold: the vault is intact and
    the rest of the restore is verified, so it is reported and the restore goes on
    (REVIEW.be01e37 deepseek D1).  Only when git itself decided it cannot make links
    (``core.symlinks`` is false in the clone) and the file holds exactly the blob;
    with symlinks enabled the same mismatch is still a defect.
    """
    if not mismatched:
        return []
    setting = _run(
        ["git", "-C", str(repo), "config", "--bool", "core.symlinks"],
        text=True, encoding="utf-8", errors="replace",
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if setting.stdout.strip() != "false":
        return []
    listing = _run(
        ["git", "-C", str(repo), "ls-tree", "-r", "-z", "--full-tree", rev],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    links: dict[str, str] = {}
    for entry in listing.stdout.split(b"\0"):
        meta, _, path = entry.partition(b"\t")
        fields = meta.split()
        if len(fields) >= 3 and fields[0] == b"120000":
            links[path.decode("utf-8", errors="surrogateescape")] = fields[2].decode("ascii")
    found: list[str] = []
    for name in mismatched:
        sha = links.get(name)
        on_disk = extended_path(repo / name)
        if sha is None or on_disk.is_symlink() or not on_disk.is_file():
            continue
        blob = _run(
            ["git", "-C", str(repo), "cat-file", "blob", sha],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        if blob.returncode == 0 and blob.stdout == on_disk.read_bytes():
            found.append(name)
    return found


def _checkout(repo: Path, rev: str, *, detach: bool = False) -> list[str]:
    """Check *rev* out; return the paths that could not be written (names this OS cannot hold)."""
    if rev.startswith("-"):
        # A remote ref is a file the library writer controls, and a name like
        # "--detach" is a legal one there; handed to git unguarded it parses
        # as the option, and the restore dies with "a branch yet to be born"
        # (REVIEW.sonnet-5.5 E3, reproduced on Windows and Linux).
        raise SnapshotError(
            f"cannot check out {rev!r}: the name reads as a git option. "
            "Restore a differently named branch, or pass a commit id"
        )
    if not detach:
        _ensure_local_branch(repo, rev)
    skipped = _unrepresentable_paths(repo, rev)
    if skipped:
        _checkout_around(repo, rev, skipped, detach=detach)
        return skipped
    args = ["git", "-C", str(repo), "-c", "core.longpaths=true", "checkout", "-f"]
    if detach:
        args.append("--detach")
    args.append(rev)
    proc = _run(
        args,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        status=f"restoring files into {repo}",
        measure_dir=repo,
    )
    if proc.returncode != 0:
        raise SnapshotError(
            f"checkout of '{rev}' failed (rc={proc.returncode})\n{proc.stdout.strip()}"
        )
    return []


def verify_restore(repo: Path, rev: str, skip: "set[str] | None" = None) -> list[str]:
    """Paths whose bytes on disk disagree with the snapshot's blobs.

    Byte-level on purpose, because the two filter-aware checks can both pass a
    *mangled* restore -- measured on a plain ``git clone`` of the vault:

    * ``git status`` compares *through* the attribute and ``core.autocrlf``
      settings, so a checkout that rewrote every LF as CRLF still reports a
      clean tree;
    * plain ``git hash-object`` applies the clean filter, so it re-normalises
      the very difference being looked for, and matches too.

    ``--no-filters`` hashes the bytes as they lie on disk, which is the only one
    of the three that cannot be fooled.  Our own :func:`restore` happens to pin
    ``core.autocrlf=false`` and ``* -text -filter -ident``, so on *that* tree the
    other two agree as well -- but this check must hold for any checkout,
    including one made by hand, so it does not lean on them.

    Every path is hashed in a single ``hash-object --stdin-paths`` process:
    one subprocess per file made a large restore spend its time in process
    start-up (``ls-tree -z`` emits raw, unquoted paths, which is what the
    NUL-separated stdin expects).  Both sides run in *bytes* end to end, so a
    filename that is not valid UTF-8 is hashed as the filename it actually is
    rather than a ``replace``-decoded approximation of it.
    """
    listing = _run(
        ["git", "-C", str(repo), "ls-tree", "-r", "-z", "--full-tree", rev],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if listing.returncode != 0:
        raise SnapshotError(
            f"could not list '{rev}' in {repo} (rc={listing.returncode})\n"
            f"{listing.stderr.decode('utf-8', errors='replace').strip()}"
        )
    paths: list[bytes] = []
    expected: list[bytes] = []
    symlinks: list[str] = []
    #: Blob SHA for *every* entry, symlinks included.  ``expected`` is parallel
    #: to ``paths``, which deliberately excludes symlinks, so a symlink must not
    #: be looked up by its position in that list: doing so compared the link
    #: against an unrelated file's blob, which reported every correctly-restored
    #: link as a mismatch -- and raised IndexError outright when the tree held
    #: nothing but symlinks.  The SHA is held decoded because it is handed to
    #: :func:`_run` as an element of a ``list[str]`` argument vector.
    blob_sha: dict[str, str] = {}
    for entry in listing.stdout.split(b"\0"):
        if not entry:
            continue
        meta, _, path = entry.partition(b"\t")
        fields = meta.split()
        if len(fields) < 3 or fields[1] != b"blob":
            continue
        if skip and path.decode("utf-8", errors="surrogateescape") in skip:
            continue  # a name this OS cannot hold: not restored, and said so
        # A symlink is a blob (mode 120000) holding the link-target
        # string, and the plain hash path cannot verify one: on Windows
        # (core.symlinks=false) git checks it out as a TEXT FILE whose
        # bytes equal the blob, so hash-object would "verify" a file
        # where the source had a link; on POSIX hash-object FOLLOWS the
        # link and hashes the target, so a correct restore would report
        # a spurious mismatch.  Symlinks are verified separately (by
        # reading the link) and never sent through hash-object.
        if fields[0] == b"120000":
            link = path.decode("utf-8", errors="surrogateescape")
            symlinks.append(link)
            blob_sha[link] = fields[2].decode("ascii")
            continue
        paths.append(path)
        expected.append(fields[2])
    if not paths and not symlinks:
        return []
    # --stdin-paths is newline-separated, and git reads a line that starts with
    # a double quote as a C-quoted string -- so a name containing a newline, or
    # starting with `"`, or ending in a carriage return (git's line reader drops it), cannot ride in the batch.  Those few are hashed one at
    # a time, as argv, where no quoting rule applies.
    odd = [
        (path, sha) for path, sha in zip(paths, expected, strict=True)
        if b"\n" in path or path.startswith(b'"') or path.endswith(b"\r")
    ]
    if odd:
        keep = [
            (path, sha) for path, sha in zip(paths, expected, strict=True)
            if not (b"\n" in path or path.startswith(b'"') or path.endswith(b"\r"))
        ]
        paths = [path for path, _ in keep]
        expected = [sha for _, sha in keep]
    odd_mismatched: list[str] = []
    for path, sha in odd:
        # `--` and a path relative to -C: a name starting with `-` is a path.
        one = _run(
            ["git", "-C", str(repo), "hash-object", "--no-filters", "--",
             os.fsdecode(path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if one.returncode != 0 or one.stdout.strip() != sha:
            odd_mismatched.append(path.decode("utf-8", errors="surrogateescape"))

    # Reported after the batch's own mismatches, with the links.
    mismatched_symlinks: list[str] = list(odd_mismatched)
    for link in symlinks:
        link_path = repo / link
        try:
            actual = os.readlink(str(link_path)).encode("utf-8", errors="surrogateescape")
        except (OSError, ValueError):
            # The entry did not come back as a link at all (the Windows
            # text-file case): that is a difference worth naming.
            mismatched_symlinks.append(link)
            continue
        blob = _run(
            ["git", "-C", str(repo), "cat-file", "blob", blob_sha[link]],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if blob.returncode != 0 or not link_text_equal(blob.stdout, actual):
            mismatched_symlinks.append(link)
    if not paths:
        return mismatched_symlinks

    def hash_batch(batch: "list[bytes]") -> "subprocess.CompletedProcess[bytes]":
        return _run(
            ["git", "-C", str(repo), "hash-object", "--no-filters", "--stdin-paths"],
            input=b"\n".join(batch) + b"\n",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            status="verifying restored files (re-hashing every path)",
            # heartbeat-only: this step reads every file and writes nothing, so a
            # stall limit would have no signal to watch.
            stall_limit=None,
        )

    proc = hash_batch(paths)
    absent: list[str] = []
    if proc.returncode != 0:
        # A path that is not there (a folder that ignores case kept the file ``d`` and lost
        # the folder ``D/``) fails the whole batch.  Name those as differences, so a collision
        # is reported as one and the rest is still verified; with every path present the
        # failure is real and raised below (review 9fe723f, gemini C1/E2).
        here = [(path, sha) for path, sha in zip(paths, expected, strict=True)
                if os.path.lexists(extended_path(repo / path.decode("utf-8", errors="surrogateescape")))]
        if len(here) < len(paths):
            there = {path for path, _ in here}
            absent = [path.decode("utf-8", errors="surrogateescape") for path in paths if path not in there]
            paths = [path for path, _ in here]
            expected = [sha for _, sha in here]
            if not paths:
                return absent + mismatched_symlinks
            proc = hash_batch(paths)
    if proc.returncode != 0:
        raise SnapshotError(
            f"could not hash the restored files in {repo} (rc={proc.returncode})\n"
            f"{proc.stderr.decode('utf-8', errors='replace').strip()}"
        )
    hashes = proc.stdout.split()
    if len(hashes) != len(expected):
        # git outputs one hash per input path, in order; a short output means
        # something ate a path, and guessing which would be worse than failing.
        # The path it could not open is named on stderr -- append it, or the
        # count mismatch is all the user gets.
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise SnapshotError(
            f"hash-object returned {len(hashes)} hashes for {len(paths)} "
            f"paths in {repo}"
            + (f"\n{detail}" if detail else "")
        )
    return [
        path.decode("utf-8", errors="surrogateescape")
        for path, expected_sha, actual_sha in zip(paths, expected, hashes, strict=True)
        if actual_sha != expected_sha
    ] + absent + mismatched_symlinks


def _resolve_assumed_branch(clone: Path, assumed: str) -> str:
    """The branch to restore when the user did not name one.

    The assumed name wins when the remote has it.  Otherwise a remote with
    exactly one branch is unambiguous; with several, naming them beats guessing.
    """
    proc = _run(
        ["git", "-C", str(clone), "for-each-ref", "--format=%(refname)", "refs/remotes/origin"],
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    prefix = "refs/remotes/origin/"
    names = [
        line[len(prefix):]
        for line in proc.stdout.splitlines()
        if line.startswith(prefix) and line != prefix + "HEAD"
    ]
    if assumed in names or not names:
        return assumed
    if len(names) == 1:
        print(f"Note: the remote has no branch '{assumed}'; restoring its only branch '{names[0]}'")
        return names[0]
    raise SnapshotError(
        f"the remote has no branch '{assumed}' and holds several: {', '.join(sorted(names))}. "
        f"Choose one with --branch."
    )


def restore(
    remote: str,
    into: Path,
    branch: str,
    ref: str | None,
    verify: bool = False,
    branch_explicit: bool = True,
    allow_low_disk: bool = False,
    payload_sample: int | None = None,
) -> bool:
    """Materialise a snapshot into a new directory; say what a failure leaves behind.

    A run that fails after the clone leaves a partial tree, and the retry then
    stops with "destination is not empty" -- naming nothing about why it is
    not.  The failure says where the partial restore is and what to do: run it
    again when only large files are missing, otherwise delete it first.  It is not
    deleted for the user: a restore that failed its byte check is the evidence
    worth looking at.
    """
    RUN_FACTS.pop("left_out", None)          # of this restore, not of an earlier one in the same process
    if into.exists() and not into.is_dir():
        raise SnapshotError(f"restore destination is not a directory: {into}")
    again = "Once the cause is fixed, run the same command again to continue; what was restored is kept."
    if payload_sample is None and into.is_dir() and pending_restore(into):
        try:
            return continue_restore(remote, into, branch, ref, branch_explicit, allow_low_disk, verify)
        except RestoreRefused:
            raise
        except SnapshotError as exc:
            raise SnapshotError(f"{exc}\n{again}") from exc
    was_empty = not into.exists() or not any(into.iterdir())
    try:
        return _restore(remote, into, branch, ref, verify, branch_explicit, allow_low_disk,
                        payload_sample)
    except SnapshotError as exc:
        if payload_sample is None and pending_restore(into):
            raise SnapshotError(f"{exc}\n{again}") from exc
        if was_empty and into.exists() and any(into.iterdir()):
            raise SnapshotError(
                f"{exc}\nThe partial restore was left in {into} for inspection; "
                "delete it before running the restore again."
            ) from exc
        raise


def _restore(
    remote: str,
    into: Path,
    branch: str,
    ref: str | None,
    verify: bool = False,
    branch_explicit: bool = True,
    allow_low_disk: bool = False,
    payload_sample: int | None = None,
) -> bool:
    """Materialise a snapshot into a new directory, byte-for-byte; True when not every file or name could be.

    ``branch_explicit`` is False when the caller only assumed the default
    branch name.  A restore starts from nothing -- there is no vault here to
    remember a branch from -- so the default may simply be wrong for this
    remote; then the one branch the remote has is used, and several are listed.

    A plain ``git clone`` of the vault is *not* enough on Windows: the clone
    inherits ``core.autocrlf=true`` from Git for Windows' system config, and
    ``info/attributes`` -- which is what makes the vault byte-exact -- is not
    transferred by a clone.  The source's own ``.gitattributes`` *is*
    transferred, so it would re-trigger conversion on checkout.

    So: clone without checking anything out, apply the same byte-exact settings
    to the clone, and only then check out.
    """
    if into.exists() and not into.is_dir():
        raise SnapshotError(f"restore destination is not a directory: {into}")
    if into.exists() and any(into.iterdir()):
        raise SnapshotError(f"restore destination is not empty: {into}")

    # The payload's need is measured before its download (D13); the git half
    # cannot be — the vault's packed size is unknowable before the transfer —
    # so the destination volume gets a fixed headroom floor instead (the
    # review round's deferred item: the drill and the restore filled temp
    # volumes and kept the partial tree).  A full checkout roughly doubles
    # the cloned bytes, hence the generous floor.
    if not allow_low_disk:
        free = _free_bytes_where(into)
        if free is not None and free < _CLONE_FLOOR_BYTES:
            raise SnapshotError(
                f"the volume holding {into} has {human_bytes(free)} of free space; a restore "
                f"needs at least {human_bytes(_CLONE_FLOOR_BYTES)} of headroom before "
                "the clone, and the vault's git size cannot be known before the "
                "transfer (the payload's need is measured separately, below). "
                "--allow-low-disk tries anyway"
            )

    into.parent.mkdir(parents=True, exist_ok=True)
    print(f"cloning {remote} -> {into} (no checkout) ...")
    # stderr is inherited, not captured: a clone of a large vault transfers for
    # hours, and git's "Receiving objects" progress goes to the terminal only
    # when it is not being piped.  The watchdog adds one line per minute on top.
    proc = _run(
        ["git", "-c", "core.longpaths=true", "clone", "--no-checkout", remote, str(into)],
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        status=f"cloning {remote}",
        measure_dir=into / ".git",
    )
    if proc.returncode != 0:
        raise SnapshotError(
            f"clone failed (rc={proc.returncode})\n{proc.stdout.strip()}"
        )

    ensure_byte_exact(into, into / ".git")
    _run(["git", "-C", str(into), "config", _RESTORED_MARK, "true"])

    # A tag or commit needs no branch: demanding one failed the restore of a pin whose branch was
    # gone (review r54).
    pinned = ref is not None and ref != branch and _run(
        ["git", "-C", str(into), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE).returncode == 0
    if not branch_explicit and not pinned:
        branch = _resolve_assumed_branch(into, branch)

    # A --no-checkout clone has no local branch, so a revision like
    # "snapshot~3" cannot resolve until the branch exists locally.  When the
    # requested revision *is* the branch, checking it out materialises both at
    # once; otherwise the branch ref is created without touching the worktree
    # (``git branch``), and only the requested revision is checked out --
    # checking the branch out first would write the whole tree twice.
    target = branch
    verified_rev = branch
    if ref and ref != branch:
        _ensure_local_branch(into, branch)      # for a revision named from it: snapshot~3
        proc = _run(
            ["git", "-C", str(into), "rev-parse", "--verify", f"{ref}^{{commit}}"],
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if proc.returncode != 0:
            raise SnapshotError(
                f"cannot resolve '{ref}' in the vault\n{proc.stderr.strip()}"
            )
        sha = proc.stdout.strip()
        unholdable = _checkout(into, sha, detach=True)
        target = f"{ref} ({sha[:12]})"
        verified_rev = sha
    else:
        unholdable = _checkout(into, branch)
    if unholdable:
        shown = "\n".join(f"  {path}" for path in unholdable[:10])
        more = f"\n  ... and {len(unholdable) - 10} more" if len(unholdable) > 10 else ""
        holder, elsewhere = (
            ("Windows", "Restore on Linux or macOS")
            if os.name == "nt"
            else ("this volume", "Restore onto a Linux or macOS file system (not FAT, exFAT or NTFS)")
        )
        print(
            f"\nWarning: {len(unholdable)} file(s) in this snapshot have names {holder} cannot hold "
            f"and were not restored:\n{shown}{more}\n{elsewhere} to get them; "
            "everything else was restored and is verified below."
        )

    # The snapshot-time warning about embedded repositories is years and
    # machines away by the time someone restores; the restored revision is
    # where the broken directory actually materialises, so repeat it here
    # rather than let the certification below claim byte-exactness for a tree
    # with holes in it.
    restored_gitlinks = find_gitlinks(into / ".git", into, verified_rev)
    if restored_gitlinks:
        print(
            "\nWarning: these paths in the restored tree are embedded git "
            "repositories.  Only\ntheir commit id was recorded at snapshot "
            "time, NOT their contents -- these\ndirectories are empty on "
            "purpose but incomplete as a backup:"
        )
        for path in restored_gitlinks:
            print(f"  {path}")
        print(
            "  Back them up separately, or make them submodules with a "
            "remote that survives."
        )

    # Git stores no timestamps; the record the snapshot wrote (if it wrote one)
    # puts them back.  After the checkout and before the byte check, which
    # reads content only and so is not affected.
    applied, skipped = apply_recorded_mtimes(into)
    if applied or skipped:
        print(f"restored the modification time of {applied} file(s)"
              + (f" ({skipped} could not be set)" if skipped else ""))

    # A restore that differs from the snapshot is not a restore, and the
    # autocrlf class of bug is invisible to `git status` -- so check the bytes.
    mismatched = verify_restore(into, verified_rev, set(unholdable))
    as_text = links_written_as_text(into, verified_rev, mismatched)
    if as_text:
        shown = "\n".join(f"  {path}" for path in as_text[:10])
        more = f"\n  ... and {len(as_text) - 10} more" if len(as_text) > 10 else ""
        print(
            f"\nWarning: {len(as_text)} symbolic link(s) in this snapshot were written as text files "
            f"holding their target, because this machine cannot create links (core.symlinks is "
            f"false):\n{shown}{more}\n{links_as_text_advice()}; "
            "everything else was restored and is verified below."
        )
        mismatched = [path for path in mismatched if path not in set(as_text)]
    names_said: list[str] = []
    mismatched = report_names_not_restored_as_named(
        into, verified_rev, set(unholdable), mismatched, names_said)
    names_differ = bool(names_said)
    if mismatched:
        shown = "\n".join(f"  {path}" for path in mismatched[:20])
        extra = (
            ""
            if len(mismatched) <= 20
            else f"\n  ... and {len(mismatched) - 20} more"
        )
        raise SnapshotError(
            f"{len(mismatched)} restored file(s) do not match the snapshot "
            f"byte-for-byte:\n{shown}{extra}\n"
            f"The blobs in the vault are intact -- this is a defect in the "
            f"checkout, so please report it rather than trusting the restore."
        )

    if verify:
        proc = _run(
            ["git", "-C", str(into), "fsck", "--no-progress", "--no-dangling"],
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        if proc.returncode != 0:
            raise SnapshotError(
                f"git fsck failed in {into} (rc={proc.returncode})\n"
                f"{proc.stdout.strip()}"
            )
        print("git fsck: object store intact")

    if payload_sample is None:
        mark_restore_pending(into, verified_rev, len(unholdable), len(as_text), bool(names_said))
    skipped = restore_payload(remote, into, allow_low_disk=allow_low_disk, sample=payload_sample, rev=verified_rev)
    clear_restore_pending(into)

    files = 0
    for _folder, dirs, names in walk_long(into):
        if ".git" in dirs:
            dirs.remove(".git")      # as ``".git" not in p.parts`` did, at every level
        files += len(names)
    print(f"restored {files} files from {target} into {into}")
    # After a renamed, collided or excluded name the proof covers the files that were
    # written, not the whole snapshot (AA14); unholdable/differing/skipped exit 3.
    partial = bool(unholdable or as_text or names_differ or skipped)
    RUN_FACTS.update({"left_out": True} if unholdable or names_differ or skipped else {})          # not on the disk; a link written as its text is
    print(
        ("verified byte-exact for the files written, against " if partial
         else "verified byte-exact against ") + (
            verified_rev[:12] if re.fullmatch(r"[0-9a-f]{40,64}", verified_rev) else verified_rev)
        + (f" ({len(unholdable)} unrepresentable name(s) excluded)" if unholdable else "")
        + (f" ({len(as_text)} link(s) written as text)" if as_text else "")
        + (f" ({skipped} large file(s) not restored)" if skipped else "")
    )
    return partial


def _remove_tree(path: Path) -> None:
    """``rmtree`` that also removes git's read-only object files on Windows."""
    def writable(func: Any, name: str, _exc: Any) -> None:
        os.chmod(name, stat.S_IWRITE)
        func(name)
    shutil.rmtree(extended_path(path), onerror=writable)


def restore_drill(
    remote: str, branch: str, ref: str | None, sample: int, *, branch_explicit: bool,
    allow_low_disk: bool = False, allow_synced: bool = False,
) -> bool:
    """Restore into a temporary directory, check it, and delete it.

    The point is the answer to "would a restore work today", asked without the
    operator choosing a destination or cleaning up.  Everything a restore checks
    is checked (every file byte-for-byte, ``git fsck``); only the payload is
    sampled, since it is the part that costs hours.  A failure keeps the
    directory (:func:`restore` names it): a restore that failed is the evidence.
    """
    scratch = Path(tempfile.mkdtemp(prefix="grs-drill-"))
    into = scratch / "restore"
    try:
        check_paths_are_unsynced(("drill directory", scratch), allow_synced=allow_synced)
    except SnapshotError:
        _remove_tree(scratch)
        raise
    started = time.monotonic()
    print(f"restore drill: restoring into {into} (removed afterwards)", flush=True)
    partial = restore(remote, into, branch, ref, verify=True, branch_explicit=branch_explicit,
                      allow_low_disk=allow_low_disk, payload_sample=sample)
    seconds = time.monotonic() - started
    _remove_tree(scratch)
    verdict = ("what this machine can hold restores byte-exact, NOT every file or name (see above)" if partial
               else "the snapshot restores byte-exact")
    print(f"restore drill {'finished but NOT complete' if RUN_FACTS.get('left_out') else 'passed'} in {_fmt_elapsed(seconds)}: {verdict}, "
          f"git fsck is clean and every {'downloaded' if partial else 'sampled'} payload file matches its SHA-256", flush=True)
    RUN_FACTS.update(drill_seconds=round(seconds, 1), sample=sample)
    return partial


def drill_sample(text: str) -> int:
    """The payload files a drill fetches: a positive number, or ``all``."""
    if text == "all":
        return sys.maxsize
    if not (text.isascii() and text.isdigit()) or int(text) < 1:
        raise SnapshotError(f"--restore-drill takes a positive number or 'all', not '{text}'")
    return int(text)


def restore_drill_command(args: argparse.Namespace) -> int:
    if not args.remote:
        raise SnapshotError("--restore-drill requires --remote <url>")
    restore_drill(
        args.remote, args.branch or DEFAULT_BRANCH, args.ref, drill_sample(args.restore_drill),
        branch_explicit=bool(args.branch), allow_low_disk=args.allow_low_disk,
        allow_synced=args.allow_synced,
    )
    return EXIT_WARNINGS if RUN_FACTS.get("left_out") else 0
def link_text_equal(blob: bytes, actual: bytes, *, windows: "bool | None" = None) -> bool:
    """Whether a restored link's target is the one the snapshot holds.

    Git for Windows writes the target of a real link with backslashes, and ``os.readlink`` can return a
    long-path prefix; the blob holds the portable ``/`` form.  Read as bytes they differed for every target
    with a separator, and the restore ended "a defect in the checkout" (review c305b0a, fable-S4-4).
    """
    if windows is None:
        windows = os.name == "nt"
    if windows:
        actual = actual.removeprefix(b"\\\\?\\").replace(b"\\", b"/")
        blob = blob.replace(b"\\", b"/")
    return blob == actual



def links_as_text_advice(windows: "bool | None" = None) -> str:
    """What to do about symbolic links a restore could only write as text files.

    On Windows a link needs Developer Mode; on a FAT, exFAT or NTFS volume under Linux or
    macOS the volume itself cannot hold one, and Developer Mode is no advice (ROADMAP Z44).
    """
    if os.name == "nt" if windows is None else windows:
        return "Turn on Developer Mode, or restore on Linux or macOS, to get real links"
    return "Restore onto a Linux or macOS file system (not FAT, exFAT or NTFS) to get real links"


def _volume_keeps_name(folder: Path, name: str) -> bool:
    """Create *name* in *folder* and say whether the folder lists it under exactly that name.

    In bytes, end to end: the question is what the *volume* keeps, not what this process can
    encode.  With an ASCII filesystem encoding (``LC_ALL=C``, ``PYTHONUTF8=0``) a ``str`` path
    holding ``é`` raised ``UnicodeEncodeError`` here, which is not an ``OSError``, and the whole
    restore crashed (found by the locale legs, ROADMAP Z39); and a listing decoded with
    surrogate escapes would never equal the name asked for.
    """
    base = os.fsencode(folder)
    wanted = name.encode("utf-8", errors="surrogateescape")
    try:
        before = set(os.listdir(base))
        os.close(os.open(os.path.join(base, wanted), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except OSError as exc:
        # Only these say "this volume cannot hold this name" (EINVAL on FAT and exFAT for a colon).
        # No space, a quota or a transient I/O error say nothing about the name, and used to set
        # every colon, trailing-dot and non-ASCII file aside as unholdable (review 9fe723f,
        # fable-G7.1); the checkout then reports whatever is really wrong.
        return exc.errno not in _REFUSAL_ERRNOS
    try:
        created = set(os.listdir(base)) - before
    except OSError:
        created = set()
        try:      # the listing failed, so the probe file is removed by the name it was made under
            os.unlink(os.path.join(base, wanted))
        except OSError:
            pass
    # Only a name this probe made: a person's file that landed in the folder between the two
    # listings is not ours to delete (review 8eb416b, glm E1; the project's own rule 7).
    ours = {entry for entry in created if entry.startswith(_NAME_PROBE_PREFIX)}
    for leftover in ours:
        try:
            os.unlink(os.path.join(base, leftover))
        except OSError:
            pass
    # NFC on both sides: HFS+ and ZFS ``formD`` list ``é`` decomposed, and the volume that holds
    # the name must not be judged as one that does not (review 853a7a2, sonnet G7.2).
    return any(_nfc(entry) == _nfc(wanted) for entry in ours)


_REFUSAL_ERRNOS = frozenset({errno.EINVAL, errno.ENOENT, errno.EILSEQ, errno.ENAMETOOLONG})

#: Every probe name starts with this, so only such names are ever deleted.
_NAME_PROBE_PREFIX = b"grs-probe-"


def _nfc(name: "bytes | str") -> str:
    """A listed name as comparable text: UTF-8 decoded without failing, then NFC."""
    text = name.decode("utf-8", errors="surrogateescape") if isinstance(name, bytes) else name
    return unicodedata.normalize("NFC", text)


def _fold(name: str) -> str:
    """The key under which two names are one on a volume that ignores case (and normalises)."""
    return _nfc(name).lower()


def destination_name_problem(into: Path) -> "Callable[[str], str | None] | None":
    """How to judge a name for the volume *into* lives on: a ``name -> reason`` function, or ``None``.

    Windows keeps its fixed rules (:func:`windows_name_problem`).  Elsewhere the folder is
    asked: a FAT or exFAT volume mounted on Linux or macOS refuses a colon, and FAT32
    refuses a trailing space, which stopped a restore at git's first error and left half a
    tree (ROADMAP Z44, measured).  Only the rules the volume enforces are applied; an ext4
    or APFS destination answers "no problem" after three probes and the checkout runs as before.
    """
    if os.name == "nt":
        return windows_name_problem
    return probed_name_problem(into)


def probed_name_problem(into: Path) -> "Callable[[str], str | None] | None":
    """The rules the volume under *into* enforces, found by creating names there."""
    stem = f"grs-probe-{os.getpid()}"
    refuses_chars = not _volume_keeps_name(into, f"{stem}:x")
    keeps_space = _volume_keeps_name(into, f"{stem} ")
    keeps_dot = _volume_keeps_name(into, f"{stem}.")
    # A FAT volume mounted with the default ``iocharset=ascii`` (Debian) refuses every
    # non-ASCII name, which stopped a restore at ``café`` (measured, ROADMAP Z44).
    keeps_non_ascii = _volume_keeps_name(into, f"{stem}é")
    # ext4, xfs, btrfs and tmpfs count 255 *bytes* of a name; NTFS and APFS count characters.  A
    # snapshot made on the second kind can hold 86 Thai letters (258 bytes of UTF-8), and checkout
    # stopped on it with a partial tree (review 134c8af, fable-G7.1).  Found by asking the volume:
    # 200 two-byte characters is 400 bytes and 215 characters.
    counts_bytes = keeps_non_ascii and not _volume_keeps_name(into, f"{stem}{'é' * 200}")
    if not refuses_chars and keeps_space and keeps_dot and keeps_non_ascii and not counts_bytes:
        return None

    def problem(rel: str) -> "str | None":
        for part in rel.split("/"):
            if refuses_chars and re.search(r'[<>:"|?*\\\x00-\x1f]', part):
                return "has a character this volume refuses"
            if not keeps_space and part.endswith(" "):
                return "ends with a space (this volume refuses or drops it)"
            if not keeps_dot and part.endswith("."):
                return "ends with a dot (this volume drops it)"
            if counts_bytes and len(part.encode("utf-8", "surrogateescape")) > 255:
                return "is longer than 255 bytes of UTF-8 (this volume counts bytes, not characters)"
            if not keeps_non_ascii and any(ord(char) > 127 for char in part):
                return "has a character outside ASCII (this volume is mounted without a UTF-8 charset)"
        return None

    return problem


def snapshot_file_names(repo: Path, rev: str) -> list[str]:
    """Every file and link path of *rev* (what a restore is meant to write), as text."""
    listing = _run(
        ["git", "-C", str(repo), "ls-tree", "-r", "-z", "--full-tree", rev],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    names: list[str] = []
    if listing.returncode != 0:
        return names  # the checkout and the byte check report a revision that cannot be read
    for entry in listing.stdout.split(b"\0"):
        meta, _, path = entry.partition(b"\t")
        fields = meta.split()
        if len(fields) >= 3 and fields[1] == b"blob":
            names.append(path.decode("utf-8", errors="surrogateescape"))
    return names


def names_on_disk(repo: Path) -> "set[str] | None":
    """Every file name below *repo* (not ``.git``), as the folder lists it, or ``None``.

    Listed, not opened: opening ``dot.`` on FAT or NTFS finds the file stored as ``dot``,
    which is how a name the volume changed passed the byte check (ROADMAP Z45).
    """
    found: set[str] = set()

    def fail(error: OSError) -> None:
        raise error  # os.walk skips a folder it cannot read; here that would read as "every name is missing"

    if not extended_path(repo).is_dir():      # past 260 characters a plain is_dir answers False
        return None
    # In bytes off Windows, like the probe: a ``str`` walk of a folder holding ``café`` under an
    # ASCII filesystem encoding lists ``caf\udcc3\udca9`` while the snapshot's names are decoded
    # as UTF-8, so every non-ASCII file read as "not written under the name given"
    # (review 853a7a2, sonnet G7.1; the Z39 fix moved the probe and left this listing).
    root: Any = str(repo) if os.name == "nt" else os.fsencode(repo)  # bytes or str: one walk, two types
    git_dir: Any = ".git" if isinstance(root, str) else b".git"
    try:
        # walk_long: with long paths off a plain walk fails at the first folder past 260 characters and
        # the whole check read as "cannot tell" (review dfd2269, gemini-4-hydrogen-2-G1.2, fable-G0.3)
        for folder, dirs, files in walk_long(root, onerror=fail):
            if folder == root and git_dir in dirs:
                dirs.remove(git_dir)
            base = os.path.relpath(folder, root)
            links = [d for d in dirs if _islink(os.path.join(folder, d))]
            for entry in [*files, *links]:
                text = entry.decode("utf-8", errors="surrogateescape") if isinstance(entry, bytes) else entry
                prefix = (base.decode("utf-8", errors="surrogateescape") if isinstance(base, bytes) else base)
                prefix = prefix.replace(os.sep, "/")
                found.add(text if prefix == "." else f"{prefix}/{text}")
    except (OSError, ValueError):
        return None  # a listing that fails says nothing: no false alarm
    return found


def _islink(path: Any) -> bool:
    """``os.path.islink`` that reaches past 260 characters on Windows (a ``str`` path only)."""
    return os.path.islink(extended_path(Path(path)) if isinstance(path, str) else path)


def classify_missing_names(
    expected: "list[str]", on_disk: "set[str]", skip: "set[str] | None" = None
) -> "tuple[list[str], list[str]]":
    """Names the snapshot holds that the folder does not list, as ``(collided, renamed)``.

    *collided*: the same name once case is ignored as another name of the snapshot, so a
    folder that ignores case could keep only one (``README`` beside ``readme``).
    *renamed*: no such twin, so the volume stored it under another name (a trailing dot
    or space dropped).  Compared in NFC, so a volume that lists names decomposed (HFS+)
    does not raise a false alarm; names in *skip* (set aside as unholdable) are not asked about.
    """
    present = {_nfc(name) for name in on_disk}
    skipped = skip or set()
    folded: dict[str, int] = {}
    for name in expected:
        folded[_fold(name)] = folded.get(_fold(name), 0) + 1
    # A folder that ignores case merges ``d/`` and ``D/``: ``d/a.txt`` beside ``D/b.txt`` are both
    # written, into one folder that keeps the first spelling, so the listing shows neither under
    # the other's folder spelling.  That is not a lost name (it read as "a trailing dot or space",
    # review 9fe723f, gemini C1/E2), so a name whose only difference is the case of its folders is
    # counted as present.  A *file* ``d`` beside a folder ``D`` cannot both be written: one wins,
    # and everything of the other is collided.
    def split(name: str) -> "tuple[str, str]":
        folder, _, base = _nfc(name).rpartition("/")
        return folder.lower(), base

    loose = {split(name) for name in on_disk}
    folders: set[str] = set()
    for name in expected:
        parts = _nfc(name).lower().split("/")
        folders.update("/".join(parts[:i]) for i in range(1, len(parts)))
    both = {key for key in folded if key in folders}     # a file and a folder of one folded name

    def clashes(name: str) -> bool:
        parts = _nfc(name).lower().split("/")
        return _fold(name) in both or any("/".join(parts[:i]) in both for i in range(1, len(parts)))

    collided: list[str] = []
    renamed: list[str] = []
    # A volume that treats a composed and a decomposed spelling as one name (APFS, HFS+) writes one file
    # for the pair; both read as present after NFC, so neither was collided and the byte check ended in
    # "defect in the checkout" (fable-S4-8, reproduced on macOS CI).  More expected names of one NFC form
    # than the folder lists of it: all of them are collided.
    listed: dict[str, int] = {}
    for name in on_disk:
        listed[_nfc(name)] = listed.get(_nfc(name), 0) + 1
    wanted: dict[str, int] = {}
    for name in expected:
        if name not in skipped:
            wanted[_nfc(name)] = wanted.get(_nfc(name), 0) + 1
    for name in expected:
        if name in skipped:
            continue
        if _nfc(name) in present:
            if wanted[_nfc(name)] > listed.get(_nfc(name), 0):
                collided.append(name)
            continue
        if folded[_fold(name)] > 1 or clashes(name):
            collided.append(name)
        elif split(name) in loose:
            continue
        else:
            renamed.append(name)
    return collided, renamed


def report_names_not_restored_as_named(
    repo: Path, rev: str, skip: "set[str]", mismatched: list[str],
    said: "list[str] | None" = None,
) -> list[str]:
    """Say which names did not come back as named, and return *mismatched* without the collided ones.

    A collision is a limit of the destination, not a defect of the checkout: the byte
    check named the loser of a pair and told the person to report it (ROADMAP Z45).  Every name
    reported is appended to *said*, so the caller can tell that a name was left out even when
    the byte check never listed it (a case pair with the same bytes, fable-G0.4).
    """
    on_disk = names_on_disk(repo)
    if on_disk is None:
        return mismatched
    collided, renamed = classify_missing_names(snapshot_file_names(repo, rev), on_disk, skip)
    for names, text in (
        (collided, "share a name with another file once upper and lower case are ignored, "
                   "and the folder restored into ignores case, so only one of each pair could be "
                   "written"),
        (renamed, "were not written under the name the snapshot gives them (a trailing dot or "
                  "space is dropped by some volumes); the bytes are intact, under the changed name"),
    ):
        if names:
            if said is not None:
                said.extend(names)
            shown = "\n".join(f"  {name}" for name in names[:10])
            more = f"\n  ... and {len(names) - 10} more" if len(names) > 10 else ""
            print(f"\nWarning: {len(names)} file(s) in this snapshot {text}:\n{shown}{more}\n"
                  "Restore into a folder that keeps names exactly (Linux ext4, or a case-sensitive "
                  "folder) to get them all; everything else was restored and is verified below.")
    # The byte check names the twin that was written *last* (``D/x.txt``), this listing the one
    # that is missing (``d/x.txt``): the exact spelling never matched, so the "defect, please
    # report it" text still printed beside the right warning (review 853a7a2, sonnet G7.3).
    # A pair is judged by its folded name, the key the classifier grouped it under.
    lost = {_fold(name) for name in collided}
    return [path for path in mismatched if _fold(path) not in lost]


def _free_bytes_where(into: Path) -> "int | None":
    """Free bytes on the volume *into* will be created on, or ``None`` when no ancestor answers.

    *into* usually does not exist yet, and ``shutil.disk_usage`` of a missing path raises, so the
    floor was skipped for every normal restore and every drill (review 8eb416b, deepseek G4.1).
    The nearest ancestor that exists is on the same volume the clone will land on.
    """
    probe = into
    while True:
        try:
            return shutil.disk_usage(probe).free
        except OSError:
            if probe.parent == probe:
                return None
            probe = probe.parent


def _ensure_local_branch(repo: Path, branch: str) -> None:
    """Make *branch* a local branch of a ``--no-checkout`` clone, from ``origin/<branch>``.

    A clone has a local branch only for the remote's HEAD; ``git checkout`` makes the others on
    the way, but the name listing that decides what to write runs before it, and ``ls-tree
    <branch>`` fails for a branch that is only ``origin/<branch>``.  A branch that is already
    there, or that no remote branch backs, is left alone: the caller reports what is wrong.
    """
    have = _run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if have.returncode == 0:
        return
    _run(
        ["git", "-C", str(repo), "branch", branch, f"origin/{branch}"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )


def _scratch_history_repo(td: str) -> Path:
    """A bare scratch repository in *td* that git will not run maintenance in.

    ``git fetch`` otherwise may start ``gc --auto`` / ``maintenance`` in the
    background, which races with the directory being removed (seen on Linux and
    macOS as "Directory not empty").
    """
    repo = Path(td) / "history.git"
    made = _run(
        ["git", "init", "-q", "--bare", str(repo)],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if made.returncode != 0:
        raise SnapshotError(f"could not create a scratch repository: {made.stderr.strip()}")
    for key, value in (("gc.auto", "0"), ("maintenance.auto", "false")):
        _run(
            ["git", f"--git-dir={repo}", "config", key, value],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    return repo


def _manifest_paths(repo: Path, cwd: Path, commits: "set[str]") -> "set[str]":
    """Every payload path named by the manifests of *commits* (empty for a snapshot without one)."""
    if not commits:
        return set()
    specs = "".join(f"{c}:{PAYLOAD_MANIFEST}\n" for c in sorted(commits))
    checked = git(repo, None, ["cat-file", "--batch-check"], cwd=cwd, stdin=specs).stdout
    paths: set[str] = set()
    for oid in sorted({line.split()[0] for line in checked.splitlines()
                       if len(line.split()) == 3 and line.split()[1] == "blob"}):
        try:
            data = json.loads(git(repo, None, ["cat-file", "blob", oid], cwd=cwd).stdout)
        except (ValueError, RecursionError):
            raise SnapshotError(
                f"a payload manifest in the history ({oid[:12]}) is unreadable; refusing "
                "to decide what is unreferenced"
            ) from None
        paths.update(item["path"] for item in check_manifest_shape(data, f"the payload manifest {oid[:12]}"))
    return paths


def paths_only_in_older_snapshots(repo: Path, cwd: Path, kept: "set[str]", everything: "set[str]") -> "tuple[str, ...]":
    """Payload paths that some snapshot ``--payload-keep`` leaves out names and no kept one does.

    Their stored versions stop being referenced when the older snapshots go, so retention deletes
    them: a file deleted on purpose long ago, and also one that ``--payload-skip-changing`` has
    kept out of every snapshot since (its only stored version is in an older one; review 9fe723f,
    gemini D1).  Naming the paths turns "N older snapshots become unrestorable" into what it costs.
    """
    return tuple(sorted(_manifest_paths(repo, cwd, everything - kept) - _manifest_paths(repo, cwd, kept)))


def lost_paths_line(paths: "tuple[str, ...]") -> str:
    """The sentence ``--payload-gc --payload-keep`` prints about *paths* (empty when there are none)."""
    if not paths:
        return "no payload path is held only by the older snapshots"
    shown = ", ".join(paths[:5]) + (f" (+{len(paths) - 5} more)" if len(paths) > 5 else "")
    return (f"{len(paths)} payload path(s) are in no kept snapshot, so their last stored version "
            f"goes with the older ones: {shown}.  A file deleted long ago is among them, and so "
            "is one that --payload-skip-changing has left out of every snapshot since")


def drop_changed_files(
    client: Any, rid: str, server_url: str | None, base: str, source: Path,
    todo: dict[str, dict[str, Any]], jobs: int | None, manifest: dict[str, Any], left_out: list[str],
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """Take the files that changed during the upload out of *manifest*; ``(all left out, by_sha)``.

    The file chosen to upload an object may be the one that changed while another file of the same
    content stays in the manifest: that object was never uploaded, and the manifest named it (review
    c305b0a, gemini-S3-1).  It is uploaded again from the other file, until none is left out.
    """
    every_left_out = list(left_out)
    pending = todo
    while True:
        dropped = set(every_left_out)
        manifest["files"] = [item for item in manifest["files"] if item["path"] not in dropped]
        by_sha: dict[str, dict[str, Any]] = {}
        for item in sorted(manifest["files"], key=lambda e: e["path"]):
            by_sha.setdefault(item["sha256"], item)
        left_shas = {item["sha256"] for item in pending.values() if item["path"] in set(left_out)}
        pending = {sha: by_sha[sha] for sha in left_shas if sha in by_sha}
        if not pending:
            return every_left_out, by_sha
        left_out = _upload_all(client, rid, server_url, base, source, pending, jobs, True)
        every_left_out += left_out
        if not left_out:
            return every_left_out, by_sha


def _not_only_behind(repo: Path, td: str, tips: dict[str, str], refs: list[str]) -> list[str]:
    """*refs* without the vault branches that are only behind the remote's: retention there may rightly have removed what an old tip needed."""
    if not tips:
        return refs
    mine = git(repo, None, ["for-each-ref", "--format=%(objectname)", "refs/remotes/local/"], cwd=Path(td)).stdout.split()
    theirs = set(tips.values())
    on_remote = set(git(repo, None, ["rev-list", "--stdin"], cwd=Path(td), stdin="".join(f"{oid}\n" for oid in sorted(theirs))).stdout.split())
    behind = {oid for oid in mine if oid in on_remote and oid not in theirs}
    return [ref for ref in refs if ref not in behind]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="git-seafile-snapshot",
        description=(
            "Snapshot a working tree (gitignored files included) into a separate "
            "vault repository and push it to Seafile. The source directory is "
            "never modified.\n\n"
            "Every option has a default, so a bare run works: the source is the "
            "current directory, the vault is '<source>-vault' beside it, and the "
            "remote, branch and exclusions are remembered in the vault after the "
            "first run. An explicit flag always wins, and is written back to the "
            "vault for next time."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "defaults, in the order they are tried:\n"
            "  1. the flag you passed\n"
            "  2. what the vault remembered from its last run\n"
            "  3. the source repository (a seafile:// remote names the vault's\n"
            "     destination: seafile://code/app -> seafile://code/app-vault)\n"
            "  4. the current directory (--source) / '<source>-vault' (--vault)\n"
            "     (inside a git repository, the repository root: a snapshot is of the\n"
            "     whole repository, and --source naming a subfolder is refused)\n"
            "\nrecommended exclusions (never applied silently -- this is what\n"
            "--default-excludes adds):\n  "
            + " ".join(f"--exclude '{p}'" for p in RECOMMENDED_EXCLUDES)
            + "\n  plus each Python virtualenv found (a directory holding pyvenv.cfg)"
            "\n\nA pattern with no slash matches that name at ANY depth, so\n"
            "--exclude node_modules also drops packages/*/node_modules.\n"
            "Quote wildcards so your own shell does not expand them first.\n"
            + PAYLOAD_EPILOG
            + "\nNote: neither the source nor the vault may live inside a\n"
            "Seafile-synced folder -- the sync client rewrites files underneath\n"
            "it and competes with git for every path. Checked at startup.\n"
            "The guard lets a synced path through when that library's auto sync\n"
            "is disabled or seafile-ignore.txt covers it; --allow-synced\n"
            "overrides the refusal entirely.\n"
            "\nlong steps (staging large trees, first pushes of large vaults,\n"
            "restores) print one status line to stderr every minute while they\n"
            "run; push and clone also stream git's own progress live.  A step\n"
            "with no measurable progress for 30 minutes is killed as stalled.\n"
            "The remote helper auto-compacts a busy vault after each push --\n"
            "that runs inside the push step and shows up under its status lines.\n"
            "\ngit reads `git seafile-snapshot --help` itself and looks for a man page: ask for\n"
            "this text with `git seafile-snapshot help` or `-h`.\n"
        ),
    )
    sections = HelpSections(parser)
    parser.add_argument(
        "source_positional",
        nargs="?",
        type=Path,
        default=None,
        metavar="SOURCE",
        help="directory to snapshot (same as --source, so "
        "'seafile_snapshot.py C:/code/app' works)",
    )
    sections.add_argument(
        "--source",
        type=Path,
        default=None,
        help="directory to snapshot (default: the current directory)",
    )
    sections.add_argument(
        "--vault",
        type=Path,
        default=None,
        help="vault repository location (default: '<source>-vault' beside the "
        "source)",
    )
    sections.add_argument(
        "--branch",
        default=None,
        help=f"branch in the vault holding snapshots "
        f"(default: remembered, else {DEFAULT_BRANCH})",
    )
    sections.add_argument(
        "--remote",
        default=None,
        help="Seafile remote URL to push to, e.g. seafile://code/myproject-vault "
        "(default: remembered, else derived from the source's own seafile:// "
        "remote; pass --no-push to snapshot locally instead)",
    )
    sections.add_argument(
        "--code-remote",
        default=None,
        help="also run a normal 'git push <name>' in the source repo first "
        "(default: remembered, else the code repo is not pushed)",
    )
    sections.add_argument(
        "--exclude",
        action="append",
        default=None,
        metavar="PATTERN",
        help="path matching this glob is left out of the snapshot (repeatable; "
        "default: remembered, else nothing is excluded)",
    )
    sections.add_argument(
        "--default-excludes",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="add the recommended exclusions on top of any --exclude "
        f"({', '.join(RECOMMENDED_EXCLUDES)}) and any Python virtualenv (a "
        "directory holding a pyvenv.cfg, whatever its name). build, dist and venv are left out "
        "only where git ignores everything in them (outside a repository: a project file beside them), "
        "and the run names what was left out; remembered as a choice. Not on by default: a snapshot is "
        "a backup, and silently dropping files is how a backup fails at the one "
        "moment it mattered",
    )
    sections.add_argument(
        "--no-push",
        action="store_true",
        help="this run pushes nothing -- neither the vault nor the code repo "
        "-- and leaves the vault's remembered remote alone, so a one-off "
        "local run does not unhook a scheduled job",
    )
    sections.add_argument("--message", default=None, help="snapshot commit message")
    sections.add_argument(
        "--restore",
        action="store_true",
        help="restore a snapshot instead of taking one (needs --remote and "
        "--into); byte-exact, unlike a plain git clone",
    )
    sections.add_argument(
        "--into",
        type=Path,
        default=None,
        help="destination directory for --restore",
    )
    sections.add_argument(
        "--ref",
        default=None,
        help=f"snapshot to restore (default: the vault branch, "
        f"{DEFAULT_BRANCH}); any revision works, e.g. 'snapshot~3' to roll back",
    )
    sections.add_argument(
        "--dry-run",
        action="store_true",
        help="build the snapshot but do not move the branch or push "
        "(the vault is still initialised if missing, so its location and "
        "config can be inspected; the remote is still fetched, so the diff is "
        "shown against the real base). It is a full run up to the commit: the "
        "git-bound part of the tree is staged into the vault, so it takes the "
        "time and disk a real run would, and it uploads nothing",
    )
    sections.add_argument(
        "--reset-to-remote",
        action="store_true",
        help="if the local vault and the remote have diverged, discard the "
        "local-only snapshots and continue from the remote chain instead of "
        "refusing",
    )
    sections.add_argument(
        "--allow-shared-remote",
        action="store_true",
        help="permit --remote to be a URL the source repository already uses. "
        "The snapshot holds the files .gitignore keeps out of the code "
        "repository, so this publishes them; refused by default",
    )
    sections.add_argument(
        "--allow-synced",
        action="store_true",
        help="proceed even when the source or vault (or a restore destination) "
        "is inside a Seafile-synced library. The guard already lets this through "
        "when that library's auto sync is disabled or the path is covered by its "
        "seafile-ignore.txt; this overrides every remaining refusal and puts the "
        "risk of the client rewriting files under Git on you",
    )
    sections.add_argument(
        "--allow-low-disk",
        action="store_true",
        help="stage even when the estimate says the vault's volume cannot hold "
        "the tree. The estimate is an upper bound (tree size, scaled by the "
        "sampled compressibility, minus what the vault already stores); this "
        "is for data you know is more compressible than the sample suggests. "
        "With --restore: download a payload that does not appear to fit",
    )
    add_payload_groups(parser)
    add_mtimes_arguments(sections)
    add_status_arguments(sections)
    sections.add_argument(
        "--verify",
        action="store_true",
        help="with --restore, also run 'git fsck' on the clone. Byte-exactness "
        "is checked on every restore regardless",
    )
    sections.add_argument(
        "--restore-drill",
        nargs="?",
        const="10",
        default=None,
        metavar="N",
        help="prove the newest snapshot of --remote restores: clone it into a "
        "temporary directory, check every file byte-for-byte and run git fsck, "
        "download N randomly chosen payload files (default 10) and check their "
        "SHA-256, then delete the directory. Needs the disk for the whole vault "
        "(set TMP or TMPDIR to use a bigger volume); --ref drills an older snapshot",
    )
    sections.add_argument(
        "--json",
        action="store_true",
        help="write one JSON document to stdout (status, exit_code, warnings, error, "
        "result) and move the human text to stderr; for scheduled runs",
    )
    sections.add_argument(
        "--exit-warnings",
        action="store_true",
        help="exit 3 instead of 0 when the run completed but printed a Warning:",
    )
    sections.add_argument(
        "--no-object-compression",
        action="store_true",
        help=        "disable deflation for newly written vault objects "
        "(repo-local core.compression=0, stored at full size). For trees "
        "dominated by already-"
        "compressed payloads -- zip/SAFE archives, images, video -- deflation "
        "saves nothing and costs 2-3x the staging time; this flag removes it. "
        "For compressible text-heavy trees it trades some vault size for speed",
    )
    sections.add_argument(
        "--maintain",
        action="store_true",
        help="local vault housekeeping instead of a snapshot: by default just "
        "reports on the object store; with --full-repack it consolidates the "
        "whole store into one packfile and prunes unreachable objects. Never "
        "touches the source tree or any remote",
    )
    sections.add_argument(
        "--full-repack",
        action="store_true",
        help="with --maintain, run a one-shot full repack + prune of the entire "
        "object store. Ordinary snapshot runs already pack the loose tier "
        "incrementally before each push (once it passes roughly 256 MiB); "
        "use this after large deletions to reclaim space",
    )
    sections.add_argument(
        "--no-embedded-repos",
        action="store_true",
        help="record a nested git repository (a directory with its own .git) only as "
        "its commit id, as 0.9.0 did, instead of capturing its files",
    )
    sections.add_argument(
        "--rebuild-index",
        action="store_true",
        help="drop the vault's index before staging, so every git-stored file is read and "
        "hashed again. The git-side counterpart of --payload-rehash: an edit that left size "
        "and timestamp untouched (a memory-mapped writer on Windows, a volume with no change "
        "time) is invisible to the stat cache, and this is the audit that re-reads the bytes",
    )
    sections.add_argument(
        "--no-repack",
        action="store_true",
        help="skip the automatic incremental repack that runs before a push",
    )
    return parser.parse_args(argv)

#: Directory names a first interactive run offers to leave out: the ones
#: ``--default-excludes`` would add that are directories (``*.pyc`` is a file glob).
_OFFERED_DIRECTORY_NAMES = frozenset(
    p for p in RECOMMENDED_EXCLUDES if not any(ch in p for ch in "*?[")
)

#: Names that are reproducible output in one project and source in another
#: (``src/build/make.py``, a ``dist`` of hand-signed releases, a package called
#: ``venv``).  ``--default-excludes`` decides these one directory at a time.
_AMBIGUOUS_NAMES = frozenset({"build", "dist", "venv"})

#: Outside a git repository a directory of this kind is build output only when it
#: sits beside a file that says a build produces it.
_PROJECT_MARKERS = (
    "pyproject.toml", "setup.py", "setup.cfg", "package.json", "CMakeLists.txt",
    "Makefile", "Cargo.toml", "pom.xml", "build.gradle", "go.mod",
)


def ambiguous_directories(source: Path) -> list[str]:
    """Directories under *source* named like an ambiguous recommended exclude, as ``a/b`` paths."""
    found: list[str] = []
    root = str(source)
    for dirpath, dirnames, _files in walk_long(root):
        rel = os.path.relpath(dirpath, root).replace(os.sep, "/")
        keep = []
        for name in dirnames:
            if name in (".git", "node_modules", "__pycache__"):
                continue
            if name in _AMBIGUOUS_NAMES:
                found.append(name if rel == "." else f"{rel}/{name}")
                continue
            keep.append(name)
        dirnames[:] = keep
    return sorted(found)


def is_reproducible_directory(source: Path, rel: str) -> bool:
    """Whether *rel* is output that can be rebuilt, so leaving it out loses nothing.

    In a git repository: git has nothing to commit under it -- nothing tracked and
    nothing untracked that is not ignored.  A ``build/`` that holds a committed
    script, or new source the user has not committed yet, is not.  Outside a
    repository git cannot say, so a project file must sit beside it.  Cannot tell
    means no: the directory is captured and named (REVIEW.be01e37 sonnet D1).
    """
    parts = rel.split("/")[:-1]
    if any((source.joinpath(*parts[:i]) / ".git").exists() for i in range(1, len(parts) + 1)):
        return False    # inside an embedded repository the outer one is silent: cannot tell (c305b0a fable-S4-1)
    if (source / ".git").exists():
        proc = _run(
            ["git", "--literal-pathspecs", "-C", str(source), "ls-files", "-z", "-c", "-o",
             "--exclude-standard", "--", rel],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        return proc.returncode == 0 and not proc.stdout.strip(b"\0")
    parent = source / rel.rpartition("/")[0]
    return any((parent / marker).is_file() for marker in _PROJECT_MARKERS)


#: Measuring the candidates must not make the prompt the slow part of a first run.
_MEASURE_SECONDS = 5.0


def _directory_bytes(path: str, deadline: float) -> int | None:
    """Bytes under *path*, or None when the deadline passed before the walk finished."""
    total = 0
    stack = [path]
    while stack:
        if time.monotonic() > deadline:
            return None
        try:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def reproducible_candidates(source: Path) -> list[tuple[str, int | None]]:
    """``(path, bytes)`` of each directory a first run would offer to leave out.

    Directories named like the recommended excludes and every Python virtualenv,
    except any holding a file the source's own repository tracks (``build`` also
    names ``tools/build/make.py``, and committed source is never offered).  The
    walk does not descend into a candidate or into ``.git``.  Bytes is None when
    the measurement ran out of time.
    """
    tracked = source_tracked_paths(source)
    deadline = time.monotonic() + _MEASURE_SECONDS
    found: list[tuple[str, int | None]] = []
    root = str(source)
    for dirpath, dirnames, filenames in walk_long(root):
        rel = os.path.relpath(dirpath, root).replace(os.sep, "/")
        if rel != "." and ("pyvenv.cfg" in filenames or os.path.basename(dirpath) in _OFFERED_DIRECTORY_NAMES):
            if (not any(path.startswith(rel + "/") for path in tracked)
                    and (os.path.basename(dirpath) not in _AMBIGUOUS_NAMES
                         or "pyvenv.cfg" in filenames
                         or is_reproducible_directory(source, rel))):
                found.append((rel, _directory_bytes(dirpath, deadline)))
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if d != ".git"]
    return sorted(found)


def offer_default_excludes(
    args: argparse.Namespace,
    source: Path,
    vault: Path,
    remembered: Mapping[str, Any],
    *,
    interactive: bool | None = None,
    ask: Callable[[str], str] = input,
) -> None:
    """On a person's first run, ask whether to leave out reproducible directories.

    ``--default-excludes`` is off by default on purpose -- a backup that quietly
    omits a file is the failure that cannot be forgiven -- but "captures a 2 GiB
    ``node_modules`` and says so afterwards" is a poor first impression.  Asked
    out loud, the omission is not quiet.  Only a first run (no vault yet), at a
    terminal, with no exclusion typed or remembered, and not a scheduled job
    (``--json`` / ``--exit-warnings``): a default must never change a run that
    worked.  A yes sets ``--default-excludes``, whose own rules (tracked files
    kept, virtualenvs found by ``pyvenv.cfg``, remembered by the vault) then apply.
    """
    if (args.default_excludes is not None or args.exclude is not None
            or remembered.get("exclude") or remembered.get("default_excludes")):
        return
    if (vault / ".git").exists() or args.maintain or args.status or args.dry_run or args.no_push or args.json or args.exit_warnings:
        return
    if interactive is None:
        interactive = sys.stdin.isatty() and sys.stdout.isatty()
    if not interactive:
        return
    candidates = reproducible_candidates(source)
    if not candidates:
        return
    print("These directories look reproducible and are usually not worth backing up:")
    for rel, size in candidates[:12]:
        print(f"  {rel}  ({human_bytes(size) if size is not None else 'size not measured'})")
    if len(candidates) > 12:
        print(f"  ... and {len(candidates) - 12} more")
    try:
        answer = ask("Leave them out of this and later snapshots? [Y/n] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        answer = "n"
    if answer in ("", "y", "yes"):
        args.default_excludes = True
        print("Leaving them out; the vault remembers this. Name --exclude yourself to change the list.")
    else:
        print("Capturing everything. Pass --default-excludes on a later run to leave them out.")


_SECRETS_KEY = "snapshot.secretsseen"
#: Where a --no-push run remembers what it warned about: a file beside the config,
#: not the config, which a --no-push run does not change (SNAPSHOT section 4).
_SECRETS_LOCAL_FILE = "seafile-snapshot-secrets-seen"


def warn_about_secrets(
    git_dir: Path, work_tree: Path, secrets: list[str], *, remember: bool, local: bool = False
) -> None:
    """Warn that captured paths look like credentials -- when that set is news.

    The warning is a decision point: the first push is the last moment to pick
    a library only you can read.  Said on every run it stopped being news, and
    it made ``--exit-warnings`` exit 3 for ever on any tree with a ``.env``, so
    a scheduled job could no longer tell "something is wrong" from "as before".
    The vault remembers a digest of the paths it last warned about and warns
    again when the set changes; a dry run never writes the digest.

    A ``--no-push`` run (*local*) keeps its own digest, in a file: it is warned
    once like any other run, but what it saw does not silence the first push --
    the decision the warning is for (review 06cc623, gemini G4.1a: a key file
    first seen locally was never warned about on the way to the server).
    """
    digest = hashlib.sha256("\n".join(sorted(secrets)).encode("utf-8", "surrogateescape")).hexdigest()
    local_file = git_dir / _SECRETS_LOCAL_FILE
    if local:
        try:
            seen = local_file.read_text(encoding="ascii").strip()
        except (OSError, ValueError):
            seen = ""
    else:
        seen = _read_config_key(git_dir, _SECRETS_KEY)
    if digest == seen:
        return
    if secrets:
        print(
            f"\nWarning: {len(secrets)} captured path(s) look like "
            f"credentials.  Git history is\npermanent -- push this vault "
            f"only to a library only you can read:"
        )
        for path in secrets[:20]:
            print(f"  {path}")
        if len(secrets) > 20:
            print(f"  ... and {len(secrets) - 20} more")
    if remember and local:
        try:
            local_file.write_text(digest + "\n", encoding="ascii")
        except OSError:
            pass   # the warning is said again next time: the safe side
    elif remember:
        git(git_dir, work_tree, ["config", _SECRETS_KEY, digest], cwd=work_tree, check=False)


def default_vault_for(source: Path) -> Path:
    """Where the vault lives when ``--vault`` is not given.

    Beside the source, as a sibling: ``/code/myproject`` -> ``/code/myproject-vault``.
    Predictable, easy to find, and inspectable with plain ``git`` -- a vault the
    user cannot locate is a vault they will not trust.
    """
    if not source.name:
        raise SnapshotError(f"{source} has no parent to put a vault beside: pass --vault <directory>")
    return source.with_name(source.name + "-vault")


def matched_synced_libraries(path: Path) -> list[dict]:
    """The desktop client's synced libraries whose worktree contains ``path``.

    One dict per containing library, carrying the facts a safety decision needs:
    its name and worktree, whether auto sync is enabled for it (a disable is
    persisted in repo.db as RepoProperty 'auto-sync' = 'false', so this survives
    client restarts -- unlike the global pause, which lives only in the daemon's
    memory), and which seafile-ignore.txt rule covers ``path`` relative to that
    worktree, if any.

    An empty list means "not under a synced folder" -- including when the check
    itself could not run.  Read failures (a corrupt repo.db, an import problem)
    mean "cannot tell", and callers treat empty as safe, so the failure is
    announced on stderr first: silently answering "safe" for a state nobody
    verified is the one thing a fail-closed tool must not do -- the same
    reasoning as safety.check_preflight_safety's transient-failure warning.
    """
    target = path.resolve()
    try:
        import git_remote_seafile.safety as _safety  # sys.path set above
        libraries = _safety.discover_local_synced_libraries()
    except Exception as ex:
        print(
            f"Warning: could not check for Seafile-synced folders ({ex}); "
            "treating the destination as not synced, so the guard could not run. "
            "Check the path is not inside a synced library.",
            file=sys.stderr,
        )
        sys.stderr.flush()
        return []
    matched: list[dict] = []
    for lib in libraries:
        worktree = lib.get("worktree")
        if worktree is None:
            continue
        # Case-insensitive on Windows, identity on POSIX: a library synced to
        # C:\Users\me\Seafile and a vault path spelled c:\users\me\seafile\vault
        # are one directory, and a literal comparison would let the vault
        # escape the guard -- which for the vault is the only guard there is.
        rel = _safety.safe_relative_to(target, Path(worktree))
        if rel is None:
            continue
        # read_seafile_ignore_rules announces an unreadable file on stderr and
        # returns [] for it, so a missing *or* broken ignore file yields no rule:
        # when in doubt the path counts as one the client would touch, and the
        # refusal stands.
        rules = _safety.read_seafile_ignore_rules(Path(worktree))
        matched.append({
            "name": lib.get("name", worktree),
            "worktree": Path(worktree),
            "auto_sync": lib.get("auto_sync", True),
            "ignore_rule": _safety.covering_ignore_rule(rel.as_posix(), rules),
        })
    return matched


def check_paths_are_unsynced(*paths: tuple[str, Path], allow_synced: bool = False) -> None:
    """Refuse to snapshot a source, or write a vault, inside a synced library.

    This is the tool's own version of the helper's Trap 1/Trap 2 guard, and the
    reason it exists is the same: the Seafile client rewrites files underneath
    whatever lives in a synced folder, and it fights Git for control of every
    path Git touches.  The helper cannot see the vault (it is told about the
    *source* via ``GIT_WORK_TREE`` and nothing else), so for the vault this check
    is the only line of defence.

    A containing library is harmless -- and let through with a note on stderr
    saying exactly why -- when its auto sync is disabled (the daemon then
    un-watches that worktree) or the path is covered by that library's
    seafile-ignore.txt (the client never touches it).  Re-enabling auto sync or
    removing the rule makes this guard refuse again.  ``allow_synced`` skips the
    refusal outright; it is the escape hatch for everything else and puts the
    risk on the person passing it, like --allow-shared-remote does.
    """
    for label, path in paths:
        matched = matched_synced_libraries(path)
        if not matched:
            continue

        live = [m for m in matched
                if m["auto_sync"] and m["ignore_rule"] is None]
        names = ", ".join(str(m["name"]) for m in matched)

        if allow_synced:
            print(
                f"Warning: --allow-synced overrides the synced-folder guard for "
                f"{label} ({path}); library {names} can still rewrite files under it",
                file=sys.stderr,
            )
            sys.stderr.flush()
            continue

        if not live:
            for m in matched:
                reason = (f"covered by seafile-ignore.txt rule {m['ignore_rule']!r}"
                          if m["auto_sync"] else "its auto sync is disabled")
                print(
                    f"Note: {label} ({path}) is inside synced library "
                    f"{m['name']} ({m['worktree']}), but the client will not touch it: "
                    f"{reason}. Re-enabling auto sync, or removing that ignore rule, "
                    f"makes this guard refuse again.",
                    file=sys.stderr,
                )
            sys.stderr.flush()
            continue

        raise SnapshotError(
            f"{label} is inside a Seafile-synced library ({names}):\n  {path}\n"
            f"The sync client rewrites files underneath it and competes with "
            f"Git for every path, which is the exact problem this tool "
            f"exists to avoid.\n"
            f"Move it outside the synced folder -- e.g. under C:/code/ -- or "
            f"sync that library with 'auto sync' disabled; pass --allow-synced "
            f"to take responsibility for the risk instead."
        )


#: stale ``.git`` pointers already warned about, so that one is said once a run
_STALE_POINTERS_SAID: set[str] = set()


def _mode_at(path: Path) -> int:
    """``st_mode`` of *path*, 0 when nothing is there.  Anything else raises: ``Path.is_file`` answers False for it on Python 3.14,
    and "cannot look" is not "nothing there"."""
    try:
        if os.name == "nt":          # the long-path form takes ".." literally, so it goes first
            path = extended_path(Path(os.path.abspath(path)))
        return os.stat(extended_path(path)).st_mode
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
def drill_conflicts(args: argparse.Namespace) -> list[str]:
    """What cannot go with ``--restore-drill``: it restores, into a directory it picks."""
    if args.restore_drill is None:
        return []
    problems = [
        f"{flag} does not apply to --restore-drill"
        for flag, value in (
            ("--restore", args.restore), ("--maintain", args.maintain), ("--into", args.into),
            ("--verify", args.verify), ("--vault", args.vault), ("--dry-run", args.dry_run),
            ("--message", args.message), ("--code-remote", args.code_remote),
            ("--exclude", args.exclude), ("--default-excludes", args.default_excludes),
            ("--no-push", args.no_push), ("--source", args.source),
            ("SOURCE (positional)", args.source_positional),
            ("--payload-verify", args.payload_verify is not None),
            ("--payload-gc", args.payload_gc), ("--payload-view", args.payload_view is not None),
            ("--rebuild-index", args.rebuild_index),
            # Snapshot-run settings a drill never reads (gemini-4-hydrogen-2-E3).
            ("--reset-to-remote", args.reset_to_remote),
            ("--allow-shared-remote", args.allow_shared_remote),
            ("--no-repack", args.no_repack),
            ("--no-object-compression", args.no_object_compression),
            ("--payload-min-size", args.payload_min_size is not None),
            ("--payload-rehash", args.payload_rehash),
            ("--record-mtimes", args.record_mtimes), ("--no-record-mtimes", args.no_record_mtimes),
        )
        if value
    ]
    try:
        drill_sample(args.restore_drill)
    except SnapshotError as exc:
        problems.append(str(exc))
    return problems


def literal_exclude(path: str) -> str:
    """A directory found by looking at the source, as an exclude pattern that matches only itself.

    Excludes are fnmatch patterns; ``a[1]/build`` as one would also remove a tracked ``a1/build/tool.py``
    (review c305b0a, fable-S4-2).  ``[`` ``*`` ``?`` become one-character classes, and the result is
    anchored: a ``build`` found at the root is not every ``build`` (review r55).
    """
    return AnchoredExclude("".join(f"[{ch}]" if ch in "*?[" else ch for ch in path))


def ignored_option_warnings(args: argparse.Namespace) -> list[str]:
    """Options this mode accepts and never reads: warned about in 0.10.x, refused from 0.11.

    Found by reading what each mode's code path uses (review c305b0a: fable-S3-8, S4-13, gemini-S3-6, S4-3).
    Refusing at once would break a script that has passed one for years, so ``Warning:`` first (UPGRADING).
    A snapshot run reads every option, so it has no row here.
    """
    given: tuple[tuple[str, Any], ...]
    if args.restore_drill is not None:
        given = (
            ("--payload-jobs", args.payload_jobs is not None), ("--no-payload", args.no_payload),
            ("--payload-auto-ratio", args.payload_auto_ratio is not None),
            ("--payload-skip-changing", args.payload_skip_changing),
            ("--payload-report-days", args.payload_report_days is not None),
        )
    elif args.restore and not args.maintain:
        # A restore downloads payload objects one at a time; the job count tunes only an upload.
        given = (("--payload-jobs", args.payload_jobs is not None),)
    elif args.status:
        given = (
            ("--message", args.message), ("--allow-low-disk", args.allow_low_disk),
            ("--payload-report-days", args.payload_report_days is not None),
        )
    elif args.maintain:
        given = (
            ("--remote", args.remote), ("--branch", args.branch), ("--allow-low-disk", args.allow_low_disk),
            ("--payload-jobs", args.payload_jobs is not None),
        )
    elif args.payload_gc or args.payload_verify is not None:
        given = (
            ("--source", args.source), ("--branch", args.branch), ("--code-remote", args.code_remote),
            ("--default-excludes", args.default_excludes is not None), ("--message", args.message),
            ("--reset-to-remote", args.reset_to_remote), ("--no-repack", args.no_repack),
            ("--no-object-compression", args.no_object_compression), ("--rebuild-index", args.rebuild_index),
        )
    elif args.payload_view is not None:
        given = (
            ("--source", args.source), ("--branch", args.branch), ("--code-remote", args.code_remote),
            ("--exclude", args.exclude), ("--default-excludes", args.default_excludes is not None),
            ("--message", args.message), ("--reset-to-remote", args.reset_to_remote),
            ("--no-repack", args.no_repack), ("--no-object-compression", args.no_object_compression),
            ("--rebuild-index", args.rebuild_index), ("--allow-low-disk", args.allow_low_disk),
            ("--payload-jobs", args.payload_jobs is not None), ("--payload-rehash", args.payload_rehash),
            ("--payload-skip-changing", args.payload_skip_changing),
            ("--payload-report-days", args.payload_report_days is not None),
        )
    elif args.no_push:
        # A snapshot kept local uploads no payload object and re-checks none, so what only tunes that is dead weight.
        given = (
            ("--payload-jobs", args.payload_jobs is not None),
            ("--payload-auto-ratio", args.payload_auto_ratio is not None),
            ("--payload-skip-changing", args.payload_skip_changing), ("--payload-rehash", args.payload_rehash),
        )
    else:
        return []
    return [flag for flag, value in given if value]


def mode_name(args: argparse.Namespace) -> str:
    if args.payload_gc:
        return "--payload-gc"
    if args.payload_verify is not None:
        return "--payload-verify"
    if args.payload_view is not None:
        return "--payload-view"
    if args.restore and not args.maintain and args.restore_drill is None and not args.status:
        return "--restore"
    if args.restore_drill is None and not args.status and not args.maintain:
        return "--no-push"
    return "--restore-drill" if args.restore_drill is not None else "--status" if args.status else "--maintain"


def validate_args(args: argparse.Namespace) -> None:
    """Reject combinations that would otherwise be silently ignored.

    Each of these is a flag that does nothing where it is passed, which is worse
    than a wrong answer: the user believes they asked for something and gets no
    signal either way.  ``--ref`` without ``--restore`` is the sharpest -- a run
    meant to restore an *old* snapshot quietly takes a *new* one instead.
    """
    problems: list[str] = (
        payload_gc_conflicts(args) + payload_conflicts(args) + payload_view_conflicts(args)
        + mtimes_conflicts(args) + status_conflicts(args)
    )

    problems += drill_conflicts(args)
    # Missing operands are a wrong command line too: exit 2, not the 1 of a failed run (fable-E3).
    if args.restore and not args.maintain:
        if not args.remote:
            problems.append("--restore requires --remote <url>")
        if not args.into:
            problems.append("--restore requires --into <directory>")
    if args.restore_drill is not None and not args.remote:
        problems.append("--restore-drill requires --remote <url>")
    if args.maintain and args.restore:
        problems.append("--maintain and --restore are different modes")
    if args.maintain:
        # Housekeeping works on the vault's object store alone, so every flag
        # that exists for taking or restoring a snapshot is dead weight here.
        for flag, value in (
            ("--dry-run", args.dry_run),
            ("--message", args.message),
            ("--code-remote", args.code_remote),
            ("--exclude", args.exclude),
            ("--default-excludes", args.default_excludes),
            ("--reset-to-remote", args.reset_to_remote),
            ("--allow-shared-remote", args.allow_shared_remote),
            ("--no-push", args.no_push),
            ("--no-embedded-repos", args.no_embedded_repos),
            ("--verify", args.verify),
            ("--into", args.into),
            ("--ref", args.ref),
            # Housekeeping performs the repack itself; skipping it is a
            # snapshot-run concern.
            ("--no-repack", args.no_repack),
            # There is no staging to re-read in housekeeping.
            ("--rebuild-index", args.rebuild_index),
        ):
            if value:
                problems.append(f"{flag} does not apply to --maintain")
    elif not args.restore:
        for flag, value in (("--verify", args.verify), ("--into", args.into),
                            ("--ref", args.ref)):
            if value and not (flag == "--ref" and args.restore_drill is not None):
                problems.append(f"{flag} only applies to --restore")
    else:
        for flag, value in (
            ("--vault", args.vault),
            ("--dry-run", args.dry_run),
            ("--message", args.message),
            ("--code-remote", args.code_remote),
            ("--exclude", args.exclude),
            ("--default-excludes", args.default_excludes),
            ("--reset-to-remote", args.reset_to_remote),
            ("--allow-shared-remote", args.allow_shared_remote),
            ("--no-push", args.no_push),
            ("--no-embedded-repos", args.no_embedded_repos),
            # A restore fetches and checks out; it packs nothing, so skipping
            # the push-time repack would be silently ignored.
            ("--no-repack", args.no_repack),
            # A restore fetches and checks out; it writes no new objects, so a
            # compression preference here would be silently ignored.
            ("--no-object-compression", args.no_object_compression),
            # The source is meaningless on a restore -- the tree comes from the
            # remote -- and would otherwise be silently ignored.
            ("--source", args.source),
            ("SOURCE (positional)", args.source_positional),
            # A restore stages nothing into a vault index.
            ("--rebuild-index", args.rebuild_index),
        ):
            if value:
                problems.append(f"{flag} does not apply to --restore")

    # Outside --maintain there is no repack to run, so the switch that selects
    # one cannot mean anything (it would otherwise be silently ignored).
    if not args.maintain and args.full_repack:
        problems.append("--full-repack only applies to --maintain")

    if args.no_embedded_repos and (
        args.payload_gc or args.payload_verify is not None or args.payload_view is not None
        or args.status or args.restore or args.maintain or args.restore_drill is not None
    ):
        problems.append("--no-embedded-repos only applies to a snapshot run")

    if args.no_push and args.remote:
        problems.append("--no-push and --remote contradict each other")
    if args.no_push and args.no_object_compression:
        # The raw profile is the vault's: written, every later scheduled run stored
        # its objects uncompressed (review 06cc623, glm G4.1, gemini G4.1a), and a
        # --no-push run remembers nothing (SNAPSHOT section 4).
        problems.append(
            "--no-object-compression sets the vault's profile for every later run, which "
            "a --no-push run does not change; run it with a push, or drop --no-push"
        )
    if args.no_push and args.code_remote and not (args.maintain or args.restore):
        # Only the typed flag: a remembered code remote under --no-push is a
        # default, and is skipped without complaint.
        problems.append(
            "--code-remote pushes the source repository, which --no-push "
            "forbids; drop one of them"
        )
    if (
        args.source is not None
        and args.source_positional is not None
        and expand_path(args.source)
        != expand_path(Path(args.source_positional))
    ):
        problems.append(
            f"two different sources were given: '{args.source_positional}' "
            f"(positional) and '{args.source}' (--source)"
        )

    if problems:
        raise SnapshotError(
            "the arguments do not make sense together:\n  "
            + "\n  ".join(problems)
        )


def exclude_relative_to(pattern: str, source: Path) -> str:
    """*pattern* as a path under *source* when it is an absolute path of something there, else as typed."""
    if not os.path.isabs(pattern):
        return pattern
    try:
        return Path(pattern).resolve().relative_to(source.resolve()).as_posix()
    except (OSError, ValueError):
        return pattern


def resolve_snapshot_settings(
    args: argparse.Namespace,
) -> tuple[Path, Path, str | None, str | None, list[str], str]:
    """Turn a parsed command line into the settings a run actually uses.

    The chain, most specific first:

    1. **the flag you passed** -- always wins;
    2. **what the vault remembered** from its last run;
    3. **the source repository** -- a single ``seafile://`` remote names the
       vault's destination;
    4. **the current directory** for ``--source``, ``'<source>-vault'`` for
       ``--vault``.

    Returns ``(source, vault, remote, code_remote, exclude, branch)``.
    """
    explicit = args.source or args.source_positional
    source = expand_path(explicit or Path.cwd())
    vault = expand_path(args.vault or default_vault_for(source))
    source, vault = resolve_paths(source, vault)

    # A snapshot backs up a repository, as `git push` does: from a subfolder the
    # vault's chain would otherwise be a different tree under the same remote
    # (a 6807-file "deletion" diff on top of the whole repository's vault).
    # A vault that already remembers this very subfolder keeps working -- that
    # is a default, and a default must not turn a run that worked into an error.
    root = repo_toplevel(source)
    if root is not None and root != source and not _vault_remembers(vault, source):
        if explicit:
            raise SnapshotError(
                f"{source} is a subfolder of the repository at {root}.\n"
                f"A snapshot is of the whole repository: give the repository root "
                f"(--source {root}) or run it without --source from inside the "
                f"repository."
            )
        print(f"Note: {source} is inside the repository at {root}; snapshotting "
              f"the whole repository.", flush=True)
        source = root
        vault = expand_path(args.vault or default_vault_for(source))
        source, vault = resolve_paths(source, vault)

    # A vault may not exist yet, so the bottom of the chain is remembered-first:
    # there is nothing to remember until a first run has happened.
    remembered = remembered_settings(vault, source)

    branch = args.branch or str(remembered.get("branch") or DEFAULT_BRANCH)

    remote: str | None
    code_remote: str | None
    if args.no_push:
        # Suppressed for THIS run only.  remember_settings is told (via _UNSET)
        # to leave the vault's memory alone, so a one-off local run does not
        # unhook a scheduled job from its remote; the code repo is not pushed
        # either -- the flag's name promises "do not push at all".
        remote = None
        code_remote = None
    else:
        remote = args.remote or remembered.get("remote")
        if not remote:
            remote = derive_vault_remote(source)
            if remote and not args.dry_run:
                # Said once: after the first complete run the vault remembers it.
                print(
                    f"Note: the vault's destination was not given, so it is {remote}, "
                    "derived from the source's own seafile:// remote -- the same library as "
                    "your code.  Everyone who can read that library can read this snapshot, "
                    ".env files and keys included.  Pass --remote to send it somewhere only "
                    "you can read.",
                    flush=True,
                )
        code_remote = args.code_remote or remembered.get("code_remote")

    offer_default_excludes(args, source, vault, remembered)
    exclude = list(args.exclude) if args.exclude is not None else list(
        remembered.get("exclude") or []
    )
    # An absolute path of a folder in the source means that folder (it matched nothing, and the
    # "excluded" file was committed with exit 0: review c305b0a, fable-S1-3).
    exclude = [exclude_relative_to(pattern, source) for pattern in exclude]
    # Typed on this command line, else what the vault remembered (a default is not a
    # request, but a choice the vault already holds is repeated).  What it expands to
    # is worked out again on every run and is not itself remembered, so a directory
    # that later gains source is not left out for ever.
    use_default = (args.default_excludes if args.default_excludes is not None
                   else bool(remembered.get("default_excludes")))
    derived: list[str] = []
    if use_default:
        tracked: list[str] | None = None
        for pattern in RECOMMENDED_EXCLUDES:
            if pattern in exclude or pattern in _AMBIGUOUS_NAMES:
                continue
            # The list is a guess about reproducible output; the source's own
            # repository knows better.  "build" must not drop a tracked
            # tools/build/make.py -- a restore would "reconstitute the working
            # directory" without source the user committed.
            if tracked is None:
                tracked = source_tracked_paths(source)
            held = next((path for path in tracked if exclude_matches(path, pattern)), None)
            if held is not None:
                print(
                    f"Note: --default-excludes keeps '{pattern}' for this run: the source's own "
                    f"git repository tracks {held!r}, and a backup that drops committed source "
                    f"is not a backup. Pass --exclude '{pattern}' to leave it out anyway.",
                    flush=True,
                )
                continue
            derived.append(pattern)
        # build, dist and venv are source in some projects: decided per directory.
        for rel in ambiguous_directories(source):
            if any(exclude_matches(rel, pat) for pat in [*exclude, *derived]):
                continue
            if is_reproducible_directory(source, rel):
                derived.append(literal_exclude(rel))
            else:
                print(
                    f"Note: --default-excludes keeps '{rel}' for this run: git does not ignore "
                    "everything in it (or, outside a git repository, no project file sits beside "
                    f"it), so it may be source. Pass --exclude '{rel}' to leave it out anyway.",
                    flush=True,
                )
        # Named by what makes it one, not by what it is called (.venv-audit, env).
        for venv in find_virtualenvs(source, [*exclude, *derived]):
            pattern = literal_exclude(venv)
            if pattern not in exclude and pattern not in derived:
                derived.append(pattern)
        exclude.extend(d for d in derived if d not in exclude)
    args.derived_excludes = derived
    args.default_excludes_on = use_default

    # Everything that can be checked before a single byte is written: a typo in
    # a remote name or a vault inside a synced folder is far cheaper to catch
    # now than after the first push has published a whole tree.
    # --maintain and --status push nothing, so a remembered remote that went away (or one the vault shares
    # with the source, which --allow-shared-remote cannot be passed to them to allow) must not stop them.
    if remote and not (args.maintain or args.status):
        check_remote_is_not_a_code_remote(
            source, remote, allowed=args.allow_shared_remote
        )
    if code_remote and not (args.maintain or args.status):
        check_code_remote_is_git_remote(source, code_remote)
    check_paths_are_unsynced(
        ("source", source), ("vault", vault), allow_synced=args.allow_synced
    )

    return source, vault, remote, code_remote, exclude, branch


def check_code_remote_is_git_remote(source: Path, name: str) -> None:
    """Fail before the snapshot if ``--code-remote <name>`` is not a remote.

    ``git push origin`` against a name that does not exist fails *after* the
    snapshot is built, which is a confusing half-done state: the vault has a new
    commit for a run the user will read as failed.  A one-line check up front
    turns that into the error it is.
    """
    if not source.is_dir() or not (source / ".git").exists():
        raise SnapshotError(
            f"--code-remote '{name}' was given, but {source} is not a git "
            f"repository, so there is no '{name}' to push to"
        )
    names = {remote_name for remote_name, _url in source_remote_urls(source)}
    if name not in names:
        listing = ", ".join(sorted(names)) or "none"
        raise SnapshotError(
            f"--code-remote '{name}' is not a remote of {source} "
            f"(it has: {listing})"
        )


#: The help sections of ``--help``, in the order they print, and which options
#: open each.  Fifty flags in one alphabet-free list made the four a first run
#: needs as hard to find as the one that rewrites a vault; an option named in
#: no section lands in the last one, so a new flag is placed by default rather
#: than lost.
HELP_SECTIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("everyday options", (
        "--source", "--vault", "--remote", "--branch", "--exclude",
        "--default-excludes", "--no-push", "--dry-run", "--message", "--status",
    )),
    ("restore and verify", (
        "--restore", "--into", "--ref", "--verify", "--restore-drill",
    )),
    ("for scheduled runs", ("--json", "--exit-warnings")),
    ("local vault housekeeping", ("--maintain", "--full-repack")),
    ("advanced options", ()),
)


class HelpSections:
    """``add_argument`` for a parser whose options print in :data:`HELP_SECTIONS`."""

    def __init__(self, parser: argparse.ArgumentParser) -> None:
        self._parser = parser
        self._groups = {title: parser.add_argument_group(title) for title, _ in HELP_SECTIONS}
        self._home = {
            flag: title for title, flags in HELP_SECTIONS for flag in flags
        }

    def add_argument(self, *names: str, **kwargs: Any) -> Any:
        if not names[0].startswith("-"):
            return self._parser.add_argument(*names, **kwargs)
        title = self._home.get(names[0], HELP_SECTIONS[-1][0])
        return self._groups[title].add_argument(*names, **kwargs)


def help_word_to_flag(argv: list[str]) -> list[str]:
    """``help`` alone means ``--help`` -- unless a directory called ``help`` is being snapshotted.

    ``git seafile-snapshot --help`` never reaches the tool: git reads ``--help``
    after an external command's name as a request for that command's man page,
    and fails ("no manual entry") for a command that ships none.  ``git
    seafile-snapshot help`` is passed through untouched.
    """
    if argv == ["help"] and not Path("help").exists():
        return ["--help"]
    return argv


def write_vault_setting(vault: Path, key: str, value: str) -> None:
    """Write one remembered setting; a failed write is an error, not a silent divergence.

    SNAPSHOT.md promises this for every remembered setting.  The payload writers used to ignore the return
    code, so a stale ``config.lock`` left ``--no-payload`` "remembered" with exit 0 and the next bare run
    moved large files back into git (review c305b0a, fable-S3-4).
    """
    proc = _run(
        ["git", "-C", str(vault), "config", key, value],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        raise SnapshotError(
            f"could not update the vault's memory ({key}, rc={proc.returncode})\n{(proc.stderr or '').strip()}"
        )


def _read_config_key(git_dir: Path, key: str) -> str:
    """A single value out of the *vault's own* config, or ''.

    Kept for one-off reads and for tests; the snapshot path itself reads every
    key it needs in a single call via :func:`_read_local_config_map`.
    """
    proc = _run(
        ["git", "--git-dir", str(git_dir), "config", "--local", "--get", key],
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    return proc.stdout.strip()


def _read_local_config_map(repo: Path) -> dict[str, list[str]]:
    """Every key in a repository's *own* config, in a single git call.

    A run consults five keys in :func:`remembered_settings` and two more in
    :func:`ensure_identity`, and every ``git config`` is a separate process --
    about 125 ms on Windows, nearly all of it process start-up.  One
    ``--local --null --list`` answers them all at once.

    ``--null`` is what makes the output unambiguous: a value may itself contain
    a newline, so each pair is NUL-*terminated* rather than newline-separated.
    ``--local`` keeps the global, system and command-scope values out, which is
    the question every caller here is actually asking -- what does *this*
    repository remember?  ``-C`` rather than ``--git-dir`` because a source
    repository may use a ``.git`` *file* (a submodule or a linked worktree),
    which ``--git-dir`` cannot open.
    """
    signature = config_file_signature(repo)
    kept = _CONFIG_READS.get(("local", str(repo)))
    if kept is not None and signature is not None and kept[0] == signature:
        return {k: list(v) for k, v in kept[1].items()}
    said = ask_repository(repo, ["config", "--local", "--null", "--list"])
    if said is None:
        return {}
    found: dict[str, list[str]] = {}
    for entry in said.split("\0"):
        if not entry:
            continue
        key, sep, value = entry.partition("\n")
        if sep:
            found.setdefault(key, []).append(value)
    if signature is not None:
        _CONFIG_READS[("local", str(repo))] = (signature, {k: list(v) for k, v in found.items()})
    return found


#: Sentinel for :func:`remember_settings`: "this setting was suppressed for
#: *this* run -- leave whatever the vault remembers alone".  Distinct from
#: ``None``, which means "the setting is empty; clear it".
_UNSET = object()


def _same_config_value(stored: str, desired: str) -> bool:
    """Whether two spellings of the path-valued ``snapshot.source`` agree.

    git stores config values verbatim -- backslashes and all -- so a value
    written by this tool round-trips exactly.  The normalisation covers the
    other writers: a value typed into the config file by hand (or by a shell
    whose path mangling rewrites separators) may spell the same directory with
    ``/`` where this tool wrote ``\\``.  Only ``snapshot.source`` holds a
    filesystem path; for every other key a backslash is data, so they are
    compared literally (see :func:`remember_settings`).
    """
    return stored.replace("\\", "/") == desired.replace("\\", "/")


class _Remembered(TypedDict, total=False):
    """What a vault remembers, keyed exactly as :func:`remember_settings` writes it.

    ``total=False`` because a vault remembers only what it has been told: a
    fresh vault has written nothing, and a key stays absent until a run sets it.
    A ``TypedDict`` rather than ``dict[str, object]`` so that the resolution
    chain reads ``str | None`` / ``list[str] | None`` out of ``.get`` instead of
    ``object``, which is what the defaults are actually made of.
    """

    remote: str
    code_remote: str
    branch: str
    exclude: list[str]
    default_excludes: bool


def remembered_settings(vault: Path, source: Path) -> _Remembered:
    """What the vault remembers from its previous run, if anything.

    The vault is the bottom of the resolution chain, and it is also where every
    resolved choice is *written* at the end of a run -- so ``seafile_snapshot.py
    --source C:/code/app`` once, then ``seafile_snapshot.py`` with no arguments
    at all from any directory, does the same thing again.

    A vault belongs to exactly one source directory, so a mismatch here is a
    mistake worth stopping for rather than silently snapshotting the wrong tree
    into it.  Passing ``--vault`` and ``--source`` together *is* that mismatch,
    so the refusal names both and the flag that fixes it.
    """
    git_dir = vault / ".git"
    if not git_dir.is_dir():
        return {}

    config = _read_local_config_map(vault)

    def first(key: str) -> str:
        values = config.get(key)
        return values[0] if values else ""

    remembered_source = first("snapshot.source")
    if remembered_source:
        resolved = expand_path(Path(remembered_source))
        if resolved != source.resolve():
            raise SnapshotError(
                f"this vault belongs to a different source directory:\n"
                f"  vault    : {vault}\n"
                f"  remembers: {resolved}\n"
                f"  this run : {source.resolve()}\n"
                f"A vault holds one linear chain of snapshots of one tree; "
                f"snapshotting a second tree into it would mix the two.\n"
                f"Point --source at the remembered directory, or give this tree "
                f"its own --vault."
            )

    remembered: _Remembered = {}
    remote = first("snapshot.remote")
    if remote:
        remembered["remote"] = remote
    code_remote = first("snapshot.coderemote")
    if code_remote:
        remembered["code_remote"] = code_remote
    branch = first("snapshot.branch")
    if branch:
        remembered["branch"] = branch
    excludes = [v for v in config.get("snapshot.exclude", []) if v]
    if excludes:
        remembered["exclude"] = excludes
    if first("snapshot.defaultexcludes") == "true":
        remembered["default_excludes"] = True
    return remembered


def remember_source_only(vault: Path, source: Path, vault_config: "dict[str, list[str]] | None") -> None:
    """Record which tree this vault holds, when it does not say yet (a ``--no-push`` run).

    A local-only run changes no remembered *choice*, but the source is the vault's identity, not
    a preference: left unrecorded, a vault that has only ever run with ``--no-push`` accepted a
    second tree on the same chain as a snapshot that deleted every file of the first (review
    134c8af, fable-E4).
    """
    if (vault_config or {}).get("snapshot.source"):
        return
    proc = _run(
        ["git", "-C", str(vault), "config", "--local", "snapshot.source", str(source)],
        text=True, encoding="utf-8", errors="replace", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        raise SnapshotError(
            f"could not record the vault's source (rc={proc.returncode}): {proc.stderr.strip()}"
        )


def _vault_remembers(vault: Path, source: Path) -> bool:
    """Whether ``vault`` already exists and records exactly ``source`` as its tree."""
    if not (vault / ".git").is_dir():
        return False
    stored = _read_local_config_map(vault).get("snapshot.source") or []
    return bool(stored) and _same_config_value(stored[0], str(source))


def remember_settings(
    vault: Path,
    source: Path,
    *,
    remote: object,
    code_remote: object,
    exclude: list[str],
    branch: str,
    vault_config: dict[str, list[str]] | None = None,
    derived: "list[str] | None" = None,
    default_excludes: bool = False,
) -> None:
    """Persist the resolved choices into the vault's own config.

    Written with ``git config --local``, so it lives and travels with the vault
    and nothing is put in the user's global config.

    ``remote`` and ``code_remote`` accept three kinds of value: a string (the
    setting to remember), ``None`` (the setting is empty for this run -- clear
    what was remembered), or :data:`_UNSET` (the setting was *suppressed* for
    this run, e.g. by ``--no-push`` -- leave what the vault remembers alone, so
    a one-off local run does not unhook a scheduled job from its remote).

    Only a value that actually *changed* is written, and a value that is being
    cleared is ``--unset-all``'d.  Re-writing every key on every run would be
    correct but wasteful: each ``git config`` is its own process, and a routine
    run has nothing new to say.  The five-and-more writes a first run makes
    collapse to none once the vault is settled -- measured on this machine, the
    config plumbing was a little over half of a run's subprocess calls.

    A single-valued key is set with a plain ``git config <key> <value>``, which
    replaces whatever was there; only a key that is being *emptied* needs the
    explicit ``--unset-all``.
    """
    settings: list[tuple[str, list[str], bool]] = [
        # (key, values this run, compare path-normalised)
        ("snapshot.source", [str(source)], True),
        ("snapshot.remote", [remote] if isinstance(remote, str) and remote else [], False),
        (
            "snapshot.coderemote",
            [code_remote] if isinstance(code_remote, str) and code_remote else [],
            False,
        ),
        ("snapshot.branch", [branch], False),
        # Repeated --exclude flags would otherwise persist the same pattern
        # twice; the stored list is what --default-excludes and the printed
        # report read back, so keep it a set of unique values in first-seen
        # order (SNAP-12).
        # Only what a person typed: what --default-excludes expanded to is worked out
        # again on every run, and the choice itself is the next key.
        ("snapshot.exclude", [e for e in dict.fromkeys(exclude) if e not in set(derived or ())], False),
        ("snapshot.defaultexcludes", ["true"] if default_excludes else [], False),
    ]
    suppressed = {key for key, value in (("snapshot.remote", remote),
                                         ("snapshot.coderemote", code_remote))
                  if value is _UNSET}

    if vault_config is None:
        vault_config = _read_local_config_map(vault)

    def unchanged(stored: list[str], values: list[str], path_key: bool) -> bool:
        if len(stored) != len(values):
            return False
        if path_key:
            return all(
                _same_config_value(a, b) for a, b in zip(stored, values, strict=True)
            )
        return all(a == b for a, b in zip(stored, values, strict=True))

    def run(key: str, *args: str, ok_rc: tuple[int, ...] = (0,)) -> None:
        proc = _run(
            ["git", "-C", str(vault), "config", "--local", *args],
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if proc.returncode not in ok_rc:
            # A silent failure here would leave the vault remembering a
            # previous run's settings while this run believes it has updated
            # them -- exactly the divergence the next bare run then trusts.
            raise SnapshotError(
                f"could not update the vault's memory ({key}, "
                f"rc={proc.returncode})\n{proc.stderr.strip()}"
            )

    for key, values, path_key in settings:
        if key in suppressed:
            continue
        stored = vault_config.get(key, [])
        if unchanged(stored, values, path_key):
            continue
        if not values:
            # `--unset-all` exits 5 when the key is absent; that is not an error.
            run(key, "--unset-all", key, ok_rc=(0, 5))
        elif len(values) == 1 and len(stored) <= 1:
            # A single value over a single (or absent) key: a plain set replaces
            # it.  This is the common shape, and one call instead of two.
            run(key, key, values[0])
        else:
            # Either several values now, or a multi-valued key being rewritten
            # -- git refuses to overwrite multiple values with one, so the old
            # values are cleared first or they would linger.
            run(key, "--unset-all", key, ok_rc=(0, 5))
            for value in values:
                run(key, "--add", key, value)


def source_seafile_remote(source: Path) -> str | None:
    """The one ``seafile://`` remote the source repository pushes to, if any.

    Deriving the vault's destination from the code remote is the most useful
    default available, because the two are almost always siblings -- the code
    library and its snapshot library, side by side.  It is only used when the
    *source* has exactly one such remote; two is ambiguous, and guessing wrong
    puts a whole-tree backup somewhere the user did not choose.
    """
    found: list[str] = []
    for _name, url in source_remote_urls(source):
        if url.lower().startswith("seafile://") and url not in found:
            found.append(url)
    if len(found) == 1:
        return found[0]
    return None


def derive_vault_remote(source: Path) -> str | None:
    """The natural Seafile destination for the vault of ``source``.

    ``seafile://code/myproject`` -> ``seafile://code/myproject-vault``: the same
    library and path, suffixed, so the backup sits beside the thing it backs up
    and is recognisably related to it.
    """
    # `git -C <subdir> config --local` finds the enclosing repository's remotes,
    # so a subfolder of /code/app would derive app-vault -- the vault of the
    # WHOLE tree -- adopt its chain as the base and push a snapshot of the
    # subfolder on top of it (seen: a 6807-file "deletion" diff).  The remote
    # names the repository's root, so only the root may derive from it.
    if not (source / ".git").exists():
        return None
    code = source_seafile_remote(source)
    if not code:
        return None
    return f"{code.rstrip('/') or code}-vault"


def no_remote_warning(source: Path) -> str:
    """What a run that has nowhere to push says, as a ``Warning:``.

    A backup that stays on the machine it protects is not one, and a scheduled
    job that exited 0 with one quiet line looked healthy for as long as nobody
    read its output.  As a ``Warning:`` it counts for ``--exit-warnings``.
    """
    several = len({u for _n, u in source_remote_urls(source) if u.lower().startswith("seafile://")}) > 1
    why = (
        "the source has several seafile:// remotes, so none was chosen"
        if several
        else "none was given or remembered, and the source has no seafile:// remote to derive one from"
    )
    return (
        f"Warning: no remote to push to ({why}), so this snapshot exists only on this "
        f"machine. Run once with --remote seafile://<library>/{source.name}-vault; the "
        "vault remembers it for later runs."
    )


def repo_toplevel(path: Path) -> Path | None:
    """The root of the git work tree that contains ``path``, or None.

    ``rev-parse --show-toplevel`` rather than looking for ``.git`` upwards: a
    linked worktree and a submodule keep ``.git`` as a file, and for a submodule
    the answer must be the submodule's own root, not the outer repository's.
    """
    if ".git" in path.parts:          # inside a repository's own folder there is no work tree to name
        return None
    top = (ask_repository(path, ["rev-parse", "--show-toplevel"], of_the_work_tree=True) or "").strip()
    if not top:
        return None
    return Path(top).resolve()


# -- Run report: exit-code classes and --json (SNAPSHOT.md, "Exit codes and --json") ----

#: The exit codes a script can rely on.  1 and 2 are what the tool always did; 3 is
#: new and opt-in (``--exit-warnings``), because a run that exited 0 with a warning
#: must not start failing a scheduled job that was working.
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_WARNINGS = 3

#: Facts a run records for the ``--json`` document, next to ``END_OF_RUN_NOTES``:
#: the code that knows them says them, and nothing reads them unless asked.
RUN_FACTS: dict[str, Any] = {}


_WARNING_LIMIT = 500


class _LineTap:
    """A text stream that passes everything through and remembers some of its lines.

    ``Warning:`` and ``Error:`` are printed from dozens of places, some after a
    blank line and some from a child process's captured output; reading them where
    they leave the process finds all of them without a second path to keep in step.
    """

    def __init__(
        self, stream: Any, warnings: list[str], errors: list[str], seen: set[str]
    ) -> None:
        self._stream = stream
        self._warnings = warnings
        self._errors = errors
        self._seen = seen
        self._partial = ""
        self._open: int | None = None
        self._open_error: int | None = None

    def write(self, text: str) -> int:
        self._partial += text
        *lines, self._partial = self._partial.split("\n")
        for line in lines:
            self._see(line)
        return self._stream.write(text)

    def _see(self, line: str) -> None:
        stripped = line.strip()
        if stripped.startswith(("Warning:", "Error:")):
            # A new headline ends the one before it, blank line or not: git's own stderr is not
            # read here, so an Error: could be glued to a Warning: (review c305b0a, fable-S4-5).
            self._open = None
            self._open_error = None
        if self._open is not None:
            # A warning is wrapped over several lines (and may list paths); it ends
            # at the blank line that follows it.  Capped, so a stray never swallows
            # the run's output.
            if stripped and len(self._warnings[self._open]) < _WARNING_LIMIT:
                self._warnings[self._open] += " " + stripped
                return
            self._open = None
        if self._open_error is not None:
            # An error is wrapped the same way -- the house style lists the
            # affected paths on the following lines -- and `.error` carrying
            # only the headline loses exactly the part a scheduler would act
            # on (REVIEW.iq3_s E4, reproduced).
            if stripped and len(self._errors[self._open_error]) < _WARNING_LIMIT:
                self._errors[self._open_error] += " " + stripped
                return
            self._open_error = None
        if stripped.startswith("Warning:") and stripped not in self._seen:
            self._seen.add(stripped)
            self._warnings.append(stripped)
            self._open = len(self._warnings) - 1
        elif stripped.startswith("Error:"):
            self._errors.append(stripped)
            self._open_error = len(self._errors) - 1

    def flush(self) -> None:
        self._stream.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def run_mode(args: argparse.Namespace) -> str:
    for flag, mode in (
        ("restore_drill", "restore-drill"), ("restore", "restore"), ("maintain", "maintain"),
        ("payload_verify", "payload-verify"), ("payload_view", "payload-view"),
        ("payload_gc", "payload-gc"), ("status", "status"),
    ):
        if getattr(args, flag, None) not in (None, False):
            return mode
    return "snapshot"


def run_reported(
    args: argparse.Namespace, body: Callable[[argparse.Namespace], int]
) -> int:
    """Run *body*; apply ``--exit-warnings`` and write the ``--json`` document.

    With neither flag this is ``body(args)`` and nothing else, so the default
    behaviour (streams, exit codes) is exactly what it was.  With ``--json`` the
    human text moves to stderr and stdout carries one line: the document.
    """
    if not (args.json or args.exit_warnings):
        return body(args)
    RUN_FACTS.clear()
    warnings: list[str] = []
    errors: list[str] = []
    real_out, real_err = sys.stdout, sys.stderr
    seen: set[str] = set()
    sys.stdout = _LineTap(real_err if args.json else real_out, warnings, errors, seen)
    sys.stderr = _LineTap(real_err, warnings, errors, seen)
    started = time.monotonic()
    rc: int | None = None
    try:
        rc = body(args)
    except KeyboardInterrupt:
        # A scheduler's SIGINT is a run outcome, not a reason to die with a
        # traceback and no document at all: the contract says stdout is then
        # exactly one JSON line, and it is precisely the interrupted runs a
        # scheduler most needs to classify (REVIEW.iq3_s D7/E5, reproduced:
        # rc=-2, empty stdout).
        sys.stderr.write("Error: interrupted by a signal\n")
        sys.stderr.flush()
        rc = EXIT_FAILED
    except BaseException as exc:
        # run_command catches SnapshotError; anything else (an OSError from a
        # raw file operation, a GitError that escaped a wrapper) would leave
        # the same document-less traceback.  Reported, then re-raised: an
        # unexpected exception is a bug, and hiding it behind status "failed"
        # would hide the traceback from the person who can fix it.
        sys.stderr.write(f"Error: {type(exc).__name__}: {exc}\n")
        sys.stderr.flush()
        rc = EXIT_FAILED
        raise
    finally:
        sys.stdout, sys.stderr = real_out, real_err
        if rc == EXIT_OK and warnings and args.exit_warnings:
            rc = EXIT_WARNINGS
        if args.json:
            status = (
                "failed" if rc in (EXIT_FAILED, EXIT_USAGE)
                else "warnings" if warnings or rc == EXIT_WARNINGS else "ok"
            )
            document = {
                "schema": 1,
                "tool": "git-seafile-snapshot",
                "version": tool_version(),
                "mode": run_mode(args),
                "status": status,
                "exit_code": rc,
                "seconds": round(time.monotonic() - started, 1),
                "warnings": warnings,
                "error": errors[-1].removeprefix("Error:").strip() if errors else None,
                "result": dict(RUN_FACTS),
            }
            real_out.write(json.dumps(document, sort_keys=True) + "\n")
            real_out.flush()
    return rc


def main(argv: list[str] | None = None) -> int:
    # A path that is not UTF-8 reaches us as lone surrogates (see git()); the
    # default strict stdout would turn naming it into a UnicodeEncodeError.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(errors="backslashreplace")
            except (OSError, ValueError):
                pass
    forget_config_reads()  # a caller may have changed config since the last run
    raw = help_word_to_flag(sys.argv[1:] if argv is None else argv)
    try:
        args = parse_args(raw)
    except SystemExit as exc:
        # argparse answers a bad command line with exit 2 and a message on stderr; under --json
        # stdout is then exactly one document too, and it is the document a scheduler parses
        # (gemini-4-hydrogen-E5: it was empty).
        if exc.code == 2 and any(a == "--json" or (len(a) > 3 and "--json".startswith(a)) for a in raw):
            print(json.dumps({
                "schema": 1, "tool": "git-seafile-snapshot", "version": tool_version(), "mode": "snapshot",
                "status": "failed", "exit_code": EXIT_USAGE, "seconds": 0.0, "warnings": [],
                "error": "the command line was wrong (see stderr)", "result": {},
            }, sort_keys=True), flush=True)
        raise
    with pinned_git_environment():
        return run_reported(args, run_command)


def run_command(args: argparse.Namespace) -> int:
    END_OF_RUN_NOTES.clear()
    # Set when the push landed but a check *behind* it failed: the run exits
    # non-zero without unwinding past the remember block.
    late_failure = False

    try:
        try:
            validate_args(args)
        except SnapshotError as exc:
            # A combination of flags that cannot be run is a wrong command line: exit 2, as
            # SNAPSHOT.md says (it was 1, and a scheduler reading 1 as "the run failed" paged
            # on a typo; gemini-4-hydrogen-E5).
            print(f"Error: {exc}", file=sys.stderr)
            return EXIT_USAGE
        for flag in ignored_option_warnings(args):
            print(f"Warning: {flag} has no effect with {mode_name(args)} and will be refused from 0.11; drop it.",
                  flush=True)
        if args.no_embedded_repos:
            print("Warning: --no-embedded-repos records an embedded repository as a gitlink (its commit id, not "
                  "its files), so a restore gives an empty directory; from 0.11 it also needs --allow-gitlinks.",
                  flush=True)
        payload_rc = payload_command(args)
        if payload_rc is not None:
            return payload_rc
        if args.restore_drill is not None:
            return restore_drill_command(args)
        if args.restore:
            if not args.remote:
                raise SnapshotError("--restore requires --remote <url>")
            if not args.into:
                raise SnapshotError("--restore requires --into <directory>")
            into = expand_path(args.into)
            # The snapshot guard protects where the tool *writes* a tree; a
            # restore writes one too, and a restored tree -- secrets included,
            # by design -- inside a synced library would be uploaded straight
            # back into its original library by the desktop client.
            check_paths_are_unsynced(
                ("restore destination", into), allow_synced=args.allow_synced
            )
            restore(
                args.remote,
                into,
                args.branch or DEFAULT_BRANCH,
                args.ref,
                verify=args.verify,
                branch_explicit=bool(args.branch),
                allow_low_disk=args.allow_low_disk,
            )
            RUN_FACTS.update(into=str(into), ref=args.ref or args.branch or DEFAULT_BRANCH)
            return EXIT_WARNINGS if RUN_FACTS.get("left_out") else 0          # something was left out: not a success, and not a failed restore

        if args.maintain and args.vault and not (args.source or args.source_positional):
            # Housekeeping works on the vault alone ("never touches the source tree"), so naming the vault is
            # enough: resolving a source from the current directory refused it from anywhere but the vault's
            # own source (review c305b0a gemini-S4-6).
            vault = expand_path(args.vault)
            check_paths_are_unsynced(("vault", vault), allow_synced=args.allow_synced)
            return maintain_vault(vault, full_repack=args.full_repack)

        source, vault, remote, code_remote, exclude, branch = (
            resolve_snapshot_settings(args)
        )

        # --status shares the resolution ladder so it reports what the next run
        # would use, and stops before anything that writes: the vault, its
        # identity settings and the remembered values are read, never made.
        if args.status:
            return status_command(
                args, source, vault, remote, code_remote, exclude, branch
            )

        # Housekeeping diverges here on purpose: it must not push the code
        # repo, initialise identity settings or remember anything -- only read
        # and tidy the vault's own object store.
        if args.maintain:
            return maintain_vault(vault, full_repack=args.full_repack)

        if args.dry_run and remote:
            print(f"dry run -- would push the vault to {remote}")

        size_typed = args.payload_min_size is not None and not args.no_payload
        args.payload_min_size, payload_default = resolve_payload_value(
            args.payload_min_size, vault, remote=remote, no_push=args.no_push,
            no_payload=args.no_payload,
        )
        if args.payload_report_days is not None and not payload_by_default_possible(
            remote, args.no_push
        ):
            raise SnapshotError(
                "--payload-report-days needs a run that pushes to a seafile:// remote "
                "(there is no payload store to report on here)"
            )
        payload_ratio = resolve_payload_ratio(args.payload_auto_ratio, vault)
        payload_survey = new_survey()
        payload_min, payload_candidates, payload_rule = plan_payload(
            args.payload_min_size, remote, source, exclude,
            ratio=payload_ratio, ratio_typed=args.payload_auto_ratio is not None,
            survey=payload_survey, size_typed=size_typed,
        )
        tuning_kind = tuning_mode(
            args.payload_auto_ratio, vault, dry_run=args.dry_run,
            auto_rule=payload_rule == "auto" and bool(payload_min), remote=remote,
            has_history=(vault / ".git").exists()
            and current_tip(vault / ".git", source, branch) is not None,
        )
        payload_tuning = (
            tune_payload_ratio(remote or "", source, payload_survey, forced=tuning_kind == "forced")
            if tuning_kind else None
        )
        if payload_tuning:
            print(payload_tuning["message"], flush=True)
            if payload_tuning.get("ratio") is not None and payload_tuning["ratio"] != payload_ratio:
                payload_ratio = payload_tuning["ratio"]
                band = {rel: seen for _size, seen, rel in payload_survey["mid"]}
                payload_survey = new_survey()
                payload_min, payload_candidates, payload_rule = plan_payload(
                    args.payload_min_size, remote, source, exclude,
                    ratio=payload_ratio, ratio_typed=args.payload_auto_ratio is not None,
                    survey=payload_survey, sampled=band, size_typed=size_typed,
                )
        payload_skip = frozenset(payload_candidates)
        git_dir = ensure_vault(vault, branch)
        # One read of the vault's config serves identity, byte-exactness and
        # the remembered settings below: none of them writes a key another one
        # compares against, so the map cannot go stale between the three.
        vault_config = _read_local_config_map(vault)
        if payload_tuning and payload_tuning.get("upload"):
            # Just measured, not yet remembered (that waits for a complete run).
            vault_config["snapshot.uplink"] = [str(payload_tuning["upload"])]
            vault_config["snapshot.uplink1"] = [str(payload_tuning["single"])]
        if payload_rule == "auto" and payload_min and (payload_candidates or payload_survey["mid"]):
            for line in placement_lines(
                payload_survey, payload_candidates, payload_ratio, source, vault_config
            ):
                print(line, flush=True)
        if not args.dry_run:
            # A preview writes no inherited identity or remembered setting: a
            # later real run would commit under it, without disclosure.
            # Reads are harmless and still happen, so a dry run reports the
            # same settings a real run would apply.
            ensure_identity(vault, source, vault_config=vault_config)
            ensure_byte_exact(vault, git_dir, vault_config=vault_config)
            ensure_case_rule(vault, git_dir, source, vault_config, exclude)
            if args.no_object_compression:
                apply_large_payload_profile(vault, git_dir)
            else:
                choose_profile(vault, git_dir, source, exclude, vault_config,
                               write=not args.no_push, skip=payload_skip or None)
        else:
            # The identity *check* still runs on a preview (failing early
            # beats a commit-tree traceback), read-only: a dry run writes nothing
            ensure_identity(vault, source, vault_config=vault_config,
                            write_identity=False)
            # The one thing a preview does write: it stages, and a later run takes what it staged as it is,
            # converted line endings and LFS pointers included (W369).
            ensure_byte_exact(vault, git_dir, vault_config=vault_config)
            note_case_rule_unapplied(vault, source, vault_config, exclude)
            if not args.no_object_compression:
                choose_profile(vault, git_dir, source, exclude, vault_config, write=False,
                               skip=payload_skip or None)
        # Free what a killed earlier run left behind first, under the vault
        # lock: it can be tens of GiB, and the free-space check that follows is
        # only honest once it is gone.
        if not args.dry_run:
            with VaultLock(git_dir):
                sweep_temp_packs(git_dir)
                rebuild_index_if_asked_or_due(vault, git_dir, source, vault_config, asked=args.rebuild_index)
        # Before a byte is staged: a tree the volume cannot hold must be refused
        # now, not discovered when the disk fills (a dry run stages too).
        staging_expect = check_free_space(
            git_dir, vault, source, exclude, vault_config,
            allow_low_disk=args.allow_low_disk, skip=payload_skip or None,
        )
        # The hostname is in the default message because a shared vault is a
        # single chain of snapshots from several machines, and the commit author
        # is the same person on all of them -- so without this, `git log` cannot
        # say which machine saw which tree.  The offset is there because those
        # machines need not share a timezone.
        message = args.message or (
            f"snapshot {datetime.now().astimezone().isoformat(timespec='seconds')} "
            f"on {socket.gethostname()}"
        )

        refuse_flagless_payload_vault(git_dir, source, branch, payload_min)
        remote_tip: str | None = None
        with VaultLock(git_dir):
            # The code push happens here -- identity is settled and no other
            # run holds the vault -- rather than first thing: every check that
            # can refuse this run has already had its say, so a refused run no
            # longer leaves the code pushed and the run reported failed.
            if code_remote:
                if args.dry_run:
                    print(
                        f"dry run -- would push the source repo to "
                        f"'{code_remote}'"
                    )
                else:
                    print(f"pushing source repo to '{code_remote}' ...")
                    proc = _run(
                        ["git", "-C", str(source), "push", code_remote],
                        env={k: v for k, v in _CALLER_ENVIRONMENT.items() if k not in _REPO_ENV_VARS},
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                    )
                    sys.stdout.write(proc.stdout)
                    if proc.returncode != 0:
                        # The backup goes on: it is what holds the commits this push could not
                        # send (a colleague pushed first; no upstream; a detached HEAD).
                        print(f"Warning: pushing the source repo to '{code_remote}' failed "
                              f"(rc={proc.returncode}); the snapshot is taken all the same\n",
                              file=sys.stderr, flush=True)
                        late_failure = True

            # Decide the base *after* consulting the remote, so a second machine
            # appends to the shared chain rather than building an unrelated one.
            joining = False
            if remote:
                remote_tip = fetch_remote_tip(git_dir, source, remote, branch)
                joining = remote_tip is not None and current_tip(git_dir, source, branch) is None
                base = reconcile_with_remote(
                    git_dir,
                    source,
                    branch,
                    remote_tip,
                    reset_to_remote=args.reset_to_remote,
                    move=not args.dry_run,
                )
            else:
                base = current_tip(git_dir, source, branch)

            # A dry run stops one step before the branch move, so it does not
            # need the commit either -- and building one would need an
            # identity the preview has deliberately not written (the dry run
            # writes nothing).  CI runners have
            # no global identity, which is why passing locally did not mean
            # passing there.  write-tree alone answers every question a
            # preview prints (file count, size, diffstat, secrets, gitlinks).
            manifest, payload_todo = run_payload_step(
                git_dir, source, base, remote, payload_min, payload_candidates,
                dry_run=args.dry_run, jobs=args.payload_jobs, rule=payload_rule,
                ratio=payload_ratio,
                ratio_remembered=vault_remembers_ratio(vault),
                ratio_typed=args.payload_auto_ratio is not None,
                rehash=args.payload_rehash, from_default=payload_default,
                skip_changing=args.payload_skip_changing,
            )
            embedded_report: list[tuple[str, int]] = []
            tree, commit, excluded = build_snapshot(
                git_dir, source, base, exclude, message,
                make_commit=not args.dry_run,
                skip_paths=payload_skip or None, manifest=manifest,
                capture_embedded=not args.no_embedded_repos,
                embedded_report=embedded_report,
                staging_bytes=staging_expect,
                record_mtimes=resolve_record_mtimes(
                    args, vault, remote=remote, no_push=args.no_push,
                    parent_has_record=parent_has_mtimes(git_dir, source, base),
                ),
            )
            count, size = describe_tree(git_dir, source, tree)
            print(f"source : {source}")
            print(f"vault  : {vault}")
            print(f"branch : {branch}")
            print(f"files  : {count} ({human_bytes(size)})")
            RUN_FACTS.update(
                source=str(source), vault=str(vault), branch=branch, files=count, bytes=size,
                dry_run=bool(args.dry_run), base=base, remote=remote,
                payload_objects_to_upload=payload_todo[0] if manifest is not None else 0,
            )
            print(f"base   : {base[:12] if base else '(first snapshot)'}")
            if joining and base and remote:
                warn_if_foreign_chain(git_dir, source, base, tree, remote, branch)
            if manifest is not None:
                print(payload_summary(
                    manifest, payload_todo, args.dry_run,
                    remote=remote, from_default=payload_default,
                ))
            if excluded:
                print(excluded_summary(excluded, exclude))
                if note := deeper_exclude_note(excluded, exclude):
                    print(note)

            suggest_excludes(git_dir, source, excluded)

            if embedded_report:
                print(embedded_note(embedded_report))

            outside = links_leaving_the_source(git_dir, source)
            if outside:
                print(f"\nNote: {len(outside)} link(s) point at a folder outside the source. The link is "
                      "stored, what it points at is NOT:\n  " + "\n  ".join(outside[:10])
                      + (f"\n  ... and {len(outside) - 10} more" if len(outside) > 10 else "")
                      + "\nSnapshot that folder on its own, or move it inside the source.", flush=True)

            gitlinks = find_gitlinks(git_dir, source, tree)
            if gitlinks:
                print(
                    "\nWarning: these paths are embedded git repositories.  Only "
                    "their commit id is\nrecorded, NOT their contents, so a "
                    "restore will produce a broken directory:"
                )
                for path in gitlinks:
                    print(f"  {path}")
                print(
                    "  Back them up separately, or make them submodules with a "
                    "remote that survives."
                )

            warn_about_secrets(
                git_dir, source,
                find_secrets(
                    index_paths(git_dir, source)
                    + [item["path"] for item in (manifest or {}).get("files", [])]
                ),
                remember=not args.dry_run, local=args.no_push,
            )

            # A real run's ``None`` commit *is* the "tree unchanged" signal:
            # build_snapshot returns one when there is nothing new to record.  A
            # dry run never makes a commit, so there ``None`` says nothing and
            # the tree is compared with the base's instead -- otherwise a first
            # snapshot of 8 GiB was reported as "no changes since the last
            # snapshot".
            if args.dry_run:
                if base:
                    base_tree = git(
                        git_dir, source, ["rev-parse", base + "^{tree}"], cwd=source, check=False
                    ).stdout.strip()
                    changed = tree != base_tree
                else:
                    changed = True
            else:
                changed = commit is not None
            if not changed:
                print("no changes since the last snapshot")
            elif base:
                stat = diff_stat(git_dir, source, base, tree)
                if stat:
                    print(stat)

            if args.dry_run:
                if not changed:
                    print("\ndry run -- nothing to commit, nothing pushed")
                elif commit is None:
                    print(
                        "\ndry run -- branch not moved, nothing pushed "
                        "(a real run would record this tree)"
                    )
                else:
                    print(
                        f"\ndry run -- branch not moved, nothing pushed "
                        f"(would be {commit[:12]})"
                    )
                return 0

            if commit is None:
                print("\nnothing to commit; branch left where it is")
            else:
                set_branch(git_dir, source, branch, commit, base)
                RUN_FACTS["commit"] = commit
                print(f"\nmoved refs/heads/{branch} -> {commit[:12]}")

            if not remote and not args.no_push:
                print(no_remote_warning(source), file=sys.stderr, flush=True)
            elif not remote:
                # ``--no-push`` is what kept this snapshot local, whatever remote the vault
                # remembers (review 134c8af, fable-G4.1).
                print("--no-push: snapshot kept locally")
            elif commit is None and base == remote_tip:
                print("the remote already has this snapshot; nothing to push")
                if base and not args.dry_run:
                    remember_pushed_tip(git_dir, source, branch, base, remote or "")
            else:
                if not args.no_repack:
                    auto_incremental_repack(git_dir, source)
                # `commit or base`: when the tree is unchanged but this machine
                # holds snapshots the remote has never seen (taken offline),
                # there is no *new* commit to send -- the existing branch is the
                # thing to push, and `base` is where it points.
                pushed = verify_payload_before_push(
                    git_dir, source, remote, remote_tip, commit or base or "",
                    manifest, jobs=args.payload_jobs,
                )
                push_snapshot(
                    git_dir,
                    source,
                    remote,
                    branch,
                    commit or base or "",
                    tree,
                    base,
                    message,
                )
                RUN_FACTS["pushed"] = True
                if manifest is not None or pushed:
                    try:
                        verify_payload_after_push(
                            source, remote, manifest, pushed, jobs=args.payload_jobs,
                        )
                    except SnapshotError as exc:
                        # The push has landed; this check looks *behind* it, so
                        # failing the run here used to skip the remember block
                        # below -- the vault then forgot its payload setting
                        # and the next bare run was refused by R10's guard for
                        # a decision this run had already made.  The snapshot
                        # is on the server either way: say it as a warning,
                        # remember everything, and still exit non-zero.
                        # A blank line ends the warning for the ``--json`` reader: the note
                        # below was read as the rest of it.
                        print(f"Warning: {exc}\n", file=sys.stderr, flush=True)
                        END_OF_RUN_NOTES.append(
                            "the snapshot was pushed, but a payload object it names could not "
                            "be re-verified afterwards; run --payload-verify and take a new "
                            "snapshot if it names a missing object"
                        )
                        late_failure = True

        # Remember only a run that got all the way through, so the first
        # successful run leaves the next one with nothing to type -- and a typo'd
        # --remote that failed to push does not become the vault's remote for
        # every scheduled run after it.  A preview never gets here.
        # A local-only run (--no-push) changes no remembered setting: --no-payload there
        # used to write 0, and the next scheduled push staged the large files into git.
        # All of them: a --no-push --exclude narrowed the next scheduled run (glm-5.3 G1.1).
        frozen = args.dry_run or args.no_push
        remember_payload_value(vault, args.payload_min_size, dry_run=frozen)
        remember_payload_ratio(vault, args.payload_auto_ratio, dry_run=frozen)
        remember_tuning(vault, payload_tuning, dry_run=frozen)
        remember_record_mtimes(vault, args, dry_run=frozen)
        if not args.no_push:
            remember_settings(
                vault,
                source,
                remote=remote,
                code_remote=code_remote,
                exclude=exclude,
                branch=branch,
                vault_config=vault_config,
                derived=getattr(args, "derived_excludes", None),
                default_excludes=bool(getattr(args, "default_excludes_on", False)),
            )
        elif not args.dry_run:
            remember_source_only(vault, source, vault_config)
        # Last, after everything the run must keep: the report is optional, and
        # an interrupt during it must not lose the settings this run earned.
        if manifest is not None and remote and not args.dry_run:
            maybe_report_payload_gc(git_dir, vault, remote, args.payload_report_days)
        for note in END_OF_RUN_NOTES:
            if not args.json:           # under --json stdout is already the error stream
                print(note, flush=True)
            print(note, file=sys.stderr, flush=True)
        if late_failure:
            # The document's ``error`` was null on a run that exited 1 (gemini-4-hydrogen-E5).
            print("Error: the snapshot was taken, but something else in this run failed (see the warnings above)", file=sys.stderr, flush=True)
        return 1 if late_failure else 0

    except SnapshotError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
