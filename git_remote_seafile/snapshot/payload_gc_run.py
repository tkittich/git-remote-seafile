from __future__ import annotations

import shlex

import argparse
import json
import os
import random
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, NamedTuple

from ..refs import is_conflict_copy, is_numbered_copy
from . import common
from . import gitrun
from . import profile
from . import payload_guards
from . import payload_manifest
from . import payload_upload
from . import vault_store


# -- Payload retention ---------------------------------------------------------
#
# A snapshot run never deletes an object.  This is the one place that does, and
# it is built around the one way it could lose data: an object that *looks*
# unreferenced because the reader did not see every manifest that names it, or
# because a run that is about to name it has not pushed yet.
#
# So, in order of how much each guard matters:
#
# 1. **Two runs, and a rename between them.**  A run with ``--payload-delete``
#    does not delete what it finds unreferenced; it renames it aside
#    (``<name>.gc-<run>``).  A later run deletes an aside name only if it was
#    listed **before** that run read the history, the history does not name the
#    object, and it has been aside for the grace period.  So a push that names it
#    either landed before the history was read (it is kept, and renamed back) or
#    checked the server more than a grace period before it wrote its ref.  No ref
#    re-read and no client clock is involved: both times are the server's, on the
#    run files in ``payload/gc-runs/``.
# 2. **Every manifest.**  It reads the manifest of every commit reachable from
#    every ref of the remote -- and of the local vault, whose un-pushed snapshots
#    may name objects already uploaded.  A manifest it cannot read, or whose
#    format it does not know, stops it; it never treats "cannot parse" as "names
#    nothing".
# 3. **No refs it cannot see.**  A ref the helper cannot list (a Seafile conflict
#    copy) would hide a snapshot, so their presence stops it.
# 4. **Only exact object names**, nothing else in the directory.
#
# Deleting frees quota at once; disk is freed only after the library's history
# expires and the server's GC runs (SNAPSHOT.md section 15.1).

_OBJECT_NAME = re.compile(r"^[0-9a-f]{64}$")


#: An object, or the temporary an interrupted upload left beside it.
_COLLECTABLE_NAME = re.compile(r"^[0-9a-f]{64}(\.part-[0-9a-f]+)?$")
DEFAULT_GRACE_DAYS = 7.0
#: A grace period shorter than this is refused: it would let a retention run
#: delete what a snapshot run, started hours earlier, is about to reference.
_MIN_GRACE_DAYS = 1.0
#: ``<object or temporary>.gc-<run>``: set aside by a retention run.  Writers never count it as present.
_ASIDE_NAME = re.compile(r"^([0-9a-f]{64}(?:\.part-[0-9a-f]+)?)\.gc-([0-9a-f]{16})$")
_RUNS_DIR = "gc-runs"
#: ``<ref>=<id>`` as a refusal prints it (``--payload-accept-rewrite``).
_ACCEPT_VALUE = re.compile(r"^(refs/.+)=([0-9a-f]{12,64})$")


class _LostRef(NamedTuple):
    ref: str
    old: str      #: what the last --payload-delete run recorded (an annotated tag: the tag object)
    why: str

    def option(self) -> str:
        """The option to paste.  Windows: cmd keeps single quotes, so double ones where they are safe."""
        value = f"{self.ref}={self.old[:12]}"
        if os.name != "nt" or any(c in value for c in '$`%"'):
            return "--payload-accept-rewrite " + shlex.quote(value)
        return "--payload-accept-rewrite " + (value if re.fullmatch(r"[\w./=-]+", value) else f'"{value}"')


def _unquoted(value: str) -> str:
    """cmd.exe hands single quotes through to the program."""
    return value[1:-1] if len(value) > 1 and value[0] == value[-1] == "'" else value


def _consent_problem(lost: list[_LostRef], accepted: list[str], keep: int | None, expired: int,
                     accept_loss: bool) -> str | None:
    """Why a delete run must not go on, or ``None``.

    The values given must be exactly the losses found: one value left in a scheduled job then stops
    the next run, and cannot cover a loss nobody has seen.  ``--payload-accept-loss`` is the
    consent for ``--payload-keep``'s expiry only; such a job carries it for ever."""
    pairs = [(value, _ACCEPT_VALUE.match(_unquoted(value))) for value in accepted]

    def names(match: Any, item: _LostRef) -> bool:
        return match is not None and match.group(1) == item.ref and item.old.startswith(match.group(2))

    unnamed = [item for item in lost if not any(names(m, item) for _, m in pairs)]
    unused = [value for value, m in pairs if not any(names(m, item) for item in lost)]
    problems: list[str] = []
    if unnamed:
        problems.append(
            f"the remote's history was rewritten since the last --payload-delete run ({len(unnamed)} "
            "ref(s)); if that is intended, add the option listed below for each")
    if unused:
        problems.append(f"--payload-accept-rewrite {unused[0]} matches no lost ref: remove it (a value "
                        "accepts one loss, once)")
    if keep is not None and expired and not accept_loss:
        problems.append(f"--payload-keep {keep} would make {expired} older snapshot(s) unrestorable; if "
                        "that is intended, run again with --payload-accept-loss")
    if not problems:
        return None
    return ("refusing to set aside or delete: " + "; ".join(problems)
            + ". Objects that only those snapshots need would otherwise be deleted after the grace period"
            + "".join(f"\n  {item.option()}    ({item.why})" for item in unnamed))


