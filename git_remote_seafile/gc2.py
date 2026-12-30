"""``gc`` for a repository in format 2 (DESIGN_0.12_REDESIGN.md 3.6, 3.7): forget what is old enough, sweep uploads nobody named, merge small packs.

Every delete follows the same two steps: **an entry that no longer names the file is written and read back as ours, then the file is deleted.**
A delete may then be late or sent twice and costs nothing, because no entry names the file and no name is used twice.  A list that cannot be read
and hash-checked means nothing is forgotten and nothing is swept in that run.  Nothing outside the allowed names is ever deleted, whatever a list says.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Iterable

from . import fence2, git_util, lists2, numbering, payload2, repolog
from .client import SeafileClient
from .leftovers import files_left_in, large_files_of, packs_of
from .listing import entries_of, holds_the_object, same_file
from .client_base import NotAFileError, SeafileAPIError

DAY = 86400.0
#: How long a retired list is kept before its files are deleted, by kind (3.6.3).  *Damaged* is never forgotten.
KEEP_SECONDS = {"replaced": 1 * DAY, "removed": 30 * DAY}
#: Uploads that started below a log number older than this are swept when nothing names them (3.6.6).
FLOOR_AGE = 90 * DAY

#: What a list may make this tool delete: the old layout's packs (whatever stem an earlier version gave them: ``pack-tail-``, ``pack-gc<run>-``, ``pack-repair-``; W572) and ref folders, and replaced packs of format 2.  Nothing else, whatever a list says.
_DELETABLE = re.compile(r"(?:objects/pack/pack-[0-9a-z._-]+\.(?:pack|idx)|objects/pack2/pack-[0-9a-z._-]+\.(?:pack|idx)|refs\.pre2-[0-9a-f]+/|payload2/[0-9a-f]{2}/[0-9a-f]{64}(?:-\d+-[0-9a-f]{8}|\.gc-[0-9a-f]{16})?|lists2/(?:removed|replaced|retired|damaged|deleting|seen)-\d+-[0-9a-f]{8}|payload/objects/[0-9a-f]{2}/[0-9a-f]{64}(?:\.gc-[0-9a-f]{16})?|lists2/index-\d+-[0-9a-f]{8})")
_START = re.compile(r"-(\d+)-[0-9a-f]{8}\.(?:pack|idx)$")


SWEEP_WINDOW = 2000          # entries read at a time when looking for the newest one over 90 days old


NO_SERVER_CLOCK = "the server sends no Date header, so it cannot be told how old anything is by two clocks: nothing is deleted by age"


@dataclass
class _Clocks:
    """"Now" by two clocks that do not share a fault: the server's (its ``Date`` header, set against the times it lists on files) and this machine's.

    A month or 90 days is over only when both say so (A9 of the second review round): one clock that is wrong, a server node that stepped or a laptop
    that did, can only delay a delete.  Entries carry their writer's clock (``at``) for the machine side.  A caller that passes its own *now* (a test)
    sets both."""

    server: float
    machine: float
    given: bool = False

    @staticmethod
    def read(client: SeafileClient, now: "float | None") -> "_Clocks":
        if now is not None:
            return _Clocks(now, now, True)
        server = client.get_server_time()
        return _Clocks(server if client.server_time_measured else float("-inf"), time.time())          # no Date header: this machine's clock alone would decide, so nothing is old


def _old_enough(client: SeafileClient, repo_id: str, base: str, report: "Report", clocks: _Clocks, seq: int, listed: float, age: float, what: str) -> bool:
    """Whether *age* has passed since entry *seq*, by the server's listed time AND by the clock of the machine that wrote the entry.  The second is read only when
    the first says yes, and an entry with no clock of its own (``at`` 0) is judged by the first alone."""
    if clocks.server == float("-inf"):
        report.wait(NO_SERVER_CLOCK)
        return False
    if clocks.server - listed < age:
        return False
    at = repolog.entry_at(client, repo_id, base, seq)
    if at and clocks.machine - at < age:
        report.wait(f"the server's times say {what} is old enough and this machine's clock does not (entry {seq}): left for a run where the two agree")
        return False
    return True


@dataclass
class Report:
    forgotten: int = 0
    deleted: int = 0
    swept: int = 0
    merged: int = 0
    moved: int = 0
    kept: str = ""
    notes: "list[str] | None" = None
    waiting: "list[str] | None" = None          # said, but nothing for the person to fix: the exit code stays 0
    said_undeletable: bool = False          # the first delete that failed was noted; the note speaks for the others

    def wait(self, text: str) -> None:
        if self.waiting is None:
            self.waiting = []
        if text not in self.waiting:
            self.waiting.append(text)

    def note(self, text: str) -> None:
        if self.notes is None:
            self.notes = []
        if text not in self.notes:          # two parts of one run can meet the same thing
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


#: The name ``upgrade`` copies an old pack or index under, in ``objects/pack2`` (it carries no start number: entry 0 names it).
_OLD_NAME_COPY = re.compile(r"pack-[0-9a-f]{40,64}\.(?:pack|idx)")


def _unread_before(client: SeafileClient, repo_id: str, base: str, state: repolog.State) -> int:
    """The entry number below which an upload may have been named by a retired list that could not be read and was set aside by ``repair``: nothing that started below it is swept.

    A damaged list says so (``unread_before``).  Without this a set-aside list's files, still inside their hold of a day or a month, were swept at once whenever the floor was past them
    (round 8, R5-1).  The cost is that an orphan upload below it is never swept: a leak, never a loss."""
    guard = 0
    for item in state.retired:
        if item.kind == "damaged":
            said = lists2.read_body(client, repo_id, base, item.name, item.sha256).get("unread_before", [])
            if not isinstance(said, list) or not all(isinstance(v, str) and v.isdigit() for v in said):          # a delete guard of another shape is refused, never read as a lower one (round 12, P5-12: "150" read as 5, [150] as 0)
                raise lists2.DamagedList(f"the damaged list {item.name} says 'unread_before' in a shape this version does not know ({said!r}): nothing is swept until it is understood. Run 'git-remote-seafile doctor <url>'")
            for value in said:
                guard = max(guard, int(value) + 1)          # one above what the list says: an rc8 to rc11 ``repair`` wrote ``since`` itself, and an upload of that entry starts AT it (round 12, P1-13: cured in the reader, no format change; a leak of one entry's orphans, never a loss)
    return guard


def _listed_names(client: SeafileClient, repo_id: str, base: str, head: repolog.Head, known: "dict[str, list[str]] | None" = None) -> "tuple[repolog.Head, dict[str, list[str]] | str]":
    """``(head, {list file: its names})`` of every retired list *head* names, or in place of the names why one cannot be read and hash-checked, with what to do.  The head is a newer one when another cleanup
    forgot a list meanwhile (``repolog.settled``).  *known*: lists read before (a name is used once, so what it held then it holds now)."""
    out: dict[str, list[str]] = dict(known or {})
    why: "dict[str, str]" = {}

    def unreadable(state: repolog.State) -> "set[str]":
        bad: "set[str]" = set()
        for item in state.retired:
            if item.name not in out:
                try:
                    out[item.name] = lists2.read_list(client, repo_id, base, item.name, item.sha256)
                except Exception as exc:      # an unreadable list proves nothing about what it named: the whole run forgets and sweeps nothing
                    bad.add(item.name)
                    why[item.name] = lists2.way_on(exc, "run gc again")
        return bad

    head, bad = repolog.settled(client, repo_id, base, head, unreadable)
    return head, why[min(bad)] if bad else {item.name: out[item.name] for item in head.state.retired}


def _recheck(client: SeafileClient, repo_id: str, base: str, observed: repolog.Head, work: "Iterable[repolog.Retired]" = (), *, packs: bool = False) -> Callable[[], None]:
    """What must still be true just before a delete: a restore between requests invalidates the decision even inside one folder (R13-01), and so does its acceptance on another machine, which
    writes a normal entry and starts the wait of every retired list again.  *work*: the lists whose files are being deleted; each must still be judged by the entry it was aged by.  One that
    another gc has forgotten meanwhile had all its files deleted, so it says nothing.  *packs*: packfiles are among them, and a branch that a ``repair`` found broken meanwhile may need them."""
    since = {r.name: r.since for r in work}

    def check() -> None:
        current = repolog.writer_head(client, repo_id, base)
        repolog.check_not_rolled_back(client, repo_id, base, current, (observed.seq, observed.digest))
        assert current is not None          # a log that is gone was refused above
        fence2.require_nothing_waiting(client, repo_id, base, current.state)
        repolog.require_nothing_gone(client, repo_id, base, current.state, "nothing more is deleted")          # what is about to go may be the last copy
        if packs and current.state.broken:
            raise repolog.LogError(f"{', '.join(current.state.broken[:3])} was recorded as broken while this ran, so no more packfiles are deleted: run `repair` in a clone that has the history")
        for r in current.state.retired:
            if since.get(r.name, r.since) != r.since:
                raise repolog.LogError(f"the wait of the retired list {r.name} was started again while this ran (another machine accepted a library restore, at entry {r.since}), "
                                       "so nothing more is deleted: run gc again")

    return check


def _index_lost_at(client: SeafileClient, repo_id: str, base: str, state: repolog.State) -> int:
    """The start of the newest `repair` that set an index aside, or a *damaged* list, which may have said so; or -1.  By the number in the list's own name: an accepted restore gives a list another ``since``."""
    return max((_start_of_list(item.name) for item in state.retired
                if item.kind == "damaged" and any(name.startswith((f"{lists2.FOLDER}/index-", f"{lists2.FOLDER}/damaged-")) for name in lists2.read_list(client, repo_id, base, item.name, item.sha256))), default=-1)


