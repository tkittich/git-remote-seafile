"""``repair`` for a repository in format 2 (DESIGN_0.12_REDESIGN.md 3.8): it only adds, and nothing it takes out of use is ever deleted.

A pack the log names that is missing, the wrong size or does not hash to its record is *damaged*: its name moves to a retired list of that kind (never
forgotten).  The objects the refs need and no good pack holds are taken from the clone this runs in, packed, uploaded under a new name and listed in one
entry.  A failed download proves nothing: it is an error, not damage.
"""

from __future__ import annotations

import hashlib
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Iterable

from . import fence2, lists2, payload2, push2, remote2, repolog
from .client import SeafileAPIError, SeafileClient
from . import git_util
from .git_util import create_packfile, get_git_dir, remove_tree, run_git, run_git_checked
from .listing import file_of
from . import upgrade2
from .upgrade2 import UpgradeError, Walk, listed_size


#: how the result names refs that are still broken: the command then exits 1, as it does for a repair that did not happen
NOT_REPAIRED = "Not repaired:"

def _present(client: SeafileClient, repo_id: str, base: str) -> "dict[str, int]":
    return {e["name"]: listed_size(e) for e in _listed_folder(client, repo_id, f"{base}/{remote2.PACK_FOLDER}") if isinstance(e, dict) and e.get("type") != "dir"}


class CannotTell(UpgradeError):
    """The evidence is not enough to call a pack absent or damaged (a transfer failed, a listing disagrees with itself): repair changes nothing and says to run it again."""


class _Moved(Exception):
    """Another machine changed the log so that what this run judged is no longer what the repository rests on: nothing is written from it, and :func:`repair` looks again."""


def _no_longer_named(client: SeafileClient, repo_id: str, base: str, names: "set[str]") -> bool:
    """Whether the log, read now, has let go of one of *names*: a cleanup drops the name first and deletes the file after, so a file that is missing says nothing then (``repolog.settled``)."""
    later = repolog.read_head(client, repo_id, base)
    return later is not None and not names <= repolog.names_in(later.state)


def _judge_pack(client: SeafileClient, repo_id: str, base: str, pack: repolog.Pack, tmp: Path) -> str:
    """``"ok"``, ``"absent"`` or ``"damaged"`` for one pack the log names; raises :class:`CannotTell` unless the evidence is whole (design 3.8).

    *absent*: two fresh listings lack the name and a download answers "missing".  *damaged*: two complete downloads, at the listed size, whose bytes
    are not what the log recorded.  A transfer that fails, or a listed name that cannot be downloaded, proves nothing about the pack."""
    import hashlib

    from .packs import fetch_pack_artifact

    path = f"{base}/{remote2.PACK_FOLDER}/{pack.name}"
    here = tmp / f"judge-{pack.name}"
    for _attempt in range(2):
        listed = pack.name in _present(client, repo_id, base)
        try:
            reason = fetch_pack_artifact(client, repo_id, path, here, expected_size=pack.size)
        except SeafileAPIError as exc:
            raise CannotTell(f"{pack.name} could not be fetched to be judged ({exc}); nothing was changed: run repair again") from exc
        if reason == "missing":
            if listed:
                raise CannotTell(f"{pack.name} is listed but could not be downloaded; nothing was changed: run repair again")
            continue                                            # not listed and not downloadable: the second look decides
        if reason is not None and reason != "truncated":
            raise CannotTell(f"{pack.name} could not be downloaded whole ({reason}); nothing was changed: run repair again")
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


def _unreadable(client: SeafileClient, repo_id: str, base: str, lists: "Iterable[Any]") -> "list[Any]":          # anything with a ``name`` and a ``sha256``: a list file the head names, or a retired one
    """Those of the list files the head names that cannot be read and hash-checked.  A failed *read* of the server is an error, not damage."""
    bad: list[repolog.Listed] = []
    lists = tuple(lists)
    if lists:
        _listed_folder(client, repo_id, f"{base.rstrip('/')}/{lists2.FOLDER}")          # the folder gone is not every list in it damaged (W378)
    for listed in lists:
        for _look in range(2):                                          # judged on two complete reads, like a pack
            try:
                data = file_of(client, repo_id, f"{base.rstrip('/')}/{lists2.FOLDER}/{listed.name}", max_bytes=lists2.MAX_LIST_BYTES)
            except SeafileAPIError as exc:
                raise CannotTell(f"{listed.name} could not be read ({exc}); nothing was changed: run repair again") from exc
            if data is not None and hashlib.sha256(data).hexdigest() == listed.sha256:
                break
        else:
            bad.append(listed)
    return bad