def _run_times(client: Any, rid: str, base: str) -> dict[str, float]:
    """``{run id: server mtime}`` of the retention runs that left a run file."""
    times: dict[str, float] = {}
    for entry in client.list_dir(rid, f"{base}/{_RUNS_DIR}"):
        name, stamp = entry.get("name"), entry.get("mtime")
        if (entry.get("type") != "dir" and isinstance(name, str) and re.fullmatch(r"[0-9a-f]{16}", name)
                and isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and stamp > 0):
            times[name] = float(stamp)
    return times


def _listed(client: Any, rid: str, path: str) -> bool:
    folder, _, name = path.rpartition("/")
    return any(entry.get("name") == name for entry in client.list_dir(rid, folder))


def _start_run(client: Any, rid: str, base: str) -> tuple[str, dict[str, float]]:
    """Write this run's file; its listed mtime is the only clock a deletion is timed on."""
    run = os.urandom(8).hex()
    client.mkdir_p(rid, f"{base}/{_RUNS_DIR}")
    client.upload_file(rid, f"{base}/{_RUNS_DIR}", run, b"1\n", replace=True)
    times = _run_times(client, rid, base)
    if run not in times:
        raise common.SnapshotError(f"{base}/{_RUNS_DIR}/{run} was written but is not listed; nothing was deleted")
    return run, times


def add_payload_gc_arguments(parser: Any) -> None:
    parser.add_argument(
        "--payload-delete",
        action="store_true",
        help="with payload gc: act. A run only sets unreferenced objects aside; a "
        "later run deletes those still unreferenced after the grace period",
    )
    parser.add_argument(
        "--payload-keep",
        type=int,
        default=None,
        metavar="N",
        help="with payload gc: count only the newest N snapshots of each branch and tag "
        "as using objects. Objects only older snapshots need become unused and, with "
        "--payload-delete, are removed after the grace period -- those older snapshots can "
        "then no longer be restored. Default: keep every snapshot",
    )
    parser.add_argument(
        "--payload-keep-days",
        type=int,
        default=None,
        metavar="D",
        help="with payload gc: a snapshot counts as using its objects when it is the newest of a branch or tag, "
        "or among the newest --payload-keep N, or at most D days old (a commit's age comes from its committer "
        "date and from when this tool first saw it, never from a date alone). Older snapshots can then no "
        "longer be restored once their objects are deleted; the first run releases nothing for D days. "
        "Needs --payload-accept-loss with --payload-delete. Not remembered",
    )
    parser.add_argument(
        "--payload-no-vault",
        action="store_true",
        help="with payload gc --payload-delete: delete without --vault. Snapshots that "
        "exist only in a vault on some machine (not yet pushed) would then count as "
        "unreferenced, so this must be said out loud",
    )
    parser.add_argument(
        "--payload-accept-loss",
        action="store_true",
        help="with payload gc --payload-delete: go on although --payload-keep makes older "
        "snapshots unrestorable. It does not accept a deleted or rewritten branch or tag",
    )
    parser.add_argument(
        "--payload-accept-rewrite",
        action="append",
        default=None,
        metavar="REF=ID",
        help="with payload gc --payload-delete: accept the loss of one branch or tag deleted, moved "
        "or force-pushed since the last --payload-delete run, as the refusal prints it. Repeatable; "
        "the values must be exactly the losses found",
    )
    parser.add_argument(
        "--payload-allow-non-owner", action="store_true",
        help="with payload gc --payload-delete: delete although this account does not own "
        "the library on Seafile Professional, where a folder permission could hide snapshots "
        "from it; say so only when no folder permission applies to this account",
    )
    parser.add_argument(
        "--payload-grace-days",
        type=float,
        default=DEFAULT_GRACE_DAYS,
        metavar="DAYS",
        help=f"with payload gc: how old an unreferenced object must be to be set aside, and "
        f"how long it must stay aside before it is deleted (default {DEFAULT_GRACE_DAYS:g}, minimum {_MIN_GRACE_DAYS:g})",
    )


