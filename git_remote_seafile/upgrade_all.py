"""``upgrade seafile://<library> --all``: every repository of a library, found, shown and converted one at a time.

A folder is taken for a repository only when it holds ``objects/`` with a pack folder **and** ``refs/`` or ``log/``; for a file store when it holds ``.seafile-store``.  Nothing else is
touched.  Stores are listed with the commands that convert them, not converted: the names of their files come from records of the machine that runs ``sfblob upgrade``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from . import backup, doctor2, repolog, upgrade2
from .client import SeafileAPIError, SeafileClient
from .url import path_as_typed, shell_quote, with_url

#: folders looked into before the search gives up: a library of code holds far fewer
MAX_FOLDERS = 20_000


#: what a repository holds: not looked into when the folder the search starts at is one itself
_INSIDE = {"objects", "refs", "log", "lists2", "payload", "payload2", "lfs", ".git-lock.d", "grs-tmp"}


@dataclass
class Found:
    repositories: "list[str]"          # folder paths ("" is the library itself)
    stores: "list[str]"
    skipped: "list[tuple[str, str]]"          # folders that look like a repository and are git's own, with the reason
    copies: "list[str]"          # repositories and stores in a backup copy that nobody wrote to since it was made


def _folders(entries: "list[dict[str, Any]]") -> "set[str]":
    return {str(e.get("name")) for e in entries if e.get("type") == "dir"}


def _is_copy(name: str) -> bool:
    """The name of a backup an upgrade made.  Whether it is only that, ``backup.used`` says: going back is using the copy."""
    stem, _, number = name.rpartition("-")
    return name.startswith(backup.ROOT_NAME) or name.endswith(backup.SUFFIX) or (number.isdigit() and stem.endswith(backup.SUFFIX))


def find(client: SeafileClient, repo_id: str, start: str = "") -> Found:
    """The repositories and stores under *start*; neither is looked into.  What is in a backup copy counts when somebody wrote to it since (upgrade review 2026-12-25, 3); else it is listed apart."""
    found = Found([], [], [], [])
    upgrade2.require_folder(client, repo_id, start.rstrip("/"))
    queue: "list[tuple[str, str | None]]" = [(start.rstrip("/"), None)]          # (folder, the backup copy it is in)
    looked = 0
    while queue:
        folder, copied = queue.pop(0)
        looked += 1
        if looked > MAX_FOLDERS:
            raise upgrade2.UpgradeError(f"more than {MAX_FOLDERS:,} folders under {start or 'the library'}: name a folder, as in upgrade seafile://<library>/<folder> --all")
        entries = upgrade2._agreed(client, repo_id, folder or "/")          # asked until the answers agree: one that is short left a repository out, and "all converted" was said (W799); one that cannot be read stops the search: left out, it was never said (W384)
        names, folders = {str(e.get("name")) for e in entries}, _folders(entries)
        if ".seafile-store" in names:
            (found.stores if copied is None or backup.used(client, repo_id, copied, folder) else found.copies).append(folder)
            continue
        if "objects" in folders and (folders & {"refs", "log"} or any(n.startswith("refs.pre2-") for n in folders)):          # refs moved aside, and the run stopped before the log: half upgraded, and the single upgrade finishes it
            inside = _folders(upgrade2._agreed(client, repo_id, f"{folder}/objects"))
            if inside & {"pack", "pack2"}:
                reason = upgrade2.git_folder(client, repo_id, folder) if "log" not in folders else None
                if reason:
                    found.skipped.append((folder, reason))
                    continue
                if copied is not None and not backup.used(client, repo_id, copied, folder):
                    found.copies.append(folder)
                    continue
                found.repositories.append(folder)
                if folder != start.rstrip("/"):          # the folder named, or the library itself, may hold others beside its own files
                    continue
                folders = {n for n in folders if n not in _INSIDE and not n.startswith("refs.pre2-")}
        queue.extend((f"{folder}/{name}", copied or (f"{folder}/{name}" if _is_copy(name) else None)) for name in sorted(folders) if name != ".git-lock.d")
    return found


def _named(say: "Callable[[str], None]", name: str, indent: str = "") -> "Callable[[str], None]":
    """*say* for the lines about one repository: a command they advise names it."""
    return lambda line: say(indent + with_url(line, name))


def _unlooked_note(count: int) -> str:
    return f" {count} could not be looked at." if count else ""


def _dry_run(client: SeafileClient, repo_id: str, url: str, old: "list[str]", say: "Callable[[str], None]", no_backup: bool) -> "list[str]":
    """Check every repository of *old* without changing it; the ones whose upgrade would not go through."""
    failed: "list[str]" = []
    for folder in old:
        say_here = _named(say, url + path_as_typed(folder))
        say(f"Checking {url}{path_as_typed(folder)}...")
        try:
            say_here("  " + upgrade2.upgrade(client, repo_id, folder, say=_named(say, url + path_as_typed(folder), "  "), check_only=True, no_backup=no_backup))
        except Exception as exc:          # noqa: BLE001 - said, counted, and the others are still looked at
            failed.append(url + path_as_typed(folder))
            say_here(f"  would not go through: {exc}")
    return failed


def _what_stopped(client: SeafileClient, repo_id: str, url: str, folder: str, exc: Exception, late: bool) -> "tuple[str, str]":
    """``(which list of the summary, what to say)`` of an upgrade that raised.  Whether it was converted is what its log says, not how the run ended (upgrade review 2026-12-25, 1)."""
    if late:
        return "Not taken in", f"Error: {url}{path_as_typed(folder)} was converted before, and what an older version wrote into it since was not taken in: {exc}"
    try:
        converted = repolog.has_entries(client, repo_id, folder)
    except (SeafileAPIError, OSError) as unread:
        return "Not known", f"Error: {url}{path_as_typed(folder)} stopped, and it cannot be told whether it was converted ({unread}): {exc}"
    if converted:
        return "Converted, but to be checked", f"Error: {url}{path_as_typed(folder)} was converted, and then something failed ({exc}): run 'git-remote-seafile doctor {shell_quote(url + path_as_typed(folder))}'"
    return "Not converted", f"Error: {url}{path_as_typed(folder)} was not converted: {exc}"


def _convert(client: SeafileClient, repo_id: str, url: str, old: "list[str]", late: "set[str]", failed: "list[str]", unlooked: int, *, say: Callable[[str], None],
             confirm: "Callable[[str], bool] | None", no_backup: bool) -> int:
    """Convert each of *old* and say how it went; the number that needs a person, those in *failed* already (they could not be looked at) included."""
    unchecked: "list[str]" = []          # converted, and the look afterwards failed or found something wrong
    lists: "dict[str, list[str]]" = {"Not converted": failed, "Not taken in": [], "Not known": [], "Converted, but to be checked": unchecked}
    for number, folder in enumerate(old, 1):
        say_here = _named(say, url + path_as_typed(folder))          # an advised command names this repository
        say(f"[{number}/{len(old)}] {url}{path_as_typed(folder)}")
        converted_it = False
        try:
            say_here(upgrade2.upgrade(client, repo_id, folder, say=say_here, confirm=confirm, no_backup=no_backup))
            converted_it = True
            checked = doctor2.check(client, repo_id, folder)          # ``None``: there is no log, so nothing was converted (the single ``upgrade`` calls that an error)
            bad = ["it has no log after the upgrade"] if checked is None else [text for level, text in checked if level == "FAIL"]
            if bad:
                unchecked.append(url + path_as_typed(folder))
                say_here(f"Error: {url}{path_as_typed(folder)} was converted and then did not check: {bad[0]}")
        except Exception as exc:          # noqa: BLE001 - said, counted, and the next one still runs
            if converted_it:          # only the look after it failed: not "was not converted" (W392)
                unchecked.append(url + path_as_typed(folder))
                say(f"Error: {url}{path_as_typed(folder)} was converted, but could not be checked afterwards ({exc}): run 'git-remote-seafile doctor {shell_quote(url + path_as_typed(folder))}'")
            else:
                what, text = _what_stopped(client, repo_id, url, folder, exc, folder in late)
                lists[what].append(url + path_as_typed(folder))
                say_here(text)
    converted = len(old) - sum(1 for what in ("Not converted", "Not taken in", "Not known") for name in lists[what] if name in {url + path_as_typed(folder) for folder in old})
    again = " Run the same command again when that is put right." if any(lists.values()) else ""
    say(f"{converted} of {len(old) + unlooked} converted.{_unlooked_note(unlooked)}" + "".join(f" {what}: {', '.join(names)}." for what, names in lists.items() if names) + again)
    return sum(len(names) for names in lists.values())


def run(client: SeafileClient, repo_id: str, url: str, start: str, *, say: Callable[[str], None], confirm: "Callable[[str], bool] | None",
        dry_run: bool = False, no_backup: bool = False) -> int:
    """Show every repository of the library and, unless *dry_run*, convert the old ones after one question.  Returns the number that failed."""
    say("Looking for repositories and file stores...")
    found = find(client, repo_id, start)
    old: "list[str]" = []
    late: "set[str]" = set()          # those of *old* that are converted already and hold something an older version wrote since
    needed = 0
    failed: "list[str]" = []
    unlooked = 0          # these are in *failed* too: they may need the upgrade, so no count may leave them out
    for folder in found.repositories:
        name = url + path_as_typed(folder)
        try:
            state, lines = upgrade2.describe(client, repo_id, folder)
            if state == "old":
                size = upgrade2.room_needed(client, repo_id, folder, no_backup)
                needed += size
                old.append(folder)
                say(f"  {name}: old format" + (f", {size:,} bytes to copy" if size else "") + (" (the library itself)" if not folder else ""))
            elif state == "strays":
                old.append(folder)
                late.add(folder)
                say(f"  {name}: converted, and an older version wrote into it since")
            else:
                say(f"  {name}: {'already converted' if state == 'upgraded' else 'empty'}")
        except Exception as exc:          # noqa: BLE001 - one repository that cannot be looked at must not hide the rest
            failed.append(name)
            unlooked += 1
            say(f"  {name}: cannot be looked at ({with_url(str(exc), name)})")
    for folder, reason in found.skipped:
        say(f"  {url}{path_as_typed(folder)}: left alone, a git folder copied into the library ({reason})")
    for folder in found.stores:
        say(f"  {url}{path_as_typed(folder)}: a file store, converted with two commands: sfblob init {shell_quote(url + path_as_typed(folder))}, then sfblob upgrade")
    for folder in found.copies:
        say(f"  {url}{path_as_typed(folder)}: left alone, a backup copy nobody wrote to since it was made. If an older version uses it, convert it by its address, without --all")
    if not found.repositories:
        say("No repository was found.")
    if not old:
        if failed:
            say(f"{len(failed)} could not be looked at: {', '.join(failed)}. Nothing was changed. Run the same command again when that is put right.")
        return len(failed)
    if needed:
        say(f"The upgrades copy {needed:,} bytes inside the library in all.")
        short = upgrade2.quota_short(client, needed)
        if short:
            say(f"Warning: {short}: free space first" + ("" if no_backup else ", or add --no-backup"))
            if not dry_run:
                raise upgrade2.UpgradeError("not started: " + short)
    if dry_run:
        failed += _dry_run(client, repo_id, url, old, say, no_backup)
        say(f"{len(old) + unlooked - len(failed)} of {len(old) + unlooked} would go through.{_unlooked_note(unlooked)} Nothing was changed.")
        return len(failed)
    if confirm is not None and not confirm(f"Convert {len(old)} repositories? Every machine that uses them must be on 0.12 first."):
        raise upgrade2.UpgradeError("not started: nothing was changed (answer y, or add --yes to run it without a terminal)")
    return _convert(client, repo_id, url, old, late, failed, unlooked, say=say, confirm=confirm, no_backup=no_backup)
