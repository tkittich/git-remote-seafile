"""git_util.py - Git subprocess utilities for git-remote-seafile."""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import tempfile
import unicodedata
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote, unquote

from . import children
from .children import GitError, GitNotFound  # noqa: F401  (its callers know them from here)


#: Default ceiling, in seconds, for one git subprocess.  Generous enough for any
#: legitimate local operation -- a `pack-objects` over a large repository is
#: minutes, not hours -- while still bounding the two ways a git child can hang
#: forever: a wedged `index-pack`/`repack`, which in `gc` holds the remote lease
#: open until it expires and another client lawfully takes over, and a
#: credential-helper prompt on a machine with nobody at the keyboard.
#:
#: Raisable, but only from a **trusted** scope: ``SEAFILE_GIT_TIMEOUT`` in the
#: environment, or `seafile.gittimeout` in the system or global git config --
#: both read by :func:`get_git_timeout`.  Deliberately not a repository-local
#: key: a timeout the repository being operated on could raise is a timeout a
#: hostile repository could remove, and this one exists to protect the user from
#: a hang, not to be tuned per checkout.  The default is simply too short for the
#: repositories the README advertises: a first push of a few GB, an `index-pack`
#: of one large downloaded pack, or a `repack -a -d` of a big remote all
#: routinely exceed five minutes.  The machine owner gets to say so; the
#: repository does not.
GIT_TIMEOUT = 300
_MAX_GIT_TIMEOUT = 10_000_000

#: Blobs at or above this size are streamed into a pack as they are, instead of
#: being put through git's delta search.  The default (``core.bigFileThreshold``
#: = 512 MiB) sends every 50-500 MB raw-data file through a window of ten
#: neighbours that it will never deltify against: measured on 1 GiB of such
#: files plus 300 similar text files, 50.0 s with the default and 5.1 s at
#: 50m, with a byte-identical pack size -- the small text files are still
#: deltified.  Applied per invocation (``-c``), not written into any config, so
#: staging behaviour and a later full ``gc`` are untouched.
PACK_BIG_FILE_THRESHOLD = "50m"

#: Longest "<id> <path>" line (bytes) that git for Windows' pack-objects reads whole.
_STDIN_LINE_MAX = 300


class _TimeoutUnset:
    """Type of :data:`_UNSET`, the sentinel for :func:`run_git`'s ``timeout``.

    A sentinel rather than ``None`` because ``None`` already means "no timeout
    at all".  The two must stay distinguishable so the configured ceiling is
    resolved when a command runs rather than when this module is imported.
    """

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "_UNSET"


_UNSET = _TimeoutUnset()

#: The resolved ceiling, filled in once per process by :func:`get_git_timeout`.
_GIT_TIMEOUT: int | None = None


def with_execute_bits(mode: int) -> int:
    """*mode* made executable for whoever may read it, and for the owner: the umask that made the file
    still holds.  Adding all three bits gave others the right to run a file they could not read."""
    return mode | 0o100 | ((mode & 0o444) >> 2)


def _env_git_timeout() -> int | None:
    """``SEAFILE_GIT_TIMEOUT`` as an integer, or ``None`` when it is unset.

    The environment is trusted for the same reason the system and global git
    scopes are: the repository being operated on cannot set it.  A value that is
    not an integer is reported and ignored, so a typo cannot silently become the
    default.
    """
    raw = os.environ.get("SEAFILE_GIT_TIMEOUT", "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        sys.stderr.write(
            f"Warning: SEAFILE_GIT_TIMEOUT='{raw}' is not an integer; ignoring it.\n"
        )
        sys.stderr.flush()
        return None


def get_git_timeout() -> int:
    """The effective ceiling for one git subprocess, in seconds.

    ``SEAFILE_GIT_TIMEOUT`` if it is set, otherwise ``seafile.gittimeout`` from
    the system or global git config, otherwise :data:`GIT_TIMEOUT`.  Both
    sources are *trusted* scopes -- the repository being operated on cannot raise
    its own ceiling, which is the whole point of the constant.

    Remembered after the first call.  Every ``run_git`` consults this, so
    re-reading git config each time would spawn a ``git config`` for every git
    command and roughly double the process count of every operation.  A value
    that is not a positive number is refused out loud, because a silent fallback
    to a zero-second ceiling would look exactly like a hang.
    """
    global _GIT_TIMEOUT
    if _GIT_TIMEOUT is None:
        # Seeded before the read so the `git config` this spawns cannot recurse
        # back into here, and so a failure leaves the default in place.
        _GIT_TIMEOUT = GIT_TIMEOUT
        value = _env_git_timeout()
        if value is None:
            value = get_trusted_git_config_int("seafile.gittimeout", GIT_TIMEOUT)
        if value > _MAX_GIT_TIMEOUT:
            # subprocess raises OverflowError past the platform's time_t (review dfd2269,
            # gemini-4-hydrogen-2-B4); the snapshot tool bounds its typed value the same way.
            sys.stderr.write(
                f"Warning: a git timeout of {value}s is more than {_MAX_GIT_TIMEOUT}s; "
                f"using {_MAX_GIT_TIMEOUT}.\n"
            )
            value = _MAX_GIT_TIMEOUT
        if value > 0:
            _GIT_TIMEOUT = value
        else:
            sys.stderr.write(
                f"Warning: a git timeout of {value}s is not positive; "
                f"keeping {GIT_TIMEOUT}.\n"
            )
            sys.stderr.flush()
    return _GIT_TIMEOUT


def _as_said(args: "list[str]") -> str:
    """The words of a git command as a message repeats them: a setting that holds a login is among them (W781)."""
    return " ".join("***" if re.search(":.*[@\uff20\ufe6b]", unquote(arg), re.DOTALL) else arg for arg in args)


def _communicate(
    cmd: list[str],
    input_bytes: bytes | None,
    timeout: float | None,
    env: "dict[str, str] | None" = None,
) -> tuple[bytes, bytes, int]:
    """Run *cmd* with piped output; kill it and raise TimeoutExpired on overrun.

    The one place a bounded git child is started, waited on and reaped, so the
    timeout is applied -- and a hung child killed -- the same way for every
    caller.  Callers decide what an overrun *means*: ``run_git`` reports a
    failure, ``filter_existing_objects`` degrades to "cannot tell".
    """
    done = children.run(cmd, input=input_bytes, timeout=timeout, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    return done.stdout, done.stderr, done.returncode


def inside(own: "Path | str") -> "list[str]":
    """The arguments that run git in *own*, a repository this tool made: a bare one or a ``.git`` folder is named as the git folder, and a folder with a ``.git`` in it is only entered.

    With ``safe.bareRepository=explicit`` git refuses a bare repository it is not told of by name, and before 2.45 a ``.git`` folder it is started in as well.  Never for a repository a person
    pointed at: that setting is their protection against a bare one hidden in somebody else's files."""
    return ["-C", str(own)] if os.path.lexists(os.path.join(own, ".git")) else ["-C", str(own), "--git-dir=."]


def run_git(
    args: list[str],
    input_bytes: bytes | None = None,
    timeout: float | None | _TimeoutUnset = _UNSET,
    env: "dict[str, str] | None" = None,
) -> tuple[bytes, bytes, int]:
    """Execute a git command and return (stdout, stderr, returncode).

    ``timeout`` bounds the wait.  Left unset it resolves to
    :func:`get_git_timeout`, the configured ceiling; ``None`` disables the bound
    entirely.  A child that overruns is killed and the call raises ``GitStopped``:
    "the command hung" is a failure to report, not a state to wait out.  So does one
    that ended for want of memory or room, or was ended: its exit code is no answer (W720).
    """
    if isinstance(timeout, _TimeoutUnset):
        timeout = get_git_timeout()
    # A local graft or replacement can hide a real parent from both the pack
    # and the payload walk. Keep this clone's object store and shallow boundary,
    # but always walk the objects a fresh clone will receive (round 13, R13-03).
    env = c_messages_env(env)
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    env["GIT_GRAFT_FILE"] = ""          # unsetting it would read .git/info/grafts
    env.pop("GIT_SHALLOW_FILE", None)
    try:
        out, err, code = _communicate(["git"] + args, input_bytes, timeout, env=env)
    except subprocess.TimeoutExpired:
        raise GitStopped(
            f"git {_as_said(args)} did not finish within {timeout:g}s and was killed. "
            f"If this repository legitimately needs longer, raise seafile.gittimeout "
            f"in the system or global git config."
        ) from None
    if was_stopped(code, err):
        raise GitStopped(f"git {args[0] if args else ''} was stopped before it had an answer (exit {code}): {err.decode('utf-8', errors='replace').strip()}")
    return out, err, code


def lines(text: str) -> "list[str]":
    """*text* as git printed it, one entry to a line: split on ``\\n`` only.  ``str.splitlines()`` also breaks at U+0085, U+2028, \\x0b, \\x0c and \\x1c to \\x1e, so a file named
    ``a<U+2028>b`` became two "object ids" and ``gc --full`` and ``repair`` failed for good on that repository (review of the classes H, W157)."""
    if not text:
        return []          # as ``splitlines()``: no output is no lines, not one empty one
    return text.split("\n")[:-1] if text.endswith("\n") else text.split("\n")


def get_git_dir(*, common: bool = False) -> Path:
    """The worktree's Git directory, or the shared one for state that protects shared refs."""
    out, err, code = run_git(["rev-parse", "--git-common-dir" if common else "--git-dir"])
    if code != 0:
        raise GitError(f"Not inside a git repository: {err.decode('utf-8', errors='replace')}")
    p = Path(os.fsdecode(out.removesuffix(b"\n")))
    if not p.is_absolute():
        p = Path.cwd() / p
    return p.resolve()


#: Variables git uses to decide which repository it is operating on.  A remote
#: helper is launched *by* git, which exports these pointing at the caller's
#: repository; they take precedence over -C, so a command meant for a
#: *different* repository (the scratch bare repo used by compaction) must not
#: inherit them.
_GIT_REPO_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
    "GIT_CEILING_DIRECTORIES",
    "GIT_IMPLICIT_WORK_TREE",
)
#: What a parent git (or a person) injects as configuration for every git below it.  Scratch repositories that decide what is reachable do not inherit it (round 8, W167 row 10); the snapshot tool
#: **does**, on purpose: it pins its own settings through ``GIT_CONFIG_PARAMETERS`` after the caller's, so that the caller's ``git -c`` still applies and ours win (``gitrun.pinned_git_environment``).
_GIT_CONFIG_INJECTION = ("GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT")


