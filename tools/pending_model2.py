#!/usr/bin/env python
"""The pending model with two objects and two paths (GLM-5.4, round 16, Part 4 item 5; adopted, DESIGN_REVIEW_TRIAGE_R16.md J32).  ``tools/pending_model.py`` has one object and
one entry; three rules of the final (``per-entry``, ``entry-level``, and ``undo-pend`` once the undo may start late) can be switched off only here.

A port of ``pending_model`` to a world with **two objects and three entries**: L0 names ``h`` at ``d/x`` and at ``e``, and ``g`` at ``d/y``.
A delete record R (path ``d``) hides ``d/x`` and ``d/y``; a second record R2 (path ``e``) hides ``e`` and the person may write it at any
moment.  A put P relies on ``h`` (deduplication).  ``undo d`` proves each object its record hides (or rescues it from a tombstone) and writes
one undo record whose paths are the ones it proved.  A housekeeper has the final's shape (run file, read, tombstone, re-read, rename back).
A reduction ``canon`` is ported too (prune, rank serials, cut ages, drop a keep-seeing stutter).

Flags not in ``pending_model`` (the rules the one-object world cannot switch off):
  two-objects  g exists at d/y (without it, and without ``second-path``, the world is pending_model's: one object, one entry)
  second-path  e -> h exists, with R2 (the same bytes under two names: "a second path can only delay a free")
  per-entry    the keep set is taken over entries (layer, path): an object is a candidate only when EVERY entry naming it is hidden and past
               its free-after (without it: when ANY entry is: the object-level reading)
  entry-level  an undo record cancels R only for the paths the undo proved (without it: ``all``, after proving one path)
  late-undo    ``undo`` may start after free-after (pending_model's undo starts only before it), so the presence check is not carried by
               ``keep-deleted`` (round 15, H20: "F10 - undo-pend is SAFE because the model has one object")
Predicates: LOSS (a reading names an object of which no copy is left), EARLY (gone while an entry is inside its record's wait), SILENT, USILENT
(the undo finished and a path it proved is still hidden), SHORTGRACE.

    python tools/pending_model2.py TMAX E G WAIT FLAG,FLAG      # reduced
"""
from __future__ import annotations

import sys
from collections import deque

E, G, WAIT, SKEWK, MARGIN = 1, 2, 3, 1, 1
TMAX = 3
H, GO = "h", "g"
ALL = "all"
NAMES = ("now", "present", "tombs", "rec", "rec2", "canc", "pend", "ph", "dl", "lay", "h1", "u", "tc", "sg")
FINAL = ("lost", "split-layer", "layer-valid", "lost-layer", "layer-rb", "undo-pend", "undo-record", "lost-undo", "undo-rb", "entry-level",
         "keep-deleted", "rescue-now", "hkrun", "margin", "rm-unreadable", "skew", "per-entry", "two-objects", "second-path", "late-undo")


def paths_of(v):
    out = {"d/x": ("R", H)}
    if "two-objects" in v:
        out["d/y"] = ("R", GO)
    if "second-path" in v:
        out["e"] = ("R2", H)
    return out


def init(scn):
    return dict(now=0, present=frozenset({H, GO}), tombs=frozenset(), rec={"old": -WAIT, "new": None, "r1": 1 - WAIT, "r2": 2 - WAIT}[scn], rec2=None,
                canc=frozenset(), pend=frozenset(), ph="start", dl=None, lay=0, h1=None, u=None, tc=0, sg=False)


def key(s):
    return tuple(s[n] for n in NAMES)


def rec_time(s, world, p):
    return s["rec"] if world[p][0] == "R" else s["rec2"]


def hidden(s, world, p):
    if rec_time(s, world, p) is None:
        return False
    if world[p][0] == "R":
        for paths in s["canc"]:
            if paths == ALL or p in paths:
                return False
    return True


def visible_objects(s, v):
    world = paths_of(v)
    out = {o for p, (_, o) in world.items() if not hidden(s, world, p)}
    if s["lay"] == 2:
        out.add(H)
    return out


def gone(s, o):
    return o not in s["present"] and not any(t[0] == o for t in s["tombs"])


