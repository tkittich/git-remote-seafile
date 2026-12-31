"""A copy of a folder as it was, made inside the library before a change the tool cannot take back (``upgrade``, ``sfblob upgrade``).

The server copies the files without sending any data.  The copy is a working repository or store of the old version: going back is using it.  Nothing here deletes or replaces anything.
"""

from __future__ import annotations

import re
from typing import Any, Callable

from . import repolog
from .client import SeafileAPIError, SeafileClient
from .listing import agreed_entries, entries_of

SUFFIX = ".pre-0.12"
#: the copy of a repository or store that is the whole library lives in a folder of this name inside it
ROOT_NAME = "pre-0.12-backup"
#: written into the copy once every file of it was seen at its size: only a copy that holds it is ever named as a way back
DONE_FILE = "UPGRADE-BACKUP.txt"
_BATCH = 50


class BackupError(SeafileAPIError):
    """The copy could not be made or does not match; nothing of the original was touched."""


def _listing(client: SeafileClient, repo_id: str, folder: str) -> "list[dict[str, Any]]":
    return [e for e in entries_of(client, repo_id, folder) if e.get("name")]


def _top(client: SeafileClient, repo_id: str, folder: str) -> "list[dict[str, Any]]":
    """What *folder* itself holds, asked until the answers agree: a copy made from one short answer lacked all branches or packfiles, matched that answer, and was marked complete (W798)."""
    return [e for e in agreed_entries(client, repo_id, folder) if e.get("name")]


def tree(client: SeafileClient, repo_id: str, folder: str, skip: "tuple[str, ...]" = ()) -> "dict[str, int]":
    """``{path under folder: size}`` of every file (a folder is ``path/`` with -1), the top names in *skip* left out."""
    found: "dict[str, int]" = {}
    stack = [""]
    while stack:
        rel = stack.pop()
        for entry in (_listing if rel else _top)(client, repo_id, f"{folder}/{rel}".rstrip("/")):          # a short answer further down differs from the copy, and is refused
            name = str(entry["name"])
            if not rel and (name in skip or name == DONE_FILE or (not folder and name.startswith(ROOT_NAME))):
                continue
            path = f"{rel}/{name}".lstrip("/")
            if entry.get("type") == "dir":
                found[path + "/"] = -1
                stack.append(path)
            else:
                size = entry.get("size")
                if not isinstance(size, int) or isinstance(size, bool):
                    raise BackupError(f"the server listed {folder}/{path} without a size, so a copy could not be checked")
                found[path] = size
    return found


def total(sizes: "dict[str, int]") -> int:
    return sum(n for n in sizes.values() if n > 0)


def _places(folder: str, n: int) -> "tuple[str, str]":
    """``(parent, name)`` of the *n*-th copy of *folder*."""
    tail = "" if n == 1 else f"-{n}"
    if not folder:
        return "", ROOT_NAME + tail
    parent, _, name = folder.rpartition("/")
    return parent, name + SUFFIX + tail


def copies(client: SeafileClient, repo_id: str, folder: str) -> "list[tuple[str, bool]]":
    """``(path, complete)`` of every copy of *folder* an earlier run made, oldest first; an incomplete one is what a stopped run left."""
    folder = folder.rstrip("/")
    parent = _places(folder, 1)[0]
    names = {str(e["name"]) for e in _listing(client, repo_id, parent) if e.get("type") == "dir"}
    first = _places(folder, 1)[1]
    later = re.compile(re.escape(first) + "-([2-9]|[1-9][0-9]+)")          # only the spellings this module writes; any one may have been deleted
    matches = [later.fullmatch(name) for name in names]
    numbers = sorted({int(match.group(1)) for match in matches if match} | ({1} if first in names else set()))
    found = []
    for n in numbers:
        path = f"{parent}/{_places(folder, n)[1]}"
        found.append((path, any(e["name"] == DONE_FILE for e in _listing(client, repo_id, path))))
    return found


#: what a push, a gc or an upgrade makes at the top of a repository, and a copy is made without (``upgrade`` skips the first two; a repository with a ``log`` is not copied)
_MADE_BY_USE = (".git-lock.d", ".git-lock.json", "log")


def _has_an_entry(client: SeafileClient, repo_id: str, log: str) -> bool:
    """Whether *log* is a repository's log: an entry (ten digits) in one of its numbered folders."""
    return any(repolog.ENTRY_NAME.fullmatch(e["name"]) for shard in _listing(client, repo_id, log) if shard.get("type") == "dir" and repolog.SHARD_NAME.fullmatch(shard["name"])
               for e in _listing(client, repo_id, f"{log}/{shard['name']}"))


