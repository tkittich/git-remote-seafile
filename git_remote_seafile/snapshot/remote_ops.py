"""The remote of a vault: whether it is the right one, pushing a snapshot to it, and what was last pushed."""

from __future__ import annotations

from . import payload_upload
from ..url import with_url

import subprocess
import sys
from pathlib import Path

from . import common
from . import gitrun
from . import branches
from . import payload_guards


def source_remote_urls(source: Path) -> list[tuple[str, str]]:
    """``(remote_name, url)`` for every URL the source repository can push to.

    Read with ``--local``: a global ``insteadOf`` or a credential helper is not
    what the user means by "my code remote", and a repository that is not a git
    repository at all simply has no remotes.
    """
    said = gitrun.ask_repository(source, ["config", "--local", "--includes", "--get-regexp", r"^remote\..*\.(url|pushurl)$"], no=(1,)) or ""
    found: list[tuple[str, str]] = []
    for line in said.replace("\r\n", "\n").split("\n"):
        key, _, value = line.partition(" ")
        value = value.strip()
        if not value or not key.startswith("remote."):
            continue
        name = key[len("remote.") :].rsplit(".", 1)[0]
        found.append((name, value))
    return found


def normalise_remote(url: str) -> str:
    """Reduce a remote URL to something two spellings of it agree on.

    Deliberately loose.  A trailing slash, a trailing ``.git`` and the case of
    the scheme are all things that differ between two spellings of one remote,
    and the two error directions are not symmetric: a false *match* produces a
    clear message plus an override flag, while a false *miss* publishes the
    secrets.  So it errs towards matching.
    """
    text = url.strip().rstrip("/")
    if text.lower().endswith(".git"):
        text = text[:-4]
    scheme, sep, rest = text.partition("://")
    if sep:
        text = f"{scheme.lower()}://{rest}"
    return text.rstrip("/").lower()


def _place(url: str) -> "tuple[str, str, str] | None":
    """``(server, library, path)`` of a ``seafile://`` URL as the helper reads it, or ``None``.

    The helper reads many spellings as one place (a bare library with the default path, a ``:443``,
    a ``%20``, a doubled slash, a ``?query``): comparing strings let ``seafile://lib`` and
    ``seafile://lib/git-repo`` through, and the vault, ``.env`` included, was pushed to the code
    remote (review c305b0a, fable-S3-1).  Anything that does not parse is compared as a string.
    """
    try:
        from git_remote_seafile.url import parse_seafile_url

        parsed = parse_seafile_url(url.split("?", 1)[0].split("#", 1)[0])
    except Exception:
        return None
    return (str(parsed.server_url or "").lower().rstrip("/"), parsed.library_name.lower(),
            parsed.repo_path.rstrip("/").lower())


def same_place(a: str, b: str) -> bool:
    """True when two remote URLs may be one place; errs towards "yes" (a missing server counts as any)."""
    if normalise_remote(a) == normalise_remote(b):
        return True
    place_a, place_b = _place(a), _place(b)
    if place_a is None or place_b is None:
        return False
    (server_a, lib_a, path_a), (server_b, lib_b, path_b) = place_a, place_b
    if server_a and server_b and server_a != server_b:
        return False
    return lib_a == lib_b and path_a == path_b


#: Set by ``--restore`` in the clone it leaves in the restored folder.
_RESTORED_MARK = "seafilesnapshot.restored"


def nothing_at(remote: str) -> str:
    """What is said of an address with no branch or tag, which is what a mistyped one looks like."""
    return (f"nothing is at {remote}: there is no repository there, or an empty one. Check the library and the path for a typing "
            "mistake; `git seafile-snapshot status`, run in the source folder, shows the address its vault pushes to")


def is_restored_snapshot(source: Path) -> bool:
    """True when the source's own ``.git`` is the clone ``--restore`` made: marked, or (restored by an
    older version) its commit holds the tool's own folder."""
    if not (source / ".git").is_dir():
        return False
    return any(
        gitrun._run(["git", "-C", str(source), *args], stdout=subprocess.DEVNULL,
             stderr=subprocess.DEVNULL).returncode == 0
        for args in (("config", "--local", "--get", _RESTORED_MARK),
                     ("cat-file", "-e", f"HEAD:{payload_upload.PAYLOAD_RESERVED_DIR}")))


