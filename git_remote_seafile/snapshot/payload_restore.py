"""Fetches the large files of a snapshot, checks each against its hash and puts it in place; also continues a restore that stopped."""

from __future__ import annotations

import errno
from .. import git_util, still
from ..blob import store as blob_store
from ..client_base import status_of
from ..url import mask_url, without_password

import json
import os
import random
import sys
import time
import unicodedata
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from . import common
from . import gitrun
from . import payload_guards
from . import payload_manifest
from . import payload_upload

if TYPE_CHECKING:
    from ..client import SeafileClient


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


def below(path: str, root: "str | Path") -> str:
    """``os.path.relpath`` for a *path* that a walk of *root* gave.  On Windows ``relpath`` asks what a name means, and
    a file called ``nul`` is the device to it: it raised, and no snapshot of that tree was ever taken (W343)."""
    if os.name != "nt":
        return os.path.relpath(path, root)
    top = os.path.join(os.path.abspath(root), "")
    if os.path.join(path, "") == top:
        return "."
    return path[len(top):] if path.startswith(top) else os.path.relpath(path, root)


def is_junction(path: "str | Path") -> bool:
    """Whether the folder *path* is a junction or a mount point: a folder somewhere else, which no walk of the source enters."""
    try:
        st = os.lstat(extended_path(Path(path)))
    except OSError:
        return False
    return git_util.leads_elsewhere(st) and not os.path.islink(extended_path(Path(path)))


def walk_long(root: "Path | str", onerror: "Callable[[OSError], Any]") -> Any:
    """``os.walk(root)``, but a directory past 260 characters is entered on every Windows.

    Without ``LongPathsEnabled`` a plain walk treats such a directory as unreadable and
    skips it with no error the caller sees, so a backup left out everything under it
    (AA24).  The walk runs on the extended-length form and the prefix is taken off what
    it yields, so callers keep plain ``dirpath`` values (and still wrap a path in
    ``extended_path`` before a stat, as they did).  Elsewhere it is ``os.walk``.

    *onerror* has no default: a folder that could not be listed was taken for an empty one in eight walks (W784, W789).  ``prewrite.stop_if_unlisted`` ends the run.

    A junction is yielded among the folders and never entered: the plain walk goes into one, past 260 characters without an end when two lead to each other (W650).
    """
    if os.name != "nt":
        yield from os.walk(root, onerror=onerror)
        return
    bs = chr(92)
    prefix = bs * 2 + "?" + bs
    long_root = extended_path(Path(os.path.abspath(str(root))))

    def told(exc: OSError) -> None:          # its path loses the prefix as well: compared with the source as it was, it ended the run in a traceback (check of W784)
        exc.filename = _plain(Path(os.fspath(exc.filename))) if exc.filename else exc.filename
        onerror(exc)

    for dirpath, dirnames, filenames in os.walk(long_root, onerror=told):
        if dirpath.startswith(prefix + "UNC" + bs):
            dirpath = bs + dirpath[len(prefix) + 3:]
        elif dirpath.startswith(prefix):
            dirpath = dirpath[len(prefix):]
        yield dirpath, dirnames, filenames
        dirnames[:] = [name for name in dirnames if not is_junction(os.path.join(dirpath, name))]


def _retries_a_held_placement() -> bool:
    """Only Windows holds a file for a scanner or indexer, so only there is a short wait worth it (a function, so a test
    can say "Windows" without patching ``os.name``, which changes how the whole standard library behaves)."""
    return os.name == "nt"


def _plain(path: Path) -> str:
    """*path* as a person writes it, without the prefix Windows wants for long ones."""
    from . import mtimes
    return mtimes._without_extended_prefix(str(path))


def live_paths(client: SeafileClient, rid: str, base: str, sha: str) -> "list[str]":
    """The names the repository says hold the object: those its index lists, or the old layout's place for a repository with no log.  Any other copy is on its way out: ``gc`` deletes it (W600)."""
    from git_remote_seafile import payload2
    run = payload_upload._session(client, rid, base)
    if run.head is None:
        return [f"{base}/objects/{sha[:2]}/{sha}"]
    return [payload2.object_path(payload_upload.repo_of(base), name) for name in run.names_for(sha)]


def unless_unread(client: SeafileClient, rid: str, base: str, why: "str | None") -> "str | None":
    """*why* an object was not fetched, as no answer while a retired list that may name another copy could not be read.  Whoever acts on a failure after ``candidate_paths`` asks here (W601)."""
    unread = None if why is None or isinstance(why, NotFetched) else payload_upload._session(client, rid, base).unread
    return NotFetched(f"{why}; and a retired list, which may name another copy, could not be read: {next(iter(unread.values()))}") if unread else why


