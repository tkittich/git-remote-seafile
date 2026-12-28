"""Modification times: recorded in a snapshot, and set again on what a restore wrote."""

from __future__ import annotations

import sys

import argparse
import hashlib
import json
import os
import stat
from pathlib import Path
from typing import Any

from . import gitrun
from . import vault_store
from .. import report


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
    from . import payload_upload
    return f"{payload_upload.PAYLOAD_RESERVED_DIR}/{_MTIMES_NAME}"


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
    return problems


def parent_has_mtimes(git_dir: Path, work_tree: Path, parent: str | None) -> bool:
    """Whether snapshot ``parent`` carries a times record."""
    if not parent:
        return False
    return gitrun.holds(git_dir, parent, mtimes_path())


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
    from . import payload_cli
    if args.no_record_mtimes:
        return False
    if args.record_mtimes:
        return True
    if (vault / ".git").exists():
        remembered = vault_store._config(vault, "snapshot.mtimes")
        if remembered in ("0", "1"):
            return remembered == "1"
    return parent_has_record or payload_cli.payload_by_default_possible(remote, no_push)


def remember_record_mtimes(vault: Path, args: argparse.Namespace, *, dry_run: bool) -> None:
    """Remember an explicit choice after a complete real run (never a default)."""
    if dry_run or not (args.record_mtimes or args.no_record_mtimes):
        return
    from . import run_settings
    run_settings.write_vault_setting(vault, "snapshot.mtimes", "0" if args.no_record_mtimes else "1")


def _blobs_of_tree(git_dir: Path, work_tree: Path, rev: str) -> dict[str, str]:
    """``{path: blob id}`` for every file in snapshot ``rev``."""
    listing = gitrun.git(git_dir, work_tree, ["ls-tree", "-r", "-z", rev], cwd=work_tree).stdout
    found: dict[str, str] = {}
    for entry in listing.split("\0"):
        meta, _sep, path = entry.partition("\t")
        parts = meta.split()
        if path and len(parts) == 3 and parts[1] == "blob":
            found[path] = parts[2]
    return found


def _record(git_dir: Path, rev: str | None) -> dict[str, Any]:
    """The record of times in snapshot ``rev``; empty when it has none, or one that cannot be used (of another format too: its numbers may mean something else)."""
    raw = gitrun.read_file(git_dir, rev, mtimes_path()) if rev else None
    if raw is None:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) and data.get("format") == _MTIMES_FORMAT else {}


def _numbers(record: dict[str, Any], key: str) -> dict[str, int]:
    """The ``{path: whole number}`` under *key* that make sense."""
    found = record.get(key)
    if not isinstance(found, dict):
        return {}
    return {path: value for path, value in found.items() if isinstance(value, int) and not isinstance(value, bool) and value >= 0}


def _recorded_mtimes(git_dir: Path, work_tree: Path, rev: str | None) -> dict[str, int]:
    """The times recorded in snapshot ``rev``; empty when it has none or they are unusable."""
    from . import payload_upload
    return {path: value for path, value in _numbers(_record(git_dir, rev), "files").items() if value < payload_upload._MAX_MTIME_NS}


def has_usable_mtimes(git_dir: Path, work_tree: Path, rev: str | None) -> bool:
    """Whether snapshot ``rev`` carries a times record this tool reads, even one with no files in it.

    ``_recorded_mtimes`` answers ``{}`` both for "no record" and for a record of an empty tree; a tree that
    holds only payload files has the second, and ``status`` then called every new file uncomparable
    (review c305b0a, gemini-S3-3).
    """
    return isinstance(_record(git_dir, rev).get("files"), dict)