def clean_git_env() -> dict[str, str]:
    """Return a copy of the environment with git's repo-locating vars removed.

    Use this for git commands that must operate on a repository other than the
    one this process was launched in.
    """
    env = dict(os.environ)
    for var in (*_GIT_REPO_ENV_VARS, *_GIT_CONFIG_INJECTION):
        env.pop(var, None)
    # What narrows or rewrites the history git reads must not reach a scratch repository that decides what is reachable (gc --full, repair,
    # upgrade): a graft file, a shallow file or replace refs would make objects look unreachable or complete.
    for var in ("GIT_GRAFT_FILE", "GIT_SHALLOW_FILE", "GIT_REPLACE_REF_BASE"):
        env.pop(var, None)
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    # The user's hooks and templates are for their repositories: a global ``init.templateDir`` or ``core.hooksPath`` with a
    # ``reference-transaction`` hook stopped every ``gc``, ``repair`` and ``upgrade`` at ``git init``.
    env["GIT_TEMPLATE_DIR"] = ""
    env["GIT_CONFIG_PARAMETERS"] = sq_quote(f"core.hookspath={NO_HOOKS}")
    return c_messages_env(env)


#: A hooks folder that is not there and that nobody can make: it is a file.  Not "/dev/null", which on Windows is a real path at the root of the drive, where any user of the
#: computer may make folders and so programs that a ``gc`` of another would start (W642); and not an empty folder of the run's own, which a killed run left behind.
NO_HOOKS = Path(__file__).resolve().as_posix()


def sq_quote(text: str) -> str:
    """*text* as git's own ``sq_quote`` writes it, for ``GIT_CONFIG_PARAMETERS``: a user name with an apostrophe is in many a path."""
    return "'" + text.replace("'", "'\\''") + "'"


def hash_env(env: "dict[str, str]", object_format: str) -> "dict[str, str]":
    """*env* for a ``git init`` whose repository must use *object_format*: the user's ``init.defaultObjectFormat`` must not decide what a scratch repository can read
    (with sha256 there, every pack of a sha1 repository was reported damaged, W371).  A variable, not ``--object-format``: git 2.20 has no such option."""
    return {**env, "GIT_DEFAULT_HASH": object_format}


class GitStopped(GitError, RuntimeError):
    """Git did not get to its answer: no time, memory or room on the disk, or somebody ended it.  It says nothing about what git was asked about: a good packfile was called damaged (W714)."""


_NO_ROOM = re.compile("out of memory|cannot allocate memory|not enough memory|cannot be mapped|mmap failed|no space left|disk full|not enough space|too many open files|unable to create thread|disk quota exceeded|out of diskspace", re.I)


def was_stopped(code: int, words: "str | bytes | None") -> bool:
    text = words.decode("utf-8", errors="replace") if isinstance(words, bytes) else words or ""
    return code < 0 or code >= 0xC0000000 or code != 0 and _NO_ROOM.search(text) is not None          # a signal; Windows' word for a crash; git's own words


def run_git_checked(
    args: list[str], env: dict[str, str], **kwargs: Any
) -> subprocess.CompletedProcess[Any]:
    """Run git against a scratch repository, bounded by :func:`get_git_timeout`.

    Compaction holds the remote lease for the whole operation, so a git child
    that never returns is not merely a stuck command -- it is a stuck *lease*,
    and the queue will lawfully hand the lock to another client while this
    process still believes it owns it.  A timeout is therefore converted into a
    RuntimeError so the caller's ordinary failure path (which releases the
    lease) runs, rather than the process blocking until someone kills it.

    ``repack -a -d`` over a large remote is the step most likely to outlast the
    default ceiling, which is why that ceiling is raisable from the trusted
    scope -- see :func:`get_git_timeout`.

    Unlike :func:`run_git` this takes an explicit *env* (use
    :func:`clean_git_env`) and the usual ``subprocess.run`` keywords, and with
    a failure is a RuntimeError carrying git's own words (``GitStopped`` when it says nothing about the question); ``check=False`` is for a caller that reads the exit code itself.
    """
    # Git writes paths, ref names and messages as UTF-8 whatever the machine's code page is:
    # decoded with that, a repository in a folder named in Thai or with an accent could not be
    # repaired (review r63).
    if kwargs.get("text"):
        kwargs.setdefault("encoding", "utf-8")
        kwargs.setdefault("errors", "surrogateescape")
    limit = get_git_timeout()
    check = kwargs.pop("check", True)          # a failed git is an error unless the caller says it reads the exit code itself
    try:
        done = children.run(["git", *args], env=env, timeout=limit, check=check, **kwargs)
        if was_stopped(done.returncode, done.stderr):
            raise subprocess.CalledProcessError(done.returncode, args, done.stdout, done.stderr)
        return done
    except subprocess.CalledProcessError as exc:
        # CalledProcessError's repr is the command line and the exit status and
        # *not* git's own words, which are the one line that says what was wrong
        # ("pack is corrupted (SHA1 mismatch)").  Name them.
        detail = exc.stderr
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", errors="replace")
        detail = (detail or "").strip() or "(no output)"
        raise (GitStopped if was_stopped(exc.returncode, exc.stderr) else RuntimeError)(
            f"git {_as_said(args[:4])} failed (exit {exc.returncode}): {detail}"
        ) from None
    except subprocess.TimeoutExpired:
        raise GitStopped(
            f"git {_as_said(args)} did not finish within {limit:g}s; aborting. "
            f"If this repository legitimately needs longer, raise seafile.gittimeout "
            f"in the system or global git config."
        ) from None


#: Prefixes of the scratch directories this package creates under ``.git``.
_SCRATCH_PREFIXES = ("grs-staging-", "grs-push-", "grs-fetch-", "grs-repair-")


