from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import common
from . import gitrun
from . import vault_store
from . import branches
from . import payload_guards
from . import payload_manifest
from . import payload_upload
from . import payload_gc_run
from . import payload_restore

if TYPE_CHECKING:
    from ..client import SeafileClient


# -- Payload command line (see 75_payload.py) --------------------------------------

# -- command line ----------------------------------------------------------------


PAYLOAD_EPILOG = (
    "\npayload mode (large files): on by default ('auto') when the vault has a\n"
    "seafile:// remote. Files of 64 MiB or more, and 4 MiB or more that do not\n"
    "compress, go to Seafile by hash instead of through git; a tree with no such\n"
    "file is snapshotted exactly as without it. --no-payload turns it off, and a\n"
    "complete real run remembers the setting. restore, payload verify and\n"
    "payload gc act on a remote's payload; see PAYLOAD.md.\n"
)


PAYLOAD_DEFAULT_NOTICE = (
    "payload: on by default (auto: files of 64 MiB or more, or 4 MiB or more that do not "
    "compress, bypass git); --no-payload turns it off and is remembered"
)


def add_payload_groups(parser: Any) -> None:
    """Every payload option, in two help groups: taking a snapshot, and tools."""
    mode_group = parser.add_argument_group(
        "payload mode: large files stored by hash instead of through git",
        "On by default (auto) when there is a seafile:// remote and the run pushes; "
        "--no-payload turns it off. A complete real run remembers the setting in the "
        "vault. See PAYLOAD.md.",
    )
    add_payload_arguments(mode_group)
    add_payload_jobs_argument(mode_group)
    add_payload_report_argument(mode_group)
    tools_group = parser.add_argument_group(
        "payload tools: act on a remote's payload (no snapshot is taken)",
        "Each needs --remote. Reports and verification change nothing; "
        "--payload-delete writes only what it says.",
    )
    payload_gc_run.add_payload_gc_arguments(tools_group)


def add_payload_arguments(parser: Any) -> None:
    parser.add_argument(
        "--payload-min-size",
        metavar="SIZE|auto",
        nargs="?",
        const="auto",
        default=None,
        help="payload mode: files bypass git; they are hashed (SHA-256) and uploaded to "
        "Seafile by hash, and the snapshot records a manifest "
        "instead. With no value, or 'auto': files of 64 MiB or more, plus files of 4 MiB or "
        "more that do not compress. With SIZE (e.g. 64M, 1G): files of at least SIZE. "
        "Needs a seafile:// remote; a restore downloads and verifies them. Default: what "
        "the vault remembered, else auto; 0 (or --no-payload) turns it off",
    )
    parser.add_argument(
        "--no-payload",
        action="store_true",
        help="payload mode: off for this run, and remembered (the same as "
        "--payload-min-size 0, without its argument parsing); a vault whose last "
        "snapshot used payload mode keeps its large files out of git until it is "
        "turned back on, so this stages them into git instead",
    )
    parser.add_argument(
        "--payload-auto-ratio",
        type=parse_ratio_argument,
        default=None,
        metavar="R|measure",
        help="payload mode, auto rule: a file of 4-64 MiB goes to payload when a sample of it "
        "keeps at least R of its size under a fast deflate (default 0.9, i.e. only data that "
        "barely compresses). Lower it (e.g. 0.5) to send moderately compressible data to "
        "payload instead of deflating it through git: that is faster when deflate is slow "
        "next to the link, and gives up git's delta compression between snapshots. "
        "0 < R <= 1; remembered by a complete real run like --payload-min-size. A new vault "
        "with a gigabyte or more of such data measures this machine and its link once and "
        "remembers the result; 'measure' does that again on demand",
    )