def check_remote_is_not_a_code_remote(source: Path, remote: str) -> None:
    """Refuse to push the vault to a remote the source repository already uses.

    A separate *local* repository keeps the snapshot out of the code
    repository's object database.  It does **not** keep it off the code remote's
    *server*: point the vault at the same library and one push publishes
    ``.env``, keys and everything else the code repository is careful to
    exclude.  Nothing else in the design prevents that -- this check is the only
    thing standing between "a separate repository" and "the same backup".
    """
    for name, url in source_remote_urls(source):
        if not same_place(url, remote):
            continue
        if is_restored_snapshot(source):
            raise common.SnapshotError(
                f"refusing to push the vault to '{remote}': {source} is a restored snapshot, and its "
                f".git is the copy of the vault that a restore made.\n"
                f"To go on backing up this folder, move that .git folder somewhere outside it and run "
                f"the snapshot again. The earlier snapshots on the remote stay. "
                "Give every --exclude and other option of the backup again on that run: a restored folder knows none of them."
            )
        raise common.SnapshotError(
            f"refusing to push the vault to '{remote}': that is the same place "
            f"as the source repository's '{name}' remote.\n"
            f"A snapshot contains the files .gitignore keeps *out* of the code "
            f"repository -- .env, keys, credentials -- so pushing it there "
            f"would publish them.\n"
            f"Point the vault at a different library."
        )


def diff_stat(git_dir: Path, work_tree: Path, parent: str, tree: str) -> str:
    proc = gitrun.git(
        git_dir,
        work_tree,
        ["diff", "--stat", "--stat-count=35", "--no-color", parent, tree],
        cwd=work_tree,
        check=False,
    )
    if proc.returncode != 0:          # a report, after the snapshot is taken: it is said, not fatal
        return f"(the summary of changes could not be made: {(proc.stderr or '').strip()})"
    return proc.stdout.rstrip()


def human_bytes(n: float) -> str:
    """``1536`` as ``1.5 KiB``: the divisor is 1024, so the label says so.

    The only byte formatter in the tool.  A copy of ``git_remote_seafile.units.
    format_bytes`` (this file must run without the package installed);
    ``tests/test_message_style.py`` fails if the two differ.

    It used to print the same numbers as KB/MB/GB while the staging heartbeat
    said GiB, so one run showed ``292.4 GB`` and ``9 GiB`` for the same kind of
    quantity.
    """
    value = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{n} B"


_PUSHED_KEY = "snapshot.pushed"


def remember_pushed_tip(git_dir: Path, work_tree: Path, branch: str, tip: str, remote: str = "") -> None:
    """Record, in the vault, the snapshot the remote last held after one of *our* pushes.

    ``status`` never contacts the remote, so this is what lets it say whether
    the newest snapshot has left this machine.  Only a successful push (or a
    remote already at our tip) writes it; a failed write is not worth failing a
    backup for.  The remote is part of the record: a vault pointed at another server has pushed nothing to it
    (review c305b0a, fable-S3-3).
    """
    value = f"{branch} {tip} {remote}" if remote else f"{branch} {tip}"
    if gitrun.git(git_dir, work_tree, ["config", _PUSHED_KEY, value], cwd=work_tree, check=False).returncode != 0:
        print("Warning: the push could not be recorded in this vault's configuration, so a branch deleted on the remote may not be noticed", file=sys.stderr, flush=True)


def recorded_pushed_tip(git_dir: Path, work_tree: Path, branch: str, remote: str | None = None) -> str | None:
    """The tip recorded by :func:`remember_pushed_tip` for *branch*, or ``None``."""
    name, _sep, rest = gitrun.config_said(git_dir, work_tree, ["--get", _PUSHED_KEY], cwd=work_tree).strip().partition(" ")
    tip, _sep, recorded_remote = rest.partition(" ")
    if remote and recorded_remote and recorded_remote != remote:
        return None  # an old two-field record keeps its meaning; one for another remote is not this remote's
    return tip if name == branch and tip else None


_KEPT_KEY = "seafilesnapshot.keptpushed"


def kept_not_sent(git_dir: Path, work_tree: Path, remote: str, branch: str) -> "list[tuple[str, str]]":
    """``(name, tip)`` of the branches this vault set aside and has no record of having sent to *remote*."""
    refs = gitrun.git(git_dir, work_tree, ["for-each-ref", "--format=%(refname:strip=2) %(objectname)", f"refs/heads/{branch}-kept-*"], cwd=work_tree).stdout
    sent = set(gitrun.config_said(git_dir, work_tree, ["--get-all", _KEPT_KEY], cwd=work_tree).split("\n"))
    pairs = [(name, tip) for name, _sep, tip in (line.partition(" ") for line in refs.split("\n") if line)]
    return [(name, tip) for name, tip in pairs if f"{name} {tip} {remote}" not in sent]          # sent once: if somebody deleted it on the remote since, that was meant


