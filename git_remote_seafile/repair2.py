"""``repair`` for a repository in format 2 (DESIGN_0.12_REDESIGN.md 3.8): it only adds, and nothing it takes out of use is ever deleted.

A pack the log names that is missing, the wrong size or does not hash to its record is *damaged*: its name moves to a retired list of that kind (never
forgotten).  The objects the refs need and no good pack holds are taken from the clone this runs in, packed, uploaded under a new name and listed in one
entry.  A failed download proves nothing: it is an error, not damage.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterable

from . import fence2, lists2, numbering, payload2, push2, remote2, repolog
from .client import ListedButUnreadableError, SeafileAPIError, SeafileClient
from . import git_util
from .git_util import get_git_dir, remove_tree, run_git, run_git_checked
from .listing import Absent, agreed_entries, file_sizes, judged, listed_size, Present, probe_folder, Unknown
from .leftovers import leftover_folders, packs_left_in
from .packs import is_valid_pack_name
from . import upgrade2
from .report import local_failure
from .upgrade2 import UpgradeError, Walk


#: how the result names refs that are still broken: the command then exits 1, as it does for a repair that did not happen
NOT_REPAIRED = "Not repaired:"

def _present(client: SeafileClient, repo_id: str, base: str) -> "dict[str, int]":
    return file_sizes(_listed_folder(client, repo_id, f"{base}/{remote2.PACK_FOLDER}"))


class CannotTell(UpgradeError):
    """The evidence is not enough to call a pack absent or damaged (a transfer failed, a listing disagrees with itself): repair changes nothing and says to run it again."""


class FolderGone(UpgradeError):
    """Folders of the repository are not there, and what is above them says so too."""

    def __init__(self, *paths: str, more: str = "") -> None:
        self.paths = paths
        which, them, name = ("the folder", "it", "an empty folder of that name") if len(paths) == 1 else ("the folders", "them", "empty folders of those names")
        super().__init__(f"{which} {' and '.join(paths)} could not be read (moved or deleted in the web interface, or the server is behind), so nothing was changed: "
                         f"restore {them} from the library's trash if deleted (if gone for good, make {name}), then run repair again{more}")


class _Moved(Exception):
    """Another machine changed the log so that what this run judged is no longer what the repository rests on: nothing is written from it, and :func:`repair` looks again."""


def _no_longer_named(client: SeafileClient, repo_id: str, base: str, names: "set[str]") -> bool:
    """Whether the log, read now, has let go of one of *names*: a cleanup drops the name first and deletes the file after, so a file that is missing says nothing then (``repolog.settled``)."""
    later = repolog.read_head(client, repo_id, base)
    return later is not None and not names <= repolog.names_in(later.state)


def _judge_pack(client: SeafileClient, repo_id: str, base: str, pack: repolog.Pack, tmp: Path) -> str:
    """``"ok"``, ``"absent"`` or ``"damaged"`` for one pack the log names; raises :class:`CannotTell` unless the evidence is whole (design 3.8).

    *absent*: two fresh listings lack the name and a download answers "missing".  *damaged*: two complete downloads, at the listed size, whose bytes
    are not what the log recorded.  A transfer that fails, a listed name that cannot be downloaded, or a body of another size than the folder lists (a sign-in page) proves nothing
    about the pack."""
    import hashlib

    from .packs import fetch_pack_artifact

    path = f"{base}/{remote2.PACK_FOLDER}/{pack.name}"
    here = tmp / f"judge-{pack.name}"
    for _attempt in range(2):
        size = _present(client, repo_id, base).get(pack.name)
        try:
            reason = fetch_pack_artifact(client, repo_id, path, here, expected_size=pack.size if size is None else size)          # whole is what the folder lists: a file of another size is that file
        except SeafileAPIError as exc:
            raise CannotTell(f"{pack.name} could not be fetched to be judged ({exc}); nothing was changed: run repair again") from exc
        if reason == "missing":
            if size is not None:
                raise CannotTell(f"{pack.name} is listed but could not be downloaded; nothing was changed: run repair again")
            continue                                            # not listed and not downloadable: the second look decides
        if reason is not None and not (reason == "empty" and size == 0):
            raise CannotTell(f"{pack.name} could not be downloaded whole ({reason}); nothing was changed: run repair again. {lists2.EVERY_TIME}")
        if reason is None:
            digest = hashlib.sha256()
            with open(here, "rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    digest.update(chunk)
            here.unlink(missing_ok=True)
            if digest.hexdigest() == pack.sha256:
                return "ok"
        else:
            here.unlink(missing_ok=True)
    # two looks agree that it is not right: absent if it was never there, damaged if it came whole and wrong
    return "absent" if pack.name not in _present(client, repo_id, base) else "damaged"


class _NotTheList(Exception):
    """Two downloads agree, at the listed size, on bytes that are not what the log recorded."""


def _whole_list(client: SeafileClient, repo_id: str, base: str, listed: Any) -> bool:
    """Whether the list file is there and is what the log recorded; ``False`` when its folder does not list it."""
    def whole(data: bytes) -> bool:
        if hashlib.sha256(data).hexdigest() != listed.sha256:
            raise _NotTheList
        try:
            payload2.require_entries(listed.name, lists2.require_a_list(listed.name, data))          # its hash is right, so it was called whole and the run ended in "nothing to repair", while no reader takes it
        except lists2.DamagedList:
            raise _NotTheList from None
        return True

    return bool(judged(client, repo_id, f"{base.rstrip('/')}/{lists2.FOLDER}/{listed.name}", whole, _NotTheList, max_bytes=lists2.MAX_LIST_BYTES))


def _unreadable(client: SeafileClient, repo_id: str, base: str, lists: "Iterable[Any]") -> "list[Any]":          # anything with a ``name`` and a ``sha256``: a list file the head names, or a retired one
    """Those of the list files the head names that cannot be read and hash-checked.  A failed *read* of the server is an error, not damage."""
    bad: list[repolog.Listed] = []
    lists = tuple(lists)
    if lists:
        _listed_folder(client, repo_id, f"{base.rstrip('/')}/{lists2.FOLDER}")          # the folder gone is not every list in it damaged (W378)
    for listed in lists:
        try:
            if not any(_whole_list(client, repo_id, base, listed) for _look in range(2)):          # not listed, twice
                bad.append(listed)
        except _NotTheList:
            bad.append(listed)
        except SeafileAPIError as exc:
            raise CannotTell(f"{listed.name} could not be read ({exc}); nothing was changed: run repair again" + (f". {lists2.EVERY_TIME}" if isinstance(exc, ListedButUnreadableError) else "")) from exc
    return bad


def _wrong_lists(client: SeafileClient, repo_id: str, base: str, head: repolog.Head, pick: "Callable[[repolog.State], Iterable[Any]]") -> "tuple[repolog.Head, list[Any]]":
    """``_unreadable`` of what *pick* takes from the state, of the newest head that still names them all."""
    head, wrong = repolog.settled(client, repo_id, base, head, lambda state: {i.name for i in _unreadable(client, repo_id, base, pick(state))})
    return head, [i for i in pick(head.state) if i.name in wrong]


def _listed_folder(client: SeafileClient, repo_id: str, path: str) -> "list[Any]":
    """What a folder that is there holds.  "It is not there" is not "it is empty": an index built from that would leave its files to ``gc`` (W363), and a missing pack folder is not every pack lost (W378)."""
    ans = probe_folder(client, repo_id, path)
    if isinstance(ans, Absent):
        raise FolderGone(path)
    if isinstance(ans, Unknown):
        if isinstance(ans.error, ListedButUnreadableError):
            raise CannotTell(f"{path} is listed but could not be read; nothing was changed: run repair again") from ans.error
        raise ans.error or SeafileAPIError(ans.reason)
    assert isinstance(ans, Present)
    return ans.value


def _agreed_folder(client: SeafileClient, repo_id: str, path: str) -> "list[Any]":
    """The same, when two listings agree: what a rebuilt index does not name is named nowhere (W791)."""
    first = _listed_folder(client, repo_id, path)
    try:
        return agreed_entries(client, repo_id, path, first)
    except ListedButUnreadableError as exc:
        raise CannotTell(f"{exc}; nothing was changed") from exc


def _missing_list_folders(client: SeafileClient, repo_id: str, base: str, state: repolog.State) -> "list[str]":
    """The folder of the list files when it is gone, and with it the one of the large files when that is gone too: an index is rebuilt from the second."""
    missing: list[str] = []
    if state.retired or state.indexes or state.seen:
        for folder in (lists2.FOLDER, *((payload2.FOLDER,) if state.indexes else ())):
            try:
                _listed_folder(client, repo_id, f"{base}/{folder}")
            except FolderGone as exc:
                missing += exc.paths
            if not missing:          # the lists can be read: only a rebuild needs the large files, and it asks for them itself
                break
    return missing


def _lacks(state: repolog.State) -> "list[str]":
    """The refs whose whole history this folder's clone does not have, **those the log calls broken included**: the packs may hold what is left of them (review of W490)."""
    try:
        get_git_dir()
    except git_util.GitError:          # not in a repository: it has none of them
        return sorted(state.refs)
    if git_util.is_shallow_repository():
        return sorted(state.refs)
    if run_git(["rev-list", "--objects", "--stdin"], input_bytes="".join(f"{tip}\n" for tip in state.refs.values()).encode())[2] == 0:
        return []
    return sorted(name for name, tip in state.refs.items() if run_git(["rev-list", "--objects", tip])[2] != 0) or sorted(state.refs)