def violations(s, scn, v):
    out, vis, world = [], visible_objects(s, v), paths_of(v)
    for o in (H, GO):
        if not gone(s, o):
            continue
        if o in vis:
            out.append("LOSS")
        if any(s["now"] < rec_time(s, world, p) + WAIT for p, (_, ob) in world.items() if ob == o and rec_time(s, world, p) is not None):
            out.append("EARLY")
    if s["ph"] == "done" and s["lay"] != 2:
        out.append("SILENT")
    if isinstance(s["u"], tuple) and s["u"][0] == "done" and any(hidden(s, world, p) for p in s["u"][1]):
        out.append("USILENT")
    if s["sg"]:
        out.append("SHORTGRACE")
    return sorted(set(out))


def unreadable(pend):
    return any(not ok for _, _, ok, _, _ in pend)


def keepc(s, v, hn):
    """``(keep, candidates)`` at housekeeping time ``hn``."""
    M = MARGIN if "margin" in v else 0
    world = paths_of(v)
    keep, cand = set(), set()
    for o in ({H, GO} if "two-objects" in v else {H}):
        ps = [p for p, (_, ob) in world.items() if ob == o]
        hid = [p for p in ps if hidden(s, world, p)]
        past = [p for p in hid if hn >= rec_time(s, world, p) + WAIT]
        if "per-entry" in v:
            c = len(hid) == len(ps) and len(past) == len(ps)     # every entry hidden and past its free-after
            k = len(hid) < len(ps)                               # ... and one live entry keeps the object
        else:
            c = bool(past)                                        # object level: one hidden entry past its wait frees the object, whatever else names it
            k = False
        c = c or any(ok and o in objs and hn - M > tt + ttl for _, tt, ok, ttl, objs in s["pend"])   # an expired pending file names it
        if "keep-deleted" in v and len(past) < len(hid):
            k = True                                             # a hiding record still inside its wait
        if any(ok and o in objs and hn - M <= tt + ttl for _, tt, ok, ttl, objs in s["pend"]):
            k = True
        if o == H and s["lay"] == 2:                             # the put's counted layer names h (pending_model's kL: s[7] == 2)
            k = True
        if k:
            keep.add(o)
        elif c:
            cand.add(o)                                          # neither: inside its wait with nothing that keeps it (pending_model's limbo)
    return frozenset(keep), frozenset(cand)