def payload_gc_conflicts(args: argparse.Namespace) -> list[str]:
    """What is wrong with the operands of ``payload verify`` and ``payload gc`` (the options they do not read are
    refused by ``cli_checks``)."""
    problems: list[str] = []
    if args.payload_verify is not None:
        if not args.remote:
            problems.append("payload verify requires --remote <url>")
        if args.payload_verify != "all" and not args.payload_verify.isdigit():
            problems.append("payload verify takes a count or 'all'")
        elif args.payload_verify != "all" and int(args.payload_verify) < 1:
            problems.append("payload verify takes a count of at least 1")
    if args.payload_gc:
        if not args.remote:
            problems.append("payload gc requires --remote <url>")
        if args.payload_grace_days < _MIN_GRACE_DAYS:
            problems.append(f"--payload-grace-days must be at least {_MIN_GRACE_DAYS:g}")
        if args.payload_keep is not None and args.payload_keep < 1:
            problems.append("--payload-keep must be at least 1")
        if args.payload_keep_days is not None and args.payload_keep_days < 1:
            problems.append("--payload-keep-days must be at least 1")
        if args.payload_delete and not args.vault and not args.payload_no_vault:
            problems.append(
                "--payload-delete needs --vault <the long-lived vault>: a snapshot that is "
                "only in a vault and was never pushed would look unreferenced. Pass "
                "--payload-no-vault if the remote really is the only copy"
            )
        if not args.payload_delete:
            for flag, value in (("--payload-no-vault", args.payload_no_vault),
                                ("--payload-allow-non-owner", args.payload_allow_non_owner),
                                ("--payload-accept-loss", args.payload_accept_loss),
                                ("--payload-accept-rewrite", args.payload_accept_rewrite)):
                if value:
                    problems.append(f"{flag} only applies to payload gc --payload-delete")
        elif args.payload_no_vault and args.vault:
            problems.append("--payload-no-vault and --vault contradict each other")
        for value in args.payload_accept_rewrite or ():
            if not _ACCEPT_VALUE.match(_unquoted(value)):
                problems.append(f"--payload-accept-rewrite takes REF=ID as the refusal prints it "
                                f"(refs/...=12 or more hex digits), not {value!r}")
    return problems


class _History(NamedTuple):
    hashes: dict[str, int]       #: every referenced object and its size
    commits: int                 #: commits scanned
    manifests: int               #: distinct manifests found
    tips: dict[str, str]         #: the remote's refs now: ``refs/heads/x`` -> commit
    dropped: list[_LostRef]      #: refs seen by the last --payload-delete that lost history
    expired: int                 #: commits --payload-keep leaves out of the count
    lost_paths: tuple[str, ...] = ()  #: paths only the commits --payload-keep leaves out hold
    reachable: tuple[str, ...] = ()   #: every commit reachable from a ref (the age record is pruned to them)


