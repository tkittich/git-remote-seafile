"""The helper's side of repository format 2: what ``list`` and ``fetch`` read from the log.

``repolog`` is the log itself.  This module is what the git remote helper does with it: it reads the
head, refuses one that went backwards from what this clone has seen, advertises the refs the head
holds, and names the packs the head lists so that ``fetch`` downloads exactly those.  Nothing here writes
to the server.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from . import repolog
from .client import SeafileAPIError, SeafileClient
from .git_util import GitError, get_git_dir
from .refs import is_valid_ref_name

#: Where the packs of a format-2 repository are (DESIGN_0.12_REDESIGN.md 3.3).
PACK_FOLDER = "objects/pack2"
_SEEN_FILE = "seafile-log-seen.json"


def _clone_dir() -> "Path | None":
    """This clone's ``.git``, or ``None`` outside one (``git ls-remote <url>`` has no clone to remember in)."""
    try:
        return get_git_dir()
    except GitError as exc:
        from .snapshot.gitrun import repository_at

        if repository_at(Path.cwd()):          # there is one and git will not read it
            if os.environ.get("GIT_DIR"):          # git handed it to us: it is the clone this run is for, and going on would drop the rollback check without a word
                raise repolog.LogError(f"git cannot read the repository here, so whether the log went back cannot be checked: {exc}") from exc
            # otherwise it is only the folder the command was typed in (``git ls-remote <url>`` from another account's checkout): not a reason to stop
            sys.stderr.write("Note: git will not read the repository in this folder, so nothing it has seen is compared with the log.\n")
        return None          # no clone: nothing to remember, and nothing to compare with


def _key(repo_id: str, repo_path: str) -> str:
    return f"{repo_id}:{repo_path.rstrip('/')}"