def remove_tree(path: Path | str) -> bool:
    """Delete a directory tree, including files git marked read-only; True if it is gone.

    Git for Windows writes pack ``.idx`` and ``.pack`` files ``0444``, and
    Windows will not delete a read-only file, so ``rmtree(ignore_errors=True)``
    silently left every scratch directory behind -- a staged pack can be
    gigabytes -- while the sweeper counted it as removed.  The handler clears
    the attribute and retries once; what still cannot be removed is reported by
    the return value rather than assumed.
    """

    def _retry(func: Any, failed: str, _exc: Any) -> None:
        try:
            os.chmod(failed, stat.S_IRWXU if os.path.isdir(failed) else stat.S_IWRITE | stat.S_IREAD)
            if func in (os.unlink, os.remove, os.rmdir):          # the others open or list a folder and take more than its name: the second round does them
                func(failed)
        except OSError:
            pass

    for _round in range(2):
        try:
            if sys.version_info >= (3, 12):
                shutil.rmtree(path, onexc=_retry)
            else:
                shutil.rmtree(path, onerror=_retry)
        except OSError:
            pass
        if not Path(path).exists():
            return True
    print(f"Warning: could not delete the folder {path}; delete it by hand (it may hold downloaded packs)", file=sys.stderr)
    return False


def delete_scratch(path: Path) -> None:
    """Delete a temporary file of this package.  One that cannot be deleted (another program holds it) is named; it is no reason to call what was done a failure (W631)."""
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        print(f"Warning: could not delete the temporary file {path} ({exc.strerror}); delete it by hand", file=sys.stderr)


#: The partial files of a ``get`` (:func:`drop_leftovers`): whole files under a name of ours, in a person's own folder.
PARTIAL = re.compile(r"\.sfblob-part-[0-9a-f]{16}|\.sfblob-new-[0-9a-f]{12}")
_LOOKED_FOR: "set[tuple[str, str]]" = set()


def drop_leftovers(folder: Path, name: "re.Pattern[str]") -> None:
    """Delete the temporary files called *name* (whole names, with the random part) that a killed run left in *folder*, a person's own: nothing else ever would, and one held a login's token (W639).

    Only those made more than a day ago: a younger one may be of a run that goes on.  By the later of the two times: a partial file is given the time of the file it becomes.  Once a run for each
    folder."""
    if (str(folder), name.pattern) in _LOOKED_FOR:
        return
    _LOOKED_FOR.add((str(folder), name.pattern))
    with contextlib.suppress(OSError), os.scandir(folder) as found:          # a folder that cannot be listed: the next run looks again
        for entry in found:
            if name.fullmatch(entry.name) and entry.is_file(follow_symlinks=False):
                made = entry.stat(follow_symlinks=False)
                if max(made.st_mtime, made.st_ctime) < time.time() - 86400:
                    delete_scratch(Path(entry.path))


_SCRATCH_NAME = re.compile(r"(?:git-seaf-(?:merge|full|pack|lfs|repair|upgrade)|grs-(?:zip|repair|payload-gc|payload-verify|recover|drill|sqlite))-(\d+)-[0-9a-z_]{8}(?:\.tmp)?")
_SWEPT: "set[Path]" = set()


def new_scratch(prefix: str, parent: "Path | str | None" = None) -> Path:
    """A new empty folder (*parent*: the temporary folder of the computer) whose name says which process made it, so that a later run can take away what a killed one left (W644):
    it can hold every pack of a repository.  Once a run for each parent."""
    folder = Path(tempfile.mkdtemp(prefix=scratch_name(prefix), dir=parent))
    if folder.parent not in _SWEPT:
        _SWEPT.add(folder.parent)
        for left in stale_scratch(folder.parent):
            if not left.name.startswith("grs-drill-"):          # a failed drill keeps its folder on purpose: the next drill takes it (``restore_drill``)
                remove_tree(left) if left.is_dir() else delete_scratch(left)
    return folder


def scratch_name(prefix: str) -> str:
    return f"{prefix}{os.getpid()}-"


def push_staging(git_dir: "Path | None") -> Path:
    """A new folder for the packfiles of a push.  Its process is in a file and not in the name: git opens long names below it, and six characters more failed in a deep folder on Windows."""
    folder = Path(tempfile.mkdtemp(prefix="grs-push-", dir=git_dir))
    try:
        (folder / "process").write_text(str(os.getpid()), encoding="ascii")
    except OSError:
        remove_tree(folder)
        raise
    return folder


def _made_by(folder: Path) -> "int | None":
    """The process that a scratch folder in ``.git`` names, by its own name or in its file; ``None``: it names none.  A file that is there and cannot be read (a virus scanner has it) is an error, not "none"."""
    if named := _SCRATCH_NAME.fullmatch(folder.name):
        return int(named.group(1))
    try:
        return int((folder / "process").read_text(encoding="ascii"))
    except (FileNotFoundError, ValueError):          # another kind of folder, or one of an older version
        return None


def _newest_in(folder: Path, newest: float) -> float:
    """The newest modification time in and below *folder*, whose own is *newest*."""
    for here, folders, files in os.walk(folder):
        for name in (*folders, *files):
            with contextlib.suppress(OSError):
                newest = max(newest, os.lstat(os.path.join(here, name)).st_mtime)
    return newest


def stale_scratch(parent: Path, older_than: float = 86400) -> "list[Path]":
    """The scratch files and folders of this tool in *parent* whose process has ended and in which nothing was written for *older_than* seconds (a process on another machine or in a container cannot be asked; most go on writing below the folder)."""
    found = []
    with contextlib.suppress(OSError), os.scandir(parent) as entries:
        for entry in entries:
            name = _SCRATCH_NAME.fullmatch(entry.name)
            if name and not entry.is_symlink():
                made = entry.stat(follow_symlinks=False)
                mine = not hasattr(os, "getuid") or made.st_uid == os.getuid()          # the temporary folder of Linux is everybody's
                if mine and not children.pid_is_alive(int(name.group(1))) and _newest_in(Path(entry.path), made.st_mtime) < time.time() - older_than:
                    found.append(Path(entry.path))
    return found


@contextlib.contextmanager
def scratch_folder(prefix: str, parent: "Path | str | None" = None, *, empty: bool = False) -> "Iterator[Path]":
    """A temporary folder for the length of a ``with``, deleted by :func:`remove_tree`.

    Not ``tempfile.TemporaryDirectory``: while another program holds the folder (Windows), or it may not be removed, that one calls itself until Python gives up
    (``RecursionError``), and a run that was finished ended in a traceback (W625).  *empty*: nothing is put into it, so one that stays is not worth a word.
    """
    folder = new_scratch(prefix, parent)
    try:
        yield folder
    finally:
        if empty:
            with contextlib.suppress(OSError):
                folder.rmdir()
        else:
            remove_tree(folder)


def sweep_stale_scratch(max_age_seconds: float = 24 * 3600, now: float | None = None) -> int:
    """Remove scratch directories a crashed run left under ``.git``.

    Each is created and removed inside one operation, so one whose process has ended
    and in which nothing was written for a day was left by a kill or a power cut, and a
    staged pack can be gigabytes.  The age alone does not tell: a first push over a slow
    line stages everything at its start and sends for days (W742).  Best effort: never
    raises, and returns how many directories were removed.
    """
    removed = 0
    try:
        git_dir = get_git_dir()
        cutoff = (time.time() if now is None else now) - max_age_seconds
        for entry in git_dir.iterdir():
            if not entry.name.startswith(_SCRATCH_PREFIXES) or not entry.is_dir():
                continue
            try:
                made_by = _made_by(entry)          # only a push stages for longer than it writes; the others are kept by what they write
                if made_by is not None and children.pid_is_alive(made_by):
                    continue
                if _newest_in(entry, entry.stat().st_mtime) < cutoff:
                    if remove_tree(entry):
                        removed += 1
            except OSError:
                continue
    except Exception:
        return removed
    return removed


def rev_parse(ref: str) -> str | None:
    """Resolve a reference to its SHA-1 hash."""
    if ref.startswith("-"):
        # git would read it as an option.  Git sends full ref names and object
        # ids, so this only guards a hand-driven or hostile spec.
        return None
    out, _, code = run_git(["rev-parse", "--verify", ref])
    if code != 0:
        return None
    return out.decode("utf-8").strip()