def _wrong_lists(client: SeafileClient, repo_id: str, base: str, head: repolog.Head, pick: "Callable[[repolog.State], Iterable[Any]]") -> "tuple[repolog.Head, list[Any]]":
    """``_unreadable`` of what *pick* takes from the state, of the newest head that still names them all."""
    head, wrong = repolog.settled(client, repo_id, base, head, lambda state: {i.name for i in _unreadable(client, repo_id, base, pick(state))})
    return head, [i for i in pick(head.state) if i.name in wrong]


def _listed_folder(client: SeafileClient, repo_id: str, path: str) -> "list[Any]":
    """What a folder that is there holds.  "It is not there" is not "it is empty": an index built from that would leave its files to ``gc`` (W363), and a missing pack folder is not every pack lost (W378)."""
    entries = client.list_dir_checked(repo_id, path, fresh=True)
    parent, _, name = path.rstrip("/").rpartition("/")
    if entries is None and any(e.get("name") == name for e in client.list_dir(repo_id, parent or "/", fresh=True)):
        entries = client.list_dir_checked(repo_id, path, fresh=True)          # its parent lists it: one "not found" is not a folder that is gone
        if entries is None:
            raise CannotTell(f"{path} is listed but could not be read; nothing was changed: run repair again")
    if entries is None:
        raise UpgradeError(f"the folder {path} could not be read (moved or deleted in the web interface, or the server is behind), so nothing was changed: "
                           "restore it from the library's trash if it was deleted (if it is gone for good, make an empty folder of that name), then run repair again")
    return entries


def _fan_out_folders(client: SeafileClient, repo_id: str, base: str) -> "list[str]":
    """The large-file folders that are there, ``00`` to ``ff``."""
    held = _listed_folder(client, repo_id, f"{base}/{payload2.FOLDER}")
    there = {e.get("name") for e in held if isinstance(e, dict) and e.get("type") == "dir"}
    return [f"{n:02x}" for n in range(256) if f"{n:02x}" in there]


def _one_of_each(names: "dict[str, int]") -> "dict[str, int]":
    """One name for each content and size: a rebuild that was killed left its copies beside the originals, and copying both doubled them every time, until the quota refused (W379)."""
    kept = {(payload2.parse_name(name)[0], size): name for name, size in sorted(names.items())}          # type: ignore[index]
    return {name: size for (_sha, size), name in kept.items()}


