#!/usr/bin/env python3
"""The stale-listing pending model (BLOB_FOR_A_PERSON.md draft 11, section 4 rule 2; GLM-5.4, round 15, adopted).  Stdlib only.

Built from tools/protocol_model.py's lagging views and tools/pending_model.py's final configuration.

The world of pending_model, scenario "old": one object ``h`` that an old layer L0 names; a delete record R hides L0 and is long past its
``free-after``, so a housekeeping run frees ``h`` as soon as no reading names it.  One put P relies on ``h`` (deduplication): it writes a
pending file, checks ``h``'s presence, writes its layer, lists it, deletes its pending file.  One housekeeping process runs again and again:
run file, read (``pending/`` then ``layers/``, two requests, or the other order; then ``blobs/<xx>/``), re-read (the same two requests), act
(rescue a tombstone a reading names, delete an old tombstone nobody names, tombstone ``h`` nobody keeps, remove expired pending files).  No
undo and no lost write here: the question is only what a **stale listing** does to the draft's rules.

What is different from pending_model:

* **A listing is a request of its own**, and it may be stale.  Two environments, each with a lag in ticks (``None``: any older state: a cache with a
  TTL above the grace, a lagging replica, a restored snapshot: PROTOCOL F16).  ``lag = 0`` is the fresh-listing world of pending_model.
  - ``window``: a plain listing may show *any* state as of a moment in ``(now - lag, now]`` (the adversarial cache of protocol_model).  Two folders
    are two requests and lag independently.
  - ``cache``: the cache that was measured (PROTOCOL M1 to M6): **one copy per folder** (a cache key without the nonce), fetched by a request and
    served to every later request until ``lag`` ticks have passed.  Nothing branches: the interleaving decides what is stale.
  Every ``cache`` behaviour is also a ``window`` behaviour, so a SAFE ``window`` row covers its ``cache`` row, and a LOSS in a ``cache`` row is a
  loss behind the measured proxy.
* **The exact reduction of ``window`` (``plain``).**  What a later listing can show depends only on *which* contents a folder had in the window,
  never on their order.  So a folder's history is one entry per tick in the window: (the content at the tick's start, the contents it took during
  the tick).  A version that kept the sequences passed the state cap at TMAX 1; this form is exact (the argument above) and small.
* **A proved listing is the server's state at the request.**  A witness in the root listing and the ``oid`` header of every folder compared with
  the id its parent gave (PROTOCOL I9, M5, M6): a folder that changed has another id, so a cached answer is detected.  So a proved read is "as of
  now", not "at least as new as the witness".  A proved listing uses a nonce'd URL: it neither reads nor changes a cached copy.  Flag
  ``witness``: the housekeeper's re-read is proved.  Flag ``put-fresh``: the put's presence listing of ``blobs/<xx>/`` is proved.  **Draft 10 says
  the witness covers ``layers/``, ``pending/``, ``deletes/`` and ``settings/``: ``blobs/`` is not in that list, so the draft as written is
  ``put-fresh`` off.**
* **The housekeeper's "now" is the listed time of its run file** (draft 10, section 4): every judgement of one run (kept, expired, a tombstone old
  enough to delete) uses the run file's time ``r``, at or behind the real time of the act.  Flag ``readclock`` gives pending_model's housekeeper,
  which reads the time at each read, for comparison.
* The housekeeper's first read and its listing of ``blobs/<xx>/`` (the tombstones it saw) are plain: the draft proves only the re-read.
* P's deadline check and its layer write are one step here (pending_model splits them for the late-layer hazard, which ``layer-valid`` covers on its
  own; a late P restarts here without writing the ignored file, which no predicate reads), and so are the layer write and P's pending deletion
  (between them both protect ``h``; under stale views every combination of "pending seen / layer seen" is reachable anyway).

Predicates: LOSS (P's counted layer names ``h`` and no copy is left); UNAVAILABLE (information: a reading names ``h`` and it is only a tombstone).
``gone`` counts the states in which ``h`` is nowhere (the vacuity measure of round 14: a row with ``gone`` 0 proves nothing about freeing).

    python tools/stale_model.py [TMAX] [a substring of a row's name] [cap]
    STALE_STATES=1 prints the server state after every step of a losing trail.
"""

from __future__ import annotations

import os
import sys
from collections import deque

E = 1                                # pending-expiry, in ticks (6 hours in the real settings)
G = 2                                # the grace (7 days in 0.12.0)
TMAX = 3
MODE = "window"                      # "window": any state as of a moment in (now - lag, now];  "cache": one copy per folder
EMPTY = frozenset()