def is_ancestor(ancestor_sha: str, descendant_sha: str) -> bool:
    """Check if ancestor_sha is an ancestor of descendant_sha (fast-forward check)."""
    _, err, code = run_git(["merge-base", "--is-ancestor", ancestor_sha, descendant_sha])
    if code == 0:
        return True
    if code == 1:
        return False
    raise GitError(
        f"git merge-base failed (exit {code}): {err.decode('utf-8', errors='replace').strip()}"
    )


HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$")


def filter_existing_objects(shas: list[str] | str | None) -> list[str]:
    """Return those SHAs that exist in the local object store, in order.

    Checked in a single git process, because one call per ref would be
    needlessly slow on a repository with many branches.
    """
    if not shas:
        return []
    if isinstance(shas, str):
        shas = [shas]
    # `fullmatch`, not `match`: `$` also matches just before a trailing
    # newline, so `HEX_SHA_RE.match("a"*40 + "\n")` is True while the same
    # string is not a SHA.  A caller that hands this a line read out of a file
    # would otherwise get a candidate that `git cat-file` rejects, and the
    # rejection would surface as a missing object rather than as bad input.
    candidates = [s for s in dict.fromkeys(shas) if s and HEX_SHA_RE.fullmatch(s)]
    if not candidates:
        return []

    try:
        git_dir = get_git_dir()
    except Exception:
        git_dir = None

    cmd = ["git"]
    if git_dir is not None:
        cmd.extend(["--git-dir", str(git_dir)])
    cmd.extend(["cat-file", "--batch-check"])

    # Resolved outside the try: a failure to read the config is not the child's
    # fault and must not be swallowed by the broad handler below.
    limit = get_git_timeout()

    try:
        out, _, returncode = _communicate(
            cmd, ("\n".join(candidates) + "\n").encode("utf-8"), limit,
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        )
        if returncode != 0:
            return []
    except subprocess.TimeoutExpired:
        # "Cannot tell" must not be answered as "none of them exist".  Both
        # callers read an empty list as "nothing here to skip", so the result is
        # more work (a redundant download, a fuller rev-list) rather than a
        # wrong skip -- the safe direction.  But a wait cut short is worth
        # saying out loud, because the alternative is a silent slowdown that
        # nothing in the output explains.
        sys.stderr.write(
            f"Warning: git cat-file --batch-check did not finish within "
            f"{limit:g}s; assuming no objects are present.\n"
        )
        sys.stderr.flush()
        return []
    except Exception as ex:
        sys.stderr.write(
            f"Warning: git cat-file --batch-check could not be run ({ex}); "
            "assuming no objects are present, so more may be transferred than needed.\n"
        )
        sys.stderr.flush()
        return []

    existing = []
    for line in lines(out.decode("utf-8", errors="replace").replace("\r\n", "\n")):
        # "<sha> <type> <size>" when present, "<sha> missing" when absent.
        parts = line.split()
        if len(parts) >= 2 and parts[1] != "missing":
            existing.append(parts[0])
    return existing


def c_messages_env(base: "dict[str, str] | None" = None) -> dict[str, str]:
    """*base* (this process's environment) with English git diagnostics while preserving ``LC_CTYPE``: :func:`was_stopped` reads git's words."""
    env = dict(os.environ if base is None else base)
    lc_all = env.get("LC_ALL", "")
    if lc_all and lc_all not in ("C", "POSIX"):
        env.setdefault("LC_CTYPE", lc_all)
        env.pop("LC_ALL", None)
    env["LC_MESSAGES"] = "C"
    env["LANGUAGE"] = "C"
    return env


def _repo_git(*args: str) -> tuple[bytes, bytes, int]:
    """Run a git command against the *caller's* repository.

    A remote helper is launched by git with ``GIT_DIR`` set, and
    ``filter_existing_objects`` already names the repository explicitly rather
    than trusting the working directory.  These probes answer questions about
    the local clone, so they must resolve the same repository the fetch is
    populating -- not whichever one the current directory happens to be in.

    ``run_git`` prepends the executable, so the arguments built here must not
    repeat it.
    """
    argv: list[str] = []
    try:
        argv.extend(["--git-dir", str(get_git_dir())])
    except Exception:
        pass
    argv.extend(args)
    return run_git(argv, env=c_messages_env())


def is_shallow_repository() -> bool:
    """True if the local clone is shallow (``--depth``), so history is grafted.

    Raises when git cannot say.  That was read as "no", and it is the one question that keeps a push from a
    shallow clone out of the remote, where no new clone could read the branch (W568).
    """
    out, err, code = _repo_git("rev-parse", "--is-shallow-repository")
    if code != 0:
        raise GitError(f"git could not say whether this clone is shallow: {err.decode('utf-8', 'replace').strip()}")
    return out.decode("utf-8", errors="replace").strip().lower() == "true"


def _fetch_destinations(remote: str) -> list[str]:
    """Where *remote*'s configured fetch refspecs store refs, as for-each-ref patterns.

    ``+refs/heads/*:refs/remotes/origin/*`` gives ``refs/remotes/origin/``; a mirror's
    ``+refs/*:refs/*`` gives ``refs/``; a refspec with no destination, or a negative
    one (``^refs/...``), stores nothing.  No refspec at all falls back to git's
    default, ``refs/remotes/<remote>/``.  Raises when git cannot say: the default in a
    mirror reads as "tracks nothing", and an empty listing would then prune every branch (W568).
    """
    out, err, code = _repo_git("config", "--get-all", f"remote.{remote}.fetch")
    if code not in (0, 1):
        raise GitError(f"git could not read what this clone fetches from '{remote}': {err.decode('utf-8', 'replace').strip()}")
    specs = out.decode("utf-8", errors="replace").split()
    patterns: list[str] = []
    for spec in specs:
        spec = spec.lstrip("+")
        if spec.startswith("^") or ":" not in spec:
            continue
        dst = spec.split(":", 1)[1]
        if dst.startswith("refs/"):
            patterns.append(dst[:-1] if dst.endswith("*") else dst)
    return patterns or [f"refs/remotes/{remote}/"]


def remote_tracking_refs(remote: str) -> list[str]:
    """The refs *remote*'s fetch stores in the caller's repository, at most a few.

    Read from the remote's own fetch refspecs (``refs/remotes/<remote>/`` for an
    ordinary clone, every ref for ``git clone --mirror``), since those are the refs
    a ``fetch --prune`` of an empty listing would delete.  Empty when *remote* is
    not a remote name (git passes the URL itself for an anonymous ``git fetch
    <url>``), outside any git repository, and of course when the clone tracks nothing
    from it -- a first clone does not.  Raises :class:`GitError` when git cannot
    list the clone's tracking branches inside a repository.  Only whether there are
    any matters to the caller, so the count is capped.
    """
    if not remote or "://" in remote or remote.startswith("-"):
        return []
    try:
        destinations = _fetch_destinations(remote)
    except GitError as exc:
        out, err, code = b"", str(exc).encode(), 128
    else:
        out, err, code = _repo_git("for-each-ref", "--count=8", "--format=%(refname)", *destinations)
    if code != 0:          # "could not list" is not "tracks nothing": the caller uses that to let a `fetch --prune` delete branches
        if not os.environ.get("GIT_DIR"):          # no clone here at all (`ls-remote` outside one): nothing to prune
            _, rev_err, rev_code = _repo_git("rev-parse", "--git-dir")
            if rev_code != 0 and b"not a git repository" in rev_err.lower():
                return []
        raise GitError(f"git could not list this clone's tracking branches of '{remote}', so it cannot be told whether a prune would delete them: "
                       f"{err.decode('utf-8', errors='replace').strip()}")
    return [line for line in lines(out.decode("utf-8", errors="replace")) if line]


#: Where a clone remembers what a remote advertised (ROADMAP Z27), under its git directory.
ADVERTISED_DIR = "seafile-advertised"