def _once_named(client: SeafileClient, repo_id: str, base: str, state: repolog.State) -> "set[str]":
    """The packs of this folder that the retired lists name.  A list that is damaged names nothing here; one that could not be asked for raises: that is no answer."""
    names: "set[str]" = set()
    for item in state.retired:
        try:
            names.update(n.rsplit("/", 1)[-1] for n in lists2.read_list(client, repo_id, base, item.name, item.sha256) if n.startswith(f"{remote2.PACK_FOLDER}/"))
        except lists2.DamagedList:
            continue
        except ListedButUnreadableError as exc:
            raise CannotTell(f"{exc}; nothing was changed. {lists2.EVERY_TIME}") from exc
    return names


def _pack_folder_gone(client: SeafileClient, repo_id: str, base: str, state: repolog.State) -> bool:
    """Whether the pack folder went as a whole (a library put back to before the first push, a folder deleted by hand), and this clone can write again everything that was in use there.

    A clone that cannot is refused: the folder may come back from the trash, and until then nothing is recorded as lost (W378).  A clone that can needs nothing from the trash, and to refuse it
    was a dead end: a first push that a restore overtook advises this very command (W490).  With no branch or tag there is nothing to say what the packs held, so no clone will do."""
    if not state.packs:
        return False
    try:
        there = {name for name in _present(client, repo_id, base) if name.endswith(".pack")}
        # Judged by what is there, not by what this run did: a repair stopped between making the folder and its log entry leaves packs no entry names, and the next clone took the named ones for
        # lost.  A pack the log has retired says the folder is the old one.  An empty folder is the person's word that they are gone for good, so it is not this case.
        if there and not there & {p.name for p in state.packs} and (not state.refs or (lacks := _lacks(state))) \
                and not there & _once_named(client, repo_id, base, state):
            which = f" (this one lacks {', '.join(lacks[:3])})" if state.refs else ""
            raise CannotTell(f"none of the packfiles the log names is in {base}/{remote2.PACK_FOLDER}, and it holds others (a repair or a push that was stopped may have left them), so nothing was changed: "
                             f"take the earlier files back from the library's trash or history, or run repair in a clone that has the whole history of every branch and tag{which}. "
                             "If they are gone for good and no such clone is left, move what is in that folder to another one, then run repair again (if it then says that a branch is not repaired, move them back and run it once more: they are looked through too)")
    except FolderGone as exc:
        lacks = _lacks(state)
        if state.refs and not lacks:
            return True
        more = f". Or run repair in a clone that has the whole history of every branch and tag (this one lacks {', '.join(lacks[:3])})" if lacks else ""
        raise FolderGone(*exc.paths, *_missing_list_folders(client, repo_id, base, state), more=more) from exc
    return False