def _hashes_in_history(
    remote: str | None, vault: Path | None, keep: int | None = None,
    seen: dict[str, str] | None = None, want_lost: bool = True,
    keep_days: int | None = None, commit_seen: "dict[str, float] | None" = None,
    age_now: "float | None" = None,
) -> _History:
    """Every payload object referenced from every ref of *remote* and, when given, of
    the local *vault* (which must be one).  *seen* is the ref tips the last
    --payload-delete run saw: any that the remote no longer contains are reported.
    With ``remote=None`` only the vault is read: nothing is downloaded."""
    from . import payload_history
    if vault is not None and not (vault / ".git").exists():
        raise common.SnapshotError(
            f"--vault {vault} is not a vault (it has no .git); refusing to run without the "
            "un-pushed snapshots it was meant to protect"
        )
    if vault is not None and remote is not None:
        # The vault is read below through an alternate, which no fetch walks: look for its holes here
        # (review c305b0a, fable-S2-1).  Alone (remote=None) it is walked in place further down.
        payload_guards.require_complete_history(vault / ".git", walk=True)
    with tempfile.TemporaryDirectory(prefix="grs-payload-gc-") as td:
        # Only the vault to read: use it where it is.  Fetching it into a
        # scratch repository copied the whole vault into the temp directory
        # (with no free-space check) to answer a question git can ask in place.
        in_place = remote is None and vault is not None
        repo = (vault / ".git") if in_place and vault is not None else payload_history._scratch_history_repo(td)
        if remote is not None:
            # What is deleted is decided from this fetch, so the helper must not
            # advertise a subset of the refs: a ref it can only warn about and
            # skip makes that branch's objects look unreferenced.
            previous = os.environ.get("SEAFILE_STRICT_REFS")
            os.environ["SEAFILE_STRICT_REFS"] = "1"
            try:
                gitrun.git(
                    repo, None,
                    ["fetch", "-q", "--no-tags", remote,
                     "+refs/heads/*:refs/remotes/remote/*", "+refs/tags/*:refs/remotes/remote-tags/*"],
                    cwd=Path(td), status=f"fetching the history of {remote}", stall_limit=None,
                )
            finally:
                if previous is None:
                    os.environ.pop("SEAFILE_STRICT_REFS", None)
                else:
                    os.environ["SEAFILE_STRICT_REFS"] = previous
        if vault is not None and not in_place:
            # The vault is read where it lies: with its object store as an
            # alternate the fetch below finds every object already present and
            # transfers none, where it used to copy the whole vault into the
            # temp directory (ROADMAP S7).
            alternates = repo / "objects" / "info" / "alternates"
            alternates.parent.mkdir(parents=True, exist_ok=True)
            alternates.write_bytes((vault / ".git" / "objects").as_posix().encode("utf-8") + b"\n")   # LF: write_text wrote CRLF on Windows (fable-S2-3)
            gitrun.git(
                repo, None,
                ["fetch", "-q", "--no-tags", str(vault),
                 "+refs/heads/*:refs/remotes/local/*", "+refs/tags/*:refs/remotes/local-tags/*"],
                cwd=Path(td),
            )
        payload_guards.require_complete_history(repo, walk=in_place)
        tips: dict[str, str] = {}
        for line in gitrun.git(
            repo, None, ["for-each-ref", "--format=%(objectname) %(refname)",
                         "refs/remotes/remote/", "refs/remotes/remote-tags/"], cwd=Path(td),
        ).stdout.splitlines():
            oid, _, name = line.partition(" ")
            if name.startswith("refs/remotes/remote-tags/"):
                tips["refs/tags/" + name[len("refs/remotes/remote-tags/"):]] = oid
            elif name.startswith("refs/remotes/remote/"):
                tips["refs/heads/" + name[len("refs/remotes/remote/"):]] = oid
        dropped: list[_LostRef] = []
        for ref, old in sorted((seen or {}).items()):
            now = tips.get(ref)
            if now is None:
                dropped.append(_LostRef(ref, old, "deleted"))
            elif now != old and ref.startswith("refs/tags/"):
                # A tag pins one snapshot.  History is linear, so a pin moved forward still contains
                # the old tip, which --payload-keep would then expire without a word (round 52).
                dropped.append(_LostRef(ref, old, "the tag was moved"))
            elif now != old and gitrun.git(
                repo, None, ["merge-base", "--is-ancestor", old, now], cwd=Path(td), check=False,
            ).returncode != 0:
                dropped.append(_LostRef(ref, old, f"no longer contains {old[:12]}"))
        expired = 0
        lost: tuple[str, ...] = ()
        everything_list = [c for c in gitrun.git(repo, None, ["rev-list", "--all"], cwd=Path(td)).stdout.split() if c]
        if keep is None and keep_days is None:
            commits = everything_list
        else:
            # Ids, not names: a name Python cannot encode (the C locale) never goes on a command line.
            refs = gitrun.git(repo, None, ["for-each-ref", "--format=%(objectname)"], cwd=Path(td)).stdout.split()
            kept: set[str] = set()
            if keep_days is not None:
                for ref in sorted(set(refs)):   # rule 1: the newest snapshot of every ref (a tag is followed to its commit)
                    kept.update(gitrun.git(repo, None, ["rev-list", "--max-count=1", ref], cwd=Path(td)).stdout.split())
                if age_now is None:
                    kept.update(everything_list)     # no usable server clock: the age rule is not applied
                else:
                    kept.update(_young_commits(repo, Path(td), keep_days, commit_seen or {}, age_now))
            if keep is not None:
                for ref in sorted(set(refs)):
                    kept.update(gitrun.git(repo, None, ["rev-list", f"--max-count={keep}", ref],
                                    cwd=Path(td)).stdout.split())
            commits = sorted(kept)
            everything = set(everything_list)
            # Only a snapshot that has a manifest can become unrestorable: one taken
            # before payload mode is whole in git and stays restorable.
            older = "".join(f"{c}:{payload_upload.PAYLOAD_MANIFEST}\n" for c in sorted(everything - kept))
            if older:
                listed = gitrun.git(repo, None, ["cat-file", "--batch-check"], cwd=Path(td),
                             stdin=older).stdout.splitlines()
                expired = sum(1 for line in listed
                              if len(line.split()) == 3 and line.split()[1] == "blob")
            # Only payload gc prints it: payload verify read every older manifest for a value it
            # never used, and one unreadable old manifest stopped it (review c305b0a, fable-S2-7).
            lost = payload_history.paths_only_in_older_snapshots(repo, Path(td), kept, everything) if expired and want_lost else ()
        if not commits:
            return _History({}, 0, 0, tips, dropped, expired, lost, tuple(everything_list))
        specs = "".join(f"{c}:{payload_upload.PAYLOAD_MANIFEST}\n" for c in commits)
        checked = gitrun.git(repo, None, ["cat-file", "--batch-check"], cwd=Path(td), stdin=specs).stdout
        blobs = sorted({
            line.split()[0] for line in checked.splitlines()
            if len(line.split()) == 3 and line.split()[1] == "blob"
        })
        hashes: dict[str, int] = {}
        for oid in blobs:
            body = gitrun.git(repo, None, ["cat-file", "blob", oid], cwd=Path(td)).stdout
            try:
                data = json.loads(body)
            except (ValueError, RecursionError):
                raise common.SnapshotError(
                    f"a payload manifest in the history ({oid[:12]}) is unreadable; refusing "
                    "to decide what is unreferenced"
                ) from None
            for item in payload_manifest.check_manifest_shape(data, f"the payload manifest {oid[:12]}"):
                hashes[item["sha256"]] = item["size"]
        return _History(hashes, len(commits), len(blobs), tips, dropped, expired, lost, tuple(everything_list))