def add_payload_jobs_argument(parser: Any) -> None:
    parser.add_argument(
        "--payload-rehash",
        action="store_true",
        help="payload mode: ignore the hash cache for this run and hash every payload file "
        "again (default: use the cache), e.g. for a tree whose timestamps were restored by a "
        "copy tool, or as a periodic audit",
    )
    parser.add_argument(
        "--payload-skip-changing",
        action="store_true",
        help="payload mode: a payload file that changes while it is being read or uploaded (a "
        "database, a mailbox, a VM disk) is left out of this snapshot, named in a warning, "
        "instead of failing the run and snapshotting nothing; its last stored version stays in the "
        "newest earlier snapshot that has it, until --payload-keep ages that snapshot out "
        "(default: such a file is an error)",
    )
    parser.add_argument(
        "--payload-jobs",
        type=int,
        default=None,
        metavar="N",
        help="payload mode: upload exactly N files at once (default: found by measuring -- "
        "starts at 3 and climbs while the aggregate rate grows, up to 16, and backs off if "
        "the server answers 429/502/503; on one server 1 upload ran ~27 MiB/s and 12 at once "
        "~65 MiB/s)",
    )


def add_payload_report_argument(parser: Any) -> None:
    parser.add_argument(
        "--payload-report-days",
        type=float,
        default=None,
        metavar="N",
        help="payload mode: after a run that pushes, print the report-only payload gc "
        "summary (what is stored, in use and reclaimable) when none was printed in the last "
        "N days (default 7; 0 never). It changes nothing on the server; payload gc "
        "--payload-delete is still the only thing that deletes",
    )


def payload_conflicts(args: argparse.Namespace) -> list[str]:
    problems: list[str] = []
    if args.payload_report_days is not None:
        if args.no_payload or (
            args.payload_min_size is not None and not _explicit_size(args.payload_min_size)
        ):
            problems.append("--payload-report-days only applies when payload mode is on")
        if args.dry_run:
            problems.append("--payload-report-days does not apply to --dry-run (nothing is pushed)")
        if not (0 <= args.payload_report_days < float("inf")):
            problems.append("--payload-report-days must be 0 or more (a finite number of days)")
        if args.no_push:
            problems.append("--payload-report-days only applies to a snapshot run that pushes")
    if args.no_payload and args.payload_min_size is not None:
        problems.append("--no-payload and --payload-min-size contradict each other")
    # Only a flag typed on this command line is checked here: a default or a
    # remembered setting must never turn a run that worked into an error.
    if args.payload_min_size is not None and args.no_push:
        problems.append(
            "--payload-min-size cannot be combined with --no-push: payload files exist "
            "only on the server, so a snapshot that is not pushed would reference files "
            "that were never uploaded"
        )
    if args.payload_auto_ratio is not None:
        if isinstance(args.payload_auto_ratio, float) and not 0 < args.payload_auto_ratio <= 1:
            problems.append("--payload-auto-ratio must be above 0 and at most 1")
        if args.no_payload or (
            args.payload_min_size is not None and args.payload_min_size.strip().lower() != "auto"
        ):
            problems.append("--payload-auto-ratio only applies to the auto rule "
                            "(--payload-min-size auto)")
    if args.payload_jobs is not None:
        if args.payload_jobs < 1:
            problems.append("--payload-jobs must be at least 1")
        if args.no_payload or (
            args.payload_min_size is not None and not _explicit_size(args.payload_min_size)
        ):
            problems.append("--payload-jobs only applies when payload mode is on")
    return problems


def _explicit_size(value: str) -> bool:
    """True unless the value is a size of zero, which means "off"."""
    text = value.strip().lower()
    if text == "auto":
        return True
    try:
        return payload_upload.parse_size(value) > 0
    except common.SnapshotError:
        return True  # a malformed size is reported by plan_payload with its own message


def payload_by_default_possible(remote: str | None, no_push: bool) -> bool:
    """Whether payload mode may come on by default: the run pushes to a seafile:// remote."""
    if not remote or no_push:
        return False
    # parse_seafile_url is lenient (it reads a plain path as library/path), so the
    # scheme is checked first: a local path or an ssh URL is never a Seafile remote.
    if not remote.lower().startswith("seafile://"):
        return False
    try:
        payload_upload.payload_location(remote)
    except common.SnapshotError:
        return False
    return True