def _store_packs(client: SeafileClient, repo_id: str, base: str, built: "list[Path]", start: int, folder_gone: bool) -> "list[repolog.Pack]":
    """Upload the packs *built* here.  When the pack folder went as a whole it is made **last, with the packs in it**: they go into a folder of this run, and that one is renamed.  A folder made
    first stayed when the run then failed (a corrupt object, no quota), and the next clone, which lacked the history, took an empty folder for every pack lost and recorded that (review of W490)."""
    folder = f"{base}/{remote2.PACK_FOLDER}"
    if not folder_gone:
        return [push2.upload_pack(client, repo_id, folder, p, p.with_suffix(".idx"), p.name[len("pack-"):-len(".pack")], start) for p in built]
    parent, _, leaf = folder.rpartition("/")
    stage = f"{base}/{payload2.TEMP_FOLDER}/{start}-{os.urandom(4).hex()}"          # where ``gc`` finds what a killed run left (W507)
    try:
        client.mkdir_p(repo_id, f"{stage}/{leaf}")
        packs = [push2.upload_pack(client, repo_id, f"{stage}/{leaf}", p, p.with_suffix(".idx"), p.name[len("pack-"):-len(".pack")], start) for p in built]
        client.mkdir_p(repo_id, parent)
        if client.list_dir_checked(repo_id, folder, fresh=True) is not None:          # it came back meanwhile, and a move onto it would land beside it
            raise _Moved
        why = "a folder of that name came back"
        try:
            client.move_entries(repo_id, stage, [leaf], parent)
        except (SeafileAPIError, OSError) as exc:          # refused, or the answer was lost: the listing says which
            why = str(exc)

        def holds(path: str, nothing_else: bool) -> bool:
            entries = client.list_dir(repo_id, path, fresh=True)
            sizes = file_sizes(entries, {p.name for p in packs})
            return all(sizes.get(p.name) == p.size for p in packs) and (not nothing_else or {e.get("name") for e in entries} == {n for p in packs for n in (p.name, p.name[:-5] + ".idx")})

        if holds(folder, False):
            return packs
        for entry in client.list_dir(repo_id, parent, fresh=True):          # the server numbers a taken name: ``pack2 (1)`` with this run's packs, whose names nobody else has
            name = str(entry.get("name"))
            if entry.get("type") == "dir" and numbering.original_of(name) == leaf and holds(f"{parent}/{name}", True):
                client.remove_leftover(repo_id, f"{parent}/{name}")
        raise CannotTell(f"the packfiles written again did not arrive in {folder} ({why}); nothing was changed: run repair again")
    finally:
        client.remove_leftover(repo_id, stage)          # this run's own, under a name nobody else has; nothing names what is in it


def _fan_out_folders(client: SeafileClient, repo_id: str, base: str) -> "list[str]":
    """The large-file folders that are there, ``00`` to ``ff``."""
    held = _agreed_folder(client, repo_id, f"{base}/{payload2.FOLDER}")
    there = {e.get("name") for e in held if isinstance(e, dict) and e.get("type") == "dir"}
    return [f"{n:02x}" for n in range(256) if f"{n:02x}" in there]


def _one_of_each(names: "dict[str, int]", ids: "dict[str, Any]") -> "dict[str, int]":
    """One name for each content: a rebuild that was killed left its copies beside the originals, and copying both doubled them every time, until the quota refused (W379).

    The same hash and size in the name is not the same content: one of two may be damaged, and the other, left out of the index, would be swept.  The server's id of the file tells (W608)."""
    kept = {(name[:64], size, ids.get(name)): name for name, size in sorted(names.items())}
    return {name: size for (_sha, size, _id), name in kept.items()}


def _rebuild_indexes(client: SeafileClient, repo_id: str, base: str, head: repolog.Head, bad: "list[repolog.Listed]") -> repolog.Head:
    """Replace unreadable indexes by one that lists every well-formed object the large-file folders hold, **under new names** (design 3.8).

    An object that exists but that no entry names may have its delete on its way (a `forget` that already read its list, a sweep): naming it
    would be acting by name after a judgment (class A).  So each candidate is copied inside the library (a server-side copy of metadata) into a
    folder of this run, renamed there to ``<sha>-<this entry's number>-<random>``, and moved into its fan-out folder; only the copies that a fresh
    listing shows at the original's size are named.  A delete that lands on the old name later does not matter.  Sizes are what is checked
    (``payload verify`` reads the bytes).  Adds only: the damaged list files move to a retired list of kind *damaged*, and no object is touched.
    What a retired list still names is not copied (it is on its way out).  A file that only the old layout's folder holds is taken in with them: the lost index can be a take-in's own (a
    library put back to just before its entry), and nothing else would list that file again (W599)."""
    retired_now: "set[str]" = set()
    for item in head.state.retired:
        try:
            retired_now |= set(lists2.read_list(client, repo_id, base, item.name, item.sha256))          # whole repository paths: the upgrade retired `payload/objects/ab/<sha>` and the live copy `payload2/ab/<sha>` has the same last part (round 12, P2-1: class P)
        except (SeafileAPIError, ValueError) as exc:
            if _no_longer_named(client, repo_id, base, {item.name}):
                raise _Moved from exc
            raise UpgradeError(f"the retired list {item.name} cannot be read ({exc}), so the index is not rebuilt now: nothing it names may be adopted unread; run repair again") from exc
    candidates: "dict[str, dict[str, int]]" = {}          # fan-out folder -> {name: size}
    ids: "dict[str, Any]" = {}
    for prefix in _fan_out_folders(client, repo_id, base):
        for entry in _agreed_folder(client, repo_id, f"{base}/{payload2.FOLDER}/{prefix}"):
            name = entry.get("name", "") if isinstance(entry, dict) else ""
            parsed = payload2.parse_name(name) if isinstance(name, str) else None
            if parsed is not None and entry.get("type") != "dir" and f"{payload2.FOLDER}/{prefix}/{name}" not in retired_now:
                ids[name] = entry.get("id")
                candidates.setdefault(prefix, {})[name] = listed_size(entry)          # a listing without a size stops the rebuild: an object left out of the new index is one `gc` takes for named by nothing (round 10, R10-11)
    candidates = {prefix: _one_of_each(names, ids) for prefix, names in candidates.items()}
    held = {name[:64] for names in candidates.values() for name in names}
    late = {prefix: {n: size for n, size in names.items() if n[:64] not in held and f"payload/objects/{prefix}/{n}" not in retired_now}
            for prefix, names in upgrade2._old_objects(client, repo_id, base).items()}
    late = {prefix: names for prefix, names in late.items() if names}
    short = upgrade2.quota_short(client, sum(size for found in (candidates, late) for names in found.values() for size in names.values()))          # the take-in asks before it copies (round 11, O5); the rebuild copied every object with no look (round 12, P2-9)
    if short:
        raise UpgradeError(f"not started: {short.replace('the upgrade copies', 'the rebuild copies')}. Free space first; nothing was changed")
    start = head.top + 1
    adopted, skipped = payload2.copy_under_new_names(client, repo_id, base, f"{base}/{payload2.FOLDER}", candidates, start)
    if not skipped:
        more, skipped = payload2.copy_under_new_names(client, repo_id, base, f"{base}/payload/objects", late, start)
        adopted += more
    if skipped:          # an index rebuilt without them would be readable, so no later run would look again, and `gc` would delete them as named by nothing
        raise UpgradeError(f"{skipped} large-file object(s) could not be copied to a new name, so the index was not rebuilt and nothing was changed; run repair again")
    new_indexes = payload2.write_indexes(client, repo_id, base, start, sorted(adopted))
    gone = {item.name for item in bad}
    # A folder moved away altogether looks like one that was never there, and what is in it would be swept once it came back: `gc` sweeps nothing that started below this entry (W363).
    damaged = lists2.write_list(client, repo_id, base, "damaged", start, [f"{lists2.FOLDER}/{name}" for name in sorted(gone)], extra={"unread_before": [str(start)]})

    def change(parent: "repolog.State | None", seq: int) -> repolog.State:
        parent = repolog.still_there(parent)
        if not gone <= {i.name for i in parent.indexes}:
            raise _Moved
        payload2.require_still_there(client, repo_id, base, adopted, parent.floor)          # a library put back while the copies were made: the new index named what is gone, in place of files that were there
        keep = tuple(i for i in parent.indexes if i.name not in gone)
        found = {n[:64] for n in adopted}          # listed again: no longer lost
        return replace(parent, indexes=keep + tuple(new_indexes), lost=tuple(h for h in parent.lost if h not in found),
                       retired=parent.retired + (repolog.Retired(damaged[0], damaged[1], "damaged", seq),))

    try:
        return repolog.commit(client, repo_id, base, change, started_from=repolog.start_of(head))
    except repolog.OutcomeUnknown as exc:
        raise UpgradeError(str(exc)) from exc