def advertised_record_path(remote: str) -> Path | None:
    """The record file for the remote named *remote*, or ``None`` for a URL or an unknown repository."""
    if not remote or "://" in remote or remote.startswith("-"):
        return None
    # Only where git launched the helper: it sets GIT_DIR for every remote helper, and the
    # directory the process happens to be in is a guess.  Without it a unit test (or a
    # stray import) would write into whatever repository it was run from.
    git_dir = os.environ.get("GIT_DIR")
    if not git_dir:
        return None
    git_path = Path(git_dir).resolve()
    # A linked worktree's GIT_DIR is its private directory (``<repo>/.git/worktrees/<name>``);
    # remotes and their remote-tracking refs are shared, so the record lives where the refs do
    # (fable-G9.1).  ``commondir`` holds the shared directory, relative to the private one.
    try:
        common = (git_path / "commondir").read_text(encoding="utf-8").strip()
    except (FileNotFoundError, NotADirectoryError):
        common = ""
    except (OSError, UnicodeError) as exc:          # the record would be looked for in another place, and none found there
        raise GitError(f"{git_path / 'commondir'} cannot be read ({exc})") from None
    if common:
        git_path = (git_path / common).resolve()
    return git_path / ADVERTISED_DIR / _record_name(remote)


_RESERVED_DEVICE = re.compile(r"(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\.|$)", re.IGNORECASE)


def _record_name(remote: str) -> str:
    """The record's file name: *remote* percent-encoded so no two remotes share one on any volume.

    ``Origin`` and ``origin`` are one file on NTFS and APFS, so each fetch overwrote the other's
    record and the URL key then mismatched; a remote named ``nul`` or ``con`` has no file on
    Windows, and ``a.`` is ``a`` there (review 9fe723f, fable-G9.2).  Upper-case letters, a
    reserved device name's first letter and a trailing dot are encoded; an ordinary lower-case
    name keeps the name it always had, so existing records still match.
    """
    # Percent escapes are kept whole (``%2F`` is not an upper-case F).
    name = re.sub(
        r"%[0-9A-F]{2}|[A-Z]",
        lambda m: m.group() if len(m.group()) == 3 else f"%{ord(m.group()):02X}",
        quote(remote, safe=""),
    )
    if _RESERVED_DEVICE.match(name):
        name = f"%{ord(name[0]):02x}{name[1:]}"
    if name.endswith("."):
        name = name[:-1] + "%2E"
    return name


def _url_key(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]


def read_advertised_refs(remote: str, url: str) -> list[str]:
    """The ref names *remote* advertised the last time it listed any, for this URL; ``[]`` if none.

    ``git fetch --prune`` can delete refs the helper cannot name from configuration: the
    refspec may be on the command line (a ``git clone --bare`` has none), and ``refs/tags/``
    is never a configured destination.  What the remote *did* advertise is the one fact that
    holds for every shape.  Keyed by the URL, so a remote pointed at another repository is not
    judged by the old one's record.  A record that cannot be read, or is not one, is an error: it is not "nothing was advertised".
    """
    path = advertised_record_path(remote)
    if path is None:
        return []
    try:
        raw_lines = path.read_text(encoding="utf-8").replace("\r\n", "\n").split("\n")
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError) as exc:          # a record that is there and cannot be read is not "nothing was advertised"
        raise GitError(f"the record of what '{remote}' advertised cannot be read ({path}: {exc}); it guards a `fetch --prune`, so delete it only if the remote's branches may go") from None
    if not raw_lines or not raw_lines[0].startswith("url "):          # emptied by a power cut, say: nothing here writes such a file
        raise GitError(f"the record of what '{remote}' advertised is damaged ({path}); it guards a `fetch --prune`, so delete it only if the remote's branches may go")
    if raw_lines[0] != f"url {_url_key(url)}":
        return []
    return [line for line in raw_lines[1:] if line.startswith("refs/")]


def may_be_there(path: "Path | str") -> bool:
    """:func:`is_there` for a caller that says so itself when it cannot read what is there: "yes" when it cannot be told."""
    try:
        return is_there(path)
    except OSError:
        return True


def is_there(path: "Path | str") -> bool:
    """Whether there is something at *path*.  Not ``Path.exists``, for a decision: that says "no" for a place that could not be asked (refused, a drive that dropped out) as well; here that is
    the ``OSError`` it was (W636)."""
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def write_atomic(path: Path, data: bytes) -> None:
    """Write *path* through a temporary file of this write's own and rename it over: two processes never share one, and a reader sees the old bytes or the new.

    What a link at *path* leads to is written, not the link replaced, and the file keeps its permissions."""
    if path.is_symlink() and os.path.isdir(os.path.dirname(os.path.realpath(path))):
        path = Path(os.path.realpath(path))
    drop_leftovers(path.parent, re.compile(re.escape(path.name) + r"\.\d+\.[0-9a-f]{8}\.tmp"))
    temp = path.with_name(f"{path.name}.{os.getpid()}.{os.urandom(4).hex()}.tmp")
    try:
        temp.write_bytes(data)
        with contextlib.suppress(OSError):          # no file there yet, or a volume without permissions
            shutil.copymode(path, temp)
        os.replace(temp, path)
    finally:
        delete_scratch(temp)


def write_advertised_refs(remote: str, url: str, names: list[str]) -> None:
    """Remember the non-empty advertisement of *remote* (temp file and rename; a failure is said and does not fail the fetch).

    A read-only git directory, a file in the way, a full disk: the record is a safety net, and
    a fetch that worked must not fail for want of it.  Rewritten only when it changed.
    """
    path = advertised_record_path(remote)
    if path is None or not names:
        return
    body = "\n".join([f"url {_url_key(url)}", *sorted(set(names))]) + "\n"
    try:
        if path.read_text(encoding="utf-8") == body:
            return
    except (OSError, UnicodeError):
        pass
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(path, body.encode("utf-8"))
    except OSError as exc:
        sys.stderr.write(f"Note: what '{remote}' advertised could not be recorded ({exc}), so a later `fetch --prune` of an emptied remote is guarded less\n")
        sys.stderr.flush()


def tracked_remote_names(remote: str) -> set[str]:
    """The remote-side names of the branches *remote*'s fetch has stored here.

    ``refs/remotes/<remote>/x`` is ``refs/heads/x`` on the remote; a ``--mirror``
    clone stores ``refs/heads/x`` and ``refs/tags/x`` as themselves.  Other refspecs
    are left out (empty answer, never a guess).  Empty for an anonymous URL.
    """
    if not remote or "://" in remote or remote.startswith("-"):
        return set()
    names: set[str] = set()
    for prefix in _fetch_destinations(remote):
        if prefix == f"refs/remotes/{remote}/":
            source = "refs/heads/"
        elif prefix == "refs/":
            source = ""
        else:
            continue
        out, err, code = _repo_git("for-each-ref", "--format=%(refname)", prefix)
        if code != 0:
            raise GitError(f"git could not list this clone's refs of '{remote}': {err.decode('utf-8', 'replace').strip()}")
        for line in lines(out.decode("utf-8", errors="replace")):
            rest = line[len(prefix):]
            if not rest or rest == "HEAD":
                continue
            # A mirror stores a ref as itself, so *rest* has lost the ``refs/``
            # the name needs (AA13); an ordinary clone's ``rest`` is a branch name.
            name = "refs/" + rest if prefix == "refs/" else source + rest
            if name.startswith(("refs/heads/", "refs/tags/")):
                names.add(name)
    return names


def _promisor_remotes() -> "list[str]":
    """The remotes git may fetch a missing object from -- there is one in a partial or blobless clone.

    ``git clone --filter=blob:none`` records the remote it may lazily fetch
    from as ``remote.<name>.promisor = true``.  That is the durable marker of a
    clone whose objects can be missing on purpose; exit 1 from the
    config lookup just means no remote carries the key.
    """
    out, err, code = _repo_git("config", "--get-regexp", r"^remote\..*\.promisor$")
    if code == 1:
        return []
    if code != 0:
        raise GitError(f"git could not say whether this is a partial clone: {err.decode('utf-8', 'replace').strip()}")
    parts = [line.rsplit(None, 1) for line in lines(out.decode("utf-8", errors="replace"))]
    return [p[0][len("remote."):-len(".promisor")] for p in parts if len(p) == 2 and p[1].lower() == "true"]


def has_promisor_remote() -> bool:
    return bool(_promisor_remotes())


def lacks_objects_on_purpose() -> bool:
    """True for a partial clone of a server that is not ours, or when that cannot be told: a plain walk there ends at the first object left on that server.  A ``--filter`` given to a clone from
    Seafile marks it too, and leaves nothing out (the helper downloads every object); a shallow clone's walk ends at its boundary, and a borrowing one's goes on in the other store (W598)."""
    try:
        for remote in _promisor_remotes():
            out, _err, code = _repo_git("config", "--get", f"remote.{remote}.url")
            if code != 0 or not out.strip().startswith(b"seafile://"):
                return True
        return False
    except (GitError, OSError):
        return True


