"""What may be proved folder by folder when housekeeping deletes (specs HOUSEKEEPING_PROOF.md section 2): every interleaving of one ``put`` with one housekeeper, read through replicas.

Two objects, X and Y, are due.  The housekeeper renames X then Y to tombstones, writes its settle witness (in the rules that have one), reads the record folders ``pending/`` and ``layers/``
through listings that may be **any state of the server not older than what the rule demands**, and deletes the tombstone of every object no record it read names.  Meanwhile a ``put``
of Y's bytes: writes its pending file, looks whether Y is there (uploads it if not), writes its layer, removes its pending file.  **Loss:** at the end the layer names Y and Y is nowhere
under its name or its tombstone.

The second half (round 35) adds what the first assumed away.  A rename may **land after it was sent** (its answer lost to a timeout), and the housekeeper deletes what its settle **saw**
(``LATE_RULES``).  A record's **listing and body are two reads**: a pending file listed and then gone (``VANISHED``).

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


# ---- a rename that lands after its send, and the settle that observes it (round 35, L1) -------------------------------------------------------------------
LATE_HK = ("send", "witness", "settle", "read", "delete")            # "land", the commit of the rename of Y, comes at any moment after "send"
LATE_RULES = ("a root that shows the witness written after the send", "a root that shows a witness written after the settle")


def _interleave(a: "tuple[str, ...]", b: "tuple[str, ...]"):
    if not a or not b:
        yield a + b
        return
    for rest in _interleave(a[1:], b):
        yield (a[0],) + rest
    for rest in _interleave(a, b[1:]):
        yield (b[0],) + rest


def late_losses(rule: str) -> "list[str]":
    after_settle = rule == LATE_RULES[1]
    hk = LATE_HK[:3] + (("witness2",) if after_settle else ()) + LATE_HK[3:]
    found: "list[str]" = []
    for base in _interleave(hk, PUT):
        for at in range(base.index("send") + 1, len(base) + 1):
            order = base[:at] + ("land",) + base[at:]
            history, index = [State(own=frozenset("Y"))], {}
            for step in order:
                s = history[-1]
                if step == "land" and "Y" in s.own:
                    s = replace(s, own=s.own - {"Y"}, tomb=s.tomb | {"Y"})
                elif step in PUT:
                    s = put_step(s, step)
                history.append(s)
                index[step] = len(history) - 1
            floor = index["witness2" if after_settle else "witness"]
            seen = any("Y" in history[i].tomb for i in range(index["witness"], index["settle"] + 1))
            if not seen:
                continue                                              # the settle never saw the tombstone: it is not deleted
            for r in range(floor, index["read"] + 1):
                if history[r].pending or history[r].layer:
                    continue
                done = [x for x in order[:order.index("delete")] if x in PUT]
                if _ending(history[index["delete"]], None, done + [x for x in order if x == "delete"], r, r):
                    found.append(f"{' > '.join(order)}; records read at {r}")
    return found


# ---- a pending file listed and gone before its body is read (round 35, L2) --------------------------------------------------------------------------------
VANISHED = ("a listed pending file that is gone is skipped", "a listed pending file that is gone stops the read")


def vanished_losses(rule: str) -> "list[str]":
    """The listings (``pending/`` and ``layers/``) are of state *i*, not older than the housekeeper's witness; the pending file's body is read from the live server."""
    states = [State(own=frozenset(), tomb=frozenset("Y"))]            # Y is quarantined after the put saw it
    states[0] = replace(states[0], pending=True, saw=True)
    states.append(replace(states[0], layer=True))
    states.append(replace(states[1], pending=False))
    found: "list[str]" = []
    for listed in range(len(states)):
        for live in range(listed, len(states)):
            s = states[listed]
            if s.pending and not states[live].pending:
                if rule == VANISHED[1]:
                    continue                                          # another root is taken
                named = s.layer
            else:
                named = s.pending or s.layer
            if not named:
                found.append(f"listed at {listed}, bodies at {live}")
    return found


# ---- a quarantine name that is used again, and a second housekeeper (round 36, L1) ------------------------------------------------------------------------
# A's first rename of Y is slow; A sends it again.  A deletes the name its settle saw.  Meanwhile B may free whatever is quarantined, and a put may then bring Y back and name it.
REUSE = ("both sends use one name", "a name for every send", "a name for every send, and a request repeated on the way")
A = ("settle", "read", "delete")
OTHERS = ("B frees", "upload", "layer")


def reuse_losses(rule: str) -> "list[str]":
    first, second = ("N", "N") if rule == REUSE[0] else ("N1", "N2")
    requests = [("resent lands", second), ("slow lands", first)] + ([("repeat lands", second)] if rule == REUSE[2] else [])
    found: "list[str]" = []
    for base in _interleave(A, OTHERS):
        for slots in product(range(len(base) + 1), repeat=len(requests)):
            order: "list[tuple[str, str]]" = []
            for i in range(len(base) + 1):
                order += [r for r, at in zip(requests, slots) if at == i]
                order += [(base[i], "")] if i < len(base) else []
            own, tombs, layer = True, frozenset(), False
            seen: "frozenset[str]" = frozenset()
            named_at_read = False
            for step, name in order:
                if step.endswith("lands") and own:
                    own, tombs = False, tombs | {name}
                elif step == "B frees":
                    tombs = frozenset()
                elif step == "upload":
                    own = True
                elif step == "layer" and own:               # the put names Y only while it sees it under its own name
                    layer = True
                elif step == "settle":
                    seen = tombs
                elif step == "read":
                    named_at_read = layer
                elif step == "delete" and not named_at_read:
                    tombs = tombs - seen
            if layer and not own and not tombs and seen:
                found.append(" > ".join(f"{s} {n}".strip() for s, n in order))
    return found


if __name__ == "__main__":
    for name, rule in RULES.items():
        bad = losses(rule)
        print(f"{name}: {'SAFE' if not bad else f'LOSES ({len(bad)} cases), e.g. {bad[0]}'}")
    for rules, check in ((LATE_RULES, late_losses), (VANISHED, vanished_losses), (REUSE, reuse_losses)):
        for name in rules:
            bad = check(name)
            print(f"{name}: {'SAFE' if not bad else f'LOSES ({len(bad)} cases), e.g. {bad[0]}'}")