def _set_aside_seen(client: SeafileClient, repo_id: str, base: str, head: repolog.Head, gone: repolog.Listed) -> repolog.Head:
    damaged = lists2.write_list(client, repo_id, base, "damaged", head.top + 1, [f"{lists2.FOLDER}/{gone.name}"])

    def change(parent: "repolog.State | None", seq: int) -> repolog.State:
        parent = repolog.still_there(parent)
        if parent.seen != gone:
            raise _Moved
        return replace(parent, seen=None, retired=parent.retired + (repolog.Retired(damaged[0], damaged[1], "damaged", seq),))

    try:
        return repolog.commit(client, repo_id, base, change, started_from=repolog.start_of(head))
    except repolog.OutcomeUnknown as exc:
        raise UpgradeError(str(exc)) from exc


def _set_aside_retired(client: SeafileClient, repo_id: str, base: str, head: repolog.Head, gone: "list[repolog.Retired]") -> repolog.Head:
    """Take retired lists that cannot be read out of the log: a *damaged* list names them, so they are kept and never read again.  What they named stays where it is (a later sweep
    may take a retired file that nothing names; nothing is deleted by this).  Without it one such list stopped every ``gc`` for good (review of the classes D, I, N, T)."""
    names = {r.name for r in gone}
    damaged = lists2.write_list(client, repo_id, base, "damaged", head.top + 1, [f"{lists2.FOLDER}/{n}" for n in sorted(names)],
                                extra={"unread_before": [str(max(r.since for r in gone) + 1)]})          # gc never sweeps an upload that started below this: what the lists named is unknown. One above the entry that retired them, for an upload of that entry starts AT it (round 10, R10-2)

    def change(parent: "repolog.State | None", seq: int) -> repolog.State:
        parent = repolog.still_there(parent)
        if not names <= {r.name for r in parent.retired}:          # a gc forgot one meanwhile: it was not damaged, and a damaged list is kept for good and stops the sweep below it
            raise _Moved
        kept = tuple(r for r in parent.retired if r.name not in names)
        return replace(parent, retired=kept + (repolog.Retired(damaged[0], damaged[1], "damaged", seq),))

    try:
        return repolog.commit(client, repo_id, base, change, started_from=repolog.start_of(head))
    except repolog.OutcomeUnknown as exc:
        raise UpgradeError(str(exc)) from exc


def _scratch_objects(walk: Walk) -> "set[str]":
    if walk.bare is None:
        return set()
    done = run_git_checked([*git_util.inside(walk.bare), "cat-file", "--batch-all-objects", "--batch-check=%(objectname)"], walk.env, capture_output=True, text=True)
    return set(done.stdout.split())


def _no_answer(exc: Exception) -> str:
    """Why *exc* leaves open what a packfile holds, or "" when it is damaged: "not looked at" is no "not there" (W733)."""
    if isinstance(exc, upgrade2._Damaged):
        return ""
    if isinstance(exc, (upgrade2.NotFetched, SeafileAPIError)):
        return "a packfile that may hold it is listed and did not come"
    return "git was stopped over a packfile that may hold it, or could not check it"


