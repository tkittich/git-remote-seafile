"""``status``: what a snapshot would capture now, and what was pushed; it changes nothing."""

from __future__ import annotations

import sys

import argparse
import os
import socket
import stat
from pathlib import Path
from typing import Any

from . import gitrun
from . import lock
from . import branches
from . import stage
from . import embedded
from . import mtimes
from . import payload_manifest
from . import payload_upload
from . import payload_restore
from . import payload_cli
from . import remote_ops


# -- status: is my backup current? (read-only) ---------------------------------
#
# Answers "is my backup current?" without staging anything (ROADMAP §1.0).  The
# last snapshot's time and size come from the vault; what changed in the source
# since it is a size-and-mtime comparison against the two records the snapshot
# itself wrote into the tip -- the payload manifest for the large files, and
# ``.seafile-payload/mtimes.json`` for the git-stored ones -- so the baseline
# travels with the snapshot and is not one machine's cache.  The comparison is
# explicitly a heuristic: it is what a stat can see, and the snapshot run
# re-hashes precisely because a change that keeps size and mtime can hide.


def _status_examples(paths: list[str], limit: int = 10) -> list[str]:
    """Up to *limit* paths, then one line saying how many more."""
    shown = [p for p in paths[:limit]]
    more = len(paths) - len(shown)
    if more > 0:
        shown.append(f"... and {more} more")
    return shown


def _status_junction_filter(source: Path) -> Any:
    """The run's own junction predicate on Windows (git follows a junction, a run leaves it out)."""
    return embedded._junction_filter(source) if os.name == "nt" else None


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
    embedded.hide_junctions(git_dir, embedded.look_over(source, lambda path: stage.is_left_out(path, excludes), lambda _exc: None).junctions if os.name == "nt" else [])
    # (what that walk could not list, git names in the next line)
    listed = stage.stageable_paths(git_dir, source, nested_out=nested, warnings_out=unreadable_dirs)
    # The three filters a run applies before staging (70_stage): a status that
    # skipped them would call "new" what no run will ever capture.
    behind = _status_junction_filter(source)
    paths = [
        path for path in listed
        if not stage.is_left_out(path, excludes)
        and path != payload_upload.PAYLOAD_RESERVED_DIR
        and not path.startswith(payload_upload.PAYLOAD_RESERVED_DIR + "/")
        and not payload_manifest.is_clock_probe_debris(path)
        and not (behind is not None and behind(path))
    ]
    nested = [d for d in nested if not (behind is not None and behind(d, True))]
    # The capture's own walk (71_embedded), not a second copy of it: the copy listed a
    # submodule's ``.git`` pointer file as new, missed unreadable folders and dropped
    # folder symlinks the capture records (review 06cc623, gemini E3).
    for repo in nested:
        root = source / repo
        files = (embedded._files_of_repository(root, repo, unreadable_dirs)
                 if embedded._folder_is_there(root, repo, unreadable_dirs) else [])
        paths.extend(p for p in files if not stage.is_left_out(p, excludes))
    return sorted(set(paths)), nested, unreadable_dirs


