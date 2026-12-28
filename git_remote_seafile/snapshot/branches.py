"""The branches of the vault: the current tip, moving and setting aside a branch, and which commit the next snapshot extends after a fetch."""

from __future__ import annotations

from pathlib import Path

from .. import git_util
from ..refs import is_valid_ref_name
from . import common
from . import gitrun


class BrokenBranch(common.SnapshotError):
    """The vault's branch is there and git reads no commit from it."""


def ref_is_there(git_dir: Path, branch: str) -> bool:
    """Whether ``refs/heads/<branch>`` exists (loose or packed), whatever git makes of it."""
    loose = git_dir / "refs" / "heads" / branch
    if git_util.is_there(loose) and not loose.is_dir():          # a folder: only branches below that name
        return True
    packed = git_dir / "packed-refs"
    try:
        return any(line.rstrip().endswith(f" refs/heads/{branch}") for line in packed.read_text(encoding="utf-8", errors="surrogateescape").split("\n"))
    except FileNotFoundError:
        return False
    except OSError as exc:          # "no such branch" would start the history again beside the one that is there
        raise common.SnapshotError(f"{packed} cannot be read ({exc.strerror}), so whether the vault has a branch {branch} cannot be told: run again") from exc


def refuse_a_confusing_name(git_dir: Path, branch: str) -> None:
    """A new branch that git refuses at the end of the run, or that later commands read as something else (``HEAD``, ``refs/heads/x``).  One the vault has already goes on."""
    if branch.startswith(("refs/", "-")) or branch in ("HEAD", "@") or not is_valid_ref_name(f"refs/heads/{branch}"):
        if not ref_is_there(git_dir, branch):
            short = branch.removeprefix("refs/heads/")
            raise common.SnapshotError(f"--branch {branch}: that is no good name for a branch. " + (f"Give its short name: --branch {short}" if short != branch else "Use letters, digits and '-'"))


def current_tip(git_dir: Path, work_tree: Path, branch: str) -> str | None:
    """The commit ``refs/heads/<branch>`` names, or ``None``; kept until a git call
    that may move a ref (``_TIP_READS``)."""
    key = (str(git_dir), branch)
    if key in gitrun._TIP_READS:
        return gitrun._TIP_READS[key]
    proc = gitrun.git(
        git_dir,
        work_tree,
        ["rev-parse", "-q", "--verify", f"refs/heads/{branch}^{{commit}}"],          # its commit may be missing, or be a file
        cwd=work_tree,
        check=False,
    )
    if proc.returncode not in (0, 1):          # 1: no such ref
        raise common.SnapshotError(f"the vault's branch {branch} could not be read: {(proc.stderr or '').strip()}")
    tip = proc.stdout.strip() or None
    if tip is None and ref_is_there(git_dir, branch):          # there and naming nothing: damage, not "no commits yet"
        loose = git_dir / "refs" / "heads" / branch
        how = f"Move {loose} aside" if loose.is_file() else f"Remove the line for refs/heads/{branch} from {git_dir / 'packed-refs'}"
        raise BrokenBranch(f"the vault's branch {branch} is damaged: it names no commit this repository holds. Nothing was changed. {how} and run again: a vault with a remote continues from "
                           "the remote's history; without one the branch starts again, and the older snapshots are no longer on it (`git fsck --lost-found` in the vault finds them)")
    gitrun._TIP_READS[key] = tip
    return tip


def is_ancestor(git_dir: Path, work_tree: Path, older: str, newer: str) -> bool:
    """True iff ``older`` is an ancestor of ``newer`` (equal counts).

    ``merge-base --is-ancestor`` answers 0 (yes) or 1 (no); anything else is git
    failing -- an unknown commit, a damaged object -- and is *not* "no".  Reading
    it as "no" told users their history had diverged when it had not.
    """
    proc = gitrun.git(
        git_dir,
        work_tree,
        ["merge-base", "--is-ancestor", older, newer],
        cwd=work_tree,
        check=False,
    )
    if proc.returncode not in (0, 1):
        detail = (proc.stderr or "").strip() or f"exit {proc.returncode}"
        raise common.SnapshotError(
            f"could not compare {older[:12]} with {newer[:12]}: {detail}"
        )
    return proc.returncode == 0


def set_branch(
    git_dir: Path, work_tree: Path, branch: str, commit: str, expected: str | None
) -> None:
    """Point ``refs/heads/<branch>`` at ``commit``.

    ``expected`` is the compare-and-swap guard: when given, the update only
    happens if the branch still points there, so a racing writer loses loudly
    instead of being clobbered.  ``None`` means an unconditional update, used
    when deliberately adopting the remote's history.
    """
    args = ["update-ref", f"refs/heads/{branch}", commit]
    if expected:
        args.append(expected)
    gitrun.git(git_dir, work_tree, args, cwd=work_tree)


