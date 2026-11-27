#!/usr/bin/env python3
"""An exhaustive model of the blob store's delete protocol (PROTOCOL.md sections 3 to 5), before ``gc --apply`` is written.

Tests check one ordering at a time.  This checks **every** interleaving of three actors over one object ``X`` that is
present and unreferenced at the start, with a crash allowed at every step of every actor, and says whether a ``put``
that returned success can end with the object gone:

* the **pinner** (``put --pin``): write the pin, list the object, upload it when the listing says it is absent;
* **gc run 1**: write a witness, list, tombstone ``X`` (rename in place), write a second witness, list the pins again,
  rename back what is pinned, leave the rest quarantined;
* **gc run 2**, started after run 1 ended or died (a day later): witness, list, rescue what is pinned, delete the
  tombstone nobody names.
* optionally a second run 1 at the same time (``Env.two_runs``; each run's tombstone has its own suffix, I4), and
  ``Env.double_rename`` (F4: two renames of one source can both succeed, so two tombstone copies exist).

The server is the measured one, not an ideal one: **a listing may be a stale prefix of the server's history** (F16: a
caching proxy or a lagging replica).  The freshness witness (I9) is what bounds the staleness: a listing that shows the
run's own witness is no older than the witness write.  A rename or delete acts on the *real* state at that moment
(F5, F6); its answer is not what a run decides from (F3, F4).

Each rule of the protocol can be switched off (``RULES``): with all of them on the model must find no violation, and
with any one off it must find one.  That is the point of the second half: a model that cannot find the bug the rule
prevents proves nothing about the rule.

Run ``python tools/protocol_model.py`` for the report; ``tests/test_protocol_model.py`` asserts it.  Standard library only.
"""

from __future__ import annotations

import sys
from collections import deque
from dataclasses import dataclass, replace
from typing import Any, Iterator

#: The server state: (object present, tombstone of run 1 present, pin present).  Witness files carry no state here:
#: a witness is a *position in the history* that a listing must not precede.
Snap = tuple[int, int, int]

#: The protocol's choices, each of which the model can switch off.  ``put_fresh``: ``put --pin`` makes the listing it decides from
#: fresh (a nonce on the request, or the directory-id chain): F1 gives read-your-writes **within one folder only**, so a write to
#: ``pins/`` does not freshen ``blobs/<xx>/`` by itself (round 9: Opus P2, Qwen P3, Gemini P2).  ``done_file``: a run writes a
#: write-once ``gc/runs/<run>.done`` when it ends; a later run deletes only tombstones of a run that ended, so it may not start
#: its delete while an earlier run is still going, and never deletes the tombstones of a run that died (round 9: P1).
RULES = ("witness", "pin_first", "put_fresh", "quarantine", "reread", "done_file")


@dataclass(frozen=True)
class Env:
    """What the server and the network may do (the facts, not the protocol's choices).

    ``lag``: how old a stale listing may be.  ``"grace"``: older than the grace never happens (a replica or cache that
    lags by seconds); ``"unbounded"``: a cache with a time-to-live above the grace, or a restored snapshot (F16).
    ``witness_covers_pins``: a fresh witness in the root listing also proves the ``pins/`` view fresh (the id is taken from
    that response and the folder is read by id); ``False`` is the pessimistic case where it proves only the root.
    """

    lag: str = "grace"
    witness_covers_pins: bool = True
    two_runs: bool = False          # a second run 1 starts at any time, with its own tombstone suffix (two ``gc`` at once, I4)
    double_rename: bool = False     # F4: two renames of one source can both succeed, so a second tombstone copy appears
    silent_noop: bool = False       # F9: a batch move can answer success and move nothing, so a run believes it tombstoned


DEFAULT_ENV = Env()


def _pin_floor(world: "World", who: str, a: "Actor", rules: frozenset, env: Env) -> int:
    """The oldest history position a ``pins/`` view may show to this actor."""
    if "witness" in rules and env.witness_covers_pins:
        return a.mark
    if who == "gc2" and env.lag == "grace":
        return max(world.quiet, 0)
    return 0


@dataclass(frozen=True)
class Actor:
    pc: str = "start"
    seen_obj: int = 0
    seen_pin: int = 0
    seen_tomb: int = 0
    mark: int = 0                 # the history position of the actor's last witness (or own write)
    done: int = 0                 # the pinner's put returned success


