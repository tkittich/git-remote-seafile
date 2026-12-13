"""``upgrade seafile://<library> --all``: every repository of a library, found, shown and converted one at a time.

A folder is taken for a repository only when it holds ``objects/`` with a pack folder **and** ``refs/`` or ``log/``; for a file store when it holds ``.seafile-store``.  Nothing else is
touched.  Stores are listed with the commands that convert them, not converted: the names of their files come from records of the machine that runs ``sfblob upgrade``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from . import backup, doctor2, upgrade2
from .client import SeafileAPIError

#: folders looked into before the search gives up: a library of code holds far fewer
MAX_FOLDERS = 20_000


@dataclass
class Found:
    repositories: "list[str]"          # folder paths ("" is the library itself)
    stores: "list[str]"


def _folders(entries: "list[dict[str, Any]]") -> "set[str]":
    return {str(e.get("name")) for e in entries if e.get("type") == "dir"}


def _is_copy(name: str) -> bool:
    """A backup an upgrade made: never upgraded itself."""
    stem, _, number = name.rpartition("-")
    return name.startswith(backup.ROOT_NAME) or name.endswith(backup.SUFFIX) or (number.isdigit() and stem.endswith(backup.SUFFIX))


def find(client: Any, repo_id: str, start: str = "") -> Found:
    """The repositories and stores under *start*; neither is looked into, and backup copies are left out."""
    found = Found([], [])
    queue, looked = [start.rstrip("/")], 0
    while queue:
        folder = queue.pop(0)
        looked += 1
        if looked > MAX_FOLDERS:
            raise upgrade2.UpgradeError(f"more than {MAX_FOLDERS:,} folders under {start or 'the library'}: name a folder, as in upgrade seafile://<library>/<folder> --all")
        entries = [e for e in client.list_dir(repo_id, folder or "/", fresh=True) if isinstance(e, dict)]
        names, folders = {str(e.get("name")) for e in entries}, _folders(entries)
        if ".seafile-store" in names:
            found.stores.append(folder)
            continue
        if "objects" in folders and folders & {"refs", "log"}:
            inside = _folders([e for e in client.list_dir(repo_id, f"{folder}/objects", fresh=True) if isinstance(e, dict)])
            if inside & {"pack", "pack2"}:
                found.repositories.append(folder)
                continue
        queue.extend(f"{folder}/{name}" for name in sorted(folders) if not _is_copy(name) and name != ".git-lock.d")
    return found


def run(client: Any, repo_id: str, library: str, start: str, *, say: Callable[[str], None], confirm: "Callable[[str], bool] | None",
        dry_run: bool = False, no_backup: bool = False, allow_low_disk: bool = False) -> int:
    """Show every repository of the library and, unless *dry_run*, convert the old ones after one question.  Returns the number that failed."""
    say("Looking for repositories and file stores...")
    found = find(client, repo_id, start)
    url = f"seafile://{library}"
    old: "list[str]" = []
    needed = 0
    failed: "list[str]" = []
    for folder in found.repositories:
        name = url + folder
        try:
            state, lines = upgrade2.describe(client, repo_id, folder)
            if state == "old":
                size = 0 if no_backup else backup.total(backup.tree(client, repo_id, folder, (".git-lock.d",)))
                needed += size
                old.append(folder)
                say(f"  {name}: old format" + (f", {size:,} bytes to copy first" if size else ""))
            elif state == "strays":
                old.append(folder)
                say(f"  {name}: converted, and an older version wrote into it since")
            else:
                say(f"  {name}: {'already converted' if state == 'upgraded' else 'empty'}")
        except (upgrade2.UpgradeError, SeafileAPIError) as exc:
            failed.append(name)
            say(f"  {name}: cannot be looked at ({exc})")
    for folder in found.stores:
        say(f"  {url}{folder}: a file store, converted with: sfblob init {url}{folder} ; sfblob upgrade")
    if not found.repositories:
        say("No repository was found.")
    if not old:
        return len(failed)
    if needed:
        say(f"The copies need {needed:,} bytes of quota in all.")
        short = upgrade2.quota_short(client, needed)
        if short:
            say(f"Warning: {short}: free space first, or add --no-backup")
            if not dry_run:
                raise upgrade2.UpgradeError("not started: " + short)
    if dry_run:
        for folder in old:
            say(f"Checking {url}{folder}...")
            try:
                say("  " + upgrade2.upgrade(client, repo_id, folder, say=lambda line: say("  " + line), check_only=True, no_backup=no_backup, allow_low_disk=allow_low_disk))
            except (upgrade2.UpgradeError, SeafileAPIError) as exc:
                failed.append(url + folder)
                say(f"  would not go through: {exc}")
        stopped = sum(1 for name in failed if name[len(url):] in old)
        say(f"{len(old) - stopped} of {len(old)} would go through. Nothing was changed.")
        return len(failed)
    if confirm is not None and not confirm(f"Convert {len(old)} repositories? Every machine that uses them must be on 0.12 first."):
        raise upgrade2.UpgradeError("not started: nothing was changed (answer y, or add --yes to run it without a terminal)")
    for number, folder in enumerate(old, 1):
        say(f"[{number}/{len(old)}] {url}{folder}")
        try:
            say(upgrade2.upgrade(client, repo_id, folder, say=say, confirm=confirm, no_backup=no_backup, allow_low_disk=allow_low_disk))
            bad = [text for level, text in (doctor2.check(client, repo_id, folder) or []) if level == "FAIL"]
            if bad:
                failed.append(url + folder)
                say(f"Error: {url}{folder} was converted and then did not check: {bad[0]}")
        except (upgrade2.UpgradeError, SeafileAPIError) as exc:
            failed.append(url + folder)
            say(f"Error: {url}{folder} was not converted: {exc}")
    converted = len(old) - sum(1 for name in failed if name[len(url):] in old)
    say(f"{converted} of {len(old)} converted." + (f" Not converted: {', '.join(failed)}. Run the same command again when that is put right." if failed else ""))
    return len(failed)
