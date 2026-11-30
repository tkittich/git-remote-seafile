#!/usr/bin/env python3
"""Delete records and undo records with two machines and nested paths and a **long put** (BLOB_FOR_A_PERSON.md draft 11, sections 3 and 7; Opus, round 15; the two-step put
and the per-entry window are GLM-5.4's, round 17, adopted; ``RELIST`` is the undo's re-list of Gemini's round 17 loss, D29).

**Draft 11 is NOTHING="never" (every delete writes its record) and OBJS="entry" (entry-level undo records).**

Stdlib only.  tools/records_model.py has one path, every event atomic and one machine at a time, and its ``delete`` always writes a record
(its docstring says "a delete of a path that is already hidden writes nothing", its code does not).  This model splits ``delete`` and ``undo``
into their real steps (a listing, then a write) on two machines, and has a folder ``d`` with two files, so that a delete of ``d`` and a delete
of ``d/x`` can overlap.

World: L0 (seq 0) is complete for d: d/x -> h1, d/y -> h2.  ``put x`` (atomic) lands L2: d/x -> h3, partial, newer than every record listed
before it.  Commands (each at most once; a machine runs one at a time; housekeeping is eager and atomic after every step):
  dA:d dA:x dB:d     machine A deletes d or d/x, machine B deletes d.  Step 1 lists; step 2 writes one record (or, under NOTHING, writes
                     nothing when an unexpired record naming the path or a folder above it is listed) and prints the path's undo date
  uA:d uA:x uB:d     ``undo PATH``.  Step 1 lists, writes its pending file (naming the objects it brings back: kept from now on), checks the
                     undo date (refuses at or after it: a message) and that every object is stored (else refuses: "bytes gone"); step 2
                     writes one undo record per delete record it named (records listed at step 1 only: draft 10) and says "back"
Rules:
  NOTHING  "any": draft 10 ("a delete of a path that an unexpired record already hides writes nothing and prints that record's date");
           "same": only when the hiding record names the same path (round 15's proposal);  "never": every delete writes its record
  NAMES    "exact": ``undo PATH`` cancels the records naming PATH (draft 10's words);  "under": also the records naming a path under PATH
  OBJS     what an undo's pending file names and checks: "delta": the objects that become visible given the other records as listed
           (one reading of "every object it brings back"); "strict": every object its records hide, all present or it refuses (the other
           reading); "entry": every object its records hide is protected and checked, and the undo record cancels its delete record only
           for the files whose bytes it proved (round 15's proposal: the rest is named, never brought back)
  DATE     "anc": a path's undo date is the earliest free-after among the live records naming it or a folder above it;  "any": also the
           records naming a path under it (the other reading of "the records that hide it")
Predicates:
  LOSS     the view names a freed object
  EARLY    before a date a delete printed, an object that delete removed from the view is freed
  HOLLOW   ``undo`` said "back" and a path under PATH is still hidden by a live record: -ANC by a delete of a folder above PATH (which
           ``undo PATH`` does not name), -RACE by a delete of PATH written after the undo listed (by design; the undo should say so)
  BROKEN   ``undo PATH`` refused although it started before the undo date the latest delete of PATH printed
  VOID     a delete said "deleted" (with a date), no ``undo`` was typed after it, and what it removed from the view is visible again
  REVIVE   (information) ``undo d`` brought back d/x although a ``delete d/x`` of its own said "deleted" and no undo of d/x was typed

    python tools/records_nested_model.py
"""
from __future__ import annotations

import sys
from collections import deque

WAIT, T = 3, 6
LAYER0 = {"x": "h1", "y": "h2"}            # d/x, d/y
PATH = {"d": ("x", "y"), "x": ("x",)}      # the paths a command names: d, or d/x
MACHINE = {"dA:d": "A", "dA:x": "A", "uA:d": "A", "uA:x": "A", "dB:d": "B", "uB:d": "B", "put1:x": None, "put2:x": None}


def anc(rpath, p):          # a record naming rpath hides path p (a file name x or y) if rpath is d, or rpath is p
    return rpath == "d" or rpath == p