def resolve_payload_value(
    value: str | None, vault: Path, *, remote: str | None = None, no_push: bool = False,
    no_payload: bool = False,
) -> tuple[str | None, bool]:
    """``(value, from_default)``: the flag as given, else what this vault remembered
    from its last real run, else ``auto`` when the run pushes to a seafile:// remote.

    So a scheduled bare ``seafile_snapshot.py`` keeps using payload mode (or keeps
    deliberately not using it, if ``0`` was remembered) the way the remote and the
    excludes are kept.  The default quietly stays off where payload mode cannot work
    (no remote, a remote that is not seafile://, ``--no-push``): a default must not
    make a run fail that worked before.
    """
    if no_payload:
        return "0", False
    if value is not None:
        return value, False
    possible = payload_by_default_possible(remote, no_push)
    if (vault / ".git").exists():
        remembered = vault_store._config(vault, "snapshot.payload")
        # A remembered value is not a request for *this* run: a vault that
        # remembered payload mode still takes a local --no-push snapshot, or one
        # without a seafile:// remote, without an error (explicit flags are
        # checked in payload_conflicts and plan_payload).
        if remembered and possible:
            return remembered, False
        if remembered:
            return None, False
    if possible:
        return "auto", True
    return None, False


def remember_payload_value(vault: Path, value: str | None, *, dry_run: bool) -> None:
    """Write the setting after a *complete* real run, never from a preview."""
    from . import run_settings
    if value is None or dry_run:
        return
    run_settings.write_vault_setting(vault, "snapshot.payload", value)


#: the options of a snapshot run that act only on large files: attribute -> spelling.  A new ``--payload-*`` option of a snapshot run goes here or says why not
#: (tests/test_snapshot_flag_coverage.py).
NEEDS_PAYLOAD = {"payload_rehash": "--payload-rehash", "payload_skip_changing": "--payload-skip-changing", "payload_jobs": "--payload-jobs",
                 "payload_report_days": "--payload-report-days", "payload_auto_ratio": "--payload-auto-ratio"}


def warn_payload_options_without_payload(args: Any, min_size: "int | None") -> None:
    """With large-file mode off (a remembered ``0``, no seafile:// remote), name each typed option that therefore did nothing."""
    if min_size:
        return
    for name, flag in NEEDS_PAYLOAD.items():
        if getattr(args, name, None) not in (None, False):
            print(f"Note: {flag} did nothing: large-file (payload) mode is off for this run")          # not a Warning: nothing is at risk, and a standing command would fail for ever


def parse_ratio_argument(text: str) -> float | str:
    """``--payload-auto-ratio``: a ratio above 0 and at most 1, or ``measure``."""
    if text.strip().lower() == "measure":
        return "measure"
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"not a ratio: {text!r} (a number above 0 and at most 1, or 'measure')"
        ) from None
    return value


def resolve_payload_ratio(value: float | str | None, vault: Path) -> float:
    """The auto rule's compressibility cut-off: the flag, else what this vault
    remembered, else the default.  A remembered value that is not a usable ratio
    (a hand edit) is the default, not an error: a default is not a request.
    ``measure`` asks for a new measurement, so what the vault remembered is only
    where this run starts from."""
    if isinstance(value, float):
        return value
    if (vault / ".git").exists():
        try:
            remembered = float(vault_store._config(vault, "snapshot.payloadratio"))
        except ValueError:
            return payload_upload._AUTO_INCOMPRESSIBLE
        if 0 < remembered <= 1:
            return remembered
    return payload_upload._AUTO_INCOMPRESSIBLE


def vault_remembers_ratio(vault: Path) -> bool:
    """Whether the vault's own config holds a usable auto cut-off.

    The fresh-vault ratio guard fires only when it does not: a remembered
    value is a deliberate choice, and a default is not a request.
    """
    if not (vault / ".git").exists():
        return False
    try:
        remembered = float(vault_store._config(vault, "snapshot.payloadratio"))
    except ValueError:
        return False
    return 0 < remembered <= 1


