"""The helper's side of repository format 2: what ``list`` and ``fetch`` read from the log.

``repolog`` is the log itself.  This module is what the git remote helper does with it: it reads the
head, refuses one that went backwards from what this clone has seen, advertises the refs the head
holds, and names the packs the head lists so that ``fetch`` downloads exactly those.  Only accepting a rollback writes to the server, to restart retention.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from . import repolog
from .client import SeafileAPIError
from .git_util import GitError, get_git_dir
from .refs import is_valid_ref_name

#: Where the packs of a format-2 repository are (DESIGN_0.12_REDESIGN.md 3.3).
PACK_FOLDER = "objects/pack2"
_SEEN_FILE = "seafile-log-seen.json"


def _clone_dir() -> "Path | None":
    """This clone's ``.git``, or ``None`` outside one (``git ls-remote <url>`` has no clone to remember in)."""
    try:
        return get_git_dir(common=True)
    except GitError as exc:
        from .git_util import repository_at

        if os.environ.get("GIT_DIR"):          # the working folder need not be inside this repository
            raise repolog.LogError(f"git cannot read the repository here, so whether the log went back cannot be checked: {exc}") from exc
        if repository_at(Path.cwd()):          # there is one and git will not read it
            # otherwise it is only the folder the command was typed in (``git ls-remote <url>`` from another account's checkout): not a reason to stop
            sys.stderr.write("Note: git will not read the repository in this folder, so nothing it has seen is compared with the log.\n")
        return None          # no clone: nothing to remember, and nothing to compare with


def clone_folder(git_dir: Path) -> str:
    """The folder a person goes to for the clone whose Git directory is *git_dir* (a bare repository, as a snapshot's vault is, is that folder itself)."""
    return str(git_dir.parent if git_dir.name == ".git" else git_dir)


def _key(repo_id: str, repo_path: str) -> str:
    return f"{repo_id}:{repo_path.rstrip('/')}"