# state: now, pend, lay, present, tombs, hp, hl, hb, p.pc, p.mt, h.pc, h.r, h.k1, h.seen, h.ex1, h.k, h.ex, tc, h.half
# window: hp, hl, hb are one entry per tick in the window: (the content at the tick's start, the contents it took during the tick)
# cache:  hp, hl, hb are (the tick of the last fetch, the content fetched) or None (never fetched)
# pend: frozenset of (owner, listed time, readable).  lay: 0 none, 2 counts.  tombs: frozenset of (second, serial).


def init():
    w = MODE == "window"
    return (0, EMPTY, 0, True, EMPTY, ((EMPTY, (EMPTY,)),) if w else None, ((0, (0,)),) if w else None,
            (((True, EMPTY), ((True, EMPTY),)),) if w else None, "start", 0, "idle", 0, False, EMPTY, EMPTY, False, EMPTY, 0, None)


def _norm(x):
    """frozensets at any depth as sorted tuples, so ``repr`` depends on content only (round 19)."""
    if isinstance(x, frozenset):
        return ("fs", tuple(sorted((_norm(y) for y in x), key=repr)))
    if isinstance(x, tuple):
        return tuple(_norm(y) for y in x)
    return x


def hchg(hh, v):
    """window: the folder's content became ``v`` during the current tick: the tick's set of contents grows (sorted, so equal histories are equal)."""
    s, vals = hh[-1]
    return hh[:-1] + ((s, vals if v in vals else tuple(sorted(vals + (v,), key=lambda x: repr(_norm(x))))),)


def htick(hh, cur, lag):
    """window, a new tick: the oldest tick leaves the window (``lag`` ticks stay; ``None``: none leaves)."""
    hh = hh + ((cur, (cur,)),)
    return hh[1:] if lag is not None and len(hh) > lag else hh


def plain(hh):
    """window: what a plain listing may show now: every content the folder had in the window, the one at each tick's start included."""
    out = []
    for s, vals in hh:
        out.append(s)
        out.extend(vals)
    return tuple(dict.fromkeys(out))


def seen(hist, cur, now, lag):
    """The (content, history) pairs a *plain* listing of one folder may return now."""
    if lag == 0 or MODE == "window":
        return [(cur, hist)] if lag == 0 else [(v, hist) for v in plain(hist)]
    if hist is None or (lag is not None and now - hist[0] >= lag):
        return [(cur, (now, cur))]                 # never fetched, or the copy expired: fetched now
    return [(hist[1], hist)]                       # served from the cache: the content at the last fetch


def kP(pv, r):
    return any(ok and r <= t + E for _, t, ok in pv)


def exp(pv, r):
    return frozenset(x for x in pv if r > x[1] + E)