def _status_tip_facts(git_dir: Path, work_tree: Path, tip: str) -> tuple[str, str, int, int]:
    """``(ISO time, subject, git-stored file count, git-stored bytes)`` of *tip*."""
    meta = gitrun.git(
        git_dir, work_tree, ["show", "-s", "--format=%cI%x00%s", tip], cwd=work_tree
    ).stdout
    when, _sep, subject = meta.partition("\x00")
    stored = gitrun.git(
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
    last = remote_ops.recorded_pushed_tip(git_dir, source, branch, remote)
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
    counted = gitrun.git(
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


def _status_kept(git_dir: Path, source: Path, branch: str, remote: "str | None") -> "list[str] | None":
    """The set-aside branches that were not sent: said, for the pushed line speaks of the vault's own branch only, and their snapshots can be nowhere else (W602)."""
    if not remote:
        return None
    names = [name for name, _tip in remote_ops.kept_not_sent(git_dir, source, remote, branch)]
    if names:
        print(f"Warning: {len(names)} branch(es) that this vault set aside are not recorded as sent to the remote, so their snapshots may be only here: {', '.join(names[:5])}"
              f"{' and others' if len(names) > 5 else ''}. The next run that pushes sends them", file=sys.stderr, flush=True)
    return names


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
        "kept_unpushed": None,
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
    from . import runreport
    payload_value, payload_from_default = payload_cli.resolve_payload_value(
        args.payload_min_size, vault, remote=remote, no_push=False,
        no_payload=args.no_payload,
    )
    if payload_value is None:
        payload_mode = "off"
    elif payload_value == "auto":
        payload_mode = f"auto (ratio {payload_cli.resolve_payload_ratio(args.payload_auto_ratio, vault):.2f})"
    elif payload_upload.parse_size(payload_value) == 0:
        payload_mode = "off"      # --no-payload, a size of 0, or a remembered 0 (gemini-S3-4); junk raises
    else:
        payload_mode = f"files of {payload_value} or more"
    if payload_from_default and payload_mode != "off":
        payload_mode += " -- the default for a run that pushes to a seafile:// remote"
    mtimes_on = mtimes.resolve_record_mtimes(args, vault, remote=remote, no_push=False)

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
        runreport.RUN_FACTS.update(status=_status_unknown(None, snapshots=0))
        return 0
    holder = lock.VaultLock(git_dir).holder()
    if holder is None:
        print("lock          : free")
    else:
        host, pid, _start = holder
        alive = " (alive)" if host == socket.gethostname() and lock.pid_is_alive(pid) else ""
        print(f"lock          : held by {host}, pid {pid}{alive}" if pid else f"lock          : held ({host})")

    if getattr(args, "typed_excludes", []):          # before the early answers below: they walk nothing, and a typo would pass in silence
        _status_inventory(git_dir, source, exclude)
        stage.warn_unmatched([(spelled, pattern, False) for spelled, pattern, _new in args.typed_excludes])          # status remembers nothing, so it only notes: a standing `status --exclude ... --exit-warnings` is not a failed job (round 8, R5-5b)
    try:
        tip, broken = branches.current_tip(git_dir, source, branch), False
    except branches.BrokenBranch:
        tip, broken = None, True
    if broken:          # a branch file that exists and names nothing git can read is damage, not "no snapshots yet" (round 8, W167 row 7)
        print(f"last snapshot : unknown -- branch {branch} exists but names no commit this repository holds (damaged); the next run stops and says what to do")
        print("Warning: the branch of this vault is damaged, so it cannot be said what was last snapshotted", file=sys.stderr)
        runreport.RUN_FACTS.update(status=_status_unknown(None, snapshots=0))
        return 3 if getattr(args, "exit_warnings", False) else 0
    if tip is None:
        print(f"last snapshot : none -- branch {branch} has no commits yet")
        runreport.RUN_FACTS.update(status=_status_unknown(None, snapshots=0))
        return 0

    when, subject, stored_count, stored_bytes = _status_tip_facts(git_dir, source, tip)
    print(f"last snapshot : {when}  \"{subject}\"")
    print(f"  git-stored  : {stored_count:,} file(s), {remote_ops.human_bytes(stored_bytes)}")

    pushed, unpushed = _status_pushed(git_dir, source, branch, tip, remote)
    kept = _status_kept(git_dir, source, branch, remote)
    manifest = payload_manifest.load_manifest(git_dir, source, tip)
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
            f"  payload     : {len(payload_by_path):,} file(s), {remote_ops.human_bytes(payload_bytes)}"
        )
    recorded = mtimes._recorded_mtimes(git_dir, source, tip)
    recorded_sizes = mtimes._recorded_sizes(git_dir, source, tip)
    has_record = bool(recorded) or mtimes.has_usable_mtimes(git_dir, source, tip)

    if manifest is None and not has_record:
        print(
            "  the last snapshot carries no change records (a snapshot taken by an "
            "older tool, or with --no-record-mtimes and no payload), so what changed "
            "since it cannot be compared; the next snapshot re-establishes them"
        )
        runreport.RUN_FACTS.update(status=_status_unknown(tip, kept_unpushed=kept))
        return 0

    inventory, _nested, unreadable_dirs = _status_inventory(git_dir, source, exclude)
    inventory_set = set(inventory)
    changed: list[str] = []
    new: list[str] = []
    unreadable: list[str] = []
    uncompared = 0
    for path in inventory:
        try:
            st = os.lstat(payload_restore.extended_path(source / path))
        except OSError:
            unreadable.append(path)
            continue
        entry = payload_by_path.get(path)
        if entry is not None:
            if (
                st.st_size != int(-1 if entry.get("size") is None else entry["size"])
                or payload_upload.payload_mtime(st.st_mtime_ns) != int(-1 if entry.get("mtime_ns") is None else entry["mtime_ns"])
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
    if unreadable:
        print(f"Warning: {len(unreadable)} file(s) could not be read, so it cannot be told whether they changed")
    if unreadable_dirs:
        count = len(unreadable_dirs)
        print(
            f"Warning: {count} director{'y' if count == 1 else 'ies'} could not be read, "
            "so what is under it is in none of the counts above; a snapshot run "
            "stops until it can be read or is left out with --exclude"
        )
    print(
        "quota        : not reported -- status reads only local state; "
        "the library's page on the server names it"
    )
    runreport.RUN_FACTS.update(status={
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
        "kept_unpushed": kept,
    })
    return 0