def _start_of_list(name: str) -> int:
    match = re.fullmatch(r"[a-z]+-(\d+)-[0-9a-f]+", name)
    return int(match.group(1)) if match else 0          # a name of another shape counts as the oldest: kept


class _LastCopies:
    """Whether a large file on a retired list may be the last whole copy of one the repository still lists: the listed copy can have been damaged, or deleted by hand, since a cleanup
    took this one out of use (W600)."""

    def __init__(self, client: SeafileClient, repo_id: str, base: str, names: "dict[str, list[str]]", lost: "Iterable[str]") -> None:
        self.client, self.repo_id, self.base, self.names, self.lost = client, repo_id, base, names, frozenset(lost)
        self._folders: "dict[str, dict[str, dict[str, Any]]]" = {}

    def _entry(self, path: str) -> "dict[str, Any] | None":
        folder, _, leaf = path.rpartition("/")
        if folder not in self._folders:
            self._folders[folder] = {str(e.get("name")): e for e in entries_of(self.client, self.repo_id, folder)}
        return self._folders[folder].get(leaf)

    def unknown(self, name: str) -> bool:
        """Whether neither an index nor the record of lost files speaks of the file: after an index was lost that proves nothing."""
        sha = name.rsplit("/", 1)[-1][:64]
        return sha not in self.names and sha not in self.lost

    def why_kept(self, name: str, *, if_whole: bool = False) -> "str | None":
        """Why *name* stays, and what to do; or ``None`` when it was seen and may go: nothing lists the file any more and the log does not miss it, or the listed copy is the same file or is read and
        found whole.  ``payload verify`` reads the newest snapshots only, so the way out is said here.  *if_whole*: *name* was never proved (a killed upload), so it may go too when it is damaged itself.
        ``""`` when *name* is not listed: nothing is known of it, so it is not deleted in this run, for it can be back a moment later (restored from the trash, or one wrong listing: W754)."""
        sha = name.rsplit("/", 1)[-1][:64]
        try:
            own = self._entry(f"{self.base}/{name}")
            if own is None:
                return ""
            if self.unknown(name):
                return None
            if sha not in self.names:          # recorded as lost, and here it is (W715)
                whole = holds_the_object(self.client, self.repo_id, f"{self.base}/{name}", sha)
                return ("the log records it as lost and this copy may be whole: download it, put it back where the snapshot had it, and take a new snapshot; if nobody needs it, delete it in the web interface"
                        if whole else "" if whole is None else None)
            listed = {path: self._entry(path) for path in (payload2.object_path(self.base, n) for n in self.names[sha])}
            if any(same_file(own, entry) for entry in listed.values()):
                return None
            for path, entry in listed.items():
                if entry is not None and holds_the_object(self.client, self.repo_id, path, sha):
                    return None
            if if_whole and not (whole := holds_the_object(self.client, self.repo_id, f"{self.base}/{name}", sha)):
                return "" if whole is None else None
        except (SeafileAPIError, OSError, RuntimeError, ValueError) as exc:          # not looked at is not "may go"
            return f"whether another copy is whole could not be looked at ({exc}): run gc again"
        path = next(iter(listed))
        return ("the copy of it that the repository lists is gone or damaged. To bring the file back, in the web interface: " + (f"add .old to the name of {path}, then " if listed[path] is not None else "")
                + f"move this one into the folder {path.rpartition('/')[0]} and give it the name {path.rpartition('/')[2]}")


_NOT_SEEN = "it was listed, and a moment later it was not: run gc again"


def _names_packs(names: "Iterable[str]") -> bool:
    return any(name.endswith(".pack") for name in names)


class _PutBack(Exception):
    """What ``forget`` saw gone is there again, or the lists it forgets were started again."""