def steps(s, scn, v):
    world = paths_of(v)

    def S(**k):
        d = dict(s)
        d.update(k)
        return d

    now, present, tombs, rec, rec2, canc, pend, ph, dl, lay, h1, u, tc, sg = (s[n] for n in NAMES)
    if now < TMAX:
        yield "tick", S(now=now + 1)
    # --- the put: relies on h ---
    if ph in ("start", "renew"):
        for ok in (True, False):
            yield f"P writes pending{'' if ok else ' (unreadable)'}", S(pend=pend | {("P", now, ok, E, (H,))}, ph=("rb" if ph == "start" else "rrb", now, ok, E))
        if "lost" in v:
            yield "P writes pending (reported ok, LOST)", S(ph=("rb" if ph == "start" else "rrb", now, "lost", E))
    if isinstance(ph, tuple) and ph[0] != "Lq":
        kind, t, ok, ttl = ph
        lost_trusted = False
        if ok == "lost" and "noRB" in v:
            ok, lost_trusted = True, True
        if ok == "lost":
            yield "P reads back: not there, writes again", S(ph="start" if kind == "rb" else "renew")
        elif not ok:
            if "rm-unreadable" in v:
                yield "P reads back: unreadable, deletes it, writes again", S(ph="start" if kind == "rb" else "renew", pend=pend - {("P", t, False, ttl, (H,))})
            else:
                yield "P reads back: unreadable, writes again", S(ph="start" if kind == "rb" else "renew")
        else:
            drop = frozenset(x for x in pend if x[0] == "P" and x[1] < t)
            ndl = max(dl, t + ttl) if ("ttlmax" in v and dl is not None) else t + ttl
            if lost_trusted and kind == "rb":
                yield "P trusts its lost pending, checks presence" + ("" if H in present else ", uploads"), S(present=present | {H}, dl=t + ttl, ph="ok")
            elif lost_trusted:
                yield "P trusts its lost renewal", S(dl=ndl, ph="ok")
            elif kind == "rb":
                yield "P reads back, checks presence" + ("" if H in present else ", uploads"), S(present=present | {H}, dl=t + ttl, ph="ok", pend=pend - drop)
            elif "draft7" in v or t <= dl:
                yield "P renewal read back", S(dl=ndl, ph="ok", pend=pend - drop)
            else:
                yield "P renewal late: rechecks" + ("" if H in present else ", uploads"), S(present=present | {H}, dl=t + ttl, ph="ok", pend=pend - drop)
    if ph == "ok":
        if now <= dl:
            if "split-layer" in v:
                yield "P checks its deadline: ok", S(ph="chk")
            else:
                yield "P writes layer (before expiry)", S(lay=2, ph="L")
            yield "P renews", S(ph="renew")
        else:
            yield "P past expiry: a new pending, then a recheck", S(ph="start")
    if ph == "chk":
        stamps = {now} | ({now - SKEWK} if "skew" in v else set())
        if any(st <= dl for st in stamps):
            yield "P writes layer (listed in time" + (", STAMPED BACK" if now > dl else "") + ")", S(lay=2, ph="L")
            if "lost-layer" in v:
                yield "P writes layer (reported ok, LOST)", S(ph=("Lq", dl) if "layer-rb" in v else "L")
        if any(st > dl for st in stamps):
            if "layer-valid" in v:
                yield "P writes layer (listed LATE: ignored by readers); P starts again", S(lay=max(lay, 1), ph="start")
            else:
                yield "P writes layer (listed LATE: counts)", S(lay=2, ph="late")
    if isinstance(ph, tuple) and ph[0] == "Lq":
        yield "P lists its layer: absent, back to the deadline check", S(ph="ok")
    if ph == "late":
        yield "P sees its layer late, rechecks h" + ("" if H in present else ": absent, uploads"), S(present=present | {H}, ph="L")
    if ph == "L" and any(o == "P" for o, *_ in pend):
        yield "P deletes its pending", S(pend=frozenset(x for x in pend if x[0] != "P"), ph="done")
    # --- the person ---
    if scn == "new" and rec is None and s["u"] is None:       # as in pending_model: no delete once an undo has started (a delete after "back" is HOLLOW-RACE, by design: round 17, GLM)
        yield "person deletes d (R written)", S(rec=now)
    if rec2 is None and "e" in world:
        yield "person deletes e (R2 written)", S(rec2=now)
    # --- the undo of d ---
    nou = frozenset(x for x in pend if x[0] != "U")
    objs = tuple(o for o in (H, GO) if o in {ob for p, (r, ob) in world.items() if r == "R"})
    rpaths = frozenset(p for p, (r, _) in world.items() if r == "R")
    if rec is not None and scn != "old" and u is None and (now < rec + WAIT or "late-undo" in v):
        if "undo-pend" in v:
            yield "undo writes pending naming " + ",".join(objs) + " (read back)", S(u=("p", now, frozenset(), frozenset()), pend=pend | {("U", now, True, E, objs)})
        else:
            yield "undo removes R", S(rec=None, u=("done", rpaths))
    if isinstance(u, tuple) and u[0] == "p":
        _, t, decided, proven = u
        rest = [o for o in objs if o not in decided]
        if rest:
            o = rest[0]
            mine = sorted((tb for tb in tombs if tb[0] == o), key=lambda x: x[2])
            if o in present:
                yield f"undo: {o} present", S(u=("p", t, decided | {o}, proven | {o}))
            elif mine:
                yield f"undo renames {o}'s tombstone back", S(present=present | {o}, tombs=tombs - {mine[-1]}, u=("p", t, decided | {o}, proven | {o}))
            else:
                yield f"undo: {o} gone (not proved)", S(u=("p", t, decided | {o}, proven))
        elif proven:
            yield "undo proved " + ",".join(sorted(proven)) + ("" if len(proven) == len(objs) else " (partial)"), S(u=("ok", t, proven))
        else:
            yield "undo refuses: bytes gone", S(u="refused", pend=nou)
    if isinstance(u, tuple) and u[0] == "ok":
        _, t, proven = u
        if "undo-record" in v:
            if now <= t + E:
                if "entry-level" in v and len(proven) < len(objs):
                    pset = frozenset(p for p in rpaths if world[p][1] in proven)
                else:
                    pset = ALL
                yield "undo writes its undo record (listed in time: R cancelled for " + ("all" if pset == ALL else ",".join(sorted(pset))) + ")", S(canc=canc | {pset}, u=("L", proven))
                if "lost-undo" in v:
                    yield "undo writes its undo record (reported ok, LOST)", S(u=("uq", t, proven) if "undo-rb" in v else ("L", proven))
            else:
                yield "undo writes its undo record (listed LATE: ignored); new pending", S(u=("p", now, frozenset(), frozenset()), pend=nou | {("U", now, True, E, objs)})
        elif now <= t + E:
            yield "undo removes R (before its pending expires)", S(rec=None, u=("L", proven))
        else:
            yield "undo past expiry: new pending", S(u=("p", now, frozenset(), frozenset()), pend=nou | {("U", now, True, E, objs)})
    if isinstance(u, tuple) and u[0] == "uq":
        yield "undo lists its record: absent, writes again", S(u=("ok", u[1], u[2]))
    if isinstance(u, tuple) and u[0] == "L":
        yield "undo deletes its pending", S(u=("done", frozenset(p for p in rpaths if world[p][1] in u[1])), pend=nou)
    # --- the housekeeper (tomb-first) ---
    M = MARGIN if "margin" in v else 0
    if h1 is None:
        if "hkrun" in v:
            yield "H1 writes its run file (its now: %d)" % now, S(h1=("W", now, now))
            return
        if unreadable(pend):
            return
        k, c = keepc(s, v, now)
        yield f"H1 reads (keep={sorted(k)}, cand={sorted(c)})", S(h1=("T", now, k, c, tombs, frozenset(x for x in pend if now - M > x[1] + x[3]), now, frozenset()))
        return
    if h1[0] == "W":
        if unreadable(pend):
            return
        hn = h1[1]
        k, c = keepc(s, v, hn)
        yield f"H1 reads (keep={sorted(k)}, cand={sorted(c)})", S(h1=("T", hn, k, c, tombs, frozenset(x for x in pend if hn - M > x[1] + x[3]), h1[2], frozenset()))
        return
    if h1[0] == "T":
        _, rt, k, c, seen, ex, t0, made = h1
        todo = sorted(o for o in c if o in present)
        if todo:
            new = frozenset((o, now, tc + i, now) for i, o in enumerate(todo))
            yield "H1 tombstones " + ",".join(todo), S(present=present - set(todo), tombs=tombs | new, tc=tc + len(todo),
                                                       h1=("RR", rt, k, c, seen | new, ex, t0, made | new))
        else:
            yield "H1 tombstones nothing", S(h1=("RR", rt, k, c, seen, ex, t0, made))
        return
    if h1[0] == "RR":
        _, rt, k, c, seen, ex, t0, made = h1
        if unreadable(pend):
            return
        k2, c2 = keepc(s, v, rt)
        yield f"H1 re-reads (keep={sorted(k2)})", S(h1=("A", rt, k | k2, c & c2, seen, ex & pend, t0, made))
        return
    if h1[0] == "A":
        _, rt, k, c, seen, ex, t0, made = h1
        mine = seen & tombs
        old = {t for t in mine if rt - t[1] >= G}
        pres, tb, nsg = set(present), set(tombs), sg
        for o in sorted({t[0] for t in mine}):
            mo = {t for t in mine if t[0] == o}
            if o in k:
                back = mo if "rescue-now" in v else {t for t in mo if t in old}
                if back:
                    pres.add(o)
                    tb -= back
            else:
                dying = {t for t in mo if t in old}
                tb -= dying
                nsg = nsg or any(now - t[3] < G for t in dying)
        yield "H1 acts", S(present=frozenset(pres), tombs=frozenset(tb), pend=pend - ex, h1=None, sg=nsg)


