#!/usr/bin/env python3
"""An exhaustive small model of the pending file, ``undo`` and housekeeping (BLOB_FOR_A_PERSON.md draft 10, sections 4 and 7).

Stdlib only.  Grown from the round 11 to 14 review models (Opus: the split steps, the scenarios ``r1``/``r2``, the lost layer and lost undo
record; GLM-5.4: the housekeeper's clock and UNAVAILABLE; Gemini and Opus: the symmetry reduction), with the constants in the **real order**
(expiry < grace < wait) and every check split from the write it guards.  Each *flag* turns one rule on or off, so that a rule with no
ablation that loses is a rule nothing checks (the pattern of tools/protocol_model.py and tools/view_model.py).

The world: one object ``h``, named by an old layer L0.  One put P relies on ``h`` (deduplication).  A delete record R hides L0, in one of
four scenarios: "old" (R written long ago, past its ``free-after``), "new" (the person may write R at any moment; an undo may cancel it), and
"r1" / "r2" (R was written before t=0 and is still inside its wait, so that an undo, the keep-until-``free-after`` rule and EARLY can be
reached at a short TMAX: in "new" nothing can be freed before t=5, and a final configuration run there only is **vacuous**).  Housekeepers
have 0.11's shape: read (keep set, candidates, the tombstones seen), re-read, act (rescue a tombstone it keeps, delete an old tombstone it
does not keep, tombstone a present candidate it does not keep, remove expired pending files).  P writes its pending file (it may come back
unreadable, or be lost: answered ok and never stored), reads it back and checks presence (uploads if absent); it may renew; it writes its
layer (which may be lost); it lists the layer and deletes its pending file.  An unreadable pending file stops a housekeeper (fail closed).
A tombstone has an identity (``<sha>.gc-<run>``: the second and a serial), not only a second.  Everything interleaves; anything may stall or
die.  Times are listed (server) seconds.

**The deadline rule (draft 10, section 4): a deadline is met only by a write whose listed time is at or before it; an act with no listed
time (a delete, a rename) can never meet one; and every instant compared is a listed time of a write-once file** (a pending file's own listed
time plus its stored setting; a housekeeper's "now" is the listed time of the run file it writes, never a clock).  So a client's check of its
own deadline is a separate step from the write it guards, a layer counts only if listed at or before the ``expires`` it records
(``layer-valid``), an undo is a write-once record that counts only if listed at or before its pending file's ``expires`` (``undo-record``),
and a housekeeper with a clock of its own (``hkclock``) loses.

Predicates (each reported separately, the shortest trail of each):
  LOSS     the view (P's counted layer, or L0 when R does not hide it) names ``h`` and no copy of ``h`` is left
  EARLY    no copy of ``h`` is left while R is still inside its wait (``undo`` is promised until ``free-after``: section 7)
  SILENT   the put finished (said "stored") and its layer does not count      USILENT  the undo finished (said "back") and R still hides L0
  Together LOSS and EARLY are the model's form of **KEEP ⊇ READABLE**.  UNAVAILABLE (information, not a violation): a reading names ``h`` and
  ``h`` is only in a tombstone; counted by ``count_unavailable``.  ``reach`` counts the states in which ``h`` is gone: a final configuration
  whose precondition is unreachable proves nothing (round 14, Opus and Gemini).

Flags (a configuration is a frozenset of them):
  two-hk         two housekeepers instead of one (symmetry-reduced: the pair is kept in one order)
  split-layer    P's "is my newest pending unexpired?" check and its layer write are two steps; afterwards it reads the layer's listed time
  layer-valid    (the fix) a layer counts only if listed at or before the ``expires`` of the pending file it names; a late layer is ignored
  lost-layer, layer-rb   the layer write may be lost (answered ok, nothing stored); layer-rb: the put lists its layer before deleting its
                 pending file and writes again if it is absent
  split-undo     undo's "is my pending unexpired?" check and its removal of R are two steps (removing a file has no listed time)
  undo-record    (the fix) undo writes a write-once record that cancels R only if listed at or before the undo's ``expires``
  lost-undo, undo-rb   the undo record write may be lost; undo-rb: undo lists its record before it reports "back"
  undo-pend      undo is a put: a pending file naming ``h`` (read back), ``h`` present or its tombstone renamed back, else refuse
  undo-server    undo judges its window by the server's time (without it: a clock SK behind, the hazard)
  split-read     a housekeeper's read and re-read are two listings (``pending/`` then ``layers/`` and ``deletes/``)
  lf             with split-read: ``layers/`` first (the order rule 5 forbids)
  keep-deleted   the keep set holds L0's object while R is inside its wait (rule 5)
  rescue-now     (the fix) a housekeeper that sees a tombstone a reading names renames it back at once, whatever its age
  hkclock        the housekeeper has a clock of its own, HK seconds fast (the hazard the run file's listed time replaces)
  lost           a pending write may answer success and never be stored (a proxy, PROTOCOL F3/F4); only a read-back sees it
  noRB           no read-back of the pending file
  draft7         a renewal listed after the old pending file expired is still trusted (no lapse rule)
  putclock       P judges its deadline by its own clock, SK behind
  undo-stall, undo-skew, split-uwin   hazards kept for the record
  no-reread      the re-read left out

    python tools/pending_model.py [TMAX [E G WAIT [FLAG,FLAG ...]]]       # PM_STATES=1 prints the state after every step of a losing trail
"""