def succ(w, v, lag):
    """Every world one step away from ``w`` under the flags ``v`` and the lag ``lag``."""
    (now, pend, lay, present, tombs, hp, hl, hb, ppc, pmt, hpc, hr, hk1, hseen, hex1, hk, hex, tc, hhalf) = w
    curB = (present, tombs)

    def mk(pend=pend, lay=lay, present=present, tombs=tombs, ppc=ppc, pmt=pmt, hpc=hpc, hr=hr, hk1=hk1, hseen=hseen,
           hex1=hex1, hk=hk, hex=hex, tc=tc, hhalf=hhalf, hp2=hp, hl2=hl, hb2=hb):
        if MODE == "window":                       # a write enters the histories; in "cache" a copy keeps the content it was fetched with
            hp2 = hchg(hp2, pend) if pend != w[1] else hp2
            hl2 = hchg(hl2, lay) if lay != w[2] else hl2
            hb2 = hchg(hb2, (present, tombs)) if (present, tombs) != (w[3], w[4]) else hb2
        return (now, pend, lay, present, tombs, hp2, hl2, hb2, ppc, pmt, hpc, hr, hk1, hseen, hex1, hk, hex, tc, hhalf)

    if now < TMAX:
        if MODE == "window":
            yield "tick", (now + 1, pend, lay, present, tombs, htick(hp, pend, lag), htick(hl, lay, lag), htick(hb, curB, lag),
                           ppc, pmt, hpc, hr, hk1, hseen, hex1, hk, hex, tc, hhalf)
        else:
            yield "tick", (now + 1,) + w[1:]
    # --- the put ---
    if ppc == "start":
        yield "P writes its pending file, reads it back", mk(pend=frozenset(x for x in pend if x[0] != "P") | {("P", now, True)}, ppc="check", pmt=now)
    elif ppc == "check":
        if "put-fresh" in v:
            opts = [((present, tombs), hb)]
        else:
            opts = seen(hb, curB, now, lag)
        for (pr, _), hb2 in opts:
            if pr:
                yield "P's listing of blobs/ shows h present: P relies on it", mk(ppc="ok", hb2=hb2)
            else:
                yield "P's listing of blobs/ shows h absent: P uploads it", mk(present=True, ppc="ok", hb2=hb2)
    elif ppc == "ok":
        if now <= pmt + E:
            yield "P writes its layer, lists it in time, deletes its pending file: stored", mk(lay=2, pend=frozenset(x for x in pend if x[0] != "P"), ppc="done")
        else:
            yield "P is past expiry: a new pending file", mk(ppc="start")
    # --- the housekeeper ---
    r = hr if "readclock" not in v else now
    proved = "witness" in v
    split = "split-read" in v
    first = "L" if "lf" in v else "P"
    nxt = "reread" if "reread" in v else "act"
    pv_opts = [(pend, hp)] if proved else seen(hp, pend, now, lag)      # the re-read's two requests (proved: the state now)
    lv_opts = [(lay, hl)] if proved else seen(hl, lay, now, lag)
    if hpc == "idle":
        yield "H writes its run file", mk(hpc="read", hr=now)
    elif hpc == "read":
        if not split:
            for pv, hp2 in seen(hp, pend, now, lag):
                for lv, hl2 in seen(hl, lay, now, lag):
                    for (_, tb), hb2 in seen(hb, curB, now, lag):
                        yield ("H reads pending/, layers/, blobs/", kP(pv, r), len(exp(pv, r)), len(tb)), \
                            mk(hpc=nxt, hk1=kP(pv, r) or lv == 2, hseen=tb, hex1=exp(pv, r), hhalf=None, hp2=hp2, hl2=hl2, hb2=hb2)
        else:
            for x, h2 in seen(hl if first == "L" else hp, lay if first == "L" else pend, now, lag):
                yield ("H reads", "layers/" if first == "L" else "pending/"), \
                    mk(hpc="read2", hhalf=(first, x), hl2=h2 if first == "L" else hl, hp2=h2 if first == "P" else hp)
    elif hpc == "read2":
        second = "P" if hhalf[0] == "L" else "L"
        for y, h2 in seen(hp if second == "P" else hl, pend if second == "P" else lay, now, lag):
            pv, lv = (hhalf[1], y) if hhalf[0] == "P" else (y, hhalf[1])
            for (_, tb), hb2 in seen(hb, curB, now, lag):
                yield ("H reads", "pending/" if second == "P" else "layers/", "and blobs/"), \
                    mk(hpc=nxt, hk1=kP(pv, r) or lv == 2, hseen=tb, hex1=exp(pv, r), hhalf=None,
                       hp2=h2 if second == "P" else hp, hl2=h2 if second == "L" else hl, hb2=hb2)
    elif hpc == "reread":
        if not split:
            for pv, hp2 in pv_opts:
                for lv, hl2 in lv_opts:
                    yield ("H re-reads pending/, layers/", kP(pv, r), lv), \
                        mk(hpc="act", hk=hk1 or kP(pv, r) or lv == 2, hex=hex1 & pv, hhalf=None, hp2=hp2, hl2=hl2)
        else:
            for x, h2 in lv_opts if first == "L" else pv_opts:
                yield ("H re-reads", "layers/" if first == "L" else "pending/"), \
                    mk(hpc="reread2", hhalf=(first, x), hl2=h2 if first == "L" else hl, hp2=h2 if first == "P" else hp)
    elif hpc == "reread2":
        second = "P" if hhalf[0] == "L" else "L"
        for y, h2 in pv_opts if second == "P" else lv_opts:
            pv, lv = (hhalf[1], y) if hhalf[0] == "P" else (y, hhalf[1])
            yield ("H re-reads", "pending/" if second == "P" else "layers/"), \
                mk(hpc="act", hk=hk1 or kP(pv, r) or lv == 2, hex=hex1 & pv, hhalf=None, hp2=h2 if second == "P" else hp, hl2=h2 if second == "L" else hl)
    elif hpc == "act":
        mine = hseen & tombs                                   # tombstones this run listed and that are still there
        old = {t for t in mine if r - t[0] >= G}
        kept, gone_p = (hk, hex) if "reread" in v else (hk1, hex1)   # without the re-read the act goes by the first read
        pr, tb, ntc = present, set(tombs), tc
        if kept:
            if mine:                                           # rescue at once, whatever the tombstone's age
                pr, tb = True, tb - mine
        else:
            tb -= old
        if pr and not kept:
            pr, tb, ntc = False, tb | {(now, tc)}, tc + 1
        yield ("H acts", "rescues h" if kept and mine else "", "deletes a tombstone" if not kept and old else "",
               "tombstones h" if present and not pr else "", f"removes {len(gone_p & pend)} expired" if gone_p & pend else ""), \
            mk(present=pr, tombs=frozenset(tb), pend=pend - gone_p, hpc="idle", tc=ntc, hhalf=None)