def push_kept_branches(git_dir: Path, work_tree: Path, remote: str, branch: str) -> bool:
    """Push the branches this vault set aside (``<branch>-kept-<id>``) that have not gone to *remote* yet, each with its large files listed, so that no machine's cleanup takes them.
    ``False`` when one could not be sent: it stays in the vault and the next run tries again."""
    ok = True
    for name, tip in kept_not_sent(git_dir, work_tree, remote, branch):
        record = f"{name} {tip} {remote}"
        print(f"pushing the set-aside branch {name} to {remote} ...")
        try:
            on_remote = branches.current_tip(git_dir, work_tree, branch)
            named = payload_upload.manifest_of(git_dir, work_tree, tip)
            # Only what the source still holds as it was can be asked of the source; anything else that is nowhere is recorded lost, so that the branch goes (as for any older snapshot).
            manifest = None if named is None else {"files": [i for i in named["files"] if payload_upload._unchanged(work_tree, i["path"], i["size"], i["mtime_ns"])]}
            try:          # the uploads too: what is kept of a branch that failed is not the next one's (check of W764)
                pushed = payload_upload.verify_payload_before_push(git_dir, work_tree, remote, on_remote, tip, manifest)
                proc = gitrun.git(git_dir, work_tree, ["push", *payload_upload.push_options(), remote, f"refs/heads/{name}:refs/heads/{name}"],
                                  cwd=work_tree, check=False, status=f"pushing {name}", live_stderr=True, stall_limit=None)
            finally:
                payload_upload.end_of_push(remote)
            if proc.returncode != 0:
                sys.stdout.write(proc.stdout or "")
                raise common.SnapshotError(f"git push exited {proc.returncode}")
        except common.package_errors() as exc:
            print(f"Warning: the set-aside branch {name} was not sent ({with_url(str(exc), remote)}); it is only in this vault, and the next run tries again", file=sys.stderr, flush=True)
            ok = False
            continue
        try:
            payload_upload.verify_payload_after_push(work_tree, remote, manifest, pushed)
        except common.SnapshotError as exc:
            print(f"Warning: on the set-aside branch {name}: {with_url(str(exc), remote)}", file=sys.stderr, flush=True)
            ok = False
            if not isinstance(exc, payload_upload.RecordedLost):          # anything else is asked again by the next run
                continue
        if gitrun.git(git_dir, work_tree, ["config", "--add", _KEPT_KEY, record], cwd=work_tree, check=False).returncode != 0:
            print(f"Warning: the set-aside branch {name} was sent, and this vault could not record it: the next run sends it again, also when it was deleted on the server since", file=sys.stderr, flush=True)
    return ok


class NotWhole(common.SnapshotError):
    """The push landed, and the files it needs are missing or could not be asked for.  Not a failed push: nothing is rolled back."""


def require_whole(remote: str) -> None:
    """Raise unless the files the repository's log names are on the server.  The remote's ref at this run's commit is not that: after a library was put back while the push ran, the
    push is refused and the ref is there all the same (two-writer sweep 2026-12-26).  A remote that is no Seafile address has no such log."""
    if not remote.startswith("seafile:"):
        return
    try:
        gone = payload_upload.open_repository(remote).missing()
    except common.SnapshotError as exc:
        raise NotWhole(f"{remote} names this snapshot, but whether its files are on the server could not be checked ({exc}). Run the snapshot again") from None
    if gone:
        raise NotWhole(f"{remote} names this snapshot, but {gone}, which holds part of it, is not on the server (a library restore, or a deletion): it is NOT safely stored. "
                                   f"In the vault, run: git-remote-seafile repair {remote} -- then run the snapshot again")