from __future__ import annotations

import os
import sys
from collections import deque

E, G, WAIT, SK, HK = 1, 2, 3, 3, 1   # expiry < grace < wait, as in the real settings (6 hours, 24 hours, 7 days); SK, HK: clock skews
TMAX = 4

F9 = frozenset({"split-layer", "layer-valid", "split-undo", "undo-record", "undo-pend", "undo-server", "split-read", "keep-deleted", "lost"})
F10 = F9 | {"lost-layer", "layer-rb", "lost-undo", "undo-rb", "rescue-now"}
FINAL = {                             # the draft: (flags, TMAX, scenarios).  Two housekeepers with the split read pass the 4M-state cap (and in "r1"
    "draft 10, one housekeeper": (F10, 3, ("old", "r1")),                    # even with an atomic read), so the pair is checked in "old" with an atomic
    "draft 10, two housekeepers (atomic read)": ((F10 - {"split-read"}) | {"two-hk"}, 3, ("old",)),     # read; the split read has its own pair
}
# "new" cannot free anything before t=5 (R may be written at t=0 at the earliest): a final run there is vacuous, so the scenarios "r1" and "r2"
# start with R already written.
# An ablation is a pair: the smallest configuration that holds the rule (must be SAFE) and the same without it (must lose: LOSS, EARLY, SILENT
# or USILENT), in the scenarios and at the TMAX named.  The smaller base keeps each run short (every extra step multiplies the states).
_L = frozenset({"split-layer", "layer-valid", "keep-deleted"})
_U = frozenset({"undo-pend", "undo-server", "keep-deleted"})
ABLATIONS = {                         # name -> (with the rule, without it, scenarios, TMAX)
    "layer_counts_even_if_listed_late": (_L, _L - {"layer-valid"}, ("old",), 3),
    "undo_removes_the_record_after_a_stall": (_U | {"split-undo", "undo-record"}, _U | {"split-undo"}, ("new",), 5),
    "keep_set_without_the_deleted_layers_objects": (_U, _U - {"keep-deleted"}, ("new",), 4),
    "layers_first_and_no_reread": (frozenset({"split-read", "lf"}), frozenset({"split-read", "lf", "no-reread"}), ("old",), 3),
    "no_readback_of_the_pending_file_with_a_lost_write": (_L | {"lost"}, _L | {"lost", "noRB"}, ("old",), 5),
    "renewal_trusted_after_the_old_expiry": (_L - {"keep-deleted"}, (_L - {"keep-deleted"}) | {"draft7"}, ("old",), 3),
    "housekeeper_with_a_clock_of_its_own": (_L, _L | {"hkclock"}, ("old",), 3),
    "no_readback_of_the_layer_with_a_lost_write": (_L | {"lost-layer", "layer-rb"}, _L | {"lost-layer"}, ("old",), 3),
    "no_readback_of_the_undo_record_with_a_lost_write": (_U | {"undo-record", "lost-undo", "undo-rb"}, _U | {"undo-record", "lost-undo"}, ("r1",), 3),
}
SAFE_ALONE = {                        # not ablations: each rule alone is enough, or the clock does not matter; each must stay SAFE (TMAX 3)
    "layers_first_alone (the re-read saves it)": F10 | {"lf"},
    "no_reread_alone (pending-first saves it)": F10 | {"no-reread"},
    "the_clients_clock_for_a_put (the listed time of the layer judges)": F10 | {"putclock"},
}
SCENARIOS = ("old", "new", "r1", "r2")