def delete_branch(git_dir: Path, work_tree: Path, branch: str, expected: str) -> bool:
    """Delete the branch only if it still points at *expected*; say whether it did.

    A compare-and-swap that lost (the branch moved) leaves the branch where it
    is and exits non-zero; that is not an error here, but a caller that reports
    the rollback must not claim a deletion that did not happen.
    """
    proc = gitrun.git(
        git_dir,
        work_tree,
        ["update-ref", "-d", f"refs/heads/{branch}", expected],
        cwd=work_tree,
        check=False,
    )
    return proc.returncode == 0


def fetch_remote_tip(
    git_dir: Path, work_tree: Path, remote: str, branch: str
) -> str | None:
    """Fetch ``refs/heads/<branch>`` from ``remote`` and return its commit.

    ``None`` means the remote simply has no such branch yet -- a brand-new
    vault remote, which is not an error.  Any *other* fetch failure is raised:
    carrying on after a network error would build a snapshot on a stale base
    and have it rejected at push time, with the reason buried in the push.
    """
    proc = gitrun.git(
        git_dir,
        work_tree,
        ["-c", "maintenance.auto=false", "-c", "gc.auto=0", "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", remote, f"refs/heads/{branch}"],
        cwd=work_tree,
        check=False,
        # Without the tidying that follows a fetch: it can work for long with no growth to see, and the watchdog killed the run for it, every time (W545).  ``profile.tidy`` does it at the end.
        # The no-progress watchdog and heartbeat, not the plain wall clock: a vault that takes over ten
        # minutes to download could never be joined (review c305b0a fable-S1-5).
        status="fetching the vault's history",
        measure_dir=git_dir / "objects",
    )
    if proc.returncode != 0:
        # "No such branch on the remote" is the not-an-error case, but it
        # is decided by asking the remote, not by matching words in git's
        # output: the rejection text is locale-dependent (and differs
        # between git transports), the same reason push_snapshot refuses
        # to sniff it.  An ls-remote that succeeds and finds no ref names
        # the branch as absent; an ls-remote failure is a transport
        # problem and is raised.
        listing = gitrun.git(
            git_dir,
            work_tree,
            ["ls-remote", "--heads", remote, f"refs/heads/{branch}"],
            cwd=work_tree,
            check=False,
            extra_env={"SEAFILE_MAY_BE_THE_FIRST_PUSH": "1"},          # packs without a log: a first snapshot that was stopped, and this one makes the repository (W533)
        )
        if listing.returncode == 0 and not listing.stdout.strip():
            return None
        raise common.SnapshotError(
            f"could not fetch '{branch}' from {remote} (rc={proc.returncode})\n"
            f"{(proc.stderr or proc.stdout).strip()}"
        )
    out = gitrun.git(
        git_dir,
        work_tree,
        ["rev-parse", "--verify", "FETCH_HEAD^{commit}"],
        cwd=work_tree,
        check=False,
    )
    tip = out.stdout.strip()
    if out.returncode != 0 or not tip:          # the fetch succeeded: not reading what it fetched is not "the remote has no such branch"
        raise common.SnapshotError(f"fetched '{branch}' from {remote} and could not read what arrived: {(out.stderr or '').strip()}")
    return tip


UNRELATED_HELP = (
    "the local vault and the remote have diverged and share no snapshot at all, so they may be of "
    "different trees.\n"
    "Nothing has been changed.  Either:\n"
    "  * add this tree to the remote's snapshots: move the vault folder aside and run again (a new vault\n"
    "    continues them, and the old folder keeps what it has); or\n"
    "  * keep the two apart: use a different --branch or --remote."
)


def _share_history(git_dir: Path, work_tree: Path, one: str, other: str) -> bool:
    proc = gitrun.git(git_dir, work_tree, ["merge-base", one, other], cwd=work_tree, check=False)
    if proc.returncode not in (0, 1):
        raise common.SnapshotError(f"could not compare the vault with the remote: {proc.stderr.strip()}")
    return proc.returncode == 0


