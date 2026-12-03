"""What may be proved folder by folder when housekeeping deletes (specs HOUSEKEEPING_PROOF.md section 2): every interleaving of one ``put`` with one housekeeper, read through replicas.

Two objects, X and Y, are due.  The housekeeper renames X then Y to tombstones, writes its settle witness (in the rules that have one), reads the record folders ``pending/`` and ``layers/``
through listings that may be **any state of the server not older than what the rule demands**, and deletes the tombstone of every object no record it read names.  Meanwhile a ``put``
of Y's bytes: writes its pending file, looks whether Y is there (uploads it if not), writes its layer, removes its pending file.  **Loss:** at the end the layer names Y and Y is nowhere
under its name or its tombstone.

Rules (``RULES``): what the record reads must be newer than, and whether ``pending/`` and ``layers/`` come from the same state."""
from __future__ import annotations

from dataclasses import dataclass, replace
from itertools import product

HK = ("rename X", "rename Y", "witness", "read", "delete")
PUT = ("pending", "look", "layer", "unpend")


@dataclass(frozen=True)
class State:
    own: "frozenset[str]" = frozenset("XY")          # objects listed under their own name
    tomb: "frozenset[str]" = frozenset()
    pending: bool = False
    layer: bool = False
    saw: bool = False                                # the put found Y there and did not upload it


def put_step(s: State, step: str) -> State:
    if step == "pending":
        return replace(s, pending=True)
    if step == "look":                               # sees Y under its name, or uploads it again
        return replace(s, saw=True) if "Y" in s.own else replace(s, own=s.own | {"Y"})
    if step == "layer":
        return replace(s, layer=True)
    return replace(s, pending=False)


@dataclass(frozen=True)
class Rule:
    newer_than: str          # the record reads are of a state not older than the one right after this step of the housekeeper
    one_state: bool          # ``pending/`` and ``layers/`` come from the same state


RULES = {
    "one root after the settle witness": Rule("witness", True),
    "record folders from separate roots after the witness": Rule("witness", False),
    "one root that shows a tombstone, no witness": Rule("rename X", True),
}


def losses(rule: Rule) -> "list[str]":
    """Every interleaving and every allowed replica answer that ends with a layer naming nothing, as short descriptions."""
    found: "list[str]" = []
    total = len(HK) + len(PUT)
    for slots in product((0, 1), repeat=total):              # 1: the next step is the put's
        if sum(slots) != len(PUT):
            continue
        history = [State()]
        order: "list[str]" = []
        hk, put = iter(HK), iter(PUT)
        floor = 0
        read_at = 0
        for who in slots:
            s = history[-1]
            step = next(put) if who else next(hk)
            order.append(step)
            if who:
                s = put_step(s, step)
            elif step.startswith("rename"):
                o = step[-1]
                s = replace(s, own=s.own - {o}, tomb=s.tomb | {o}) if o in s.own else s
            history.append(s)
            if not who and step == rule.newer_than:
                floor = len(history) - 1
            if not who and step == "read":
                read_at = len(history) - 1
            if not who and step == "delete":
                allowed = range(floor, read_at + 1)
                pairs = ((i, i) for i in allowed) if rule.one_state else product(allowed, allowed)
                for i, j in pairs:
                    named = history[i].pending or history[j].layer          # either record names Y
                    if not named:
                        found.append(_ending(history[-1], put, order, i, j))
    return [x for x in found if x]


def _ending(at_delete: State, rest, order: "list[str]", i: int, j: int) -> str:
    """Delete the unnamed tombstones (Y's among them), let the put finish, and say whether it lost."""
    s = replace(at_delete, tomb=at_delete.tomb - {"Y"})
    # the steps the put has not taken yet
    done = [x for x in order if x in PUT]
    for step in PUT[len(done):]:
        s = put_step(s, step)
    lost = s.layer and "Y" not in s.own and "Y" not in s.tomb
    return f"{' > '.join(order)}; pending read at {i}, layers at {j}" if lost else ""


if __name__ == "__main__":
    for name, rule in RULES.items():
        bad = losses(rule)
        print(f"{name}: {'SAFE' if not bad else f'LOSES ({len(bad)} cases), e.g. {bad[0]}'}")