def _rebuild_indexes(client: SeafileClient, repo_id: str, base: str, head: repolog.Head, bad: "list[repolog.Listed]") -> repolog.Head:
    """Replace unreadable indexes by one that lists every well-formed object the large-file folders hold, **under new names** (design 3.8).

    An object that exists but that no entry names may have its delete on its way (a `forget` that already read its list, a sweep): naming it
    would be acting by name after a judgment (class A).  So each candidate is copied inside the library (a server-side copy of metadata) into a
    folder of this run, renamed there to ``<sha>-<this entry's number>-<random>``, and moved into its fan-out folder; only the copies that a fresh
    listing shows at the original's size are named.  A delete that lands on the old name later does not matter.  Sizes are what is checked
    (``payload verify`` reads the bytes).  Adds only: the damaged list files move to a retired list of kind *damaged*, and no object is touched.
    What a retired list still names is not copied (it is on its way out)."""
    retired_now: "set[str]" = set()
    for item in head.state.retired:
        try:
            retired_now |= set(lists2.read_list(client, repo_id, base, item.name, item.sha256))          # whole repository paths: the upgrade retired `payload/objects/ab/<sha>` and the live copy `payload2/ab/<sha>` has the same last part (round 12, P2-1: class P)
        except (SeafileAPIError, ValueError) as exc:
            if _no_longer_named(client, repo_id, base, {item.name}):
                raise _Moved from exc
            raise UpgradeError(f"the retired list {item.name} cannot be read ({exc}), so the index is not rebuilt now: nothing it names may be adopted unread; run repair again") from exc
    candidates: "dict[str, dict[str, int]]" = {}          # fan-out folder -> {name: size}
    for prefix in _fan_out_folders(client, repo_id, base):
        for entry in _listed_folder(client, repo_id, f"{base}/{payload2.FOLDER}/{prefix}"):
            name = entry.get("name", "") if isinstance(entry, dict) else ""
            parsed = payload2.parse_name(name) if isinstance(name, str) else None
            if parsed is not None and entry.get("type") != "dir" and f"{payload2.FOLDER}/{prefix}/{name}" not in retired_now:
                candidates.setdefault(prefix, {})[name] = listed_size(entry)          # a listing without a size stops the rebuild: an object left out of the new index is one `gc` takes for named by nothing (round 10, R10-11)
    candidates = {prefix: _one_of_each(names) for prefix, names in candidates.items()}
    short = upgrade2.quota_short(client, sum(size for names in candidates.values() for size in names.values()))          # the take-in asks before it copies (round 11, O5); the rebuild copied every object with no look (round 12, P2-9)
    if short:
        raise UpgradeError(f"not started: {short.replace('the upgrade copies', 'the rebuild copies')}. Free space first; nothing was changed")
    start = head.top + 1
    adopted, skipped = payload2.copy_under_new_names(client, repo_id, base, f"{base}/{payload2.FOLDER}", candidates, start)
    if skipped:          # an index rebuilt without them would be readable, so no later run would look again, and `gc` would delete them as named by nothing
        raise UpgradeError(f"{skipped} large-file object(s) could not be copied to a new name, so the index was not rebuilt and nothing was changed; run repair again")
        sys.stderr.flush()
    new_indexes = payload2.write_indexes(client, repo_id, base, start, sorted(adopted))
    gone = {item.name for item in bad}
    # A folder moved away altogether looks like one that was never there, and what is in it would be swept once it came back: `gc` sweeps nothing that started below this entry (W363).
    damaged = lists2.write_list(client, repo_id, base, "damaged", start, [f"{lists2.FOLDER}/{name}" for name in sorted(gone)], extra={"unread_before": [str(start)]})

    def change(parent: "repolog.State | None", seq: int) -> repolog.State:
        assert parent is not None
        if not gone <= {i.name for i in parent.indexes}:
            raise _Moved
        keep = tuple(i for i in parent.indexes if i.name not in gone)
        return replace(parent, indexes=keep + tuple(new_indexes), retired=parent.retired + (repolog.Retired(damaged[0], damaged[1], "damaged", seq),))

    try:
        return repolog.commit(client, repo_id, base, change, started_from=repolog.start_of(head))
    except repolog.OutcomeUnknown as exc:
        raise UpgradeError(str(exc)) from exc


def _set_aside_seen(client: SeafileClient, repo_id: str, base: str, head: repolog.Head, gone: repolog.Listed) -> repolog.Head:
    damaged = lists2.write_list(client, repo_id, base, "damaged", head.top + 1, [f"{lists2.FOLDER}/{gone.name}"])

    def change(parent: "repolog.State | None", seq: int) -> repolog.State:
        assert parent is not None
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
        assert parent is not None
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
    done = run_git_checked(["-C", str(walk.bare), "cat-file", "--batch-all-objects", "--batch-check=%(objectname)"], walk.env, capture_output=True, text=True)
    return set(done.stdout.split())