def used(client: SeafileClient, repo_id: str, copied: str, folder: "str | None" = None) -> bool:
    """Whether *folder* (the copy itself, or a repository inside the copy of a whole library) was written to since the copy was made.  A listing that fails raises.

    **Going back is using the copy** (``steps``), so a name alone never says that a folder is only a backup: ``upgrade --all`` left out a repository people push to, and ``doctor`` said to delete
    it (upgrade review 2026-12-25, 3).  The copy's own note is its newest file when it is made; one without that note is what a stopped run left, and only what use leaves behind speaks for it."""
    top = _top(client, repo_id, copied)
    made = next((e.get("mtime") for e in top if e["name"] == DONE_FILE), None)
    where = copied if folder is None else folder
    for name in (e["name"] for e in top if where == copied and e["name"] in _MADE_BY_USE):
        if name != "log" or _has_an_entry(client, repo_id, f"{copied}/log"):          # a ``log`` folder of the person's own is copied with the rest
            return True
    if not isinstance(made, (int, float)):
        return False
    stack = [where]
    while stack:
        path = stack.pop()
        for entry in (_top if path == where else _listing)(client, repo_id, path):
            if entry.get("type") == "dir":
                stack.append(f"{path}/{entry['name']}")
            elif isinstance(entry.get("mtime"), (int, float)) and entry["mtime"] > made:
                return True
    return False


def existing(client: SeafileClient, repo_id: str, folder: str) -> "str | None":
    """The newest complete copy of *folder* an earlier run made, or ``None``."""
    return next((path for path, complete in reversed(copies(client, repo_id, folder)) if complete), None)


def copy(client: SeafileClient, repo_id: str, folder: str, *, skip: "tuple[str, ...]" = (), say: "Callable[[str], None]", confirm: "Callable[[], None] | None" = None) -> str:
    """Copy *folder* (without the top names in *skip*) beside itself under a name nothing has, check every file and size, and return the copy's path.  *confirm* is asked before the copy
    is marked complete and raises when what was copied is not what should be kept."""
    folder = folder.rstrip("/")
    before = tree(client, repo_id, folder, skip)
    if not before:          # an empty copy matches an empty listing, and was marked complete (W385)
        raise BackupError(f"{folder or 'the library'} listed nothing to copy, so no copy was made: run the command again")
    parent = _places(folder, 1)[0]
    taken = {str(e["name"]) for e in _listing(client, repo_id, parent)}
    # after the highest there is, so that the newest copy always has the highest number
    there = [path.rsplit("/", 1)[-1] for path, _ in copies(client, repo_id, folder)]
    first = _places(folder, 1)[1]
    n = 1 + max((1 if name == first else int(name[len(first) + 1:]) for name in there), default=0)
    while _places(folder, n)[1] in taken:
        n += 1
    target = f"{parent}/{_places(folder, n)[1]}"
    for earlier, complete in copies(client, repo_id, folder):
        if used(client, repo_id, earlier):
            say(f"The copy from an earlier run at '{earlier.strip('/')}' was written to since it was made: it is a repository in use, so it is left alone.")
        else:
            say(f"A {'copy' if complete else 'partial copy'} from an earlier run is at '{earlier.strip('/')}'; it counts against the quota: delete it when you do not need it.")
    say(f"Copying the folder as it is to {target} (inside the library; no data is sent)...")
    client.mkdir_p(repo_id, target)
    names = sorted({p.split("/", 1)[0] for p in before})
    for i in range(0, len(names), _BATCH):
        try:
            client.copy_entries(repo_id, folder or "/", names[i:i + _BATCH], target)
        except SeafileAPIError as exc:
            raise BackupError(f"could not copy {folder or 'the library'} to {target} on the server ({exc})") from exc
    after = tree(client, repo_id, target)
    if after != before:
        missing = sorted(set(before) - set(after))
        raise BackupError(f"the copy at {target} does not match the original ({len(missing)} file(s) missing"
                          f"{', for example ' + missing[0] if missing else ', or sizes differ'})")
    if confirm is not None:
        confirm()
    note = (f"A copy of {folder or 'this library'} as it was before the upgrade to git-remote-seafile 0.12, every file checked.\n"
            "To go back, use this folder with the old version, or rename the upgraded folder away and give this one its name.\n"
            "It counts against the library's quota: delete it when you are satisfied with the upgrade.\n")
    client.upload_file(repo_id, target, DONE_FILE, note.encode("utf-8"), replace=False)
    return target


def steps(folder: str, copied: str) -> str:
    """How to go back with the copy, in words for the person."""
    folder = folder.strip("/")
    if not folder:
        return f"The library as it was is in the folder '{copied.strip('/')}'. To go back, point the old version at that folder."
    name = folder.rsplit("/", 1)[-1]
    return (f"The folder as it was is now also at '{copied.strip('/')}'. To go back: point the old version at that path, or in the web interface rename '{name}' to '{name}-upgraded' "
            f"and '{copied.rsplit('/', 1)[-1]}' to '{name}'. All of the folder goes back, another repository or store inside it too. Delete the copy when you are satisfied: it counts against the quota.")