def violation(w):
    out = []
    if w[2] == 2 and not w[3] and not w[4]:
        out.append("LOSS")
    if w[2] == 2 and not w[3] and w[4]:
        out.append("UNAVAILABLE")
    return out


def search(flags, lag=1, grace=None, cap=1_500_000, stats=None, want=("LOSS",), mode="window"):
    """Breadth-first.  Returns (states, found): ``found`` maps each violated predicate in ``want`` to its shortest trail."""
    global G, MODE
    old = (G, MODE)
    if grace is not None:
        G = grace
    MODE = mode
    flags = frozenset(flags)
    try:
        start = init()
        seen, q, found = {start: None}, deque([start]), {}
        gone = una = 0
        while q:
            if len(seen) > cap:
                found["UNFINISHED"] = []
                break
            w = q.popleft()
            if not w[3] and not w[4]:
                gone += 1
            if w[2] == 2 and not w[3] and w[4]:
                una += 1
            for kind in violation(w):
                if kind in want and kind not in found:
                    trail, x = [], w                       # each step is (successor number, label), so a replay is exact
                    while seen[x] is not None:
                        x, i = seen[x]
                        trail.append((i, next(l for j, (l, _) in enumerate(succ(x, flags, lag)) if j == i)))
                    found[kind] = trail[::-1]
            if "LOSS" in found:                                 # the counts of a losing row stop at its shortest loss (partial)
                break
            for i, (step, nxt) in enumerate(succ(w, flags, lag)):
                if nxt not in seen:
                    seen[nxt] = (w, i)
                    q.append(nxt)
        if stats is not None:
            stats.update(gone=gone, unavailable=una)
        return len(seen), found
    finally:
        G, MODE = old


def verdict(found):
    return ", ".join(f"{k} in {len(t)} steps" if k != "UNFINISHED" else "UNFINISHED (state cap: not a proof)" for k, t in sorted(found.items())) or "SAFE"


def text(step):
    return step if isinstance(step, str) else " ".join(str(x) for x in step if x)


def show(flags, lag, trail, grace=None, mode="window"):
    """Replay a trail (by successor number, so it is exact) and print the server state after every step."""
    global G, MODE
    old = (G, MODE)
    if grace is not None:
        G = grace
    MODE = mode
    flags = frozenset(flags)
    w, t = init(), 0
    print("     t=0  start: h present, no pending file, no layer")
    try:
        for i, step in trail:
            w = list(succ(w, flags, lag))[i][1]
            if step == "tick":
                t += 1
                continue
            print(f"     t={t}  {text(step)}")
            print(f"           server: h {'present' if w[3] else 'ABSENT'}, tombstones {sorted(w[4])}, pending {sorted(w[1])}, layer {w[2]}"
                  f" | P {w[8]} (deadline from {w[9]}) | H {w[10]} r={w[11]} kept1={w[12]} seen={sorted(w[13])} kept={w[15]}"
                  + (f" half={w[18]}" if w[18] else "")
                  + (f" | cache: pending {w[5] and w[5][1]}, layer {w[6] and w[6][1]}, blobs {w[7] and w[7][1]}" if MODE == "cache" else ""))
    finally:
        G, MODE = old