def remember_payload_ratio(vault: Path, value: float | str | None, *, dry_run: bool) -> None:
    """Write a ratio that was typed, after a *complete* real run; never a default."""
    from . import run_settings
    if not isinstance(value, float) or dry_run:
        return
    for key, text in (("snapshot.payloadratio", repr(value)),
                      ("snapshot.payloadratiosource", "typed")):
        run_settings.write_vault_setting(vault, key, text)


def plan_payload(
    value: str | None, remote: str | None, source: Path, excludes: list[str],
    ratio: float = payload_upload._AUTO_INCOMPRESSIBLE, ratio_typed: bool = False,
    survey: dict[str, Any] | None = None, sampled: dict[str, float] | None = None,
    size_typed: bool = True,
) -> tuple[int | None, dict[str, payload_upload.Candidate], str]:
    """``(min_size, candidates, rule)``; ``(None, {}, "size")`` when payload mode is off."""
    auto = value is not None and value.strip().lower() == "auto"
    if ratio_typed and not auto and value is not None and value.strip() != "0":
        # The vault remembers a size rule and this run typed only the ratio: the
        # flag would do nothing, and a flag that does nothing should say so.
        raise common.SnapshotError(
            "--payload-auto-ratio tunes the auto rule, but this vault uses "
            f"--payload-min-size {value}. Pass --payload-min-size auto to switch deliberately"
        )
    # Only a size typed on this command line can have swallowed the SOURCE; ``--no-payload`` (``0``) and a
    # remembered value are not a request, and a folder called ``0`` must not break them (gemini-S3-2).
    if size_typed and value is not None and not auto and value.strip().isdigit() and Path(value).is_dir():
        raise common.SnapshotError(
            f"--payload-min-size took {value!r} as its size, but that is also a directory: "
            "put SOURCE before the flag, or write --payload-min-size=auto"
        )
    min_size = payload_upload._AUTO_UPPER if auto else (payload_upload.parse_size(value) if value is not None else None)
    rule = "auto" if auto else "size"
    if not min_size:
        return min_size, {}, rule
    if not remote:
        raise common.SnapshotError(
            "payload mode needs a remote to upload to: pass --remote "
            "seafile://<library>/<path> (or run from a source with a seafile:// remote)"
        )
    return min_size, payload_upload.find_payload_files(source, excludes, min_size, auto, ratio, survey, sampled), rule


def refuse_flagless_payload_vault(
    git_dir: Path, source: Path, branch: str, min_size: int | None
) -> None:
    """Refuse a run without the flag when the local branch's last snapshot used
    payload mode -- before anything outward happens (a ``--code-remote`` push)."""
    if min_size is not None:
        return
    tip = branches.current_tip(git_dir, source, branch)
    previous = payload_manifest.load_manifest(git_dir, source, tip)
    if previous is not None:
        raise common.SnapshotError(
            "this vault's last snapshot used payload mode, so its large files are not in "
            "git; running without --payload-min-size would stage them into git instead. "
            "Repeat the flag (--payload-min-size "
            f"{'auto' if previous.get('rule') == 'auto' else previous.get('min_size', 'SIZE')}), "
            "or pass --no-payload (--payload-min-size 0) to leave payload mode deliberately. A --no-push snapshot cannot use payload mode, since its files exist only on the server: for a local-only snapshot use --no-payload (the large files then go into git history, and a later push publishes them; the vault keeps its payload setting), or drop --no-push"
        )


#: Lines printed again as the last thing a successful run says, so a scheduler's
#: log ends with them (the NOTICE above scrolls past; the end of a log is read).
#: ``main`` clears it at the start of every run.
END_OF_RUN_NOTES: list[str] = []