@dataclass(frozen=True)
class World:
    hist: tuple[Snap, ...]
    pinner: Actor
    gc1: Actor
    gc2: Actor
    gcb: Actor = Actor(pc="end")   # the second run 1, when the environment has one
    quiet: int = -1                # the history position when run 1 ended or died: older than the grace by the time run 2 starts

    @property
    def now(self) -> Snap:
        return self.hist[-1]


def _push(world: World, snap: Snap) -> tuple[Snap, ...]:
    return world.hist + (snap,)


def _views(world: World, lowest: int, stale_ok: bool) -> Iterator[int]:
    """The history positions a listing may show: any from *lowest* to the newest (or only the newest)."""
    last = len(world.hist) - 1
    if not stale_ok:
        yield last
        return
    yield from range(lowest, last + 1)


def _pairs(world: World, obj_lowest: int, pin_lowest: int) -> Iterator[tuple[int, int]]:
    """A listing of the object's folder and a listing of ``pins/`` are two requests, each served from its own cache:
    each may show any history position from its own lowest bound to the newest."""
    last = len(world.hist) - 1
    for j_obj in range(obj_lowest, last + 1):
        for j_pin in range(pin_lowest, last + 1):
            yield j_obj, j_pin


def _crashed(actor: Actor) -> Actor:
    return replace(actor, pc="dead")


def _finished(actor: Actor) -> bool:
    return actor.pc in ("end", "dead")


def successors(world: World, rules: frozenset[str], env: Env = DEFAULT_ENV) -> Iterator[World]:
    """Every state one atomic step (or one crash) away."""
    for who in ("pinner", "gc1", "gcb", "gc2"):
        actor: Actor = getattr(world, who)
        if actor.pc in ("end", "dead"):
            continue
        if who == "gc2" and "done_file" in rules and not (_finished(world.gc1) and _finished(world.gcb)):
            continue                                  # run 2 starts after run 1 ended or died: a day later
        crash: dict[str, Any] = {who: _crashed(actor)}
        for nxt in [replace(world, **crash), *_step(world, who, actor, rules, env)]:
            if who in ("gc1", "gcb") and _finished(nxt.gc1) and _finished(nxt.gcb) and nxt.quiet < 0:
                nxt = replace(nxt, quiet=len(nxt.hist) - 1)
            yield nxt