def candidate_paths(client: SeafileClient, rid: str, base: str, sha: str) -> "list[str]":
    """Where a copy of the object may be: every live name of it in the repository's index, and the old layout's place for a repository with no log.

    A copy is trusted only after its bytes hash right (the caller checks), so a name that holds something else just fails and the next is tried.
    """
    from git_remote_seafile import payload2
    run = payload_upload._session(client, rid, base)
    repo = payload_upload.repo_of(base)
    live = run.names_for(sha)
    paths = [payload2.object_path(repo, name) for name in live]
    # Then a copy a cleanup took out of use (kept a month), and the old layout's place: a restore takes whatever still holds the bytes.
    paths += [payload2.object_path(repo, name) for name in payload_upload._api(lambda: run.retired_names_for(sha), "reading what cleanups took out of use") if name not in live]
    paths.append(f"{base}/objects/{sha[:2]}/{sha}")
    return paths


#: Seconds before each attempt after a failed transfer: a dropped link is back within these.
_DOWNLOAD_WAITS = (0.0, 2.0, 10.0, 30.0)


def _may_pass(exc: Exception) -> bool:
    """Whether a failed download is a dropped or busy link, worth asking again; a refused token or a missing right answers the same for ever."""
    status = status_of(exc)
    return isinstance(exc, OSError) or status == 429 or (status is not None and 500 <= status < 600)


class NotFetched(str):
    """Why a file was not fetched, when that was a failure and not an answer: it says nothing about whether the bytes are there."""


#: The server was asked for every name the object could have and has none of them: an answer, unlike ``NotFetched``.
_NOT_THERE = "object not found on the server"


def _settled(client: SeafileClient, rid: str, unread: "dict[str, NotFetched | None]", size: int, wrong: "list[str]") -> "NotFetched | None":
    """What the folder's listing says of the copies whose bytes did not arrive; ``None`` when it settles every one of them.

    *unread* holds each of them with what its download said, ``None`` for "not found".  Only a listing says that a file is not there: a
    proxy, or a server that is starting, also answers "not found" (W586); and a copy that is not listed after its download failed was
    there a moment ago, so that settles nothing.  A copy listed with another size is damaged, and joins *wrong*: one that is too long is
    refused by the download every time (W577)."""
    from git_remote_seafile import listing
    from git_remote_seafile.client import SeafileAPIError
    open_: "NotFetched | None" = None
    for path, said in unread.items():
        if not hasattr(client, "list_dir_checked"):
            open_ = said or open_
            continue
        folder, _, name = path.rpartition("/")
        try:
            entry = next((e for e in listing.entries_of(client, rid, folder or "/") if e.get("name") == name and e.get("type") != "dir"), None)
        except (SeafileAPIError, OSError) as exc:
            open_ = said or NotFetched(f"whether the server has the object could not be asked ({type(exc).__name__}: {exc})")
            continue
        if entry is None:
            open_ = said or open_
            continue
        listed = entry.get("size")
        if isinstance(listed, int) and not isinstance(listed, bool) and listed != size:
            wrong.append(path)
        else:
            open_ = said or NotFetched("the server lists the object and did not give its bytes: run it again")
    return open_


class ObjectsNotThere(common.SnapshotError):
    """Large files are missing, and for each of them the server answered that it has no copy: nothing failed on the way."""