def init(scn):
    # now, present, tombs, rec, pend, ph, mt, lay, h1, h2, u, tc
    #  lay: 0 none, 1 written late (ignored under layer-valid), 2 counts.  rec: R's listed time or None (undone / never written)
    #  tombs: frozenset of (second, serial) tombstone identities; tc: the serial counter
    rec0 = {"old": -WAIT, "new": None, "r1": 1 - WAIT, "r2": 2 - WAIT}[scn]
    return (0, True, frozenset(), rec0, frozenset(), "start", None, 0, None, None, None, 0)


def hknow(s, v):
    """The housekeeper's now: the run file's listed time (the true time) unless the flag gives it a clock of its own."""
    return s[0] + HK if "hkclock" in v else s[0]


def kP(s, v):
    return any(ok and hknow(s, v) <= t + E for _, t, ok in s[4])


def kL(s, v):
    rec = s[3]
    return s[7] == 2 or rec is None or ("keep-deleted" in v and hknow(s, v) < rec + WAIT)


def cP(s, v):
    return any(ok and hknow(s, v) > t + E for _, t, ok in s[4])


def cL(s, v):
    return s[3] is not None and hknow(s, v) >= s[3] + WAIT


def unreadable(s):
    return any(not ok for _, _, ok in s[4])


def steps(s, scn, v):
    now, present, tombs, rec, pend, ph, mt, lay, h1, h2, u, tc = s

    def S(**k):
        d = dict(now=now, present=present, tombs=tombs, rec=rec, pend=pend, ph=ph, mt=mt, lay=lay, h1=h1, h2=h2, u=u, tc=tc)
        d.update(k)
        if "two-hk" in v and repr(d["h1"]) > repr(d["h2"]):          # the two housekeepers are the same process: keep the pair in one order
            d["h1"], d["h2"] = d["h2"], d["h1"]
        return (d["now"], d["present"], d["tombs"], d["rec"], d["pend"], d["ph"], d["mt"], d["lay"], d["h1"], d["h2"], d["u"], d["tc"])

    if now < TMAX:
        yield "tick", S(now=now + 1)
    # --- the put ---
    if ph in ("start", "renew"):
        for ok in (True, False):
            yield f"P writes pending{'' if ok else ' (unreadable)'}", S(pend=pend | {("P", now, ok)}, ph=("rb" if ph == "start" else "rrb", now, ok))
        if "lost" in v:           # the upload answered success but nothing is listed: only the read-back sees it
            yield "P writes pending (reported ok, LOST)", S(ph=("rb" if ph == "start" else "rrb", now, "lost"))
    if isinstance(ph, tuple) and ph[0] != "Lq":
        kind, t, ok = ph
        if ok == "lost" and "noRB" in v:
            ok = True             # no read-back: P trusts the write
            lost_but_trusted = True
        else:
            lost_but_trusted = False
        if ok == "lost":
            yield "P reads back: not there, writes again", S(ph="start" if kind == "rb" else "renew")
        elif not ok:
            yield "P reads back: unreadable, writes again", S(ph="start" if kind == "rb" else "renew")
        else:
            drop = frozenset(x for x in pend if x[0] == "P" and x[1] < t)
            if lost_but_trusted and kind == "rb":    # noRB: P goes on although nothing is stored (its pending file protects nothing)
                yield "P trusts its lost pending, checks presence" + ("" if present else ", uploads"), S(present=True, mt=t, ph="ok")
            elif lost_but_trusted:                   # a lost renewal trusted: no recheck, the deadline moves, the old file expires
                yield "P trusts its lost renewal", S(mt=t, ph="ok")
            elif kind == "rb":
                yield "P reads back, checks presence" + ("" if present else ", uploads"), S(present=True, mt=t, ph="ok", pend=pend - drop)
            elif "draft7" in v or t <= mt + E:
                yield "P renewal read back", S(mt=t, ph="ok", pend=pend - drop)
            else:
                yield "P renewal late: rechecks" + ("" if present else ", uploads"), S(present=True, mt=t, ph="ok", pend=pend - drop)
    if ph == "ok":
        clock = now - SK if "putclock" in v else now
        if clock <= mt + E:
            if "split-layer" in v:
                yield "P checks its deadline: ok", S(ph="chk")
            else:
                yield "P writes layer (before expiry)", S(lay=2, ph="L")
            yield "P renews", S(ph="renew")
        else:
            yield "P past expiry: a new pending, then a recheck", S(ph="start")
    if ph == "chk":
        late = now > mt + E
        if not late:
            yield "P writes layer (listed in time)", S(lay=2, ph="L")
            if "lost-layer" in v:
                yield "P writes layer (reported ok, LOST)", S(ph=("Lq", mt) if "layer-rb" in v else "L")
        elif "layer-valid" in v:
            yield "P writes layer (listed LATE: ignored by readers); P starts again", S(lay=max(lay, 1), ph="start")
        else:
            yield "P writes layer (listed LATE: counts)", S(lay=2, ph="late")
    if isinstance(ph, tuple) and ph[0] == "Lq":    # the layer's read-back finds nothing: back to the deadline check (the old pending is still listed)
        yield "P lists its layer: absent, back to the deadline check", S(ph="ok")
    if ph == "late":
        yield "P sees its layer late, rechecks h" + ("" if present else ": absent, uploads"), S(present=True, ph="L")
    if ph == "L" and any(o == "P" for o, _, _ in pend):
        yield "P deletes its pending", S(pend=frozenset(x for x in pend if x[0] != "P"), ph="done")
    # --- the person ---
    if scn == "new" and rec is None and u is None:
        yield "person deletes L0 (R written)", S(rec=now)
    uclock = now - SK if ("undo-skew" in v or ("undo-pend" in v and "undo-server" not in v)) else now
    if rec is not None and scn != "old" and u is None and uclock < rec + WAIT:
        if "split-uwin" in v and "undo-pend" in v:
            yield "undo checks the window (before free-after): ok", S(u="wchk")
        elif "undo-stall" in v:
            yield "undo checks the window", S(u="chk")
        elif "undo-pend" in v:
            yield "undo writes pending naming h (read back)", S(u=("p", now), pend=pend | {("U", now, True)})
        else:
            yield "undo removes R", S(rec=None, u="done")
    if u == "wchk":
        yield "undo writes pending naming h (read back)" + (" AFTER free-after" if now >= rec + WAIT else ""), S(u=("p", now), pend=pend | {("U", now, True)})
    if u == "chk":
        yield "undo removes R (late)", S(rec=None, u="done")
    if isinstance(u, tuple) and u[0] == "p":
        if present:
            yield "undo: h present", S(u=("ok", u[1]))
        elif tombs:
            yield "undo renames h's tombstone back", S(present=True, tombs=tombs - {max(tombs)}, u=("ok", u[1]))
        else:
            yield "undo refuses: bytes gone", S(u="refused", pend=frozenset(x for x in pend if x[0] != "U"))
    if isinstance(u, tuple) and u[0] == "ok":
        if "undo-record" in v:
            if now <= u[1] + E:
                yield "undo writes its undo record (listed in time: R cancelled)", S(rec=None, u="L")
                if "lost-undo" in v:
                    yield "undo writes its undo record (reported ok, LOST)", S(u=("uq", u[1]) if "undo-rb" in v else "L")
            else:
                yield "undo writes its undo record (listed LATE: ignored); new pending", S(u=("p", now), pend=frozenset(x for x in pend if x[0] != "U") | {("U", now, True)})
        elif now <= u[1] + E:
            if "split-undo" in v:
                yield "undo checks its pending is unexpired: ok", S(u=("go", u[1]))
            else:
                yield "undo removes R (before its pending expires)", S(rec=None, u="L")
        else:
            yield "undo past expiry: new pending", S(u=("p", now), pend=frozenset(x for x in pend if x[0] != "U") | {("U", now, True)})
    if isinstance(u, tuple) and u[0] == "uq":      # the undo record's read-back finds nothing
        yield "undo lists its record: absent, writes again", S(u=("ok", u[1]))
    if isinstance(u, tuple) and u[0] == "go":
        yield "undo removes R" + (" (LATE)" if now > u[1] + E else ""), S(rec=None, u="post")
    if u == "post":
        if present:
            yield "undo rechecks h: present", S(u="L")
        elif tombs:
            yield "undo rechecks h: renames its tombstone back", S(present=True, tombs=tombs - {max(tombs)}, u="L")
        else:
            yield "undo rechecks h: GONE, reports", S(u="L")
    if u == "L":
        yield "undo deletes its pending", S(u="done", pend=frozenset(x for x in pend if x[0] != "U"))
    # --- the housekeepers ---
    split = "split-read" in v
    first, second = (("L", "P") if "lf" in v else ("P", "L"))
    for idx, snap in ((8, h1), (9, h2))[:2 if "two-hk" in v else 1]:
        name = f"H{idx - 7}"
        hn = hknow(s, v)

        def put_snap(val, idx=idx):
            return S(**{("h1" if idx == 8 else "h2"): val})

        def part(which):           # (keep part, cand part, expired pending seen) of one listing, or None when it must stop
            if which == "P":
                if unreadable(s):
                    return None
                return kP(s, v), cP(s, v), frozenset(x for x in pend if hn > x[1] + E)
            return kL(s, v), cL(s, v), frozenset()

        if snap is None:
            if not split:
                if unreadable(s):
                    continue
                k, c = kP(s, v) or kL(s, v), cP(s, v) or cL(s, v)
                yield f"{name} reads (keep={k}, cand={c})", put_snap(("R", hn, k, c, tombs, frozenset(x for x in pend if hn > x[1] + E), "no-reread" in v))
            else:
                p = part(first)
                if p is None:
                    continue
                yield f"{name} reads {'pending/' if first == 'P' else 'layers/+deletes/'}", put_snap(("half", hn, p, tombs))
            continue
        if snap[0] == "half":
            _, rt, p1, seen = snap
            p2 = part(second)
            if p2 is None:
                continue
            k, c, ex = p1[0] or p2[0], p1[1] or p2[1], p1[2] | p2[2]
            yield f"{name} reads {'layers/+deletes/' if second == 'L' else 'pending/'} (keep={k}, cand={c})", put_snap(("R", rt, k, c, seen, ex, "no-reread" in v))
            continue
        if snap[0] == "rhalf":
            _, rt, k, c, seen, ex, p1 = snap
            p2 = part(second)
            if p2 is None:
                continue
            yield f"{name} re-reads the second listing", put_snap(("R", rt, k or p1[0] or p2[0], c and (p1[1] or p2[1]), seen, ex & pend, True))
            continue
        _, rt, k, c, seen, ex, reread = snap
        if not reread:
            if split:
                p1 = part(first)
                if p1 is None:
                    continue
                yield f"{name} re-reads the first listing", put_snap(("rhalf", rt, k, c, seen, ex, p1))
            else:
                if unreadable(s):
                    continue
                yield f"{name} re-reads pending/ and R", put_snap(("R", rt, k or kP(s, v) or kL(s, v), c and (cP(s, v) or cL(s, v)), seen, ex & pend, True))
            continue
        mine = seen & tombs                                           # tombstones this run listed and that are still there (by identity)
        old = {t for t in mine if rt - t[0] >= G}
        pr, tb, ntc = present, set(tombs), tc
        if k:
            back = mine if "rescue-now" in v else old               # rescue-now: a tombstone a reading names is renamed back whatever its age
            if back:
                pr, tb = True, tb - back
        else:
            tb -= old
        if pr and c and not k:
            pr, tb, ntc = False, tb | {(now, tc)}, tc + 1
        yield (f"{name} acts" + (" (rescues)" if k and mine and ("rescue-now" in v or old) else " (deletes a tombstone)" if (not k and old) else "")
               + (" (tombstones h)" if present and not pr else ""),
               S(present=pr, tombs=frozenset(tb), pend=pend - ex, tc=ntc, **{("h1" if idx == 8 else "h2"): None}))