def _step(world: World, who: str, a: Actor, rules: frozenset[str], env: Env) -> Iterator[World]:
    obj, tomb, pin = world.now
    n = len(world.hist) - 1

    def move(actor: Actor, snap: "Snap | None" = None) -> World:
        hist = world.hist if snap is None else _push(world, snap)
        who_actor: dict[str, Any] = {who: actor}
        return replace(world, hist=hist, **who_actor)

    if who == "pinner":
        pin_first = "pin_first" in rules
        order = ("write_pin", "list", "upload") if pin_first else ("list", "write_pin", "upload")
        if a.pc == "start":
            a = replace(a, pc=order[0])
        own = "put_fresh" in rules
        if a.pc == "write_pin":
            nxt = "list" if pin_first else "upload_or_done"
            yield move(replace(a, pc=nxt, mark=n + 1), (obj, tomb, 1))
        elif a.pc == "list":
            # F1: the pinner's own earlier write is visible; anything older than the pin write may be lagging
            lowest = a.mark if (own and pin_first) else 0
            if env.lag == "grace" and world.gc2.pc != "start" and world.quiet >= 0:
                # "a listing is never older than the grace": run 2 starts a day after run 1 ended, so a listing taken while
                # run 2 is running shows everything run 1 did (round 9: without this bound the model let a pinner see a
                # state older than the whole of run 1, which the environment says never happens)
                lowest = max(lowest, world.quiet)
            for j in _views(world, lowest, stale_ok=True):
                present = world.hist[j][0]
                if pin_first:
                    yield move(replace(a, pc="end", done=1) if present else replace(a, pc="upload"))
                else:
                    yield move(replace(a, pc="write_pin", seen_obj=present))
        elif a.pc == "upload_or_done":
            if a.seen_obj:
                yield move(replace(a, pc="end", done=1))
            else:
                yield move(replace(a, pc="upload"))
        elif a.pc == "upload":
            # a create under the hash name (replace=0): the object exists afterwards; a second copy changes nothing here
            yield move(replace(a, pc="end", done=1), (1, tomb, pin))
        return

    if who in ("gc1", "gcb"):
        bit = 1 if who == "gc1" else 2                                          # each run's tombstone has its own suffix (I4)
        quarantine, reread = "quarantine" in rules, "reread" in rules
        if a.pc == "start":
            yield move(replace(a, pc="list1", mark=n + 1), world.now)          # the witness write
        elif a.pc == "list1":
            # the witness is in the root listing, which carries the ``pins/`` id: the pin view is fresh when the rule is on;
            # the object's own folder is a separate request and may lag either way
            for j_obj, j_pin in _pairs(world, 0, _pin_floor(world, who, a, rules, env)):
                seen_obj, seen_pin = world.hist[j_obj][0], world.hist[j_pin][2]
                if seen_obj and not seen_pin:
                    yield move(replace(a, pc="tombstone"))
                else:
                    yield move(replace(a, pc="end"))
        elif a.pc == "tombstone":
            nxt_pc = "witness2" if reread else "decide_delete"
            if env.silent_noop:
                yield move(replace(a, pc=nxt_pc))                              # F9: "success", nothing moved
            if obj:                                                             # the rename acts on the real state
                yield move(replace(a, pc=nxt_pc), (0, tomb | bit, pin))
            elif env.double_rename and tomb and not tomb & bit:
                yield move(replace(a, pc=nxt_pc), (0, tomb | bit, pin))        # F4: both renames won, a second copy exists
            else:
                yield move(replace(a, pc="end"))
        elif a.pc == "witness2":
            yield move(replace(a, pc="list2", mark=n + 1), world.now)
        elif a.pc == "list2":
            for j in _views(world, _pin_floor(world, who, a, rules, env), stale_ok=True):
                seen_pin = world.hist[j][2]
                yield move(replace(a, pc="rename_back" if seen_pin else "decide_delete"))
        elif a.pc == "rename_back":
            yield move(replace(a, pc="end"), (1, tomb & ~bit, pin) if (not obj and tomb & bit) else world.now)
        elif a.pc == "decide_delete":
            if quarantine:
                yield move(replace(a, pc="end"))
            else:
                yield move(replace(a, pc="end"), (obj, tomb & ~bit, pin))       # no quarantine: delete its own at once
        return

    # gc2: a day later; its listing may lag behind recent writes but never behind its own witness
    if a.pc == "start":
        yield move(replace(a, pc="list", mark=n + 1), world.now)
    elif a.pc == "list":
        # without a witness the only bound is the grace: whatever ended before run 1 did is old enough to be shown
        for j_obj, j_pin in _pairs(world, 0, _pin_floor(world, who, a, rules, env)):
            seen_tomb, seen_pin = world.hist[j_obj][1], world.hist[j_pin][2]
            if not seen_tomb:
                yield move(replace(a, pc="end"))
            else:
                yield move(replace(a, pc="rescue" if seen_pin else "delete", seen_pin=seen_pin, seen_tomb=seen_tomb))
    elif a.pc == "rescue":
        # a tombstone whose object is absent and which a pin names is renamed back: one of them (any run's), the rest stay
        yield move(replace(a, pc="end"), (1, tomb & (tomb - 1), pin) if (not obj and tomb) else world.now)
    elif a.pc == "delete":
        # a delete by exact name of the tombstones its listing showed: acts on the real state (a missing name answers 200).
        # With the done file only a run that *ended* has one: a dead run's tombstones are adopted, never deleted by a later run.
        allowed = 3
        if "done_file" in rules:
            allowed = (1 if world.gc1.pc == "end" else 0) | (2 if world.gcb.pc == "end" else 0)
        yield move(replace(a, pc="end"), (obj, tomb & ~(a.seen_tomb & allowed), pin))


def violation(world: World) -> "str | None":
    """A ``put`` that returned success while the object is nowhere when everything has stopped.

    A tombstone that a pin names is not nowhere: the next ``gc`` (or ``gc --recover``) renames back a tombstone whose object is
    absent and pinned (an unpinned one is not recovered: a pin removed by ``unpin`` makes the tombstone a loss) (PROTOCOL.md section 5, "gc killed after step 1").  That state is an *unavailability* (``get`` says "left by an
    interrupted gc"), counted by ``unavailable`` below, not a loss.
    """
    obj, tomb, pin = world.now
    if world.pinner.done and not obj and not (tomb and pin):
        return "a put returned success and the object is gone"
    return None


def unavailable(world: World) -> bool:
    """The object exists only as a tombstone and a pin names it: recoverable, but a ``get`` fails until a ``gc`` runs."""
    obj, tomb, pin = world.now
    return bool(world.pinner.done and not obj and tomb and pin)