def conversion_warning(candidates: dict[str, payload_upload.Candidate], dry_run: bool) -> str:
    """Said *before* any hashing or upload, when the default moves an existing vault's
    large files out of git: a scheduled run cannot be asked, but it can be read."""
    from . import remote_ops
    total = sum(item[0] for item in candidates.values())
    verb = "would move" if dry_run else "is moving"
    return (
        f"Notice: payload mode is on by default and this vault has earlier snapshots that "
        f"did not use it. This run {verb} {len(candidates)} file(s) "
        f"({remote_ops.human_bytes(total)}) out of git and uploads them as payload objects (one full "
        f"pass).\n"
        f"  - Copies already in the vault's history stay there, so the server holds them "
        f"twice; the vault does not shrink.\n"
        f"  - Snapshots taken before this one restore as before; this one and later ones "
        f"need the payload (0.8.8 cannot restore them completely).\n"
        f"  - To keep this vault as it was: stop now and run with --no-payload (remembered)."
    )


_CLOCK_NOTE_KEY = "snapshot.clocknote"


def _clock_offset_once_noted(git_dir: Path, source: Path) -> tuple[int, bool]:
    """``(offset, unprobed)``, saying "could not be measured" once per vault, not every run."""
    from . import run_settings
    messages: list[str] = []
    offset, unprobed = payload_manifest.fs_clock_probe(source, note=messages.append)
    if messages and not run_settings._read_config_key(git_dir, _CLOCK_NOTE_KEY):
        print(messages[0], flush=True)
        gitrun._run(
            ["git", "--git-dir", str(git_dir), "config", _CLOCK_NOTE_KEY, "1"],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    return offset, unprobed


def payload_store_line(remote: str) -> str:
    """One line on what the payload store holds, or ``""`` if it cannot be listed.

    Informational: a run is never failed for it.  Snapshots never delete an object,
    so the number only grows until ``payload gc`` / ``--payload-keep`` is used.
    """
    from . import remote_ops
    try:
        library, base, server_url = payload_upload.payload_location(remote)
        client = payload_upload._open_client(server_url)
        rid = client.get_repo_id(library)
        from git_remote_seafile import payload2
        count = total = 0
        repo = payload_upload.repo_of(base)
        for entry in client.list_dir(rid, f"{repo}/{payload2.FOLDER}"):
            name = entry.get("name")
            if entry.get("type") != "dir" or not isinstance(name, str):
                continue
            for obj in client.list_dir(rid, f"{repo}/{payload2.FOLDER}/{name}"):
                oname, size = obj.get("name"), obj.get("size")
                if (obj.get("type") != "dir" and isinstance(oname, str)
                        and payload2.parse_name(oname) is not None and isinstance(size, int)):
                    count += 1
                    total += size
        checked = payload_guards.verification_note(client, rid, base)
    except Exception:  # informational only
        return ""
    return (f"payload store: {count} object(s), {remote_ops.human_bytes(total)} on the server "
            "(snapshots never delete one; payload gc reports what no snapshot uses); "
            + checked)


def _refuse_an_old_format(client: "SeafileClient", rid: str, base: str, remote: str) -> None:
    from .. import repolog, upgrade2
    base = payload_upload.repo_of(base)          # what `payload_location` gave is its payload folder
    try:
        old = repolog.read_head(client, rid, base) is None and upgrade2.describe(client, rid, base)[0] == "old"
    except (repolog.LogError, upgrade2.UpgradeError) as exc:
        raise common.SnapshotError(f"nothing was uploaded: {exc}") from exc
    if old:
        raise common.SnapshotError(f"nothing was uploaded: {remote} is in the old format, which this version does not write. Run 'git-remote-seafile upgrade {remote}' once "
                                   "(update every machine that uses it first), then snapshot again")


def publish_payload(
    remote: str,
    source: Path,
    manifest: dict[str, Any],
    *,
    dry_run: bool,
    jobs: int | None = None,
    skip_changing: bool = False,
) -> tuple[int, int]:
    """Make the server hold every object the manifest names.

    Uploads the objects (deduplicated by hash) that are missing or the wrong
    size, then lists **every** object the manifest names and requires each at its
    size.  Returns ``(objects_to_upload, bytes_to_upload)``.

    With *skip_changing* a file that changes while it is read is dropped from the
    manifest (and named in a warning) instead of failing the run: one database
    that is always being written otherwise stops every snapshot of everything
    else.  It is opt-in; the default stays an error, because a snapshot that
    quietly lacks a file is the failure a backup cannot afford.

    ``dry_run`` reads the server and changes nothing.
    """
    from . import payload_history
    library, base, server_url = payload_upload.payload_location(remote)
    client = payload_upload._api(lambda: payload_upload._open_client(server_url), "opening the Seafile client")
    rid = payload_upload._api(lambda: client.get_repo_id(library), f"finding library {library!r}")

    by_sha: dict[str, dict[str, Any]] = {}
    for item in sorted(manifest["files"], key=lambda e: e["path"]):
        by_sha.setdefault(item["sha256"], item)
    held = payload_upload._remote_objects(client, rid, base, {sha: item["size"] for sha, item in by_sha.items()})
    todo = {sha: item for sha, item in by_sha.items() if held.get(sha) != item["size"]}
    todo_bytes = sum(item["size"] for item in todo.values())
    if todo:
        _refuse_an_old_format(client, rid, base, remote)          # before a byte is sent: the push that follows would refuse (W357)
        payload_guards.payload_preflight(client, rid, todo_bytes)
    if dry_run:
        return len(todo), todo_bytes
    left_out = payload_upload._upload_all(client, rid, server_url, base, source, todo, jobs, skip_changing) if todo else []
    if left_out:
        left_out, by_sha = payload_history.drop_changed_files(
            client, rid, server_url, base, source, todo, jobs, manifest, left_out
        )
        manifest["snapshot"] = payload_manifest.manifest_snapshot_id(manifest["files"])
        todo = {sha: item for sha, item in todo.items() if sha in by_sha}
        todo_bytes = sum(item["size"] for item in todo.values())
        shown = ", ".join(left_out[:5]) + (" ..." if len(left_out) > 5 else "")
        print(
            f"\nWarning: {len(left_out)} payload file(s) changed while they were being read and "
            f"are NOT in this snapshot (--payload-skip-changing): {shown}.  Their last stored "
            "version is in the newest earlier snapshot that has them, and --payload-keep can age "
            "that snapshot out while they keep being skipped; stop whatever writes them, or "
            "--exclude them, to snapshot them again.",
            flush=True,
        )
    after = payload_upload._remote_objects(client, rid, base, {sha: item["size"] for sha, item in by_sha.items()})
    wrong = [sha for sha, item in by_sha.items() if after.get(sha) != item["size"]]
    if wrong:
        raise common.SnapshotError(
            f"payload objects are missing or the wrong size on the server: {len(wrong)}, "
            f"first: {by_sha[wrong[0]]['path']}"
        )
    return len(todo), todo_bytes


def run_payload_step(
    git_dir: Path,
    source: Path,
    base: str | None,
    remote: str | None,
    min_size: int | None,
    candidates: dict[str, payload_upload.Candidate],
    *,
    dry_run: bool,
    jobs: int | None = None,
    rule: str = "size",
    ratio: float = 0.9,
    ratio_remembered: bool = False,
    ratio_typed: bool = False,
    rehash: bool = False,
    from_default: bool = False,
    skip_changing: bool = False,
) -> tuple[dict[str, Any] | None, tuple[int, int]]:
    """Hash and upload the payload; ``(manifest, (objects, bytes) to upload)``.

    ``ratio`` is this run's auto cut-off; ``ratio_remembered`` says whether
    the vault chose it and ``ratio_typed`` whether this run typed one -- the
    fresh-vault guard fires only when neither is true, because a default is
    not a request.
    """
    payload_guards.warn_if_newer_tool(git_dir, source, base)
    previous = payload_manifest.load_manifest(git_dir, source, base)
    if previous is not None and min_size is None:
        raise common.SnapshotError(
            "this vault's last snapshot used payload mode, so its large files are not "
            "in git; running without --payload-min-size would stage them into git "
            "instead. Repeat the flag (--payload-min-size "
            f"{'auto' if previous.get('rule') == 'auto' else previous.get('min_size', 'SIZE')}), "
            "or pass --no-payload (--payload-min-size 0) to leave payload mode deliberately. A --no-push snapshot cannot use payload mode, since its files exist only on the server: for a local-only snapshot use --no-payload (the large files then go into git history, and a later push publishes them; the vault keeps its payload setting), or drop --no-push"
        )
    if not min_size:
        return None, (0, 0)
    if from_default and previous is not None and previous.get("rule") != "auto":
        # Two machines on different thresholds would move files between git and
        # the payload on every alternate run: the default must not choose one.
        raise common.SnapshotError(
            "this remote's snapshots use payload rule --payload-min-size "
            f"{previous.get('min_size', 'SIZE')}, but this vault has no setting yet and the "
            "default is auto. Repeat the flag the remote uses, or pass --payload-min-size "
            "auto to switch deliberately"
        )
    if from_default and previous is not None and previous.get("rule") == "auto" \
            and not ratio_remembered and not ratio_typed:
        # The same guard for the auto cut-off, which 0.9.13 started recording
        # in the manifest (ROADMAP T6): a fresh vault whose default (0.9)
        # differs from the cut-off the remote's snapshots were written with
        # would move files in the 4-64 MiB band between git and the payload
        # on alternate runs.  Only a vault with NO remembered ratio and no
        # typed one is refused -- a remembered or typed value is a deliberate
        # choice, and a default is not a request.
        theirs = previous.get("ratio")
        if isinstance(theirs, (int, float)) and not isinstance(theirs, bool) \
                and 0 < theirs <= 1 and abs(ratio - float(theirs)) > 1e-9:
            raise common.SnapshotError(
                "this remote's snapshots were written with the auto cut-off "
                f"--payload-auto-ratio {float(theirs):g}, but this vault has no ratio of "
                "its own and the default is "
                f"{ratio:g}: the two would move files in the 4-64 MiB band between git "
                "and the payload on alternate runs. Repeat the flag the remote uses, or "
                "pass --payload-auto-ratio <yours> to differ deliberately"
            )
    if not from_default and previous is not None and payload_guards._rule_differs(previous, rule, min_size, ratio):
        # The guards above see only a vault with no setting; two established vaults on
        # different settings move files between git and the payload on every
        # alternate run, silently (review 06cc623, gemini D4; triage Q6: warn).
        print(
            "Warning: the last snapshot on this remote used a different payload rule "
            f"({payload_guards._rule_text(previous.get('rule'), previous.get('min_size'), previous.get('ratio'))}) "
            f"than this run ({payload_guards._rule_text(rule, min_size, ratio)}); files between the two "
            "thresholds move between git and the payload. If another machine shares this "
            "remote, give both the same --payload-min-size and --payload-auto-ratio",
            file=sys.stderr, flush=True,
        )
    if not candidates and previous is None:
        # Nothing qualifies and the vault never used payload mode: no manifest,
        # so a tree that merely *could* grow payload files is not locked into
        # needing the flag.
        return None, (0, 0)
    if from_default and previous is None and base is not None:
        print(conversion_warning(candidates, dry_run), flush=True)
        if not dry_run:
            END_OF_RUN_NOTES.append(
                f"Notice: this run moved {len(candidates)} large file(s) of an existing vault "
                "out of git into payload mode (on by default). To stay as before, "
                "run once with --no-payload; it is remembered. See PAYLOAD.md D11."
            )
    # A preview writes nothing -- not even a probe file into a share.
    clock_offset, unprobed = (
        _clock_offset_once_noted(git_dir, source) if candidates and not dry_run else (0, False)
    )
    try:
        root_dev: int | None = os.stat(payload_restore.extended_path(source)).st_dev
    except OSError:
        root_dev = None
    entries, cache_machine = payload_manifest.load_machine_hash_cache(git_dir)
    if cache_machine is not None and cache_machine != payload_manifest._machine_id():
        # The cache is documented as per-machine (PAYLOAD D6), but the file
        # lives in the vault, which two machines can share: an entry's
        # validity depends on the writing machine's clock and its probe of
        # the share clock, so another machine's entries cannot vouch for
        # anything (REVIEW.iq3_s D5).
        print(
            f"Note: the payload hash cache was written by another machine ({cache_machine}); "
            "every payload file was hashed again",
            flush=True,
        )
        entries = {}
    manifest, cache = payload_manifest.build_manifest(
        candidates, source, {} if rehash else entries, min_size, rule=rule, ratio=ratio,
        clock_offset_ns=clock_offset,
        racy_window_ns=payload_manifest._UNPROBED_WINDOW_NS if unprobed else payload_upload._RACY_WINDOW_NS,
        root_dev=root_dev,
        checkpoint=None if dry_run else (lambda partial: payload_manifest.save_hash_cache(git_dir, partial)),
    )
    try:
        todo = publish_payload(
            remote or "", source, manifest, dry_run=dry_run, jobs=jobs,
            skip_changing=skip_changing,
        )
    finally:
        # Hashing is the long half of a run and it is local and repeatable: keep it
        # when an upload then fails (a live file, a dropped connection), or the next
        # run reads the whole tree again.  The cache is only trusted for a file whose
        # size, mtime, inode and ctime still match, exactly as after a clean run.
        if not dry_run:
            payload_manifest.save_hash_cache(git_dir, cache)
    return manifest, todo


def payload_summary(
    manifest: dict[str, Any], todo: tuple[int, int], dry_run: bool,
    *, remote: str | None = None, from_default: bool = False,
) -> str:
    from . import remote_ops
    total = sum(item["size"] for item in manifest["files"])
    verb = "to upload" if dry_run else "uploaded"
    line = (
        f"payload: {len(manifest['files'])} file(s) ({remote_ops.human_bytes(total)}) bypass git; "
        f"snapshot {manifest['snapshot']}; {verb} {todo[0]} object(s) ({remote_ops.human_bytes(todo[1])})"
    )
    warning = payload_restore.portable_name_warning([item["path"] for item in manifest["files"]])
    text = line + (warning or "")
    if from_default:
        text = PAYLOAD_DEFAULT_NOTICE + "\n" + text
    if remote and todo[0] and not dry_run:
        # Nothing here ever deletes an object, so say how big the store has become.
        store = payload_store_line(remote)
        if store:
            text += "\n" + store
    return text


_REPORT_KEY = "snapshot.payloadgcreport"
_DEFAULT_REPORT_DAYS = 7.0


def maybe_report_payload_gc(
    git_dir: Path, vault: Path, remote: str, days: float | None, *, now: float | None = None
) -> bool:
    """Print the report-only ``payload gc`` summary when one is due; never raises.

    Reclaimable space is invisible until someone asks, and a store that only
    grows is the one thing payload mode cannot fix by itself.  Asking costs a
    listing of the object directories and a history scan, so it is rationed to
    once per *days*, and it runs after the push so a slow or failing report can
    never cost a snapshot.  It deletes nothing and writes nothing but the time
    it ran, on this machine.
    """
    from . import run_settings
    period = _DEFAULT_REPORT_DAYS if days is None else days
    if period <= 0:
        return False
    stamp = run_settings._read_config_key(git_dir, _REPORT_KEY)
    current = time.time() if now is None else now
    if not stamp:
        # The first run of a vault has just done the heavy part (hashing and
        # uploading everything), and what a report would say is what that run
        # printed.  Start the clock; the first report comes a period later.
        gitrun._run(
            ["git", "--git-dir", str(git_dir), "config", _REPORT_KEY, f"{current:.0f}"],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        return False
    try:
        if stamp and current - float(stamp) < period * 86400:
            return False
    except ValueError:
        pass  # an unreadable stamp means "due"
    print("\npayload store report (report only; nothing is deleted):", flush=True)
    try:
        payload_gc_run.payload_gc(remote, vault, delete=False, from_vault=True)
    except Exception as exc:  # a report must never cost the run that already pushed
        print(f"payload report skipped: {exc}", flush=True)
        return False
    gitrun._run(
        ["git", "--git-dir", str(git_dir), "config", _REPORT_KEY, f"{current:.0f}"],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    return True