def _young_commits(
    repo: Path, work: Path, days: int, first_seen: "dict[str, float]", now: float,
) -> "set[str]":
    """The commits at most *days* old, by the committer date and by when this tool first saw them.

    The committer date is written by the machine that committed and a rebase changes only it, so it is
    believed only as far as the first-seen time allows: a date more than a day after the commit was first
    seen is aged from the first-seen time (a clock set to 2036 does not keep its snapshots until 2036), and
    a date in the past is believed only when the tool has also known the commit that long.  Compared in code
    over every commit: ``rev-list --since`` stops at the first old one and would hide newer ancestors.
    """
    young: set[str] = set()
    listing = gitrun.git(repo, None, ["log", "--all", "--format=%H %ct"], cwd=work).stdout.splitlines()
    for line in listing:
        commit, _, stamp = line.partition(" ")
        if not commit or not stamp.strip().lstrip("-").isdigit():
            continue
        committed = float(stamp)
        first = first_seen.get(commit, now)
        effective = first if committed > first + 86400 else max(committed, first)
        if now - effective <= days * 86400:
            young.add(commit)
    return young


def _clock_usable(client: Any) -> bool:
    """Whether the server's clock can time the age rule: it sent a ``Date`` and it is near this machine's."""
    if not getattr(client, "server_time_measured", True):
        return False
    try:
        return abs(float(client.get_server_time()) - time.time()) <= payload_guards._MAX_CLOCK_SKEW_SECONDS
    except Exception:
        return False


def _refs_the_helper_cannot_see(client: Any, rid: str, repo_path: str) -> list[str]:
    """Names under ``refs/`` that are copies Seafile made (invisible to git): conflict copies, and numbered ones
    (``snapshot (1)``), which no ref can be called."""
    found: list[str] = []
    stack = [f"{repo_path}/refs"]
    while stack:
        directory = stack.pop()
        for entry in client.list_dir(rid, directory):
            name = entry.get("name", "")
            full = f"{directory}/{name}"
            if is_conflict_copy(name) or is_numbered_copy(name):
                found.append(full)
            if entry.get("type") == "dir":
                stack.append(full)
    return found


def payload_verify(
    remote: str, vault: Path | None, *, count: str, allow_low_disk: bool = False
) -> int:
    """Download a sample of the newest snapshot's objects and check their SHA-256."""
    from . import runreport
    from . import payload_restore
    library, base, server_url = payload_upload.payload_location(remote)
    client = payload_upload._api(lambda: payload_upload._open_client(server_url), "opening the Seafile client")
    rid = payload_upload._api(lambda: client.get_repo_id(library), f"finding library {library!r}")
    _require_room_for_history(client, rid, base[: -len("/payload")], allow_low_disk)
    history = _hashes_in_history(remote, vault, 1, want_lost=False)
    sizes, manifests = history.hashes, history.manifests
    if manifests == 0:
        raise common.SnapshotError("found no payload manifest in the newest snapshot of the remote")
    shas = sorted(sizes)
    chosen = shas if count == "all" else sorted(random.sample(shas, min(int(count), len(shas))))
    print(f"verifying {len(chosen)} of {len(shas)} object(s) of the newest snapshot ...", flush=True)
    bad: list[str] = []
    total_bytes = sum(sizes[sha] for sha in chosen)
    checked = 0
    started = last_pulse = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="grs-payload-verify-") as td:
        for index, sha in enumerate(chosen, 1):
            why = payload_restore._download_verified(
                client, rid, f"{base}/{payload_upload.object_dir(sha)}/{sha}", Path(td) / sha,
                {"size": sizes[sha], "sha256": sha}, Path(td),
            )
            (Path(td) / sha).unlink(missing_ok=True)
            if why is not None:
                bad.append(f"{sha}: {why}")
            checked += sizes[sha]
            now = time.monotonic()
            if index % 10 == 0 or index == len(chosen):
                print(f"checked [{index}/{len(chosen)}]", flush=True)
            if now - last_pulse >= payload_upload._PULSE_SECONDS:
                last_pulse = now
                print(payload_upload._progress_line(checked, total_bytes, now - started, "checked"), flush=True)
    if bad:
        shown = "\n  ".join(bad[:20])
        raise common.SnapshotError(f"{len(bad)} of {len(chosen)} sampled object(s) are damaged:\n  {shown}")
    print(f"verified {len(chosen)} object(s): every sampled object matches its SHA-256")
    payload_guards.record_verification(client, rid, base, len(chosen), len(shas))
    runreport.RUN_FACTS.update(checked=len(chosen), objects=len(shas), damaged=0)
    return 0