def leads_elsewhere(st: "os.stat_result") -> bool:
    """Whether what ``os.lstat`` answered is a symbolic link or a Windows junction: a name for something at another place.

    Not every reparse point is one.  Windows marks a file whose content is deduplicated, compressed or in a cloud folder the same way, and only
    the tag's name-surrogate bit says that the entry stands for another name; taken for links, such files and folders were left out (W578)."""
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400 and getattr(st, "st_reparse_tag", 0) & 0x20000000)


def objects_may_be_incomplete() -> bool:
    """True when holding a commit does not imply holding its trees and blobs.

    The fetch-skip heuristic concludes from *tip-commit presence* that the whole
    remote pack can be skipped.  That inference holds only in a full clone: a
    shallow clone has the tip but a truncated history, and a partial (promisor)
    clone has the tip while its trees and blobs still live on the server.
    Skipping the download in either case leaves ``git checkout`` reporting
    missing objects.

    Fails safe.  If the question cannot be answered at all -- no git on PATH, a
    repository git cannot read -- the answer is True, because the cost of a
    redundant download is bandwidth while the cost of a wrong skip is a broken
    checkout.

    A repository that borrows objects (``objects/info/alternates``, or
    ``GIT_ALTERNATE_OBJECT_DIRECTORIES``) counts too: the tip and its history can
    resolve through the *other* store, and a skipped download leaves this clone
    depending on objects it does not hold -- gone when that store is moved or
    pruned (be01e37 review, DS A3).
    """
    try:
        if is_shallow_repository():
            return True
        if os.environ.get("GIT_ALTERNATE_OBJECT_DIRECTORIES", "").strip():
            return True
        if (get_git_dir(common=True) / "objects" / "info" / "alternates").is_file():
            return True
        return has_promisor_remote()
    except Exception:
        return True


def says_corrupt(stop: GitError) -> bool:
    """Whether git named an object as damaged besides being stopped: the header of a damaged one can claim a size there is no memory for, and then that is the answer."""
    return "is corrupt" in str(stop)


def tips_lack_history(shas: "list[str]", *, promised: bool = False) -> bool:
    """True when git walked from *shas* and ended with an error, which is what a missing object gives.  A walk that took too long, or could not start, proves nothing.
    *promised*: what the server of a partial clone promised to have is not missing."""
    try:
        return run_git(["rev-list", "--objects", "--quiet", *(["--exclude-promisor-objects"] if promised else []), "--stdin"], input_bytes=("\n".join(dict.fromkeys(shas)) + "\n").encode("ascii"),
                       env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})[2] != 0          # the question is what is here: git is not to go and get it (from 2.44)
    except GitError as stop:
        return says_corrupt(stop)


def tips_are_locally_complete(shas: list[str] | str) -> bool:
    """True when the history reachable from *shas* is wholly in the object store.

    The fetch skip reasons from tip-commit *presence*, which implies a complete
    store only when nothing is missing underneath.  A fetch interrupted between
    two pack installs leaves the newest pack in place and an older one absent:
    the tip resolves, the parents do not, and every later fetch repeats the
    skip while git fails with "did not send all necessary objects" -- a clone
    wedged until the tip's objects are deleted by hand (REVIEW.sonnet-5.5 A2,
    reproduced).  Walking ``rev-list --objects`` over the tips closes the list:
    it dies with "Failed to traverse parents" on any missing commit or tree,
    which is exactly the question, and the walk itself costs seconds against
    the download the skip exists to avoid.  ``--not --all`` is deliberately
    *not* used: a local ref that already names the tip (the state after the
    interrupted fetch updates nothing, but any ref might) makes that form
    exclude the whole walk and answer empty success.

    Fails safe: anything but a clean walk -- a git error, a timeout, a
    non-object argument -- answers False, and the caller downloads.
    """
    if isinstance(shas, str):
        shas = [shas]
    candidates = [s for s in dict.fromkeys(shas) if s and HEX_SHA_RE.fullmatch(s)]
    if not candidates:
        return False
    try:
        _out, _err, code = run_git(["rev-list", "--objects", "--quiet", "--stdin"], input_bytes=("\n".join(candidates) + "\n").encode("ascii"))          # on stdin: many refs are too long for a command line
    except GitError:
        return False
    return code == 0


def get_objects_to_push(local_sha: list[str] | str, exclude_shas: list[str] | str | None = None) -> list[str]:
    """Find all git object lines reachable from local_sha but not in exclude_shas.

    local_sha may be a single SHA string or a list of SHAs (for multi-spec pushes).
    Preserves full '<sha> <path>' lines emitted by 'rev-list --objects' so that
    'pack-objects' receives file path hints for optimal delta compression windows.

    Exclusions that are not in the local object store are ignored rather than
    handed to git.  Over diverged history the remote tip can be a commit this
    clone has never fetched, and "rev-list --not <unknown>" fails with
    "bad object" instead of simply excluding nothing -- which made a legitimate
    force-push impossible.
    """
    if isinstance(local_sha, str):
        shas = [local_sha]
    else:
        shas = list(local_sha)
    unique_shas = list(dict.fromkeys(s for s in shas if s))
    if not unique_shas:
        return []

    # on stdin: every ref the log holds is an exclusion, too many for a command line
    wanted = unique_shas + [f"^{ex}" for ex in filter_existing_objects(exclude_shas)]
    out, err, code = run_git(["rev-list", "--objects", "--stdin"], input_bytes=("\n".join(wanted) + "\n").encode("utf-8"))
    if code != 0:
        raise GitError(f"Failed to list objects to push: {err.decode('utf-8', errors='replace')}")

    # Split on "\n" only: str.splitlines() also breaks on \x0b, \x0c, \x1c-\x1e,
    # NEL, the Unicode line and paragraph separators, which are legal in a file name, and the tail of
    # such a path then reached 'pack-objects' as a line that is not an object
    # id ("expected object ID, got garbage").  A path containing a real newline
    # leaves the same kind of tail; a line that does not start with an object
    # id is only the rest of a path hint, so it is dropped.
    objects = []
    for line in out.decode("utf-8", errors="surrogateescape").split("\n"):
        line = line.strip()
        if not line:
            continue
        head = line.split(None, 1)[0]
        if len(head) in (40, 64) and all(c in "0123456789abcdef" for c in head):
            objects.append(line)
    return objects


def pack_paths_from_output(out_dir: Path, stdout: str, *, expected_nonempty: bool = True) -> list[Path]:
    """Validate and return ``pack-<sha>.pack`` paths from ``git pack-objects`` stdout."""
    hashes = [h for h in stdout.split() if h]
    if expected_nonempty and not hashes:
        raise GitError("git pack-objects produced no packfiles")
    packs: list[Path] = []
    for pack_sha in hashes:
        pack_file = out_dir / f"pack-{pack_sha}.pack"
        idx_file = out_dir / f"pack-{pack_sha}.idx"
        if not pack_file.is_file():
            raise GitError(f"Expected packfile not created: {pack_file}")
        if not idx_file.is_file():
            _, err, code = run_git(["index-pack", "-o", str(idx_file), str(pack_file)])
            if code != 0:
                err_msg = err.decode("utf-8", errors="replace").strip()
                raise GitError(f"git index-pack failed: {err_msg}")
        if not idx_file.is_file():
            raise GitError(f"Expected pack index not created: {idx_file}")
        packs.append(pack_file)
    return packs


