"""Writes git's loose objects several at a time before ``git add``, and works out what there is to stage."""

from __future__ import annotations


import errno
import os
import re
import stat
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any, Callable

from . import common
from . import gitrun
from .. import climb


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
    return climb.env_workers("SEAFILE_SNAPSHOT_STAGE_WORKERS",
                       os.environ.get("SEAFILE_SNAPSHOT_STAGE_WORKERS", ""), default)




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
    usual = gitrun._stall_limit_from_env()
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


def _listed_changes(git_dir: Path, work_tree: Path, unreadable: "list[str] | None" = None) -> "dict[str, None]":
    """Untracked (ignored ones included) and modified paths, as ``ls-files`` spells them.

    A nested repository comes back with its trailing slash.  Deleted files are
    listed as modified; whoever uses the result drops them against a list of what
    exists.  A folder that git could not open is added to *unreadable*.
    """
    found: dict[str, None] = {}
    from . import embedded, stage
    for flags in (embedded.untracked(git_dir), ["-m"]):
        listed = gitrun.git(git_dir, work_tree, ["ls-files", "-z", *flags], cwd=work_tree)
        if unreadable is not None:
            unreadable.extend(stage.unreadable_directories(listed.stderr))
        for entry in listed.stdout.split("\0"):
            if entry:
                found[entry] = None
    return found


def paths_to_stage(git_dir: Path, work_tree: Path, kept: list[str], unreadable: "list[str] | None" = None) -> list[str]:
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
    gitrun.git(git_dir, work_tree, ["update-index", "-q", "--refresh"], cwd=work_tree, check=False)
    changed = {entry.rstrip("/") for entry in _listed_changes(git_dir, work_tree, unreadable)}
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