def forget(client: SeafileClient, repo_id: str, repo_path: str, report: Report, *, now: "float | None" = None,
           say: Callable[[str], None] = lambda text: None, folders: bool = True) -> None:
    """Delete what retired lists name once they are old enough, and drop a list only after a fresh listing shows everything it named gone.

    Three steps, each its own entry or its own proof (second review round, A2):
    1. a list that is old enough (by the server's times and by the clock of the machine that wrote it) becomes kind *deleting*: one entry, the list still named;
    2. its names are deleted, each only if the entry just read back does not name it as live and no other retired list holds it;
    3. fresh listings of the folders touched must show every name gone; then one entry drops the list, and the list file is deleted.
    A delete that failed leaves the list in place for the next run, so nothing is leaked unseen."""
    base = repo_path.rstrip("/")
    head = repolog.writer_head(client, repo_id, base)
    if head is None or head.seq < 0 or not head.state.retired:
        return
    fence2.require_nothing_waiting(client, repo_id, base, head.state)
    head, lists = _listed_names(client, repo_id, base, head)
    if isinstance(lists, str):
        report.note(f"a retired list could not be read, so nothing was forgotten or swept in this run: {lists}")
        return
    clocks = _Clocks.read(client, now)
    times = _entry_times(client, repo_id, base, {r.since for r in head.state.retired})
    for r in head.state.retired:
        if r.kind in KEEP_SECONDS and r.since not in times:          # aged by the entry that added it, and that entry is not listed (a later version pruned the log, or it cannot be listed now): said, never silent (round 8)
            report.note(f"the {r.kind} list {r.name} cannot be aged: log entry {r.since} is not listed, so it is kept for now")
    due = [r for r in head.state.retired
           if r.kind in KEEP_SECONDS and r.since in times
           and _old_enough(client, repo_id, base, report, clocks, r.since, times[r.since], KEEP_SECONDS[r.kind], f"the {r.kind} list {r.name}")]
    if not folders:         # a list that names a folder waits for the owner (W15); its other names go with it, so nothing is half done
        waiting = [r for r in due if any(n.endswith("/") for n in lists[r.name])]
        waiting += [r for r in head.state.retired if r.kind == "deleting" and any(n.endswith("/") for n in lists[r.name])]
        if waiting:
            report.wait(f"{len(waiting)} retired list(s) name a folder, and a folder delete removes what the account cannot see, so only the library's owner "
                        "does it (W15): they were left for the owner's next `gc`")
        due = [r for r in due if r not in waiting]
    if head.state.broken and (needed := [r for r in head.state.retired if (r in due or r.kind == "deleting") and _names_packs(lists[r.name])]):          # what a branch lacks may be in them alone (W709)
        report.wait(f"{len(needed)} retired list(s) with packfiles are kept while {', '.join(head.state.broken[:3])} cannot be read to the end: run `repair`, in a clone that has the history, "
                    "or delete the branch")
        due = [r for r in due if r not in needed]
    state = head.state
    marked = head          # the newest entry this run relies on: the one that marked its lists, once it wrote it
    if due:
        making = {(r.name, r.since) for r in due}          # by the entry it was aged by too: an accepted restore starts the wait again under the same name

        def start(parent: "repolog.State | None") -> repolog.State:
            parent = repolog.still_there(parent)
            return replace(parent, retired=tuple(replace(r, kind="deleting") if (r.name, r.since) in making else r for r in parent.retired))

        try:
            marked = repolog.commit(client, repo_id, base, start, started_from=repolog.start_of(head))
        except repolog.OutcomeUnknown as exc:
            report.note(str(exc))
            return
        marked, lists = _listed_names(client, repo_id, base, marked, lists)          # with the lists made since the first read: what one of them holds is not deleted by another
        if isinstance(lists, str):
            report.note(f"a retired list made meanwhile could not be read, so nothing was deleted in this run: {lists}")
            return
        state = marked.state
    work = [r for r in state.retired if r.kind == "deleting" and (folders or not any(n.endswith("/") for n in lists[r.name])) and not (state.broken and _names_packs(lists[r.name]))]
    if not work:
        return
    protected: "set[str]" = set()          # a name that a list we are not working on still holds (damaged above all) is not ours to delete
    for item in state.retired:
        if item.kind != "deleting":
            protected |= set(lists[item.name])
    named = {p.name for p in state.packs} | {i.name for i in state.indexes} | ({state.seen.name} if state.seen else set())
    live_objects: "set[str] | None" = None
    copies: "_LastCopies | None" = None
    index_lost_at = -1          # what was taken out of use before an index was lost may have been named by it
    unnamed: "list[str]" = []
    held: "set[str]" = set()          # large files not deleted in this run, on purpose: their list stays
    settled: "dict[str, set[str]]" = {}          # list -> names that need no delete (left alone on purpose)
    batches: "dict[str, list[str]]" = {}          # folder -> the file names to delete from it, sent a folder at a time
    check = _recheck(client, repo_id, base, marked, work, packs=any(_names_packs(lists[r.name]) for r in work))
    for item in work:
        settled[item.name] = set()
        for name in lists[item.name]:
            if not _DELETABLE.fullmatch(name):
                report.note(f"{name} is in a retired list and is not a name this tool deletes: left alone")
                settled[item.name].add(name)
                continue
            leaf = name.rsplit("/", 1)[-1]
            if name in protected:
                report.wait(f"{name} is also held by a retired list that is not being forgotten (a damaged one, or one not old enough): left alone")          # waiting, not a note: nothing for the person to fix, and a note made gc exit 1 for weeks after a take-in (round 12, P2-7)
                settled[item.name].add(name)
                continue
            if name.startswith(("payload2/", "payload/objects/")) and not name.endswith("/"):
                if live_objects is None:
                    live_objects = set()
                    try:
                        listing = payload2.read_listing(client, repo_id, base, state.indexes).names
                        live_objects, copies = {n for ns in listing.values() for n in ns}, _LastCopies(client, repo_id, base, listing, state.lost)
                        index_lost_at = _index_lost_at(client, repo_id, base, state)
                    except Exception as exc:       # an index that cannot be read proves nothing about what is still named
                        report.note(f"the large-file indexes could not be read ({exc}); no large file was deleted in this run")
                        copies = None
                if name.startswith("payload2/") and leaf in live_objects:
                    report.note(f"{name} is left alone: it is named by an index")
                    settled[item.name].add(name)
                    continue
                why = copies.why_kept(name) if copies is not None else ""
                if why:
                    report.note(f"{name} is out of use and was kept, because {why}")
                elif why is None and copies is not None and _start_of_list(item.name) <= index_lost_at and copies.unknown(name):          # `repair` does not take in what a retired list names, so it may be the last copy of a file that the lost index named
                    unnamed.append(name)
                    why = ""
                if why is not None:
                    held.add(name)
                    continue
            if name.startswith("lists2/") and leaf in named:
                report.note(f"{name} is named by the log again: left alone")
                settled[item.name].add(name)
                continue
            if name.startswith("objects/pack2/") and (leaf in named or leaf.removesuffix(".idx") + ".pack" in named):
                report.note(f"{name} is named by the log again: left alone")
                settled[item.name].add(name)
                continue
            if name.endswith("/"):
                if _delete(client, repo_id, f"{base}/{name}", report, before=check):
                    report.deleted += 1
            else:
                folder, _, last = f"{base}/{name}".rpartition("/")
                batches.setdefault(folder, []).append(last)
    if unnamed:
        report.wait(f"{len(unnamed)} large file(s) out of use are kept, because an index was lost after they were taken out of use and may have named them: {', '.join(unnamed[:3])}. "
                    "If a snapshot misses one, download it, put it back where the snapshot had it, and take a new snapshot")
    report.deleted += _delete_batches(client, repo_id, batches, report, before=check)
    # A fresh listing of each folder touched decides what is gone.
    listings: "dict[str, set[str] | None]" = {}          # None: the folder could not be listed, so every name in it counts as still there

    def present(name: str) -> bool:
        folder, _, leaf = name.rstrip("/").rpartition("/")
        key = f"{base}/{folder}" if folder else base
        if key not in listings:
            try:
                listings[key] = {str(e.get("name")) for e in entries_of(client, repo_id, key)}          # a folder its parent lists is never read as empty: the list was forgotten with its files there (W394)
            except Exception as exc:
                report.note(f"{key} could not be listed ({type(exc).__name__}: {exc}); what it held is counted as still there, so the list stays")
                listings[key] = None
        found = listings[key]
        return found is None or leaf in found

    finished: list[repolog.Retired] = []
    for item in work:
        remaining = [n for n in lists[item.name] if n not in settled[item.name] and present(n)]
        failed = [n for n in remaining if n not in held]
        if failed:
            report.note(f"{failed[0]}{' and %d more' % (len(failed) - 1) if len(failed) > 1 else ''} could not be deleted; the list {item.name} stays and the next gc tries again")
        if not remaining:
            finished.append(item)
    if not finished:
        return
    def drop(parent: "repolog.State | None") -> repolog.State:
        parent = repolog.still_there(parent)
        # Asked again of the state written on: a library put back since the last listing has the files and the list again, and an accepted restore starts its month again under the
        # same name.  Neither is forgotten (design review 2026-12-25).  A list another gc dropped meanwhile is not there to drop.
        listings.clear()
        named = {(r.name, r.since) for r in parent.retired if r.kind == "deleting"}
        if any((r.name, r.since) not in named or any(present(n) for n in lists[r.name] if n not in settled[r.name]) for r in finished if any(p.name == r.name for p in parent.retired)):
            raise _PutBack
        done = {r.name for r in finished}
        emptied = {n.rstrip("/") for r in finished for n in lists[r.name] if n.endswith("/") and n not in settled[r.name]}          # refs.pre2- folders now gone: the list of taken-in names need not keep them; one that was left alone is still there (W726)
        return replace(parent, retired=tuple(r for r in parent.retired if r.name not in done), taken_in=tuple(t for t in parent.taken_in if t not in emptied))

    try:
        dropped = repolog.commit(client, repo_id, base, drop, started_from=repolog.start_of(marked))
    except _PutBack:
        report.note("the library was put back, or a restore of it accepted, while this ran: no retired list was forgotten; run gc again")
        return
    except repolog.OutcomeUnknown as exc:
        report.note(str(exc))
        return
    for item in finished:
        report.forgotten += 1
        if not _delete(client, repo_id, f"{base}/{lists2.FOLDER}/{item.name}", report, before=_recheck(client, repo_id, base, dropped)):
            report.note(f"the list file {item.name} could not be deleted; the sweep removes it once the floor has passed it")
    say(f"Forgot {report.forgotten} retired list(s), deleted {report.deleted} file(s).")