def violations(s, scn):
    now, present, tombs, rec, pend, ph, mt, lay, h1, h2, u, tc = s
    gone = not present and not tombs
    out = []
    if gone and (lay == 2 or rec is None):
        out.append("LOSS")
    if gone and scn != "old" and rec is not None and now < rec + WAIT:
        out.append("EARLY")
    if ph == "done" and lay != 2:
        out.append("SILENT")
    if u == "done" and rec is not None:                                             # a refused undo ends in "refused", not "done"
        out.append("USILENT")
    return out


def search(v, scn, cap=4_000_000, stats=None):
    """Breadth-first over every interleaving.  Returns (states, found): ``found`` maps each violated predicate to its shortest trail;
    ``{}`` is SAFE; ``{"UNFINISHED": []}`` means the state cap was hit (not a proof of anything).  ``stats`` (a dict) receives the number of
    states with ``h`` gone ("gone") and with ``h`` only in a tombstone while a reading names it ("unavailable")."""
    v = frozenset(v)
    start = init(scn)
    seen, q, found = {start: None}, deque([start]), {}
    gone = una = 0
    while q:
        if len(seen) > cap:
            found["UNFINISHED"] = []
            break
        s = q.popleft()
        if not s[1] and not s[2]:
            gone += 1
        elif not s[1] and s[2] and (s[7] == 2 or s[3] is None):
            una += 1
        for kind in violations(s, scn):
            if kind not in found:
                trail, x = [], s
                while seen[x] is not None:
                    x, step = seen[x]
                    trail.append(step)
                found[kind] = trail[::-1]
        if "LOSS" in found and "EARLY" in found and stats is None:
            break
        for step, n in steps(s, scn, v):
            if n not in seen:
                seen[n] = (s, step)
                q.append(n)
    if stats is not None:
        stats.update(gone=gone, unavailable=una)
    return len(seen), found


