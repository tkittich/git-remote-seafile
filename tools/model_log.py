"""Every interleaving of the format-2 log rules (DESIGN_0.12_REDESIGN.md, section 3).

    python model_log.py --actors push1,deleter,gc,cleaner      # the rules as designed: no losing state may exist
    python model_log.py --break NAME --actors ...              # one rule removed: a losing trace must be found

All five actors at once is more than 4,000,000 states.  Run 2026-12-11, no losing state: push1,deleter,gc (1,663
states); push1,deleter,cleaner (1,462); push1,gc,cleaner (68,360); push1,push2,cleaner (8,071);
push1,push2,deleter,gc (272,975); push1,deleter,gc,cleaner (3,871,515).  A losing trace is found for --break floor,
--break excluded and --break start.  --break announce finds nothing because no actor here revives a retired file,
so that run proves nothing about the rule.

The server holds files and an append-only log.  An entry is accepted only at the next number (the
write-once name).  The rule under test:

  R1  an entry names only files its parent names, or files its writer uploaded;
  R2  a writer's own upload may be named only while its start number is not below the parent's floor;
  R3  a file is deleted only after an accepted entry stopped naming it (or, for an upload nobody
      named, after an accepted entry raised the floor above its start number);
  R4  a push that left objects out of its pack because the remote had them is accepted only if those
      are still reachable from the parent's refs.

Actors: a pusher (new branch y = Y on top of X), a branch deleter (deletes x), a compactor (gc: new pack
of what is reachable, old packs retired, then dropped, then their files deleted), a cleaner of unnamed
uploads (raises the floor, then deletes), and a second pusher.  Any actor may read an old head (a stale
listing), delete requests arrive at any later time and any number of times, and any actor may stop for
ever at any step.
"""

# mypy: ignore-errors
# A model: a throwaway state search, not part of the package.
from __future__ import annotations

import sys
from collections import deque
from typing import NamedTuple

BREAK = sys.argv[sys.argv.index("--break") + 1] if "--break" in sys.argv else ""
WHO = sys.argv[sys.argv.index("--actors") + 1].split(",") if "--actors" in sys.argv else ["push1", "deleter", "gc", "cleaner", "push2"]

PARENT = {"X": None, "Y": "X", "Z": "X"}


def closure(commit: str) -> frozenset:
    out = set()
    while commit:
        out.add(commit)
        commit = PARENT[commit]
    return frozenset(out)


class Head(NamedTuple):
    refs: frozenset          # of (branch, commit)
    packs: frozenset         # of file names
    retired: frozenset       # of file names: not read, not yet to be deleted
    floor: int               # uploads started below this number may no longer be named


class State(NamedTuple):
    log: tuple               # of Head
    files: frozenset         # of (name, contents) present on the server
    deletes: frozenset       # names whose delete request may arrive, again and again
    actors: tuple            # each: (pc, locals...)


def reachable(head: Head) -> frozenset:
    out: set = set()
    for _b, c in head.refs:
        out |= closure(c)
    return frozenset(out)


def contents(state: State, name: str) -> "frozenset | None":
    for n, c in state.files:
        if n == name:
            return c
    return None


def broken(state: State) -> "str | None":
    head = state.log[-1]
    present = {n for n, _c in state.files}
    for name in head.packs:
        if name not in present:
            return f"the head names {name}, which is gone"
    have: set = set()
    for name in head.packs:
        have |= contents(state, name)
    missing = reachable(head) - have
    if missing:
        return f"a ref needs {sorted(missing)}, which no pack of the head holds"
    return None


def start_of(name: str) -> int:
    return int(name.split("@")[1])


def append(state: State, parent: int, head: Head) -> "State | None":
    if parent != len(state.log) - 1:
        return None          # the name is taken: the read-back shows another writer's entry
    return state._replace(log=state.log + (head,))


def may_name_own(head: Head, name: str) -> bool:
    return BREAK == "floor" or start_of(name) >= head.floor


def set_actor(state: State, i: int, value: tuple) -> State:
    return state._replace(actors=state.actors[:i] + (value,) + state.actors[i + 1:])


def pusher(state: State, i: int, who: str, branch: str, commit: str):
    me = state.actors[i]
    pc = me[0]
    last = len(state.log) - 1
    if pc == "start":
        for seen in range(len(state.log)):          # any head, old ones included
            head = state.log[seen]
            have = reachable(head)
            need = frozenset(closure(commit) - have)
            excluded = frozenset(closure(commit) & have)
            yield f"{who} reads head {seen}; will upload {sorted(need)}", set_actor(state, i, ("upload", seen, need, excluded))
    elif pc == "upload":
        _, seen, need, excluded = me
        name = f"{who}@{seen}"
        if name in {n for n, _ in state.files} or any(name in h.packs | h.retired for h in state.log):
            name = f"{who}2@{seen}"
        if any(name in h.packs | h.retired for h in state.log) or name in {n for n, _ in state.files}:
            return
        new = state._replace(files=state.files | {(name, need)})
        yield f"{who} uploads {name}", set_actor(new, i, ("commit", name, excluded, 0))
    elif pc == "commit":
        _, name, excluded, tries = me
        head = state.log[last]
        if dict(head.refs).get(branch) == commit:
            return
        ok_excluded = BREAK == "excluded" or excluded <= reachable(head)
        if ok_excluded and may_name_own(head, name):
            new = append(state, last, head._replace(refs=head.refs | {(branch, commit)}, packs=head.packs | {name}))
            yield f"{who} writes entry {last + 1}: {branch} -> {commit}", set_actor(new, i, ("done",))
        elif tries < 1:
            yield f"{who} may not use {name} on head {last}; starts again", set_actor(state, i, ("start",))


