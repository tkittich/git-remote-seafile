"""prune.py - ``gc --prune``: removing what no branch or tag reaches.

The server has no "delete only if unchanged", the push lock is not absolute, and no server rule
bounds how late a write lands.  So no delete rests on one look: unreachable objects first move to
packs in ``objects/aside/``, which clones do not read, and only a run at least a grace period later
may drop them.

**The rule:** an object leaves the repository only if it was in an aside pack at least the grace
period old that an earlier run had seen (one that run did not write itself: seen at least the grace
period ago), is in no ``objects/pack`` pack of this run, and no ref read
after that pack was listed reaches it.  The rule is checked against the packs actually written,
before anything is deleted.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from .client import SeafileAPIError, SeafileClient, read_listed_text
from .config import RemoteConfig
from .gc import (
    _fetch_and_verify_pack_pair,
    _init_scratch,
    _upload_new_packs,
    _verify_content,
    _verify_ref_mirror,
    _verify_upload,
    refs_outside_namespaces,
    scratch_needed,
    scratch_shortfall,
)
from .git_util import PACK_BIG_FILE_THRESHOLD, run_git_checked
from .lock import RemoteLock, describe_ownership_failure
from .packs import is_valid_pack_name
from .refs import REF_NAMESPACES, is_valid_ref_name, iter_refs

DEFAULT_GRACE_DAYS = 7.0
MIN_GRACE_DAYS = 1.0
#: The folder under ``objects/`` that holds what no ref reached.  Every version lists only
#: ``objects/pack`` for a clone, so older clients ignore it.
ASIDE = "aside"
#: What each run saw: the refs (to name one lost later) and the aside packs (one not recorded is
#: never due, whatever its time says).  A run records the packs it writes itself, so for those only
#: their time counts.  A pack found without a record (restored from the trash, which keeps its old
#: time) also gets ``seen``, the server time it was found, and waits from then (reviews r59, r62).
_RECORD = "pruned-refs.json"
_SHOWN = 20


class _Refused(RuntimeError):
    """The run must not go on; nothing it found is deleted."""


def _scrubbed_env(home: Path) -> dict[str, str]:
    """git for a decision about what may be deleted: no variable and no configuration of the machine
    may narrow what is reachable (a graft file in the environment did, in every run alike: r56)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(HOME=str(home), XDG_CONFIG_HOME=str(home), USERPROFILE=str(home),
               GIT_CONFIG_NOSYSTEM="1", GIT_NO_REPLACE_OBJECTS="1", GIT_TERMINAL_PROMPT="0")
    return env


def _git(repo: Path, args: list[str], env: dict[str, str], renew: Any, **kwargs: Any) -> str:
    done = run_git_checked(["-C", str(repo), *args], env, capture_output=True, text=True,
                           encoding="utf-8", errors="surrogateescape", renew=renew, **kwargs)
    if done.returncode != 0:
        raise _Refused(f"git {args[0]} failed: {str(done.stderr).strip()}")
    return str(done.stdout)


def _objects_in(repo: Path, pack: Path, env: dict[str, str], renew: Any) -> set[str]:
    """The object ids of one local pack, from its index."""
    with open(pack.with_suffix(".idx"), "rb") as fh:
        listed = _git(repo, ["show-index"], env, renew, stdin=fh)
    return {line.split()[1] for line in listed.splitlines() if line}


def _reachable(repo: Path, env: dict[str, str], renew: Any) -> dict[str, str]:
    """Every object the refs of *repo* reach, with its path if it has one; a missing one raises."""
    try:
        listed = _git(repo, ["rev-list", "--objects", "--all"], env, renew)
    except _Refused as exc:
        raise _Refused(f"a branch or tag needs an object no packfile holds; run "
                       f"'git-remote-seafile repair' first ({exc})") from None
    return {line[:line.find(" ")] if " " in line else line: line.partition(" ")[2]
            for line in listed.split("\n") if line}


def _write_refs(repo: Path, refs: dict[str, str], env: dict[str, str], name: str) -> None:
    (repo / "packed-refs").write_bytes(
        "".join(f"{sha} {ref}\n" for ref, sha in sorted(refs.items())).encode("utf-8"))
    _verify_ref_mirror(repo, refs, env, name)