def run(flags, scn, tmax=None, consts=None, stats=None):
    """``search`` with a TMAX and the constants (E, G, WAIT) set for the call."""
    global TMAX, E, G, WAIT
    old = (TMAX, E, G, WAIT)
    if tmax is not None:
        TMAX = tmax
    if consts is not None:
        E, G, WAIT = consts
    try:
        return search(flags, scn, stats=stats)
    finally:
        TMAX, E, G, WAIT = old


def verdict(found):
    return ", ".join(f"{k} in {len(t)} steps" if k != "UNFINISHED" else "UNFINISHED (state cap: not a proof)" for k, t in sorted(found.items())) or "SAFE"


def show(trail):
    t = 0
    for step in trail:
        if step == "tick":
            t += 1
            continue
        print(f"     t={t}  {step}")


def show_states(flags, scn, trail):
    """Replay a trail and print the state after every step (round 14, GLM: a trail of labels alone costs a second script to understand).
    Fields: now, present, tombstones, R's listed time, pending files, the put's phase, its deadline origin, its layer (0 none, 1 late, 2 counts),
    the two housekeepers' snapshots, the undo's phase, the tombstone serial."""
    flags = frozenset(flags)
    s, t = init(scn), 0
    print(f"     t=0  start: {s}")
    for step in trail:
        if step == "tick":
            t += 1
            s = next(n for lab, n in steps(s, scn, flags) if lab == "tick")
            continue
        s = next(n for lab, n in steps(s, scn, flags) if lab == step)
        print(f"     t={t}  {step}\n           -> {s}")