def _generate_packs_in_dir(
    tmp_dir: Path,
    object_shas: list[str],
    max_pack_bytes: int | None = None,
) -> list[tuple[str, Path, Path]]:
    """Helper to generate packfile(s) and index(es) in a target directory."""
    tmp_dir.mkdir(parents=True, exist_ok=True)
    pack_prefix = tmp_dir / "pack"

    # 'pack-objects --stdin' reads a line into a "40 + PATH_MAX + 2" buffer
    # (302 bytes where PATH_MAX is 260, i.e. git for Windows) and takes the rest
    # of an over-long line for the next one: "expected object ID, got garbage".
    # Thai paths are 3 bytes per character, so a 100-character name overflows.
    # The path is only a delta-window hint; such a line goes in as a bare id.
    encoded = [s.encode("utf-8", errors="surrogateescape") for s in object_shas]
    input_data = b"\n".join(
        b[: b.index(b" ")] if len(b) > _STDIN_LINE_MAX and b" " in b else b for b in encoded
    ) + b"\n"
    cmd = ["-c", f"core.bigFileThreshold={PACK_BIG_FILE_THRESHOLD}", "pack-objects"]
    if max_pack_bytes:
        cmd.append(f"--max-pack-size={max_pack_bytes}")
    cmd.append(str(pack_prefix))
    out, err, code = run_git(cmd, input_bytes=input_data)
    if code != 0:
        err_msg = err.decode("utf-8", errors="replace").strip()
        raise GitError(f"git pack-objects failed: {err_msg}")

    packs = pack_paths_from_output(tmp_dir, out.decode("utf-8", errors="replace"), expected_nonempty=True)
    return [
        (p.name[len("pack-"):-len(".pack")], p, p.with_suffix(".idx"))
        for p in packs
    ]


def _generate_pack_in_dir(
    tmp_dir: Path,
    object_shas: list[str],
    max_pack_bytes: int | None = None,
) -> tuple[str, Path, Path]:
    """Helper to generate packfile and index in a target directory."""
    return _generate_packs_in_dir(tmp_dir, object_shas, max_pack_bytes)[0]


def create_packfiles(
    object_shas: list[str],
    staged_dir: Path | str,
    max_pack_bytes: int | None = None,
) -> list[tuple[str, Path, Path]]:
    """Generate ``(pack_sha, pack_path, idx_path)`` for every pack written by ``git pack-objects``."""
    if not object_shas:
        return []
    return _generate_packs_in_dir(Path(staged_dir), object_shas, max_pack_bytes)


def create_packfile(
    object_shas: list[str],
    staged_dir: Path | str | None = None,
    max_pack_bytes: int | None = None,
) -> tuple[str, bytes | Path, bytes | Path]:
    """Generate a .pack file and corresponding .idx file for the given object SHAs.

    If *staged_dir* is provided, the pack and idx are created directly in that
    directory and their Path objects are returned, avoiding buffering the packfile
    into memory. Otherwise, returns (pack_sha, pack_bytes, idx_bytes).

    *max_pack_bytes* only takes effect with *staged_dir*: the in-memory form can
    only return one pack.  When the objects do not fit, further packs are left
    in *staged_dir* and the caller uploads every ``pack-*.pack`` found there.
    """
    if not object_shas:
        return "", b"", b""

    # Use .git directory as parent for temporary pack directory to guarantee
    # it resides on the same filesystem/drive, preventing cross-device 'Improper link' (EXDEV)
    # errors during git pack-objects atomic rename on Windows and multi-volume systems.
    try:
        tmp_parent = get_git_dir()
    except Exception:
        tmp_parent = None

    if staged_dir is not None:
        return _generate_pack_in_dir(Path(staged_dir), object_shas, max_pack_bytes)

    with scratch_folder("git-seaf-pack-", tmp_parent) as td:
        pack_sha, pack_file, idx_file = _generate_pack_in_dir(td, object_shas)
        pack_bytes = pack_file.read_bytes()
        idx_bytes = idx_file.read_bytes()
        return pack_sha, pack_bytes, idx_bytes


def install_packfile(
    pack_name: str,
    pack_bytes: bytes | Path | str,
    idx_bytes: bytes | Path | str | None = None,
    move: bool = False,
) -> None:
    """Install a packfile into the local repository's .git/objects/pack/.

    Accepts pack content either in-memory as bytes, or as a Path/str pointing
    to a staged file on disk, avoiding in-memory buffering for large packs.
    When ``move=True`` and disk paths are supplied, staged files are moved rather
    than copied, eliminating redundant disk I/O.

    The pack and its index are staged in a scratch directory and only moved to
    their final names once both are complete, so ``os.replace`` publishes them
    atomically.  This matters because cmd_fetch decides whether to download a
    pack by checking whether a file of that *name* already exists: a truncated
    .pack written straight to the final path would never be retried and would
    poison the object store permanently.  Nothing may appear at the final path
    until it is known-good.
    """
    git_dir = get_git_dir()
    # A linked worktree has its own git directory and no objects of its own: a pack installed there is never read.
    pack_dir = get_git_dir(common=True) / "objects" / "pack"
    pack_dir.mkdir(parents=True, exist_ok=True)

    # Name the repository explicitly, as filter_existing_objects does.  git
    # only exports GIT_DIR when the helper is launched *by* git, and both of
    # these commands need a repository as their context to know the object
    # format: index-pack would otherwise write a SHA-1 index for a SHA-256
    # pack, which is exactly the failure gc hit (D18/D24).  These are arguments
    # to git, not a command line -- run_git() supplies the leading "git".
    git_dir_args = ["--git-dir", str(git_dir)]

    base_name = pack_name.removesuffix(".pack").removesuffix(".idx")
    target_pack = pack_dir / f"{base_name}.pack"
    target_idx = pack_dir / f"{base_name}.idx"

    # Stage beside objects/ rather than inside objects/pack: git scans that
    # directory for pack-*.pack / pack-*.idx, and "git index-pack -o" insists
    # that the index it writes is named *.idx -- so a staged file cannot be
    # renamed out of the way there.  A sibling of objects/ is still on the same
    # filesystem, which is what keeps the final os.replace atomic.
    staging_dir = Path(tempfile.mkdtemp(prefix="grs-staging-", dir=str(git_dir)))          # no process in the name: git opens a path below it, and longer it passed 260 characters on Windows
    try:
        staged_pack = staging_dir / f"{base_name}.pack"
        staged_idx = staging_dir / f"{base_name}.idx"

        if isinstance(pack_bytes, (str, Path, os.PathLike)):
            if move:
                shutil.move(str(pack_bytes), str(staged_pack))
            else:
                shutil.copyfile(pack_bytes, staged_pack)
        else:
            staged_pack.write_bytes(pack_bytes)

        if idx_bytes:
            if isinstance(idx_bytes, (str, Path, os.PathLike)):
                if move:
                    shutil.move(str(idx_bytes), str(staged_idx))
                else:
                    shutil.copyfile(idx_bytes, staged_idx)
            else:
                staged_idx.write_bytes(idx_bytes)
            # Verify the index matches the packfile.
            try:
                code = run_git([*git_dir_args, "verify-pack", str(staged_idx)])[2]
            except GitStopped:          # a damaged index can claim a size there is no memory for: it is made again
                code = 1
            if code != 0:
                try:
                    staged_idx.unlink(missing_ok=True)
                except Exception:
                    pass
                _, err, code = run_git([*git_dir_args, "index-pack", "-o", str(staged_idx), str(staged_pack)])
                if code != 0:
                    raise GitError(f"git index-pack failed on installed pack: {err.decode('utf-8', errors='replace')}")
        else:
            # Generate index locally
            _, err, code = run_git([*git_dir_args, "index-pack", "-o", str(staged_idx), str(staged_pack)])
            if code != 0:
                raise GitError(f"git index-pack failed on installed pack: {err.decode('utf-8', errors='replace')}")

        # Both artefacts are complete; publish them.
        #
        # Order matters.  Git discovers packfiles by scanning for *.idx and
        # assumes the sibling .pack exists, so publishing the index first
        # exposes a window in which a concurrent process (git status, an IDE
        # fetch, git log) can list an idx whose pack is not there yet and die
        # with "cannot open packfile".  A pack without its idx, by contrast,
        # is simply ignored by git until the index lands -- so pack first,
        # idx second is the order with no observable broken state in between.
        #
        # git writes pack and index files read-only (0444) to protect them.  On
        # Windows `os.replace` onto a read-only destination fails with
        # "PermissionError: [WinError 5] Access is denied", so re-installing a
        # name that is already there -- a retry, or a forced re-fetch -- died
        # with a permission error naming neither git nor the cause.  POSIX
        # rename only needs write permission on the directory, so this is
        # Windows-only; clearing the bit is harmless everywhere else.
        for target in (target_idx, target_pack):
            try:
                target.chmod(0o644)
            except OSError:
                pass  # absent, or on a filesystem that cannot express this
        os.replace(staged_pack, target_pack)
        os.replace(staged_idx, target_idx)
    finally:
        # After a successful publish the staged files have been renamed away;
        # after a failure this is what keeps the final path clean for a retry.
        remove_tree(staging_dir)


