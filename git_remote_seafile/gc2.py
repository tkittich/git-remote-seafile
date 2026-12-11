"""``gc`` for a repository in format 2 (DESIGN_0.12_REDESIGN.md 3.6, 3.7): forget what is old enough, sweep uploads nobody named, merge small packs.

Every delete follows the same two steps: **an entry that no longer names the file is written and read back as ours, then the file is deleted.**
A delete may then be late or sent twice and costs nothing, because no entry names the file and no name is used twice.  A list that cannot be read
and hash-checked means nothing is forgotten and nothing is swept in that run.  Nothing outside the allowed names is ever deleted, whatever a list says.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any, Callable

from . import lists2, repolog
from .client import SeafileClient
from .client_base import NotAFileError

DAY = 86400.0
#: How long a retired list is kept before its files are deleted, by kind (3.6.3).  *Damaged* is never forgotten.
KEEP_SECONDS = {"replaced": 1 * DAY, "removed": 30 * DAY}
#: Uploads that started below a log number older than this are swept when nothing names them (3.6.6).
FLOOR_AGE = 90 * DAY

#: What a list may make this tool delete: the old layout's packs and ref folders, and replaced packs of format 2.  Nothing else, whatever a list says.
_DELETABLE = re.compile(r"(?:objects/pack/pack-[0-9a-f-]+\.(?:pack|idx)|objects/pack2/pack-[0-9a-z._-]+\.(?:pack|idx)|refs\.pre2-[0-9a-f]+/)")
_START = re.compile(r"-(\d+)-[0-9a-f]{8}\.(?:pack|idx)$")


@dataclass
class Report:
    forgotten: int = 0
    deleted: int = 0
    swept: int = 0
    kept: str = ""
    notes: "list[str] | None" = None

    def note(self, text: str) -> None:
        if self.notes is None:
            self.notes = []
        self.notes.append(text)


def _entry_times(client: SeafileClient, repo_id: str, base: str, numbers: "set[int]") -> "dict[int, float]":
    """The server's time on each log entry file asked for (its listed modification time), by number."""
    found: dict[int, float] = {}
    for shard in sorted({n // repolog.SHARD_SIZE for n in numbers}):
        folder = f"{base}/log/{shard}"
        for entry in client.list_dir(repo_id, folder, fresh=True):
            if isinstance(entry, dict) and str(entry.get("name", "")).isdigit() and int(entry["name"]) in numbers:
                mtime = entry.get("mtime")
                if isinstance(mtime, (int, float)):
                    found[int(entry["name"])] = float(mtime)
    return found


def _listed_names(client: SeafileClient, repo_id: str, base: str, state: repolog.State) -> "dict[str, list[str]] | None":
    """``{list file: its names}`` of every retired list, or ``None`` when one cannot be read and hash-checked."""
    out: dict[str, list[str]] = {}
    for item in state.retired:
        try:
            out[item.name] = lists2.read_list(client, repo_id, base, item.name, item.sha256)
        except Exception:      # an unreadable list proves nothing about what it named: the whole run forgets and sweeps nothing
            return None
    return out


def forget(client: SeafileClient, repo_id: str, repo_path: str, report: Report, *, now: "float | None" = None,
           say: Callable[[str], None] = lambda text: None) -> None:
    """Drop every retired list that is old enough from the log, then delete the files it listed."""
    base = repo_path.rstrip("/")
    head = repolog.read_head(client, repo_id, base)
    if head is None or head.seq < 0 or not head.state.retired:
        return
    lists = _listed_names(client, repo_id, base, head.state)
    if lists is None:
        report.note("a retired list could not be read, so nothing was forgotten or swept in this run")
        return
    now = client.get_server_time() if now is None else now
    times = _entry_times(client, repo_id, base, {r.since for r in head.state.retired})
    due = [r for r in head.state.retired
           if r.kind in KEEP_SECONDS and r.since in times and now - times[r.since] >= KEEP_SECONDS[r.kind]]
    if not due:
        return
    dropped = {r.name for r in due}

    def change(state: "repolog.State | None") -> repolog.State:
        assert state is not None
        return replace(state, retired=tuple(r for r in state.retired if r.name not in dropped))

    try:
        won = repolog.commit(client, repo_id, base, change)
    except repolog.OutcomeUnknown as exc:
        report.note(str(exc))
        return
    # Only now, and only what the entry just read back no longer names.
    named = {p.name for p in won.state.packs} | {i.name for i in won.state.indexes}
    for item in due:
        report.forgotten += 1
        for name in lists[item.name]:
            if not _DELETABLE.fullmatch(name):
                report.note(f"{name} is in a retired list and is not a name this tool deletes: left alone")
                continue
            leaf = name.rsplit("/", 1)[-1]
            if name.startswith("objects/pack2/") and (leaf in named or leaf.removesuffix(".idx") + ".pack" in named):
                report.note(f"{name} is named by the log again: left alone")
                continue
            if _delete(client, repo_id, f"{base}/{name}"):
                report.deleted += 1
            else:
                report.note(f"{name} could not be deleted; a later run tries again")
    say(f"Forgot {report.forgotten} retired list(s), deleted {report.deleted} file(s).")


def _delete(client: SeafileClient, repo_id: str, path: str) -> bool:
    """Delete one file, or one ``refs.pre2-`` folder; ``True`` when it is gone (a name that was already gone counts)."""
    if path.endswith("/"):
        return client.delete_entry(repo_id, path.rstrip("/"))
    try:
        client.delete_file_checked(repo_id, path)
    except NotAFileError:
        return False
    except Exception:
        return False
    return True


def sweep(client: SeafileClient, repo_id: str, repo_path: str, report: Report, *, now: "float | None" = None) -> None:
    """Raise the floor to the newest entry that is itself over 90 days old, then delete the packs in ``objects/pack2`` that no entry names and that started below it."""
    base = repo_path.rstrip("/")
    head = repolog.read_head(client, repo_id, base)
    if head is None or head.seq < 0:
        return
    if _listed_names(client, repo_id, base, head.state) is None:
        report.note("a retired list could not be read, so nothing was forgotten or swept in this run")
        return
    now = client.get_server_time() if now is None else now
    times = _entry_times(client, repo_id, base, set(range(max(0, head.seq - 2000), head.seq + 1)))
    old = [n for n, t in times.items() if now - t >= FLOOR_AGE]
    if not old:
        return
    floor = max(old)
    if floor > head.state.floor:
        try:
            head = repolog.commit(client, repo_id, base, lambda state: replace(state, floor=max(floor, state.floor)))
        except repolog.OutcomeUnknown as exc:
            report.note(str(exc))
            return
    named = {p.name for p in head.state.packs}
    named |= {n[:-5] + ".idx" for n in named}
    retired_names: set[str] = set()
    lists = _listed_names(client, repo_id, base, head.state) or {}
    for names in lists.values():
        retired_names |= {n.rsplit("/", 1)[-1] for n in names}
    for entry in client.list_dir(repo_id, f"{base}/objects/pack2", fresh=True):
        name = entry.get("name", "") if isinstance(entry, dict) else ""
        match = _START.search(name)
        if not match or name in named or name in retired_names or entry.get("type") == "dir":
            continue
        if int(match.group(1)) < head.state.floor and _delete(client, repo_id, f"{base}/objects/pack2/{name}"):
            report.swept += 1


def gc(client: SeafileClient, repo_id: str, repo_path: str, *, say: Callable[[str], None] = lambda text: None,
       now: "float | None" = None) -> Report:
    """One ``gc`` of a repository in format 2: forget, then sweep."""
    report = Report()
    forget(client, repo_id, repo_path, report, now=now, say=say)
    sweep(client, repo_id, repo_path, report, now=now)
    return report


def summary(report: Report) -> str:
    parts = [f"forgot {report.forgotten} retired list(s)", f"deleted {report.deleted} old file(s)", f"swept {report.swept} unnamed upload(s)"]
    text = "gc: " + ", ".join(parts) + "."
    if report.notes:
        text += " Notes: " + "; ".join(report.notes) + "."
    return text


__all__: list[Any] = ["Report", "forget", "gc", "summary", "sweep"]