def _pack_objects(repo: Path, ids: set[str], paths: dict[str, str], out: Path, kind: str, run: str,
                  limit: int, env: dict[str, str], renew: Any) -> list[Path]:
    """Self-contained pack(s) of exactly *ids*, under names no pack ever had (review r44).  The paths
    are given so that git finds deltas as well as it did before."""
    if not ids:
        return []      # git would write an empty pack, under one fixed name
    out.mkdir(parents=True, exist_ok=True)
    wanted = "".join(f"{oid} {paths.get(oid, '')}\n" for oid in sorted(ids))
    _git(repo, ["-c", f"core.bigFileThreshold={PACK_BIG_FILE_THRESHOLD}", "pack-objects", "-q",
                f"--max-pack-size={limit}", str(out / "pack")], env, renew, input=wanted)
    made = []
    for pack in sorted(out.glob("pack-*.pack")):
        name = f"pack-{kind}{run}-{pack.name[len('pack-'):]}"
        pack.with_suffix(".idx").replace(out / f"{name[:-5]}.idx")
        pack.replace(out / name)
        made.append(out / name)
    return made


def _tip_commits(repo: Path, ids: set[str], env: dict[str, str], renew: Any) -> list[str]:
    """The newest commits among *ids*, as ``abc1234 2026-01-31 subject``: what a person recognises."""
    if not ids:
        return []
    typed = _git(repo, ["cat-file", "--batch-check=%(objectname) %(objecttype)"], env, renew,
                 input="".join(f"{oid}\n" for oid in sorted(ids)))
    commits = [line.split()[0] for line in typed.splitlines() if line.endswith(" commit")]
    if not commits:
        return []
    parents = _git(repo, ["rev-list", "--parents", "--no-walk", "--stdin"], env, renew,
                   input="".join(f"{oid}\n" for oid in commits))
    older = {word for line in parents.splitlines() for word in line.split()[1:]}
    tips = [oid for oid in commits if oid not in older]
    shown = _git(repo, ["log", "--no-walk", "--date=short", "--format=%h %ad %s", "--stdin"], env, renew,
                 input="".join(f"{oid}\n" for oid in tips))
    return ["".join(ch for ch in line if ch.isprintable())[:100] for line in shown.splitlines()]


def prune_repository(
    client: SeafileClient,
    repo_id: str,
    repo_path: str,
    *,
    grace_days: float = DEFAULT_GRACE_DAYS,
    config: RemoteConfig | None = None,
    allow_low_disk: bool = False,
) -> dict[str, Any]:
    """One ``gc --prune`` run.  ``status`` is ``"ok"``, ``"incomplete"`` (a delete was not made;
    nothing is lost) or ``"error"`` (with ``message``; nothing was deleted)."""
    if not (grace_days >= MIN_GRACE_DAYS and math.isfinite(grace_days)):
        return {"status": "error", "message": f"the grace period must be at least {MIN_GRACE_DAYS:g} day"}
    base = repo_path.rstrip("/")
    cfg = config if config is not None else RemoteConfig.load()
    try:
        with RemoteLock(client, repo_id, base, config=config) as lock:
            # No override: a folder hidden from this account is hidden in every run, so its branches
            # would be set aside and then dropped (review r58).
            risk = client.hidden_history_risk(repo_id)
            if isinstance(risk, str) and risk:
                raise _Refused(f"{risk}; a folder permission can hide branches from this account, and "
                               "pruning would then drop their commits. Run it as the library's owner")
            with tempfile.TemporaryDirectory(prefix="git-seaf-prune-", ignore_cleanup_errors=True) as td:
                return _run(client, repo_id, base, Path(td), lock, cfg, grace_days * 86400, allow_low_disk)
    except (_Refused, RuntimeError, SeafileAPIError, OSError) as exc:
        return {"status": "error", "message": str(exc)}


def _listing(client: SeafileClient, repo_id: str, folder: str) -> dict[str, dict[str, Any]]:
    return {str(e["name"]): e for e in client.list_dir(repo_id, folder)
            if isinstance(e, dict) and e.get("name") and e.get("type") != "dir"}


def _stamp(entry: dict[str, Any] | None) -> float | None:
    value = (entry or {}).get("mtime")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return float(value)
    return None


