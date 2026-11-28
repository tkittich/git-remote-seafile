#!/usr/bin/env python3
"""An exhaustive small model of the pending file and ``undo`` (BLOB_FOR_A_PERSON.md draft 8, section 4 rules 1 to 6, and section 7).

Stdlib only.  Grown from the round 11 and 12 review models (Opus); the draft's rules are the base and each *flag* takes one rule away
(an ablation) or adds a hazard, so that a rule with no ablation that loses is not a rule nothing checks (the pattern of
tools/protocol_model.py and tools/view_model.py).

One object ``h``, named by an old layer L0.  One put P relies on ``h`` (deduplication).  A delete record R hides L0: scenario "old"
(R written long ago, past its ``free-after`` from the start) or "new" (the person may write R at any moment; an undo may remove it).
Housekeepers run 0.11's shape: read (keep set, candidates, the tombstones seen) [, re-read ``pending/`` and the delete records (rule 6)],
act: rescue an old tombstone it keeps, delete an old tombstone it does not keep (old = a grace G before its read), tombstone a present
candidate it does not keep, remove expired pending files.  P writes its pending file (it may come back unreadable), reads it back and
checks presence (uploads if absent); it may renew (a new pending file, read back, the old one removed by name); it writes its layer only
before the newest pending file it read back expires (rule 4), else it writes a new pending file and rechecks; it deletes its pending
file.  An unreadable pending file stops a housekeeper (fail closed).  Everything interleaves; anything may stall or die.  Times are
listed (server) seconds.

LOSS = something the view shows (P's layer, or L0 when no R hides it) names ``h``, and no copy of ``h`` is left (present or tombstoned).

Flags (a configuration is a frozenset of them; ``FINAL`` is the draft):
  two-hk       two housekeepers instead of one (then undo is plain: with undo-pend as well the search stops at the state cap)
  undo-pend    undo is a put: a pending file naming ``h`` (read back), ``h`` present or its tombstone renamed back, else refuse; R removed
               before that pending file expires (the draft; the other undo flags below are the hazards it replaces)
  -- ablations (a rule taken away; each must lose) --
  draft7       a renewal listed after the previous pending file expired is still trusted (no lapse rule)
  putclock     P judges its deadline by its own clock, SK behind the server (a deadline must be a server instant)
  undo-stall   undo checks its window and then stalls before it removes R
  undo-skew    undo plain (no pending file) judged by a clock SK behind the server
  renew-noRB   a renewal is trusted without its read-back
  no-reread    rule 6's re-read of ``pending/`` and the delete records left out  (**known gap: the model does not show it is needed;
               it stays SAFE: see tests/test_pending_model.py**)

    python tools/pending_model.py [TMAX [FLAG,FLAG ...]]      # TMAX 5 keeps two housekeepers under the 4M-state cap
"""

from __future__ import annotations

import sys
from collections import deque

E, G, WAIT, SK = 2, 2, 2, 3          # expiry, grace, free-after wait, clock skew (listed seconds)
TMAX = 5
F = ("now", "present", "tombs", "rec", "pend", "ph", "mt", "layer", "h1", "h2", "u", "ud")
FINAL = {                             # the draft, in the two halves the 4M-state cap allows (together they stop at the cap at TMAX 5: UNFINISHED, not SAFE)
    "draft 8, one housekeeper, undo as a put": frozenset({"undo-pend"}),
    "draft 8, two housekeepers, plain undo": frozenset({"two-hk"}),
}
ABLATIONS = {                         # name -> the configuration without the rule
    "no_lapse_rule_for_renewals": frozenset({"draft7", "undo-pend"}),
    "deadline_by_the_clients_own_clock": frozenset({"putclock", "undo-pend"}),
    "undo_that_checks_then_stalls": frozenset({"undo-stall"}),
    "undo_judged_by_a_slow_clock": frozenset({"undo-skew"}),
}


def init(scn):   # pend: frozenset of (owner, listed time, readable); rec: R's listed time or None; mt: newest read-back pending of P
    return (0, True, frozenset(), -WAIT if scn == "old" else None, frozenset(), "start", None, False, None, None, None, False)


def keepset(s):
    now, present, tombs, rec, pend, ph, mt, layer, h1, h2, u, ud = s
    return layer or rec is None or any(ok and now <= t + E for _, t, ok in pend)


def cands(s):
    now, present, tombs, rec, pend, ph, mt, layer, h1, h2, u, ud = s
    return (rec is not None and now >= rec + WAIT) or any(ok and now > t + E for _, t, ok in pend)