def _download_verified(
    client: SeafileClient, rid: str, source_paths: "list[str]", dest: Path, item: dict[str, Any], scratch: Path,
    wrong: "list[str] | None" = None, took: "list[str] | None" = None,
) -> str | None:
    """Fetch one object to ``dest`` via a temporary file; ``None`` on success, else why not.

    The temporary file is under ``.git`` (``scratch``), never beside ``dest``: a
    ``<name>.part`` next to the payload file collided with a real file of that
    name that git had just restored, which was overwritten and then renamed
    away -- and the restore went on to certify the tree.

    Every name is asked in every round until it is known to be damaged, whatever another one answered: a good copy was never tried while the first
    name listed answered a server error (W575).  A download that was cut short is continued in the next round.  Each
    name has a partial file of its own, so that a damaged copy never spoils what a good one has sent.

    What is returned for a failure is an answer only when it is not ``NotFetched``: then every copy was read whole
    from byte 0 twice and has the same other bytes (one garbled answer says nothing of the file: W752), or the folder lists it with another size, or neither the server nor the folder has it.  A large file can be recorded as lost on that answer.
    *wrong* receives the names of the damaged copies, also of those passed over before a good one; *took* the name of the copy that was good.
    """
    asked = wrong is not None          # by ``payload verify``: a restore and a push do not pay for more than one good copy
    stem = f"{item['sha256']}.{os.getpid()}"
    parts = [scratch / (f"{stem}.{n}.part" if n else f"{stem}.part") for n in range(max(1, len(source_paths)))]
    wrong = [] if wrong is None else wrong

    def remove(paths: "list[Path]") -> None:
        for path in paths:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass          # a held handle: this one file fails, the restore goes on

    def read(part: Path, source_path: str) -> "str | None":
        """One copy, as far as it comes: "" when it is the object, ``None`` for "not found", else what is wrong with it, read from byte 0.
        Fewer bytes than the object has are a failure: a proxy's page comes with 200 too, and only the listing tells it from a file that is short."""
        from ..client import WrongSizeError
        max_bytes: int | None = item["size"]
        while True:
            held = part.stat().st_size if part.exists() else 0
            try:
                got = client.download_file_to(rid, source_path, part, max_bytes=max_bytes, resume_from=held)
            except WrongSizeError:
                if max_bytes is not None:
                    max_bytes = None          # W672: an earlier manifest may record a smaller size than the stored object; SHA-256 below decides
                    continue
                raise
            except Exception as exc:
                others = [each for each in parts if each != part and each.exists()]
                if getattr(exc, "errno", None) == errno.ENOSPC and others:
                    remove(others)          # what the other copies sent may be all that is in the way
                    if not any(each.exists() for each in others):
                        continue
                raise
            if not got:
                return None
            size = part.stat().st_size
            digest = payload_upload._sha256_file(part)
            if digest == item["sha256"]:
                if size != item["size"]:
                    print(
                        f"Note: {item['path']}: recorded size in snapshot ({item['size']}) differs from actual size ({size}); SHA-256 matches.",
                        file=sys.stderr, flush=True,
                    )
                return ""
            part.unlink(missing_ok=True)
            if not held and size != item["size"]:
                raise common.SnapshotError(f"size {size}, manifest says {item['size']}")
            if not held:
                came.append(digest)
                return "SHA-256 does not match the manifest"
            # continued from a partial, so nothing is known of the copy yet: read it again from the start

    def ask_the_doubted_again(good: str) -> None:
        """A copy that gave other bytes, and was passed over because another is good, is named only when it gives the same ones again (W752).  After the good one is in place: a full disk removes the parts."""
        from git_remote_seafile.client import SeafileAPIError
        for part, path in zip(parts, source_paths, strict=False):
            if path in doubted and path not in damaged and path != good:
                try:
                    if read(part, path) and came[-1] == doubted[path]:
                        wrong.append(path)
                except (SeafileAPIError, RuntimeError, OSError, ValueError) as exc:          # not read is not damaged, and the object is whole
                    print(f"Note: {path} gave other bytes once and could not be read again ({exc}); another copy is whole. Run payload verify again to ask once more", file=sys.stderr, flush=True)
                remove([part])

    for each in parts:
        each.unlink(missing_ok=True)      # a first attempt starts from nothing; only a retry resumes (RESUME.md D2)
    part = parts[0]
    last = ""
    verified = passing = False
    unread: "dict[str, NotFetched | None]" = {}          # the copies whose bytes did not arrive in the last round, and what was said
    damaged: "list[str]" = []          # read whole twice: not asked again, for nothing new can come of it
    came: "list[str]" = []          # the hash of the last body that came whole and was not the object
    doubted: "dict[str, str]" = {}          # a copy of which one download gave other bytes, and their hash
    try:
        for wait_seconds in _DOWNLOAD_WAITS:
            if passing:
                still.pause(wait_seconds, "waiting before a download that failed is tried again")
            passing, again, unread = False, False, {}
            for part, source_path in zip(parts, source_paths, strict=False):          # every copy the index names, then the next: a bad one is not the end
                if source_path in damaged:
                    continue
                try:
                    why = read(part, source_path)
                except Exception as exc:  # noqa: BLE001 - a copy that cannot be fetched is not the end while another is named; a dropped transfer is waited out and continued
                    if getattr(exc, "errno", None) == errno.ENOSPC:
                        raise common.SnapshotError(f"the disk is full (downloading into {_plain(scratch)})") from None
                    said = str(exc) if isinstance(exc, common.SnapshotError) else f"{type(exc).__name__}: {exc}"
                    unread[source_path] = NotFetched(said)
                    passing = passing or _may_pass(exc)
                    continue
                if why == "":
                    verified = True
                    if took is not None:
                        took.append(source_path)
                    break
                if why is None:
                    unread[source_path] = NotFetched("the server gave other bytes and then said that the object is not there: run it again") if source_path in doubted else None
                elif doubted.get(source_path) != came[-1]:          # asked once more in the next round, after every other copy
                    doubted[source_path], again = came[-1], True
                    unread[source_path] = NotFetched("what came was not the object, and no second download has said the same: run it again")
                else:
                    last = why
                    damaged.append(source_path)
            if verified or not passing and not again:
                break          # a refusal, and a copy that was read whole, answer the same every time (round 11b, Opus B6: four rounds of a 4 GiB object)
    finally:
        remove([each for each in parts if not (verified and each == part)])
    wrong += damaged
    if verified:
        # Placing the file is not the transfer: a name this volume refuses or a read-only folder fails
        # the same way every time, and trying again re-downloads the whole object (fable-S3-6).
        # A scanner or indexer on Windows can hold the file for a moment (WinError 5 or 32): that is the one
        # failure worth a short wait.  The verified bytes are never deleted for failing to move: the scratch
        # folder is removed with the run, and a rerun fetches again either way.
        for tries in range(5):
            try:
                if not blob_store.place_new(part, dest, atomic_only=True):
                    raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(dest))
                if asked:
                    ask_the_doubted_again(source_path)
                return None
            except PermissionError as exc:
                last = f"could not place the downloaded file: {type(exc).__name__}: {exc}"
                if not _retries_a_held_placement() or tries == 4:
                    break
                time.sleep(0.2 * (tries + 1))
            except OSError as exc:
                last = f"could not place the downloaded file: {type(exc).__name__}: {exc}"
                break
        return NotFetched(last)          # fetched and right, but not placed here
    unsettled = _settled(client, rid, unread, item["size"], wrong)
    if unsettled is not None:
        return unsettled
    return (last or "the server holds it with another size than the manifest says") if wrong else _NOT_THERE