def _from_retired(client: SeafileClient, repo_id: str, base: str, state: repolog.State, good: "list[repolog.Pack]", tmp: Path, usable: Walk,
                  incomplete: "list[str]", invalid: set[str], head: repolog.Head, say: "Callable[[str], None]") -> "tuple[list[str], list[repolog.Pack]]":
    """Refs whose missing objects are in a packfile the log has retired but not yet forgotten: the objects they need are packed out of it under a new name (never the retired name, whose
    delete may be on its way).  Returns ``(the refs repaired, the new packs)``.  Retired lists that cannot be read, and packs that are gone, are simply not a source."""
    folder = f"{base}/{remote2.PACK_FOLDER}"
    listed = _present(client, repo_id, base)
    old: "dict[str, int]" = {}
    for item in state.retired:
        if item.kind not in ("replaced", "removed"):
            continue
        try:
            names = lists2.read_list(client, repo_id, base, item.name, item.sha256)
        except SeafileAPIError as exc:
            if _no_longer_named(client, repo_id, base, {item.name}):          # forgotten meanwhile: its packs are deleted too
                continue
            # It only loses a source: said, so that "not in this clone" is not read as "nowhere"
            say(f"a retired list could not be read ({exc}), so the packfiles it names are not looked through")
            continue
        for name in names:
            leaf = name.rsplit("/", 1)[-1]
            if name.startswith("objects/pack2/") and leaf.endswith(".pack") and leaf in listed:
                old[leaf] = -1
    if not old:
        return [], []
    sizes = {str(e.get("name")): listed_size(e) for e in client.list_dir(repo_id, folder, fresh=True) if isinstance(e, dict) and e.get("type") != "dir"}
    from .scratch import scratch_needed, scratch_shortfall
    short = scratch_shortfall(scratch_needed(sum(p.size for p in good) + sum(sizes.get(n, 0) for n in old), read_back=sum(p.size for p in good)))          # downloaded beside the first walk's copies
    if short:
        say(f"The retired packfiles are not looked through: {short}. The clone is asked for what is missing.")
        return [], []
    salvage = Walk(client, repo_id, tmp / "s", state.object_format)
    (tmp / "s").mkdir()
    try:
        salvage.add(folder, {**{p.name: p.size for p in good}, **{n: sizes[n] for n in old if n in sizes}}, {})
    except (SeafileAPIError, UpgradeError) as exc:
        say(f"A retired packfile could not be read ({exc}); the clone is asked for what is missing.")
        return [], []
    assert salvage.bare is not None
    have = _scratch_objects(usable)
    fixed, needed = [], set()
    for name in incomplete:
        if salvage.incomplete({name: state.refs[name]}):
            continue
        walked = run_git_checked(["-C", str(salvage.bare), "rev-list", "--objects", state.refs[name]], salvage.env, capture_output=True, text=True)
        needed |= {line.split()[0] for line in git_util.lines(walked.stdout) if line.strip()}
        fixed.append(name)
    if not fixed or not (needed - have):
        return [], []
    invalid.update(salvage.not_a_commit({n: state.refs[n] for n in fixed}))
    out = tmp / "from-retired"
    out.mkdir()
    run_git_checked(["-C", str(salvage.bare), "pack-objects", str(out / "pack")], salvage.env, input="".join(f"{o}\n" for o in sorted(needed - have)), capture_output=True, text=True)
    packs = [push2.upload_pack(client, repo_id, folder, p, p.with_suffix(".idx"), p.name[len("pack-"):-len(".pack")], head.top + 1) for p in sorted(out.glob("pack-*.pack"))]
    say(f"Took the missing objects of {len(fixed)} ref(s) from retired packfiles the log still keeps.")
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


def _invalid_note(invalid: set[str]) -> str:
    return f"{NOT_REPAIRED} these branches do not name commits: {', '.join(sorted(invalid))}. Replace them with the intended commits or delete the invalid branches."


def repair(client: SeafileClient, repo_id: str, repo_path: str, *, dry_run: bool = False, max_pack_bytes: "int | None" = None,
           say: Callable[[str], None] = lambda text: None) -> Told:
    """Repair what can be repaired from this clone; return what to tell the person.  Raises :class:`UpgradeError` when it cannot judge."""
    written: list[str] = []          # what a look that was overtaken had set aside already
    for _look in range(repolog.SETTLE_TRIES):
        try:
            return _look_and_repair(client, repo_id, repo_path, written, dry_run=dry_run, max_pack_bytes=max_pack_bytes, say=say)
        except _Moved:
            say("Another machine changed the repository while repair looked at it: it is looked at again.")
    raise UpgradeError("".join(written) + f"Other machines changed the repository each of the {repolog.SETTLE_TRIES} times repair looked at it: run repair again when they are done")