def explore(rules: "frozenset[str] | set[str]", env: Env = DEFAULT_ENV, limit: int = 3_000_000) -> "tuple[int, list[str] | None]":
    """Breadth-first over every state; ``(states seen, trace of the shortest violation or None)``."""
    states, found, _ = explore_all(rules, env, limit)
    return states, found


def explore_all(rules: "frozenset[str] | set[str]", env: Env = DEFAULT_ENV, limit: int = 3_000_000) -> "tuple[int, list[str] | None, int]":
    """As ``explore``, and the number of finished states in which a successful ``put`` is only a tombstone away."""
    rules = frozenset(rules)
    gaps = 0
    start = World(hist=((1, 0, 0),), pinner=Actor(), gc1=Actor(), gc2=Actor(), gcb=Actor(pc="start" if env.two_runs else "end"))
    seen: dict[World, "World | None"] = {start: None}
    queue = deque([start])
    while queue:
        world = queue.popleft()
        if all(_finished(getattr(world, w)) for w in ("pinner", "gc1", "gcb", "gc2")):
            problem = violation(world)
            if problem:
                return len(seen), _trace(seen, world, problem), gaps
            gaps += unavailable(world)
            continue
        for nxt in successors(world, rules, env):
            if nxt not in seen:
                seen[nxt] = world
                queue.append(nxt)
                if len(seen) > limit:
                    raise RuntimeError(f"more than {limit} states: the model grew, raise the limit on purpose")
    return len(seen), None, gaps


def _trace(seen: "dict[World, World | None]", end: World, problem: str) -> list[str]:
    path = []
    node: "World | None" = end
    while node is not None:
        path.append(node)
        node = seen[node]
    path.reverse()
    lines = [problem]
    for before, after in zip(path, path[1:], strict=False):
        changed = [w for w in ("pinner", "gc1", "gcb", "gc2") if getattr(before, w) != getattr(after, w)]
        lines.append(f"  {','.join(changed) or '?'}: {', '.join(getattr(after, w).pc for w in changed)}"
                     f"   server (object, tombstone, pin) = {after.now}")
    return lines


ENVIRONMENTS = {
    "lag under the grace, witness proves pins": Env("grace", True),
    "lag under the grace, witness proves only the root": Env("grace", False),
    "lag unbounded, witness proves pins": Env("unbounded", True),
    "lag unbounded, witness proves only the root": Env("unbounded", False),
    "two gc runs at once, lag under the grace, witness proves pins": Env("grace", True, two_runs=True),
    "two gc runs at once, F4 double rename, lag under the grace, witness proves pins": Env("grace", True, True, True),
    "two gc runs at once, F4 double rename, lag under the grace, witness proves only the root": Env("grace", False, True, True),
    "two gc runs at once, F4 and F9 (a batch move that moves nothing), witness proves only the root": Env("grace", False, True, True, True),
}


def safe_sets(env: Env) -> "list[frozenset[str]]":
    """Every subset of the rules under which no violation exists."""
    from itertools import combinations

    out = []
    for size in range(len(RULES) + 1):
        for chosen in combinations(RULES, size):
            if explore(frozenset(chosen), env)[1] is None:
                out.append(frozenset(chosen))
    return out


def minimal(sets: "list[frozenset[str]]") -> "list[frozenset[str]]":
    return [s for s in sets if not any(other < s for other in sets)]


def main(only: "list[str] | None" = None, quick: bool = False) -> int:
    """The whole report takes minutes (every subset of the rules in every environment); *only* names a few environments, and
    *quick* skips the search over every subset of the rules (the slow part) and keeps all-rules-on and the single ablations."""
    everything = frozenset(RULES)
    status = 0
    for name, env in ENVIRONMENTS.items():
        if only is not None and name not in only:
            continue
        states, found, gaps = explore_all(everything, env)
        print(f"{name}: all rules on: {states} states, " + ("NO violation" if found is None else "VIOLATION")
              + f"; {gaps} finished states leave a pinned object only as a tombstone")
        if found:
            status = 1
            print("\n".join("    " + line for line in found))
            continue
        for rule in RULES:
            _, found = explore(everything - {rule}, env)
            print(f"    without {rule!r}: " + ("violation" if found else "still safe (redundant here)"))
        if not quick:
            print("    smallest safe sets: " + "; ".join(sorted("{" + ", ".join(sorted(m)) + "}" for m in minimal(safe_sets(env)))))
    return status


if __name__ == "__main__":
    sys.exit(main(quick="--quick" in sys.argv[1:]))
