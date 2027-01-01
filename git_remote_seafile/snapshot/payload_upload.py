"""Finds, hashes and uploads the large files of a snapshot, and checks before and after the push that the server has them."""

from __future__ import annotations


import functools
import hashlib
import os
import sys
import re
import stat
import threading
import time
import zlib
from pathlib import Path
from typing import Any, Callable, NamedTuple, TYPE_CHECKING, TypeVar

from git_remote_seafile.client import UPLOAD_RESTARTS, HashingReader, SeafileAPIError, UploadCorruptedError, UploadSourceChangedError, status_of
from git_remote_seafile.repolog import OutcomeUnknown

from ..report import shown as shown_name
from ..url import with_url
from . import common
from . import gitrun
from . import profile
from .. import climb
from . import payload_guards
from . import payload_manifest
from . import prewrite

if TYPE_CHECKING:
    from .. import payload2
    from ..client import SeafileClient

_T = TypeVar("_T")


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
# is hashed *as it is sent* and named (by an index) only when the bytes that went out
# are the bytes the name promises; its name is used once, so a half-sent file is just an upload nothing names.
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
#: The suffix of the snapshot tool's own probe files (``placement``).  Objects are no longer uploaded under a temporary name and renamed: in format 2 an
#: object's name is used once and named by an index only after the upload is verified, so a half-sent file under its name is just an unnamed upload that the
#: floor sweep removes (second review round, C1).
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


def payload_mode(st_mode: int) -> str:
    """What the manifest says of a file's mode: whether its owner may run it."""
    return "100755" if st_mode & stat.S_IXUSR else "100644"


