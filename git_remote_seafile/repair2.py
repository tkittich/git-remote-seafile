"""``repair`` for a repository in format 2 (DESIGN_0.12_REDESIGN.md 3.8): it only adds, and nothing it takes out of use is ever deleted.

A pack the log names that is missing, the wrong size or does not hash to its record is *damaged*: its name moves to a retired list of that kind (never
forgotten).  The objects the refs need and no good pack holds are taken from the clone this runs in, packed, uploaded under a new name and listed in one
entry.  A failed download proves nothing: it is an error, not damage.
"""

from __future__ import annotations

import os
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Callable

from . import lists2, payload2, push2, remote2, repolog
from .client import SeafileAPIError, SeafileClient
from .git_util import create_packfile, get_git_dir, remove_tree, run_git, run_git_checked
from .upgrade2 import UpgradeError, Walk


def _present(client: SeafileClient, repo_id: str, base: str) -> "dict[str, int]":
    return {e["name"]: int(e.get("size") or 0) for e in client.list_dir(repo_id, f"{base}/{remote2.PACK_FOLDER}", fresh=True) if isinstance(e, dict)}


class CannotTell(UpgradeError):
    """The evidence is not enough to call a pack absent or damaged (a transfer failed, a listing disagrees with itself): repair changes nothing and says to run it again."""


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


def _unreadable_indexes(client: SeafileClient, repo_id: str, base: str, state: repolog.State) -> "list[repolog.Listed]":
    """The large-file indexes the head names that cannot be read and hash-checked.  A failed *read* of the server is an error, not damage."""
    bad: list[repolog.Listed] = []
    for listed in state.indexes:
        try:
            lists2.read_list(client, repo_id, base, listed.name, listed.sha256)
        except (SeafileAPIError, ValueError):
            try:
                lists2.read_list(client, repo_id, base, listed.name, listed.sha256)          # judged on two reads, like a pack
            except (SeafileAPIError, ValueError):
                bad.append(listed)
    return bad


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
            retired_now |= {n.rsplit("/", 1)[-1] for n in lists2.read_list(client, repo_id, base, item.name, item.sha256)}
        except (SeafileAPIError, ValueError) as exc:
            raise UpgradeError(f"the retired list {item.name} cannot be read ({exc}), so the index is not rebuilt now: nothing it names may be adopted unread; run repair again") from exc
    candidates: "dict[str, dict[str, int]]" = {}          # fan-out folder -> {name: size}
    for n in range(256):
        prefix = f"{n:02x}"
        for entry in client.list_dir(repo_id, f"{base}/{payload2.FOLDER}/{prefix}", fresh=True):
            name = entry.get("name", "") if isinstance(entry, dict) else ""
            parsed = payload2.parse_name(name) if isinstance(name, str) else None
            if parsed is not None and entry.get("type") != "dir" and name not in retired_now and isinstance(entry.get("size"), int):
                candidates.setdefault(prefix, {})[name] = entry["size"]
    start = head.top + 1
    stage = f"{base}/payload2-adopt-{start}-{os.urandom(4).hex()}"
    adopted: list[str] = []
    skipped = 0
    if candidates:
        client.mkdir_p(repo_id, stage)
    for prefix, found in sorted(candidates.items()):
        source = f"{base}/{payload2.FOLDER}/{prefix}"
        fresh: "dict[str, tuple[str, int]]" = {}          # the new name -> (old name, size)
        if not client.copy_entries(repo_id, source, sorted(found), stage):
            skipped += len(found)
            continue
        for old, size in sorted(found.items()):
            parsed = payload2.parse_name(old)
            assert parsed is not None
            new = f"{parsed[0]}-{start}-{os.urandom(4).hex()}"
            status, landing = client.rename_entry_result(repo_id, f"{stage}/{old}", new)
            if status in (200, 201) and landing == new:
                fresh[new] = (old, size)
            else:
                skipped += 1
        if fresh and not client.move_entries(repo_id, stage, sorted(fresh), source):
            skipped += len(fresh)
            continue
        there = {e.get("name"): e.get("size") for e in client.list_dir(repo_id, source, fresh=True) if isinstance(e, dict)}
        for new, (_old, size) in fresh.items():
            if there.get(new) == size:
                adopted.append(new)
            else:
                skipped += 1
    if candidates and not client.list_dir(repo_id, stage, fresh=True):
        client.delete_entry(repo_id, stage)          # the folder this run made, empty
    if skipped:
        sys.stderr.write(f"Note: {skipped} large-file object(s) could not be copied to a new name and are not in the rebuilt index; run repair again\n")
        sys.stderr.flush()
    new_index = payload2.write_index(client, repo_id, base, start, sorted(adopted))
    gone = {item.name for item in bad}
    damaged = lists2.write_list(client, repo_id, base, "damaged", start, [f"{lists2.FOLDER}/{name}" for name in sorted(gone)])

    def change(parent: "repolog.State | None", seq: int) -> repolog.State:
        assert parent is not None
        keep = tuple(i for i in parent.indexes if i.name not in gone)
        return replace(parent, indexes=keep + (new_index,), retired=parent.retired + (repolog.Retired(damaged[0], damaged[1], "damaged", seq),))

    try:
        return repolog.commit(client, repo_id, base, change)
    except repolog.OutcomeUnknown as exc:
        raise UpgradeError(str(exc)) from exc