def _read_seen(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except PermissionError as exc:
        raise repolog.LogError(
            f"{path} cannot be read ({exc}), so this clone cannot tell whether the repository went backwards. "
            f"Fix the file's permissions (in a shared repository, make {path} and its .lock readable and writable by the group) rather than deleting it"
        ) from exc
    except (OSError, ValueError) as exc:
        # A damaged memory must not read as "this clone has seen nothing": that would switch the rollback check off.
        raise repolog.LogError(
            f"{path} cannot be read ({exc}), so this clone cannot tell whether the repository went backwards. "
            "Delete the file to start remembering again"
        ) from exc
    if not isinstance(data, dict):
        raise repolog.LogError(f"{path} is not what this version writes. Delete the file to start remembering again")
    return data


def _value(data: dict[str, Any], key: str, path: Path) -> tuple[int, str] | None:
    if key not in data:
        return None
    value = data[key]
    if not (isinstance(value, list) and len(value) == 2 and type(value[0]) is int and value[0] >= 0
            and isinstance(value[1], str) and re.fullmatch("[0-9a-f]{64}", value[1])):
        raise repolog.LogError(f"{path} holds a value this version does not write for this repository")
    return value[0], value[1]


def _observed(path: Path, data: dict[str, Any], key: str) -> tuple[int, str] | None:
    """Earlier candidates recorded observations in each linked worktree separately.

    Never silently prefer a lower common mark or overwrite evidence in another
    worktree. A legacy disagreement needs reconciliation before acceptance too.
    """
    common = _value(data, key, path)
    try:
        worktrees = list((path.parent / "worktrees").iterdir())
    except FileNotFoundError:
        return common
    for folder in worktrees:
        if folder.is_file():          # Finder's .DS_Store: reading below a file is not "not found" on Linux and macOS (W318)
            continue
        legacy = folder / _SEEN_FILE
        old = _value(_read_seen(legacy), key, legacy)
        if old is not None and (common is None or old[0] > common[0] or (old[0] == common[0] and old != common)):
            raise repolog.LogError(
                f"A linked worktree has a newer or conflicting log record in {legacy}: it saw entry {old[0]}, and {path} has "
                f"{'none' if common is None else f'entry {common[0]}'}. Only a 0.12 release candidate wrote such a record. First compare this clone "
                "with 'git ls-remote <url>', run outside any repository. Then rename that file, which may cover several remotes, and for each "
                "remote run 'git fetch --no-prune' before anything that prunes (not the refused command, if that was a fetch or a pull)"
            )
    return common


def load_seen(git_dir: Path, repo_id: str, repo_path: str) -> tuple[int, str] | None:
    """The newest log head this clone has seen for this repository."""
    path = git_dir / _SEEN_FILE
    return _observed(path, _read_seen(path), _key(repo_id, repo_path))


_CHANGED = "This clone's record changed during rollback acceptance. Check the repository again before accepting."


def _share_mode(git_dir: Path, target: Path) -> None:
    """In a group-shared repository (``git init --shared=group``), give ``target`` the group read/write bits of ``git_dir``."""
    if os.name == "nt":
        return
    try:
        dir_mode = stat.S_IMODE(os.stat(git_dir).st_mode)
        if dir_mode & 0o020:
            os.chmod(target, 0o600 | (dir_mode & 0o060))
    except OSError:
        pass


def _record(git_dir: Path, repo_id: str, repo_path: str, head: repolog.Head | None, *, accepting: tuple[int, str] | None = None, advertising: bool = False) -> None:
    # One lock per dictionary, not per remote. Keep the inode across replacements and
    # let the kernel release the lock even if the helper is killed during the write.
    from . import filelock

    path = git_dir / _SEEN_FILE
    key = _key(repo_id, repo_path)
    lock_path = git_dir / (_SEEN_FILE + ".lock")
    try:
        with lock_path.open("a+b") as lock:
            _share_mode(git_dir, lock_path)
            deadline = time.monotonic() + 5
            while True:
                try:
                    filelock.try_lock(lock.fileno())
                    break
                except (PermissionError, BlockingIOError) as exc:
                    if time.monotonic() >= deadline:
                        raise repolog.LogError(f"could not lock {path} to record this clone's log head ({exc})") from exc
                    time.sleep(0.02)
            data = _read_seen(path)
            old = _observed(path, data, key)
            if accepting is not None:
                if old != accepting:
                    raise repolog.LogError(_CHANGED)
            elif old is not None and head is not None:
                if old[0] == head.seq and old[1] != head.digest:
                    raise repolog.LogRolledBack(f"this clone has already seen a different log entry at {head.seq}")
                if advertising and old[0] > head.seq:
                    raise repolog.LogRolledBack(f"this clone has seen entry {old[0]} since this listing began. Retry the fetch")
                if old[0] >= head.seq:
                    return
            if head is None:
                assert accepting is not None
                del data[key]
            else:
                data[key] = [head.seq, head.digest]
            temp = tempfile.NamedTemporaryFile(dir=git_dir, prefix=_SEEN_FILE + ".", suffix=".tmp", delete=False)  # noqa: SIM115 - closed via `with temp:` below
            try:
                with temp:
                    temp.write(json.dumps(data, sort_keys=True).encode("ascii"))
                    temp.flush()
                    os.fsync(temp.fileno())
                _share_mode(git_dir, Path(temp.name))
                os.replace(temp.name, path)
            except OSError:
                Path(temp.name).unlink(missing_ok=True)
                raise
    except PermissionError as exc:
        raise repolog.LogError(
            f"cannot record this clone's log head in {git_dir} ({exc}): check write permissions on {git_dir}"
        ) from exc


def remember_seen(git_dir: Path, repo_id: str, repo_path: str, head: repolog.Head) -> None:
    """Record *head* as seen, never replacing a newer one."""
    _record(git_dir, repo_id, repo_path, head)


def remember_head(helper: Any, head: repolog.Head) -> None:
    """Record a head this machine has just written as seen.  The push is made by now, so what goes wrong here does not make it a failed one (W728)."""
    try:
        git_dir = _clone_dir()
        if git_dir is not None and head.seq >= 0:
            remember_seen(git_dir, helper.repo_id, helper.repo_path, head)
    except (OSError, RuntimeError, ValueError, GitError) as exc:
        sys.stderr.write(f"Warning: the push was made; that this clone has seen it could not be written down ({exc}), so an earlier state of the library that is put back now may not be noticed here\n")
        sys.stderr.flush()


def read_log(helper: Any) -> "repolog.Head | None":
    """The repository's log head, or ``None`` for a repository that has none (format 1, or nothing yet).

    Refuses a log that went backwards from what this clone has seen.
    """
    client, repo_id, repo_path = helper.client, helper.repo_id, helper.repo_path
    head, later, aside = repolog.head_or_signs(client, repo_id, repo_path)
    if head is not None and (problem := repolog.ambiguous_tail(head)):
        if head.seq < 0 or os.environ.get("SEAFILE_STRICT_REFS") == "1":
            raise repolog.LogDamaged(problem)
    else:
        problem = ""
    if head is None:
        if later:
            raise repolog.LogDamaged(repolog.LOG_IS_GONE.format(path=repo_path, sign=later))
        if aside:
            raise repolog.LogDamaged(repolog.UNFINISHED_UPGRADE_OR_LOG_GONE.format(path=repo_path))
    git_dir = _clone_dir()
    seen = None if git_dir is None else load_seen(git_dir, repo_id, repo_path)
    if git_dir is not None and seen is not None:
        repolog.check_not_rolled_back(client, repo_id, repo_path, head, seen, clone=clone_folder(git_dir))
    if problem:          # said once nothing refuses it
        sys.stderr.write(f"Warning: serving an older state for recovery only. {problem}\n")
        sys.stderr.flush()
    return head


_WHICH_CLONE = "in the folder its refusal names (for a snapshot that is the vault's folder, not the source folder)"


def accept_rollback(helper: Any) -> str:
    """Make this clone take the log as it is now, after a deliberate library restore; returns what was done, for the person to read."""
    git_dir = _clone_dir()
    if git_dir is None:
        raise repolog.LogError(f"this must be run inside the clone that refuses the repository, {_WHICH_CLONE}")
    seen = load_seen(git_dir, helper.repo_id, helper.repo_path)
    if seen is None:
        raise repolog.LogError(f"nothing was accepted: the clone in {clone_folder(git_dir)} has not seen the log of {helper.repo_path}, so it is not the one that refused it. "
                               f"Run this in the clone that did, {_WHICH_CLONE}")
    head = repolog.read_head(helper.client, helper.repo_id, helper.repo_path)
    if head is None:
        _record(git_dir, helper.repo_id, helper.repo_path, None, accepting=seen)
        return f"This clone had seen entry {seen[0]}; the repository has no log now, and this clone accepts that."
    repolog.require_resolved(head)          # acceptance cannot make an unreadable tail safe
    text = f"This clone had seen entry {seen[0]}; the repository is at entry {head.seq}, and this clone accepts that."
    eligible = sum(r.kind != "damaged" for r in head.state.retired)
    accepted = head
    if eligible:
        from dataclasses import replace

        def restart(state: repolog.State | None, seq: int) -> repolog.State:
            # started_from pins the digest. This also excludes a newer entry on top
            # of it, including an unchanged state written under a different number.
            if seq != head.seq + 1 or state != head.state:
                raise repolog.LogError("the repository changed during rollback acceptance")
            if load_seen(git_dir, helper.repo_id, helper.repo_path) != seen:
                raise repolog.LogError(_CHANGED)
            state = repolog.still_there(state)
            # A restore keeps file times. Even a replacement must wait its month,
            # while a damaged list never authorizes deletion (design 3.6.8).
            return replace(state, retired=tuple(r if r.kind == "damaged" else replace(r, since=seq, kind="removed") for r in state.retired))

        try:
            accepted = repolog.commit(helper.client, helper.repo_id, helper.repo_path, restart, started_from=repolog.start_of(head))
            text += f" The month of {eligible} retired list(s) starts again at entry {accepted.seq}."
        except (repolog.LogError, SeafileAPIError, OSError) as exc:
            raise repolog.LogError(f"The month of the retired lists could not be restarted ({exc}). This clone has not accepted the rollback. "
                                   "An account that can write should restart the wait before gc runs") from exc
    try:
        _record(git_dir, helper.repo_id, helper.repo_path, accepted, accepting=seen)
    except (repolog.LogError, OSError) as exc:
        if eligible:
            raise repolog.PartlyDone(f"The month restarted at entry {accepted.seq}, but this clone could not record its acceptance ({exc})") from exc
        raise
    return text


def list_refs(helper: Any, head: repolog.Head, for_push: bool = False) -> None:
    """Check and record the observation before sending any part of the listing."""
    git_dir = _clone_dir()
    if for_push and head.seq >= 0:          # git says "up to date", and a push leaves objects out, on the strength of this list: neither over a file that is gone
        repolog.require_nothing_gone(helper.client, helper.repo_id, helper.repo_path, head.state, "nothing is pushed")
    if not for_push and (problem := repolog.ambiguous_tail(head)) and (git_dir is not None or os.environ.get("GIT_DIR")):
        # A concurrent writer can create a tag after even the last empty ref
        # scan. Git only identifies a clone *after* list, too late to allow it.
        raise repolog.LogDamaged(f"{problem}. An older listing could remove local refs. Only inspect the listing outside a Git repository")
    # Between read_log and list another helper may have published a tag.
    # Even the blank terminator of a stale list can let Git prune that tag.
    if git_dir is not None and head.seq >= 0:
        _record(git_dir, helper.repo_id, helper.repo_path, head, advertising=True)
    state = head.state
    refs = dict(sorted(state.refs.items()))
    helper._refs_cache = dict(refs)
    helper._advertised = dict(refs)
    out = sys.stdout
    if refs:
        out.write(f":object-format {state.object_format}\n")
    for name, sha in refs.items():
        out.write(f"{sha} {name}\n")
    # Only a HEAD that names a ref the log holds: advertised alone, it made git write a half-made clone (measured with git on an empty log).
    # Not for a push: git then sees a remote ref ``HEAD`` that its mirror has no local twin of, and plans to delete it, which the helper refuses (``git push --mirror`` exited 1 every time).
    if not for_push and is_valid_ref_name(state.head) and state.head in refs:
        out.write(f"@{state.head} HEAD\n")
    out.write("\n")
    out.flush()


def listed_packs(helper: Any, head: repolog.Head) -> "tuple[str, dict[str, dict[str, Any]], dict[str, str]]":
    """``(remote pack folder, {name: {"size": n}}, {name: sha256})``: the packs *head* lists, as ``fetch`` wants them."""
    packs = head.state.packs
    return (
        helper._full_path(PACK_FOLDER),
        {p.name: {"name": p.name, "size": p.size} for p in packs},
        {p.name: p.sha256 for p in packs},
    )