def canon(s, v):
    """The port of ``pending_model.canon``: prune what a snapshot saw and is gone, rank the serials, cut the ages, drop a keep-seeing stutter."""
    now, tombs, h1 = s["now"], s["tombs"], s["h1"]
    seen = frozenset(x for x in h1[4] if x in tombs) if h1 is not None and h1[0] in ("T", "RR", "A") else frozenset()
    live = sorted({x[2] for x in tombs} | {x[2] for x in seen})
    rank = {old: new for new, old in enumerate(live)}
    low = min([now] + ([h1[1]] if h1 is not None else []))

    def cut(x):
        return (x[0], max(x[1], low - G) if low - x[1] >= G else x[1], rank[x[2]], max(x[3], now - G) if now - x[3] >= G else x[3])

    tombs = frozenset(cut(x) for x in tombs)
    if h1 is not None and h1[0] == "W":
        h1 = ("W", h1[1], 0)
    elif h1 is not None:
        made = frozenset(cut(x) for x in h1[7] if x in tombs)
        seen = frozenset(cut(x) for x in seen)
        if not h1[3] and not seen and not h1[5] and not unreadable(s["pend"]):      # nothing left to do (and not blocked on an unreadable file: round 17, Gemini)
            h1 = None
        else:
            h1 = (h1[0], h1[1], h1[2], h1[3], seen, h1[5], h1[6], made)
    d = dict(s, tombs=tombs, h1=h1, tc=len(live))
    return key(d)


