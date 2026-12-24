from __future__ import annotations

import shlex

import argparse
import hashlib
import json
import os
import random
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, NamedTuple

from .. import fence2
from ..refs import is_conflict_copy, is_numbered_copy
from . import common
from . import gitrun
from . import profile
from . import payload_guards
from . import payload_manifest
from . import payload_upload
from . import vault_store


# -- Payload retention (0.12) ---------------------------------------------------
#
# A snapshot run never deletes an object, and neither does this command: it takes
# unused objects out of use through the repository's log, in one entry, and `gc`
# deletes the files a month later (3.4 and 3.6 of DESIGN_0.12_REDESIGN.md).  It is
# built around the one way it could lose data: an object that *looks* unreferenced
# because the reader did not see every manifest that names it, or because a run that
# is about to name it has not pushed yet.
#
# 1. **One entry, checked against its parent.**  The new index, the *removed* list
#    and the *replaced* list are written and read back before the entry that names
#    them.  If the parent's refs, indexes or lost record differ from what the run
#    read, a push landed meanwhile: it stops and says to run again.
# 2. **A month.**  Nothing is deleted by this command.  A retired name is still on
#    the server, so a restore (and a writer's recovery) can use it.
# 3. **Every manifest.**  It reads the manifest of every commit reachable from
#    every ref of the remote -- and of the local vault, whose un-pushed snapshots
#    may name objects already uploaded.  A manifest it cannot read, or whose
#    format it does not know, stops it.
# 4. **No refs it cannot see.**  A conflict copy or numbered copy of a ref would
#    hide a snapshot, so their presence stops it.
# 5. **Only listed names.**  An upload no index lists is a run still working, or a
#    killed one's; it is left alone (`gc`'s sweep takes it below the floor).
#
_OBJECT_NAME = re.compile(r"^[0-9a-f]{64}$")


#: ``<ref>=<id>`` as a refusal prints it (``--payload-accept-rewrite``).
_ACCEPT_VALUE = re.compile(r"^(refs/.+)=([0-9a-f]{12,64})$")


def _set_aside_record(client: Any, rid: str, repo_path: str, retired: "tuple[Any, ...]") -> "str | None":
    """The name of a record of what a cleanup saw that ``repair`` set aside as damaged, if the log still holds one."""
    from git_remote_seafile import lists2
    for item in retired:
        if item.kind == "damaged":
            for name in lists2.read_list(client, rid, repo_path, item.name, item.sha256):
                if name.startswith(f"{lists2.FOLDER}/seen-"):
                    return name
    return None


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
    return ("refusing to take anything out of use: " + "; ".join(problems)
            + ". Objects that only those snapshots need would otherwise be taken out of use"
            + "".join(f"\n  {item.option()}    ({item.why})" for item in unnamed))