def push_snapshot(
    git_dir: Path,
    work_tree: Path,
    remote: str,
    branch: str,
    commit: str,
    tree: str,
    base: str | None,
    message: str,
) -> None:
    """Push the snapshot, re-parenting once if the remote moved under us.

    Two machines snapshotting the same vault can race between this run's fetch
    and its push; the helper rejects the loser with a non-fast-forward.  Since
    a snapshot is just a tree, the loser re-commits that tree on top of the new
    remote tip and pushes again -- no data is lost and the chain stays linear.
    Whether the remote actually moved is decided by *fetching the tip again*,
    not by matching words in git's output: the rejection text is
    locale-dependent, and any other failure deserves the same check.

    On any failure the local branch is rolled back to what the remote actually
    has, so the vault never claims a snapshot the remote never took.  That
    rollback is also what makes a plain re-run the correct remedy: the next
    run fetches the true tip and appends to it.  It runs even when the retry
    itself fails -- a fetch dying mid-retry is no reason to leave the branch
    advanced past a commit the server refused.
    """
    spec = f"refs/heads/{branch}:refs/heads/{branch}"
    current = commit
    why = "refused"          # what was seen: "refused" (the remote answered and did not move), "moved" (re-parented once), "unreadable" (its tip could not be read again), "diverged"
    try:
        for attempt in (1, 2):
            print(f"pushing to {remote} ...")
            # live_stderr: the first push of a large vault runs for hours, and
            # after it succeeds the helper auto-compacts the repository -- its
            # notice goes to stderr, which we stream instead of buffering so a
            # second long silence does not read as a dead run.
            proc = gitrun.git(
                git_dir,
                work_tree,
                ["push", *payload_upload.push_options(), remote, spec],
                cwd=work_tree,
                check=False,
                status=f"pushing to {remote}",
                live_stderr=True,
                stall_limit=None,
            )
            if proc.returncode == 0:
                print("push complete")
                remember_pushed_tip(git_dir, work_tree, branch, current, remote)
                return

            sys.stdout.write(proc.stdout or "")
            if proc.stderr and not getattr(proc, "stderr_echoed", False):          # a live run has written it already
                sys.stderr.write(proc.stderr)

            if attempt == 1:
                try:
                    tip = branches.fetch_remote_tip(git_dir, work_tree, remote, branch)
                except common.SnapshotError as fetch_failure:
                    # The remote cannot be re-read; the rollback below still
                    # restores the last state the server is known to have.
                    sys.stderr.write(
                        f"Warning: could not re-check the remote tip ({fetch_failure}); "
                        f"rolling the local branch back\n"
                    )
                    why = "unreadable"
                    break
                if tip == current:
                    # The push landed and only its answer was lost: re-parenting would add a second
                    # commit with the same tree (review c305b0a, fable-S3-5).
                    require_whole(remote)
                    print("push complete (the remote already has this snapshot)")
                    remember_pushed_tip(git_dir, work_tree, branch, current, remote)
                    return
                # "Moved" means the remote tip is built on what this run started from.  A tip
                # that differs from *base* because it is the older end of this vault's chain (the
                # vault is ahead: snapshots taken under --no-push) is not a race, and re-parenting
                # on it dropped those snapshots from the vault and the remote, with exit 0
                # (review dfd2269, fable-E1).  Any other relation is left to the rollback.
                if tip and tip != base:
                    why = "diverged"          # said before the steps that can fail: whatever fails next, the remote is not where this run started it (round 12, P3-6)
                if tip and tip != base and (base is None or branches.is_ancestor(git_dir, work_tree, base, tip)):
                    print(
                        f"remote moved to {tip[:12]}; re-parenting the snapshot "
                        f"and retrying"
                    )
                    rebased = branches.commit_tree(git_dir, work_tree, tree, tip, payload_guards.with_tool_trailer(message))
                    branches.set_branch(git_dir, work_tree, branch, rebased, current)
                    current, base = rebased, tip
                    from . import runreport
                    runreport.RUN_FACTS["commit"] = rebased          # `--json` named the one before, which is on no branch (W673)
                    why = "moved"
                    continue
                if tip and base and branches.is_ancestor(git_dir, work_tree, tip, base):          # an older one of this vault's own: only the refusal is news
                    why = "refused"
            break
    except NotWhole:
        raise
    except common.SnapshotError as retry_failure:
        # A failure while re-parenting (the fetch, commit-tree, or the branch
        # move) must not skip the rollback: the push failed, so the branch is
        # pointing at a commit the remote never took.
        sys.stderr.write(
            f"Error: the push retry failed ({retry_failure}); rolling the local "
            f"branch back\n"
        )

    try:
        if base:
            branches.set_branch(git_dir, work_tree, branch, base, current)
            rolled_back = base[:12]
        else:
            if branches.delete_branch(git_dir, work_tree, branch, current):
                rolled_back = "(deleted)"
            else:
                rolled_back = f"(not deleted: the branch moved and is no longer at {current[:12]})"
    except common.SnapshotError as rollback_failure:
        raise common.SnapshotError(
            f"push to {remote} failed, and the rollback failed too "
            f"({rollback_failure}).  The vault branch may point at a commit "
            f"the remote does not have; run again, and it is kept on a branch "
            f"of its own."
        ) from rollback_failure
    # Said from what was seen (round 11, Opus O4: the old text blamed "it moved during the retry" for every refusal, an old format or a permission included).
    if why == "refused":
        follows = "The remote did not take it (its reason is printed above), and no branch there was changed; fix that, then run again."
    elif why == "moved":
        follows = "The remote moved while this run was pushing (it was re-parented once and refused again), so it may be ahead of that point: run again to build on its tip."
    elif why == "diverged":
        follows = "The remote's tip is not built on what this run started from, so it may be ahead or on another line: run again to reconcile with its tip."
    else:
        follows = "The remote's tip could not be read again, so it may be ahead of that point: run again."
    raise common.SnapshotError(
        f"push to {remote} failed.\n"
        f"The local branch was rolled back to {rolled_back} -- the snapshot "
        f"this run attempted was discarded. {follows} The tree itself was never modified."
    )