#: Names sent in one batch delete: one request and one library commit for all of them (a 100,000-file forget is about a thousand commits instead of a hundred thousand)
DELETE_BATCH = 100


def _delete_batches(client: SeafileClient, repo_id: str, batches: "dict[str, list[str]]", report: Report, *, before: "Callable[[], object]") -> int:
    """Delete the named files of each folder a batch at a time.  Only names a fresh listing shows as **files** are sent (a folder of that name would go with its tree), and nothing here says what
    is gone: the caller lists every folder again and a list is dropped only when its names are absent from that listing."""
    sent = 0
    for folder, leaves in sorted(batches.items()):
        try:
            files = {str(e.get("name")) for e in client.list_dir(repo_id, folder, fresh=True) if isinstance(e, dict) and e.get("type") != "dir"}
        except (SeafileAPIError, OSError) as exc:
            report.note(f"{folder} could not be listed ({exc}); nothing in it was deleted in this run")
            continue
        wanted = [n for n in leaves if n in files]
        for start in range(0, len(wanted), DELETE_BATCH):
            chunk = wanted[start:start + DELETE_BATCH]
            before()
            try:
                client.batch_delete_files(repo_id, folder, chunk)
                sent += len(chunk)
            except (SeafileAPIError, OSError) as exc:
                report.note(f"{len(chunk)} file(s) of {folder} could not be deleted in one request ({exc}); the next gc tries again")
    return sent


def _delete(client: SeafileClient, repo_id: str, path: str, report: "Report", *, before: "Callable[[], None]") -> bool:
    """Delete one file, or one ``refs.pre2-`` folder; ``True`` when it is gone (a name that was already gone counts).  A delete that fails is said in *report*, once."""
    before()          # outside the delete error handler: rollback stops the entire run
    try:
        if path.endswith("/"):
            if why_not := fence2.another_inside(client, repo_id, path.rstrip("/")):
                report.note(f"{path} is out of use here and was not deleted: {why_not}")
                return False
            client.delete_entry(repo_id, path.rstrip("/"))
        else:
            client.delete_file_checked(repo_id, path)
        return True
    except NotAFileError:
        why = "it is a folder, which a person has to look at"
    except Exception as exc:          # noqa: BLE001 - said, and the next gc tries again
        why = str(exc)
    if not report.said_undeletable:
        report.said_undeletable = True
        report.note(f"{path} could not be deleted and stays for the next gc ({why}); others may too")
    return False