#: Set in a restored repository once its git part is verified and its payload is still to come;
#: the value is the commit.  The same command then continues instead of refusing a non-empty folder.
_PENDING_MARK = "seafilesnapshot.restorepending"

#: What the first run could not restore, kept with the mark so that a continued run does not
#: end by claiming more than the first one would have.
_LEFT_OUT_MARK = "seafilesnapshot.restoreleftout"
#: set beside it when something is not on the disk at all (a link written as its text is): the continued run's exit status says so too
_NOT_ON_DISK_MARK = "seafilesnapshot.restorenotondisk"
#: links written as text: said again by the run that continues, as a Warning, and no reason for "not complete" (the fresh run does not count them either: round 12, P3-5)
_AS_TEXT_MARK = "seafilesnapshot.restoreastext"


_ASK_AGAIN = "run the same command again to ask once more, and if it says the same, restore into an empty folder"


class RestoreRefused(common.SnapshotError):
    """An unfinished restore that must not be continued: running it again would refuse again."""


def in_restored(into: Path, *args: str) -> "str | None":
    """The output of git in the restored folder, or ``None`` if it failed.  That folder only, never a parent."""
    if not (into / ".git").is_dir():
        return None
    proc = gitrun.git(into / ".git", into, list(args), cwd=into, check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


def pending_restore(into: Path) -> "str | None":
    """The commit an unfinished restore in *into* was restoring, or ``None``.  Raises when git cannot say: read as "none", the person was told to delete what can be continued (W568)."""
    if not (into / ".git").is_dir():
        return None
    return gitrun.config_said(into / ".git", into, ["--local", "--get", _PENDING_MARK], cwd=into).strip() or None


def mark_restore_pending(into: Path, rev: str, unholdable: int = 0, as_text: int = 0,
                         names_differ: bool = False) -> None:
    if not (into / payload_upload.PAYLOAD_MANIFEST).is_file():
        return                                      # no large files: nothing to continue
    sha = in_restored(into, "rev-parse", "--verify", f"{rev}^{{commit}}")
    left_out = [text for count, text in (
        (unholdable, f"{unholdable} file(s) whose names this volume cannot hold"),
        (names_differ, "name(s) that were not restored as named"),
    ) if count]
    marks = [(_LEFT_OUT_MARK, "; ".join(left_out))] if left_out else []
    if as_text:
        marks.append((_AS_TEXT_MARK, f"{as_text} symbolic link(s) written as text files"))
    if unholdable or names_differ:
        marks.append((_NOT_ON_DISK_MARK, "true"))
    # The pending mark last, and only after the others: without them a continued restore would call itself complete (W568).
    if not sha or any(in_restored(into, "config", name, value) is None for name, value in (*marks, (_PENDING_MARK, sha))):
        print("Warning: could not mark this restore as resumable; if it stops while fetching large "
              "files, delete the folder and restore again.", flush=True)
    else:
        print("fetching large files; if this stops, run the same command again to continue.", flush=True)


def clear_restore_pending(into: Path) -> None:
    # The pending mark first: a run that finds it must also find what the first one left out.
    code = gitrun.git(into / ".git", into, ["config", "--unset", _PENDING_MARK], cwd=into, check=False).returncode
    if code == 0:
        for name in (_LEFT_OUT_MARK, _NOT_ON_DISK_MARK, _AS_TEXT_MARK):
            in_restored(into, "config", "--unset", name)          # absent unless something was left out
    elif code != 5:          # 5: there is no such mark
        print(f"Warning: could not clear {_PENDING_MARK} in {into}; running this restore again "
              "would check the large files once more.", flush=True)


def _require_same_restore(remote: str, into: Path, sha: str, wanted: "str | None") -> None:
    """Refuse to continue unless *into* still is the restore of *sha* that this command asks for."""
    def refuse(why: str) -> RestoreRefused:
        return RestoreRefused(f"{into} holds an unfinished restore of {sha[:12]}, but {why}. "
                              "Restore into an empty folder instead.")

    origin = in_restored(into, "config", "--local", "--get", "remote.origin.url")
    if (made_from := without_password(origin or "")) != remote:
        raise refuse(f"it was made from {mask_url(made_from)!r}, not from {remote!r}")
    if wanted and in_restored(into, "rev-parse", "--verify", f"{wanted}^{{commit}}") != sha:
        raise refuse(f"'{wanted}' is not that commit there")
    if in_restored(into, "rev-parse", "--verify", "HEAD") != sha:
        raise refuse("another commit has been checked out there since")
    committed = in_restored(into, "rev-parse", "--verify", f"{sha}:{payload_upload.PAYLOAD_MANIFEST}")
    on_disk = in_restored(into, "hash-object", "--no-filters", "--", str(into / payload_upload.PAYLOAD_MANIFEST))
    if committed is None or committed != on_disk:
        raise refuse(f"its {payload_upload.PAYLOAD_MANIFEST} is missing or has been changed")


def _marks_of_the_first_run(into: Path) -> "dict[str, str] | None":
    """What the first run recorded, by mark; ``None`` when git could not read it (exit 1 is "no such mark")."""
    found: dict[str, str] = {}
    for name in (_LEFT_OUT_MARK, _AS_TEXT_MARK, _NOT_ON_DISK_MARK):
        proc = gitrun.git(into / ".git", into, ["config", "--local", "--get", name], cwd=into, check=False)
        if proc.returncode not in (0, 1):
            return None
        found[name] = proc.stdout.strip()
    return found


def _end_continued_restore(into: Path, sha: str, skipped: int, name_rewritten: "Callable[[Path, str, list[str]], list[str]]") -> bool:
    """Say what is not as the snapshot has it; True when something was left out.  *name_rewritten*: names the links that this system cannot hold as they are, and gives them back."""
    marks = _marks_of_the_first_run(into)
    left_out, as_text, not_on_disk = (marks[name] for name in (_LEFT_OUT_MARK, _AS_TEXT_MARK, _NOT_ON_DISK_MARK)) if marks is not None else ("", "", "")
    if marks is None:
        print(f"\nWarning: could not read what the first run recorded in {into / '.git'}, so whether it "
              f"left something out is not known; {_ASK_AGAIN}.", flush=True)
    # The other files were verified by the first run.  What differs from the snapshot now (edited,
    # deleted, or never written) is named, not changed.
    diff = gitrun.git(into / ".git", into, ["-c", "core.quotePath=false", "diff", "-z", "--name-status", "--no-renames", sha], cwd=into, check=False)
    compared = diff.returncode == 0
    said = diff.stdout.split("\0") if compared else []          # status, path, status, path: a name may hold what splits lines
    changed = [f"{status}\t{path}" for status, path in zip(said[::2], said[1::2], strict=False)]
    if changed:          # as the fresh run: named, and not a reason for "not complete" (W803)
        rewritten = set(name_rewritten(into, sha, [line.split("\t", 1)[-1] for line in changed]))
        changed = [line for line in changed if line.split("\t", 1)[-1] not in rewritten]
    if not compared:
        print(f"\nWarning: could not compare the other files with the snapshot (git diff failed: {(diff.stderr or '').strip()}), so "
              f"whether they are all there is not known; {_ASK_AGAIN}.", flush=True)
    if changed:
        print(f"\nWarning: {len(changed)} file(s) differ from the snapshot (changed or removed since the "
              "first run, or never written by it); they are left as they are:\n  "
              + "\n  ".join(changed[:10]) + (f"\n  ... and {len(changed) - 10} more" if len(changed) > 10 else ""),
              flush=True)
    if left_out:
        print(f"\nWarning: the first run could not restore everything: {left_out}.", flush=True)
    if as_text:          # a Warning as in the fresh run, and as there not a reason for "not complete": the files are on the disk
        print(f"\nWarning: the first run wrote {as_text}.", flush=True)
    whole = not (marks is None or left_out or not_on_disk or changed or not compared or skipped)
    print(f"restore of {sha[:12]} into {into} is complete" if whole else
          f"restore of {sha[:12]} into {into} is not complete: see the warnings above")
    if not whole:
        # One fact for the exit status, decided from the same facts as the line above: it said "not complete" and exited 0 when only `changed` or a failed
        # diff was the reason (round 11b, Opus B1; class AC), and once the mark is cleared no later run can continue it.
        from . import runreport
        runreport.RUN_FACTS["left_out"] = True
    if marks is not None and compared:          # else the same command again asks once more.  Last: a run that ended before it had said all this can be run again
        clear_restore_pending(into)
    return not whole


def continue_restore(remote: str, into: Path, branch: str, ref: "str | None", branch_explicit: bool,
                     allow_low_disk: bool, verify: bool, name_rewritten: "Callable[[Path, str, list[str]], list[str]]") -> bool:
    """Download what an unfinished restore in *into* still lacks; True when the whole is not restored.

    Deletes and overwrites nothing.
    """
    sha = pending_restore(into) or ""
    wanted = ref or (branch if branch_explicit else None)
    _require_same_restore(remote, into, sha, wanted)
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
        proc = gitrun.git(into / ".git", into, ["fsck", "--no-progress", "--no-dangling"], cwd=into, check=False,
                          status="checking the restored object store", stall_limit=None)          # W759
        if proc.returncode != 0:
            raise common.SnapshotError(
                f"git fsck failed in {into} (rc={proc.returncode})\n{(proc.stdout + proc.stderr).strip()}")
        print("git fsck: object store intact")
    skipped = restore_payload(remote, into, allow_low_disk=allow_low_disk, rev=sha)
    return _end_continued_restore(into, sha, skipped, name_rewritten)


def restore_payload(
    remote: str, into: Path, *, allow_low_disk: bool = False, sample: int | None = None,
    rev: "str | None" = None, only: Any = None,
) -> int:
    """Download and verify the payload a restored snapshot's manifest names.

    A security problem in the manifest refuses it whole.  A name this volume cannot
    hold is left out with a ``Warning:``, as a git-stored one is.  An entry that would
    overwrite something already there, or fails to download or verify, is reported --
    the rest is restored -- and the run then fails.  A file already in place that verifies is kept, so
    a rerun into the same directory picks up where it stopped.  With *sample* only
    that many files, chosen at random, are fetched (the restore drill).

    Returns how many files were left out for their names.  With *only* (a
    ``restore_only.Selection``) the manifest is read from *rev* of the clone -- a partial restore
    does not write it -- validated whole, and then cut to the selection.
    """
    if only is not None or rev is not None:
        from . import restore_only          # from the commit: a manifest the folder does not show is not a snapshot without large files
        manifest = restore_only.read_manifest(into, rev or "HEAD")
        if manifest is None:
            return 0
    else:
        manifest_path = into / payload_upload.PAYLOAD_MANIFEST
        if not manifest_path.is_file():
            return 0
        try:
            manifest = json.loads(manifest_path.read_bytes())
        except (ValueError, RecursionError) as exc:
            raise common.SnapshotError(f"the snapshot's payload manifest is unreadable: {exc}") from None
    files = payload_manifest.validate_manifest(manifest, into)
    in_manifest = len(files)
    if only is not None:
        files = [item for item in files if only.contains_path(item["path"])]
    total_files = len(files)
    if sample is not None and sample < total_files:
        files = random.sample(files, sample)
    problem = payload_guards.restore_space_problem(files, into, allow_low_disk=allow_low_disk)
    if problem is not None:
        raise common.SnapshotError(problem)
    client, rid, repo, base, server_url = payload_upload.open_repository(remote)
    of = f" of {in_manifest}" if len(files) < in_manifest else ""
    print(f"restoring {len(files)}{of} payload file(s) from {repo}/payload2 ...", flush=True)
    scratch = extended_path(into / ".git" / f"grs-restore-{os.getpid()}")     # one per run
    scratch.mkdir(parents=True, exist_ok=True)
    try:
        return _restore_payload_files(client, rid, base, files, into, scratch)
    finally:
        git_util.remove_tree(scratch)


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


def _spelled_differently(listings: "dict[str, set[str]]", dest: Path, rel: str) -> str | None:
    """The name a file already in place goes by, when it is not the manifest's spelling.

    The files git checked out are not in ``owners``, so on a folding volume a manifest name that differs
    from one of them only by case found "its" file already there with the right bytes and was reported
    verified while only the other spelling sat on disk (review c305b0a gemini-S3-5 a).  The directory's own
    listing says which spelling the disk holds; a rerun into the same directory sees the manifest's own.
    """
    names = listings.get(str(dest.parent))
    if names is None:
        try:
            names = {unicodedata.normalize("NFC", name) for name in os.listdir(dest.parent)}
        except OSError:
            names = set()
        listings[str(dest.parent)] = names
    wanted = unicodedata.normalize("NFC", dest.name)
    if not names or wanted in names:
        return None
    folded = wanted.casefold()
    return next((name for name in sorted(names) if name.casefold() == folded), "another file")


def _what_is_in_the_way(dest: Path, listings: "dict[str, set[str]]", rel: str) -> str:
    """What stands at *dest*, said from what it is (round 11b, Opus B4: a file edited since the first run was called a case collision; class AC)."""
    if dest.is_symlink():
        return "a link"
    if dest.is_dir():
        return "a folder"
    other = _spelled_differently(listings, dest, rel)
    if other is not None:
        return f"this filesystem treats the name as the same as {other}"
    return "a file with other content: edited since the first run, or not this snapshot's"


def _restore_payload_files(
    client: SeafileClient, rid: str, base: str, files: list[dict[str, Any]], into: Path, scratch: Path
) -> int:
    from . import remote_ops, restore_names
    problems: list[str] = []
    going: list[str] = []          # restored whole, from a copy that is out of use (W600)
    unset: list[str] = []          # restored whole, but its time or executable bit could not be set
    unholdable: list[str] = []
    done = 0
    not_there = 0          # of the problems, those that are an answer of the server and no failure
    lost: "set[str] | None" = None          # read from the repository only when a file fails: a restore that succeeds needs no word about it
    #: (device, file index) -> the manifest path that owns that file on disk: two entries that
    #: a folding volume maps to one file must not both count as restored (review dfd2269,
    #: gemini-4-hydrogen-2-G1.1: identical bytes made the second one "verified" in silence).
    owners: dict[tuple[int, int], str] = {}
    listings: dict[str, set[str]] = {}
    # What the volume under *into* refuses, on every platform: a FAT volume mounted on Linux drops a trailing
    # dot (the file then sat under another name and was reported verified) or refuses a colon after the whole
    # object was downloaded (review c305b0a gemini-S3-5 b).  Windows keeps its fixed rules.
    name_problem = restore_names.destination_name_problem(into)
    total_bytes = sum(item["size"] for item in files)
    fetched = 0
    started = last_pulse = time.monotonic()

    def set_time_and_mode(rel: str, dest: Path, item: "dict[str, Any]") -> None:
        """Also of a file an earlier run put in place: it may have been stopped before this (W576)."""
        try:
            if item.get("mode") == "100755" and os.name != "nt":
                dest.chmod(git_util.with_execute_bits(dest.stat().st_mode))
            os.utime(dest, ns=(item["mtime_ns"], item["mtime_ns"]))
        except (OSError, OverflowError, ValueError) as exc:          # content verified; the time and the mode are not worth failing for, but are said
            unset.append(f"{rel} ({exc})")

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
            if dest.is_file() and not dest.is_symlink() and payload_upload._sha256_file(dest) == sha:
                other = _claim(owners, dest, rel) or _spelled_differently(listings, dest, rel)
                if other is not None:
                    problems.append(f"{rel}: skipped, this filesystem treats the name as the same "
                                    f"file as {other}, which was restored first")
                    continue
                set_time_and_mode(rel, dest, item)
                done += 1
                continue
            problems.append(f"{rel}: skipped, something else is already there ({_what_is_in_the_way(dest, listings, rel)}); it is left as it is")
            continue
        print(f"downloading [{index}/{len(files)}] {rel} ({remote_ops.human_bytes(item['size'])})", flush=True)
        tried = candidate_paths(client, rid, base, sha)
        took: "list[str]" = []
        why = unless_unread(client, rid, base, _download_verified(client, rid, tried, dest, item, scratch, took=took))
        answered = why == _NOT_THERE and not isinstance(why, NotFetched)          # by every name asked first: a failure there is not undone by an answer for the names that are new
        if why is not None:
            # The names were read once, at the start; a cleanup or a repair since then may have moved the object to a name this run does not
            # know (3.4: one re-read).  Read the head again and try the names that are new, if there are any.
            from git_remote_seafile import payload2
            payload2.reset()
            again = [path for path in candidate_paths(client, rid, base, sha) if path not in tried]
            if again:
                why = unless_unread(client, rid, base, _download_verified(client, rid, again, dest, item, scratch, took=took))
        if why is not None:
            not_there += answered and why == _NOT_THERE and not isinstance(why, NotFetched)
            if lost is None:
                lost = set(payload_upload._session(client, rid, base).lost)
                if lost:
                    print(payload_guards.lost_note(client, rid, base), flush=True)
            problems.append(f"{rel}: recorded as lost by the repository; no copy exists ({why})" if sha in lost else f"{rel}: {why}")
            continue
        if took and took[0] not in live_paths(client, rid, base, sha):
            going.append(rel)
        if not dest.is_file():       # a placement that reported success must have left the file (round 4, DeepSeek N4)
            problems.append(f"{rel}: downloaded and verified, but the file is not in place")
            continue
        set_time_and_mode(rel, dest, item)
        _claim(owners, dest, rel)
        done += 1
        fetched += item["size"]
        now = time.monotonic()
        if now - last_pulse >= payload_upload._PULSE_SECONDS:
            last_pulse = now
            print(payload_upload._progress_line(fetched, total_bytes, now - started, "downloaded"), flush=True)
    if unholdable:
        print(f"\nWarning: {len(unholdable)} payload file(s) have names this volume cannot hold and were not "
              "restored:\n  " + "\n  ".join(unholdable[:20])
              + (f"\n  ... and {len(unholdable) - 20} more" if len(unholdable) > 20 else "")
              + "\nRestore onto a Linux or macOS file system to get them.", flush=True)
    if going:
        print(f"Warning: {len(going)} large file(s) were restored from a copy that is out of use, e.g. {going[0]}. The copy that the "
              "repository lists is gone, damaged or could not be read: run 'git seafile-snapshot payload verify all' to see what to do", file=sys.stderr, flush=True)
    if unset:
        print(f"Warning: {len(unset)} large file(s) were restored, but the time or the executable bit of each could not be set, e.g. {unset[0]}", file=sys.stderr, flush=True)
    if problems:
        shown = "\n  ".join(problems[:20])
        more = f"\n  ... and {len(problems) - 20} more" if len(problems) > 20 else ""
        raise (ObjectsNotThere if not_there == len(problems) else common.SnapshotError)(
            f"{len(problems)} of {len(files)} payload file(s) were not restored "
            f"({done} were, and verified):\n  {shown}{more}"
        )
    print(f"payload verified: {done} file(s), SHA-256 matches the manifest")
    return len(unholdable)


def portable_name_warning(paths: list[str]) -> str | None:
    """A warning for payload paths a Windows restore would skip, or ``None``."""
    found = [(p, payload_manifest.windows_name_problem(p)) for p in paths]
    bad = [(p, why) for p, why in found if why]
    if not bad:
        return None
    shown = "\n".join(f"  {p}: {why}" for p, why in bad[:10])
    more = f"\n  ... and {len(bad) - 10} more" if len(bad) > 10 else ""
    return (
        f"\nWarning: {len(bad)} payload path(s) cannot be restored on Windows under that "
        f"name (a restore there skips and reports them; elsewhere they restore):\n{shown}{more}"
    )