def reconcile_with_remote(
    git_dir: Path,
    work_tree: Path,
    branch: str,
    tip: str | None,
    *,
    move: bool,
) -> str | None:
    """Decide which commit the next snapshot should extend, after a fetch.

    The vault is an append-only log of tree states, so the correct base is the
    *remote* tip whenever this machine can fast-forward to it.  Building on the
    local branch instead is what breaks a shared vault: a second machine starts
    from its own unrelated genesis, its push is rejected as non-fast-forward,
    and because the rejection never moves its branch back it is rejected again
    on every later run.

    Returns the commit to use as the new snapshot's parent, and (unless ``move``
    is false, as in a dry run) brings the local branch in line with it.
    """
    local = current_tip(git_dir, work_tree, branch)

    if tip is None:
        # Nothing on the remote yet: the local branch is all there is.
        return local

    if local is None or local == tip:
        if move and local is None:
            set_branch(git_dir, work_tree, branch, tip, None)
        return tip

    if is_ancestor(git_dir, work_tree, local, tip):
        # This machine is behind: fast-forward, then extend the remote chain.
        if move:
            set_branch(git_dir, work_tree, branch, tip, local)
        return tip

    if is_ancestor(git_dir, work_tree, tip, local):
        # This machine is ahead -- snapshots taken while offline.  Keep them;
        # the push fast-forwards.
        return local

    if not _share_history(git_dir, work_tree, local, tip):
        from . import run_settings
        raise common.SnapshotError(f"{UNRELATED_HELP}\n{run_settings.options_to_repeat(git_dir.parent)}")
    from . import payload_cli, runreport

    # Both sides have snapshots of their own: this machine's get a branch of their own, and nothing is dropped.
    kept = f"{branch}-kept-{local[:12]}"
    counted = gitrun.git(git_dir, work_tree, ["rev-list", "--count", f"{tip}..{local}"], cwd=work_tree)
    how_many = counted.stdout.strip() or "some"
    print(f"Notice: this machine and the remote both have new snapshots. The {how_many} that only this machine has "
          f"{'are kept' if move else 'would be kept'} in the vault as branch '{kept}', and this run continues from "
          "the remote's newest.", flush=True)
    if move:
        set_branch(git_dir, work_tree, kept, local, None)
        set_branch(git_dir, work_tree, branch, tip, local)
        # Said again at the end, where a long run's reader looks, and in the --json document.
        payload_cli.END_OF_RUN_NOTES.append(
            f"Notice: {how_many} snapshot(s) that only this machine had are on branch '{kept}'. A run that pushes sends that branch too, with its large files "
            f"(a warning above says if it could not). When you no longer need it: git push <remote> --delete {kept} (the next cleanup that deletes then asks for --payload-accept-rewrite)."
        )
        runreport.RUN_FACTS["kept_branch"] = kept
    return tip


#: A vault joining a chain whose source shares less than this fraction of the
#: previous snapshot's git-stored paths is probably not the same tree.
_SAME_TREE_OVERLAP = 0.5

#: Below this many git-stored paths in the previous snapshot an overlap says
#: nothing (a payload-only tree, a handful of files).
_SAME_TREE_MIN_PATHS = 5


def warn_if_foreign_chain(
    git_dir: Path, work_tree: Path, base: str, tree: str, remote: str, branch: str
) -> None:
    """Say what a fresh vault is about to continue, and warn when it looks like another tree.

    A vault that does not hold the branch builds on whatever the remote has --
    that is how a second machine joins one backup (MultiMachineTests), and it is
    also how a *different* project pointed at the same ``--remote`` ends up on
    top of the first one's history, silently (REVIEW.sonnet-5.5-v0.9.14 E2: the
    chain's newest tree was the other project's, and a later ``--payload-keep``
    expires the first project's snapshots).  Nothing travels with the chain that
    names its source, so the comparison is the only evidence there is: how many
    of the previous snapshot's paths this source still has.
    """
    from . import payload_upload
    meta = gitrun.git(
        git_dir, work_tree, ["show", "-s", "--format=%cI%x00%s", base], cwd=work_tree
    ).stdout
    when, _sep, subject = meta.partition("\x00")

    def paths(rev: str) -> set[str]:
        listing = gitrun.git(
            git_dir, work_tree, ["ls-tree", "-r", "--name-only", "-z", rev], cwd=work_tree,
        ).stdout
        return {
            p for p in listing.split("\0")
            if p and p != payload_upload.PAYLOAD_RESERVED_DIR and not p.startswith(payload_upload.PAYLOAD_RESERVED_DIR + "/")
        }

    before, now = paths(base), paths(tree)
    shared = len(before & now)
    if len(before) >= _SAME_TREE_MIN_PATHS and shared < _SAME_TREE_OVERLAP * len(before):
        print(
            f"\nWarning: this vault is new, so it will continue the snapshot chain already on "
            f"{remote} ({branch}), last written {when.strip()} -- \"{subject.strip()}\" -- but "
            f"only {shared} of its {len(before)} files exist in this source.  This does not look "
            "like the same tree.  If it is a different project, stop: put it on another --remote "
            "or --branch, or the two trees share one history (and a --payload-keep run would "
            "expire the first one's snapshots).",
            flush=True,
        )
    else:
        print(
            f"Note: this vault is new, so it continues the snapshot chain already on {remote} "
            f"({branch}), last written {when.strip()} -- \"{subject.strip()}\".  That is how a "
            "second machine joins one backup; for a different tree use another --remote or "
            "--branch.",
            flush=True,
        )


def commit_tree(
    git_dir: Path, work_tree: Path, tree: str, parent: str | None, message: str
) -> str:
    """Write a commit object for ``tree`` on top of ``parent``."""
    args = ["commit-tree", tree]
    if parent:
        args += ["-p", parent]
    args += ["-m", message]
    return gitrun.git(git_dir, work_tree, args, cwd=work_tree).stdout.strip()