def _run(client: SeafileClient, repo_id: str, base: str, tmp: Path, lock: RemoteLock, cfg: RemoteConfig,
         grace: float, allow_low_disk: bool) -> dict[str, Any]:
    pack_dir, aside_dir = f"{base}/objects/pack", f"{base}/objects/{ASIDE}"

    def renew() -> None:
        lock.maybe_renew(20.0)

    def progress(done: int, total: int) -> None:
        renew()

    def say(text: str) -> None:
        sys.stderr.write(text + "\n")
        sys.stderr.flush()

    def read_refs() -> dict[str, str]:
        stray = refs_outside_namespaces(client, repo_id, base, numbered_too=True)
        if stray:
            raise _Refused("refs this run cannot take as roots exist, so their commits would look unused:\n  "
                           + "\n  ".join(sorted(stray)) + "\nMove or delete them first.")
        found: dict[str, str] = {}
        for namespace in REF_NAMESPACES:
            for ref, sha in iter_refs(client, repo_id, base, namespace, strict=True, renew=renew):
                if not sha or not sha.strip():
                    raise _Refused(f"empty id for ref '{ref}'")
                found[ref] = sha.strip()
        if not found:
            raise _Refused("no refs could be read, so no object can be proven reachable")
        return found

    # 1. The listing first: only what is in it is ever deleted.
    active = _listing(client, repo_id, pack_dir)
    aside = _listing(client, repo_id, aside_dir)
    active_packs = sorted(n for n in active if n.endswith(".pack"))
    aside_packs = sorted(n for n in aside if n.endswith(".pack"))
    for name in (*active_packs, *aside_packs):
        if not is_valid_pack_name(name):
            raise _Refused(f"invalid packfile name '{name}' on the remote")
    if set(active_packs) & set(aside_packs):
        raise _Refused("one packfile name is in both objects/pack and objects/aside")
    record = _read_record(client, repo_id, aside_dir, aside, say)

    # 2. "Now" is the server's time on a file of this run, needed only to age what is set aside.  A pack
    #    no earlier run saw is young, and so is one with no readable time.
    run = os.urandom(4).hex()
    due: list[str] = []
    seen: dict[str, float] = {}
    now: float | None = None
    if aside_packs:
        marker = f"now-{run}"
        client.upload_file(repo_id, aside_dir, marker, b"1\n", replace=True)
        try:
            now = _stamp(_listing(client, repo_id, aside_dir).get(marker))
        finally:
            _drop_quietly(client, repo_id, f"{aside_dir}/{marker}")
        if now is None:
            raise _Refused("the server did not say when this run's marker was written")
        for name in aside_packs:
            if name not in record["aside"]:
                seen[name] = now
            elif name in record["seen"]:
                value = record["seen"][name]
                seen[name] = now if value is None else value      # unreadable: it waits again
        due = [n for n in aside_packs if n in record["aside"] and (_stamp(aside[n]) or now) <= now - grace
               and seen.get(n, 0.0) <= now - grace]
        for name, entry in aside.items():      # what a killed run left behind
            if name.startswith("now-") and (_stamp(entry) or now) <= now - grace:
                _drop_quietly(client, repo_id, f"{aside_dir}/{name}")

    # 3. The refs, after the listing.
    refs = read_refs()

    # 4. Everything listed, downloaded and verified.
    total = sum(int(e.get("size") or 0) for e in (*active.values(), *aside.values()))
    if not allow_low_disk:
        short = scratch_shortfall(scratch_needed(total, read_back=total))
        if short:
            raise _Refused(f"not started: {short}")
    home = tmp / "home"
    home.mkdir()
    env = _scrubbed_env(home)
    union, union_packs = _init_scratch(tmp, active_packs or aside_packs, env)
    for folder, names, listed in ((pack_dir, active_packs, active), (aside_dir, aside_packs, aside)):
        for name in names:
            renew()
            say(f"  Downloading {name}...")
            try:
                problem = _fetch_and_verify_pack_pair(
                    client, repo_id, folder, name, listed[name].get("size"),
                    listed.get(name[:-5] + ".idx", {}).get("size"), union_packs, union, env, progress,
                    op="pruning")
            except RuntimeError as exc:
                problem = str(exc)
            if problem is not None:
                raise _Refused(f"{name}: {problem}")
    held = {name: _objects_in(union, union_packs / name, env, renew) for name in (*active_packs, *aside_packs)}
    _write_refs(union, refs, env, base)
    paths = _reachable(union, env, renew)
    live = set(paths)

    # 5. What changes.  A pack holding only reachable objects is left alone.
    in_active: set[str] = set().union(*(held[n] for n in active_packs))
    replaced = [n for n in active_packs if held[n] - live]
    kept = [n for n in active_packs if n not in replaced]
    in_kept: set[str] = set().union(*(held[n] for n in kept))
    rescue = live - in_active
    young = [n for n in aside_packs if n not in due]
    everything: set[str] = set().union(*held.values())
    lost = {**record["lost"], **{ref: sha for ref, sha in record["tips"].items() if refs.get(ref) != sha}}
    lost = {ref: sha for ref, sha in lost.items() if sha in everything and sha not in live}

    if not replaced and not rescue and not due:
        _report_lost(lost, set(), say)
        _write_record(client, repo_id, aside_dir, record, refs, lost, aside_packs, seen, say)
        return {"status": "ok", "set_aside": 0, "rescued": 0, "dropped": 0}

    # 6. The new packs.
    out = tmp / "out"
    leaving: set[str] = set().union(*(held[n] for n in replaced))
    to_live = (leaving & live - in_kept) | rescue
    to_aside = leaving - live
    new_live = _pack_objects(union, to_live, paths, out / "live", "gc", run, cfg.max_pack_bytes, env, renew)
    new_aside = _pack_objects(union, to_aside, {}, out / ASIDE, "aside", run, cfg.max_pack_bytes, env, renew)

    # 7. The proof, from the packs as written and kept, before any delete.
    proof, proof_packs = _init_scratch(tmp / "proof", active_packs or aside_packs, env)
    for pack in (*(union_packs / n for n in kept), *new_live):
        for part in (pack, pack.with_suffix(".idx")):
            shutil.copyfile(part, proof_packs / part.name)
    _write_refs(proof, refs, env, base)
    if set(_reachable(proof, env, renew)) != live:
        raise _Refused("the packs that would remain do not hold what the branches and tags reach")
    remain: set[str] = set().union(
        in_kept, *(_objects_in(union, p, env, renew) for p in (*new_live, *new_aside)),
        *(held[n] for n in young))
    gone = everything - remain
    allowed: set[str] = set().union(*(held[n] for n in due)) - in_active - live
    if not gone <= allowed:
        raise _Refused(f"{len(gone - allowed)} object(s) would be lost that may not be dropped")

    if new_aside:
        client.mkdir_p(repo_id, aside_dir)
    for folder, made in ((aside_dir, new_aside), (pack_dir, new_live)):
        if made:
            _upload_new_packs(client, repo_id, folder, made, progress)
            _verify_upload(client, repo_id, folder, made, old_adj="old", new_desc="new packfiles", plural=True)
            _verify_content(client, repo_id, folder, made, tmp, old_adj="old", new_desc="new packfiles")

    set_aside_tips = _tip_commits(union, to_aside - set().union(*(held[n] for n in aside_packs)), env, renew)
    if read_refs() != refs:
        raise _Refused("the branches or tags changed while the run was working (a writer that did not "
                       "take the lock); nothing was deleted, run it again")

    # 8. Delete: the replaced packs, then the aside packs that are due.  From here on every failure is
    #    collected: "nothing was dropped" is no longer something this run may say.
    undeleted: list[tuple[str, str]] = []
    stopped = ""
    # The record forgets a pack before the pack goes: one that comes back (restored from the trash,
    # or a delete that happened though it was answered as failed) must be found as new.
    forgotten = not due or _write_record(
        client, repo_id, aside_dir, record, refs, lost,
        [*(n for n in aside_packs if n not in due), *(p.name for p in new_aside)], seen, say)
    if not forgotten:
        undeleted = [(aside_dir, n) for n in due]
        due = []
    for folder, name in (*((pack_dir, n) for n in replaced), *((aside_dir, n) for n in due)):
        try:
            if not stopped and not lock.verify_ownership():
                stopped = describe_ownership_failure(lock.ownership_state())
            if stopped or not client.delete_entry(repo_id, f"{folder}/{name}"):
                undeleted.append((folder, name))
                continue
        except Exception as exc:
            say(f"Warning: could not delete {name} ({exc})")
            undeleted.append((folder, name))
            continue
        _drop_quietly(client, repo_id, f"{folder}/{name[:-5]}.idx")      # harmless if it stays

    still: set[str] = set().union(*(held[name] for folder, name in undeleted if folder == aside_dir))
    dropped = gone - still
    if set_aside_tips:
        say("Set aside, newest commits first lost to a clone:\n  " + "\n  ".join(set_aside_tips[:_SHOWN])
            + (f"\n  ... and {len(set_aside_tips) - _SHOWN} more" if len(set_aside_tips) > _SHOWN else ""))
    _report_lost(lost, dropped, say)
    left_aside = [n for n in aside_packs if n not in due or (aside_dir, n) in undeleted]
    if forgotten:      # a pack that was not deleted after all comes back as found now
        seen.update(dict.fromkeys((n for _, n in undeleted if n in due), float(now or 0.0)))      # due: now is set
    _write_record(client, repo_id, aside_dir, {}, refs,
                  {r: s for r, s in lost.items() if s not in dropped}, [*left_aside, *(p.name for p in new_aside)],
                  seen, say)
    if undeleted:
        say("Warning: not deleted: " + ", ".join(name for _, name in undeleted)
            + (f" ({stopped})" if stopped else "") + ". Nothing is lost; a later run removes them"
            + (" (set-aside ones after the grace period)." if forgotten else "."))
    return {"status": "incomplete" if undeleted else "ok", "set_aside": len(to_aside),
            "rescued": len(rescue), "dropped": len(dropped)}