def sweep(client: SeafileClient, repo_id: str, repo_path: str, report: Report, *, now: "float | None" = None, folders: bool = True) -> None:
    """Raise the floor to the newest entry that is itself over 90 days old, then delete the packs in ``objects/pack2`` that no entry names and that started below it."""
    base = repo_path.rstrip("/")
    head = repolog.writer_head(client, repo_id, base)
    if head is None or head.seq < 0:
        return
    fence2.require_nothing_waiting(client, repo_id, base, head.state)
    head, known = _listed_names(client, repo_id, base, head)
    if isinstance(known, str):
        report.note(f"a retired list could not be read, so nothing was forgotten or swept in this run: {known}")
        return
    _sweep_lost_entries(client, repo_id, base, head.top, report, before=_recheck(client, repo_id, base, head))          # needs no floor and no clock: a copy of a lost race is never read
    clocks = _Clocks.read(client, now)
    low = max(0, head.seq - SWEEP_WINDOW)
    if clocks.server == float("-inf"):          # only a floor raised earlier still stands
        report.wait(NO_SERVER_CLOCK)
        times = {}
    else:
        times = _entry_times(client, repo_id, base, set(range(low, head.seq + 1)))
    while times and low > 0 and not any(clocks.server - t >= FLOOR_AGE for t in times.values()):
        # More than a window of entries in 90 days: look further back until an old one is found, or the floor would never rise (review F9).
        earlier = max(0, low - SWEEP_WINDOW)
        times.update(_entry_times(client, repo_id, base, set(range(earlier, low))))
        low = earlier
    # The newest entry that is over 90 days old by the server's times AND by the clock of the machine that wrote it.
    old = []
    for n in sorted((n for n, t in times.items() if clocks.server - t >= FLOOR_AGE), reverse=True):
        if _old_enough(client, repo_id, base, report, clocks, n, times[n], FLOOR_AGE, f"entry {n}"):
            old = [n]
            break
    if not old and head.state.floor <= 0:
        return                      # nothing is old enough yet, and no floor was ever raised: nothing below one to sweep
    floor = max(old) if old else head.state.floor          # no entry is old enough today, but a floor raised earlier (by both clocks) still stands: orphans below it go
    if floor > head.state.floor:
        try:
            head = repolog.commit(client, repo_id, base, lambda state: replace(state, floor=max(floor, state.floor)), started_from=repolog.start_of(head))
        except repolog.OutcomeUnknown as exc:
            report.note(str(exc))
            return
    head, lists = _listed_names(client, repo_id, base, head, known)
    named = {p.name for p in head.state.packs}
    named |= {n[:-5] + ".idx" for n in named}
    retired_names: set[str] = set()
    guard = _unread_before(client, repo_id, base, head.state) if not isinstance(lists, str) else 0
    if guard:          # a leak, never a loss, but never silent: it stays for as long as the damaged list is kept (round 9, Opus)
        report.wait(f"uploads that started before entry {guard} are never swept: lists that repair set aside named files nobody can read now")
    if isinstance(lists, str):          # the head changed when the floor rose, and a list of the new one could not be read: that proves nothing (review C2 of the second reviewer)
        report.note(f"a retired list could not be read after the floor was raised, so nothing was swept in this run: {lists}")
        return
    for names in lists.values():
        retired_names |= set(names)          # whole repository paths: `payload/objects/ab/<sha>` is not `payload2/ab/<sha>` (round 12, P2-1: class P)
    check = _recheck(client, repo_id, base, head)
    kept, held = _why_unnamed_packs_are_kept(head.state), False
    pack_check = _recheck(client, repo_id, base, head, packs=True)
    for entry in client.list_dir(repo_id, f"{base}/objects/pack2", fresh=True):
        name = entry.get("name", "") if isinstance(entry, dict) else ""
        match = _START.search(numbering.original_of(name) or name)          # ``<pack> (1).idx``: what a retried upload leaves; judged by the upload it copies
        if name in named or f"objects/pack2/{name}" in retired_names or entry.get("type") == "dir":
            continue
        if match is None and _OLD_NAME_COPY.fullmatch(numbering.original_of(name) or ""):
            # ``pack-<hash> (1).pack``: a numbered copy of what ``upgrade`` copied under the old name (a lost answer on the copy, two upgrades at once).  No entry or list ever names a
            # numbered name, and no reader opens one, so it is judged by nothing but what it is (round 12, P2-11: it carried no start number, so the sweep above never took it).
            pass
        elif not match or not guard <= int(match.group(1)) < head.state.floor:
            continue
        if kept:
            held = True
        elif _delete(client, repo_id, f"{base}/objects/pack2/{name}", report, before=pack_check):
            report.swept += 1
    if held:
        report.wait(kept)
    _sweep_large_files(client, repo_id, base, head.state, retired_names, report, guard, before=check)
    if folders:          # a folder is deleted whole: not by an account that may not see all of the library (W15; round 4, F3)
        _sweep_temporaries(client, repo_id, base, head.state, report, guard, before=check if head.state.broken else pack_check)


def _why_unnamed_packs_are_kept(state: repolog.State) -> str:
    """Why no packfile that no entry names is swept now, or "": an upload that never got its entry can be the last whole copy of what a branch needs (W736)."""
    if state.broken:
        return f"uploads of packfiles that no entry names are kept while {', '.join(state.broken[:3])} cannot be read to the end: run `repair` in a clone that has it, or delete the branch if nobody has it"
    return ""


_NUMBERED_ENTRY = re.compile(r"(\d{10}) \([1-9][0-9]*\)")


def _sweep_lost_entries(client: SeafileClient, repo_id: str, base: str, top: int, report: Report, *, before: "Callable[[], None]") -> None:
    """Delete ``0000000012 (1)``: the copy a writer leaves in the log when it lost the race for entry 12 (round 12, P1-10).  No reader opens a numbered name and no list names one, and the
    plain entry it copies is there (a number above the head is left alone).  Only the newest two folders are looked at: a lost race is at the head."""
    shard = top // repolog.SHARD_SIZE
    for number in sorted({shard, max(0, shard - 1)}):
        folder = f"{repolog.log_dir(base)}/{number}"
        try:
            found = client.list_dir_checked(repo_id, folder, fresh=True)
        except (SeafileAPIError, OSError) as exc:
            report.note(f"{folder} could not be listed to sweep the copies of lost races ({exc}); the next gc tries again")
            continue
        names = {str(e.get("name", "")) for e in found or [] if isinstance(e, dict) and e.get("type") != "dir"}
        for name in sorted(names):
            match = _NUMBERED_ENTRY.fullmatch(name)
            if match and match.group(1) in names and int(match.group(1)) <= top and _delete(client, repo_id, f"{folder}/{name}", report, before=before):
                report.swept += 1


#: A temporary a writer leaves when it dies: ``<start>-<anything>`` inside the repository's ``grs-tmp`` folder (``payload2.TEMP_FOLDER``), where
#: ``<start>`` is the log number the writer had seen.  Below the floor no entry can name anything in it, so it is swept like an unnamed upload
#: (FORMAT_2_BYTES.md, 3).  Only that folder is looked at: at a repository that is the library's root, the top level is the person's own files (W184).
_TEMPORARY = re.compile(r"(\d+)-[0-9a-zA-Z._-]+")


