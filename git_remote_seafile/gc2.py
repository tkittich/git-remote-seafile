"""``gc`` for a repository in format 2 (DESIGN_0.12_REDESIGN.md 3.6, 3.7): forget what is old enough, sweep uploads nobody named, merge small packs.

Every delete follows the same two steps: **an entry that no longer names the file is written and read back as ours, then the file is deleted.**
A delete may then be late or sent twice and costs nothing, because no entry names the file and no name is used twice.  A list that cannot be read
and hash-checked means nothing is forgotten and nothing is swept in that run.  Nothing outside the allowed names is ever deleted, whatever a list says.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any, Callable

from . import lists2, payload2, repolog
from .client import SeafileClient
from .client_base import NotAFileError

DAY = 86400.0
#: How long a retired list is kept before its files are deleted, by kind (3.6.3).  *Damaged* is never forgotten.
KEEP_SECONDS = {"replaced": 1 * DAY, "removed": 30 * DAY}
#: A temporary of a killed large-file upload (``<hash>.part-<8 hex>``, never named by anything) is deleted when the server lists it this old.  An
#: upload that long is not a live one; if it was, its rename fails loudly and a rerun uploads again, so nothing is lost either way (W10).
PART_AGE = 7 * DAY
_PART_NAME = re.compile(r"[0-9a-f]{64}\.part-[0-9a-f]{8}")
#: Uploads that started below a log number older than this are swept when nothing names them (3.6.6).
FLOOR_AGE = 90 * DAY

#: What a list may make this tool delete: the old layout's packs and ref folders, and replaced packs of format 2.  Nothing else, whatever a list says.
_DELETABLE = re.compile(r"(?:objects/pack/pack-[0-9a-f-]+\.(?:pack|idx)|objects/pack2/pack-[0-9a-z._-]+\.(?:pack|idx)|refs\.pre2-[0-9a-f]+/|payload2/[0-9a-f]{2}/[0-9a-f]{64}(?:-\d+-[0-9a-f]{8}|\.gc-[0-9a-f]{16})?|lists2/(?:removed|replaced|retired|damaged)-\d+-[0-9a-f]{8}|payload/objects/[0-9a-f]{2}/[0-9a-f]{64}(?:\.gc-[0-9a-f]{16})?|lists2/index-\d+-[0-9a-f]{8})")
_START = re.compile(r"-(\d+)-[0-9a-f]{8}\.(?:pack|idx)$")


SWEEP_WINDOW = 2000          # entries read at a time when looking for the newest one over 90 days old


class _Clock:
    """"Now" in the same clock domain as the times the server lists on the log's entries.

    A waiting time is the difference between "now" and the time the server lists on an entry's file.  The ``Date`` header of an answer may come
    from another node, or a node whose clock stepped (PROTOCOL F25, F29), and then "now" and the listed times disagree by weeks.  So when
    something looks due by the ``Date`` header, one entry that changes nothing is written, and its listed time is taken as "now"; if the two
    disagree by more than a day nothing is deleted.  A caller that passes its own *now* (a test) is trusted."""

    TOLERANCE = 1 * DAY

    def __init__(self, client: SeafileClient, repo_id: str, base: str, now: "float | None") -> None:
        self.client, self.repo_id, self.base = client, repo_id, base
        self.given = now is not None
        self.date = client.get_server_time() if now is None else now
        self._listed: "float | None" = None
        self._said: "str | None" = None

    def listed(self, report: "Report") -> "float | None":
        """The listed time of an entry written just now, or ``None`` (and a note) when the server's clocks disagree or the entry could not be written."""
        if self.given:
            return self.date
        if self._listed is None and self._said is None:
            try:
                won = repolog.commit(self.client, self.repo_id, self.base, lambda state: state)
                found = _entry_times(self.client, self.repo_id, self.base, {won.seq}).get(won.seq)
            except Exception as exc:            # a failed witness proves nothing: delete nothing
                found, self._said = None, f"the server's time could not be checked ({exc}); nothing was deleted in this run"
            else:
                if found is None:
                    self._said = "the server did not list the entry this run wrote as a witness of its time; nothing was deleted in this run"
                elif abs(found - self.date) > self.TOLERANCE:
                    self._said = (f"the server's clock and the times it lists differ by {abs(found - self.date) / DAY:.1f} day(s) "
                                  "(a node with another clock?); nothing was deleted in this run")
                    found = None
            self._listed = found
            if self._said:
                report.note(self._said)
        return self._listed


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

    def wait(self, text: str) -> None:
        if self.waiting is None:
            self.waiting = []
        self.waiting.append(text)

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
           say: Callable[[str], None] = lambda text: None, folders: bool = True) -> None:
    """Drop every retired list that is old enough from the log, then delete the files it listed."""
    base = repo_path.rstrip("/")
    head = repolog.read_head(client, repo_id, base)
    if head is None or head.seq < 0 or not head.state.retired:
        return
    lists = _listed_names(client, repo_id, base, head.state)
    if lists is None:
        report.note("a retired list could not be read, so nothing was forgotten or swept in this run")
        return
    clock = _Clock(client, repo_id, base, now)
    times = _entry_times(client, repo_id, base, {r.since for r in head.state.retired})

    def due_at(moment: float) -> "list[repolog.Retired]":
        return [r for r in head.state.retired
                if r.kind in KEEP_SECONDS and r.since in times and moment - times[r.since] >= KEEP_SECONDS[r.kind]]

    due = due_at(clock.date)
    if due and not clock.given:                      # something looks due by the Date header: ask the listed times (_Clock)
        moment = clock.listed(report)
        due = due_at(moment) if moment is not None else []
    if not folders:         # a list that names a folder waits for the owner (W15); its other names go with it, so nothing is half done and forgotten
        waiting = [r for r in due if any(n.endswith("/") for n in lists[r.name])]
        if waiting:
            report.wait(f"{len(waiting)} retired list(s) name a folder, and a folder delete removes what the account cannot see, so only the library's owner "
                        "does it (W15): they were left for the owner's next `gc`")
        due = [r for r in due if r not in waiting]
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
    live_objects: "set[str] | None" = None
    for item in due:
        report.forgotten += 1
        for name in lists[item.name]:
            if not _DELETABLE.fullmatch(name):
                report.note(f"{name} is in a retired list and is not a name this tool deletes: left alone")
                continue
            leaf = name.rsplit("/", 1)[-1]
            if name.startswith("payload2/"):
                if live_objects is None:
                    try:
                        live_objects = {n for ns in payload2.read_listing(client, repo_id, base, won.state.indexes).names.values() for n in ns}
                    except Exception as exc:       # an index that cannot be read proves nothing about what is still named
                        report.note(f"the large-file indexes could not be read ({exc}); no large file was deleted in this run")
                        live_objects = set(leaf for ns in lists.values() for n in ns for leaf in [n.rsplit("/", 1)[-1]])     # leave every one of them alone
                if leaf in live_objects:
                    report.note(f"{name} is left alone: it is named by an index, or the indexes could not be read")
                    continue
            if name.startswith("lists2/") and leaf in named:
                report.note(f"{name} is named by the log again: left alone")
                continue
            if name.startswith("objects/pack2/") and (leaf in named or leaf.removesuffix(".idx") + ".pack" in named):
                report.note(f"{name} is named by the log again: left alone")
                continue
            if _delete(client, repo_id, f"{base}/{name}"):
                report.deleted += 1
            else:
                again = name.startswith(("objects/pack2/", "payload2/", "lists2/"))
                report.note(f"{name} could not be deleted; " + ("the sweep removes it once the floor has passed it" if again
                                                                else "nothing retries it (the log no longer lists it): delete it in the library's web interface if it matters"))
        # The list itself: no entry names it any more and everything it named has been dealt with.
        _delete(client, repo_id, f"{base}/{lists2.FOLDER}/{item.name}")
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
    clock = _Clock(client, repo_id, base, now)
    _sweep_part_files(client, repo_id, base, report, clock)
    low = max(0, head.seq - SWEEP_WINDOW)
    times = _entry_times(client, repo_id, base, set(range(low, head.seq + 1)))
    while low > 0 and not any(clock.date - t >= FLOOR_AGE for t in times.values()):
        # More than a window of entries in 90 days: look further back until an old one is found, or the floor would never rise (review F9).
        earlier = max(0, low - SWEEP_WINDOW)
        times.update(_entry_times(client, repo_id, base, set(range(earlier, low))))
        low = earlier
    old = [n for n, t in times.items() if clock.date - t >= FLOOR_AGE]
    if old and not clock.given:
        moment = clock.listed(report)
        old = [n for n, t in times.items() if moment is not None and moment - t >= FLOOR_AGE]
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
    lists = _listed_names(client, repo_id, base, head.state)
    if lists is None:          # the head changed when the floor rose, and a list of the new one could not be read: that proves nothing (review C2 of the second reviewer)
        report.note("a retired list could not be read after the floor was raised, so nothing was swept in this run")
        return
    for names in lists.values():
        retired_names |= {n.rsplit("/", 1)[-1] for n in names}
    for entry in client.list_dir(repo_id, f"{base}/objects/pack2", fresh=True):
        name = entry.get("name", "") if isinstance(entry, dict) else ""
        match = _START.search(name)
        if not match or name in named or name in retired_names or entry.get("type") == "dir":
            continue
        if int(match.group(1)) < head.state.floor and _delete(client, repo_id, f"{base}/objects/pack2/{name}"):
            report.swept += 1
    _sweep_large_files(client, repo_id, base, head.state, retired_names, report)