def parse_size(text: str) -> int:
    """``"64M"``, ``"1g"``, ``"500k"`` or ``"1048576"`` as a byte count (0 = off).

    Whole numbers only: ``-1`` would select every file (empty ones too) and
    ``0.5`` would read as "off" without saying so.
    """
    match = _SIZE_RE.match(text)
    if not match:
        raise common.SnapshotError(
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
        raise common.SnapshotError(f"payload mode needs a seafile:// remote: {exc}") from None
    return parsed.library_name, parsed.repo_path.rstrip("/") + "/payload", parsed.server_url


def repo_of(base: str) -> str:
    """The repository's path, from the payload folder's path that :func:`payload_location` gives."""
    return base[: -len("/payload")] if base.endswith("/payload") else base


class Repository(NamedTuple):
    """The repository a ``seafile://`` remote names, opened: the one place that turns an address into a client, a library and a folder."""

    client: SeafileClient
    rid: str
    path: str          # the repository's folder
    payload: str       # its payload folder, which the large-file functions take
    server_url: "str | None"          # for a thread that needs its own client

    def missing(self) -> "str | None":
        """A file the repository's log names that the server does not hold (``repolog.something_named_is_gone``)."""
        from git_remote_seafile import repolog
        return _api(lambda: repolog.something_named_is_gone(self.client, self.rid, self.path), "checking that the remote repository is whole")


def open_repository(remote: str) -> Repository:
    library, payload, server_url = payload_location(remote)
    client = _api(lambda: _open_client(server_url), "opening the Seafile client")
    rid = _api(lambda: client.get_repo_id(library), f"finding library {library!r}")
    return Repository(client, rid, repo_of(payload), payload, server_url)


def _session(client: SeafileClient, rid: str, base: str) -> "payload2.Session":
    from git_remote_seafile import payload2
    return _api(lambda: payload2.session(client, rid, repo_of(base)), "reading the repository's large-file index")


def _open_client(server_url: str | None) -> SeafileClient:
    try:
        from git_remote_seafile.client import SeafileClient
    except ImportError as exc:  # pragma: no cover - environment problem
        raise common.SnapshotError(f"payload mode needs the git_remote_seafile package: {exc}") from None
    return SeafileClient(server_url=server_url)


def _api(call: "Callable[[], _T]", what: str) -> _T:
    """Run a server call, turning transport and API errors into a snapshot error."""
    try:
        return call()
    except common.SnapshotError:
        raise
    except Exception as exc:  # SeafileAPIError, requests errors, JSON errors
        raise common.SnapshotError(f"{what} failed: {type(exc).__name__}: {exc}", http_status=status_of(exc)) from None


def _sha256_file(path: Path) -> str:
    return hash_and_size(path)[0]


def hash_and_size(
    path: Path, meter: "climb._ByteMeter | None" = None, cancel: "threading.Event | None" = None
) -> "tuple[str, int]":
    """SHA-256 of *path* and how many bytes that is of: what an earlier look at the file says may be of a copy that was still growing.  *meter* counts the bytes as they are read (the search for
    how many files to hash at once reads it); *cancel*, once set, stops the read
    between blocks so a run that has already failed does not finish a 100 GiB file."""
    from . import payload_restore
    digest, size = hashlib.sha256(), 0
    try:
        with open(payload_restore.extended_path(path), "rb") as fh:
            while True:
                if cancel is not None and cancel.is_set():
                    raise common.SnapshotError(f"hashing of {path} was stopped")
                block = fh.read(_PAYLOAD_HASH_BLOCK)
                if not block:
                    break
                digest.update(block)
                size += len(block)
                if meter is not None:
                    meter.add(len(block))
    except OSError as exc:
        # A file another process holds open exclusively (a database, a GIS
        # project on Windows) cannot be read; a backup that skipped it quietly
        # would be worse than one that stops and says which.
        # Said as git's own refusal is (round 11b, B3; round 12, P3-7: the hasher meets a payload-sized file first and said "cannot read \\?\...: [Errno 13]" and nothing to do).
        raise common.SnapshotError(f"{path} could not be read ({exc.strerror or type(exc).__name__}): another program may hold it open, or this account may not read it. Nothing was snapshotted. "
                                   f"Close what holds it and run again, or leave it out on purpose with --exclude '{path}'.") from None
    return digest.hexdigest(), size


class _HashingFile(HashingReader):
    """The client's hashing reader (RESUME.md D1 step 2): a chunked upload restores the running hash per attempt.

    ``rewound`` stays for a retry outside that protocol (a single-request upload retried): the digest then
    describes the first attempt and only a fresh read of the file vouches for the object.
    """


def _sample_ratio(path: Path, size: int) -> float | None:
    """Compressed / raw over three 256 KiB chunks of *path* under a fast deflate.

    ``None`` when it could not be read, 0 when nothing is in it any more.  Incompressible data comes out a little *above* 1 (stored
    blocks cost bytes), up to about 1.06.
    """
    from . import payload_restore
    raw = comp = 0
    try:
        with open(payload_restore.extended_path(path), "rb") as fh:
            for offset in sorted({0, max(0, size // 2 - _AUTO_SAMPLE_CHUNK // 2),
                                  max(0, size - _AUTO_SAMPLE_CHUNK)}):
                fh.seek(offset)
                chunk = fh.read(_AUTO_SAMPLE_CHUNK)
                raw += len(chunk)
                comp += len(zlib.compress(chunk, 1))
    except OSError:
        return None
    return comp / raw if raw > 0 else 0.0


def new_survey() -> dict[str, Any]:
    """An empty record for :func:`find_payload_files`: ``small`` and ``big`` are
    ``[count, bytes]``; ``mid`` is ``(size, sample ratio, path)`` per 4-64 MiB file."""
    return {"small": [0, 0], "big": [0, 0], "mid": []}


_CLOUD_PLACEHOLDER_ATTRS = 0x1000 | 0x400000  # OFFLINE | RECALL_ON_DATA_ACCESS


def _refuse_unreadable(unreadable: "list[str]") -> None:
    if unreadable:          # git may read them a moment later, and would then store a large file in its history, for good (W784)
        raise common.SnapshotError(f"{len(unreadable)} path(s) could not be read while the run looked for large files: {', '.join(unreadable[:10])}. "
                                   "Run it again; if it says so again, make them readable (another program may hold them), or leave them out with --exclude")


def _refuse_placeholders(placeholders: "list[str]") -> None:
    if placeholders:
        shown = ", ".join(placeholders[:5]) + (" ..." if len(placeholders) > 5 else "")
        raise common.SnapshotError(
            f"{len(placeholders)} payload file(s) are cloud placeholders (not stored locally), "
            f"and reading them would download them: {shown}. Make them available offline, "
            "or --exclude them"
        )


def large_by_rule(source: Path, min_size: int, auto: bool, ratio: float) -> "Callable[[str], bool]":
    """The rule of :func:`find_payload_files` for one path as it is on the disk now, for whoever hands git a file after that look (W814)."""
    from . import payload_restore

    def is_large(rel: str) -> bool:
        try:
            st = os.lstat(payload_restore.extended_path(source / rel))
        except OSError:          # gone, or not to be read: whoever stores it finds that out
            return False
        if not stat.S_ISREG(st.st_mode) or st.st_size < (_AUTO_LOWER if auto else min_size):
            return False
        if not auto or st.st_size >= _AUTO_UPPER:
            return True
        measured = _sample_ratio(source / rel, st.st_size)
        return measured is not None and measured >= ratio
    return is_large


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
    from . import payload_restore
    found: dict[str, Candidate] = {}
    placeholders: list[str] = []
    reserved_by_git: list[str] = []
    shifted: list[str] = []
    unreadable: list[str] = []
    floor = _AUTO_LOWER if auto else min_size
    for size, rel in profile._walk_sizes(source, excludes, unreadable=unreadable):
        if payload_manifest.is_reserved_folder(rel):
            continue
        if payload_manifest.looks_like_git(rel):
            reserved_by_git.append(rel)
            continue
        try:
            st = os.lstat(payload_restore.extended_path(source / rel))
        except OSError:
            unreadable += [rel] if prewrite.lstat_says(source / rel) != "gone" else []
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
            if measured is None and prewrite.lstat_says(source / rel) != "gone":
                unreadable.append(rel)
            if measured is None or measured < ratio:
                continue
        if survey is not None and auto and size >= _AUTO_UPPER:
            survey["big"][0] += 1
            survey["big"][1] += size
        mode = payload_mode(st.st_mode)
        if st.st_mtime_ns != payload_mtime(st.st_mtime_ns):
            shifted.append(rel)
        found[rel] = (st.st_size, payload_mtime(st.st_mtime_ns), mode, st.st_ino, st.st_dev,
                      payload_guards.change_time_ns(source / rel, st))
    _refuse_unreadable(unreadable)
    payload_manifest.say_reserved_by_git(reserved_by_git)
    if shifted:
        print(f"Note: {len(shifted)} large file(s) have a time before 1970 or after 2115, for example {shown_name(shifted[0])}: a restore gives them the nearest time that can be recorded.", file=sys.stderr, flush=True)
    _refuse_placeholders(placeholders)
    return found


# -- the server side -----------------------------------------------------------


def _remote_objects(client: SeafileClient, rid: str, base: str, shas: "set[str] | dict[str, int]") -> dict[str, int]:
    """``{sha: size}`` of the objects among *shas* that a live name holds (with the size it holds).

    Given ``{sha: size}``, a copy at that size is preferred over one at another size.  Lists only the fan-out folders the hashes fall in.
    """
    wanted: dict[str, "int | None"] = {sha: (shas[sha] if isinstance(shas, dict) else None) for sha in shas}
    session = _session(client, rid, base)
    return _api(lambda: session.held(wanted), f"listing {repo_of(base)}/payload2")


def _unchanged(source: Path, rel: str, size: int, mtime_ns: int) -> bool:
    from . import payload_restore
    try:
        st = os.lstat(payload_restore.extended_path(source / rel))
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as exc:          # cannot be looked at is not "gone": a file of a set-aside branch was recorded lost that way
        raise common.SnapshotError(f"{rel} cannot be looked at ({exc}); run again") from None
    return st.st_size == size and payload_mtime(st.st_mtime_ns) == mtime_ns


def _commit_object(client: SeafileClient, rid: str, directory: str, temp: str, name: str, size: int) -> bool:
    """Give the verified temporary file its name, and say whether the object is stored.  Used by the file store (``sfblob``), whose objects are named by their hash;
    the snapshot tool's objects are uploaded under names used once and need no rename.

    Stored means the listing, after the rename, shows a **file** with that name at the expected size (RESUME.md D1 step 5: no reply names anything).
    """
    from . import payload_repair
    temp_path = f"{directory}/{temp}"
    try:
        client.rename_entry(rid, temp_path, name)
        renamed = True
    except SeafileAPIError:          # the listing decides
        renamed = False
    stored = payload_repair._holds_object(client.list_dir(rid, directory, fresh=True), name, size)
    if stored and not renamed:
        client.remove_leftover(rid, temp_path)
    return stored


def _stored(client: SeafileClient, rid: str, directory: str, name: str, size: int) -> bool:
    """Whether a fresh listing shows a **file** with this name at the expected size (RESUME.md D1 step 5: no reply names anything).  The name is used once: nothing
    else could have put it there."""
    from . import payload_repair
    return bool(payload_repair._holds_object(client.list_dir(rid, directory, fresh=True), name, size))


def _progress_line(done: int, total: int, elapsed: float, verb: str = "uploaded") -> str:
    """``progress: 41.2 GiB of 292.0 GiB uploaded (14%), 52 MiB/s, about 1h20m left``.

    *verb* names the work (uploaded, downloaded, hashed, checked), so every long
    phase reports in the same words.
    """
    from . import remote_ops
    rate = done / 1048576 / elapsed if elapsed > 0 else 0.0
    left = f", about {gitrun._fmt_elapsed((total - done) / 1048576 / rate)} left" if rate > 0 else ""
    percent = done * 100 // total if total else 100
    return (f"progress: {remote_ops.human_bytes(done)} of {remote_ops.human_bytes(total)} {verb} ({percent}%), "
            f"{rate:.0f} MiB/s{left}")


def _require_writable(client: SeafileClient, rid: str, base: str) -> None:
    """A repository written by a newer version is only read: nothing is uploaded into it (the push that follows would be refused and the upload left behind)."""
    from git_remote_seafile import repolog
    _api(lambda: repolog.writer_head(client, rid, repo_of(base)), "checking that the repository can be written")


def _upload_all(
    client: SeafileClient, rid: str, server_url: str | None, base: str, source: Path,
    todo: dict[str, dict[str, Any]], skip_changing: bool = False,
) -> list[str]:
    """Upload each object in *todo* (``sha -> manifest entry``), as many at once as the link can use.

    The number is searched for: it starts at 3 and climbs while the aggregate
    rate grows (:func:`run_climbing`).

    Returns the paths left out because they changed (always empty unless
    *skip_changing*, which turns "a file changed" from an error into a list the
    caller drops from the snapshot; a failed upload is still an error).

    Largest first.  Measured on the real server (2026-11-05, 32 MiB files): 1
    writer 27 MiB/s, 2 about 40, 4 about 45, 8 about 62, 12 about 65 -- a shelf at
    3-4 and a rise after it, which is why the search has patience.  Directories are created up front in this thread; each worker
    thread then uses a client of its own (a ``requests`` session is not meant to
    be shared).  The first *server* failure stops the queue and is raised once the
    running uploads have finished; what landed is listed first, so that the next run uses it (:func:`_keep_what_arrived`).  A file
    that changed (or vanished) after it was hashed is that file's problem, not the
    server's: the rest of the queue still goes up, so one live file, such as a
    database something keeps writing, does not throw away hours of upload, and the
    run then fails naming every such file.

    Each object goes up under a name used once through a hashing reader and is
    kept only if the bytes sent are the bytes the name promises.
    A file edited after it was hashed (or rewritten in place without touching its
    mtime, which a memory-mapped writer on Windows can do) therefore never ends up
    under another content's name -- the failure that otherwise survives every
    later run, because "present at the right size" is all a listing can prove.
    """
    if todo:
        _require_writable(client, rid, base)
    from git_remote_seafile import payload2
    from . import payload_restore
    from . import remote_ops
    repo = repo_of(base)
    run = _session(client, rid, base)
    if gone := _api(lambda: run.deleted_folder(set(todo)), "looking for the folders of the large files"):
        raise common.SnapshotError(f"{gone}, then run the same command again; nothing was uploaded")
    for prefix in sorted({sha[:2] for sha in todo}):
        _api(functools.partial(client.mkdir_p, rid, f"{repo}/payload2/{prefix}"),
             f"creating {repo}/payload2/{prefix}")
    order = sorted(todo, key=lambda sha: (-todo[sha]["size"], todo[sha]["path"]))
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
    meter = climb._ByteMeter()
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
                    f"uploading [{counter[0]}/{len(order)}] {rel} ({remote_ops.human_bytes(size)})",
                    flush=True,
                )
        directory = payload2.object_folder(repo, sha)
        name = payload2.object_name(sha, run.start)       # used once: an object is never uploaded over another, so a late delete cannot take a newer copy
        try:
            worker = getattr(local, "client", None)
            if worker is None:
                worker = local.client = _open_client(server_url)
            try:
                fh = open(payload_restore.extended_path(source / rel), "rb")
            except OSError as exc:
                changed.append(f"{rel}: cannot be read any more ({exc}); run again")
                changed_paths.append(rel)
                return None
            with fh:
                for restart in range(UPLOAD_RESTARTS + 1):
                    fh.seek(0)
                    reader = _HashingFile(fh, size, meter)
                    try:
                        worker.upload_file(rid, directory, name, reader, replace=False)
                        break
                    except UploadSourceChangedError:
                        # The bytes sent were not the same on every attempt of a chunk: the file changed while it
                        # was being uploaded (RESUME.md D1 step 1-2).  Not a server failure: the queue goes on.
                        worker.remove_leftover(rid, f"{directory}/{name}")          # the own, never-named upload
                        changed.append(f"{rel}: changed while it was being uploaded; run again")
                        changed_paths.append(rel)
                        return None
                    except UploadCorruptedError:
                        # The server stored a chunk one byte too long: not repairable in place, so the object is
                        # uploaded again under a new temporary name (RESUME.md D1; measured on CE 13.0).
                        worker.remove_leftover(rid, f"{directory}/{name}")
                        if restart == UPLOAD_RESTARTS:
                            raise
                        name = payload2.object_name(sha, run.start)          # a new name, used once
            # A retried chunk means the digest describes the first attempt, not the
            # bytes the server kept: only a fresh read of the whole file, equal to the
            # name and with an unchanged stat, vouches for the object then.
            if reader.rewound:
                clean = (_sha256_file(source / rel) == sha
                         and _unchanged(source, rel, size, item["mtime_ns"]))
            else:
                clean = reader.complete and reader.hexdigest() == sha
            if not clean:
                worker.remove_leftover(rid, f"{directory}/{name}")
                changed.append(f"{rel}: changed while it was being uploaded; run again")
                changed_paths.append(rel)
                return None
            if not _stored(worker, rid, directory, name, size):
                worker.remove_leftover(rid, f"{directory}/{name}")
                failed.append(f"{rel}: the server does not list the object under its name at its size; the next run uploads it again")
            else:
                with lock:
                    run.note_uploaded(sha, name)
                    uploaded[0] += size
                    now = time.monotonic()
                    if now - last_pulse[0] >= _PULSE_SECONDS:
                        last_pulse[0] = now
                        print(_progress_line(uploaded[0], total_bytes, now - started), flush=True)
        except OSError as exc:
            failed.append(f"{rel}: {exc}")
        except Exception as exc:  # SeafileAPIError, requests errors: reported once, below
            text = f"{rel}: {type(exc).__name__}: {exc}"
            if climb.throttle_status(exc):
                try:     # the half-sent upload; best effort, the floor sweep removes it anyway
                    cleaner = getattr(local, "client", None)
                    if cleaner is not None:
                        cleaner.remove_leftover(rid, f"{directory}/{name}")
                except Exception:
                    pass
                return ("throttled", text)
            failed.append(text)
        return None

    print(f"payload: uploading {len(order)} object(s) with up to {climb._UPLOAD_MAX_JOBS} parallel "
          f"uploads, found by measuring (starting at {climb._UPLOAD_START_JOBS})", flush=True)
    climb.run_climbing(order, one, ceiling=climb._UPLOAD_MAX_JOBS, meter=meter,
                 exhausted=lambda _sha, msg: failed.append(msg))
    if failed:
        more = (f"; {len(changed)} file(s) also changed while the run was in progress"
                if changed else "")
        raise common.SnapshotError(
            f"{len(failed)} payload upload(s) failed; first: {failed[0]}{more}. {_keep_what_arrived(run)}"
        )
    if changed and not skip_changing:
        raise common.SnapshotError(
            f"{len(changed)} payload file(s) changed while the run was in progress; every "
            f"other file was uploaded. First: {changed[0]}. Stop "
            "whatever writes them, leave them out with --exclude, or pass "
            f"--payload-skip-changing to snapshot the rest without them. {_keep_what_arrived(run)}"
        )
    return sorted(set(changed_paths))


def _keep_what_arrived(run: Any) -> str:
    """List the uploads of a run that fails, in an entry of its own, and say what the next run makes of them.

    An upload that no entry lists is never used again: a first backup that never went through in one run uploaded everything each time, and left a whole copy behind (W764)."""
    if not run.fresh:
        return "Run it again"
    run.indexes = ()          # one that was written before does not name them all
    try:
        if run.list_replacements(all_uploads=True):
            return f"The {len(run.fresh)} large file(s) that this run did store are listed in the repository, and the next run does not upload them again"
    except OutcomeUnknown as exc:
        return f"Whether what this run did store is listed in the repository is not known ({exc}); the next run uploads what is not"
    except (SeafileAPIError, RuntimeError, ValueError, OSError) as exc:          # RuntimeError: what the log refuses
        return f"What this run did store could not be listed ({type(exc).__name__}: {exc}), so the next run uploads it again, and `gc` deletes the first copies later"
    return ("Nothing was pushed to this repository yet, so the next run uploads everything again, and `gc` deletes the first copies later. When a first run is too large to get through at once, "
            "push any small commit to a branch of its own there first: from then on a run that fails keeps what it stored")


def manifest_of(git_dir: Path, source: Path, commit: str) -> "dict[str, Any] | None":
    """The large files *commit* names, in the shape a run's own manifest has; ``None`` when it names none."""
    held = payload_manifest.load_manifest(git_dir, source, commit)
    return None if held is None else {"files": held["files"]}


def verify_payload_before_push(
    git_dir: Path,
    source: Path,
    remote: str,
    remote_tip: str | None,
    tip: str,
    manifest: dict[str, Any] | None,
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
    listed = gitrun.git(git_dir, source, ["rev-list", span], cwd=source, check=False)
    if listed.returncode != 0:
        # An error is not "no commits": this is the guard that stops a push from
        # naming an object the server lost, and it must not fail open.
        detail = (listed.stderr or "").strip() or f"exit {listed.returncode}"
        raise common.SnapshotError(
            f"could not list the commits about to be pushed ({detail}); refusing to push "
            "without checking their payload objects on the server"
        )
    commits = [c for c in listed.stdout.split() if c]
    if not commits:
        return {}
    owners: dict[str, str] = {}
    sizes = payload_manifest.sizes_named(payload_manifest.manifest_items(git_dir, source, payload_manifest.manifests_in(git_dir, source, commits, cwd=source), cwd=source, refusal="refusing to push it"), owners)
    if not sizes:
        return {}
    needed = {sha: max(found) for sha, found in sizes.items()}
    client, rid, _, base, server_url = open_repository(remote)
    held = _remote_objects(client, rid, base, needed)
    needed.update({sha: held[sha] for sha, found in sizes.items() if held.get(sha) in found})          # any of the sizes: the bytes decide, and they are named by their hash
    named = {sha: (size, owners[sha]) for sha, size in needed.items()}
    missing = {sha for sha, size in needed.items() if held.get(sha) != size}
    current_hashes = {item["sha256"] for item in (manifest or {}).get("files") or []}
    if not missing:
        _hand_over_index(client, rid, base)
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
        _upload_all(client, rid, server_url, base, source, redo)
        after = _remote_objects(client, rid, base, {sha: item["size"] for sha, item in redo.items()})
        missing -= {sha for sha, item in redo.items() if after.get(sha) == item["size"]}
    # A copy a cleanup took out of use is still on the server for a month: bring it back (downloaded, checked, uploaded under a new name)
    # before anything is called lost.
    if missing - set(redo):
        back = _recover_at_any_size(client, rid, server_url, base, {sha: sizes[sha] for sha in missing if sha not in redo})
        missing -= set(back)
        named.update({sha: (size, owners[sha]) for sha, size in back.items()})
    # An earlier snapshot, not pushed yet, whose large file is on no server and no disk any more: the push goes on (a tip must be complete,
    # an old gap must not stop every later backup), the entry records the hash as lost, and the run ends in an error naming it (3.4).
    older = {sha for sha in missing if sha not in current_hashes}
    missing -= older
    if missing:
        sample = ", ".join(sorted(owners[sha] for sha in missing)[:5])
        raise common.SnapshotError(
            f"{len(missing)} payload object(s) named by snapshots about to be pushed are "
            f"missing from the server and the source no longer has them (e.g. {sample}); a "
            "restore of those snapshots would fail. Not pushing"
        )
    if older:
        _session(client, rid, base).newly_lost |= older
    _hand_over_index(client, rid, base)
    return named


def list_repaired_copies(*, strict: bool = False, address: str = "") -> None:
    """A run that uploaded a whole copy of a large file whose listed name was damaged or gone, and has no push to list it, lists it in an
    entry of its own; otherwise a restore would still try only the damaged name and every later run would upload another copy (W13).

    *strict* is for a run whose snapshot the remote already has: every upload of it is listed, not only a replacement, and it lets a failure stop the run (the run has nothing else to report); without it (after a push, possibly in a ``finally``) the
    failure is a warning, which ``--exit-warnings`` turns into an exit code."""
    from git_remote_seafile import payload2
    for run in list(payload2._SESSIONS.values()):
        try:
            if run.list_replacements(all_uploads=strict):
                print("the large files this run had to upload again are listed in the repository", flush=True)
        except Exception as exc:
            if strict:
                raise common.SnapshotError(f"a repaired copy of a large file could not be listed ({type(exc).__name__}: {exc}); run again") from None
            print(f"Warning: a repaired copy of a large file could not be listed ({type(exc).__name__}: {with_url(str(exc), address)}); "
                  "take a new snapshot, or run payload verify", file=sys.stderr, flush=True)


#: The one index this run hands to its push, as the value of the ``-o`` option (empty: nothing to hand over).
_HANDED_OVER: "list[str]" = []


def push_options() -> "list[str]":
    """``["-o", "seafile-payload-index=<index>:<sha256>"]`` for the ``git push`` of this run, or ``[]`` (an option belongs to one push; nothing else carries it)."""
    return ["-o", _HANDED_OVER[0]] if _HANDED_OVER else []


def end_of_push(address: str = "") -> None:
    """The push is over, landed or not: the handed-over index is spent and the next run reads the repository afresh."""
    from git_remote_seafile import payload2
    list_repaired_copies(address=address)
    _HANDED_OVER.clear()
    payload2.reset()


def _unlisted_paths(client: SeafileClient, rid: str, base: str, sha: str) -> "list[str]":
    """Uploads of this object that no index lists: what a push that failed, or a run that was killed, left behind.  Trusted, like any copy, only once its bytes hash right."""
    from git_remote_seafile import payload2
    repo = repo_of(base)
    entries = _api(lambda: client.list_dir(rid, f"{repo}/payload2/{sha[:2]}", fresh=True), "looking for an unlisted copy")
    names = sorted(str(e.get("name")) for e in entries if e.get("type") != "dir")
    return [payload2.object_path(repo, n) for n in names if (payload2.parse_name(n) or ("", 0))[0] == sha]


def _list_where_it_is(client: SeafileClient, rid: str, base: str, sha: str, size: int, scratch: Path) -> bool:
    """Put an upload nothing lists into this run's index under the name it has, once its bytes hash right: no second copy, no second quota.  Not one that started below the
    log's floor, which the sweep may be deleting."""
    from git_remote_seafile import payload2, repolog
    from . import payload_restore
    repo = repo_of(base)
    head = _api(lambda: repolog.writer_head(client, rid, repo), "reading the repository's log")
    floor = 0 if head is None else head.state.floor
    # never a name an index lists or a cleanup retired: a retired one is on its way to being deleted
    taken: set[str] = set(_session(client, rid, base).names_for(sha))
    if head is not None:
        from git_remote_seafile import lists2
        for item in head.state.retired:          # one that cannot be read: it cannot be told what is retired, so nothing is listed where it is
            try:
                taken.update(line.rsplit("/", 1)[-1] for line in lists2.read_list(client, rid, repo, item.name, item.sha256) if line.startswith(f"{payload2.FOLDER}/"))          # a retired `payload/objects/ab/<sha>` is another file than `payload2/ab/<sha>` (P2-1)
            except (SeafileAPIError, ValueError):
                return False
    for path in _unlisted_paths(client, rid, base, sha):
        name = path.rsplit("/", 1)[-1]
        if name in taken or (payload2.parse_name(name) or ("", -1))[1] < floor:
            continue
        dest = scratch / f"{sha}.check"
        why = payload_restore._download_verified(client, rid, [path], dest, {"size": size, "sha256": sha}, scratch)
        if why is None:
            _session(client, rid, base).note_uploaded(sha, name)
            print(f"payload object {sha[:12]} is on the server already from a run that did not finish; it is listed where it is", flush=True)
            return True
    return False


def _recover_at_any_size(client: SeafileClient, rid: str, server_url: "str | None", base: str, sizes: "dict[str, set[int]]") -> "dict[str, int]":
    """:func:`_recover_retired` with each size the manifests give a hash, the largest first; the size of each that is stored again."""
    back: dict[str, int] = {}
    for nth in range(max(map(len, sizes.values()))):
        wanted = {sha: sorted(found, reverse=True)[nth] for sha, found in sizes.items() if sha not in back and len(found) > nth}
        back.update({sha: wanted[sha] for sha in _recover_retired(client, rid, server_url, base, wanted)})
    return back


def _recover_retired(client: SeafileClient, rid: str, server_url: "str | None", base: str, wanted: dict[str, int]) -> set[str]:
    """Large files only a retired copy still holds: download each (checked against its hash and size) and upload it as a new object.

    Returns the hashes that are stored again.  Nothing here deletes anything; a copy that does not check out is left where it is."""

    from . import payload_restore
    from ..git_util import new_scratch, remove_tree
    from ..scratch import scratch_needed, scratch_shortfall
    todo: dict[str, dict[str, Any]] = {}
    short = scratch_shortfall(scratch_needed(sum(wanted.values()), max(wanted.values(), default=0)))          # every one is on this disk before the first is uploaded
    if short:
        raise common.SnapshotError(f"large files of retired copies cannot be brought back yet: {short}")
    scratch = new_scratch("grs-recover-")
    try:
        listed_in_place: set[str] = set()
        for sha, size in wanted.items():
            if _list_where_it_is(client, rid, base, sha, size, scratch):
                listed_in_place.add(sha)
                continue
            paths = [p for p in payload_restore.candidate_paths(client, rid, base, sha)] + _unlisted_paths(client, rid, base, sha)
            dest = scratch / sha
            why = payload_restore._download_verified(client, rid, paths, dest, {"size": size, "sha256": sha}, scratch) if paths else "no copy is named"
            why = payload_restore.unless_unread(client, rid, base, why)
            if isinstance(why, payload_restore.NotFetched):          # "lost" would be for good, and the copy a cleanup holds is deleted a month later
                raise common.SnapshotError(f"a copy of a large file a snapshot needs could not be fetched ({why}); nothing was pushed or recorded as lost: run again")
            if why is None:
                todo[sha] = {"path": sha, "size": size, "mtime_ns": payload_mtime(os.lstat(payload_restore.extended_path(dest)).st_mtime_ns), "sha256": sha}
        if not todo:
            return listed_in_place
        print(f"bringing back {len(todo)} payload object(s) that a cleanup took out of use but that are still on the server", flush=True)
        _upload_all(client, rid, server_url, base, scratch, todo)
        after = _remote_objects(client, rid, base, {sha: item["size"] for sha, item in todo.items()})
        return listed_in_place | {sha for sha, item in todo.items() if after.get(sha) == item["size"]}
    finally:
        remove_tree(scratch)


def _hand_over_index(client: SeafileClient, rid: str, base: str) -> None:
    """Write the index of this run's uploads and give it to the push, which the helper checks the one rule against (3.4)."""
    from git_remote_seafile import payload2
    run = _session(client, rid, base)
    listed = _api(run.make_indexes, "writing the large-file index")
    _HANDED_OVER.clear()
    if listed:
        _HANDED_OVER.append(f"{payload2.PUSH_OPTION}={','.join(f'{item.name}:{item.sha256}' for item in listed)}")          # the first index file carries the lost list too


class RecordedLost(common.SnapshotError):
    """Every file the after-push check misses is one the repository's log already records as lost: asking again changes nothing."""


def verify_payload_after_push(
    source: Path,
    remote: str,
    manifest: dict[str, Any] | None,
    pushed: dict[str, tuple[int, str]],
) -> None:
    """Look once more, after the push, for every object the pushed snapshots name.

    The check before the push cannot see a ``--payload-delete`` on another
    machine that removes an object between that listing and the ref landing: the
    retention run takes no remote lock, and a lock would not help, because the
    push verifies before it takes the lock.  The window is a few minutes at
    most, so one more listing here finds what it took.  It is reported, because
    a snapshot just pushed cannot be restored without it; the next run uploads
    what the source still holds as it was.  ``pushed`` covers the
    older snapshots the same push carried, which ``manifest`` does not name.
    """
    current = {item["sha256"]: item for item in (manifest or {}).get("files") or []}
    needed = {**pushed, **{sha: (item["size"], item["path"]) for sha, item in current.items()}}
    if not needed:
        return
    client, rid, _, base, server_url = open_repository(remote)
    held = _remote_objects(client, rid, base, {sha: size for sha, (size, _) in needed.items()})
    missing = {sha for sha, (size, _) in needed.items() if held.get(sha) != size}
    if missing:
        sample = ", ".join(sorted(needed[sha][1] for sha in missing)[:5])
        older = sum(1 for sha in missing if sha not in current)
        which = (f"; {older} of them belong only to an earlier snapshot in this push"
                 if older else "")
        kind = RecordedLost if missing <= set(_session(client, rid, base).lost) else common.SnapshotError
        raise kind(
            f"the snapshot was pushed, but {len(missing)} payload object(s) it names are missing "
            f"from the server (e.g. {sample}){which}; a restore of the snapshots that name them would fail. "
            "Run the snapshot again: it uploads every one that the source still has as it was"
        )
