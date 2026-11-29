#!/usr/bin/env python3
"""Two machines claim ``seq`` at once; and "already there" while a put is in flight (BLOB_FOR_A_PERSON.md draft 11, section 5 rules 1, 6 and 7).

Stdlib only.  The two models of Opus's round 13 review (``atid_two_machines`` and ``already_there``), merged, with the rules made switchable
and the alternative of decision D7 added.  tools/view_model.py runs one machine, where a put's listing for ``seq`` and its pending-file write
are one step, so two puts never claim without seeing each other; that is what hid both faults.

**1. ``--at ID`` with overlapping claims.**  Three puts of overlapping paths (P1: x; P2: x and y; S: y), on different machines.  P1 and P2 are
long puts: ``L`` lists (``seq`` = the largest listed plus one; the pending files it sees are its ``front``), ``W`` writes its pending file (the
claim), ``V`` is the witness listing after the write (section 4 rule 2), ``E`` lands the layer.  S puts in one step.  Every order of the steps
and every order of the ids (hashes) is tried.  Check ``atid``: for every layer o, ``--at o`` read when o landed equals ``--at o`` read at the
end (section 5 rule 7: "the layer and its ``front`` are fixed forever").  Check ``saw``: a put whose claim listing showed another file is
newer than it (rule 1).
  draft8    ``--at o`` = the layers s with (s.seq, id) <= (o.seq, id) that are not in o.front   (no re-claim: draft 8; **violates ``atid``**)
  reclaim   draft 11: after ``W`` the witness listing shows the put every file at or above its own ``seq`` that it did not see; if there is
            one it re-hashes and claims again (the re-pend rule of rule 1, applied to the first claim); ``--at`` as in draft8
  reclaim-split   the same re-claim in its real steps (round 14, Opus and Gemini): the witness sees an overlap (``V``), the put lists again
            (``RL``), writes a new pending file (``RW``) and witnesses again; at most RECLAIM_BOUND times.  **Violates ``atid``** (one round is not
            enough); with a larger bound some interleaving uses every re-claim allowed (the rule would have to loop, and can livelock)
  parents   **decision D7 (b), taken 2026-11-29**: no ``front``; a layer records the landed layers it saw (its parents) and ``--at o`` is the
            closure of o's parents.  Immutable by construction, no re-claim, no loop; costs a graph walk the cached index does anyway

**2. "Already there" (rule 6).**  One path x, contents A and B; one machine; every sequence up to DEPTH of ``put A|B`` (short), ``long A|B``
(claims, writes its pending file) and ``land``.  The oracle is what the person put last.
  write     no rule 6: a put always writes a layer
  rule6     draft 8: a put whose content the view already shows writes nothing  (**wrong view**: a put in flight lands later)
  guarded   draft 11: only while no pending file is listed

    python tools/claims_model.py [DEPTH]
"""

from __future__ import annotations

import itertools
import sys

PUTS = ("P1", "P2")
PATHS = {"P1": ("x",), "P2": ("x", "y"), "S": ("y",)}
CLAIM_RULES = ("draft8", "reclaim", "reclaim-split", "parents")
RECLAIM_BOUND = 1                    # how many times a put may claim again before it lands anyway (the model must stop somewhere; see reclaim-split)
THERE_RULES = ("write", "rule6", "guarded")


