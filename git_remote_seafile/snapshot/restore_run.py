"""``restore`` and ``restore-drill``: clone, check out, verify, and undo or continue a run that failed."""

from __future__ import annotations


import argparse
import contextlib
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Iterator

from .. import git_util
from ..report import local_failure
from . import common
from . import gitrun
from . import vault_store
from . import stage
from . import mtimes
from . import payload_guards
from . import payload_restore
from . import remote_ops
from .. import units
from . import restore_only


#: The fixed headroom a restore or drill asks of the destination volume
#: before cloning: the vault's git size cannot be known before the transfer,
#: and a checkout roughly doubles the cloned bytes, so this is a floor, not
#: an estimate.
_CLONE_FLOOR_BYTES = 1024 ** 3

#: Set by the clone of a restore, with a value of that run alone: a failed run removes only a ``.git`` that carries it.
_RUN_MARK = "seafilesnapshot.restorerun"


def _unrepresentable_paths(repo: Path, rev: str) -> list[str]:
    """Paths in *rev* whose names the destination volume cannot hold (probed off Windows)."""
    from . import restore_names
    problem = restore_names.destination_name_problem(repo)
    if problem is None:
        return []
    listing = gitrun._run(
        ["git", "-C", str(repo), "ls-tree", "-r", "-z", "--name-only", "--full-tree", rev],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if listing.returncode != 0:
        # Not ``[]``: "nothing is unholdable" on a listing that failed let a plain checkout run,
        # and on Windows that stops at git's first ``invalid path`` and writes nothing, the very
        # failure this probe exists to prevent (review 853a7a2, sonnet G7.4).  The branch is made
        # local by ``_checkout`` first, so a listing that still fails is a revision git cannot read.
        raise common.SnapshotError(
            f"could not list '{rev}' in {repo} (rc={listing.returncode})\n"
            f"{listing.stderr.decode('utf-8', errors='replace').strip()}"
        )
    names = (p.decode("utf-8", errors="surrogateescape") for p in listing.stdout.split(b"\0") if p)
    return [name for name in names if problem(name) is not None]


def _checkout_around(
    repo: Path, rev: str, skipped: list[str], *, branch: str | None, selection: "restore_only.Selection | None" = None,
) -> None:
    """Check *rev* out without the paths in *skipped*.

    ``git checkout`` refuses a whole tree for one name Windows cannot hold
    ("error: invalid path 'a:b.txt'") and writes nothing, and relaxing
    ``core.protectNTFS`` to get past it would also lift git's defence against
    hostile NTFS names (8.3 aliases of ``.git``).  So the index is built from
    the revision's own entries minus those paths and written with
    ``checkout-index``; HEAD is pointed at the revision by hand.
    """
    listing = gitrun._run(
        ["git", "-C", str(repo), "ls-tree", "-r", "-z", "--full-tree", rev],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if listing.returncode != 0:
        raise common.SnapshotError(
            f"could not list '{rev}' in {repo} (rc={listing.returncode})\n"
            f"{listing.stderr.decode('utf-8', errors='replace').strip()}"
        )
    drop = set(skipped)
    entries = bytearray()
    # Only unrepresentable names are omitted. Git sees these as staged deletions,
    # including names outside a selection, so the caller must report all of them.
    hidden = bytearray()
    written = bytearray()
    for entry in listing.stdout.split(b"\0"):
        if not entry:
            continue
        meta, _, path = entry.partition(b"\t")
        name = path.decode("utf-8", errors="surrogateescape")
        if name in drop:
            continue
        fields = meta.split()
        entries += fields[0] + b" " + fields[2] + b"\t" + path + b"\0"
        if selection is not None:
            (written if name in selection.git_selected else hidden).extend(path + b"\0")
    point = (["update-ref", "--no-deref", "HEAD", rev] if branch is None
             else ["symbolic-ref", "HEAD", f"refs/heads/{branch}"])
    steps: "list[tuple[list[str], bytes | None]]" = [
        (["read-tree", "--empty"], None),
        (["update-index", "-z", "--add", "--index-info"], bytes(entries)),
    ]
    if selection is None:
        steps.append((point, None))
    else:
        if hidden:
            steps.append((["update-index", "--skip-worktree", "-z", "--stdin"], bytes(hidden)))
        steps.append((point, None))
    _in_steps(repo, rev, steps)
    if selection is None or written:
        _write_out(repo, rev, bytes(written) if selection is not None else None)


def _in_steps(repo: Path, rev: str, steps: "list[tuple[list[str], bytes | None]]") -> None:
    for args, stdin in steps:
        proc = gitrun._run(
            ["git", "-C", str(repo), *args],
            input=stdin,
            stdin=subprocess.DEVNULL if stdin is None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        if proc.returncode != 0:
            raise common.SnapshotError(
                f"checkout of '{rev}' failed (rc={proc.returncode})\n"
                f"{proc.stdout.decode('utf-8', errors='replace').strip()}"
            )


def _write_out(repo: Path, rev: str, only: "bytes | None") -> None:
    """Write the files of the index (*only*: these, each ended by a NUL).  Git writes over nothing that is there (no ``-f``): writing takes minutes too, and a file that somebody saved into
    the folder meanwhile is theirs (W698).  Names of the snapshot that this disk takes for one are written over each other, as ever (reported afterwards), and so is what a file manager puts there."""
    def stop_at(theirs: "list[str]") -> None:
        if theirs:
            raise _InTheWay(f"{len(theirs)} file(s) were put into {repo} while this restore was writing, where files of the snapshot go (first: {theirs[0]}). They were left as they are, "
                            "and the restore was stopped: other files of the snapshot are in the folder, and not all. Restore into another folder; your own files stay in this one")

    def write(options: "list[str]", paths: "list[str] | None") -> None:
        proc = gitrun._run(
            ["git", "-C", str(repo), "-c", "core.longpaths=true", "checkout-index", *options, *(["-a"] if paths is None else ["-z", "--stdin"])], env=git_util.c_messages_env(),
            input=None if paths is None else "".join(f"{path}\0" for path in paths).encode("utf-8", errors="surrogateescape"),
            stdin=subprocess.DEVNULL if paths is None else None, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            status=f"restoring files into {repo}", measure_dir=repo)
        said = proc.stdout.decode("utf-8", errors="surrogateescape")
        lines = set(git_util.lines(said))
        failed = {line.partition(": ")[2] for line in lines}
        if "-f" not in options:          # whatever the exit code: Git before 2.30 ends with 0 here (W704)
            theirs = [path for path in names if f"{path} already exists, no checkout" in lines or f"unable to create file {path}: File exists" in failed]
            theirs += [found[1] for line in lines if (found := re.fullmatch(r"fatal: cannot create directory at '(.*)': File exists", line))]          # a file where a folder goes
            stop_at(theirs)
        if proc.returncode:
            raise common.SnapshotError(f"checkout of '{rev}' failed (rc={proc.returncode})\n{said.encode('utf-8', 'surrogateescape').decode('utf-8', 'replace').strip()}")

    listed = gitrun.git(repo / ".git", repo, ["ls-files", "-z"], cwd=repo).stdout if only is None else only.decode("utf-8", errors="surrogateescape")
    names = [path for path in listed.split("\0") if path]
    key = _name_key(repo)
    files = Counter(key(path) for path in names)
    folders = {key(above) for path in names for above in _folders_above(path)}
    over = {path for path in names if path.rpartition("/")[2] in _NO_PERSONS_WORK or files[key(path)] > 1 or key(path) in folders or any(key(above) in files for above in _folders_above(path))}
    if not over and only is None:
        write(["-u"], None)
        return
    if len(over) < len(names):
        write(["-u"], [path for path in names if path not in over])
    if over:
        above = {folder: payload_restore.extended_path(repo / folder) for path in sorted(over) for folder in _folders_above(path) if key(folder) not in files}
        stop_at([folder for folder, at in above.items() if os.path.lexists(at) and (os.path.islink(at) or not os.path.isdir(at))])          # with -f git puts its folder in their place
        write(["-u", "-f"], [path for path in names if path in over])


def _folders_above(path: str) -> "list[str]":
    return [path[:at] for at, sign in enumerate(path) if sign == "/"]


def _name_key(repo: Path) -> "Callable[[str], str]":
    """What two names have in common when the disk of *repo* takes them for one."""
    folds = gitrun.config_said(repo / ".git", repo, ["--bool", "core.ignorecase"], cwd=repo).strip() == "true"
    return lambda path: unicodedata.normalize("NFC", path).casefold() if folds else unicodedata.normalize("NFC", path)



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
    setting = gitrun._run(
        ["git", "-C", str(repo), "config", "--bool", "core.symlinks"],
        text=True, encoding="utf-8", errors="surrogateescape",
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if setting.stdout.strip() != "false":
        return []
    return [name for name, target in _links_among(repo, rev, mismatched) if not (on_disk := payload_restore.extended_path(repo / name)).is_symlink() and on_disk.is_file() and target == on_disk.read_bytes()]


def _made_by_windows(repo: Path, links: "list[str]") -> "list[str]":
    """Those of *links* that hold what git makes of their targets on this system: Windows, and git for it, take ``..``, a doubled slash or a dot at the end out of a full path, and read
    ``a:b`` as a drive (W803).  Git is asked to make each a second time, inside ``.git``; its rules are not repeated here, and a link that somebody changed is not one of these.
    What git could not make a second time is not there to compare: its exit code would speak for all of them."""
    trial = f".git/grs-link-probe-{os.getpid()}/"
    gitrun.git(repo / ".git", repo, ["checkout-index", "-q", f"--prefix={trial}", "-z", "--stdin"], cwd=repo, check=False, stdin="\0".join(links) + "\0")
    try:
        return [link for link in links if _same_link(repo / trial / link, repo / link)]
    finally:
        git_util.remove_tree(payload_restore.extended_path(repo / trial))


def _same_link(one: Path, two: Path) -> bool:
    try:
        return bool(os.readlink(payload_restore.extended_path(one)) == os.readlink(payload_restore.extended_path(two)))
    except (OSError, ValueError):
        return False


def links_rewritten(repo: Path, rev: str, mismatched: "list[str]") -> "list[str]":
    """The *mismatched* links whose target Windows cannot hold as it is: named, and the rest is restored (W803: the restore stopped there, before the first large file)."""
    if os.name != "nt" or not mismatched:
        return []
    links = [name for name in _link_blobs(repo, rev).keys() & set(mismatched) if payload_restore.extended_path(repo / name).is_symlink()]
    return _made_by_windows(repo, sorted(links)) if links else []


def name_rewritten(repo: Path, rev: str, mismatched: "list[str]") -> "list[str]":
    """:func:`links_rewritten`, and the warning that names them."""
    links = links_rewritten(repo, rev, mismatched)
    if links:
        _say_rewritten(links)
    return links


def _say_rewritten(links: "list[str]") -> None:
    print(f"\nWarning: Windows cannot hold the target of {len(links)} symbolic link(s) as it is in the snapshot and changed it, so these may lead elsewhere or nowhere: "
          f"{', '.join(links[:10])}{f' ... and {len(links) - 10} more' if len(links) > 10 else ''}. A restore on Linux or macOS gives them back exactly; everything else is restored")


def _link_blobs(repo: Path, rev: str) -> "dict[str, str]":
    """Every symbolic link in *rev*, with the id of the blob that holds its target."""
    listing = gitrun._run(
        ["git", "-C", str(repo), "ls-tree", "-r", "-z", "--full-tree", rev],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    links: dict[str, str] = {}
    for entry in listing.stdout.split(b"\0"):
        meta, _, path = entry.partition(b"\t")
        fields = meta.split()
        if len(fields) >= 3 and fields[0] == b"120000":
            links[path.decode("utf-8", errors="surrogateescape")] = fields[2].decode("ascii")
    return links


def _links_among(repo: Path, rev: str, paths: "list[str]") -> "list[tuple[str, bytes]]":
    """Those of *paths* that are symbolic links in *rev*, each with its target."""
    links = _link_blobs(repo, rev)
    found: "list[tuple[str, bytes]]" = []
    for name in paths:
        sha = links.get(name)
        if sha is None:
            continue
        blob = gitrun._run(
            ["git", "-C", str(repo), "cat-file", "blob", sha],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        if blob.returncode == 0:
            found.append((name, blob.stdout))
    return found


#: What a file manager puts into a folder it shows.
_NO_PERSONS_WORK = (".DS_Store", "desktop.ini", "Thumbs.db")


class _InTheWay(common.SnapshotError):
    """Somebody put files where the restore writes, while it was cloning: the folder is theirs too, so no advice to delete it."""


def _refuse_to_write_over(repo: Path, rev: str, selection: "restore_only.Selection | None") -> None:
    """Stop when a file that came into *repo* since it was seen empty is where a file of *rev* goes: the checkout writes over what is there, and the clone before it may have
    taken hours (W685).  A file with a name of its own is left.  What a file manager puts into a folder it shows is no person's work, and does not end a restore of hours."""
    key = _name_key(repo)
    came: "list[str]" = []

    def unlisted(exc: OSError) -> None:          # what is in it cannot be told, so it counts as in the way of a file below it
        came.append(os.path.relpath(os.fspath(exc.filename or repo), repo).replace(os.sep, "/"))

    for folder, dirs, names in payload_restore.walk_long(repo, onerror=unlisted):
        inside = os.path.relpath(folder, repo).replace(os.sep, "/")
        if inside == ".":
            inside, dirs[:] = "", [name for name in dirs if name != ".git"]
        ends = [name for name in dirs if os.path.islink(payload_restore.extended_path(Path(folder) / name)) or payload_restore.is_junction(os.path.join(folder, name))]          # the checkout writes through one
        came += [f"{inside}/{name}" if inside else name for name in (*names, *ends) if name not in _NO_PERSONS_WORK]
    if not came:
        return
    listed = selection.git_selected if selection is not None else gitrun.git(repo / ".git", repo, ["ls-tree", "-r", "-z", "--name-only", "--full-tree", rev], cwd=repo).stdout.split("\0")
    files = {key(path) for path in listed if path}
    with contextlib.suppress(common.SnapshotError):          # one that cannot be read is said later, with the files git holds restored
        files |= {key(path) for path in (selection.payload_selected if selection is not None else restore_only.payload_paths(repo, rev))}
    above = {path[:at] for path in files for at, sign in enumerate(path) if sign == "/"}
    ways = [path for path in sorted(came) if key(path) in files | above or any(key(path)[:at] in files for at, sign in enumerate(key(path)) if sign == "/")]
    if ways:
        raise _InTheWay(f"{len(ways)} file(s) were put into {repo} while this restore was cloning, where files of the snapshot go (first: {ways[0]}). They were left as they are and "
                        "nothing was restored. Move them away and run this again, or restore into another folder")


def _checkout(
    repo: Path, rev: str, *, detach: bool = False, only: "list[str] | None" = None,
) -> "tuple[str, list[str], restore_only.Selection | None]":
    """Use one commit for the listing, checkout and proof. Keep the branch name only for symbolic HEAD."""
    from . import restore_names
    if rev.startswith("-"):
        # A remote ref is a file the library writer controls, and a name like
        # "--detach" is a legal one there; handed to git unguarded it parses
        # as the option, and the restore dies with "a branch yet to be born"
        # (REVIEW.sonnet-5.5 E3, reproduced on Windows and Linux).
        raise common.SnapshotError(
            f"cannot check out {rev!r}: the name reads as a git option. "
            "Restore a differently named branch, or pass a commit id"
        )
    branch = None if detach else rev
    if branch is not None:
        restore_names._ensure_local_branch(repo, branch)
        resolved = payload_restore.in_restored(repo, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}")
        if not resolved:
            raise common.SnapshotError(f"cannot resolve '{branch}' in the vault")
        rev = resolved

    selection = restore_only.select(repo, rev, only) if only else None
    if selection is not None:
        count = len(selection.git_selected) + len(selection.payload_selected)
        print(f"restoring {count} of {len(selection.tree) + selection.payload_total} path(s): "
              + ", ".join(value.path for value in selection.values))
    skipped = _unrepresentable_paths(repo, rev)
    _refuse_to_write_over(repo, rev, selection)
    if skipped or selection is not None:
        # Git cannot put an NTFS-invalid name in the index safely. An
        # accidental commit of the partial index must not advance the branch.
        _checkout_around(repo, rev, skipped, branch=None if skipped else branch, selection=selection)
        return rev, skipped, selection

    _in_steps(repo, rev, [(["update-ref", "--no-deref", "HEAD", rev], None), (["read-tree", rev], None)])
    _write_out(repo, rev, None)
    if branch is not None:
        gitrun.git(repo / ".git", repo, ["symbolic-ref", "HEAD", f"refs/heads/{branch}"], cwd=repo)
    return rev, [], None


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
    from . import restore_names
    listing = gitrun._run(
        ["git", "-C", str(repo), "ls-tree", "-r", "-z", "--full-tree", rev],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if listing.returncode != 0:
        raise common.SnapshotError(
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
        one = gitrun._run(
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
            actual = os.readlink(payload_restore.extended_path(link_path)).encode("utf-8", errors="surrogateescape")
        except (OSError, ValueError):
            # The entry did not come back as a link at all (the Windows
            # text-file case): that is a difference worth naming.
            mismatched_symlinks.append(link)
            continue
        blob = gitrun._run(
            ["git", "-C", str(repo), "cat-file", "blob", blob_sha[link]],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if blob.returncode != 0 or not restore_names.link_text_equal(blob.stdout, actual):
            mismatched_symlinks.append(link)
    if not paths:
        return mismatched_symlinks

    def hash_batch(batch: "list[bytes]") -> "subprocess.CompletedProcess[bytes]":
        return gitrun._run(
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
        def a_file_there(path: bytes) -> bool:          # a folder under the name is not the file: a file ``BUILD`` beside ``build/`` on Windows stopped the restore (W401)
            where = payload_restore.extended_path(repo / path.decode("utf-8", errors="surrogateescape"))
            return os.path.lexists(where) and (os.path.islink(where) or not os.path.isdir(where))

        here = [(path, sha) for path, sha in zip(paths, expected, strict=True) if a_file_there(path)]
        if len(here) < len(paths):
            there = {path for path, _ in here}
            absent = [path.decode("utf-8", errors="surrogateescape") for path in paths if path not in there]
            paths = [path for path, _ in here]
            expected = [sha for _, sha in here]
            if not paths:
                return absent + mismatched_symlinks
            proc = hash_batch(paths)
    if proc.returncode != 0:
        raise common.SnapshotError(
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
        raise common.SnapshotError(
            f"hash-object returned {len(hashes)} hashes for {len(paths)} "
            f"paths in {repo}"
            + (f"\n{detail}" if detail else "")
        )
    return [
        path.decode("utf-8", errors="surrogateescape")
        for path, expected_sha, actual_sha in zip(paths, expected, hashes, strict=True)
        if actual_sha != expected_sha
    ] + absent + mismatched_symlinks


def _holds_snapshots(clone: Path) -> bool:
    """Whether any branch of the remote has a commit a snapshot run made."""
    return bool(gitrun.git(
        clone / ".git", None,
        ["log", "--max-count=1", "--format=%H", *payload_guards.MADE_BY_A_RUN, "--remotes=origin", "--"], cwd=clone).stdout.strip())


def _branch_named_by(clone: Path, ref: str) -> "str | None":
    """The remote's branch that *ref* starts from (``main``, ``main~2``), or ``None``: a clone knows only the remote's HEAD branch by its short name."""
    name = re.split(r"[~^:]|@\{", ref, maxsplit=1)[0]
    if not name:
        return None
    full = f"refs/remotes/origin/{name}"
    listed = gitrun.git(clone / ".git", None, ["for-each-ref", "--format=%(refname)", full], cwd=clone).stdout
    return name if full in git_util.lines(listed) else None          # the pattern matches what is under it as well


def _resolve_assumed_branch(clone: Path, assumed: str, remote: str) -> str:
    """The branch to restore when the user did not name one.

    The assumed name wins when the remote has it.  Otherwise a vault with
    exactly one branch is unambiguous; with several, naming them beats guessing.
    A repository no snapshot was ever pushed to is refused: a drill aimed at the
    code repository by mistake restored its ``main`` and reported that "the
    snapshot restores byte-exact", with no backup anywhere.
    """
    proc = gitrun._run(
        ["git", "-C", str(clone), "for-each-ref", "--format=%(refname)", "refs/remotes/origin"],
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:          # no list is not "no branches", which would restore the assumed one unasked (W568)
        raise common.SnapshotError(f"could not list the branches of {remote} (rc={proc.returncode})\n{proc.stderr.strip()}")
    prefix = "refs/remotes/origin/"
    names = [
        line[len(prefix):]
        for line in git_util.lines(proc.stdout)
        if line.startswith(prefix) and line != prefix + "HEAD"
    ]
    if assumed in names or not names:
        return assumed
    if not _holds_snapshots(clone):
        vault = f" (its vault is usually {remote.rstrip('/')}-vault)" if remote.lower().startswith("seafile://") else ""
        raise common.SnapshotError(
            f"{remote} is not a snapshot vault: it has no branch '{assumed}', and no commit in it was made by a snapshot run "
            f"(branches: {', '.join(sorted(names)[:10])}). Is it the code repository{vault}? "
            f"To restore a branch of it all the same, name it with --ref {sorted(names)[0]}"
        )
    if len(names) == 1:
        print(f"Note: the remote has no branch '{assumed}'; restoring its only branch '{names[0]}'")
        return names[0]
    raise common.SnapshotError(
        f"the remote has no branch '{assumed}' and holds several: {', '.join(sorted(names))}. "
        f"Choose one with --branch."
    )


def _first_missing(path: Path) -> "Path | None":
    """The topmost folder that creating *path* would make, ``None`` when it is there."""
    missing = None
    while not path.exists():
        missing, path = path, path.parent
    return missing


def _an_earlier_restore(into: Path) -> str:
    """What to add about a folder that is not empty, when a restore made it.  One that was stopped before its large files were begun leaves no mark that says so, and cannot be continued."""
    try:
        made = payload_restore.in_restored(into, "config", "--local", "--get-regexp", f"^({remote_ops._RESTORED_MARK}|{_RUN_MARK})$") is not None
    except common.SnapshotError:
        made = False
    return ". An earlier restore made it: if that one did not finish, delete the folder first (when nothing in it is yours), or restore into another one" if made else ""


class _OwnClone:
    """The ``.git`` that a run's own clone makes in *into*, told from one that another restore or a person's clone made there meanwhile.

    git writes the settings named on its command line, this run's mark among them, before it asks the remote for anything.  A clone that fails deletes its ``.git`` itself, on Windows the
    file with the mark first; one that is killed at that (``taskkill`` ends the remote helper before git, which then takes it for a failure) or cannot delete all of it leaves a folder
    without a mark (W622).  So the folder itself is remembered as soon as the mark was seen in it.  Linux gives the number of a deleted folder to the next one: there and on a Mac ours is
    held open until the run is over, so no other can have its number.  NTFS never gives one twice."""

    def __init__(self, into: Path) -> None:
        self.mark = secrets.token_hex(16)
        self.whole = False          # every file asked for is there and proved: only the last words are left
        self._git = payload_restore.extended_path(into / ".git")
        self._seen: "tuple[int, int] | None" = None
        self._held: "int | None" = None

    def _settings(self) -> "str | None":
        """What its ``config`` says; ``None`` when there is no such file, ``""`` when it cannot be read."""
        try:
            return Path(self._git / "config").read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return None
        except OSError:
            return ""

    def _which(self) -> "tuple[int, int] | None":
        with contextlib.suppress(OSError):
            found = os.stat(self._git)
            return (found.st_dev, found.st_ino) if found.st_ino else None          # 0: a volume that does not number its folders
        return None

    def look(self) -> bool:
        """Called while the clone runs; whether its folder is known now."""
        if self._seen is None and self.mark in (self._settings() or ""):
            try:
                self._held = None if os.name == "nt" else os.open(self._git, os.O_RDONLY)
            except OSError:
                return False
            seen = self._which()
            if self._held is not None and seen != (os.fstat(self._held).st_dev, os.fstat(self._held).st_ino):          # it went between the two
                self.close()
                return False
            self._seen = seen
        return self._seen is not None

    def close(self) -> None:
        held, self._held, self._seen = self._held, None, None
        if held is not None:
            os.close(held)

    def half_deleted(self) -> bool:
        """Whether it is no repository any more: nothing in it can be continued, and git cannot be asked."""
        try:
            return self._settings() is None or not git_util.is_there(self._git / "HEAD") or not git_util.is_there(self._git / "objects")
        except OSError:          # cannot be told: it is not deleted for that (W636)
            return False

    def is_there(self) -> bool:
        """Whether the ``.git`` that is there now, whole or half deleted, is this run's."""
        if not self._git.is_dir():
            return False
        said = self._settings()
        for _again in range(4):          # held for a moment by a virus scanner; or missing in a clone that somebody has just begun
            if said:
                break
            time.sleep(0.25)
            said = self._settings()
        return self.mark in said if said else self._seen is not None and self._seen == self._which()


def _delete_drill(scratch: Path) -> None:
    """The drill's own folder.  One that cannot be deleted is named: the restore in it was judged by then, and a good backup was called a failed drill (W631)."""
    try:
        _remove_tree(scratch)
    except OSError as exc:
        print(f"Warning: could not delete the drill's folder {scratch} ({exc.strerror}); delete it by hand, it holds a copy of your files", file=sys.stderr)


def _take_back(into: Path, first_new: "Path | None", *, mine: bool) -> bool:
    """Remove what a failed run made, when that is no more than the clone's ``.git`` and folders with nothing in them: True when nothing of it is left.

    Only for an *into* that was missing or empty when the run began.  Its ``.git`` is removed only when this run's own clone made it (*mine*): another restore or a
    person's clone may have begun in between, and git then refuses the folder (W606).  A folder is removed only while empty.
    """
    if into.is_dir():
        if [entry.name for entry in into.iterdir()] not in ([], [".git"] if mine else []):
            return False
        try:
            if (into / ".git").is_dir():
                _remove_tree(into / ".git")
        except OSError:
            return False
    folder = into
    while first_new is not None:
        with contextlib.suppress(OSError):          # not empty: somebody else put something there
            folder.rmdir()
        if folder == first_new:
            break
        folder = folder.parent
    return True


def _snapshot_in_library(remote: str, into: Path, sha: str) -> "tuple[str, str]":
    """Whether the library still holds the snapshot *sha* that *into* was cloned with: ``"there"``, ``"gone"``, ``"empty"`` (a log with no branch or tag), ``"nothing"`` (no repository) or
    ``"unknown"``; and why the log could not be read, when that is the reason.

    ``"gone"`` needs the log to be read to its end (an older entry names older branches, and says nothing of the newest: W547), and every branch and tag in it to be a commit this folder knows that does not contain *sha*.  A read that fails, a tip this folder has not got
    (pushed since) and a repository of an older version are ``"unknown"``."""
    from git_remote_seafile import repolog, upgrade2
    from . import payload_upload

    def look() -> "dict[str, str] | str":
        client, rid, repo_path, _payload, _server = payload_upload.open_repository(remote)
        head = repolog.read_head(client, rid, repo_path)
        if head is not None:
            repolog.require_resolved(head)
            return head.state.refs
        return "nothing" if upgrade2.describe(client, rid, repo_path)[0] == "empty" else "unknown"          # no log: only upgrade can tell "nothing" from an older version's repository
    try:
        refs = payload_upload._api(look, "looking for the snapshot in the library")
    except common.SnapshotError as exc:
        return "unknown", str(exc)
    if isinstance(refs, str):
        return refs, ""
    known = True
    for tip in sorted(set(refs.values())):
        commit = payload_restore.in_restored(into, "rev-parse", "--verify", "--quiet", f"{tip}^{{commit}}")
        if commit is None:
            known = False
            continue
        contains = gitrun.git(into / ".git", into, ["merge-base", "--is-ancestor", sha, commit], cwd=into, check=False).returncode
        if contains == 0:
            return "there", ""
        known = known and contains == 1          # 128: git could not tell
    return "unknown" if not known else "gone" if refs else "empty", ""


def _how_to_go_on(remote: str, into: Path, exc: Exception) -> str:
    """What to do about a restore that lacks large files.  Running it again asks for the same snapshot: when the library was put back to before it, that never ends (restore review, 2026-12-27)."""
    again = "Once the cause is fixed, run the same command again to continue; what was restored is kept."
    if not isinstance(exc, payload_restore.ObjectsNotThere):
        return again
    sha = payload_restore.pending_restore(into) or ""
    found, unread = _snapshot_in_library(remote, into, sha)
    if found == "nothing":
        return (f"There is no repository at {remote} now, so the rest cannot be fetched from there: its folder was renamed, moved or deleted, this account may no longer see it, or the library "
                f"was put back to an earlier state. What was restored is kept. When the repository is at that address again, run the same command again to continue with {sha[:12]}; if it has a new "
                "address, restore from there into a new folder.")
    if unread:
        return f"{again} The repository's log cannot be read to its end now, which may be why these files were not found. Restoring that one log entry from the library's history may be all it takes. {unread}"
    if found in ("gone", "empty"):
        return (f"The library no longer holds the snapshot this folder is a restore of ({sha[:12]}): it was put back to an earlier state, or the branch or tag was deleted or rewritten. "
                "Running the same command again cannot get the rest, unless the library is put forward again; what was restored is kept. "
                + ("To get the snapshot the library has now, restore into a new folder." if found == "gone" else f"Now {remote_ops.nothing_at(remote)}"))
    return f"{again} If they are not found again, the library may have been put back to an earlier state, or a cleanup took them: restore into a new folder to get the snapshot the library has now."


def restore(
    remote: str,
    into: Path,
    branch: str,
    ref: str | None,
    verify: bool = False,
    branch_explicit: bool = True,
    allow_low_disk: bool = False,
    payload_sample: int | None = None,
    only: "list[str] | None" = None,
) -> bool:
    """Materialise a snapshot into a new directory; say what a failure leaves behind.

    A run that fails after the clone leaves a partial tree, and the retry then
    stops with "destination is not empty" -- naming nothing about why it is
    not.  The failure says where the partial restore is and what to do: run it
    again when only large files are missing, otherwise delete it first.  It is not
    deleted for the user: a restore that failed its byte check is the evidence
    worth looking at.  One that failed before it wrote a single file (a mistyped
    address, branch, ``--ref`` or ``--only``) is no evidence of anything, and leaves nothing.
    """
    from . import runreport
    runreport.RUN_FACTS.pop("left_out", None)          # of this restore, not of an earlier one in the same process
    if into.exists() and not into.is_dir():
        raise common.SnapshotError(f"restore destination is not a directory: {into}")
    resumable = payload_sample is None and only is None          # a drill and a partial restore start over
    if resumable and into.is_dir() and payload_restore.pending_restore(into):
        try:
            with _told():
                return payload_restore.continue_restore(
                    remote, into, branch, ref, branch_explicit, allow_low_disk, verify, name_rewritten)
        except payload_restore.RestoreRefused:
            raise
        except common.SnapshotError as exc:
            raise common.SnapshotError(f"{exc}\n{_how_to_go_on(remote, into, exc)}") from exc
    was_empty = not into.exists() or not any(into.iterdir())
    first_new = _first_missing(into)
    own = _OwnClone(into)
    try:
        with _told():
            return _restore(remote, into, branch, ref, verify, branch_explicit, allow_low_disk,
                            payload_sample, only, own)
    except _InTheWay:
        with contextlib.suppress(OSError):          # with it there, the next run would call the folder a restore's and advise deleting it
            if own.is_there():
                _remove_tree(into / ".git")
        raise
    except common.SnapshotError as exc:
        mine = own.is_there()
        if not mine and into.is_dir() and any(into.iterdir()):          # before "pending" is asked: that mark would be another run's
            if not was_empty:
                raise
            raise common.SnapshotError(f"{exc}\n{into} was empty when this run began and holds files that this run did not make, so it was left as it is. "
                                       "Another restore or clone may be at work there: choose another folder.") from exc
        try:
            pending = resumable and not (mine and own.half_deleted()) and payload_restore.pending_restore(into)
        except common.SnapshotError as unread:
            raise common.SnapshotError(f"{exc}\nWhat was restored was left in {into}. Whether it can be continued is not known ({unread}): run the same command again, "
                                       "and delete the folder only if that says it is not empty.") from exc
        if pending:
            raise common.SnapshotError(f"{exc}\n{_how_to_go_on(remote, into, exc)}") from exc
        if was_empty and _take_back(into, first_new, mine=mine and own.is_there()):          # asked again: git was, in between
            raise common.SnapshotError(f"{exc}\nNothing was written to {into}.") from exc
        if own.whole:
            raise common.SnapshotError(f"{exc}\nThe files are all in {into} and were checked; only the report could not be finished. There is no need to run this again.") from exc
        if was_empty and into.exists() and any(into.iterdir()):
            raise common.SnapshotError(
                f"{exc}\nThe partial restore was left in {into} for inspection; "
                "delete it before running the restore again."
            ) from exc
        raise
    finally:
        own.close()


@contextlib.contextmanager
def _told() -> "Iterator[None]":
    """A file of this computer that cannot be used ends a restore as any other failure does: in words, with what became of the folder (W624)."""
    try:
        yield
    except OSError as exc:
        raise common.SnapshotError(local_failure(exc)) from exc


def _restore(
    remote: str,
    into: Path,
    branch: str,
    ref: str | None,
    verify: bool = False,
    branch_explicit: bool = True,
    allow_low_disk: bool = False,
    payload_sample: int | None = None,
    only: "list[str] | None" = None,
    own: "_OwnClone | None" = None,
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
    from . import restore_names
    if into.exists() and not into.is_dir():
        raise common.SnapshotError(f"restore destination is not a directory: {into}")
    if into.exists() and any(into.iterdir()):
        raise common.SnapshotError(f"restore destination is not empty: {into}" + _an_earlier_restore(into))

    # The payload's need is measured before its download (D13); the git half
    # cannot be — the vault's packed size is unknowable before the transfer —
    # so the destination volume gets a fixed headroom floor instead (the
    # review round's deferred item: the drill and the restore filled temp
    # volumes and kept the partial tree).  A full checkout roughly doubles
    # the cloned bytes, hence the generous floor.
    if not allow_low_disk:
        free = restore_names._free_bytes_where(into)
        if free is not None and free < _CLONE_FLOOR_BYTES:
            raise common.SnapshotError(
                f"the volume holding {into} has {units.format_bytes(free)} of free space; a restore "
                f"needs at least {units.format_bytes(_CLONE_FLOOR_BYTES)} of headroom before "
                "the clone, and the vault's git size cannot be known before the "
                "transfer (the payload's need is measured separately, below). "
                "--allow-low-disk tries anyway"
            )

    into.parent.mkdir(parents=True, exist_ok=True)
    own = own or _OwnClone(into)
    print(f"cloning {remote} -> {into} (no checkout) ...")
    # stderr is inherited, not captured: a clone of a large vault transfers for
    # hours, and git's "Receiving objects" progress goes to the terminal only
    # when it is not being piped.  The watchdog adds one line per minute on top.
    proc = gitrun._run(
        ["git", "-c", "core.longpaths=true", "clone", "-c", f"{_RUN_MARK}={own.mark}", "--no-checkout", remote, str(into)],
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
        stdout=subprocess.PIPE,
        status=f"cloning {remote}",
        measure_dir=into / ".git",
        each_look=own.look,
    )
    if proc.returncode != 0:
        raise common.SnapshotError(
            f"clone failed (rc={proc.returncode})\n{proc.stdout.strip()}"
        )

    if not gitrun.git(into / ".git", None, ["for-each-ref", "--count=1"], cwd=into).stdout.strip():
        raise common.SnapshotError(remote_ops.nothing_at(remote))          # git clones nothing with a warning and exit 0

    vault_store.ensure_byte_exact(into, into / ".git")
    gitrun._run(["git", "-C", str(into), "config", remote_ops._RESTORED_MARK, "true"])

    # A tag or commit needs no branch: demanding one failed the restore of a pin whose branch was
    # gone (review r54).
    pinned = ref is not None and ref != branch and gitrun._run(
        ["git", "-C", str(into), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE).returncode == 0
    if not branch_explicit and not pinned:
        branch = (_branch_named_by(into, ref) if ref else None) or _resolve_assumed_branch(into, branch, remote)

    # A --no-checkout clone has no local branch, so a revision like
    # "snapshot~3" cannot resolve until the branch exists locally.  When the
    # requested revision *is* the branch, checking it out materialises both at
    # once; otherwise the branch ref is created without touching the worktree
    # (``git branch``), and only the requested revision is checked out --
    # checking the branch out first would write the whole tree twice.
    target = branch
    if ref and ref != branch:
        restore_names._ensure_local_branch(into, branch)      # for a revision named from it: snapshot~3
        proc = gitrun._run(
            ["git", "-C", str(into), "rev-parse", "--verify", f"{ref}^{{commit}}"],
            text=True,
            encoding="utf-8",
            errors="surrogateescape",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if proc.returncode != 0:
            raise common.SnapshotError(
                f"cannot resolve '{ref}' in the vault\n{proc.stderr.strip()}"
            )
        sha = proc.stdout.strip()
        verified_rev, unholdable, selection = _checkout(into, sha, detach=True, only=only)
        target = f"{ref} ({sha[:12]})"
    else:
        verified_rev, unholdable, selection = _checkout(into, branch, only=only)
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
            f"and were not restored:\n{shown}{more}\n{elsewhere} to get them.\n"
            "These paths are staged for deletion even outside a selection. HEAD is detached to protect the branch. Do not commit in this clone."
        )

    # The snapshot-time warning about embedded repositories is years and
    # machines away by the time someone restores; the restored revision is
    # where the broken directory actually materialises, so repeat it here
    # rather than let the certification below claim byte-exactness for a tree
    # with holes in it.
    restored_gitlinks = [
        path for path in stage.find_gitlinks(into / ".git", into, verified_rev)
        if selection is None or selection.contains_path(path)
    ]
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
    unselected = selection.unselected if selection is not None else set()
    omitted = set(unholdable) | unselected
    applied, skipped = mtimes.apply_recorded_mtimes(into, rev=verified_rev, skip=omitted)
    if applied or skipped:
        print(f"restored the modification time of {applied} file(s)")
        if skipped:
            print(f"Warning: the modification time of {skipped} restored file(s) could not be set", file=sys.stderr, flush=True)

    # A restore that differs from the snapshot is not a restore, and the
    # autocrlf class of bug is invisible to `git status` -- so check the bytes.
    mismatched = verify_restore(into, verified_rev, omitted)
    as_text = links_written_as_text(into, verified_rev, mismatched)
    if as_text:
        shown = "\n".join(f"  {path}" for path in as_text[:10])
        more = f"\n  ... and {len(as_text) - 10} more" if len(as_text) > 10 else ""
        print(
            f"\nWarning: {len(as_text)} symbolic link(s) in this snapshot were written as text files "
            f"holding their target, because this machine cannot create links (core.symlinks is "
            f"false):\n{shown}{more}\n{restore_names.links_as_text_advice(links_work_here=restore_names.can_make_links(into))}; "
            "everything else was restored and is verified below."
        )
        mismatched = [path for path in mismatched if path not in set(as_text)]
    rewritten = name_rewritten(into, verified_rev, mismatched)
    if rewritten:
        mismatched = [path for path in mismatched if path not in set(rewritten)]
    names_said: list[str] = []
    mismatched = restore_names.report_names_not_restored_as_named(
        into, verified_rev, set(unholdable), mismatched, names_said, unselected=unselected or None)
    names_differ = bool(names_said)
    if mismatched:
        shown = "\n".join(f"  {path}" for path in mismatched[:20])
        extra = (
            ""
            if len(mismatched) <= 20
            else f"\n  ... and {len(mismatched) - 20} more"
        )
        raise common.SnapshotError(
            f"{len(mismatched)} restored file(s) do not match the snapshot "
            f"byte-for-byte:\n{shown}{extra}\n"
            f"The blobs in the vault are intact -- this is a defect in the "
            f"checkout, so please report it rather than trusting the restore."
        )

    if verify:
        proc = gitrun._run(
            ["git", "-C", str(into), "fsck", "--no-progress", "--no-dangling"],
            text=True,
            encoding="utf-8",
            errors="surrogateescape",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            status="checking the restored object store", stall_limit=None,          # reads everything and writes nothing: a large one was killed after ten minutes (W759)
        )
        if proc.returncode != 0:
            raise common.SnapshotError(
                f"git fsck failed in {into} (rc={proc.returncode})\n"
                f"{proc.stdout.strip()}"
            )
        print("git fsck: object store intact")

    if payload_sample is None and selection is None:
        payload_restore.mark_restore_pending(into, verified_rev, len(unholdable), len(as_text), names_differ)
    skipped = payload_restore.restore_payload(
        remote, into, allow_low_disk=allow_low_disk, sample=payload_sample,
        rev=verified_rev, only=selection,
    )
    own.whole = not (skipped or unholdable or names_differ)

    files = 0
    uncounted: "list[OSError]" = []
    for _folder, dirs, names in payload_restore.walk_long(into, onerror=uncounted.append):
        if ".git" in dirs:
            dirs.remove(".git")      # as ``".git" not in p.parts`` did, at every level
        files += len(names)
    print(f"restored {'at least ' if uncounted else ''}{files} files from {target} into {into}")
    # After a renamed, collided or excluded name the proof covers the files that were
    # written, not the whole snapshot (AA14); the exit status is unchanged.
    partial = bool(unholdable or as_text or rewritten or names_differ or skipped)
    if unholdable or names_differ or skipped:          # something is not on the disk; a link written as its text is
        from . import runreport
        runreport.RUN_FACTS["left_out"] = True
    print(
        (f"verified byte-exact for the {selection.file_count} selected file(s) (not the whole snapshot), against "
         if selection is not None and not partial
         else "verified byte-exact for the files written, against " if partial
         else "verified byte-exact against ") + (
            verified_rev if not re.fullmatch(r"[0-9a-f]{40,64}", verified_rev)
            else verified_rev[:12] if ref else f"{branch} ({verified_rev[:12]})")          # the branch asked for, never cut, and the commit that was checked
        + (f" ({len(unholdable)} unrepresentable name(s) excluded)" if unholdable else "")
        + (f" ({len(as_text)} link(s) written as text)" if as_text else "")
        + (f" ({len(rewritten)} link(s) changed by Windows)" if rewritten else "")
        + (f" ({skipped} large file(s) not restored)" if skipped else "")
    )
    payload_restore.clear_restore_pending(into)          # last: a run that ends before this is continued by the same command, one that ends after it has nothing left to say
    return partial


def _remove_tree(path: Path) -> None:
    """``rmtree`` that also removes git's read-only object files on Windows."""
    def writable(func: Any, name: str, _exc: Any) -> None:
        os.chmod(name, stat.S_IWRITE)
        func(name)
    shutil.rmtree(payload_restore.extended_path(path), onerror=writable)


def restore_drill(
    remote: str, branch: str, ref: str | None, sample: int, *, branch_explicit: bool,
    allow_low_disk: bool = False, allow_synced: bool = False,
) -> bool:
    """Restore into a temporary directory, check it, and delete it.

    The point is the answer to "would a restore work today", asked without the
    operator choosing a destination or cleaning up.  Everything a restore checks
    is checked (every file byte-for-byte, ``git fsck``); only the payload is
    sampled, since it is the part that costs hours.  A failure keeps the
    directory (:func:`restore` names it): a restore that failed is the evidence,
    until the first drill half a day later.
    """
    from . import guards, runreport
    scratch = git_util.new_scratch("grs-drill-")
    for left in git_util.stale_scratch(scratch.parent, 12 * 3600):          # one for each failed drill, and a drill every night filled the disk with them (W644)
        if left.name.startswith("grs-drill-"):
            print(f"removing the folder of an earlier drill that did not end well: {left}", flush=True)
            _delete_drill(left)
    into = scratch / "restore"
    try:
        guards.check_paths_are_unsynced(("drill directory", scratch), allow_synced=allow_synced)
    except common.SnapshotError:
        _delete_drill(scratch)
        raise
    started = time.monotonic()
    print(f"restore drill: restoring into {into} (removed afterwards)", flush=True)
    try:
        partial = restore(remote, into, branch, ref, verify=True, branch_explicit=branch_explicit,
                          allow_low_disk=allow_low_disk, payload_sample=sample)
    except common.SnapshotError:
        with contextlib.suppress(OSError):          # goes only while empty: a restore that wrote something is kept
            scratch.rmdir()
        raise
    seconds = time.monotonic() - started
    _delete_drill(scratch)
    verdict = ("what this machine can hold restores byte-exact, NOT every file or name (see above)" if partial
               else "the snapshot restores byte-exact")
    print(f"restore drill {'finished but NOT complete' if runreport.RUN_FACTS.get('left_out') else 'passed'} in {gitrun._fmt_elapsed(seconds)}: {verdict}, "
          f"git fsck is clean and every {'downloaded' if partial else 'sampled'} payload file matches its SHA-256", flush=True)
    runreport.RUN_FACTS.update(drill_seconds=round(seconds, 1), sample=sample)
    return partial


def drill_sample(text: str) -> int:
    """The payload files a drill fetches: a positive number, or ``all``."""
    if text == "all":
        return sys.maxsize
    if not (text.isascii() and text.isdigit()) or int(text) < 1:
        raise common.SnapshotError(f"drill takes a positive number or 'all', not '{text}'")
    return int(text)


def restore_drill_command(args: argparse.Namespace) -> int:
    if not args.remote:
        raise common.SnapshotError("drill requires --remote <url>")
    from . import runreport
    restore_drill(
        args.remote, args.branch or args.remembered_branch or common.DEFAULT_BRANCH, args.ref, drill_sample(args.restore_drill),
        branch_explicit=bool(args.branch), allow_low_disk=args.allow_low_disk,
        allow_synced=args.allow_synced,
    )
    return runreport.EXIT_WARNINGS if runreport.RUN_FACTS.get("left_out") else 0