def _walk_of_retired(client: SeafileClient, repo_id: str, folder: str, state: repolog.State, good: "dict[str, int]", old: "dict[str, int]", doubted: "dict[tuple[str, str], int]", tmp: Path,
                     incomplete: "list[str]", run: "_Run", say: "Callable[[str], None]") -> "Walk | None":
    """The good packs and the *old* ones in one scratch repository, and, for a ref that is still not whole and that this clone lacks too, the *doubted* ones (by folder and name): one that is
    damaged hides no other, and the room they take never keeps the old ones from being looked through."""
    from .scratch import scratch_needed, scratch_shortfall

    (tmp / "s").mkdir()
    walk = Walk(client, repo_id, tmp / "s", state.object_format)
    room = sum(good.values())

    def fits(more: "dict[Any, int]") -> "dict[Any, int]":
        """What of *more* there is room for, the largest left out first."""
        chosen, short = sorted(more.items(), key=lambda item: item[1]), None
        while chosen and (no_room := scratch_shortfall(scratch_needed((0 if walk.hashes else room) + sum(size for _name, size in chosen), read_back=room))):          # downloaded beside the first walk's copies
            short = short or no_room
            chosen.pop()
        if short:
            run.unread = run.unread or "there was no room to look through every packfile taken out of use earlier"
            say(f"{len(more) - len(chosen)} of the {len(more)} retired packfiles are not looked through: {short}. The clone is asked for what is missing.")
        return dict(chosen)

    def each(more: "dict[tuple[str, str], int]") -> None:
        for (where, name), size in sorted(more.items()):
            try:
                walk.add(where, {name: size}, {})
            except (SeafileAPIError, UpgradeError) as exc:
                if why := _no_answer(exc):
                    run.unread = f"{why} ({where.strip('/')}/{name}). If it is the same everywhere, restore that file from the library's history, or move it to another folder in the web " \
                                 "interface (do not delete it), and run repair again"
                say(f"A packfile that is not in use could not be read ({exc}); it is passed over.")

    try:
        if old := fits(old):
            walk.add(folder, good, {})
            each({(folder, name): size for name, size in old.items()})
        left = [n for n in incomplete if walk.bare is None or walk.incomplete({n: state.refs[n]})]
        doubted = fits(doubted) if left and doubted and _lacks(replace(state, refs={n: state.refs[n] for n in left})) else {}
        if doubted:
            walk.add(folder, good, {})
    except (SeafileAPIError, UpgradeError) as exc:
        # A packfile in use, read well a moment ago: whatever is said of it, no retired one was looked at, and the advice for a damaged file is not for this one
        run.unread = run.unread or "a packfile in use did not come whole when it was read again"
        say(f"The retired packfiles are not looked through ({str(exc).split('. ')[0]}); the clone is asked for what is missing.")
        return None
    each(doubted)
    return walk if walk.bare is not None else None


def _packs_in_leftovers(client: SeafileClient, repo_id: str, base: str, run: "_Run", say: "Callable[[str], None]") -> "dict[tuple[str, str], int]":
    """What a repair that was stopped before it moved them left, and a pack folder restored beside a new one (W746).  A folder that cannot be read only loses a source, like a retired list, and not
    the folders after it: this clone may have everything."""
    found: "dict[tuple[str, str], int]" = {}
    folders: "list[str | None]" = [None]
    for left in folders:
        try:
            if left is None:
                folders += [folder for folder, is_folder in leftover_folders(client, repo_id, base).items() if is_folder]
            else:
                found.update({at: size for at, size in packs_left_in(client, repo_id, left).items() if is_valid_pack_name(at[1])})
        except SeafileAPIError as exc:
            run.unread = run.unread or "a folder that a stopped command left could not be looked into"
            say(f"what stopped commands left could not all be looked through ({exc})")
    return found


def _from_retired(client: SeafileClient, repo_id: str, base: str, state: repolog.State, good: "list[repolog.Pack]", tmp: Path, usable: Walk,
                  incomplete: "list[str]", invalid: set[str], head: repolog.Head, run: "_Run", say: "Callable[[str], None]",
                  max_pack_bytes: "int | None" = None) -> "tuple[list[str], list[repolog.Pack]]":
    """Refs whose missing objects are in a packfile the log has retired but not yet forgotten: the objects they need are packed out of it under a new name (never the retired name, whose
    delete may be on its way).  Returns ``(the refs repaired, the new packs)``.  Retired lists that cannot be read, and packs that are gone, are simply not a source.
    What ``repair`` took out of use as damaged or missing is looked through too: such a file may be back from the trash, or have been whole all the time (git checks every object it reads);
    so is what a ``gc`` that stopped had begun to forget, and every packfile in the folders of the older layouts, whether a list names it or not: what an upgrade replaced (W709), what a
    take-in left out as damaged and somebody restored, what 0.10 had set aside (W716); and what is in the pack folder and no entry names: an upload whose writer was stopped before its
    entry may be the last whole copy (W736), or whose folder was never moved to its place (W746)."""
    folder = f"{base}/{remote2.PACK_FOLDER}"
    listed = _present(client, repo_id, base)
    old: "set[str]" = set()
    doubted: "set[str]" = set()
    for item in state.retired:
        if item.kind not in ("replaced", "removed", "damaged", "deleting"):
            continue
        try:
            names = lists2.read_list(client, repo_id, base, item.name, item.sha256)
        except SeafileAPIError as exc:
            if _no_longer_named(client, repo_id, base, {item.name}):          # forgotten meanwhile: its packs are deleted too
                continue
            # It only loses a source: said, so that "not in this clone" is not read as "nowhere"
            run.unread = run.unread or "a list of the packfiles taken out of use earlier could not be read"
            say(f"a retired list could not be read ({exc}), so the packfiles it names are not looked through")
            continue
        for name in names:
            leaf = name.rsplit("/", 1)[-1]
            if name.startswith("objects/pack2/") and leaf.endswith(".pack") and leaf in listed:
                (doubted if item.kind in ("damaged", "deleting") else old).add(leaf)
    doubted |= {n for n in listed if n.endswith(".pack") and numbering.original_of(n) is None and n not in {p.name for p in state.packs}}
    sizes = file_sizes(client.list_dir(repo_id, folder, fresh=True)) if old | doubted else {}
    one_by_one = {(folder, n): sizes[n] for n in doubted - old if n in sizes}
    for before in (f"{base}/objects/pack", f"{base}/{upgrade2.ASIDE}"):
        try:
            found_packs, _ = upgrade2._packs(client, repo_id, before, lambda text: None)
        except SeafileAPIError as exc:
            run.unread = run.unread or f"{before} could not be listed"
            say(f"{before} could not be listed ({exc}), so any packfiles there are not looked through")
            continue
        one_by_one.update({(before, n): size for n, size in found_packs.items()})
    one_by_one.update(_packs_in_leftovers(client, repo_id, base, run, say))
    if not old and not one_by_one:
        return [], []
    salvage = _walk_of_retired(client, repo_id, folder, state, {p.name: p.size for p in good}, {n: sizes[n] for n in old if n in sizes}, one_by_one,
                               tmp, incomplete, run, say)
    if salvage is None:
        return [], []
    assert salvage.bare is not None
    have = _scratch_objects(usable)
    fixed, needed = [], set()
    for name in incomplete:
        if salvage.incomplete({name: state.refs[name]}):
            continue
        walked = run_git_checked([*git_util.inside(salvage.bare), "rev-list", "--objects", state.refs[name]], salvage.env, capture_output=True, text=True)
        needed |= {line.split()[0] for line in git_util.lines(walked.stdout) if line.strip()}
        fixed.append(name)
    if not fixed or not (needed - have):
        return [], []
    invalid.update(salvage.not_a_commit({n: state.refs[n] for n in fixed}))
    out = tmp / "from-retired"
    out.mkdir()
    packed = run_git_checked([*git_util.inside(salvage.bare), "pack-objects", str(out / "pack"), *([f"--max-pack-size={max_pack_bytes}"] if max_pack_bytes else [])], salvage.env, input="".join(f"{o}\n" for o in sorted(needed - have)), capture_output=True, text=True)
    packs = [push2.upload_pack(client, repo_id, folder, p, p.with_suffix(".idx"), p.name[len("pack-"):-len(".pack")], head.top + 1)
             for p in git_util.pack_paths_from_output(out, packed.stdout)]
    say(f"Took the missing objects of {len(fixed)} ref(s) from packfiles that were no longer in use.")
    return fixed, packs


