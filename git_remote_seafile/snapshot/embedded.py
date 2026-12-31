"""Repositories inside the source, whose files are captured as plain files, and names that differ only in case."""

from __future__ import annotations

import ctypes
import fnmatch
import os
import time
import stat
import struct
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .. import git_util
from . import common
from . import gitrun
from . import prewrite
from . import stage


# -- Embedded repositories (see 70_stage.py) ---------------------------------------


def embedded_repositories(git_dir: Path, work_tree: Path) -> list[str]:
    """Paths the vault index holds as gitlinks (``160000``): a repository, not its files."""
    listing = gitrun.git(git_dir, work_tree, ["ls-files", "-s", "-z"], cwd=work_tree).stdout
    found: list[str] = []
    for entry in listing.split("\0"):
        meta, _sep, path = entry.partition("\t")
        if path and meta.startswith("160000 "):
            found.append(path)
    return found


def _files_of_repository(
    root: Path, prefix: str, unreadable: "list[str] | None" = None, excludes: "list[str] | None" = None, junctions: "list[str] | None" = None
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

    ``junctions`` collects the Windows junctions that were not followed, which the caller says (as it does for those of the outer tree).
    """
    from . import payload_restore
    found: list[str] = []

    def _deny(err: OSError) -> None:
        if unreadable is not None:
            # The directory that could not be opened, so --exclude on it (as the error says) can match it.
            named = os.fspath(err.filename) if getattr(err, "filename", None) else ""
            try:
                rel = payload_restore.below(named, root).replace(os.sep, "/") if named else ""
            except ValueError:
                rel = ""
            unreadable.append(
                f"{prefix}/{rel}".rstrip("/") if rel and not rel.startswith("..") else prefix.rstrip("/")
            )

    for dirpath, dirnames, filenames in payload_restore.walk_long(root, onerror=_deny):
        keep: list[str] = []
        for name in dirnames:
            full = os.path.join(dirpath, name)
            if name == ".git":
                continue
            if excludes and stage.is_left_out(f"{prefix}/{payload_restore.below(full, root)}".replace(os.sep, "/"), excludes):
                continue  # left out on purpose: do not open it, and do not fail on it (gemini-S1-2)
            try:
                is_link = os.path.islink(payload_restore.extended_path(Path(full)))
                is_reparse = git_util.leads_elsewhere(os.lstat(payload_restore.extended_path(Path(full))))
            except OSError:
                # Not "vanished": a path the stat cannot reach (past 260 characters without
                # long-path support) read so dropped the folder and everything under it with
                # exit 0 (fable-G0.2).  A real vanish is also reported; running again settles it.
                if unreadable is not None:
                    unreadable.append(f"{prefix}/{payload_restore.below(full, root)}".replace(os.sep, "/"))
                continue
            if is_link:
                found.append(f"{prefix}/{payload_restore.below(full, root)}".replace(os.sep, "/"))
            elif not is_reparse:
                keep.append(name)
            elif junctions is not None:
                junctions.append(f"{prefix}/{payload_restore.below(full, root)}".replace(os.sep, "/"))          # not followed, and not silent either
        dirnames[:] = keep
        for name in filenames:
            if name == ".git":  # a submodule's or linked worktree's pointer file
                continue
            full = os.path.join(dirpath, name)
            if _is_special_file(full):  # git skips a FIFO or socket; update-index refuses one (fable-S1-7)
                continue
            found.append(f"{prefix}/{payload_restore.below(full, root)}".replace(os.sep, "/"))
    return found


def _is_special_file(path: str) -> bool:
    """A FIFO, socket or device node: not something git records, so not something to hand ``update-index``."""
    from . import payload_restore
    try:
        mode = os.lstat(payload_restore.extended_path(Path(path))).st_mode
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
    from . import payload_restore
    if _skip_key(a) != _skip_key(b):
        return False
    try:
        return os.path.samestat(os.lstat(payload_restore.extended_path(work_tree / a)), os.lstat(payload_restore.extended_path(work_tree / b)))
    except OSError:
        return False


def inline_embedded_repositories(
    git_dir: Path,
    work_tree: Path,
    excludes: list[str],
    skip_paths: "frozenset[str] | None" = None,
    extra_dirs: "list[str] | None" = None,
    unreadable: "list[str] | None" = None,
    before: "dict[str, list[str]] | None" = None,
    large: "Callable[[list[str]], set[str]] | None" = None,
    folded: bool = False,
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

    *before*: what :func:`nested_files` found before git listed the rest.  One of those that is gone may have been renamed to a folder this walk had passed, so it walks again, and what is
    in no place in the end is said: git names a nested repository only as a whole, so nothing else saw it go (W815).  *large*: see :func:`stage._leave_out_large`.
    """
    links = embedded_repositories(git_dir, work_tree)
    for extra in extra_dirs or ():
        if extra not in links and not any(_one_directory(work_tree, extra, link) for link in links):
            links.append(extra)  # a repository with no commit has no gitlink
    if not links:
        return []
    stage.drop_from_index(git_dir, work_tree, links)
    wanted: "set[str]" = set()
    report: list[tuple[str, int]] = []
    junctions: list[str] = []
    for link in links:
        root = work_tree / link
        listed = list((before or {}).get(link, []))
        files: "list[str]" = []
        for _again in range(4):
            passed: "list[str]" = []
            files = _to_store(work_tree, root, link, excludes, skip_paths, unreadable, passed) if _folder_is_there(root, link, unreadable) else []
            if unreadable and link in unreadable:          # the run ends for it
                break
            wanted.update(listed)
            here = set(files)
            if not any(path not in here and prewrite.lstat_says(work_tree / path) == "gone" for path in listed):
                break
            listed = files
        junctions += passed
        if large:
            became = large(files)
            files, wanted = [path for path in files if path not in became], wanted - became
        wanted.update(files)
        if os.name == "nt":
            files = leave_out_unaddressable(files, [], unreadable if unreadable is not None else [])[0]
        for start in range(0, len(files), stage._INDEX_BATCH):
            batch = files[start : start + stage._INDEX_BATCH]
            gitrun.git(
                git_dir,
                work_tree,
                ["update-index", "--add", "--remove", "-z", "--stdin"],          # one that is gone by now is said below
                cwd=work_tree,
                stdin="\0".join(batch) + "\0",
                # It hashes and writes the objects, so growth is measurable: the watchdog, not the plain
                # wall clock, bounds a batch of large files (review c305b0a fable-S1-6).
                status="staging an embedded repository",
                measure_dir=git_dir / "objects",
            )
        report.append((link, len(files)))
    if os.name == "nt":
        wanted = set(leave_out_unaddressable(sorted(wanted), [], [])[0])
    missed = stage._store_what_was_missed(git_dir, work_tree, wanted, stage.index_paths(git_dir, work_tree), folded)
    if unreadable is not None:
        unreadable.extend(missed)
    if junctions:
        _say_inner_junctions(junctions)
    return report


def _say_inner_junctions(junctions: "list[str]") -> None:
    print(f"\nWarning: {len(junctions)} folder(s) inside a nested repository are Windows junctions and were not captured (their contents are somewhere else):\n  "
          + "\n  ".join(junctions[:10]) + (f"\n  ... and {len(junctions) - 10} more" if len(junctions) > 10 else "")
          + "\nMove what they point at inside the tree, or --exclude the junction.")


def _to_store(work_tree: Path, root: Path, link: str, excludes: "list[str]", skip_paths: "frozenset[str] | None", unreadable: "list[str] | None", junctions: "list[str] | None") -> "list[str]":
    """The files of the nested repository *link* that go into the snapshot."""
    from . import payload_manifest
    skipped = payload_skip_matcher(work_tree, skip_paths)
    return [
        path for path in _files_of_repository(root, link, unreadable, excludes, junctions)
        if not stage.is_left_out(path, excludes)
        and not skipped(path)
        and not payload_manifest.not_text(path)          # said for the whole tree by say_names_that_are_not_text; handed to git it ended the run in a traceback (W374)
    ]


def nested_files(work_tree: Path, repositories: "list[str]", stored: "set[str]", excludes: "list[str]", skip_paths: "frozenset[str] | None") -> "dict[str, list[str]]":
    """``{nested repository: its files}`` of the outermost ones of *repositories* (:func:`look_over`).  Not of one that has files among the *stored* paths: git lists those itself, like the
    rest of the tree.  What cannot be read is left to the walk that stores."""
    found: "dict[str, list[str]]" = {}
    known = {path[:at] for path in stored for at, char in enumerate(path) if char == "/"} if any(repositories) else set()
    for link in sorted(filter(None, repositories)):
        if link not in known and not any(link.startswith(outer + "/") for outer in found):
            found[link] = _to_store(work_tree, work_tree / link, link, excludes, skip_paths, None, None)
    return found


def _folder_is_there(root: Path, link: str, unreadable: "list[str] | None") -> bool:
    """Whether the repository at *root* can be walked.  ``is_dir`` says no for a folder that cannot be looked at, and also past 260 characters without ``extended_path`` (fable-G0.1): the
    repository was left out with exit 0 (W783).  Only one that is gone holds nothing; one that cannot be looked at stops the run, and so does another thing in its place."""
    from . import payload_restore
    try:
        if stat.S_ISDIR(os.stat(payload_restore.extended_path(root)).st_mode):
            return True
    except OSError:
        said = prewrite.lstat_says(root)
        if said == "gone":
            return False
        if unreadable is not None:
            unreadable.append(link)
            return False
    raise common.SnapshotError(f"{link} was a git repository when the run listed the tree and is something else now, or cannot be read. Run it again")


def not_repositories(work_tree: Path, report: "list[tuple[str, int]]") -> list[tuple[str, int]]:
    """The entries of *report* whose ``.git`` is a folder that holds no ``HEAD``: somebody's own folder, not a repository (``notes/.git/todo.txt``).  Git never stores a path with a ``.git``
    component, so what is in it is **not in the snapshot**, and the note about a repository's history was not true of it (round 12, P3-8)."""
    from . import payload_restore
    found = []
    for path, count in report:
        dot_git = payload_restore.extended_path(work_tree / path / ".git")
        if (os.path.isdir(dot_git) and not os.path.lexists(payload_restore.extended_path(work_tree / path / ".git" / "HEAD"))
                or os.path.isfile(dot_git) and not _points_at_a_repository(str(dot_git))):          # a text file somebody named .git (W406)
            found.append((path, count))
    return found


def _points_at_a_repository(dot_git: str) -> bool:
    try:
        with open(dot_git, "rb") as handle:
            return handle.read(8) == b"gitdir: "
    except OSError:
        return True          # not known: left as a repository


def embedded_note(report: list[tuple[str, int]]) -> str:
    """The notice printed when embedded repositories were captured as plain files."""
    lines = [
        "\nNote: these paths are embedded git repositories.  Their files were captured "
        "as ordinary\nfiles; their .git directories (history, branches, stashes) were not:"
    ]
    lines += [f"  {path} ({count} file(s))" for path, count in report]
    lines.append("  Back the history up separately.")
    return "\n".join(lines)


def say_junctions(behind: "list[str]") -> None:
    """Warn of what is behind a junction (or is one) and is in no snapshot; nothing of what an exclude covers."""
    if behind:
        print(
            f"\nWarning: {len(behind)} path(s) are behind a Windows junction and were not "
            f"captured (git would follow the junction, the payload walk does not, so "
            f"neither is done):\n  " + "\n  ".join(behind[:10])
            + (f"\n  ... and {len(behind) - 10} more" if len(behind) > 10 else "")
            + "\nMove what they point at inside the tree, or --exclude the junction."
        )


def _junction_filter(work_tree: Path) -> Any:
    """A predicate: is this index path behind a Windows junction (a reparse-point directory)?

    Symlinks are not junctions (git stores a symlink as itself); only a
    directory reparse point that is not a symlink is followed by git for
    Windows and by nothing else here.
    """
    from . import payload_restore
    cache: dict[str, bool] = {}

    def is_junction(directory: str) -> bool:
        if directory not in cache:
            try:
                st = os.lstat(payload_restore.extended_path(work_tree / directory))
                cache[directory] = git_util.leads_elsewhere(st) and not stat.S_ISLNK(st.st_mode)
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


def say_names_that_are_not_text(lost: "list[str]") -> bool:
    """Warn of every Windows name that is not valid text: git leaves it out without a word (W340).  True when a
    folder is among them: git may then complain of a folder under a spelling that is not there."""
    if lost:
        print(
            f"\nWarning: {len(lost)} path(s) have names that are not valid text (half an emoji, or another cut character) "
            "and were not captured:\n  " + "\n  ".join(ascii(rel) for rel in lost[:10])
            + (f"\n  ... and {len(lost) - 10} more" if len(lost) > 10 else "")
            + "\nRename them to include them, or --exclude them to stop this warning."
        )
    return any(rel.endswith("/") for rel in lost)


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
    from . import payload_manifest
    gone = {path for path in (*candidates, *nested) if payload_manifest.windows_name_problem(path.rstrip("/")) is not None}
    for folder in [d for d in unreadable if payload_manifest.windows_name_problem(d) is not None]:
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
    from . import payload_restore
    exists: dict[str, bool] = {}
    roots: set[str] = set()
    for path in paths:
        prefix = ""
        for part in path.split("/")[:-1]:
            prefix = f"{prefix}/{part}" if prefix else part
            if prefix not in exists:
                exists[prefix] = os.path.lexists(payload_restore.extended_path(work_tree / prefix / ".git"))
            if exists[prefix]:
                roots.add(prefix)
    return sorted(roots)


def handle_embedded_repositories(
    git_dir: Path,
    work_tree: Path,
    excludes: list[str],
    skip_paths: "frozenset[str] | None",
    *,
    extra_dirs: "list[str] | None" = None,
    report: "list[tuple[str, int]] | None" = None,
    unreadable: "list[str] | None" = None,
    repositories: "list[str] | tuple[str, ...]" = (),
    before: "dict[str, list[str]] | None" = None,
    large: "Callable[[list[str]], set[str]] | None" = None,
    folded: bool = False,
) -> None:
    """Leave the index holding the files of every embedded repository.

    Gitlinks and repositories with no commit are included.  ``report`` receives
    ``(directory, files)`` for every embedded repository whose files are in the
    snapshot, on every run (the note that their history is not captured used to
    be printed on the first run only).  ``unreadable`` is the list
    build_snapshot's refusal reads: a directory inside an embedded repository the
    walk cannot open lands there, because git's own warning cannot see inside one.
    ``repositories`` is every folder with a ``.git`` that the source holds (:func:`look_over`): one of which nothing is in the index is reported too, with no file (W648).
    """
    inline_embedded_repositories(
        git_dir, work_tree, excludes, skip_paths, extra_dirs, unreadable, before, large, folded
    )
    paths = stage.index_paths(git_dir, work_tree)
    if embedded_roots(paths, work_tree):
        # A repository renamed by case is staged under its new name only now, after the run's own
        # clean-up of old spellings: without this its files were recorded twice.
        drop_twin_spellings(git_dir, work_tree)
        paths = stage.index_paths(git_dir, work_tree)
    # Outermost repositories only: a repository inside another is part of that
    # one's files, and its own gitlink would make "a file and a directory".
    outer: list[str] = []
    for root in embedded_roots(paths, work_tree):
        if not any(root.startswith(kept + "/") for kept in outer):
            outer.append(root)
    bare: "list[str]" = []
    for root in sorted(repositories):          # "" is the source itself: its history is the user's to keep, and only a .git that is no repository is told of it
        if root not in outer and (not_repositories(work_tree, [(root, 0)]) or root and not any(root.startswith(kept + "/") for kept in outer)):
            bare.append(root)
    if report is not None:
        report.extend((root, 0) for root in bare)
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
    if report is not None:
        for root in outer:
            report.append((root, len(under[root])))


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
    said = gitrun.ask_repository(source, ["ls-files", "-z", "-o", "--exclude-standard", "--directory"], of_the_work_tree=True) or ""
    found: list[str] = []
    for entry in said.split("\0"):
        rel = entry.rstrip("/")
        if not rel or not entry.endswith("/"):
            continue
        dot_git = prewrite.lstat_says(source / rel / ".git")
        if dot_git == "unreadable":          # a look that fails once is not "no repository": what it tracks was then left out as build output (W802)
            dot_git = prewrite.lstat_says(source / rel / ".git")
        if dot_git != "there":          # gone, or a folder this account may not enter (``chmod 0``): the run refuses that or has it excluded, and what it holds is not in the snapshot either way (found by the Linux gates, round 12 part 5)
            continue
        found.extend(_from_the_root(rel, _tracked_of_nested(source / rel, rel)))
    return found


def _from_the_root(rel: str, paths: "list[str]") -> "list[str]":
    """The paths of a repository inside the source, from the source's root; what could not be told stays what could not be told, **and says where** (``<folder>/<CANNOT_TELL>``): a
    folder git will not read keeps what a default would drop in and around that folder, not in the whole source (round 12, W204)."""
    return [f"{rel}/{CANNOT_TELL}"] if CANNOT_TELL in paths else [f"{rel}/{path}" for path in paths]


def unknown_scope(item: str) -> "str | None":
    """The folder an item of the tracked list says it could not look through, or ``None`` when it is a path (or the bare :data:`CANNOT_TELL`, which is the whole source)."""
    return item[:-len(CANNOT_TELL) - 1] if item.endswith("/" + CANNOT_TELL) else None


def scopes_meet(scope: str, path: str) -> bool:
    """Whether leaving *path* out could drop something inside the folder *scope*: the same folder, one inside it, or one that holds it.  Case is not told apart (a keep is never narrower)."""
    a, b = _skip_key(scope), _skip_key(path)
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def _tracked_of_nested(folder: Path, rel: str) -> list[str]:
    """What a repository inside the source tracks.  One git cannot read is said, not fatal: a stale worktree link must not stop every backup."""
    try:
        said = gitrun.ask_repository(folder, ["ls-files", "-z"], of_the_work_tree=True, only_here=True)          # one with a broken .git was answered by the one around it: "tracks nothing"
        if said is None:          # a folder with a .git that git will not read as a repository (a broken pointer): what it tracks is not known, and not known means keep (round 10, R10-4)
            print(f"Warning: git cannot read the repository in {rel}, so --default-excludes keeps what it would have left out there.", file=sys.stderr, flush=True)
            return [CANNOT_TELL]
    except common.SnapshotError as exc:
        print(f"Warning: git cannot list what {rel} tracks, so --default-excludes keeps what it would have left out. {exc}", file=sys.stderr, flush=True)
        return [CANNOT_TELL]          # not nothing: what it tracks is unknown, and unknown means keep (round 10, R10-4)
    return [p for p in said.split("\0") if p]


#: Put in the list of tracked paths when the walk for repositories ran out of its time: nothing can then be said to be untracked, and a recommended exclude is not applied (cannot tell means keep).
CANNOT_TELL = "<the tree could not be looked through for repositories in time>"


def embedded_tracked_paths_walk(source: Path, budget: float = 8.0, excludes: "list[str] | None" = None) -> list[str]:
    """Paths tracked by the repositories found under a source that is not itself a repository.

    The same question as ``embedded_tracked_paths``, asked of a plain folder: there is no outer repository
    to list the nested ones, so the folder is walked (not into ``.git``).  A repository found lists what it
    tracks, and the walk goes on below it: it does not list the repositories inside *it*, and a repository
    inside ``node_modules`` is as much the person's as any other (round 8, R5-4b and R5-4c).  Without it the
    fixed excludes were held against nothing and dropped what a nested repository had committed (AA73, the
    non-repository variant of fable-S4-1).  The walk has *budget* seconds; past it :data:`CANNOT_TELL` is added.
    A folder that cannot be listed stops a run, which gives its *excludes*; ``status`` and advice give none, and what they say of the rest stays true.
    """
    from . import payload_restore
    root = str(source)
    found: list[str] = []
    deadline = time.monotonic() + budget
    for dirpath, dirnames, files in payload_restore.walk_long(root, onerror=(lambda _exc: None) if excludes is None else prewrite.stop_if_unlisted(source, excludes)):
        if time.monotonic() > deadline:
            found.append(CANNOT_TELL)
            break
        if dirpath != root and any(name.lower() == ".git" for name in (*dirnames, *files)) and prewrite.lstat_says(Path(dirpath) / ".git") != "gone":
            rel = payload_restore.below(dirpath, root).replace(os.sep, "/")
            found.extend(_from_the_root(rel, _tracked_of_nested(Path(dirpath), rel)))
        dirnames[:] = [name for name in dirnames if name != ".git"]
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
    from . import payload_restore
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
                    listings[folder] = {unicodedata.normalize("NFC", n) for n in os.listdir(payload_restore.extended_path(work_tree / folder))}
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
                here = os.lstat(payload_restore.extended_path(work_tree / path))
                if any(os.path.samestat(here, os.lstat(payload_restore.extended_path(work_tree / new))) for new in live):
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
        if isinstance(pattern, prewrite.AnchoredExclude) or not name.startswith("/"):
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
    rules = gitrun.config_said(git_dir, work_tree, ["--bool", "--get-regexp", r"^(core\.ignorecase|snapshot\.casepairs)$"], cwd=work_tree)
    if not any(line.endswith(" true") for line in rules.splitlines()):
        return
    entries = [p for p in gitrun.git(git_dir, work_tree, ["ls-files", "-z"], cwd=work_tree).stdout.split("\0") if p]
    old = old_spellings(work_tree, entries)
    if old:
        stage.drop_from_index(git_dir, work_tree, old)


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
    from . import payload_restore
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
            here = os.lstat(payload_restore.extended_path(work_tree / path))
            return any(os.path.samestat(here, os.lstat(payload_restore.extended_path(work_tree / other)))
                       for other in others)
        except OSError:
            return False   # kept: at worst a file in git and the manifest, never in neither

    return skipped


# -- One look over the source before it is staged: what git would follow, leave out or not see changed ------------------------------

#: In the vault's ``.git``: the junctions of the source, as patterns for ``git ls-files -o``.
_JUNCTIONS = "seafile-junctions"
#: In the vault's ``.git``: the newest change time NTFS gave for a file of the source when a run last looked.
_LOOKED = "seafile-changes-seen"


@dataclass
class Look:
    """What one walk of the source found; paths with ``/``, below the source."""

    junctions: "list[str]" = field(default_factory=list)          # every one, also below an excluded folder
    repositories: "list[str]" = field(default_factory=list)          # the folders with a ``.git`` in them, "" for the source; none that an exclude covers
    not_text: "list[str]" = field(default_factory=list)          # names that are not valid text, a folder's with a "/" after it; none that an exclude covers


def look_over(work_tree: Path, left_out: "Callable[[str], bool]", unlisted: "Callable[[OSError], Any]") -> Look:
    """Walk the source once.  *left_out* says whether an exclude covers a path, and *unlisted* is told of a folder that cannot be listed."""
    from . import payload_manifest, payload_restore
    seen = Look()
    root = str(work_tree)
    for dirpath, dirnames, filenames in payload_restore.walk_long(root, onerror=unlisted):
        here = payload_restore.below(dirpath, root).replace(os.sep, "/") if dirpath != root else ""
        under = here + "/" if here else ""
        if (".git" in dirnames or ".git" in filenames) and not (here and left_out(here)):
            seen.repositories.append(here)
        if os.name == "nt":
            seen.not_text += [under + name + "/" for name in dirnames if payload_manifest.not_text(name)]
            seen.not_text += [under + name for name in filenames if payload_manifest.not_text(name)]
            seen.junctions += [under + name for name in dirnames if name != ".git" and payload_restore.is_junction(os.path.join(dirpath, name))]
        dirnames[:] = [d for d in dirnames if d != ".git" and not (os.name == "nt" and payload_manifest.not_text(d))]
    seen.not_text = [rel for rel in seen.not_text if not left_out(rel.rstrip("/"))]
    return seen


def hide_junctions(git_dir: Path, junctions: "list[str]") -> None:
    """Keep ``ls-files -o`` out of the junctions (:func:`untracked`): git follows them, so packages that link to each other, as pnpm and lerna lay them out, were listed again under
    every way that leads to them: 16 packages took minutes, more never ended, and no ``--exclude`` helped (W650)."""
    path = git_dir / _JUNCTIONS
    if junctions:
        lines = ["/" + "".join("\\" + c if c in "\\*?[ " else c for c in rel) for rel in junctions]
        git_util.write_atomic(path, ("\n".join(lines) + "\n").encode("utf-8", "surrogatepass"))
    else:
        path.unlink(missing_ok=True)


def untracked(git_dir: Path) -> "list[str]":
    """The arguments of ``git ls-files`` that list what is not in the index, without what is behind a junction."""
    path = git_dir / _JUNCTIONS
    return ["-o", *(["-X", str(path)] if git_util.is_there(path) else [])]


def _names(folder: str) -> "dict[str, int]":
    """``{name: change time}`` of a folder as the disk spells it; the time is 0 where the file system keeps none.  ``OSError`` when it cannot be listed.

    By ``GetFileInformationByHandleEx``, one call for many files: Python gives the creation time in the place of the change time, and to open every file for it is slow."""
    if sys.platform != "win32":
        return dict.fromkeys(os.listdir(folder), 0)
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    kernel32.GetFileInformationByHandleEx.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.CreateFileW(folder, 1, 7, None, 3, 0x02000000, None)          # FILE_LIST_DIRECTORY, all sharing, OPEN_EXISTING, BACKUP_SEMANTICS
    if handle is None or handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    found: "dict[str, int]" = {}
    try:
        buffer = ctypes.create_string_buffer(1 << 16)
        while kernel32.GetFileInformationByHandleEx(handle, 10, buffer, len(buffer)):          # FileIdBothDirectoryInfo
            at, raw = 0, buffer.raw
            while True:
                (after,), (changed,), (length,) = struct.unpack_from("<I", raw, at), struct.unpack_from("<q", raw, at + 32), struct.unpack_from("<I", raw, at + 60)
                found[raw[at + 104:at + 104 + length].decode("utf-16-le", "surrogatepass")] = changed
                if not after:
                    break
                at += after
        if ctypes.get_last_error() not in (0, 18):          # ERROR_NO_MORE_FILES
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel32.CloseHandle(handle)
    return found


def _changes_seen(path: Path) -> "dict[str, int] | None":
    """``{path: its change time at the last look}``; ``None`` before the first look.  One that cannot be read says nothing about any file, so all are read again."""
    try:
        lines = path.read_bytes().decode("utf-8", "surrogatepass").split("\0")
        return {name: int(changed) for changed, _, name in (line.partition("\t") for line in lines if lines != [""])}
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        print(f"Note: {path} cannot be read ({exc.__class__.__name__}), so every git-stored file is read again in this run", flush=True)
        return {}


def _can_be_read(path: str) -> bool:
    try:
        with open(path, "rb"):
            return True
    except OSError:
        return False


def follow_the_disk(git_dir: Path, work_tree: Path) -> "list[str]":
    """Make the vault's index ready for what git does not see on a disk that ignores case, or on NTFS.  Returns the paths to drop from it.

    * A file or folder renamed only by case answers to its old name, so git kept that one for good, and a new or a large file was stored beside it under the new one: one folder came back
      as two on Linux (W647).  The old spelling goes out of the index, and staging takes in the one of the disk.
    * Git on Windows has the creation time where it looks for the change time, so a file written in place, with its size and its old time, was taken for unchanged (W646).  NTFS keeps the
      change time, and nothing sets it back: a file with another one than at the last look loses its remembered state, and git reads it again.  Compared for each path: one newest
      time for all was wrong after a clock that was ahead, and while files change during the look (review of W646).
    """
    if os.name != "nt" and gitrun.config_said(git_dir, work_tree, ["--bool", "core.ignorecase"], cwd=work_tree).strip() != "true":
        return []
    from . import payload_restore
    listings: "dict[str, tuple[dict[str, int], dict[str, str]]]" = {}
    unlisted: "set[str]" = set()

    def listing(folder: str) -> "tuple[dict[str, int], dict[str, str]]":
        if folder not in listings:
            try:
                names = {} if payload_restore.is_junction(work_tree / folder) else _names(str(payload_restore.extended_path(work_tree / folder)))
            except OSError:          # the listing of git says so too, and the run stops, unless it was for this moment only
                names = {}
                if prewrite.lstat_says(work_tree / folder) != "gone":
                    unlisted.add(folder)
            listings[folder] = names, {name.casefold(): name for name in names}
        return listings[folder]

    respelled: "dict[str, bool]" = {"": False}

    def renamed_by_case(path: str) -> bool:
        """Whether *path* is there under another spelling, of its own name or of a folder above it."""
        if path not in respelled:
            folder, _, name = path.rpartition("/")
            names, folded = listing(folder)
            respelled[path] = renamed_by_case(folder) or name not in names and name.casefold() in folded
        return respelled[path]

    seen = _changes_seen(git_dir / _LOOKED)
    old_names, again, held = [], [], []
    now: "dict[str, int]" = {}
    for line in filter(None, gitrun.git(git_dir, work_tree, ["ls-files", "-z", "-s"], cwd=work_tree).stdout.split("\0")):
        what, _, path = line.partition("\t")
        if renamed_by_case(path):
            old_names.append(path)
            continue
        folder, _, name = path.rpartition("/")
        if folder in unlisted:          # what git holds may be old, and nothing can say so now (W789)
            held.append(path)
            now[path] = -1
            continue
        if name not in listing(folder)[0]:          # deleted, or a record of ours that no file on the disk holds
            continue
        changed = now[path] = listing(folder)[0][name]
        # The first look lets git's own judgement stand.  One that was not in the index at the last look is read once more: only a clock could say that it did not change since, and this
        # computer's may have been wrong then, or not be the one of the disk.
        if seen is None or changed == seen.get(path):
            continue
        if what.startswith("120000") or _can_be_read(str(payload_restore.extended_path(work_tree / path))):
            again.append((what, path))
        else:          # as git has it, as before this check; the next run looks again
            held.append(path)
            now[path] = -1
    if again:          # written back without the size and times git remembered
        gitrun.git(git_dir, work_tree, ["update-index", "-z", "--index-info"], cwd=work_tree,
                   stdin="".join(f"{what}\t{path}\0" for what, path in again))
    if held:
        print(f"Warning: {len(held)} file(s) may have been written since the last snapshot and cannot be read now, for example {held[0]}: unless their size or time changed too, "
              "this snapshot has them as they were. Another program may hold them open; the next run looks again.", file=sys.stderr, flush=True)
    if os.name == "nt":
        git_util.write_atomic(git_dir / _LOOKED, "\0".join(f"{changed}\t{path}" for path, changed in now.items()).encode("utf-8", "surrogatepass"))
    return old_names