def history_fetch_space_problem(
    client: Any, rid: str, repo_path: str, scratch: Path, *, allow_low_disk: bool
) -> str | None:
    """A reason the remote's history would not fit in *scratch*, or ``None``.

    The history is read by fetching the remote into a scratch repository, which
    downloads every pack; a full volume stops the run mid-fetch with whatever
    git says about it.  The packs' listed sizes are what the fetch will write.
    """
    from . import remote_ops
    need = sum(
        e.get("size", 0) for e in client.list_dir(rid, f"{repo_path}/objects/pack")
        if e.get("type") == "file" and isinstance(e.get("size"), int)
    )
    try:
        free = shutil.disk_usage(scratch).free
    except OSError:
        return None
    if need + profile._FREE_SPACE_MARGIN_BYTES <= free or allow_low_disk:
        return None
    return (
        f"refusing to fetch the history: the remote's packs are {remote_ops.human_bytes(need)} and "
        f"{scratch} has {remote_ops.human_bytes(free)} free ({remote_ops.human_bytes(profile._FREE_SPACE_MARGIN_BYTES)} is "
        "kept in reserve). Point TMPDIR (TEMP on Windows) at a larger volume, or pass "
        "--allow-low-disk to try anyway"
    )


def _require_room_for_history(client: Any, rid: str, repo_path: str, allow_low_disk: bool) -> None:
    """Refuse before a command that fetches the remote's history into the temp volume.

    ``payload verify`` reads the same history as retention does and is the
    command run after something looked wrong, which is when the volume is
    least likely to have room (REVIEW.af9e9e1 T1.1).
    """
    problem = payload_upload._api(
        lambda: history_fetch_space_problem(
            client, rid, repo_path, Path(tempfile.gettempdir()), allow_low_disk=allow_low_disk
        ),
        "listing the remote's packs",
    )
    if problem:
        raise common.SnapshotError(problem)


def _grace_now(client: Any) -> float:
    """The server's ``Date`` estimate, for the age of commits (--payload-keep-days); this machine's clock without one."""
    try:
        return float(client.get_server_time())
    except Exception:
        return time.time()


