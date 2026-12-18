from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from . import common
from . import embedded
from . import gitrun
from . import stage
from . import payload_restore
from . import prewrite
from . import remote_ops


#: Directory names a first interactive run offers to leave out: the ones
#: ``--default-excludes`` would add that are directories (``*.pyc`` is a file glob).
_OFFERED_DIRECTORY_NAMES = frozenset(
    p for p in common.RECOMMENDED_EXCLUDES if not any(ch in p for ch in "*?[")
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
    for dirpath, dirnames, _files in payload_restore.walk_long(root):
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


#: What a virtualenv's own folder holds (``python -m venv``, virtualenv, uv, conda's venv-style layout).  Anything else in a folder that has a ``pyvenv.cfg`` is somebody's work:
#: ``python -m venv .`` in a project folder puts the config beside ``main.py`` (round 11b, Opus B2: the whole project folder was left out, exit 0).
_VENV_ENTRIES = frozenset({
    "bin", "scripts", "lib", "lib64", "include", "share", "etc", "man", "pyvenv.cfg", ".gitignore", "cachedir.tag", ".lock", "__pycache__",
})


def not_part_of_a_virtualenv(source: Path, rel: str) -> list[str]:
    """The entries of the folder *rel* (which holds a ``pyvenv.cfg``) that no virtualenv makes; empty when it is a pure one.  A folder that cannot be read is not pure."""
    try:
        names = os.listdir(payload_restore.extended_path(source / rel))
    except OSError:
        return ["(the folder could not be read)"]
    return sorted(n for n in names if n.lower() not in _VENV_ENTRIES)


def files_named(source: Path, names: "frozenset[str] | set[str]") -> dict[str, str]:
    """``{name: first path}`` of every *file* (not a folder) under *source* whose name is one of *names*: a bare-name exclude drops a file too (round 11b, Opus B2: a ``.venv`` file).
    The walk does not enter ``.git`` or a folder with one of the names (those are what the names are for)."""
    found: dict[str, str] = {}
    root = str(source)
    for dirpath, dirnames, filenames in payload_restore.walk_long(root):
        rel = os.path.relpath(dirpath, root).replace(os.sep, "/")
        for name in filenames:
            if name in names and name not in found:
                found[name] = name if rel == "." else f"{rel}/{name}"
        dirnames[:] = [d for d in dirnames if d != ".git" and d not in names]
    return found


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
    if _holds_a_repository(source / rel, time.monotonic() + _MEASURE_SECONDS):
        return False    # a repository at or below it: git ignoring the folder says nothing about what that repository holds, and cannot tell means no
    if gitrun.repository_at(source):          # not ``(source / ".git").exists()``: a source that is a folder of a repository is in one too (round 8, R5-4a)
        proc = gitrun._run(
            ["git", "--literal-pathspecs", "-C", str(source), "ls-files", "-z", "-c", "-o",
             "--exclude-standard", "--", rel],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        return proc.returncode == 0 and not proc.stdout.strip(b"\0")
    parent = source / rel.rpartition("/")[0]
    return any((parent / marker).is_file() for marker in _PROJECT_MARKERS)


#: Measuring the candidates must not make the prompt the slow part of a first run.
_MEASURE_SECONDS = 5.0


def _holds_a_repository(path: Path, deadline: float) -> bool:
    """Whether a ``.git`` is at *path* or anywhere below it; ``True`` also when the walk ran out of time or could not look (cannot tell means yes)."""
    stack = [str(path)]
    while stack:
        if time.monotonic() > deadline:
            return True
        try:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    if entry.name == ".git":
                        return True
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                    except OSError:
                        return True
        except OSError:
            return True
    return False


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
    tracked = stage.source_tracked_paths(source)
    if embedded.CANNOT_TELL in tracked:          # nothing can be offered as untracked: --default-excludes would keep it all, and recommending it would go round in a circle (round 9, Opus)
        return []
    deadline = time.monotonic() + _MEASURE_SECONDS
    found: list[tuple[str, int | None]] = []
    root = str(source)
    for dirpath, dirnames, filenames in payload_restore.walk_long(root):
        rel = os.path.relpath(dirpath, root).replace(os.sep, "/")
        if rel != "." and ("pyvenv.cfg" in filenames or os.path.basename(dirpath) in _OFFERED_DIRECTORY_NAMES):
            if (not any(stage.exclude_matches(path, prewrite.literal_exclude(rel)) for path in tracked)          # the matcher that will leave it out: case and Unicode form included (round 10, R10-4)
                    and not ("pyvenv.cfg" in filenames and not_part_of_a_virtualenv(source, rel))          # a folder with a config and other things is a project, not an environment (B2)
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
        print(f"  {rel}  ({remote_ops.human_bytes(size) if size is not None else 'size not measured'})")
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


def refuse_secrets(secrets: list[str]) -> None:
    """``--refuse-secrets``: end the run when a captured path looks like a credential.

    Said before the branch moves (nothing but unreferenced objects is left in the vault) and before any
    push, on every run: the flag is a request, so it is not silenced by having been warned once.
    """
    if not secrets:
        return
    shown = "\n".join(f"  {path}" for path in secrets[:20])
    more = f"\n  ... and {len(secrets) - 20} more" if len(secrets) > 20 else ""
    raise common.SnapshotError(
        f"--refuse-secrets: {len(secrets)} captured path(s) look like credentials, and git history is "
        f"permanent:\n{shown}{more}\nLeave them out with --exclude <path> (nothing was pushed and the branch "
        "did not move), or drop --refuse-secrets to capture them with a warning."
    )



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
    from . import run_settings
    digest = hashlib.sha256("\n".join(sorted(secrets)).encode("utf-8", "surrogateescape")).hexdigest()
    local_file = git_dir / _SECRETS_LOCAL_FILE
    if local:
        try:
            seen = local_file.read_text(encoding="ascii").strip()
        except (OSError, ValueError):
            seen = ""
    else:
        seen = run_settings._read_config_key(git_dir, _SECRETS_KEY)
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
        gitrun.git(git_dir, work_tree, ["config", _SECRETS_KEY, digest], cwd=work_tree, check=False)