def search(v, scn, cap=4_000_000, reduce=False, stats=None):
    v = frozenset(v)
    start = init(scn)
    seen, q, found, gone_n = {}, deque(), {}, 0

    def k(s):
        return canon(s, v) if reduce else key(s)

    seen[k(start)] = None
    q.append(start)
    while q:
        if len(seen) > cap:
            found["UNFINISHED"] = []
            break
        s = q.popleft()
        ks = k(s)
        if any(gone(s, o) for o in (H, GO)):
            gone_n += 1
        for kind in violations(s, scn, v):
            if kind not in found:
                trail, x = [], ks
                while seen[x] is not None:
                    x, step = seen[x]
                    trail.append(step)
                found[kind] = trail[::-1]
        for step, n in steps(s, scn, v):
            kn = k(n)
            if kn not in seen:
                seen[kn] = (ks, step)
                q.append(n)
    if stats is not None:
        stats["gone"] = gone_n
    return len(seen), found


def run(flags, scn, tmax=None, consts=None, stats=None, cap=4_000_000, reduce=False):
    keys = ("TMAX", "E", "G", "WAIT", "SKEWK", "MARGIN")
    old = {k: globals()[k] for k in keys}
    if tmax is not None:
        globals()["TMAX"] = tmax
    for k, val in (consts or {}).items():
        globals()[k] = val
    try:
        return search(flags, scn, cap, reduce, stats)
    finally:
        globals().update(old)


def verdict(found):
    return ", ".join(f"{k} in {len(t)} steps" if k != "UNFINISHED" else "UNFINISHED (state cap: not a proof)" for k, t in sorted(found.items())) or "SAFE"


def replay(v, scn, trail):
    s = init(scn)
    for i, step in enumerate(trail):
        nxt = [n for lab, n in steps(s, scn, frozenset(v)) if lab == step]
        if len(nxt) != 1:
            return f"NOT ENABLED at row {i}: {step!r}"
        s = nxt[0]
    return "ends in " + ", ".join(violations(s, scn, frozenset(v))) or "no violation at the end"


if __name__ == "__main__" and len(sys.argv) > 5:
    E, G, WAIT = int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
    flags = frozenset(x for x in sys.argv[5].split(",") if x)
    for scn in ("old", "r1", "new"):
        st = {}
        n, f = run(flags, scn, int(sys.argv[1]), stats=st, reduce=True)
        print(f"== {sorted(flags)}, R {scn}: {n} states, {verdict(f)}; gone {st['gone']}")
        for k, t in sorted(f.items()):
            if k != "UNFINISHED":
                print(f"   {k}: {t}")