def _recorded_sizes(git_dir: Path, work_tree: Path, rev: str | None) -> dict[str, int]:
    """The sizes recorded in snapshot ``rev`` beside the times; empty for a snapshot that has none.

    An additive key of the same document (``"sizes"``), so a tool that does not
    know it reads ``"files"`` as before.  Only regular files carry one: a
    symlink's own size is its target's length and says nothing about content.
    """
    return _numbers(_record(git_dir, rev), "sizes")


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
    from . import payload_upload
    listing = gitrun.git(git_dir, work_tree, ["ls-files", "-s", "-z"], cwd=work_tree).stdout
    current: dict[str, str] = {}
    for entry in listing.split("\0"):
        meta, _sep, path = entry.partition("\t")
        parts = meta.split()
        if path and len(parts) == 3 and parts[0] != "160000":
            current[path] = parts[1]
    wanted = {
        path: blob for path, blob in current.items()
        if path != payload_upload.PAYLOAD_RESERVED_DIR and not path.startswith(payload_upload.PAYLOAD_RESERVED_DIR + "/")
    }
    if parent and wanted == {
        path: blob for path, blob in _blobs_of_tree(git_dir, work_tree, parent).items()
        if path != payload_upload.PAYLOAD_RESERVED_DIR and not path.startswith(payload_upload.PAYLOAD_RESERVED_DIR + "/")
    }:
        previous = gitrun.git(
            git_dir, work_tree, ["rev-parse", "--verify", "-q", f"{parent}:{mtimes_path()}"],
            cwd=work_tree, check=False,
        )
        if previous.returncode == 0 and previous.stdout.strip():
            gitrun.git(
                git_dir, work_tree,
                ["update-index", "--add", "--cacheinfo",
                 f"100644,{previous.stdout.strip()},{mtimes_path()}"],
                cwd=work_tree,
            )
            return len(_recorded_mtimes(git_dir, work_tree, parent))

    times: dict[str, int] = {}
    sizes: dict[str, int] = {}
    early = 0
    found, unread = _looks_of_what_was_staged(git_dir, work_tree, wanted)
    for path, info in found.items():
        stamp = info.st_mtime_ns
        early += stamp != payload_upload.payload_mtime(stamp)
        if 0 <= stamp < payload_upload._MAX_MTIME_NS:
            times[path] = stamp
            if stat.S_ISREG(info.st_mode):
                sizes[path] = info.st_size
    if unread:
        print(f"Warning: the time of {len(unread)} file(s) could not be read and is not recorded, for example {report.shown(unread[0])}: a restore gives them the time it wrote them.", file=sys.stderr, flush=True)
    if early:          # a restore gave them the time of the checkout, and nothing said so (W404)
        print(f"Note: {early} file(s) have a time before 1970 or after 2115, which is not recorded: a restore gives them the time it wrote them.", file=sys.stderr, flush=True)
    if not times:
        return 0
    record: dict[str, Any] = {"format": _MTIMES_FORMAT, "files": times}
    if sizes:
        # Beside the times, not instead of them: `status` compares size too, so a
        # rewrite that restores the mtime no longer reads as "unchanged".
        record["sizes"] = sizes
    document = json.dumps(record, sort_keys=True, separators=(",", ":"))
    blob_id = gitrun.git(
        git_dir, work_tree, ["hash-object", "-w", "--no-filters", "--stdin"],
        cwd=work_tree, stdin=document,
    ).stdout.strip()
    gitrun.git(
        git_dir, work_tree,
        ["update-index", "--add", "--cacheinfo", f"100644,{blob_id},{mtimes_path()}"],
        cwd=work_tree,
    )
    return len(times)


def _looks_of_what_was_staged(git_dir: Path, work_tree: Path, wanted: "dict[str, str]") -> "tuple[dict[str, os.stat_result], list[str]]":
    """The ``lstat`` of each staged file that still is what was staged, and the files whose time could not be read."""
    from . import payload_restore
    found: "dict[str, os.stat_result]" = {}
    unread: "list[str]" = []
    for path in wanted:
        try:
            found[path] = os.lstat(payload_restore.extended_path(work_tree / path))
        except (FileNotFoundError, NotADirectoryError):          # deleted since it was read
            continue
        except OSError as exc:
            unread.append(f"{path} ({exc.strerror})")
    moved = _changed_since_staged(git_dir, work_tree, wanted, found)
    if moved:
        print(f"Note: {len(moved)} file(s) changed after they were read, for example {report.shown(moved[0])}. The snapshot holds what was read, without a time for them; the next run takes them "
              "as they are then.", file=sys.stderr, flush=True)
    for path in moved:
        del found[path]
    return found, unread


def _changed_since_staged(git_dir: Path, work_tree: Path, wanted: "dict[str, str]", found: "dict[str, os.stat_result]") -> "list[str]":
    """The files whose look in *found* is not of the bytes that were staged: its time beside the staged bytes made `status` say "unchanged" of a change that no snapshot holds (W603).

    The looks come first and git compares its index with the files after them, so a file git finds as it staged it was so at the look too.  The others are read: git also names a file whose
    attributes changed, or that was staged without a look."""
    from . import payload_restore, restore_names
    fields = gitrun.git(git_dir, work_tree, ["diff-files", "--name-status", "--no-renames", "--ignore-submodules=all", "-z"], cwd=work_tree).stdout.split("\0")
    listed = dict(zip(fields[1::2], fields[::2], strict=False))
    moved = []
    for path in sorted(listed.keys() & found.keys()):
        info, blob = found[path], wanted[path]
        link = stat.S_ISLNK(info.st_mode)
        if listed[path] == "T" or not (link or stat.S_ISREG(info.st_mode)):          # a link in the place of a file, or the other way round, or a folder
            moved.append(path)
            continue
        try:
            if link:
                target = os.readlink(payload_restore.extended_path(work_tree / path)).encode("utf-8", errors="surrogateescape")
                target = restore_names.portable_link_text(target) if os.name == "nt" else target
                digest = hashlib.new("sha1" if len(blob) == 40 else "sha256", b"blob %d\0" % len(target) + target)
            else:
                digest = hashlib.new("sha1" if len(blob) == 40 else "sha256", b"blob %d\0" % info.st_size)
                with open(payload_restore.extended_path(work_tree / path), "rb") as handle:
                    while block := handle.read(1 << 20):
                        digest.update(block)
            after = os.lstat(payload_restore.extended_path(work_tree / path))
        except (OSError, UnicodeError):          # gone or held now, or a link's target that is no text: what was staged cannot be told from what is there
            moved.append(path)
            continue
        if digest.hexdigest() != blob or (after.st_mtime_ns, after.st_size) != (info.st_mtime_ns, info.st_size):
            moved.append(path)
    return moved


