"""``repair`` for a repository in format 2 (DESIGN_0.12_REDESIGN.md 3.8): it only adds, and nothing it takes out of use is ever deleted.

A pack the log names that is missing, the wrong size or does not hash to its record is *damaged*: its name moves to a retired list of that kind (never
forgotten).  The objects the refs need and no good pack holds are taken from the clone this runs in, packed, uploaded under a new name and listed in one
entry.  A failed download proves nothing: it is an error, not damage.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Callable

from . import lists2, push2, remote2, repolog
from .client import SeafileClient
from .git_util import create_packfile, get_git_dir, remove_tree, run_git, run_git_checked
from .upgrade2 import UpgradeError, Walk


def _present(client: SeafileClient, repo_id: str, base: str) -> "dict[str, int]":
    return {e["name"]: int(e.get("size") or 0) for e in client.list_dir(repo_id, f"{base}/{remote2.PACK_FOLDER}", fresh=True) if isinstance(e, dict)}


def _reads_whole(walk: Walk, folder: str, pack: repolog.Pack) -> bool:
    """Whether the pack downloads complete at its size, reads as a pack and hashes to the log's record.  Judged on two downloads: one proves nothing.

    A failure to *fetch* (the network, the server) is not damage and raises; only a pack that arrived whole and is wrong counts.
    """
    for _attempt in range(2):
        try:
            walk.hashes.pop(pack.name, None)
            walk.add(folder, {pack.name: pack.size}, {})
        except (RuntimeError, UpgradeError):          # git refused the bytes (index-pack): the transfer itself did not fail
            continue
        if walk.hashes[pack.name] == pack.sha256:
            return True
    return False


def _scratch_objects(walk: Walk) -> "set[str]":
    if walk.bare is None:
        return set()
    done = run_git_checked(["-C", str(walk.bare), "cat-file", "--batch-all-objects", "--batch-check=%(objectname)"], walk.env, capture_output=True, text=True)
    return set(done.stdout.split())


def repair(client: SeafileClient, repo_id: str, repo_path: str, *, dry_run: bool = False,
           say: Callable[[str], None] = lambda text: None) -> str:
    """Repair what can be repaired from this clone; return what to tell the person.  Raises :class:`UpgradeError` when it cannot judge."""
    base = repo_path.rstrip("/")
    head = repolog.read_head(client, repo_id, base)
    if head is None or head.seq < 0:
        raise UpgradeError("this repository has no log: it is not in format 2 (run 'git-remote-seafile upgrade <url>' first)")
    state = head.state
    folder = f"{base}/{remote2.PACK_FOLDER}"
    present = _present(client, repo_id, base)
    bad = [p.name for p in state.packs if present.get(p.name) != p.size]
    tmp = Path(tempfile.mkdtemp(prefix="git-seaf-repair-"))
    try:
        walk = Walk(client, repo_id, tmp)
        for pack in state.packs:
            if pack.name in bad:
                continue
            if not _reads_whole(walk, folder, pack):
                bad.append(pack.name)              # complete, at its size, twice, and not what the log recorded or not a pack git can read
        good_refs = {n: s for n, s in state.refs.items()}
        usable = Walk(client, repo_id, tmp / "u")
        (tmp / "u").mkdir()
        usable.add(folder, {p.name: p.size for p in state.packs if p.name not in bad}, {})
        incomplete = usable.incomplete(good_refs)
        if not bad and not incomplete:
            return "Every packfile the log names is there and every branch and tag can be read to the end: nothing to repair."
        if dry_run:
            return (f"{len(bad)} packfile(s) are missing or damaged ({', '.join(bad[:3])}); {len(incomplete)} ref(s) cannot be read to the end"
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
                create_packfile(sorted(needed - have), staged_dir=staging)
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
            kept = tuple(p for p in parent.packs if p.name not in damaged)
            retired = parent.retired + ((repolog.Retired(list_name, digest, "damaged", seq),) if damaged else ())
            broken = (set(parent.broken) - set(repaired)) | set(still)
            return repolog.State(refs=parent.refs, head=parent.head, object_format=parent.object_format, packs=kept + tuple(new_packs),
                                 indexes=parent.indexes, retired=retired, floor=parent.floor, lost=parent.lost, broken=tuple(sorted(broken)),
                                 seen=parent.seen, taken_in=parent.taken_in)

        try:
            won = repolog.commit(client, repo_id, base, change)
        except repolog.OutcomeUnknown as exc:
            raise UpgradeError(str(exc)) from exc
        parts = [f"Repaired {len(repaired)} ref(s): {len(new_packs)} packfile(s) uploaded from this clone, log at entry {won.seq}."]
        if damaged:
            parts.append(f"{len(damaged)} damaged packfile(s) were taken out of use and are kept (never deleted).")
        if still:
            parts.append(f"Not repaired: {', '.join(still)} (this clone does not have their objects either). Deleting or replacing those branches still works.")
        return " ".join(parts)
    finally:
        remove_tree(tmp)


__all__ = ["repair"]