def _drop_quietly(client: SeafileClient, repo_id: str, path: str) -> None:
    try:
        client.delete_entry(repo_id, path)
    except Exception:
        pass


def _read_record(client: SeafileClient, repo_id: str, folder: str, listed: dict[str, Any],
                 say: Any) -> dict[str, Any]:
    empty: dict[str, Any] = {"tips": {}, "lost": {}, "aside": [], "seen": {}}
    if _RECORD not in listed:
        return empty
    try:
        data = json.loads(read_listed_text(client, repo_id, f"{folder}/{_RECORD}") or "")
        record = {key: {r: s for r, s in data[key].items() if is_valid_ref_name(r) and isinstance(s, str)
                        and s.isalnum()} for key in ("tips", "lost")}
        listed_aside = [n for n in data["aside"] if isinstance(n, str)]
        times = data.get("seen", {})      # not in a record of 0.10.14 or older
        seen = {n: (float(t) if type(t) in (int, float) and math.isfinite(t) and t > 0 else None)
                for n, t in times.items() if n in listed_aside}
        return {**record, "aside": listed_aside, "seen": seen}
    except Exception as exc:
        say(f"Warning: what the last prune saw could not be read ({exc}): lost branches may go unnamed, "
            "and nothing set aside is dropped until the grace period has passed again")
        return empty