def _without_extended_prefix(text: str) -> str:
    """*text* without the ``\\\\?\\`` (or ``\\\\?\\UNC\\``) prefix, so it compares with a plain root."""
    bs = chr(92)
    if text.startswith(bs * 2 + "?" + bs + "UNC" + bs):
        return bs * 2 + text[8:]
    if text.startswith(bs * 2 + "?" + bs):
        return text[4:]
    return text


def _is_another_format(found: object) -> bool:
    """Whether a record of format *found* is not one this version reads; a later one is said, as an upgrade would restore its times."""
    if isinstance(found, int) and found > _MTIMES_FORMAT:
        print(f"Warning: the record of file times is in format {found}, which a newer version wrote: upgrade git-remote-seafile to restore the times", file=sys.stderr, flush=True)
    return found != _MTIMES_FORMAT


def apply_recorded_mtimes(
    into: Path, *, rev: "str | None" = None, skip: "set[str] | None" = None
) -> tuple[int, int]:
    """Set the recorded times on a restored tree; ``(applied, skipped)``.

    Best effort and bounded to *into*: the record came from a remote, so each
    path goes through the same checks as a manifest path, and a time that does
    not fit is skipped rather than written.

    With *rev* the record is read from that revision of the clone (a partial restore never writes the
    reserved folder), and the paths in *skip* -- the ones not restored -- are neither set nor counted.
    """
    from . import payload_manifest, payload_upload, payload_restore
    record = into / payload_upload.PAYLOAD_RESERVED_DIR / _MTIMES_NAME
    raw: "bytes | None" = None
    if rev is not None:
        # An absent record means none was taken; one that is there and cannot be read is an error.
        raw = gitrun.read_file(into, rev, mtimes_path())
        if raw is None:
            return 0, 0
    try:
        data = json.loads(raw if raw is not None else record.read_text(encoding="utf-8"))
        files = data["files"]
        if not isinstance(files, dict):
            raise TypeError("files is not a mapping")
        # A record of another format is not read as this one: its stamps may mean something else
        # (the manifest is held to the same rule; review dfd2269, gemini-4-hydrogen-2-E2).  The
        # times are best effort, so they are counted as skipped, not applied.
        if _is_another_format(data.get("format")):
            return 0, len(files)
    except FileNotFoundError:
        return 0, 0
    except (OSError, ValueError, KeyError, TypeError, RecursionError, AttributeError) as exc:
        print(f"Warning: the record of file times cannot be read ({exc}); no modification time was restored", file=sys.stderr, flush=True)
        return 0, 0
    root, applied, skipped = into.resolve(), 0, 0
    for rel, stamp in files.items():
        if skip and rel in skip:
            continue
        if (
            not isinstance(rel, str) or isinstance(stamp, bool) or not isinstance(stamp, int)
            or not 0 <= stamp < payload_upload._MAX_MTIME_NS or payload_manifest.path_security_problem(rel) is not None
            or (os.name == "nt" and payload_manifest.windows_name_problem(rel) is not None)
            # A record entry is remote data like a manifest entry, so on Windows it gets the same
            # name check: `.git::$INDEX_ALLOCATION/config` passed the security check and moved
            # .git/config's time (REVIEW.sonnet-5.5 D10, reproduced).  Only there: on Linux and macOS
            # a `:` or a trailing dot is a legal name and lost its time for it (gemini-S2-6).
        ):
            skipped += 1
            continue
        plain = into / rel
        target = payload_restore.extended_path(plain)  # past 260 characters on Windows too
        try:
            # Resolved in the extended-length form: a plain ``resolve`` of a folder past 260 characters raised on
            # a Windows without LongPathsEnabled and the time was skipped (review c305b0a gemini-S2-6 b).
            parent = os.path.normcase(_without_extended_prefix(str(payload_restore.extended_path(plain.parent).resolve())))
            if os.path.commonpath([os.path.normcase(str(root)), parent]) != os.path.normcase(str(root)):
                skipped += 1
                continue
            # A committed link (``tool -> .git``) must not carry an entry into the repository's own files or
            # the reserved directory; validate_manifest refuses the same shape (review c305b0a, fable-S2-5).
            if any(parent == guarded or parent.startswith(guarded + os.sep)
                   for guarded in (os.path.normcase(str(root / ".git")),
                                   os.path.normcase(str(root / payload_upload.PAYLOAD_RESERVED_DIR)))):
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