def _config_get(key: str, *options: str) -> "tuple[bytes, bytes, int]":
    """``git config <options> --get <key>``, the one way a setting is read.

    ``git config`` looks for the repository of the folder it runs in even when it is asked for ``--global``, and one it cannot
    read (a ``.git`` file that points nowhere) ends it with status 128 before any file is read.  That is no answer
    about the setting: it was taken for "not a boolean" by one reader and for "unset" by the others.  So when git cannot read
    the repository, it is asked again without one, which leaves the settings of the account and the machine.
    Without ``HOME`` (some services) there is no account's file, so nothing is set in it."""
    args = ["config", *options, "--get", key]
    try:
        out, err, code = run_git(args)
        if code not in (0, 1) and run_git(["rev-parse", "--git-dir"])[2] != 0:
            out, err, code = run_git(["--git-dir", os.path.join(tempfile.gettempdir(), "grs-no-repository"), *args])
    except GitStopped as exc:          # not "unset": the readers say it
        return b"", str(exc).encode("utf-8"), 128
    if code not in (0, 1) and "--global" in options and b"$HOME" in err:
        code = 1
    return out, err, code


def _config_text(key: str, *options: str) -> "str | None":
    """The value of *key*, ``None`` when it is not set; one that git could not read is said, and then counts as not set."""
    out, err, code = _config_get(key, *options)
    if code not in (0, 1):
        sys.stderr.write(f"Warning: git could not read the setting {key} ({err.decode('utf-8', 'replace').strip()}); it counts as not set.\n")
        sys.stderr.flush()
    return out.decode("utf-8").strip() if code == 0 and out else None


def get_git_config(key: str, default: str | None = None) -> str | None:
    """Read a git configuration value."""
    value = _config_text(key)
    return default if value is None else value


def _trusted_config_value(key: str) -> str | None:
    """*key* from the machine owner's scopes only, or None when unset.

    Global is consulted before system because that is git's own precedence: a
    user's ``~/.gitconfig`` overrides ``/etc/gitconfig``.  Repository-local
    config is never read.
    """
    for scope in ("--global", "--system"):
        value = _config_text(key, scope)
        if value is not None:
            return value
    return None


def _git_bool(scopes: "tuple[str, ...]", key: str, default: bool) -> bool:
    """*key* as git itself reads a boolean (``--type=bool``): ``yes``, ``on``, ``1`` and a key with no value at all are true, ``no``, ``off``, ``0`` and ``key =`` are false.  The one reader of both
    :func:`get_git_config_bool` and :func:`get_trusted_git_config_bool`: a hand-rolled list of true words read a valueless key as unset (round 8, W167).  A value that is not a boolean is said and
    ignored.  *scopes* are tried in order (``("--global", "--system")``) or ``("",)`` for every scope."""
    for scope in scopes:
        out, err, code = _config_get(key, *([scope] if scope else []), "--type=bool")
        if code == 0:
            return out.decode("utf-8").strip() == "true"
        if code != 1:          # 1 is "unset" in this scope; a value that can be read without the type is one git cannot read as a boolean
            if _config_get(key, *([scope] if scope else []))[2] == 0:
                sys.stderr.write(f"Warning: {key} is not a boolean; using {default}.\n")
            else:
                sys.stderr.write(f"Warning: git could not read the setting {key} ({err.decode('utf-8', 'replace').strip()}); using {default}.\n")
            sys.stderr.flush()
            return default
    return default


def get_trusted_git_config_bool(key: str, default: bool = False) -> bool:
    """Read a boolean *security-relevant* git config value, ignoring repo-local config.

    `git config --get` reads every scope, including the `.git/config` of the
    repository being operated on.  That is the right behavior for tuning keys
    (lock timeouts, gc thresholds -- a repo-local value reaches only the
    checkout that set it, and the lease travels in the holder's ticket) but a
    trust-boundary inversion for the safety gates: a hostile or careless
    repository that ships `[seafile] skipsafetychecks = true` in its own
    config would otherwise disarm the guardrails for every helper operation
    launched from that checkout.  Keys read here answer only to the machine
    owner (system and global scopes) and the environment; the repository being
    cloned or pushed to never gets a vote.  DESIGN section 4.8 records the
    full split and its reasoning.
    """
    return _git_bool(("--global", "--system"), key, default)


def get_trusted_git_config_int(key: str, default: int) -> int:
    """Read an integer *security-relevant* git config value, ignoring repo-local config.

    The integer counterpart of :func:`get_trusted_git_config_bool`, and trusted
    for the same reason: ``seafile.gittimeout`` bounds how long a wedged git
    child may hold a remote lease, so the repository being operated on must not
    be the scope that answers.  A value that is not an integer is reported and
    ignored rather than silently becoming the default.
    """
    raw_value = _trusted_config_value(key)
    if raw_value is None:
        return default
    raw = raw_value
    try:
        return int(raw)
    except ValueError:
        sys.stderr.write(f"Warning: {key}='{raw}' is not an integer; using {default}.\n")
        sys.stderr.flush()
        return default


def get_git_config_bool(key: str, default: bool = False) -> bool:
    """Read a boolean git configuration value."""
    return _git_bool(("",), key, default)


def get_git_config_int(key: str, default: int) -> int:
    """Read an integer git configuration value."""
    val = get_git_config(key)
    if val is None:
        return default
    try:
        return int(val)
    except ValueError:
        # Out-of-range values are refused with a warning by RemoteConfig; a
        # value that is not a number at all deserves the same visibility --
        # a silent default reads exactly like the setting was honoured.
        sys.stderr.write(
            f"Warning: {key}='{val}' is not an integer; using {default}.\n"
        )
        sys.stderr.flush()
        return default


_C_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


def c_unquote(text: str) -> str | None:
    """Undo git's C-style quoting (``quote_c_style``); ``None`` if *text* is not that.

    The input is the whole quoted string, quotes included.  Octal escapes are
    bytes of the UTF-8 name, so they are joined before decoding.
    """
    if len(text) < 2 or not (text.startswith('"') and text.endswith('"')):
        return None
    body = text[1:-1]
    out = bytearray()
    i = 0
    while i < len(body):
        char = body[i]
        if char == '"':
            return None
        if char != "\\":
            out += char.encode("utf-8")
            i += 1
            continue
        code = body[i + 1:i + 2]
        if code in _C_ESCAPES:
            out.append(_C_ESCAPES[code])
            i += 2
            continue
        octal = body[i + 1:i + 4]
        if len(octal) != 3 or octal[0] not in "0123" or any(c not in "01234567" for c in octal):
            return None
        out.append(int(octal, 8))
        i += 4
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError:
        return None


def opened_as_another(path: str) -> "str | None":
    """The part of *path* that is listed in its folder under a name Windows does not open (a dot or a blank at the end): the path leads to the entry without it.  A shell fills in such names (W786)."""
    if os.name != "nt" or path.startswith("\\\\?\\"):
        return None
    head = path
    while head and os.path.dirname(head) != head:
        head, leaf = os.path.split(head)
        if leaf not in ("", ".", "..") and not leaf.strip(". "):          # nothing but dots and blanks: Windows opens the folder it stands in
            return os.path.join(head, leaf)
        if leaf[-1:] in (".", " ") and leaf.strip(". "):
            try:
                for listed in os.listdir(head):
                    if unicodedata.normalize("NFC", listed).lower() == unicodedata.normalize("NFC", leaf).lower():          # Windows tells no case apart, and a person types either
                        return os.path.join(head, listed)
            except OSError:          # the walk says what cannot be listed
                continue
    return None


_STALE_POINTERS_SAID: set[str] = set()


def _mode_at(path: Path) -> int:
    """``st_mode`` of *path*, 0 when nothing is there.  Anything else raises: ``Path.is_file`` answers False for it on Python 3.14,
    and "cannot look" is not "nothing there"."""
    from . import winpaths
    try:
        if os.name == "nt":          # the long-path form takes ".." literally, so it goes first
            path = winpaths.extended_path(Path(os.path.abspath(path)))
        return os.stat(winpaths.extended_path(path)).st_mode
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