def deleter(state: State, i: int):
    if state.actors[i][0] != "start":
        return
    last = len(state.log) - 1
    head = state.log[last]
    if "x" in dict(head.refs):
        new = append(state, last, head._replace(refs=frozenset(r for r in head.refs if r[0] != "x")))
        yield f"deleter writes entry {last + 1}: branch x gone", set_actor(new, i, ("done",))


def compactor(state: State, i: int):
    me = state.actors[i]
    pc = me[0]
    last = len(state.log) - 1
    if pc == "start":
        for seen in range(len(state.log)):
            head = state.log[seen]
            if head.packs:
                yield f"gc reads head {seen}", set_actor(state, i, ("pack", seen))
    elif pc == "pack":
        seen = me[1]
        head = state.log[seen]
        present = {n for n, _ in state.files}
        if not head.packs <= present:
            return
        name = f"gc@{seen}"
        yield f"gc uploads {name} with {sorted(reachable(head))}", set_actor(
            state._replace(files=state.files | {(name, reachable(head))}), i, ("swap", name, seen))
    elif pc == "swap":
        _, name, seen = me
        head = state.log[last]
        old = state.log[seen]
        # The merged pack covers what was reachable then: it may replace only the packs it read, and only if
        # nothing reachable now is outside it and the packs added since.
        kept = head.packs - old.packs
        cover: set = set(contents(state, name) or ())
        for n in kept:
            cover |= contents(state, n) or set()
        if old.packs <= head.packs and reachable(head) <= cover and may_name_own(head, name):
            new = append(state, last, head._replace(packs=kept | {name}, retired=head.retired | old.packs))
            yield f"gc writes entry {last + 1}: {name} replaces {sorted(old.packs)}", set_actor(new, i, ("drop",))
    elif pc == "drop":
        head = state.log[last]
        if head.retired:
            gone = head.retired
            if BREAK == "announce":          # delete first, write the entry after
                yield f"gc asks to delete {sorted(gone)} before saying so", set_actor(
                    state._replace(deletes=state.deletes | gone), i, ("late", gone))
                return
            new = append(state, last, head._replace(retired=frozenset()))
            yield f"gc writes entry {last + 1}: forgets {sorted(gone)}", set_actor(new, i, ("delete", gone))
    elif pc == "delete":
        yield f"gc asks to delete {sorted(me[1])}", set_actor(state._replace(deletes=state.deletes | me[1]), i, ("done",))
    elif pc == "late":
        head = state.log[last]
        new = append(state, last, head._replace(retired=head.retired - me[1]))
        if new:
            yield f"gc writes entry {last + 1}", set_actor(new, i, ("done",))


def cleaner(state: State, i: int):
    me = state.actors[i]
    pc = me[0]
    last = len(state.log) - 1
    if pc == "start":
        head = state.log[last]
        new = append(state, last, head._replace(floor=last + 1))
        yield f"cleaner writes entry {last + 1}: floor {last + 1}", set_actor(new, i, ("sweep", last + 1))
    elif pc == "sweep":
        at = me[1]
        head = state.log[at]          # what *that* entry names, not a later one
        named = head.packs | head.retired
        junk = frozenset(n for n, _ in state.files if n not in named and start_of(n) < (head.floor if BREAK != "start" else 99))
        if junk:
            yield f"cleaner asks to delete unnamed {sorted(junk)}", set_actor(state._replace(deletes=state.deletes | junk), i, ("done",))


def steps(state: State):
    if "push1" in WHO:
        yield from pusher(state, 0, "push1", "y", "Y")
    if "deleter" in WHO:
        yield from deleter(state, 1)
    if "gc" in WHO:
        yield from compactor(state, 2)
    if "cleaner" in WHO:
        yield from cleaner(state, 3)
    if "push2" in WHO:
        yield from pusher(state, 4, "push2", "z", "Z")
    for name in state.deletes:
        if any(n == name for n, _ in state.files):
            yield f"server deletes {name}", state._replace(files=frozenset(f for f in state.files if f[0] != name))


def main() -> int:
    first = Head(refs=frozenset({("x", "X")}), packs=frozenset({"old@0"}), retired=frozenset(), floor=0)
    start = State((first,), frozenset({("old@0", closure("X"))}), frozenset(), (("start",),) * 5)
    seen = {start: None}
    queue = deque([start])
    while queue:
        state = queue.popleft()
        why = broken(state)
        if why:
            trace = []
            at = state
            while seen[at] is not None:
                at, what = seen[at]
                trace.append(what)
            print(f"LOSS after {len(trace)} steps: {why}")
            for what in reversed(trace):
                print("  " + what)
            return 1
        for what, nxt in steps(state):
            if nxt not in seen:
                seen[nxt] = (state, what)
                queue.append(nxt)
        if len(seen) > 4_000_000:
            print("stopped: more than 4,000,000 states")
            return 2
    print(f"no losing state among {len(seen):,} reachable states")
    return 0


raise SystemExit(main())