def add_payload_gc_arguments(parser: Any) -> None:
    parser.add_argument(
        "--payload-delete",
        action="store_true",
        help="with payload gc: act. Unreferenced objects are taken out of use through the repository's log; "
        "`gc` deletes them a month later",
    )
    parser.add_argument(
        "--payload-keep",
        type=int,
        default=None,
        metavar="N",
        help="with payload gc: count only the newest N snapshots of each branch and tag "
        "as using objects. Objects only older snapshots need become unused and, with "
        "--payload-delete, are taken out of use and deleted a month later -- those older snapshots can "
        "then no longer be restored. Default: keep every snapshot",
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
        if args.payload_keep is not None and args.payload_keep < 1:
            problems.append("--payload-keep must be at least 1")
        if args.payload_delete and not args.vault:
            problems.append(
                "--payload-delete needs --vault <the long-lived vault>: a snapshot that is "
                "only in a vault and was never pushed would look unreferenced"
            )
        if not args.payload_delete:
            for flag, value in (("--payload-accept-loss", args.payload_accept_loss),
                                ("--payload-accept-rewrite", args.payload_accept_rewrite)):
                if value:
                    problems.append(f"{flag} only applies to payload gc --payload-delete")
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


def _name_the_refs(repo: Path, remote: str, refs: "list[str]") -> "tuple[str, dict[str, str]]":
    """Configure the scratch *repo* to fetch exactly *refs*, each into a numbered local ref, and say which number is which.

    The log's own names, not a glob: a ref outside ``refs/heads`` and ``refs/tags`` holds large files too, and two names that
    differ in case only cannot both be files on Windows or macOS (W310, W317).  Written to the config, so no name goes on a
    command line."""
    def quoted(text: str) -> str:
        return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'

    lines = ['[remote "grs-history"]', f"\turl = {quoted(remote)}"]
    lines += [f"\tfetch = {quoted(f'+{ref}:refs/remotes/remote/{n}')}" for n, ref in enumerate(refs)]
    with (repo / "config").open("ab") as config:
        config.write(("\n".join(lines) + "\n").encode("utf-8", "surrogateescape"))
    return "grs-history", {f"refs/remotes/remote/{n}": ref for n, ref in enumerate(refs)}


def _hashes_in_history(
    remote: str | None, vault: Path | None, keep: int | None = None,
    seen: dict[str, str] | None = None, want_lost: bool = True, newest: bool = False,
    wanted: "dict[str, str] | None" = None,
) -> _History:
    """Every payload object referenced from every ref of *remote* and, when given, of
    the local *vault* (which must be one).  *wanted* is the refs of the log the caller read; ``None`` is a repository in the
    old format, which has no log, so its branches and tags are asked for.  *seen* is the ref tips the last
    --payload-delete run saw: any that the remote no longer contains are reported.
    With ``remote=None`` only the vault is read: nothing is downloaded.  ``newest``
    (with ``keep=1``) asks what the newest snapshots need, not what to keep: a vault
    branch that is only behind the remote's is left out, since the remote's retention
    may rightly have removed what its old tip needed."""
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
        repo = (vault / ".git") if in_place and vault is not None else payload_history._scratch_history_repo(td, vault)
        named: "dict[str, str]" = {}
        if remote is not None and wanted != {}:
            source, specs_of = remote, ["+refs/heads/*:refs/remotes/remote/*", "+refs/tags/*:refs/remotes/remote-tags/*"]
            if wanted is not None:
                source, named = _name_the_refs(repo, remote, sorted(wanted))
                specs_of = []
            # What is deleted is decided from this fetch, so the helper must not
            # advertise a subset of the refs: a ref it can only warn about and
            # skip makes that branch's objects look unreferenced.
            previous = os.environ.get("SEAFILE_STRICT_REFS")
            os.environ["SEAFILE_STRICT_REFS"] = "1"
            try:
                gitrun.git(
                    repo, None,
                    # --no-prune-tags: a user's fetch.pruneTags adds refs/tags/* to a fetch of a named remote (W310).
                    ["fetch", "-q", "--no-tags", "--no-prune-tags", source, *specs_of],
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
            if wanted is not None:
                if name in named:          # reading the vault alone lists the vault's own refs, which are none of the log's
                    tips[named[name]] = oid
            elif name.startswith("refs/remotes/remote-tags/"):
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
        if keep is None:
            commits = everything_list
        else:
            # Ids, not names: a name Python cannot encode (the C locale) never goes on a command line.
            refs = gitrun.git(repo, None, ["for-each-ref", "--format=%(objectname)"], cwd=Path(td)).stdout.split()
            if newest and remote is not None and vault is not None and tips:
                mine = gitrun.git(repo, None, ["for-each-ref", "--format=%(objectname)", "refs/remotes/local/"], cwd=Path(td)).stdout.split()
                theirs = set(tips.values())
                on_remote = set(gitrun.git(repo, None, ["rev-list", "--stdin"], cwd=Path(td), stdin="".join(f"{oid}\n" for oid in sorted(theirs))).stdout.split())
                behind = {oid for oid in mine if oid in on_remote and oid not in theirs}
                refs = [ref for ref in refs if ref not in behind]
            kept: set[str] = set()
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
            return _History({}, 0, 0, tips, dropped, expired, lost)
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
        return _History(hashes, len(commits), len(blobs), tips, dropped, expired, lost)


def _refs_the_helper_cannot_see(client: Any, rid: str, repo_path: str) -> list[str]:
    """Names under ``refs/`` that are copies Seafile made (invisible to git): conflict copies, and numbered ones
    (``snapshot (1)``), which no ref can be called."""
    found: list[str] = []
    stack = [f"{repo_path}/refs"]
    while stack:
        directory = stack.pop()
        for entry in client.list_dir(rid, directory, fresh=True):
            name = entry.get("name", "")
            full = f"{directory}/{name}"
            if (is_conflict_copy(name) or is_numbered_copy(name)) and not fence2.is_marker(name):          # the fence's own marker is one on purpose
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
    from git_remote_seafile import repolog
    head = payload_upload._api(lambda: repolog.read_head(client, rid, base[: -len("/payload")]), "reading the repository's log")
    wanted = None if head is None or head.seq < 0 else head.state.refs
    history = _hashes_in_history(remote, vault, 1, want_lost=False, newest=True, wanted=wanted)
    sizes, manifests = history.hashes, history.manifests
    if manifests == 0:
        raise common.SnapshotError("found no payload manifest in the newest snapshot of the remote")
    shas = sorted(sizes)
    chosen = shas if count == "all" else sorted(random.sample(shas, min(int(count), len(shas))))
    print(f"verifying {len(chosen)} of {len(shas)} object(s) of the newest snapshot ...", flush=True)
    note = payload_guards.lost_note(client, rid, base)
    if note:
        print(note, flush=True)
    bad: list[str] = []
    total_bytes = sum(sizes[sha] for sha in chosen)
    checked = 0
    started = last_pulse = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="grs-payload-verify-") as td:
        for index, sha in enumerate(chosen, 1):
            why = payload_restore._download_verified(
                client, rid, payload_restore.candidate_paths(client, rid, base, sha), Path(td) / sha,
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
        raise common.SnapshotError(f"{len(bad)} of {len(chosen)} sampled object(s) are damaged:\n  {shown}\n"
                                   f"If the source still has these files, delete each object under {base} in the web interface (its name is the hash), "
                                   "then take a new snapshot: it uploads them again.")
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
    from git_remote_seafile import repolog
    head = repolog.read_head(client, rid, repo_path)
    if head is not None and head.seq >= 0:
        need = sum(p.size for p in head.state.packs)          # format 2: the packs the log names (objects/pack holds only a placeholder)
    else:
        need = sum(
            e.get("size", 0) for e in client.list_dir(rid, f"{repo_path}/objects/pack", fresh=True)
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


def payload_gc(
    remote: str, vault: Path | None, *, delete: bool, keep: int | None = None,
    accept_loss: bool = False, from_vault: bool = False, allow_low_disk: bool = False,
    accepted: list[str] | None = None,
) -> int:
    """Report, and with *delete* set aside and later delete, unreferenced payload objects.

    ``from_vault`` is for the routine report that follows a push: the history is
    read from the local vault (which a pushing run has just made equal to the
    remote's tip) instead of being downloaded again, and nothing is renamed or
    deleted.  It must not be combined with *delete*.
    """
    from . import remote_ops, runreport
    from . import payload_history
    if from_vault and delete:
        raise common.SnapshotError("internal error: a vault-only history cannot back a deletion")
    library, base, server_url = payload_upload.payload_location(remote)
    repo_path = base[: -len("/payload")]
    client = payload_upload._api(lambda: payload_upload._open_client(server_url), "opening the Seafile client")
    rid = payload_upload._api(lambda: client.get_repo_id(library), f"finding library {library!r}")

    conflicts = payload_upload._api(lambda: _refs_the_helper_cannot_see(client, rid, repo_path), "listing refs")
    if conflicts:
        raise common.SnapshotError(
            f"{len(conflicts)} ref(s) are Seafile conflict copies or numbered copies the history reader cannot "
            f"see ({', '.join(conflicts[:5])}); a snapshot reachable only from one would look "
            "unreferenced. Something wrote files under refs/ (an older version of this tool, or the web interface): run "
            "'git-remote-seafile upgrade <url>', which takes in what an older version wrote, or delete the copies in the web "
            "interface once you know none of them holds a snapshot you want, and run again"
        )
    payload_guards._require_whole_history(client, rid, delete, check=not from_vault)
    if not from_vault:
        _require_room_for_history(client, rid, repo_path, allow_low_disk)
    from dataclasses import replace

    from git_remote_seafile import lists2, payload2, repolog
    head = payload_upload._api(lambda: repolog.writer_head(client, rid, repo_path), "reading the repository's log")
    if head is None or head.seq < 0:
        raise common.SnapshotError(
            "this vault's repository is not in the 0.12 format, so its large files are not cleaned up through the log: run "
            "'git-remote-seafile upgrade <url>' once (after updating every machine that uses it)"
        )
    state = head.state
    strays = payload_upload._api(lambda: fence2.strays(client, rid, repo_path, state.taken_in), "looking for what an older version wrote")
    if strays:
        raise common.SnapshotError(
            f"an older version of git-remote-seafile wrote into this repository ({', '.join(strays[:3])}); a snapshot reachable only from there would look "
            "unreferenced: run 'git-remote-seafile upgrade <url>' to take it in, then run again"
        )
    recorded = payload_upload._api(lambda: lists2.read_seen(client, rid, repo_path, state.seen),
                                   "reading what the last cleanup saw (if it cannot be read, 'git-remote-seafile repair <url>' sets it aside)")
    unknown_record = None if from_vault or state.seen is not None else payload_upload._api(
        lambda: _set_aside_record(client, rid, repo_path, state.retired), "looking for a record of an earlier cleanup that was set aside")
    seen = {} if from_vault else recorded
    if not from_vault and state.seen is None and not unknown_record:
        print("Note: there is no record of the branches and tags from an earlier delete run. Expected the first time; otherwise a branch or tag deleted or rewritten "
              "since the last one cannot be noticed.")
    listing = payload_upload._api(
        lambda: payload2.read_listing(client, rid, repo_path, state.indexes), "reading the large-file indexes")
    # What the folders hold now: a listed name whose file is gone or the wrong size is damage, not storage.
    stored: dict[str, int] = {}
    unnamed = 0
    named = {name for names in listing.names.values() for name in names}
    for prefix in (f"{n:02x}" for n in range(256)):
        entries = payload_upload._api(
            lambda p=prefix: client.list_dir(rid, f"{repo_path}/{payload2.FOLDER}/{p}", fresh=True),
            f"listing {repo_path}/{payload2.FOLDER}/{prefix}",
        )
        for entry in entries:
            name = entry.get("name", "")
            if entry.get("type") == "dir" or not isinstance(name, str):
                continue
            size = entry.get("size", 0)
            if name in named:
                stored[name] = size if isinstance(size, int) and not isinstance(size, bool) else 0
            else:
                unnamed += 1
    history = _hashes_in_history(None if from_vault else remote, vault, keep, seen, wanted=state.refs)
    # The refs could have gone A -> B -> A around the fetch. Checking only the parent at commit misses B.
    if delete and history.tips != state.refs:
        raise common.SnapshotError("the history fetched for cleanup differs from the repository's starting refs. Nothing was taken out of use. Run again")
    sizes_by_hash, commits, manifests = history.hashes, history.commits, history.manifests
    referenced = set(sizes_by_hash)
    if keep is not None:
        print(f"--payload-keep {keep}: only the newest {keep} snapshot(s) of each branch and "
              f"tag count as using objects; {history.expired} older snapshot(s) become "
              f"unrestorable once their objects are deleted")
        print(payload_history.lost_paths_line(history.lost_paths))
    if history.dropped:
        print("Warning: the remote's history changed since the last --payload-delete run:\n  "
              + "\n  ".join(f"{item.ref}: {item.why}; to accept: {item.option()}" for item in history.dropped)
              + "\n  snapshots only reachable from there no longer count as using objects")
        runreport.RUN_FACTS["lost_refs"] = [{"ref": item.ref, "id": item.old} for item in history.dropped]
    if unknown_record:          # "not known" is not "nothing seen": a branch deleted since that cleanup cannot be noticed, so a person says go on (class D)
        history.dropped.append(_LostRef("refs/cleanup-record", hashlib.sha256(unknown_record.encode("utf-8")).hexdigest(),
                                        "the record of what the last cleanup saw could not be read and was set aside: a branch or tag deleted since then cannot be noticed"))
        print("Warning: " + history.dropped[-1].why + f"; to accept: {history.dropped[-1].option()}")
    print(f"history: {commits} commit(s), {manifests} distinct manifest(s), "
          f"{len(referenced)} referenced object(s)")

    unused = {name for name in stored if payload2.parse_name(name) and payload2.parse_name(name)[0] not in referenced}   # type: ignore[index]
    # A name the listing does not show is "gone" only for the report.  It is dropped from the index only when nothing references its hash: a
    # stale or short listing (or a 404 read as empty) must never take a referenced object out of its index (class D).
    gone = {name for name in named if name not in stored}
    gone_unused = {name for name in gone if payload2.parse_name(name)[0] not in referenced}      # type: ignore[index]
    gone_used = gone - gone_unused
    held_hashes = {payload2.parse_name(name)[0] for name in stored if payload2.parse_name(name)}   # type: ignore[index]
    missing = referenced - held_hashes - set(state.lost)

    def total(names: Any) -> str:
        return remote_ops.human_bytes(sum(stored[n] for n in names))

    print(f"stored : {len(stored)} object(s), {total(stored)} under {repo_path}/{payload2.FOLDER}")
    print(f"in use : {len(stored) - len(unused)} object(s), {total(set(stored) - unused)}")
    print(f"unused : {len(unused)} object(s), {total(unused)}")
    if gone_unused:
        print(f"{len(gone_unused)} object(s) the index lists are not on the server and no snapshot needs them; --payload-delete drops them from the index")
    if gone_used:
        print(f"Warning: {len(gone_used)} object(s) the index lists are not on the server, and snapshots need them (first: {sorted(gone_used)[0][:20]}...); "
              "they stay listed, so a restore tries them; run 'git seafile-snapshot payload verify' and take a new snapshot")
    if unnamed:
        print(f"unnamed: {unnamed} upload(s) that no index lists (a killed run's); `gc` sweeps them once they are old enough")
    if missing:
        print(f"Warning: {len(missing)} object(s) named by a manifest are NOT on the server; "
              f"the snapshots that need them cannot be restored")
    needed_now = missing and missing & set(_hashes_in_history(None if from_vault else remote, vault, keep=1, want_lost=False, newest=True, wanted=state.refs).hashes)
    if needed_now:
        print(f"Warning: the newest snapshot of a branch needs {len(needed_now)} of them")
    print(payload_guards.verification_note(client, rid, base))
    note = payload_guards.lost_note(client, rid, base)
    if note:
        print(note)

    if not delete:
        if unused:
            print("\nnothing changed (report only); --payload-delete takes unused objects out of use now "
                  "and `gc` deletes them a month later")
        return runreport.EXIT_WARNINGS if needed_now else 0          # the newest backup cannot be restored whole
    if manifests == 0:
        raise common.SnapshotError(
            "found no payload manifest anywhere in the history, so every object would look "
            "unreferenced; refusing to take any out of use (wrong remote, or a fetch that "
            "returned nothing?)"
        )
    problem = _consent_problem(history.dropped, accepted or [], keep, history.expired, accept_loss)
    if problem:
        raise common.SnapshotError(problem)
    from . import placement
    debris = placement.sweep_probe_debris(client, rid, f"{repo_path}/{payload2.FOLDER}")
    if debris:
        print(f"removed {debris} file(s) a killed link probe left")
    if not unused and not gone_unused and recorded == history.tips:
        print("nothing to take out of use")
        return runreport.EXIT_WARNINGS if needed_now else 0          # the newest backup cannot be restored whole
    start = head.top + 1
    keep_names = sorted(named - unused - gone_unused)
    # A name the listing does not show goes the same way, a month's wait and all: were the listing short, the file would be there, and dropped from the index it was swept as named by nothing (W377).
    retire_paths = sorted(f"{payload2.FOLDER}/{n[:2]}/{n}" for n in unused | gone_unused)
    old_indexes = [f"{lists2.FOLDER}/{listed.name}" for listed in state.indexes]
    new_seen = state.seen
    if recorded != history.tips:
        new_seen = payload_upload._api(lambda: lists2.write_seen(client, rid, repo_path, start, history.tips), "writing what this cleanup saw")
        if state.seen:
            old_indexes.append(f"{lists2.FOLDER}/{state.seen.name}")
    # Written and read back before the entry that names them (3.6).
    new_indexes = payload_upload._api(
        lambda: payload2.write_indexes(client, rid, repo_path, start, keep_names), "writing the new index")
    removed = payload_upload._api(
        lambda: lists2.write_lists(client, rid, repo_path, "removed", start, retire_paths),
        "writing the list of objects taken out of use")
    replaced = payload_upload._api(
        lambda: lists2.write_lists(client, rid, repo_path, "replaced", start, old_indexes),
        "writing the list of replaced indexes")

    def change(parent: "repolog.State | None", seq: int) -> "repolog.State":
        if parent is None or parent.refs != state.refs or parent.indexes != state.indexes or parent.seen != state.seen or parent.lost != state.lost:
            raise _Changed()
        retired = parent.retired + lists2.retired(removed, "removed", seq) + lists2.retired(replaced, "replaced", seq)
        return replace(parent, indexes=tuple(new_indexes), retired=retired, seen=new_seen)

    try:
        repolog.commit(client, rid, repo_path, change, started_from=repolog.start_of(head))
    except _Changed:
        raise common.SnapshotError(
            "the repository changed while the cleanup was working out what is unused (a push landed); nothing was taken out of use. Run again"
        ) from None
    except repolog.OutcomeUnknown as exc:
        raise common.SnapshotError(f"{exc}; nothing is deleted until a later `gc` reads which") from None
    except repolog.LogError as exc:          # a newer repository, a floor that rose, a log put back: the cleanup stops and says so (round 10, R10-7)
        raise common.SnapshotError(f"{exc}; nothing was taken out of use") from None
    print(f"took {len(unused)} unused object(s), {total(unused)}, out of use; `gc` deletes them a month later "
          f"(quota is released then, disk after the library's history expires and the server's GC runs)")
    print("Note: --vault protects only the snapshots of this machine that were not pushed; another machine's unpushed snapshots are not seen here "
          "(their large files stay for those 30 days, and a later push uploads again what is gone)")
    return runreport.EXIT_WARNINGS if needed_now else 0


class _Changed(Exception):
    """The repository moved under a cleanup that had decided from its older state."""


def payload_command(args: argparse.Namespace) -> int | None:
    """Run a payload sub-command (verify, retention); ``None`` for a snapshot run."""
    vault = vault_store.expand_path(args.vault) if args.vault else None
    if args.payload_verify is not None:
        return payload_verify(
            args.remote, vault, count=args.payload_verify, allow_low_disk=args.allow_low_disk
        )
    if args.payload_gc:
        return payload_gc(
            args.remote, vault, delete=args.payload_delete, keep=args.payload_keep,
            accept_loss=args.payload_accept_loss, accepted=args.payload_accept_rewrite,
            allow_low_disk=args.allow_low_disk,
        )
    return None