FINAL = frozenset({"split-read", "reread", "witness", "put-fresh"})
W, C = "window", "cache"
ROWS = [                              # name, flags, grace, lag (None: any older state), environment
    ("A0 final, fresh listings (lag 0) = pending_model's world", FINAL, 2, 0, W),
    ("A1 final, window, lag 1 tick (the proxy's 60 s: this tick's writes may be missing)", FINAL, 2, 1, W),
    ("A2 final, window, lag 2 ticks", FINAL, 2, 2, W),
    ("A3 final, window, any older state", FINAL, 2, None, W),
    ("A4 final, cache, lag 1 tick", FINAL, 2, 1, C),
    ("A5 final, cache, any older state", FINAL, 2, None, C),
    ("B1 draft as written (blobs/ not covered: no put-fresh), window, lag 1", FINAL - {"put-fresh"}, 2, 1, W),
    ("B2 draft as written, window, lag 2 (= grace)", FINAL - {"put-fresh"}, 2, 2, W),
    ("B3 draft as written, window, lag 3 (> grace)", FINAL - {"put-fresh"}, 2, 3, W),
    ("B4 draft as written, window, any older state", FINAL - {"put-fresh"}, 2, None, W),
    ("B5 no put-fresh, window, lag 1, grace 0", FINAL - {"put-fresh"}, 0, 1, W),
    ("B6 no put-fresh, window, lag 1, grace 1 (= lag)", FINAL - {"put-fresh"}, 1, 1, W),
    ("B7 draft as written, cache, lag 1 tick", FINAL - {"put-fresh"}, 2, 1, C),
    ("B8 draft as written, cache, lag 2 ticks", FINAL - {"put-fresh"}, 2, 2, C),
    ("B9 draft as written, cache, any older state", FINAL - {"put-fresh"}, 2, None, C),
    ("B10 draft as written, cache, lag 3 ticks (a TTL above the grace)", FINAL - {"put-fresh"}, 2, 3, C),
    ("B11 draft as written, cache, lag 2, grace 1", FINAL - {"put-fresh"}, 1, 2, C),
    ("C1 no witness (a plain re-read), cache, lag 1 tick", FINAL - {"witness"}, 2, 1, C),
    ("C2 no witness, cache, lag 2 ticks (= grace)", FINAL - {"witness"}, 2, 2, C),
    ("C3 no witness, cache, any older state", FINAL - {"witness"}, 2, None, C),
    ("C4 no witness, cache, lag 1 tick, grace 0", FINAL - {"witness"}, 0, 1, C),
    ("C5 no witness, cache, lag 1 tick, grace 1 (= expiry + lag)", FINAL - {"witness"}, 1, 1, C),
    ("C6 no witness, window, lag 1 tick", FINAL - {"witness"}, 2, 1, W),
    ("C7 no witness, cache, lag 3 ticks (a TTL above the grace)", FINAL - {"witness"}, 2, 3, C),
    ("C8 no witness, window, lag 2 ticks (= grace)", FINAL - {"witness"}, 2, 2, W),
    ("C9 no witness, window, lag 1 tick, grace 0", FINAL - {"witness"}, 0, 1, W),
    ("C10 no witness, window, lag 1 tick, grace 1 (= expiry + lag)", FINAL - {"witness"}, 1, 1, W),
    ("C11 no witness, window, lag 1 tick, grace 3 (> expiry + lag)", FINAL - {"witness"}, 3, 1, W),
    ("D1 no re-read, cache, lag 1 tick", FINAL - {"reread"}, 2, 1, C),
    ("D2 no re-read, cache, any older state", FINAL - {"reread"}, 2, None, C),
    ("D3 no re-read, cache, lag 3 ticks (a TTL above the grace)", FINAL - {"reread"}, 2, 3, C),
    ("E1 layers/ first (the order rule 5 forbids), witness on, window, any older state", FINAL | {"lf"}, 2, None, W),
    ("E2 layers/ first, no witness, cache, lag 1 tick", (FINAL - {"witness"}) | {"lf"}, 2, 1, C),
    ("F1 final with the grace at 0, window, any older state", FINAL, 0, None, W),
    ("F2 final with the grace at 0, cache, any older state", FINAL, 0, None, C),
    ("F3 no put-fresh and no witness, cache, lag 1 tick", FINAL - {"put-fresh", "witness"}, 2, 1, C),
    ("G1 final, the housekeeper reads the time at each read (readclock), window, any older state", FINAL | {"readclock"}, 2, None, W),
]


def main(argv) -> int:
    global TMAX
    TMAX = int(argv[1]) if len(argv) > 1 else TMAX
    only = argv[2] if len(argv) > 2 else None
    cap = int(argv[3]) if len(argv) > 3 else 1_500_000
    print(f"TMAX {TMAX}, expiry E={E}; {len(ROWS)} rows", flush=True)
    for name, flags, g, lag, mode in ROWS:
        if only and only not in name:
            continue
        st = {}
        n, f = search(flags, lag=lag, grace=g, stats=st, cap=cap, mode=mode)
        print(f"== {name}; grace {g}, lag {'any older state' if lag is None else lag}: {n} states, {verdict(f)}; "
              f"h gone in {st['gone']} states, only a tombstone while a reading names it in {st['unavailable']}", flush=True)
        for k, t in f.items():
            if k != "UNFINISHED":
                if os.environ.get("STALE_STATES"):
                    show(flags, lag, t, grace=g, mode=mode)
                else:
                    tt = 0
                    for _, step in t:
                        if step == "tick":
                            tt += 1
                        else:
                            print(f"     t={tt}  {text(step)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