#: How a run ended, apart from the words: ``clean`` (nothing was wrong), ``fixed`` (everything it found is mended), ``partial`` (something
#: stays broken) and ``would_fix`` (a dry run found something to do).  The command's exit code is read from this, never from the text.
CLEAN, FIXED, PARTIAL, WOULD_FIX = "clean", "fixed", "partial", "would_fix"


class Told(str):
    """What to tell the person (it is a ``str``), and how the run ended (``outcome``)."""

    outcome: str

    def __new__(cls, text: str, outcome: str) -> "Told":
        made = super().__new__(cls, text)
        made.outcome = outcome
        return made

    @property
    def succeeded(self) -> bool:
        return self.outcome in (CLEAN, FIXED)


@dataclass
class _Run:
    """What the looks of one run have in common."""

    written: "list[str]" = field(default_factory=list)          # what a look that was overtaken had set aside already
    unread: str = ""          # why what is in a packfile that is not known to be damaged is not known
    fence: bool = False          # something that keeps older versions out was written back
    folder_went: bool = False          # the pack folder was gone at one of them: nothing is recorded as lost by this run, though its own rename has made the folder since


def _invalid_note(invalid: set[str]) -> str:
    return f"{NOT_REPAIRED} these branches do not name commits: {', '.join(sorted(invalid))}. Replace them with the intended commits or delete the invalid branches."


def repair(client: SeafileClient, repo_id: str, repo_path: str, *, dry_run: bool = False, max_pack_bytes: "int | None" = None,
           say: Callable[[str], None] = lambda text: None) -> Told:
    """Repair what can be repaired from this clone; return what to tell the person.  Raises :class:`UpgradeError` when it cannot judge."""
    run = _Run()
    for _look in range(repolog.SETTLE_TRIES):
        run.unread = ""          # each look reads them all again
        try:
            return _look_and_repair(client, repo_id, repo_path, run, dry_run=dry_run, max_pack_bytes=max_pack_bytes, say=say)
        except _Moved:
            say("Another machine changed the repository while repair looked at it: it is looked at again.")
        except (UpgradeError, SeafileAPIError, repolog.LogError, git_util.GitError) as exc:
            if run.written or run.fence:          # part of it is done: what is done is said, and "nothing was changed" would not be true
                exc.args = ("".join(run.written) + str(exc).replace("nothing was changed", "nothing more was changed"),)
                if isinstance(exc, repolog.LogRolledBack):
                    exc.args = (f"{exc}. The library was put back while repair ran, so what it had done before may be gone too",)
            raise
        except OSError as exc:          # this machine's disk: what is done already is said as well (W624)
            raise UpgradeError("".join(run.written) + local_failure(exc)) from exc
    raise UpgradeError("".join(run.written) + f"Other machines changed the repository each of the {repolog.SETTLE_TRIES} times repair looked at it: run repair again when they are done")