def payload_gc(
    remote: str, vault: Path | None, *, delete: bool, grace_days: float, keep: int | None = None,
    accept_loss: bool = False, from_vault: bool = False, allow_low_disk: bool = False,
    allow_non_owner: bool = False, keep_days: int | None = None, accepted: list[str] | None = None,
) -> int:
    """Report, and with *delete* set aside and later delete, unreferenced payload objects.

    ``from_vault`` is for the routine report that follows a push: the history is
    read from the local vault (which a pushing run has just made equal to the
    remote's tip) instead of being downloaded again, and nothing is renamed or
    deleted.  It must not be combined with *delete*.
    """
    from . import remote_ops, runreport
    from . import placement, payload_history
    if from_vault and delete:
        raise common.SnapshotError("internal error: a vault-only history cannot back a deletion")
    if grace_days < _MIN_GRACE_DAYS:
        raise common.SnapshotError(f"the grace period must be at least {_MIN_GRACE_DAYS:g} day(s)")
    library, base, server_url = payload_upload.payload_location(remote)
    repo_path = base[: -len("/payload")]
    client = payload_upload._api(lambda: payload_upload._open_client(server_url), "opening the Seafile client")
    rid = payload_upload._api(lambda: client.get_repo_id(library), f"finding library {library!r}")

    conflicts = payload_upload._api(lambda: _refs_the_helper_cannot_see(client, rid, repo_path), "listing refs")
    if conflicts:
        raise common.SnapshotError(
            f"{len(conflicts)} ref(s) are Seafile conflict copies or numbered copies the history reader cannot "
            f"see (first: {conflicts[0]}); a snapshot reachable only from one would look "
            "unreferenced. Resolve them (keep one ref, delete the copies; git-remote-seafile doctor on the "
            "vault's URL lists every one) and run again"
        )
    partial_view = payload_guards._require_whole_history(client, rid, delete, check=not (allow_non_owner or from_vault))
    if not from_vault:
        _require_room_for_history(client, rid, repo_path, allow_low_disk)
    seen = {} if from_vault else payload_guards.read_seen_tips(client, rid, base)
    if from_vault and keep_days is not None:
        raise common.SnapshotError("internal error: a vault-only history cannot apply the age rule")
    # The age of a commit is judged on the server's clock, so its check runs before the history walk.  Every
    # delete run keeps the first-seen record (so the option, enabled later, finds its history ready); a
    # report reads it only for the age rule.
    commit_seen: dict[str, float] = {}
    seen_copies: list[str] = []
    read_now = _grace_now(client)
    age_now: float | None = None
    if keep_days is not None:
        payload_guards._require_server_clock(client, delete)
        age_now = read_now if _clock_usable(client) else None
        if age_now is None:
            print(f"Note: the server sent no usable Date, so the age rule of --payload-keep-days {keep_days} was "
                  "not applied and every snapshot is kept")
    if delete or keep_days is not None:
        commit_seen, seen_copies = payload_guards.read_commit_seen(client, rid, base, read_now)
    # Listed BEFORE the history is read: only an aside name seen here may be deleted below.
    stored: dict[str, int] = {}
    changed: dict[str, float] = {}
    aside: dict[str, int] = {}
    others = 0
    for prefix in (f"{n:02x}" for n in range(256)):
        entries = payload_upload._api(
            lambda p=prefix: client.list_dir(rid, f"{base}/objects/{p}"),
            f"listing {base}/objects/{prefix}",
        )
        for entry in entries:
            name = entry.get("name", "")
            if entry.get("type") == "dir" or not isinstance(name, str):
                others += 1
                continue
            size = entry.get("size", 0)
            size = size if isinstance(size, int) and not isinstance(size, bool) else 0
            if _ASIDE_NAME.match(name):
                aside[name] = size
            elif _COLLECTABLE_NAME.match(name):
                stored[name] = size
                stamp = entry.get("mtime")
                if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and stamp > 0:
                    changed[name] = float(stamp)
            else:
                others += 1
    history = _hashes_in_history(None if from_vault else remote, vault, keep, seen,
                                 keep_days=keep_days, commit_seen=commit_seen, age_now=age_now)
    sizes_by_hash, commits, manifests = history.hashes, history.commits, history.manifests
    referenced = set(sizes_by_hash)
    if keep is not None:
        print(f"--payload-keep {keep}: only the newest {keep} snapshot(s) of each branch and "
              f"tag count as using objects; {history.expired} older snapshot(s) become "
              f"unrestorable once their objects are deleted")
        print(payload_history.lost_paths_line(history.lost_paths))
    if keep_days is not None and age_now is not None:
        print(f"--payload-keep-days {keep_days}: a snapshot counts as using objects when it is the newest of a "
              f"branch or tag"
              + (f", among the newest {keep}" if keep is not None else "")
              + f", or at most {keep_days} day(s) old; {history.expired} older snapshot(s) become "
              "unrestorable once their objects are deleted")
        if not commit_seen:
            print(f"first run of the age rule: every commit is first seen now, so nothing is released for "
                  f"{keep_days} day(s)")
        print(payload_history.lost_paths_line(history.lost_paths))
    if history.dropped:
        print("Warning: the remote's history changed since the last --payload-delete run:\n  "
              + "\n  ".join(f"{item.ref}: {item.why}; to accept: {item.option()}" for item in history.dropped)
              + "\n  snapshots only reachable from there no longer count as using objects")
        runreport.RUN_FACTS["lost_refs"] = [{"ref": item.ref, "id": item.old} for item in history.dropped]
    print(f"history: {commits} commit(s), {manifests} distinct manifest(s), "
          f"{len(referenced)} referenced object(s)")

    # A temporary is never referenced; the grace period keeps one that a run in
    # progress is still writing.
    unused = {name for name in stored if name[:64] not in referenced or len(name) > 64}
    aside_of = {name: _ASIDE_NAME.match(name).group(1) for name in aside}      # type: ignore[union-attr]
    wanted_back = {name for name, origin in aside_of.items() if len(origin) == 64 and origin in referenced}
    missing = referenced - {name for name in stored if len(name) == 64} - {aside_of[n] for n in wanted_back}
    grace = grace_days * 86400

    def total(names: Any, sizes: dict[str, int]) -> str:
        return remote_ops.human_bytes(sum(sizes[n] for n in names))

    runs = payload_upload._api(lambda: _run_times(client, rid, base), f"listing {base}/{_RUNS_DIR}")
    estimate = float(client.get_server_time())       # for the report only; a deletion uses a run file's time
    old_aside = {n for n in aside if n not in wanted_back
                 and estimate - runs.get(n.rsplit(".gc-", 1)[1], estimate) >= grace}
    print(f"stored : {len(stored)} object(s), {total(stored, stored)} under {base}/objects")
    print(f"in use : {len(stored) - len(unused)} object(s), {total(set(stored) - unused, stored)}")
    print(f"unused : {len(unused)} object(s), {total(unused, stored)}")
    payload_guards.say_undated(unused, changed)
    print(f"set aside: {len(aside)} object(s), {total(aside, aside)}; for at least {grace_days:g} day(s) "
          f"and unused (deletable): {len(old_aside)}, {total(old_aside, aside)}")
    if wanted_back:
        print(f"  {len(wanted_back)} set-aside object(s) are in use again; a restore (0.10.10 or later) reads "
              "them where they are, and the next --payload-delete run renames them back")
    if others:
        print(f"other  : {others} entry(ies) that are not objects (left alone)")
    if missing:
        print(f"Warning: {len(missing)} object(s) named by a manifest are NOT on the server; "
              f"the snapshots that need them cannot be restored")
    print(payload_guards.verification_note(client, rid, base))

    if not delete:
        # Seed the history-rewrite fence: a report that read the *remote's*
        # history and found no baseline writes the tips it saw, so the first
        # delete run has something to compare against (ROADMAP S2).  Only
        # when none exists — rewriting an existing baseline to current tips
        # would mask a rewrite that happened since the last delete run — and
        # never on the vault-only weekly report, whose tips may be stale.
        if not seen and not from_vault and history.tips and not partial_view:
            if payload_guards.write_seen_tips(client, rid, base, history.tips):      # a failed save has warned
                print("fence baseline: recorded the ref tips this report saw (the "
                      "first --payload-delete run compares against them)")
        if unused or aside:
            print("\nnothing changed (report only); --payload-delete sets unused objects aside now "
                  "and deletes them once they have stayed aside and unused for the grace period")
        return 0
    if manifests == 0:
        raise common.SnapshotError(
            "found no payload manifest anywhere in the history, so every object would look "
            "unreferenced; refusing to set aside or delete (wrong remote, or a fetch that "
            "returned nothing?)"
        )
    if keep is None and keep_days is not None and age_now is not None and history.expired and not accept_loss:
        raise common.SnapshotError(
            f"refusing to set aside or delete: --payload-keep-days {keep_days} would make {history.expired} older "
            "snapshot(s) unrestorable; if that is intended, run again with --payload-accept-loss"
        )
    problem = _consent_problem(history.dropped, accepted or [], keep, history.expired, accept_loss)
    if problem:
        raise common.SnapshotError(problem)
    # The fence goes up before anything moves: a baseline saved after the deletes, and lost, left the next
    # run comparing against older tips, so a rewrite made since was not seen and needed no consent.
    if not payload_guards.write_seen_tips(client, rid, base, history.tips):
        raise common.SnapshotError(
            f"the record of the ref tips ({base}/{payload_guards._SEEN_NAME}) could not be saved and read back, so a later "
            "run could miss a rewritten history; nothing was set aside or deleted. Run again"
        )
    run, runs = payload_upload._api(lambda: _start_run(client, rid, base), "starting the retention run")
    now = runs[run]

    def where(name: str) -> str:
        return f"{base}/{payload_upload.object_dir(name[:64])}/{name}"

    restored = deleted = set_aside = 0
    freed = 0
    still_used: set[str] = set()      # run ids an aside name still carries
    for name in sorted(aside):
        origin, since = aside_of[name], name.rsplit(".gc-", 1)[1]
        if name in wanted_back:
            if origin not in stored and client.rename_entry(rid, where(name), origin):
                restored += 1
            else:
                still_used.add(since)
        elif since not in runs:
            # Its run file is gone, so its age is unknown: it starts again under this run.
            client.rename_entry(rid, where(name), f"{origin}.gc-{run}")
            still_used.add(run)
        elif now - runs[since] >= grace:
            if client.delete_entry(rid, where(name)):
                deleted += 1
                freed += aside[name]
            elif _listed(client, rid, where(name)):          # gone already: another run, or a writer took it back
                raise common.SnapshotError(f"the server refused to delete {name}")
        else:
            still_used.add(since)
    # Set aside what is unused and older than the grace period: a younger one may belong to a run
    # that is still working.
    for index, name in enumerate(sorted(unused), 1):
        if now - changed.get(name, now) < grace:
            continue
        if not client.rename_entry(rid, where(name), f"{name}.gc-{run}"):
            if _listed(client, rid, where(name)):
                raise common.SnapshotError(f"the server refused to set aside {name}")
            continue
        set_aside += 1
        still_used.add(run)
        if index % 100 == 0:
            print(f"set aside [{index}/{len(unused)}]", flush=True)
    if set_aside:      # the grace period counts from the last rename, not from the start of a long run
        client.upload_file(rid, f"{base}/{_RUNS_DIR}", run, b"2\n", replace=True)
    # A run file nothing carries any more.  Only an old one: a younger one may be a run in progress.
    for other, stamp in sorted(runs.items()):
        if other not in still_used and (other == run or now - stamp >= grace):
            client.delete_entry(rid, f"{base}/{_RUNS_DIR}/{other}")
    payload_guards.write_commit_seen(client, rid, base, commit_seen, history.reachable, read_now, seen_copies)
    swept = placement.sweep_probe_debris(client, rid, f"{base}/objects")
    if swept:
        print(f"removed {swept} file(s) a killed link probe left in {base}/objects")
    if restored:
        print(f"renamed back {restored} set-aside object(s) that are in use again")
    print(f"set aside {set_aside} unused object(s); deleted {deleted} object(s), "
          f"{remote_ops.human_bytes(freed)}; quota is released at once, disk after the library's history "
          f"expires and the server's GC runs")
    return 0


def payload_command(args: argparse.Namespace) -> int | None:
    """Run a payload sub-command (verify, retention); ``None`` for a snapshot run."""
    vault = vault_store.expand_path(args.vault) if args.vault else None
    if args.payload_verify is not None:
        return payload_verify(
            args.remote, vault, count=args.payload_verify, allow_low_disk=args.allow_low_disk
        )
    if args.payload_gc:
        return payload_gc(
            args.remote, vault, delete=args.payload_delete,
            grace_days=args.payload_grace_days, keep=args.payload_keep, keep_days=args.payload_keep_days,
            accept_loss=args.payload_accept_loss, accepted=args.payload_accept_rewrite,
            allow_low_disk=args.allow_low_disk,
            allow_non_owner=args.payload_allow_non_owner,
        )
    return None