def _look_and_repair(client: SeafileClient, repo_id: str, repo_path: str, written: "list[str]", *, dry_run: bool, max_pack_bytes: "int | None", say: Callable[[str], None]) -> Told:
    base = repo_path.rstrip("/")
    head = repolog.writer_head(client, repo_id, base)
    if head is None or head.seq < 0:
        raise UpgradeError("this repository has no log: it is not in format 2 (run 'git-remote-seafile upgrade <url>' first)")
    if not dry_run:
        for what in fence2.put_back(client, repo_id, repo_path):
            say(f"{what} was missing from this repository and has been written again")
    if head.state.packs:
        _present(client, repo_id, base)          # before anything is written: a missing pack folder stops the whole repair, not half of it (W378)
    index_note = "".join(written)

    def wrote(text: str) -> str:
        written.append(text)
        return text

    head, broken_retired = _wrong_lists(client, repo_id, base, head, lambda state: state.retired)          # every kind: a damaged list that is gone stopped gc for good as well (round 8, R5-8)
    if broken_retired:          # first: the rebuild below, and every gc, read the retired lists
        if dry_run:
            index_note += f"{len(broken_retired)} retired list(s) cannot be read ({broken_retired[0].name}); repair would set them aside so that gc can go on. "
        else:
            head = _set_aside_retired(client, repo_id, base, head, broken_retired)
            index_note += wrote(f"{len(broken_retired)} retired list(s) could not be read and were set aside (kept, never deleted): what they named stays where it is, "
                                f"and gc goes on, at entry {head.seq}. ")
    head, broken_indexes = _wrong_lists(client, repo_id, base, head, lambda state: state.indexes)
    if broken_indexes:
        if dry_run:
            index_note += f"{len(broken_indexes)} large-file index file(s) cannot be read ({broken_indexes[0].name}); repair would list again every object the folders hold. "          # += : the retired lists above said theirs (round 10, R10-11)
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
    bad: list[str] = []
    from .scratch import scratch_needed, scratch_shortfall
    short = scratch_shortfall(scratch_needed(sum(p.size for p in state.packs)))
    if short and not dry_run:
        raise UpgradeError(f"not started: {short}")
    tmp = Path(tempfile.mkdtemp(prefix="git-seaf-repair-"))
    try:
        for pack in state.packs:
            if _judge_pack(client, repo_id, base, pack, tmp) != "ok":
                bad.append(pack.name)              # absent, or whole twice and not what the log recorded: never judged from a listing or one failed transfer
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
                assert parent is not None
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
            return Told(index_note + (f"{len(bad)} packfile(s) are missing or damaged ({', '.join(bad[:3])}); {len(incomplete)} ref(s) cannot be read to the end"
                        f" ({', '.join(incomplete[:5])}). Run it again without --dry-run, in a clone that has the objects."), WOULD_FIX)
        salvaged, salvaged_packs = _from_retired(client, repo_id, base, state, [p for p in state.packs if p.name not in bad], tmp, usable, incomplete, invalid, head, say)
        incomplete = [n for n in incomplete if n not in salvaged]
        try:
            git_dir = get_git_dir()
        except Exception as exc:
            if incomplete or not salvaged:
                raise UpgradeError("run this in a clone that has the missing objects (it is not inside a repository)") from exc
            git_dir = None
        if incomplete and run_git(["rev-parse", "--is-shallow-repository"])[0].decode().strip() == "true":
            raise UpgradeError("this clone is shallow: it would repair with part of the history; run 'git fetch --unshallow' first")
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
            needed |= {line.split()[0] for line in git_util.lines(walked[0].decode()) if line.strip()}
            if name.startswith("refs/heads/") and push2._object_type(tip) != "commit":
                invalid.add(name)
            else:
                repaired.append(name)
        new_packs: list[repolog.Pack] = list(salvaged_packs)
        if needed - have:
            staging = Path(tempfile.mkdtemp(prefix="grs-repair-", dir=str(git_dir)))
            try:
                create_packfile(sorted(needed - have), staged_dir=staging, max_pack_bytes=max_pack_bytes)
                for pack_path in sorted(staging.glob("pack-*.pack")):
                    stem = pack_path.name[len("pack-"):-len(".pack")]
                    new_packs.append(push2.upload_pack(client, repo_id, folder, pack_path, pack_path.with_suffix(".idx"), stem, head.top + 1))
            finally:
                remove_tree(staging)
        damaged = sorted(bad)
        names = [f"objects/pack2/{n}" for n in damaged] + [f"objects/pack2/{n[:-5]}.idx" for n in damaged]
        damaged_lists = lists2.write_lists(client, repo_id, base, "damaged", head.top + 1, names)

        def change(parent: "repolog.State | None", seq: int) -> repolog.State:
            assert parent is not None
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
        if damaged:
            parts.append(f"{len(damaged)} damaged packfile(s) were taken out of use and are kept (never deleted).")
        if still:
            parts.append(f"{NOT_REPAIRED} {', '.join(still)} (this clone does not have their objects either). Run repair in a clone that has them; deleting or replacing those branches still works.")
        if invalid:
            parts.append(_invalid_note(invalid))
        return Told(" ".join(parts), PARTIAL if still or invalid else FIXED)
    finally:
        remove_tree(tmp)


__all__ = ["repair", "Told", "NOT_REPAIRED"]