def _look_and_repair(client: SeafileClient, repo_id: str, repo_path: str, run: _Run, *, dry_run: bool, max_pack_bytes: "int | None", say: Callable[[str], None]) -> Told:
    base = repo_path.rstrip("/")
    head = repolog.writer_head(client, repo_id, base)
    if head is None or head.seq < 0:
        there = upgrade2.describe(client, repo_id, base)[0]          # what `upgrade` would say of it: "run upgrade first" led round in a circle over a folder with nothing in it (W543)
        if there == "old":
            raise UpgradeError("this repository is in the old format, which has no log: run 'git-remote-seafile upgrade <url>' first")
        if there == "empty":
            raise UpgradeError(f"there is no repository at {base or 'the library'} now, so there is nothing to repair. If the library was put back to an earlier state, a push from a clone that has "
                               "the history makes the repository again")
        raise UpgradeError("the log here holds no entry that counts yet, or the repository changed while this looked at it: run the command again")
    # Before anything is written: a missing folder stops the whole repair, not half of it (W378).
    folder_gone = _pack_folder_gone(client, repo_id, base, head.state)
    run.folder_went = run.folder_went or folder_gone
    if missing := _missing_list_folders(client, repo_id, base, head.state):
        raise FolderGone(*missing)
    head, broken_retired = _wrong_lists(client, repo_id, base, head, lambda state: state.retired)          # every kind: a damaged list that is gone stopped gc for good as well (round 8, R5-8)
    head, broken_indexes = _wrong_lists(client, repo_id, base, head, lambda state: state.indexes)
    no_objects = ""
    if broken_indexes:
        try:          # a rebuild reads it: gone, it stops the run here and not after half of it was written
            _listed_folder(client, repo_id, f"{base}/{payload2.FOLDER}")
        except FolderGone as exc:
            if not dry_run:
                raise
            no_objects = f"But {exc}. "          # a dry run says every damage it found, not only this one
    if not dry_run:
        for what in fence2.put_back(client, repo_id, repo_path, head.state):
            run.fence = True
            say(f"{what} was missing from this repository and has been written again")
    index_note = "".join(run.written)

    def wrote(text: str) -> str:
        run.written.append(text)
        return text

    if broken_retired:          # first: the rebuild below, and every gc, read the retired lists
        if dry_run:
            index_note += f"{len(broken_retired)} retired list(s) cannot be read ({broken_retired[0].name}); repair would set them aside so that gc can go on. "
        else:
            head = _set_aside_retired(client, repo_id, base, head, broken_retired)
            index_note += wrote(f"{len(broken_retired)} retired list(s) could not be read and were set aside (kept, never deleted): what they named stays where it is, "
                                f"and gc goes on, at entry {head.seq}. ")
    if broken_indexes:
        if dry_run:
            index_note += f"{len(broken_indexes)} large-file index file(s) cannot be read ({broken_indexes[0].name}); repair would list again every object the folders hold. {no_objects}"          # += : the retired lists above said theirs (round 10, R10-11)
        else:
            head = _rebuild_indexes(client, repo_id, base, head, broken_indexes)
            adopted_names = {n for ns in payload2.read_listing(client, repo_id, base, head.state.indexes).names.values() for n in ns}
            index_note += wrote(f"{len(broken_indexes)} unreadable large-file index file(s) were taken out of use (kept, never deleted) and "
                          f"{len(adopted_names)} large-file object(s) are listed again, at entry {head.seq}. Run 'git seafile-snapshot payload verify' to check the objects: "
                          f"one that only the damaged index named and the folders no longer hold cannot be listed. ")
    head, broken_seen = _wrong_lists(client, repo_id, base, head, lambda state: (state.seen,) if state.seen else ())
    if broken_seen:
        if dry_run:
            index_note += f"The record of what the last large-file cleanup saw ({broken_seen[0].name}) cannot be read; repair would set it aside. "
        else:
            head = _set_aside_seen(client, repo_id, base, head, broken_seen[0])
            index_note += wrote("The record of what the last large-file cleanup saw could not be read and was set aside (kept, never deleted): the next "
                           "'payload gc --payload-delete' cannot tell whether history was rewritten since that cleanup, so read its report before agreeing. ")
    state = head.state
    folder = f"{base}/{remote2.PACK_FOLDER}"
    bad: "dict[str, str]" = {}          # pack -> "absent" or "damaged"
    from .scratch import scratch_needed, scratch_shortfall
    short = scratch_shortfall(scratch_needed(sum(p.size for p in state.packs)))
    if short and not dry_run:
        raise UpgradeError(f"not started: {short}")
    tmp = git_util.new_scratch("git-seaf-repair-")
    try:
        if folder_gone:
            bad = {p.name: "absent" for p in state.packs}
        for pack in state.packs if not folder_gone else ():
            if (what := _judge_pack(client, repo_id, base, pack, tmp)) != "ok":
                bad[pack.name] = what              # absent, or whole twice and not what the log recorded: never judged from a listing or one failed transfer
        if bad and _no_longer_named(client, repo_id, base, set(bad)):          # a gc replaced it: before anything is said of it, in a dry run too
            raise _Moved
        good_refs = {n: s for n, s in state.refs.items()}
        usable = Walk(client, repo_id, tmp / "u", state.object_format)
        (tmp / "u").mkdir()
        usable.add(folder, {p.name: p.size for p in state.packs if p.name not in bad}, {})
        incomplete = usable.incomplete(good_refs)
        # A complete walk proves reachability, not that Git can install the
        # ref. Apply upgrade's branch check to each source of objects (R13-12).
        invalid = set(usable.not_a_commit(good_refs))
        if not bad and not incomplete and (state.broken or invalid):
            names = sorted(set(state.broken) | invalid)
            if invalid and (dry_run or set(state.broken) == invalid):
                return Told(index_note + _invalid_note(invalid), PARTIAL)
            if dry_run:
                return Told(index_note + f"Every branch and tag can be read to the end, but {len(names)} ref(s) are still recorded as broken ({', '.join(names[:3])}); repair would clear that record.", WOULD_FIX)

            def clear(parent: "repolog.State | None", seq: int) -> repolog.State:
                parent = repolog.still_there(parent)
                if not {p.name for p in state.packs} <= {p.name for p in parent.packs}:
                    raise _Moved          # another command took a pack out of the log since the refs were read to the end (design review 2026-12-25)
                judged = {n for n in names if parent.refs.get(n) == state.refs.get(n)}          # a ref someone has pushed to since was not looked at: it stays recorded
                broken = (set(parent.broken) - judged) | (invalid & judged)
                return replace(parent, broken=tuple(sorted(broken)))

            try:
                won = repolog.commit(client, repo_id, base, clear, started_from=repolog.start_of(head))
            except repolog.OutcomeUnknown as exc:
                raise UpgradeError(str(exc)) from exc
            if invalid:
                return Told(index_note + _invalid_note(invalid), PARTIAL)
            return Told(index_note + (f"Every packfile is there and every branch and tag can be read to the end; the record of {len(names)} broken ref(s) "
                                      f"({', '.join(names[:3])}) is cleared, log at entry {won.seq}."), FIXED)
        if not bad and not incomplete:
            nothing = ("Every packfile the log names is there and every branch and tag can be read to the end: nothing more to repair." if index_note
                       else "Every packfile the log names is there and every branch and tag can be read to the end: nothing to repair.")
            return Told(index_note + nothing, (WOULD_FIX if dry_run else FIXED) if index_note else CLEAN)          # a dry run that has something to set aside or list again has work to do
        if dry_run:
            if invalid:
                index_note += _invalid_note(invalid) + " "
            return Told(index_note + (f"{len(bad)} packfile(s) are missing or damaged ({', '.join(list(bad)[:3])}); {len(incomplete)} ref(s) cannot be read to the end"
                        f" ({', '.join(incomplete[:5])}). Run it again without --dry-run, in a clone that has the objects."), WOULD_FIX)
        salvaged, salvaged_packs = ([], []) if folder_gone else _from_retired(client, repo_id, base, state, [p for p in state.packs if p.name not in bad], tmp, usable, incomplete, invalid, head, run, say, max_pack_bytes)
        incomplete = [n for n in incomplete if n not in salvaged]
        try:
            git_dir = get_git_dir()
        except Exception as exc:
            if incomplete or not salvaged:
                raise UpgradeError("run this in a clone that has the missing objects (it is not inside a repository)") from exc
            git_dir = None
        if incomplete and git_util.is_shallow_repository():
            raise UpgradeError("this clone is shallow: it would repair with part of the history; run 'git fetch --unshallow' first (a seafile:// remote cannot send the rest: get it from where this clone was made, or work in a new, whole clone)")
        have = _scratch_objects(usable)
        repaired = [n for n in salvaged if n not in invalid]
        still: list[str] = []
        needed: set[str] = set()
        for name in incomplete:
            tip = good_refs[name]
            walked = run_git(["rev-list", "--objects", tip])
            if walked[2] != 0:
                still.append(name)
                continue
            needed |= {line.split()[0].decode("ascii") for line in walked[0].split(b"\n") if line.strip()}          # the names of files behind the ids need not be UTF-8 (W824)
            if name.startswith("refs/heads/") and push2._object_type(tip) != "commit":
                invalid.add(name)
            else:
                repaired.append(name)
        # One that is recorded as broken already stops nobody: nothing new would be said of it, and the others are repaired (W737)
        in_doubt = bool(set(still) - set(state.broken) or still and not repaired)
        if run.unread and in_doubt:
            raise CannotTell(f"not everything that {', '.join(still[:3])} needs was found, so nothing was changed: run repair again, on a computer with more memory and room or "
                             f"another network if it says this again, or in a clone that has the history. The reason: {run.unread}")
        if run.folder_went and in_doubt:
            raise CannotTell(f"{folder} was gone, and this clone does not have all of {', '.join(still[:3])}; nothing was changed: restore the folder from the library's trash, or run repair in a clone that has it")
        new_packs: list[repolog.Pack] = list(salvaged_packs)
        if needed - have:
            staging = git_util.new_scratch("grs-repair-", str(git_dir))
            try:
                made = git_util.create_packfiles(sorted(needed - have), staged_dir=staging, max_pack_bytes=max_pack_bytes)
                new_packs += _store_packs(client, repo_id, base, [p for _s, p, _i in made], head.top + 1, folder_gone)
            finally:
                remove_tree(staging)
        if folder_gone and new_packs:          # the folder is there again, so the placeholder that keeps old versions out no longer hides anything: before the entry, or a failure would follow a finished repair
            for what in fence2.put_back(client, repo_id, repo_path, None):
                say(f"{what} was missing from this repository and has been written again")
        damaged = sorted(bad)
        names = [f"objects/pack2/{n}" for n in damaged] + [f"objects/pack2/{n[:-5]}.idx" for n in damaged]
        damaged_lists = lists2.write_lists(client, repo_id, base, "damaged", head.top + 1, names)

        def change(parent: "repolog.State | None", seq: int) -> repolog.State:
            parent = repolog.still_there(parent)
            if repolog.packs_below_floor(new_packs, parent.floor):
                raise _Moved          # the floor rose above a new pack (3.6.6)
            if not {p.name for p in state.packs} <= {p.name for p in parent.packs}:          # every pack counted on, not only the damaged ones: a `gc --full` in between moves history aside (W364)
                raise _Moved
            # A ref found broken only now was sound to every push until this entry: one that landed since may have left out what is missing here, and its own ref would be recorded neither
            # checked nor broken (a clone then fails, and no later push sends the objects).  A ref recorded as broken before is one no push leans on.
            if set(still) - set(parent.broken) and any(state.refs.get(n) != v for n, v in parent.refs.items()):
                raise _Moved
            kept = tuple(p for p in parent.packs if p.name not in damaged)
            retired = parent.retired + lists2.retired(damaged_lists, "damaged", seq)
            # only what this run judged on the values it read: a ref someone has pushed to since is neither cleared nor marked
            unchanged = {n for n, v in state.refs.items() if parent.refs.get(n) == v}
            broken = (set(parent.broken) - (set(repaired) & unchanged)) | ((set(still) | invalid) & unchanged)
            return replace(parent, packs=kept + tuple(new_packs), retired=retired, broken=tuple(sorted(broken)))          # every other field is carried, those of a later version's pruning too

        try:
            won = repolog.commit(client, repo_id, base, change, started_from=repolog.start_of(head))
        except repolog.OutcomeUnknown as exc:
            raise UpgradeError(str(exc)) from exc
        parts = [index_note.strip()] if index_note else []
        parts += [f"Repaired {len(repaired)} ref(s): {len(new_packs)} packfile(s) written, log at entry {won.seq}."]
        if absent := [n for n in damaged if bad[n] == "absent"]:
            parts.append(f"{len(absent)} packfile(s) that are not there any more were taken out of use ({', '.join(absent[:3])}): if they were deleted, the library's {'history' if new_packs and run.folder_went else 'trash'} may still hold them" + ("; once they are restored, run repair again." if still else "."))          # the trash does not list a folder that is there again
        if len(damaged) > len(absent):
            parts.append(f"{len(damaged) - len(absent)} damaged packfile(s) were taken out of use and are kept (never deleted)."
                         + (" Where the library's history holds an earlier version of one, restore it and run repair again." if still else ""))
        if still:
            if behind := [n for n in still if run_git(["cat-file", "-e", good_refs[n]])[2] != 0] if run_git(["remote"])[0].strip() else []:          # it may hold exactly what is missing, and the server the rest (W748)
                parts.append(f"This clone has not fetched the newest state of {', '.join(behind[:3])}: run `git fetch` in it, then run repair again here. If it says the same after that, this is not the clone that can help.")
            parts.append(f"{NOT_REPAIRED} {', '.join(still)} (this clone does not have their objects either{', and ' + run.unread if run.unread else ''}). Run repair in a clone that has them; deleting or replacing those branches still works.")
        if invalid:
            parts.append(_invalid_note(invalid))
        return Told(" ".join(parts), PARTIAL if still or invalid else FIXED)
    finally:
        remove_tree(tmp)


__all__ = ["repair", "Told", "NOT_REPAIRED"]