def claims(rule):
    """Every order of the steps of three puts and every order of their ids.  Returns ({check: first failure}, pairs checked)."""
    bad = {}
    pairs = [0]

    def steps(st):
        # st: name -> (phase, seq, front, landed_clock, seen, parents, re-claims)   phase: 0 idle, 1 listed, 2 written, 3 verified, 4 landed,
        #                                                                         5 overlap seen (reclaim-split), 6 re-listed (reclaim-split)
        for p in PUTS:
            ph = st[p][0]
            if ph == 0:
                yield p, "L"
            elif ph == 1:
                yield p, "W"
            elif ph == 2:
                yield p, ("V" if rule in ("reclaim", "reclaim-split") else "E")
            elif ph == 3:
                yield p, "E"
            elif ph == 5:
                yield p, "RL"
            elif ph == 6:
                yield p, "RW"
        if st["S"][0] == 0:
            yield "S", "now"

    def files(st):        # listed files: pending (phase 2/3) and layers (phase 4), as (name, seq, kind)
        return [(n, v[1], "Q" if v[0] in (2, 3) else "L") for n, v in st.items() if v[0] >= 2]

    def listing(st):
        fs = files(st)
        return (max([f[1] for f in fs] + [0]) + 1, frozenset(f[0] for f in fs if f[2] == "Q"),
                frozenset((f[0], f[1]) for f in fs), frozenset(f[0] for f in fs if f[2] == "L"))

    def apply(st, who, op, clock):
        st = dict(st)
        ph, seq, front, landed, seen, par, rc = st[who]
        if op == "L":
            seq, front, seen, par = listing(st)
            st[who] = (1, seq, front, None, seen, par, rc)
        elif op == "W":
            st[who] = (2, seq, front, None, seen, par, rc)
        elif op == "RL":          # reclaim-split: the put lists again (what it sees now) and takes the next number, in memory only
            seq, front, seen, par = listing(st)
            st[who] = (6, seq, front, None, seen, par, rc + 1)
        elif op == "RW":          # ... then writes a new pending file under it (the old one is still listed at the old number meanwhile)
            st[who] = (2, seq, front, None, seen, par, rc)
        elif op == "V" and rule == "reclaim-split":
            others = [f for f in files(st) if f[0] != who]
            overlap = any(f[1] >= seq for f in others)
            st[who] = (5 if (overlap and rc < RECLAIM_BOUND) else 3, seq, front, None, seen, par, rc)
        elif op == "V":
            others = [f for f in files(st) if f[0] != who]
            if any(f[1] >= seq for f in others):
                seq = max(f[1] for f in others) + 1
                front = frozenset(f[0] for f in others if f[2] == "Q")
                seen = frozenset((f[0], f[1]) for f in others)          # a re-claim re-hashes: what others saw of the old claim is gone
                par = frozenset(f[0] for f in others if f[2] == "L")
            st[who] = (3, seq, front, None, seen, par, rc)
        elif op == "E":
            st[who] = (4, seq, front, clock, seen, par, rc)
        elif op == "now":
            seq, front, seen, par = listing(st)
            st[who] = (4, seq, front, clock, seen, par, rc)
        return st

    def at(st, o, rank, upto_clock=None):
        landed_ok = lambda n: st[n][0] == 4 and (upto_clock is None or st[n][3] <= upto_clock)
        if rule == "parents":
            inc, todo = set(), [o]
            while todo:
                n = todo.pop()
                if n in inc or not landed_ok(n):
                    continue
                inc.add(n)
                todo.extend(st[n][5])
        else:
            so = st[o]
            inc = {n for n in st if landed_ok(n) and (n == o or (n not in so[2] and (st[n][1], rank[n]) <= (so[1], rank[o])))}
        view = {}
        for p in ("x", "y"):
            cov = [n for n in inc if p in PATHS[n]]
            if cov:
                view[p] = max(cov, key=lambda n: (st[n][1], rank[n]))
        return view

    def check(st, trail):
        landed = [n for n, v in st.items() if v[0] == 4]
        for perm in itertools.permutations(range(3)):
            rank = dict(zip(("P1", "P2", "S"), perm))
            pairs[0] += 1
            for o in landed:
                then, now = at(st, o, rank, st[o][3]), at(st, o, rank)
                if then != now:
                    bad.setdefault("atid", (trail, rank, o, then, now))
            for a in landed:
                for b in landed:
                    if a != b and (b, st[b][1]) in st[a][4] and (st[a][1], rank[a]) <= (st[b][1], rank[b]):
                        bad.setdefault("saw", (trail, rank, a, b))

    def go(st, trail, clock):
        nxt = list(steps(st))
        check(st, trail)
        for who, op in nxt:
            go(apply(st, who, op, clock), trail + [f"{who}.{op}"], clock + 1)

    go({n: (0, 0, frozenset(), None, frozenset(), frozenset(), 0) for n in ("P1", "P2", "S")}, [], 0)
    return bad, pairs[0]


def already_there(rule, depth=5):
    """Wrong views of one path under ``rule``: the person's last put is not what the view shows once nothing is pending."""
    bad = []

    def view(layers):
        return max(layers)[1] if layers else None        # (seq, content): the newest seq wins (one machine: no ties)

    def go(layers, pend, hashed, trail, d):
        want = hashed[-1] if hashed else None
        if view(layers) != want and pend is None:
            bad.append((trail, view(layers), want))
            return
        if not d:
            return
        nseq = max([s for s, _ in layers] + ([pend[0]] if pend else []) + [0]) + 1
        for c in "AB":
            if view(layers) == c and (rule == "rule6" or (rule == "guarded" and pend is None)):
                go(layers, pend, hashed + [c], trail + [f"put {c} (already there)"], d - 1)
            else:
                go(layers + [(nseq, c)], pend, hashed + [c], trail + [f"put {c}"], d - 1)
            if pend is None:
                go(layers, (nseq, c), hashed + [c], trail + [f"long {c}"], d - 1)
        if pend is not None:
            go(layers + [pend], None, hashed, trail + ["land"], d - 1)

    go([], None, [], [], depth)
    return bad


def main(argv) -> int:
    depth = int(argv[1]) if len(argv) > 1 else 5
    expect = {"draft8": {"atid"}, "reclaim": set(), "reclaim-split": {"atid"}, "parents": set()}
    bad_run = 0
    for rule in CLAIM_RULES:
        bad, n = claims(rule)
        print(f"== claims, {rule}: {n} (state, id order) pairs, violations: {sorted(bad) or 'none'}")
        for k, v in sorted(bad.items()):
            print(f"   {k}: {v}")
        bad_run |= 0 if set(bad) == expect[rule] else 1
    for rule in THERE_RULES:
        wrong = already_there(rule, depth)
        print(f"== already there, {rule}, depth {depth}: {len(wrong)} wrong views" + (f"; shortest: {min(wrong, key=lambda b: len(b[0]))}" if wrong else ""))
        bad_run |= 0 if bool(wrong) == (rule == "rule6") else 1
    return bad_run


if __name__ == "__main__":
    sys.exit(main(sys.argv))