def _read_seen(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        # A damaged memory must not read as "this clone has seen nothing": that would switch the rollback check off.
        raise repolog.LogError(
            f"{path} cannot be read ({exc}), so this clone cannot tell whether the repository went backwards. "
            "Delete the file to start remembering again"
        ) from exc
    if not isinstance(data, dict):
        raise repolog.LogError(f"{path} is not what this version writes. Delete the file to start remembering again")
    return data


def load_seen(git_dir: Path, repo_id: str, repo_path: str) -> "tuple[int, str] | None":
    """The ``(number, id)`` of the newest log head this clone has seen for this repository."""
    value = _read_seen(git_dir / _SEEN_FILE).get(_key(repo_id, repo_path))
    if value is None:
        return None
    if not (isinstance(value, list) and len(value) == 2 and isinstance(value[0], int) and isinstance(value[1], str)):
        raise repolog.LogError(f"{git_dir / _SEEN_FILE} holds a value this version does not write for this repository")
    return value[0], value[1]


def remember_seen(git_dir: Path, repo_id: str, repo_path: str, head: repolog.Head) -> None:
    """Record *head* as seen, never replacing a newer one."""
    path = git_dir / _SEEN_FILE
    data = _read_seen(path)
    key = _key(repo_id, repo_path)
    old = data.get(key)
    if isinstance(old, list) and old and isinstance(old[0], int) and old[0] > head.seq:
        return
    data[key] = [head.seq, head.digest]
    temp = path.with_name(f"{_SEEN_FILE}.{os.getpid()}.tmp")
    temp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8", newline="\n")
    os.replace(temp, path)


def remember_head(helper: Any, head: repolog.Head) -> None:
    """Record a head this machine has just written as seen."""
    git_dir = _clone_dir()
    if git_dir is not None and head.seq >= 0:
        remember_seen(git_dir, helper.repo_id, helper.repo_path, head)


def forget_seen(git_dir: Path, repo_id: str, repo_path: str) -> bool:
    """Make this clone accept whatever the log holds now (``accept-rollback``).  ``True`` if it remembered something."""
    path = git_dir / _SEEN_FILE
    data = _read_seen(path)
    if data.pop(_key(repo_id, repo_path), None) is None:
        return False
    temp = path.with_name(f"{_SEEN_FILE}.{os.getpid()}.tmp")
    temp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8", newline="\n")
    os.replace(temp, path)
    return True


def read_log(helper: Any) -> "repolog.Head | None":
    """The repository's log head, or ``None`` for a repository that has none (format 1, or nothing yet).

    Refuses a log that went backwards from what this clone has seen.
    """
    client, repo_id, repo_path = helper.client, helper.repo_id, helper.repo_path
    head = repolog.read_head(client, repo_id, repo_path)
    if head is not None and head.seq < 0:
        material = repolog.void_with_material(client, repo_id, repo_path)
        if material:
            raise repolog.LogDamaged(f"the log of {repo_path} has no entry that can be read, and {material} is there: this is not an empty repository. "
                                     "Run `git-remote-seafile upgrade <url>` again (it finishes what a stopped upgrade began)")
    if head is None:
        sign = _a_log_was_here(client, repo_id, repo_path)
        if sign:
            raise repolog.LogDamaged(f"{repo_path} has no log, and {sign}: a log was here and is gone (the log/ folder deleted or moved in the library's web interface?). "
                                     "This is not an empty repository, and nothing will be written over it: restore the log/ folder from the library's trash, then run the command again")
    git_dir = _clone_dir()
    seen = None if git_dir is None else load_seen(git_dir, repo_id, repo_path)
    if seen is not None:
        repolog.check_not_rolled_back(client, repo_id, repo_path, head, seen)
    return head


def _a_log_was_here(client: SeafileClient, repo_id: str, repo_path: str) -> "str | None":
    """What shows that a repository with no ``log/`` folder had one (round 12, P1-3; class D: "no log" read as "a new repository").

    Only what a first push that stopped cannot leave: orphan packs, list files and the fence marker all appear before entry 0 is written, and the retry of such a push must go on.  What
    cannot: a folder an upgrade set aside, and a name that carries a start number above 0 (a writer takes its start from the log's top, so entry 0 existed when it uploaded)."""
    base = repo_path.rstrip("/")
    names = [str(e.get("name")) for e in (client.list_dir_checked(repo_id, base or "/", fresh=True) or []) if isinstance(e, dict)]
    if any(n.startswith("refs.pre2-") for n in names):
        return "a folder an upgrade set aside is beside it"
    for folder, what in (("objects/pack2", "packfiles"), ("lists2", "list files")):
        if folder.split("/")[0] in names or folder == "objects/pack2":
            for e in client.list_dir_checked(repo_id, f"{base}/{folder}", fresh=True) or []:
                match = _STARTED_AT.search(str(e.get("name")) if isinstance(e, dict) else "")
                if match and int(match.group(1)) > 0:
                    return f"{what} are there that a later writer made (entry {match.group(1)} or later existed)"
    return None


_STARTED_AT = re.compile(r"-(\d+)-[0-9a-f]{8}(?:\.pack|\.idx)?$")


def accept_rollback(helper: Any) -> str:
    """Make this clone take the log as it is now, after a deliberate library restore; returns what was done, for the person to read."""
    git_dir = _clone_dir()
    if git_dir is None:
        raise repolog.LogError("this must be run inside the clone that refuses the repository")
    seen = load_seen(git_dir, helper.repo_id, helper.repo_path)
    if seen is None:
        return "This clone has not seen this repository's log: there is nothing to accept."
    head = repolog.read_head(helper.client, helper.repo_id, helper.repo_path)
    forget_seen(git_dir, helper.repo_id, helper.repo_path)
    if head is None or head.seq < 0:
        return f"This clone had seen entry {seen[0]}; the repository has no log now, and this clone accepts that."
    remember_seen(git_dir, helper.repo_id, helper.repo_path, head)
    text = f"This clone had seen entry {seen[0]}; the repository is at entry {head.seq}, and this clone accepts that."
    if head.state.retired:
        # Design 3.6.8: the first entry after a restore records every retired list as added now, so the month starts again (a restore keeps file times, and a
        # restored list could otherwise look old enough at once).
        from dataclasses import replace

        def restart(state: "repolog.State | None", seq: int) -> "repolog.State":
            assert state is not None
            # a list that was being deleted goes back to waiting its month: the restored library may name files it lists
            return replace(state, retired=tuple(replace(r, since=seq, kind="removed" if r.kind == "deleting" else r.kind) for r in state.retired))

        try:
            won = repolog.commit(helper.client, helper.repo_id, helper.repo_path, restart, started_from=repolog.start_of(head))
            text += f" The month of {len(head.state.retired)} retired list(s) starts again at entry {won.seq}."
        except (repolog.LogError, SeafileAPIError, OSError) as exc:          # scan V12: a warning with exit 0, and a later gc deletes what the restored library needs
            raise repolog.PartlyDone(f"{text} The month of the retired lists could not be restarted ({exc}); an account that can write should run this command too, "
                                     "or a gc may delete old files that the restored library still needs") from exc
    return text


def list_refs(helper: Any, head: repolog.Head, for_push: bool = False) -> None:
    """Write the ref advertisement for *head* (what ``list`` answers), then remember the head as seen."""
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
    git_dir = _clone_dir()
    if git_dir is not None and head.seq >= 0:
        remember_seen(git_dir, helper.repo_id, helper.repo_path, head)


def listed_packs(helper: Any, head: repolog.Head) -> "tuple[str, dict[str, dict[str, Any]], dict[str, str]]":
    """``(remote pack folder, {name: {"size": n}}, {name: sha256})``: the packs *head* lists, as ``fetch`` wants them."""
    packs = head.state.packs
    return (
        helper._full_path(PACK_FOLDER),
        {p.name: {"name": p.name, "size": p.size} for p in packs},
        {p.name: p.sha256 for p in packs},
    )