def _sweep_temporaries(client: SeafileClient, repo_id: str, base: str, state: repolog.State, report: Report, guard: int = 0, *, before: "Callable[[], None]") -> None:
    """Delete the temporaries of a copy that did not finish (``payload2.copy_under_new_names``) whose start is below the floor: no entry can name a file in one, and the name is never used again.
    One that holds packfiles stays while a branch is broken: a `repair` that was stopped before it moved them may have left the last whole copy there (W746).  One that holds large files is
    asked the question of an unnamed upload in ``payload2`` for each of them (W749)."""
    folder_path = f"{base}/{payload2.TEMP_FOLDER}"
    try:
        found = client.list_dir_checked(repo_id, folder_path, fresh=True)
    except (SeafileAPIError, OSError) as exc:
        report.note(f"{folder_path} could not be listed to sweep unfinished copies ({exc}); the next gc tries again")
        return
    copies: "_LastCopies | None" = None
    for entry in found or []:          # no such folder: nothing was ever left
        name = str(entry.get("name", "")) if isinstance(entry, dict) else ""
        match = _TEMPORARY.fullmatch(numbering.original_of(name) or name)          # a numbered copy goes by the rule of the upload it copies
        if not match or int(match.group(1)) >= state.floor:
            continue
        if entry.get("type") == "dir":
            try:
                holds = files_left_in(client, repo_id, f"{folder_path}/{name}")
                large = sorted(large_files_of(holds))
                if large and copies is None:
                    copies = _LastCopies(client, repo_id, base, payload2.read_listing(client, repo_id, base, state.indexes).names, state.lost)
            except (SeafileAPIError, OSError, RuntimeError, ValueError) as exc:
                report.note(f"{folder_path}/{name} could not be looked into ({exc}); it is kept, and the next gc tries again")
                continue
            if copies is not None and int(match.group(1)) < guard and any(copies.unknown(at[1]) for at in large):          # an index that is gone may have named it, and no list says so now: as in ``payload2``, and said by the caller
                continue
            if state.broken and packs_of(holds):
                report.wait(_why_unnamed_packs_are_kept(state))
                continue
            at, why = next(((at, why) for at in ("/".join(at)[len(base) + 1:] for at in large) if copies is not None and (why := copies.why_kept(at, if_whole=True)) is not None), ("", None))
            if why is not None:
                report.note(f"{at} is in no list and was kept with its folder, because {why or _NOT_SEEN}")
                continue
            # File by file, by the names that were judged, and never the folder with what is in it: a file that no listing showed was asked about by nobody (W754).
            try:
                another = fence2.another_inside(client, repo_id, f"{folder_path}/{name}")
            except (SeafileAPIError, OSError, RuntimeError, ValueError) as exc:
                another = str(exc)
            if another:
                report.note(f"{folder_path}/{name} is out of use here and was not deleted: {another}")
                continue
            leaves: "dict[str, list[str]]" = {}
            for folder, leaf in sorted(holds):
                leaves.setdefault(folder, []).append(leaf)
            if _delete_batches(client, repo_id, leaves, report, before=before) == len(holds) and _delete_empty_folder(client, repo_id, folder_path, name, report, before=before):
                report.swept += 1
        elif _delete(client, repo_id, f"{folder_path}/{name}", report, before=before):
            report.swept += 1


#: The id the server gives a folder that holds nothing (tests/server_contract.py).
_EMPTY_FOLDER = "0" * 40


def _delete_empty_folder(client: SeafileClient, repo_id: str, parent: str, name: str, report: Report, *, before: "Callable[[], None]") -> bool:
    """Delete the folder *name* of *parent*, and the empty ones in it, when the server's id for it says that it is empty: an empty listing alone may be a wrong answer (W754).  One that is not
    stays for the next gc."""
    try:
        for inner in client.list_dir(repo_id, f"{parent}/{name}", fresh=True):
            if inner.get("type") == "dir" and not _delete_empty_folder(client, repo_id, f"{parent}/{name}", str(inner.get("name", "")), report, before=before):
                return False
    except (SeafileAPIError, OSError) as exc:
        report.note(f"{parent}/{name} could not be looked into ({exc}); it is kept, and the next gc tries again")
        return False
    before()
    try:
        ids = [e.get("id") for e in client.list_dir(repo_id, parent, fresh=True) if isinstance(e, dict) and e.get("name") == name and e.get("type") == "dir"]
        if ids and ids != [_EMPTY_FOLDER]:
            return False
        if not ids:
            return True          # gone already
        client.delete_entry(repo_id, f"{parent}/{name}")
        return True
    except (SeafileAPIError, OSError) as exc:
        report.note(f"{parent}/{name} is empty and could not be deleted ({exc}); the next gc tries again")
        return False


def _sweep_large_files(client: SeafileClient, repo_id: str, base: str, state: "repolog.State", retired_names: "set[str]", report: Report, guard: int = 0, *, before: "Callable[[], None]") -> None:
    """Delete large-file uploads and index files that no entry names and that started below the floor (3.6.6)."""
    try:
        listing = payload2.read_listing(client, repo_id, base, state.indexes).names
        named, copies = {n for names in listing.values() for n in names}, _LastCopies(client, repo_id, base, listing, state.lost)
    except Exception as exc:           # an index that cannot be read proves nothing about what is named
        report.note(f"the large-file indexes could not be read ({exc}); no large-file upload was swept in this run")
        return
    top = client.list_dir(repo_id, f"{base}/{payload2.FOLDER}", fresh=True)
    for folder in top:
        prefix = folder.get("name", "") if isinstance(folder, dict) else ""
        if not re.fullmatch(r"[0-9a-f]{2}", prefix) or folder.get("type") != "dir":
            continue
        for entry in client.list_dir(repo_id, f"{base}/{payload2.FOLDER}/{prefix}", fresh=True):
            name = entry.get("name", "") if isinstance(entry, dict) else ""
            parsed = payload2.parse_name(numbering.original_of(name) or name)
            if parsed is None or name in named or f"{payload2.FOLDER}/{prefix}/{name}" in retired_names or entry.get("type") == "dir":
                continue
            if not guard <= parsed[1] < state.floor:
                continue
            why = copies.why_kept(f"{payload2.FOLDER}/{prefix}/{name}", if_whole=True)
            if why is not None:          # an upload that nothing names may be the only whole one of a file that is named (W640)
                report.note(f"{payload2.FOLDER}/{prefix}/{name} is in no list and was kept, because {why or _NOT_SEEN}")
                continue
            if _delete(client, repo_id, f"{base}/{payload2.FOLDER}/{prefix}/{name}", report, before=before):
                report.swept += 1
    live_lists = {i.name for i in state.indexes} | {r.name for r in state.retired} | ({state.seen.name} if state.seen else set())          # a list file the head names (an index, any retired list) is never swept
    for entry in client.list_dir(repo_id, f"{base}/{lists2.FOLDER}", fresh=True):
        name = entry.get("name", "") if isinstance(entry, dict) else ""
        match = re.fullmatch(r"(?:index|removed|replaced|retired|damaged|deleting|seen)-(\d+)-[0-9a-f]{8}", numbering.original_of(name) or name)
        if match and name not in live_lists and f"{lists2.FOLDER}/{name}" not in retired_names and guard <= int(match.group(1)) < state.floor \
                and _delete(client, repo_id, f"{base}/{lists2.FOLDER}/{name}", report, before=before):
            report.swept += 1


def _cannot_tell_what_is_unused(broken: "list[str]") -> str:
    named = f" ({', '.join(broken[:3])}{' and more' if len(broken) > 3 else ''})" if broken else ""
    return (f"a branch or tag cannot be read to the end{named}, so nothing was moved: what is older than the gap could not be told from what nothing uses. "
            "Run 'git-remote-seafile repair <url>' in a clone that has it, or delete that branch, then run gc --full again")