def main(argv) -> int:
    global TMAX, E, G, WAIT
    if len(argv) > 4:
        E, G, WAIT = int(argv[2]), int(argv[3]), int(argv[4])
    if not E < G < WAIT:
        print(f"WARNING: E={E} G={G} WAIT={WAIT} are not in the real order (E < G < WAIT): a green run means less than it looks")
    if len(argv) > 5:
        flags = frozenset(x for x in argv[5].split(",") if x)
        for scn in SCENARIOS:
            st = {}
            n, f = run(flags, scn, int(argv[1]), stats=st)
            print(f"== {sorted(flags)}, R {scn}: {n} states, {verdict(f)}; gone {st['gone']}, unavailable {st['unavailable']}")
            for k, t in f.items():
                if k != "UNFINISHED":
                    print(f"   {k}:")
                    (show_states(flags, scn, t) if os.environ.get("PM_STATES") else show(t))
        return 0
    bad = 0
    for name, (flags, tmax, scns) in FINAL.items():
        tmax = int(argv[1]) if len(argv) > 1 else tmax
        for scn in scns:
            st = {}
            n, f = run(flags, scn, tmax, stats=st)
            vac = "" if (scn != "old" or st["gone"]) else "  VACUOUS: h is never gone"
            print(f"== {name}, R {scn}, TMAX {tmax}: {n} states, {verdict(f)}; gone in {st['gone']} states{vac}", flush=True)
            bad |= 1 if (f or vac) else 0
    for name, (with_, without, scns, tmax) in ABLATIONS.items():
        for scn in scns:
            n1, f1 = run(with_, scn, tmax)
            n2, f2 = run(without, scn, tmax)
            lost = {k for k in f2 if k != "UNFINISHED"}
            print(f"== rule {name}, R {scn}, TMAX {tmax}: with it {verdict(f1)} ({n1} states); without it {verdict(f2)} ({n2} states)", flush=True)
            for k in sorted(lost):
                print(f"   {k}:")
                (show_states(without, scn, f2[k]) if os.environ.get("PM_STATES") else show(f2[k]))
            bad |= 1 if (f1 or not lost) else 0
    for name, flags in SAFE_ALONE.items():
        for scn in ("old", "new"):
            n, f = run(flags, scn, 3)
            print(f"== alone: {name}, R {scn}: {n} states, {verdict(f)}", flush=True)
            bad |= 1 if f else 0
    return bad


if __name__ == "__main__":
    sys.exit(main(sys.argv))