def _scratch_objects(walk: Walk) -> "set[str]":
    if walk.bare is None:
        return set()
    done = run_git_checked(["-C", str(walk.bare), "cat-file", "--batch-all-objects", "--batch-check=%(objectname)"], walk.env, capture_output=True, text=True)
    return set(done.stdout.split())


def repair(client: SeafileClient, repo_id: str, repo_path: str, *, dry_run: bool = False, max_pack_bytes: "int | None" = None,
           say: Callable[[str], None] = lambda text: None) -> str:
    """Repair what can be repaired from this clone; return what to tell the person.  Raises :class:`UpgradeError` when it cannot judge."""
    base = repo_path.rstrip("/")
    head = repolog.read_head(client, repo_id, base)
    if head is None or head.seq < 0:
        raise UpgradeError("this repository has no log: it is not in format 2 (run 'git-remote-seafile upgrade <url>' first)")
    state = head.state
    index_note = ""
    broken_indexes = _unreadable_indexes(client, repo_id, base, state)
    if broken_indexes:
        if dry_run:
            index_note = f"{len(broken_indexes)} large-file index file(s) cannot be read ({broken_indexes[0].name}); repair would list again every object the folders hold. "
        else:
            head = _rebuild_indexes(client, repo_id, base, head, broken_indexes)
            state = head.state
            index_note = (f"{len(broken_indexes)} unreadable large-file index file(s) were taken out of use (kept, never deleted) and every object "
                          f"the large-file folders hold is listed again, at entry {head.seq}. Run 'git seafile-snapshot payload verify' to check the objects. ")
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
        good_refs = {n: s for n, s in state.refs.items()}
        usable = Walk(client, repo_id, tmp / "u")
        (tmp / "u").mkdir()
        usable.add(folder, {p.name: p.size for p in state.packs if p.name not in bad}, {})
        incomplete = usable.incomplete(good_refs)
        if not bad and not incomplete and state.broken:
            names = sorted(state.broken)
            if dry_run:
                return index_note + f"Every branch and tag can be read to the end, but {len(names)} ref(s) are still recorded as broken ({', '.join(names[:3])}); repair would clear that record."

            def clear(parent: "repolog.State | None", seq: int) -> repolog.State:
                assert parent is not None
                return replace(parent, broken=tuple(n for n in parent.broken if n not in names))

            try:
                won = repolog.commit(client, repo_id, base, clear)
            except repolog.OutcomeUnknown as exc:
                raise UpgradeError(str(exc)) from exc
            return index_note + (f"Every packfile is there and every branch and tag can be read to the end; the record of {len(names)} broken ref(s) "
                                 f"({', '.join(names[:3])}) is cleared, log at entry {won.seq}.")
        if not bad and not incomplete:
            return index_note + ("Every packfile the log names is there and every branch and tag can be read to the end: nothing more to repair." if index_note
                                 else "Every packfile the log names is there and every branch and tag can be read to the end: nothing to repair.")
        if dry_run:
            return index_note + (f"{len(bad)} packfile(s) are missing or damaged ({', '.join(bad[:3])}); {len(incomplete)} ref(s) cannot be read to the end"
                    f" ({', '.join(incomplete[:5])}). Run it again without --dry-run, in a clone that has the objects.")
        try:
            git_dir = get_git_dir()
        except Exception as exc:
            raise UpgradeError("run this in a clone that has the missing objects (it is not inside a repository)") from exc
        if run_git(["rev-parse", "--is-shallow-repository"])[0].decode().strip() == "true":
            raise UpgradeError("this clone is shallow: it would repair with part of the history; run 'git fetch --unshallow' first")
        have = _scratch_objects(usable)
        repaired: list[str] = []
        still: list[str] = []
        needed: set[str] = set()
        for name in incomplete:
            tip = good_refs[name]
            walked = run_git(["rev-list", "--objects", tip])
            if walked[2] != 0:
                still.append(name)
                continue
            needed |= {line.split()[0] for line in walked[0].decode().splitlines() if line.strip()}
            repaired.append(name)
        new_packs: list[repolog.Pack] = []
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
        list_name = ""
        digest = ""
        if damaged:
            names = [f"objects/pack2/{n}" for n in damaged] + [f"objects/pack2/{n[:-5]}.idx" for n in damaged]
            list_name, digest = lists2.write_list(client, repo_id, base, "damaged", head.top + 1, names)

        def change(parent: "repolog.State | None", seq: int) -> repolog.State:
            assert parent is not None
            if repolog.packs_below_floor(new_packs, parent.floor):
                raise UpgradeError("the floor rose above a new pack while this ran (3.6.6); run repair again")
            if not set(damaged) <= {p.name for p in parent.packs}:
                raise UpgradeError("another repair or gc already took a damaged packfile out of use while this ran; run repair again")
            kept = tuple(p for p in parent.packs if p.name not in damaged)
            retired = parent.retired + ((repolog.Retired(list_name, digest, "damaged", seq),) if damaged else ())
            # only what this run judged on the values it read: a ref someone has pushed to since is neither cleared nor marked
            unchanged = {n for n, v in state.refs.items() if parent.refs.get(n) == v}
            broken = (set(parent.broken) - (set(repaired) & unchanged)) | (set(still) & unchanged)
            return repolog.State(refs=parent.refs, head=parent.head, object_format=parent.object_format, packs=kept + tuple(new_packs),
                                 indexes=parent.indexes, retired=retired, floor=parent.floor, lost=parent.lost, broken=tuple(sorted(broken)),
                                 seen=parent.seen, taken_in=parent.taken_in)

        try:
            won = repolog.commit(client, repo_id, base, change)
        except repolog.OutcomeUnknown as exc:
            raise UpgradeError(str(exc)) from exc
        parts = [index_note.strip()] if index_note else []
        parts += [f"Repaired {len(repaired)} ref(s): {len(new_packs)} packfile(s) uploaded from this clone, log at entry {won.seq}."]
        if damaged:
            parts.append(f"{len(damaged)} damaged packfile(s) were taken out of use and are kept (never deleted).")
        if still:
            parts.append(f"Not repaired: {', '.join(still)} (this clone does not have their objects either). Deleting or replacing those branches still works.")
        return " ".join(parts)
    finally:
        remove_tree(tmp)


__all__ = ["repair"]