def volume_key(path: str) -> str:
    """*path* with every letter that has a capital of its own as that capital: a first sieve for names a disk may take for one (it knows ``\u0131`` from ``I``, this does not, so the disk is asked)."""
    return "".join(up if len(up := sign.upper()) == 1 else sign for sign in path)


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
    from . import payload_restore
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
        return os.path.lexists(payload_restore.extended_path(work_tree / respelled))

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
    from . import payload_restore
    use_index = (
        len(paths) >= _INDEX_ROUTE_MIN_PATHS
        or len(paths) * max(0, index_entries) >= _INDEX_ROUTE_MIN_WORK
    )
    files: list[str] = []
    directories: list[str] = []
    drop_first: list[str] = []
    for path in paths:
        try:
            mode = os.lstat(payload_restore.extended_path(work_tree / path)).st_mode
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
        except common.SnapshotError as exc:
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
    from . import payload_restore
    out: list[tuple[str, int]] = []
    for path in _listed_changes(git_dir, work_tree):
        if path.endswith("/"):
            continue
        if only is not None and path not in only:
            continue
        if "\n" in path or "\r" in path or path.startswith('"'):
            continue
        try:
            info = os.lstat(payload_restore.extended_path(work_tree / path))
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
    from . import remote_ops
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
        f"staging: writing {len(files)} file(s) ({remote_ops.human_bytes(total)}) with "
        + (f"{ceiling} parallel git processes" if forced
           else f"up to {ceiling} parallel git processes, found by measuring"),
        file=sys.stderr,
    )
    stop = threading.Event()

    def write(batch: list[str]) -> None:
        if stop.is_set():
            return
        try:
            gitrun.git(
                git_dir, work_tree, ["hash-object", "-w", "--stdin-paths"],
                cwd=work_tree, check=False, stdin="\n".join(batch) + "\n",
            )
        except common.SnapshotError:
            pass  # a timed-out batch is the serial add's to redo

    objects = git_dir / "objects"
    baseline = gitrun._dir_size(objects)
    start = last_line = time.monotonic()
    ramp = climb._Ramp(ceiling, forced, start)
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
            if now - last_line >= gitrun.STATUS_INTERVAL:
                last_line = now
                growth = max(0, gitrun._dir_size(objects) - baseline)
                sys.stderr.write(
                    gitrun._status_line("staging the tree", now - start, growth, objects, expect_bytes)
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


def behind_a_link(work_tree: Path, listed: "list[str]") -> "set[str]":
    """The stored paths among *listed* whose folder is a link now, and listed itself: they are gone from the source, but where the link leads to a file of that name git says neither
    that they are deleted nor adds them ("beyond a symbolic link"), and every run stopped there (W680)."""
    from . import payload_restore
    known = {ignorecase_key(path) for path in listed}          # only a first sieve, whatever the volume does with case: the disk is asked
    links: "dict[str, bool]" = {}

    def a_link(folder: str) -> bool:
        if folder not in links:
            links[folder] = ignorecase_key(folder) in known and os.path.islink(payload_restore.extended_path(Path(work_tree) / folder))
        return links[folder]
    return {path for path in listed if any(a_link(path[:at]) for at, sign in enumerate(path) if sign == "/")}


def retyped_to_directory(git_dir: Path, work_tree: Path) -> tuple[list[str], list[str], list[str]]:
    """Tracked files that are now directories, which of those hold their own ``.git``, and of which that cannot be told.

    ``ls-files -c`` still names the old file and ``-o`` does not repeat the path, so it went to ``git add``,
    which walks into the directory.  If a repository without a commit sits in it, ``add`` stopped every rerun
    with "does not have a commit checked out": for the directory itself (review c305b0a fable-S1-4) and for a
    plain folder that holds one (found by the widened differential fuzz).  A type change shows in ``-m``; the
    folder's own files are listed by ``-o`` and the stale pass drops the old file, and a repository among them
    is left to the walk of embedded repositories.
    """
    from . import payload_restore
    listed = gitrun.git(git_dir, work_tree, ["ls-files", "-z", "-m"], cwd=work_tree).stdout.split("\0")
    folders, repositories, unreadable = [], [], []
    for path in filter(None, listed):
        here = Path(work_tree) / path
        if os.path.islink(payload_restore.extended_path(here)) or not os.path.isdir(payload_restore.extended_path(here)):
            continue
        folders.append(path)
        said = lstat_says(here / ".git")
        if said == "there":
            repositories.append(path)
        elif said == "unreadable":          # not "no repository": it was left out whole (W788)
            unreadable.append(path)
    return folders, repositories, unreadable


def release_links_that_became_files(git_dir: Path, work_tree: Path) -> list[str]:
    """Drop the index entry of a link that is a regular file now, when git has no symlinks.

    With ``core.symlinks`` off (a Windows git without the privilege, a FAT volume) git ignores a change
    from link to file and keeps mode ``120000`` for the new bytes, so the tree recorded a link whose target
    is the file's content and a restore on another machine made that link (found by the exotic differential
    fuzz, seed 11019).  The entry goes out of the index and ``add`` writes it again as the file it is.
    Returns the paths released.
    """
    from . import payload_restore
    if gitrun.config_said(git_dir, work_tree, ["--bool", "core.symlinks"], cwd=work_tree).strip() != "false":
        return []
    listing = gitrun.git(git_dir, work_tree, ["ls-files", "-s", "-z"], cwd=work_tree).stdout
    released = []
    for entry in filter(None, listing.split("\0")):
        meta, _, path = entry.partition("\t")
        if not meta.startswith("120000"):
            continue
        here = Path(work_tree) / path
        if (os.path.lexists(payload_restore.extended_path(here)) and not os.path.islink(payload_restore.extended_path(here))
                and not os.path.isdir(payload_restore.extended_path(here))):
            released.append(path)
    if released:
        index_info = "".join(f"0 {'0' * 40}\t{path}\0" for path in released)
        gitrun.git(git_dir, work_tree, ["update-index", "-z", "--index-info"], cwd=work_tree, stdin=index_info)
    return released


def unstattable_entries(git_dir: Path, work_tree: Path) -> "tuple[list[str], set[str]]":
    """Index paths git calls deleted although the file system did not say they are gone, and those that are gone.

    ``ls-files --deleted`` lists a path for any ``lstat`` error and exits 0, so a folder that lost
    its search bit, or a share that answers with an I/O error, dropped its files from the snapshot
    (or kept their old content) with exit 0 (review r55)."""
    listed = gitrun.git(git_dir, work_tree, ["ls-files", "-z", "--deleted"], cwd=work_tree).stdout
    said = {path: lstat_says(work_tree / path) for path in filter(None, listed.split("\0"))}
    return [path for path, what in said.items() if what == "unreadable"], {path.rstrip("/") for path, what in said.items() if what != "there"}


class AnchoredExclude(str):
    """A directory the tool found itself: it names that one, never others of the same name deeper.
    A pattern a person typed keeps meaning "at any depth": narrowing one would start uploading what
    it left out until now, a ``.env`` among them (review r57)."""


def literal_exclude(path: str) -> str:
    """Keep the spelling seen on disk. Escaping it as a glob can name a different, real folder."""
    return AnchoredExclude(path)


class TypedAnchoredExclude(AnchoredExclude):
    """A pattern a person typed with a leading ``/`` and one name (``/private``): the top folder only, as git reads it (0.12, P17).
    ``typed`` is the spelling the vault remembers, so that the next run reads the same words in the same way."""

    typed: str

    def __new__(cls, pattern: str, typed: str) -> "TypedAnchoredExclude":
        obj = super().__new__(cls, pattern)
        obj.typed = typed
        return obj


def lstat_says(path: Path) -> str:
    """``"there"``, ``"gone"`` or ``"unreadable"``: only the file system saying so makes a file gone."""
    from . import payload_restore
    try:
        os.lstat(payload_restore.extended_path(path))
    except (FileNotFoundError, NotADirectoryError):
        return "gone"
    except OSError as exc:
        return "gone" if getattr(exc, "winerror", None) == 123 or exc.errno == errno.ELOOP else "unreadable"   # 123: no such name here; ELOOP: behind a link that leads to itself (W771)
    return "there"


def is_no_folder(path: Path) -> bool:
    """Whether something is there that is not a folder."""
    from . import payload_restore
    try:
        return not stat.S_ISDIR(os.lstat(payload_restore.extended_path(path)).st_mode)
    except OSError:
        return False


def stop_if_unlisted(root: Path, excludes: "list[str] | tuple[str, ...]") -> "Callable[[OSError], None]":
    """The ``onerror`` of a walk whose answer decides what is stored: a folder that is there and cannot be listed stops the run, unless it is left out.  Read as empty for a moment,
    it cost files with exit 0 (W784, W789)."""
    from . import payload_restore, stage

    def told(exc: OSError) -> None:
        path = os.fspath(exc.filename or root)
        rel = payload_restore.below(path, root).replace(os.sep, "/")
        if rel != "." and stage.is_left_out(rel, excludes) or lstat_says(Path(path)) == "gone" or is_no_folder(Path(path)):          # a file took its place: the listings of git see it
            return
        raise common.SnapshotError(f"the folder {path if rel == '.' else rel} could not be listed while the run looked over the source ({exc.strerror or exc}). "
                                   "Run it again; if it says so again, make it readable (another program may hold it), or leave it out with --exclude")
    return told


def links_leaving_the_source(git_dir: Path, work_tree: Path) -> list[str]:
    """Captured symlinks to something outside the source, a folder or a file: the link is stored, nothing under it (a dotfile tree or a monorepo that links a shared file in from elsewhere
    is who this tells; round 12, P3-3: only folders were)."""
    from . import payload_restore
    inside = os.path.join(os.path.realpath(work_tree), "")
    found: list[str] = []
    for entry in gitrun.git(git_dir, work_tree, ["ls-files", "-s", "-z"], cwd=work_tree).stdout.split("\0"):
        if entry.startswith("120000 "):
            path = entry.split("\t", 1)[1]
            full = payload_restore.extended_path(work_tree / path)
            if os.path.exists(full) and not os.path.join(os.path.realpath(work_tree / path), "").startswith(inside):          # a dangling link holds no content: the link is all there is
                found.append(path)
    return found