def _sweep_part_files(client: SeafileClient, repo_id: str, base: str, report: Report, clock: _Clock) -> None:
    """Delete the temporaries of killed large-file uploads that the server lists as a week old.  Only the exact temporary name in its own fan-out folder."""
    try:
        top = client.list_dir(repo_id, f"{base}/{payload2.FOLDER}", fresh=True)
    except Exception as exc:
        report.note(f"the large-file folder could not be listed ({exc}); no temporary was swept in this run")
        return
    candidates: "list[tuple[str, float]]" = []
    for folder in top:
        prefix = folder.get("name", "") if isinstance(folder, dict) else ""
        if not re.fullmatch(r"[0-9a-f]{2}", prefix) or folder.get("type") != "dir":
            continue
        for entry in client.list_dir(repo_id, f"{base}/{payload2.FOLDER}/{prefix}", fresh=True):
            name, mtime = (entry.get("name", ""), entry.get("mtime")) if isinstance(entry, dict) else ("", None)
            if (entry.get("type") == "dir" or not isinstance(name, str) or not _PART_NAME.fullmatch(name) or name[:2] != prefix
                    or not isinstance(mtime, (int, float)) or isinstance(mtime, bool) or mtime <= 0 or clock.date - mtime < PART_AGE):
                continue
            candidates.append((f"{base}/{payload2.FOLDER}/{prefix}/{name}", float(mtime)))
    if not candidates:
        return
    moment = clock.date if clock.given else clock.listed(report)
    if moment is None:
        return
    for path, mtime in candidates:
        if moment - mtime >= PART_AGE and _delete(client, repo_id, path):
            report.swept += 1