def run(NOTHING="any", NAMES="exact", DATE="anc", cmds=None, OBJS="delta", WINDOW="record", RELIST=False, SPLIT=False, LAZY=False, UDL=None, STALL=False, DSTALE=False, DWIT=False, UNDER=False, NOPEND=False, NPMARGIN=1, DRETRY=False):
    """``RELIST``: False, True or "freed" (the undo skips a file whose hidden object is freed at the re-list: D29 as shipped), "strict" (also a file whose hidden layer was not in
    the undo's step-1 listing, decided by **identity**: round 18, GLM G2).  ``SPLIT``: the re-list and the record are two steps in one instant (no tick between), as the
    requests are.  ``LAZY``: housekeeping is a move of its own, not eager after every step.

    Round 20 (D82, Opus): ``DSTALE``: a ``delete`` takes its ``seq`` from the listing of its first step, and that listing may miss a layer that has landed (a lagging read): the record
    is then not newer than the layer and hides nothing (VOID).  ``DWIT``: after the record is written the delete lists ``layers/`` through a proved root; a landed layer at or above
    the record's ``seq`` means the record hid nothing, and the delete says so instead of printing a date.  ``UNDER``: ``undo d/x`` may cancel a record that names the folder ``d``
    above it, **for the files under d/x only** (the format allows an undo record's ``paths`` below the record's path); the rest of the folder stays hidden.

    Round 21 (D102, Opus): ``NOPEND``: the undo writes **no pending file** (it keeps nothing), checks **no presence** and does no re-list; its record for delete record ``r`` counts
    only if listed at or before ``r.t + WAIT - NPMARGIN`` (the record's own free-after, less the drift, which is 1 tick here: housekeeping frees at ``>= r.t + WAIT``).  The keep set
    already keeps every object a record hides until then, so an undo that lands in time has nothing to protect.  With ``NPMARGIN=0`` (no drift margin) it loses: the margin is the
    rule.  ``DRETRY`` (D109): instead of printing no date when a landed layer is at or above the record's ``seq`` (``DWIT``), the delete **claims again from the root that showed the
    record and writes a second record** (once; the first is harmless, it hides what the second hides and the earliest listed time is the date printed).  ``UNHID-INFO`` is set when an undo record changes the view (the row is not vacuous)."""
    cmds = cmds or tuple(MACHINE)
    # state: now, recs (tuple of (rid, path, seq, t, cancelled)), l2 (seq or None), freed (frozenset), busy (tuple of (cmd, snap) per running
    #        command), done (frozenset of cmds), promises (tuple of (cmd, date, frozenset of objects removed, t_done)), events (tuple of
    #        (kind, cmd, t)), flags (frozenset of predicate names hit), kept (frozenset of objects an undo in flight keeps)
    start = (0, (), None, frozenset(), (), frozenset(), (), frozenset(), frozenset(), frozenset())
    found = {}

    def layers(recs, l2):                  # an entry is (seq, layer, file, object, the layer's listed time); l2 = (seq, listed time or None while in flight)
        out = [(0, "L0", f, o, -99) for f, o in LAYER0.items()]
        if l2 is not None and l2[1] is not None:
            out.append((l2[0], "L2", "x", "h3", l2[1]))
        return out

    def live(recs):
        return [r for r in recs if set(PATH[r[1]]) - r[4]]          # r[4]: the files it is cancelled for (an undo per entry)

    def hidden(e, recs):                    # entry (seq, layer, file, obj) is hidden by a live record newer than its layer, naming it or d
        return [r for r in recs if r[2] > e[0] and anc(r[1], e[2]) and e[2] not in r[4]]

    def view(recs, l2):
        out = {}
        for f in ("x", "y"):
            cov = [e for e in layers(recs, l2) if e[2] == f and not hidden(e, recs)]
            if cov:
                out[f] = max(cov)[3]
        return out

    def keep(recs, l2, now, kept):
        k = set(kept)
        for e in layers(recs, l2):
            if not any(now >= (max(r[3], e[4]) if WINDOW == "entry" else r[3]) + WAIT for r in hidden(e, recs)):
                k.add(e[3])
        return k

    def undo_date(path, recs):
        rs = [r for r in live(recs) if r[1] == path or r[1] == "d" or (DATE == "any" and path == "d" and r[1] == "x")]
        return min((r[3] + WAIT for r in rs), default=None)

    def names(path, recs):
        return [r for r in live(recs) if r[1] == path or (NAMES == "under" and path == "d" and r[1] == "x") or (UNDER and path == "x" and r[1] == "d" and "x" not in r[4])]

    def mine(r, e, path):                  # an entry this undo is about: under UNDER only the files under its own path
        return not UNDER or e[2] in PATH[path]

    def hk(st):
        now, recs, l2, freed, busy, done, prom, ev, flags, kept = st
        k = keep(recs, l2, now, kept)
        allobj = {e[3] for e in layers(recs, l2)}
        return (now, recs, l2, freed | frozenset(allobj - k), busy, done, prom, ev, flags, kept)

    def check(st):
        now, recs, l2, freed, busy, done, prom, ev, flags, kept = st
        f = set(flags)
        v = view(recs, l2)
        if any(o in freed for o in v.values()):
            f.add("LOSS")
        if l2 is not None and l2[1] is not None and "h3" in freed and now < l2[1] + WAIT:
            f.add("NOWINDOW")              # the put's own object is freed before the put had an undo window (J16)
        for cmd, date, objs, td, mx in prom:
            if date is not None and now < date and objs & freed:
                f.add("EARLY")
        ents = {f_: max(e for e in layers(recs, l2) if e[2] == f_ and not hidden(e, recs)) for f_ in v}
        for cmd, date, objs, td, mx in prom:      # VOID: a file under the deleted path is visible from a layer that existed when the delete
            pth = cmd.split(":")[1]               # said "deleted", and no undo was typed after it
            if date is not None and not td and any(ents[f_][0] <= mx for f_ in PATH[pth] if f_ in ents):
                f.add("VOID")
        return f

    def step(st, who):
        now, recs, l2, freed, busy, done, prom, ev, flags, kept = st
        busyd = dict(busy)
        if who == "tick":
            return (now + 1, recs, l2, freed, busy, done, prom, ev, flags, kept)
        if who == "hk":
            return hk(st)
        if who == "put1:x":                 # claim: the pending file lists the seq, so every later record is newer than the layer
            seq = max([r[2] for r in recs] + [0, l2[0] if l2 is not None else 0]) + 1
            return (now, recs, (seq, None), freed, busy, done | {who}, prom, ev, flags, kept)
        if who == "put2:x":                 # land: listed at this instant
            return (now, recs, (l2[0], now), freed, busy, done | {who}, prom, ev, flags, kept)
        path = who.split(":")[1]
        if who not in busyd:                 # step 1
            if who[0] == "d":
                def hides_now(f_):
                    newest = max(e for e in layers(recs, l2) if e[2] == f_)
                    return [r for r in hidden(newest, recs) if (r[1] == path or (NOTHING == "any" and r[1] == "d")) and now < r[3] + WAIT]
                already = NOTHING != "never" and all(hides_now(f_) for f_ in PATH[path])
                vis = view(recs, l2)
                removed = frozenset(vis[f] for f in PATH[path] if f in vis)
                base = max([r[2] for r in recs] + [0, l2[0] if l2 is not None and not (DSTALE and l2[1] is not None) else 0])
                snap = ("d", bool(already), removed, base)
            else:
                ev = ev | {path}
                prom = tuple((c, d_, o, True, m) for c, d_, o, _, m in prom)    # an undo was typed after each delete so far
                nm = names(path, recs)
                d = undo_date(path, recs)
                last = [p for p in prom if p[0].endswith(":" + path)]
                promised = max((p[1] for p in last if p[1] is not None), default=None)
                refuse = None
                if not nm or d is None or now >= d:
                    refuse = "date"
                ids = {r[0] for r in nm}
                after = tuple((r[0], r[1], r[2], r[3], frozenset(PATH[r[1]])) if r[0] in ids else r for r in recs)
                if OBJS == "delta":                 # what becomes visible, given the other records as listed
                    objs = frozenset(view(after, l2).values()) - frozenset(view(recs, l2).values())
                else:                               # every object its records hide, whatever other records do
                    objs = frozenset(e[3] for r in nm for e in layers(recs, l2) if r in hidden(e, recs) and mine(r, e, path))
                gone_files = frozenset(e[2] for r in nm for e in layers(recs, l2) if r in hidden(e, recs) and e[3] in freed and mine(r, e, path))
                if NOPEND:
                    objs, gone_files = frozenset(), frozenset()
                if refuse is None and not NOPEND and objs & freed and (OBJS != "entry" or gone_files >= frozenset(f_ for r in nm for f_ in PATH[r[1]] if not UNDER or f_ in PATH[path])):
                    refuse = "gone"
                if refuse:
                    f = set(flags)
                    if promised is not None and now < promised and last and nm:      # round 18: a second undo of a path the first brought back has nothing to undo: not BROKEN
                        f.add("BROKEN")
                    return (now, recs, l2, freed, busy, done | {who}, prom, ev, frozenset(f), kept)
                snap = ("u", tuple(r[0] for r in nm), objs - freed, gone_files if OBJS == "entry" else frozenset(), frozenset(e[1] for e in layers(recs, l2)), now)
                kept = kept | objs
            return (now, recs, l2, freed, tuple(sorted(busy + ((who, snap),))), done, prom, ev, flags, kept)
        snap = busyd[who]
        rest = tuple(x for x in busy if x[0] != who)
        if snap[0] == "d":                    # step 2 of a delete
            _, already, removed, base = snap
            if already:
                cur = [r for r in live(recs) if r[1] == path or r[1] == "d"]
                date = min((r[3] + WAIT for r in cur), default=None)
                nrecs = recs
            else:
                rid = len(recs)
                seq = (base if DSTALE else max([r[2] for r in recs] + [0, l2[0] if l2 is not None else 0])) + 1
                nrecs = recs + ((rid, path, seq, now, frozenset()),)
                date = undo_date(path, nrecs)
                if DRETRY and l2 is not None and l2[1] is not None and l2[0] >= seq:
                    nrecs = nrecs + ((rid + 1, path, l2[0] + 1, now, frozenset()),)
                    date = undo_date(path, nrecs)
                elif DWIT and l2 is not None and l2[1] is not None and l2[0] >= seq:
                    date = None                         # a landed layer is not older than the record: it hides nothing, and the delete says so (no date, no promise)
            mx = max([0, l2[0] if l2 is not None and l2[1] is not None else 0])
            return (now, nrecs, l2, freed, rest, done | {who}, prom + ((who, date, removed, False, mx),), ev, flags, kept)
        _, rids, objs, skip, seen_layers, t1 = snap
        if UDL is not None and now > t1 + UDL:   # listed after the undo's expires: the record counts for nobody and the undo ends (R20 Opus)
            nk = frozenset()
            for c, sn in rest:
                if sn[0] in ("u", "u2"):
                    nk |= sn[2]
            return (now, recs, l2, freed, rest, done | {who}, prom, ev, flags, nk)   # step 2 of an undo: one undo record per named record (for the files whose bytes it proved)

        def relist(skip_):                    # D29 (round 17, Gemini): the undo lists ``layers/`` again and rechecks every object its records hide, including layers landed since
            return skip_ | frozenset(e[2] for r in recs if r[0] in rids for e in layers(recs, l2)
                                     if r in hidden(e, recs) and mine(r, e, path) and (e[3] in freed or (RELIST == "strict" and e[1] not in seen_layers)))

        if NOPEND:                            # each undo record counts only if listed by its own record's free-after (less the drift); a late one is not counted
            rids = tuple(r[0] for r in recs if r[0] in rids and now <= r[3] + WAIT - NPMARGIN)
        if snap[0] == "u" and RELIST and SPLIT:   # the re-list is a step of its own, the record the next one, in one instant (no tick between them)
            return (now, recs, l2, freed, tuple(sorted(rest + ((who, ("u2", rids, objs, relist(skip), seen_layers, t1)),))), done, prom, ev, flags, kept)
        if snap[0] == "u" and RELIST:
            skip = relist(skip)
        nrecs = tuple((r[0], r[1], r[2], r[3], r[4] | ((frozenset(PATH[r[1]]) & frozenset(PATH[path]) if UNDER else frozenset(PATH[r[1]])) - skip)) if r[0] in rids else r for r in recs)
        f = set(flags)
        pf = PATH[path]
        vw = view(nrecs, l2)
        for f_ in pf:                         # "back", and a file under PATH is still hidden
            newest = max(e for e in layers(nrecs, l2) if e[2] == f_)
            hs = hidden(newest, nrecs)
            if f_ in vw or f_ in skip or not hs:
                continue                      # visible, or named by the undo as not restorable (OBJS "entry")
            if any(r[1] == "d" and path == "x" for r in hs):
                f.add("HOLLOW-ANC")           # hidden by a delete of a folder above PATH, which ``undo PATH`` does not name
            else:
                f.add("HOLLOW-RACE")          # a delete of PATH listed after the undo's pending file (by design: the later delete wins)
        # REVIVE: undo d brings back x while a delete of x said deleted and no undo of x was typed
        if path == "d" and "x" in view(nrecs, l2) and "x" not in view(recs, l2) and "x" not in ev:
            ex_ = max(e for e in layers(nrecs, l2) if e[2] == "x" and not hidden(e, nrecs))
            if any(p[0].endswith(":x") and ex_[0] <= p[4] for p in prom):
                f.add("REVIVE")
        if view(nrecs, l2) != view(recs, l2):
            f.add("UNHID-INFO")               # the undo record brought something back (the row is not vacuous)
        nkept = frozenset()                   # its pending file is deleted (another undo in flight keeps its own: rebuilt below)
        for c, sn in rest:
            if sn[0] in ("u", "u2"):
                nkept |= sn[2]
        return (now, nrecs, l2, freed, rest, done | {who}, prom, ev, frozenset(f), nkept)

    seen = {start: None}
    q = deque([start])
    while q:
        st = q.popleft()
        for k in check(st) | st[8]:
            if k not in found:
                trail, x = [], st
                while seen[x] is not None:
                    x, lab = seen[x]
                    trail.append(f"t={x[0]} {lab}")
                found[k] = trail[::-1]
        now, recs, l2, freed, busy, done, prom, ev, flags, kept = st
        moves = []
        if now < T and (STALL or not any(sn[0] == "u2" for _, sn in busy)):
            moves.append("tick")
        if LAZY:
            moves.append("hk")
        running = {MACHINE[c] for c, _ in busy}
        for c in cmds:
            if c in done or (c == "put2:x" and (l2 is None or l2[1] is not None)) or (c == "put1:x" and l2 is not None):
                continue
            if c in dict(busy):
                moves.append(c)
            elif MACHINE[c] is None or MACHINE[c] not in running:
                moves.append(c)
        for mv in moves:
            n = step(st, mv)
            if mv not in ("tick", "hk") and not LAZY:
                n = hk(n)
            if n not in seen:
                seen[n] = (st, mv)
                q.append(n)
    return len(seen), found