def merge_small(client: SeafileClient, repo_id: str, repo_path: str, report: Report, *, threshold: int, freeze_bytes: int,
                max_pack_bytes: "int | None" = None, say: Callable[[str], None] = lambda text: None) -> None:
    """Merge the small packs into one: a union by object id with no reachability, so no object can drop out.

    The new pack is read back and compared by SHA-256, and holds as many objects as the union; one entry lists it and puts the old ones in a retired list of
    the *replaced* kind.  The old packs are deleted only by a later ``forget``.
    """

    from . import push2, remote2
    from .git_util import remove_tree, run_git_checked
    from .upgrade2 import UpgradeError, Walk

    base = repo_path.rstrip("/")
    head = repolog.writer_head(client, repo_id, base)
    if head is None or head.seq < 0:
        return
    movable = [p for p in head.state.packs if p.size < freeze_bytes]
    if len(movable) < threshold:
        return
    fence2.require_nothing_waiting(client, repo_id, base, head.state)
    folder = f"{base}/{remote2.PACK_FOLDER}"
    from .scratch import scratch_needed, scratch_shortfall
    short = scratch_shortfall(scratch_needed(sum(p.size for p in movable), max(p.size for p in movable)))
    if short:
        report.note(f"nothing was merged: {short}")
        return
    tmp = git_util.new_scratch("git-seaf-merge-")
    try:
        walk = Walk(client, repo_id, tmp / "scratch", head.state.object_format)
        (tmp / "scratch").mkdir()
        say(f"Merging {len(movable)} small packfiles...")
        try:
            walk.add(folder, {p.name: p.size for p in movable}, {})
        except (UpgradeError, RuntimeError) as exc:
            report.note(f"the small packs could not all be read ({getattr(exc, 'reason', exc)}); not merged: run 'git-remote-seafile repair <url>'")
            return
        if any(walk.hashes[p.name] != p.sha256 for p in movable):
            report.note("a small pack does not hash to its record; not merged: run 'git-remote-seafile repair <url>'")
            return
        assert walk.bare is not None
        ids = run_git_checked([*git_util.inside(walk.bare), "cat-file", "--batch-all-objects", "--batch-check=%(objectname)"], walk.env,
                              capture_output=True, text=True).stdout.split()
        out = tmp / "out"
        out.mkdir()
        cmd = [*git_util.inside(walk.bare), "pack-objects", str(out / "pack")] + ([f"--max-pack-size={max_pack_bytes}"] if max_pack_bytes else [])
        run_git_checked(cmd, walk.env, input="\n".join(sorted(ids)) + "\n", text=True, capture_output=True)
        made = sorted(out.glob("pack-*.pack"))
        counted = 0
        for pack_path in made:
            shown = run_git_checked([*git_util.inside(walk.bare), "show-index"], walk.env, input=pack_path.with_suffix(".idx").read_bytes(), capture_output=True)
            counted += len(shown.stdout.splitlines())
        if not made or counted != len(ids):
            report.note(f"the merged pack holds {counted} object(s) and the small packs {len(ids)}; not merged")
            return
        new = [push2.upload_pack(client, repo_id, folder, p, p.with_suffix(".idx"), p.name[len("pack-"):-len(".pack")], head.top + 1) for p in made]
        for pack in new:
            back = tmp / f"back-{pack.name}"
            if not client.download_file_to(repo_id, f"{folder}/{pack.name}", back):
                report.note(f"{pack.name} could not be read back; not merged: run it again")
                return
            if push2._sha256(back) != pack.sha256:
                report.note(f"{pack.name} is not what was uploaded; not merged: run it again")
                return
        names = [f"objects/pack2/{p.name}" for p in movable] + [f"objects/pack2/{p.name[:-5]}.idx" for p in movable]
        replaced_lists = lists2.write_lists(client, repo_id, base, "replaced", head.top + 1, names)
        old = {p.name for p in movable}

        def change(state: "repolog.State | None", seq: int) -> repolog.State:
            state = repolog.still_there(state)
            fence2.require_nothing_waiting(client, repo_id, base, state)
            if not old <= {p.name for p in state.packs}:
                raise RuntimeError("another gc has already replaced some of these packs")          # 3.6.1: what is replaced must still be named by the parent
            if repolog.packs_below_floor(new, state.floor):
                raise RuntimeError("the floor rose above the new pack while this ran (3.6.6); run gc again")
            kept = tuple(p for p in state.packs if p.name not in old)
            return replace(state, packs=kept + tuple(new), retired=state.retired + lists2.retired(replaced_lists, "replaced", seq))

        try:
            repolog.commit(client, repo_id, base, change, started_from=repolog.start_of(head))
        except (repolog.NewerFormat, repolog.LogRolledBack, fence2.WorkWaiting):
            raise          # a newer repository or a restored library is not a note about this merge: the run stops and says it (round 9, Opus)
        except RuntimeError as exc:
            report.note(str(exc))
            return
        report.merged = len(movable)
        say(f"Merged {len(movable)} packfiles into {len(new)}.")
    finally:
        remove_tree(tmp)


