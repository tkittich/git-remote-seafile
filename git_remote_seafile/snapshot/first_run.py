"""Which folders a default exclude may leave out, the question a first run asks about them, and the warning about files that look like credentials."""

from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from .. import git_util
from .. import winpaths
from . import common
from . import embedded
from . import gitrun
from . import stage
from . import payload_restore
from . import prewrite
from .. import units
from . import virtualenv


#: The folder names ``--default-excludes`` may leave out, each folder judged on what it holds (``why_kept``): the non-glob entries of ``common.RECOMMENDED_EXCLUDES``, lower-cased,
#: because the exclude matcher folds case.  ``*.pyc`` is a file glob and is judged apart.
_DEFAULT_NAMES = frozenset(p.lower() for p in common.RECOMMENDED_EXCLUDES if not any(ch in p for ch in "*?["))

#: Outside a git repository a directory of this kind is build output only when it
#: sits beside a file that says a build produces it.
_PROJECT_MARKERS = (
    "pyproject.toml", "setup.py", "setup.cfg", "package.json", "CMakeLists.txt",
    "Makefile", "Cargo.toml", "pom.xml", "build.gradle", "go.mod",
)


def is_reproducible_directory(source: Path, rel: str) -> bool:
    """Whether *rel* is output that can be rebuilt, so leaving it out loses nothing.

    In a git repository: git has nothing to commit under it -- nothing tracked and
    nothing untracked that is not ignored.  A ``build/`` that holds a committed
    script, or new source the user has not committed yet, is not.  Outside a
    repository git cannot say, so a project file must sit beside it.  Cannot tell
    means no: the directory is captured and named (REVIEW.be01e37 sonnet D1).
    """
    parts = rel.split("/")[:-1]
    if any(prewrite.lstat_says(source.joinpath(*parts[:i]) / ".git") != "gone" for i in range(1, len(parts) + 1)):
        return False    # inside an embedded repository the outer one is silent: cannot tell (c305b0a fable-S4-1)
    if _holds_a_repository(source / rel, time.monotonic() + _MEASURE_SECONDS):
        return False    # a repository at or below it: git ignoring the folder says nothing about what that repository holds, and cannot tell means no
    if gitrun.repository_at(source):          # not ``(source / ".git").exists()``: a source that is a folder of a repository is in one too (round 8, R5-4a)
        proc = gitrun._run(
            ["git", "--literal-pathspecs", "-C", str(source), "ls-files", "-z", "-c", "-o",
             "--exclude-standard", "--directory", "--no-empty-directory", "--", rel],          # one file is enough to know: not every file under every junction (W650)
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


def tracked_why(tracked: "list[str]", pattern: Any) -> "str | None":
    """Why *pattern* (what a default would drop) is kept because of the source's own repository, or ``None``: it tracks a path the matcher would drop, or it cannot be told what it tracks.
    The matcher is the one that will leave it out: case and Unicode form included (round 8, R5-4d; round 10, R10-4)."""
    literal = isinstance(pattern, prewrite.AnchoredExclude) and not isinstance(pattern, prewrite.TypedAnchoredExclude)
    if literal:
        # A tracked case or Unicode twin still keeps the folder, but its spelling
        # must never go through the typed-pattern parser (round 13).
        pattern = prewrite.literal_exclude(embedded._skip_key(pattern))
    held = next((path for path in tracked if embedded.unknown_scope(path) is None and path != embedded.CANNOT_TELL
                 and stage.exclude_matches(embedded._skip_key(path) if literal else path, pattern)), None)
    if held is None:          # cannot tell what is tracked means keep (round 9, Opus); of a folder only: what is dropped in and around it, not in the whole source (round 12, W204)
        for item in tracked:
            scope = embedded.unknown_scope(item)
            if item == embedded.CANNOT_TELL or (scope is not None and not (isinstance(pattern, prewrite.AnchoredExclude) and not embedded.scopes_meet(scope, str(pattern)))):
                held = embedded.CANNOT_TELL
                break
    if held is None:
        return None
    if held == embedded.CANNOT_TELL:
        return ("the repositories inside the source could not all be looked through (the walk ran out of time, or git would not read one: a Warning above says which), "
                "so it cannot be told what they track, and a backup that drops committed source is not a backup")
    return f"the source's own git repository tracks {held!r}, and a backup that drops committed source is not a backup"


def why_kept(source: Path, rel: str, tracked: "list[str]") -> "str | None":
    """**The one judge** of a folder a default exclude would leave out: ``None`` when leaving it out loses nothing that cannot be made again, else the reason it is kept.  Used by the
    run (``cli_checks``), by the first-run offer and by the advice after a run (``stage.suggest_excludes``), so the three never disagree (round 12, P3-1, P3-2, P3-4: the B2 fix of
    round 11b had given the judgement to one route of the family, and the name routes still dropped ``.venv/NOTES.md``, ``__pycache__/README.txt`` and a ``.Venv`` that is no virtualenv).

    A folder is a virtualenv by what makes it one (a ``pyvenv.cfg`` and nothing a virtualenv does not make); ``.venv`` without one is not; ``__pycache__`` is bytecode only; the
    others by git's own answer or a project file beside them (``is_reproducible_directory``)."""
    held = tracked_why(tracked, prewrite.literal_exclude(rel))
    if held:
        return held
    name = rel.rsplit("/", 1)[-1].lower()
    if os.path.isfile(winpaths.extended_path(source / rel / "pyvenv.cfg")):
        foreign = virtualenv.foreign_entries(winpaths.extended_path(source / rel))
        if foreign:
            return (f"it holds a pyvenv.cfg and also {', '.join(foreign[:3])}{' ...' if len(foreign) > 3 else ''}, which no virtualenv makes, so it may be a project folder")
        return None
    if name == ".venv":
        return "it holds no pyvenv.cfg, so it is not a virtualenv, and it may hold your own files"
    if name == "__pycache__":
        other = _not_bytecode(source / rel)
        return None if other is None else f"it holds {other}, which Python's bytecode cache does not make"
    if is_reproducible_directory(source, rel):
        return None
    return "git does not ignore everything in it (or, outside a git repository, no project file sits beside it), so it may be source"


def _not_bytecode(folder: Path) -> "str | None":
    """The first thing under *folder* that is not a ``.pyc``/``.pyo`` file (a path relative to it), or ``None``; a folder that cannot be read is not bytecode."""
    stack = [folder]
    while stack:
        here = stack.pop()
        try:
            with os.scandir(winpaths.extended_path(here)) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(here / entry.name)
                    elif not (entry.is_file(follow_symlinks=False) and entry.name.lower().endswith((".pyc", ".pyo"))):
                        return repr(str((here / entry.name).relative_to(folder)).replace(os.sep, "/"))
        except OSError:
            return "a folder that could not be read"
    return None


def scan_first_run_candidates(
    source: Path,
    tracked: "list[str] | None" = None,
    excludes: "list[str] | None" = None,
    folder_pattern: "str | None" = None,
) -> "tuple[list[tuple[str, str | None]], str | None]":
    """Single ``walk_long`` pass collecting ``default_exclude_candidates`` and, when *folder_pattern* is set, the first folder matching it."""
    import fnmatch

    if tracked is None:
        tracked = stage.source_tracked_paths(source)
    found: list[tuple[str, str | None]] = []
    active_candidate: str | None = None
    matched_folder: str | None = None
    pat_low = folder_pattern.lower() if folder_pattern is not None else None
    root = str(source)
    for dirpath, dirnames, filenames in payload_restore.walk_long(root, onerror=(lambda _exc: None) if excludes is None else prewrite.stop_if_unlisted(source, excludes)):
        rel = payload_restore.below(dirpath, root).replace(os.sep, "/")
        if pat_low is not None and matched_folder is None:
            for d in dirnames:
                if fnmatch.fnmatchcase(d.lower(), pat_low):
                    matched_folder = d if rel == "." else f"{rel}/{d}"
                    break
        if active_candidate is not None and not (rel == active_candidate or rel.startswith(active_candidate + "/")):
            active_candidate = None
        in_candidate = active_candidate is not None
        if not in_candidate and rel != "." and ("pyvenv.cfg" in filenames or os.path.basename(dirpath).lower() in _DEFAULT_NAMES):
            found.append((rel, why_kept(source, rel, tracked)))
            active_candidate = rel
            if pat_low is None or matched_folder is not None:
                dirnames[:] = []
                continue
        dirnames[:] = [d for d in dirnames if d != ".git"]
    return sorted(found), matched_folder


def default_exclude_candidates(source: Path, tracked: "list[str] | None" = None, excludes: "list[str] | None" = None) -> "list[tuple[str, str | None]]":
    """``(folder, why it is kept or None)`` for every folder under *source* a default exclude would leave out: one named like the recommended ones, or holding a ``pyvenv.cfg`` (any name).
    The walk does not enter a candidate, ``.git`` or a link to a folder.  With *excludes*, a run's, a folder that cannot be listed stops it; without, for a question or advice, nothing in
    it is a candidate."""
    found, _folder = scan_first_run_candidates(source, tracked, excludes)
    return found


def folders_named_like(source: Path, pattern: str, excludes: "list[str] | None" = None) -> "str | None":
    """The first *folder* under *source* whose name the glob *pattern* matches (``*.pyc`` also names a folder ``data.pyc``, whose files the matcher would drop), or ``None``.
    With *excludes*, a run's, a folder that cannot be listed stops it (W789); without, nothing is stored and the run that does will stop."""
    import fnmatch
    root = str(source)
    for dirpath, dirnames, _files in payload_restore.walk_long(root, onerror=(lambda _exc: None) if excludes is None else prewrite.stop_if_unlisted(source, excludes)):
        rel = payload_restore.below(dirpath, root).replace(os.sep, "/")
        for d in dirnames:
            if fnmatch.fnmatchcase(d.lower(), pattern.lower()):
                return d if rel == "." else f"{rel}/{d}"
        dirnames[:] = [d for d in dirnames if d != ".git"]
    return None


def reproducible_candidates(source: Path) -> list[tuple[str, int | None]]:
    """``(path, bytes)`` of each directory a first run would offer to leave out: those ``default_exclude_candidates`` judges can be left out, and no others.  Bytes is None when the
    measurement ran out of time."""
    deadline = time.monotonic() + _MEASURE_SECONDS
    return [(rel, _directory_bytes(str(source / rel), deadline)) for rel, why in default_exclude_candidates(source) if why is None]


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
        interactive = sys.stdin is not None and sys.stdin.isatty() and sys.stdout is not None and sys.stdout.isatty()
    if not interactive:
        return
    candidates = reproducible_candidates(source)
    if not candidates:
        return
    print("These directories look reproducible and are usually not worth backing up:")
    for rel, size in candidates[:12]:
        print(f"  {rel}  ({units.format_bytes(size) if size is not None else 'size not measured'})")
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
            git_util.write_atomic(local_file, f"{digest}\n".encode("ascii"))
        except OSError:
            pass   # the warning is said again next time: the safe side
    elif remember:
        gitrun.git(git_dir, work_tree, ["config", _SECRETS_KEY, digest], cwd=work_tree, check=False)