def steps(s, v, scn):
    now, present, tombs, rec, pend, ph, mt, layer, h1, h2, u, ud = s
    S = lambda **k: tuple(k.get(f, x) for f, x in zip(F, s))
    if now < TMAX:
        yield "tick", S(now=now + 1)
    mine = sorted(t for o, t, ok in pend if o == "P")
    # --- the put ---
    if ph in ("start", "renew"):
        for ok in (True, False):
            yield f"P writes pending{'' if ok else ' (unreadable)'}", S(pend=pend | {("P", now, ok)}, ph=("rb" if ph == "start" else "rrb", now, ok))
    if isinstance(ph, tuple):
        kind, t, ok = ph
        if not ok and "renew-noRB" not in v:
            yield "P reads back: unreadable, writes again", S(ph="start" if kind == "rb" else "renew")
        else:
            drop = frozenset(x for x in pend if x[0] == "P" and x[1] < t)       # older files of P, removed by exact name
            if kind == "rb":
                yield "P reads back, checks presence" + ("" if present else ", uploads"), S(present=True, mt=t, ph="ok", pend=pend - drop)
            elif "draft7" in v or t <= mt + E:
                yield "P renewal read back", S(mt=t, ph="ok", pend=pend - drop)
            else:
                yield "P renewal landed after the old expiry: rechecks" + ("" if present else ", uploads"), S(present=True, mt=t, ph="ok", pend=pend - drop)
    if ph == "ok":
        clock = now - SK if "putclock" in v else now
        if clock <= mt + E:
            yield "P writes layer (before expiry)", S(layer=True, ph="L")
        else:
            yield "P past expiry: a new pending, then a recheck", S(ph="start")
        if clock <= mt + E:
            yield "P renews", S(ph="renew")
    if ph == "L" and mine:
        yield "P deletes its pending", S(pend=frozenset(x for x in pend if x[0] != "P"), ph="done")
    # --- the person ---
    if scn == "new" and rec is None and not ud:
        yield "person deletes L0 (R written)", S(rec=now)
    uclock = now - SK if ("undo-skew" in v or "undo-pend" in v) else now
    if rec is not None and rec >= 0 and u is None and uclock < rec + WAIT:
        if "undo-stall" in v:
            yield "undo checks the window", S(u="chk")
        elif "undo-pend" in v:
            yield "undo writes pending naming h (read back)", S(u=("p", now), pend=pend | {("U", now, True)})
        else:
            yield "undo removes R", S(rec=None, ud=True, u="done")
    if u == "chk":
        yield "undo removes R (late)", S(rec=None, ud=True, u="done")
    if isinstance(u, tuple) and u[0] == "p":
        if present:
            yield "undo: h present", S(u=("ok", u[1]))
        elif tombs:
            yield "undo renames h's tombstone back", S(present=True, tombs=tombs - {max(tombs)}, u=("ok", u[1]))
        else:
            yield "undo refuses: bytes gone", S(u="refused", pend=frozenset(x for x in pend if x[0] != "U"))
    if isinstance(u, tuple) and u[0] == "ok":
        if now <= u[1] + E:
            yield "undo removes R (before its pending expires)", S(rec=None, ud=True, u="L")
        else:
            yield "undo past expiry: new pending", S(u=("p", now), pend=frozenset(x for x in pend if x[0] != "U") | {("U", now, True)})
    if u == "L":
        yield "undo deletes its pending", S(u="done", pend=frozenset(x for x in pend if x[0] != "U"))
    # --- the housekeepers ---
    for i, snap in ((8, h1), (9, h2))[:2 if "two-hk" in v else 1]:
        name = f"H{i - 7}"
        set_ = lambda val, i=i: S(**{F[i]: val})
        if snap is None:
            if any(not ok for _, _, ok in pend):
                continue                      # an unreadable pending stops the run (fail closed)
            k, c = keepset(s), cands(s)
            yield f"{name} reads (keep={k}, cand={c})", set_((now, k, c, tombs, frozenset(x for x in pend if now > x[1] + E), "no-reread" in v))
            continue
        rt, k, c, seen, exp, reread = snap
        if not reread:
            if any(not ok for _, _, ok in pend):
                continue
            yield f"{name} re-reads pending/ and R", set_((rt, k or keepset(s), c and cands(s), seen, exp & pend, True))
            continue
        old = {t for t in seen & tombs if rt - t >= G}
        p, tb = present, set(tombs) - old
        if k and old:
            p = True
        if p and c and not k:
            p, tb = False, tb | {now}
        yield (f"{name} acts" + (" (rescues)" if k and old else " (deletes a tombstone)" if old else "") + (" (tombstones h)" if present and not p else ""),
               S(present=p, tombs=frozenset(tb), pend=pend - exp, **{F[i]: None}))


def loss(s):
    now, present, tombs, rec, pend, ph, mt, layer, h1, h2, u, ud = s
    return (layer or rec is None) and not present and not tombs


def search(v, scn, cap=4_000_000):
    """Breadth-first over every interleaving.  Returns (states, None) when no LOSS is reachable, (states, trail) for the shortest LOSS,
    (states, ['UNFINISHED...']) when the state cap was hit (not a proof of anything)."""
    seen, q = {init(scn): None}, deque([init(scn)])
    while q:
        if len(seen) > cap:
            return len(seen), ["UNFINISHED: state cap"]
        s = q.popleft()
        if loss(s):
            trail = []
            while seen[s] is not None:
                s, step = seen[s]
                trail.append(step)
            return len(seen), trail[::-1]
        for step, n in steps(s, v, scn):
            if n not in seen:
                seen[n] = (s, step)
                q.append(n)
    return len(seen), None


def main(argv) -> int:
    global TMAX
    if len(argv) > 1:
        TMAX = int(argv[1])
    configs = list(FINAL.items()) + [(f"without: {k}", v) for k, v in ABLATIONS.items()]
    if len(argv) > 2:
        configs = [(argv[2], frozenset(argv[2].split(",")))]
    bad = 0
    for name, v in configs:
        for scn in ("old", "new"):
            n, trail = search(v, scn)
            verdict = "SAFE (no reachable LOSS)" if trail is None else trail[0] if trail[0].startswith("UNFINISHED") else f"LOSS in {len(trail)} steps"
            print(f"== {name}, R {scn}, TMAX {TMAX}: {n} states, {verdict}")
            if name.startswith("draft 8") and trail is not None:
                bad = 1
            if trail and not trail[0].startswith("UNFINISHED") and not name.startswith("draft 8"):
                t = 0
                for step in trail:
                    if step == "tick":
                        t += 1
                        continue
                    print(f"   t={t}  {step}")
            sys.stdout.flush()
    return bad


if __name__ == "__main__":
    sys.exit(main(sys.argv))