def _sweep_large_files(client: SeafileClient, repo_id: str, base: str, state: "repolog.State", retired_names: "set[str]", report: Report) -> None:
    """Delete large-file uploads and index files that no entry names and that started below the floor (3.6.6)."""
    try:
        named = {n for names in payload2.read_listing(client, repo_id, base, state.indexes).names.values() for n in names}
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
            parsed = payload2.parse_name(name)
            if parsed is None or name in named or name in retired_names or entry.get("type") == "dir":
                continue
            if parsed[1] < state.floor and _delete(client, repo_id, f"{base}/{payload2.FOLDER}/{prefix}/{name}"):
                report.swept += 1
    live_lists = {i.name for i in state.indexes}
    for entry in client.list_dir(repo_id, f"{base}/{lists2.FOLDER}", fresh=True):
        name = entry.get("name", "") if isinstance(entry, dict) else ""
        match = re.fullmatch(r"index-(\d+)-[0-9a-f]{8}", name)
        if match and name not in live_lists and name not in retired_names and int(match.group(1)) < state.floor \
                and _delete(client, repo_id, f"{base}/{lists2.FOLDER}/{name}"):
            report.swept += 1


def merge_small(client: SeafileClient, repo_id: str, repo_path: str, report: Report, *, threshold: int, freeze_bytes: int,
                max_pack_bytes: "int | None" = None, say: Callable[[str], None] = lambda text: None) -> None:
    """Merge the small packs into one: a union by object id with no reachability, so no object can drop out.

    The new pack is read back and compared by SHA-256, and holds as many objects as the union; one entry lists it and puts the old ones in a retired list of
    the *replaced* kind.  The old packs are deleted only by a later ``forget``.
    """
    import hashlib
    import shutil
    import tempfile
    from pathlib import Path

    from . import push2, remote2
    from .git_util import run_git_checked
    from .upgrade2 import UpgradeError, Walk

    base = repo_path.rstrip("/")
    head = repolog.read_head(client, repo_id, base)
    if head is None or head.seq < 0:
        return
    movable = [p for p in head.state.packs if p.size < freeze_bytes]
    if len(movable) < threshold:
        return
    folder = f"{base}/{remote2.PACK_FOLDER}"
    from .scratch import scratch_needed, scratch_shortfall
    short = scratch_shortfall(scratch_needed(sum(p.size for p in movable), max(p.size for p in movable)))
    if short:
        report.note(f"nothing was merged: {short}")
        return
    tmp = Path(tempfile.mkdtemp(prefix="git-seaf-merge-"))
    try:
        walk = Walk(client, repo_id, tmp / "scratch")
        (tmp / "scratch").mkdir()
        say(f"Merging {len(movable)} small packfiles...")
        try:
            walk.add(folder, {p.name: p.size for p in movable}, {})
        except (UpgradeError, RuntimeError) as exc:
            report.note(f"the small packs could not all be read ({exc}); not merged: run 'git-remote-seafile repair <url>'")
            return
        if any(walk.hashes[p.name] != p.sha256 for p in movable):
            report.note("a small pack does not hash to its record; not merged: run 'git-remote-seafile repair <url>'")
            return
        assert walk.bare is not None
        ids = run_git_checked(["-C", str(walk.bare), "cat-file", "--batch-all-objects", "--batch-check=%(objectname)"], walk.env,
                              capture_output=True, text=True).stdout.split()
        out = tmp / "out"
        out.mkdir()
        cmd = ["-C", str(walk.bare), "pack-objects", str(out / "pack")] + ([f"--max-pack-size={max_pack_bytes}"] if max_pack_bytes else [])
        run_git_checked(cmd, walk.env, input="\n".join(sorted(ids)) + "\n", text=True, capture_output=True)
        made = sorted(out.glob("pack-*.pack"))
        counted = 0
        for pack_path in made:
            shown = run_git_checked(["-C", str(walk.bare), "show-index"], walk.env, input=pack_path.with_suffix(".idx").read_bytes(), capture_output=True)
            counted += len(shown.stdout.splitlines())
        if not made or counted != len(ids):
            report.note(f"the merged pack holds {counted} object(s) and the small packs {len(ids)}; not merged")
            return
        new = [push2.upload_pack(client, repo_id, folder, p, p.with_suffix(".idx"), p.name[len("pack-"):-len(".pack")], head.top + 1) for p in made]
        for pack in new:
            back = tmp / f"back-{pack.name}"
            if not client.download_file_to(repo_id, f"{folder}/{pack.name}", back):
                report.note(f"{pack.name} could not be read back; not merged")
                return
            if push2._sha256(back) != pack.sha256:
                report.note(f"{pack.name} is not what was uploaded; not merged")
                return
        names = [f"objects/pack2/{p.name}" for p in movable] + [f"objects/pack2/{p.name[:-5]}.idx" for p in movable]
        list_name, digest = lists2.write_list(client, repo_id, base, "replaced", head.top + 1, names)
        old = {p.name for p in movable}

        def change(state: "repolog.State | None", seq: int) -> repolog.State:
            assert state is not None
            if not old <= {p.name for p in state.packs}:
                raise RuntimeError("another gc has already replaced some of these packs")          # 3.6.1: what is replaced must still be named by the parent
            if repolog.packs_below_floor(new, state.floor):
                raise RuntimeError("the floor rose above the new pack while this ran (3.6.6); run gc again")
            kept = tuple(p for p in state.packs if p.name not in old)
            return replace(state, packs=kept + tuple(new), retired=state.retired + (repolog.Retired(list_name, digest, "replaced", seq),))

        try:
            repolog.commit(client, repo_id, base, change)
        except RuntimeError as exc:
            report.note(str(exc))
            return
        report.merged = len(movable)
        say(f"Merged {len(movable)} packfiles into {len(new)}.")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def full(client: SeafileClient, repo_id: str, repo_path: str, report: Report, *, max_pack_bytes: "int | None" = None,
         say: Callable[[str], None] = lambda text: None) -> None:
    """``gc --full``: move what no branch or tag reaches out of the live packs, into a *removed* pack that is kept a month.

    Every live pack is downloaded and checked; the objects the refs reach are packed again (live), the others are packed apart (removed).  Before the entry
    is written, a scratch repository holding only the live packs walks every ref to the end; the old packs are retired as *replaced* (a day), the removed pack
    as *removed* (a month).  A ref already recorded as broken stays broken and is left out of the proof.
    """
    import hashlib
    import shutil
    import tempfile
    from pathlib import Path

    from . import push2, remote2
    from .git_util import run_git_checked
    from .upgrade2 import UpgradeError, Walk

    base = repo_path.rstrip("/")
    head = repolog.read_head(client, repo_id, base)
    if head is None or head.seq < 0:
        return
    state = head.state
    if not state.packs:
        return
    folder = f"{base}/{remote2.PACK_FOLDER}"
    from .scratch import scratch_needed, scratch_shortfall
    short = scratch_shortfall(scratch_needed(sum(p.size for p in state.packs)))
    if short:
        report.note(f"nothing was moved: {short}")
        return
    tmp = Path(tempfile.mkdtemp(prefix="git-seaf-full-"))
    try:
        walk = Walk(client, repo_id, tmp / "scratch")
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
        everything = set(run_git_checked(["-C", str(walk.bare), "cat-file", "--batch-all-objects", "--batch-check=%(objectname)"], walk.env,
                                         capture_output=True, text=True).stdout.split())
        # A broken ref keeps whatever of it exists (design 3.6.7): `repair` may need it. So every tip counts, and what is missing is allowed.
        tips = sorted(t for t in set(state.refs.values()) if t in everything)
        reach = run_git_checked(["-C", str(walk.bare), "rev-list", "--objects", "--missing=allow-any", "--stdin"], walk.env,
                                input="\n".join(tips) + "\n", capture_output=True, text=True)
        live = {line.split()[0] for line in reach.stdout.splitlines() if line.strip()}
        unreachable = everything - live
        if not unreachable:
            say("Every object in the repository is reached by a branch or tag: nothing to move.")
            return

        def pack_of(ids: "set[str]", name: str) -> "list[Path]":
            out = tmp / name
            out.mkdir()
            cmd = ["-C", str(walk.bare), "pack-objects", str(out / "pack")] + ([f"--max-pack-size={max_pack_bytes}"] if max_pack_bytes else [])
            run_git_checked(cmd, walk.env, input="\n".join(sorted(ids)) + "\n", text=True, capture_output=True)
            return sorted(out.glob("pack-*.pack"))

        live_files, removed_files = pack_of(live, "live"), pack_of(unreachable, "removed")
        # The proof: a repository holding only the live packs walks every sound ref to the end.
        proof = Walk(client, repo_id, tmp / "proof")
        (tmp / "proof").mkdir()
        proof.bare, proof.local = (tmp / "proof" / "bare.git"), (tmp / "proof" / "bare.git" / "objects" / "pack")
        run_git_checked(["init", "--bare", str(proof.bare)], proof.env, capture_output=True)
        for pack_path in live_files:
            for part in (pack_path, pack_path.with_suffix(".idx")):
                shutil.copyfile(part, proof.local / part.name)
        if proof.incomplete(sound):
            report.note("the live packs would not hold everything the branches reach; nothing was moved")
            return
        uploaded = [push2.upload_pack(client, repo_id, folder, p, p.with_suffix(".idx"), p.name[len("pack-"):-len(".pack")], head.top + 1)
                    for p in live_files + removed_files]
        for pack in uploaded:
            back = tmp / f"back-{pack.name}"
            if not client.download_file_to(repo_id, f"{folder}/{pack.name}", back) or push2._sha256(back) != pack.sha256:
                report.note(f"{pack.name} could not be read back as uploaded; nothing was moved")
                return
        live_new, removed_new = uploaded[:len(live_files)], uploaded[len(live_files):]
        old = {p.name for p in state.packs}
        old_names = [f"objects/pack2/{n}" for n in sorted(old)] + [f"objects/pack2/{n[:-5]}.idx" for n in sorted(old)]
        replaced_list = lists2.write_list(client, repo_id, base, "replaced", head.top + 1, old_names)
        removed_list = lists2.write_list(client, repo_id, base, "removed", head.top + 1,
                                         [f"objects/pack2/{p.name}" for p in removed_new] + [f"objects/pack2/{p.name[:-5]}.idx" for p in removed_new])

        def change(parent: "repolog.State | None", seq: int) -> repolog.State:
            assert parent is not None
            if not old <= {p.name for p in parent.packs}:
                raise RuntimeError("another gc has already replaced some of these packs")
            if {p.name for p in parent.packs} - old:
                raise RuntimeError("a push added packs while this ran; run gc --full again")
            if parent.refs != state.refs or parent.broken != state.broken:
                raise RuntimeError("a branch or tag changed while this ran, and a push without a pack may now rely on what this moves aside; run gc --full again")
            if repolog.packs_below_floor(live_new + removed_new, parent.floor):
                raise RuntimeError("the floor rose above a new pack while this ran (3.6.6); run gc --full again")
            return replace(parent, packs=tuple(live_new), retired=parent.retired + (repolog.Retired(replaced_list[0], replaced_list[1], "replaced", seq),
                                                                                   repolog.Retired(removed_list[0], removed_list[1], "removed", seq)))

        try:
            repolog.commit(client, repo_id, base, change)
        except RuntimeError as exc:
            report.note(str(exc))
            return
        report.moved = len(unreachable)
        say(f"Moved {len(unreachable)} object(s) that no branch or tag reaches into a pack that is kept for a month.")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def gc(client: SeafileClient, repo_id: str, repo_path: str, *, say: Callable[[str], None] = lambda text: None,
       now: "float | None" = None, threshold: int = 20, freeze_bytes: int = 512 * 1024 * 1024,
       max_pack_bytes: "int | None" = None, full_run: bool = False, folders: bool = True) -> Report:
    """One ``gc`` of a repository in format 2: forget, sweep, merge small packs; with *full_run* also move unreachable objects aside."""
    report = Report()
    forget(client, repo_id, repo_path, report, now=now, say=say, folders=folders)
    sweep(client, repo_id, repo_path, report, now=now)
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