SETS = {
    "race: A deletes d, then A undoes d while B deletes d": ("dA:d", "uA:d", "dB:d"),
    "nested: d and d/x deleted, undo d, undo d/x": ("dA:d", "dA:x", "uB:d", "put:x"),
    "nested, undo d/x": ("dA:d", "dA:x", "uA:x", "uB:d"),
}


LONG = {                                     # the shipped sets with a two-step put, and a long put that lands after a delete made while it ran
    "long put: put1 x, A deletes d/x, A undoes d/x, put2 x": ("put1:x", "dA:x", "uA:x", "put2:x"),
    "long put under a folder delete: put1 x, B deletes d, put2 x, A undoes d": ("put1:x", "dB:d", "put2:x", "uA:d"),
    "nested with a two-step put": ("dA:d", "dA:x", "uB:d", "put1:x", "put2:x"),
    "two undos of one path": ("dA:d", "uA:d", "uB:d", "put1:x", "put2:x"),
}


def main(argv):
    sets = {k: tuple(x for c in v for x in (("put1:x", "put2:x") if c == "put:x" else (c,))) for k, v in SETS.items()}
    sets.update(LONG)
    for label0, cmds in sets.items():
        res = {}
        for window in ("record", "entry"):
            n, f = run("never", "exact", "anc", cmds, "entry", window)       # draft 11: every delete writes its record, entry-level undo
            res[window] = (n, f)
            print(f"== {label0} | WINDOW={window}: {n} states: {sorted(f) or 'SAFE'}", flush=True)
        only = {k for k in res["record"][1]} ^ {k for k in res["entry"][1]}
        print(f"   predicates that differ between the two windows: {sorted(only) or 'none'}")
        for k in sorted(only):
            for window in ("record", "entry"):
                if k in res[window][1]:
                    print(f"   {k} under WINDOW={window}: {' | '.join(res[window][1][k])}")
    print("== the undo's re-list as two requests (round 18, GLM G2): housekeeping lazy, re-list and record two steps in one instant, WINDOW=entry")
    for label0, cmds in LONG.items():
        row = {}
        for relist in (False, "freed", "strict"):
            n, f = run("never", "exact", "anc", cmds, "entry", "entry", RELIST=relist, SPLIT=True, LAZY=True)
            row[relist] = sorted(k for k in f if k in ("LOSS", "EARLY", "NOWINDOW")) or ["SAFE"]
        print(f"   {label0}: RELIST off {row[False]} | freed {row['freed']} | strict {row['strict']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