def full(client: SeafileClient, repo_id: str, repo_path: str, report: Report, *, max_pack_bytes: "int | None" = None,
         say: Callable[[str], None] = lambda text: None) -> None:
    """``gc --full``: move what no branch or tag reaches out of the live packs, into a *removed* pack that is kept a month.

    Every live pack is downloaded and checked; the objects the refs reach are packed again (live), the others are packed apart (removed).  Before the entry
    is written, a scratch repository holding only the live packs walks every ref to the end; the old packs are retired as *replaced* (a day), the removed pack
    as *removed* (a month).  A ref already recorded as broken stays broken and is left out of the proof.
    """
    import shutil
    from pathlib import Path

    from . import push2, remote2
    from .git_util import hash_env, remove_tree, run_git_checked
    from .upgrade2 import UpgradeError, Walk

    base = repo_path.rstrip("/")
    head = repolog.writer_head(client, repo_id, base)
    if head is None or head.seq < 0:
        return
    state = head.state
    if not state.packs:
        return
    fence2.require_nothing_waiting(client, repo_id, base, state)
    folder = f"{base}/{remote2.PACK_FOLDER}"
    from .scratch import scratch_needed, scratch_shortfall
    short = scratch_shortfall(scratch_needed(sum(p.size for p in state.packs)))
    if short:
        report.note(f"nothing was moved: {short}")
        return
    tmp = git_util.new_scratch("git-seaf-full-")
    try:
        walk = Walk(client, repo_id, tmp / "scratch", head.state.object_format)
        (tmp / "scratch").mkdir()
        say(f"Reading {len(state.packs)} packfile(s)...")
        try:
            walk.add(folder, {p.name: p.size for p in state.packs}, {})
        except (UpgradeError, RuntimeError) as exc:
            report.note(f"a packfile could not be read ({exc}); nothing was moved: run 'git-remote-seafile repair <url>'")
            return
        if any(walk.hashes[p.name] != p.sha256 for p in state.packs):
            report.note("a packfile does not hash to its record; nothing was moved: run 'git-remote-seafile repair <url>'")
            return
        assert walk.bare is not None
        sound = {n: s for n, s in state.refs.items() if n not in state.broken}
        everything = set(run_git_checked([*git_util.inside(walk.bare), "cat-file", "--batch-all-objects", "--batch-check=%(objectname)"], walk.env,
                                         capture_output=True, text=True).stdout.split())
        # A broken ref keeps whatever of it exists (design 3.6.7): `repair` may need it.
        tips = sorted(t for t in set(state.refs.values()) if t in everything)
        reach = run_git_checked([*git_util.inside(walk.bare), "rev-list", "--objects", "--missing=print", "--stdin"], walk.env,
                                input="\n".join(tips) + "\n", capture_output=True, text=True)
        walked = [line.split()[0] for line in git_util.lines(reach.stdout) if line.strip()]
        if len(tips) < len(set(state.refs.values())) or any(name.startswith("?") for name in walked):          # past a gap, "unused" and "older than the gap" look the same (W365)
            report.note(_cannot_tell_what_is_unused(sorted(state.broken)))
            return
        live = set(walked)
        unreachable = everything - live
        if not unreachable:
            say("Every object in the repository is reached by a branch or tag: nothing to move.")
            return

        bare = walk.bare

        def pack_of(ids: "set[str]", name: str) -> "list[Path]":
            out = tmp / name
            out.mkdir()
            if not ids:          # no branch or tag is left: nothing is live
                return []
            cmd = [*git_util.inside(bare), "pack-objects", str(out / "pack")] + ([f"--max-pack-size={max_pack_bytes}"] if max_pack_bytes else [])
            run_git_checked(cmd, walk.env, input="\n".join(sorted(ids)) + "\n", text=True, capture_output=True)
            return sorted(out.glob("pack-*.pack"))

        live_files, removed_files = pack_of(live, "live"), pack_of(unreachable, "removed")
        # The proof: a repository holding only the live packs walks every sound ref to the end.
        proof = Walk(client, repo_id, tmp / "proof", head.state.object_format)
        (tmp / "proof").mkdir()
        proof.bare, proof.local = (tmp / "proof" / "bare.git"), (tmp / "proof" / "bare.git" / "objects" / "pack")
        run_git_checked(["init", "--bare", str(proof.bare)], hash_env(proof.env, head.state.object_format), capture_output=True)
        for pack_path in live_files:
            for part in (pack_path, pack_path.with_suffix(".idx")):
                shutil.copyfile(part, proof.local / part.name)
        missing_refs = sorted(proof.incomplete(sound))
        if missing_refs:
            report.note("the live packs would not hold everything the branches reach; nothing was moved "
                        f"(the ref{'s' if len(missing_refs) > 1 else ''} that {'need' if len(missing_refs) > 1 else 'needs'} it: {', '.join(missing_refs[:3])}{' and more' if len(missing_refs) > 3 else ''}; `repair` looks at them)")
            return
        uploaded = [push2.upload_pack(client, repo_id, folder, p, p.with_suffix(".idx"), p.name[len("pack-"):-len(".pack")], head.top + 1)
                    for p in live_files + removed_files]
        for pack in uploaded:
            back = tmp / f"back-{pack.name}"
            if not client.download_file_to(repo_id, f"{folder}/{pack.name}", back) or push2._sha256(back) != pack.sha256:
                report.note(f"{pack.name} could not be read back as uploaded; nothing was moved: run it again")
                return
        live_new, removed_new = uploaded[:len(live_files)], uploaded[len(live_files):]
        old = {p.name for p in state.packs}
        old_names = [f"objects/pack2/{n}" for n in sorted(old)] + [f"objects/pack2/{n[:-5]}.idx" for n in sorted(old)]
        replaced_lists = lists2.write_lists(client, repo_id, base, "replaced", head.top + 1, old_names)
        removed_lists = lists2.write_lists(client, repo_id, base, "removed", head.top + 1,
                                         [f"objects/pack2/{p.name}" for p in removed_new] + [f"objects/pack2/{p.name[:-5]}.idx" for p in removed_new])

        def change(parent: "repolog.State | None", seq: int) -> repolog.State:
            parent = repolog.still_there(parent)
            fence2.require_nothing_waiting(client, repo_id, base, parent)
            if not old <= {p.name for p in parent.packs}:
                raise RuntimeError("another gc has already replaced some of these packs")
            if {p.name for p in parent.packs} - old:
                raise RuntimeError("a push added packs while this ran; run gc --full again")
            if parent.refs != state.refs or parent.broken != state.broken:
                raise RuntimeError("a branch or tag changed while this ran, and a push without a pack may now rely on what this moves aside; run gc --full again")
            if repolog.packs_below_floor(live_new + removed_new, parent.floor):
                raise RuntimeError("the floor rose above a new pack while this ran (3.6.6); run gc --full again")
            return replace(parent, packs=tuple(live_new), retired=parent.retired + lists2.retired(replaced_lists, "replaced", seq) + lists2.retired(removed_lists, "removed", seq))

        try:
            repolog.commit(client, repo_id, base, change, started_from=repolog.start_of(head))
        except (repolog.NewerFormat, repolog.LogRolledBack, fence2.WorkWaiting):
            raise          # as in the merge above
        except RuntimeError as exc:
            report.note(str(exc))
            return
        report.moved = len(unreachable)
        say(f"Moved {len(unreachable)} object(s) that no branch or tag reaches into a pack that is kept for a month.")
    finally:
        remove_tree(tmp)


def gc(client: SeafileClient, repo_id: str, repo_path: str, *, say: Callable[[str], None] = lambda text: None,
       now: "float | None" = None, threshold: int = 20, freeze_bytes: int = 512 * 1024 * 1024,
       max_pack_bytes: "int | None" = None, full_run: bool = False, folders: bool = True) -> Report:
    """One ``gc`` of a repository in format 2: forget, sweep, merge small packs; with *full_run* also move unreachable objects aside."""
    report = Report()
    head = repolog.writer_head(client, repo_id, repo_path.rstrip("/"))
    if head is not None and head.seq >= 0:
        for what in fence2.put_back(client, repo_id, repo_path, head.state):
            say(f"{what} was missing from this repository and has been written again")
        fence2.require_nothing_waiting(client, repo_id, repo_path, head.state)          # the whole run or none of it: each step asks again
        repolog.require_nothing_gone(client, repo_id, repo_path, head.state, "nothing was cleaned up")
    forget(client, repo_id, repo_path, report, now=now, say=say, folders=folders)
    sweep(client, repo_id, repo_path, report, now=now, folders=folders)
    if full_run:
        full(client, repo_id, repo_path, report, max_pack_bytes=max_pack_bytes, say=say)
    else:
        merge_small(client, repo_id, repo_path, report, threshold=threshold, freeze_bytes=freeze_bytes, max_pack_bytes=max_pack_bytes, say=say)
    return report


def summary(report: Report) -> str:
    parts = [f"forgot {report.forgotten} retired list(s)", f"deleted {report.deleted} old file(s)", f"swept {report.swept} unnamed upload(s)",
             f"merged {report.merged} small packfile(s)", f"moved {report.moved} unreachable object(s) aside"]
    text = "gc: " + ", ".join(parts) + "."
    if report.waiting:
        text += " Waiting: " + "; ".join(report.waiting) + "."
    if report.notes:
        text += " Notes: " + "; ".join(report.notes) + "."
    return text


__all__: list[Any] = ["Report", "forget", "gc", "summary", "sweep"]