def _write_record(client: SeafileClient, repo_id: str, folder: str, before: dict[str, Any],
                  tips: dict[str, str], lost: dict[str, str], aside: list[str], seen: dict[str, float],
                  say: Any) -> bool:
    record = {"tips": tips, "lost": lost, "aside": sorted(aside),
              "seen": {n: t for n, t in seen.items() if n in aside}}
    if record == before:
        return True
    try:
        client.mkdir_p(repo_id, folder)
        client.upload_file(repo_id, folder, _RECORD, json.dumps(record, sort_keys=True).encode("utf-8"),
                           replace=True)
        # Read back: a delete follows on the strength of this record.  An upload answered 2xx that did not
        # land left the old one, and a pack restored from the trash was then due at once, with no grace.
        landed = read_listed_text(client, repo_id, f"{folder}/{_RECORD}")
        if json.loads(landed or "null") != record:
            say("Warning: the record of what this run saw did not read back as written")
            return False
    except Exception as exc:
        say(f"Warning: could not record what this run saw ({exc})")
        return False
    return True


def _report_lost(lost: dict[str, str], dropped: set[str], say: Any) -> None:
    for heading, chosen in (
        ("Deleted or rewritten branches and tags whose commits this run DROPPED:",
         {r: s for r, s in lost.items() if s in dropped}),
        ("Deleted or rewritten branches and tags whose commits nothing else holds. They are dropped after the "
         "grace period; to keep one, push it again from a clone that has it:",
         {r: s for r, s in lost.items() if s not in dropped}),
    ):
        if chosen:
            say(heading + "\n  " + "\n  ".join(f"{ref} was {sha[:12]}" for ref, sha in sorted(chosen.items())))
