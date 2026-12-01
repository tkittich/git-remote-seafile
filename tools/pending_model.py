#!/usr/bin/env python3
"""An exhaustive small model of the pending file, ``undo`` and housekeeping (BLOB_FOR_A_PERSON.md draft 11, sections 4 and 7).

Stdlib only.  Grown from the round 11 to 15 review models: Opus (the split steps, the scenarios ``r1``/``r2``, the lost layer and undo record;
round 15: ``hkrun``, ``tomb-first``, ``skew``, ``margin``, ``ttl2``/``ttlmax``, ``rm-unreadable``), GLM-5.4 (the housekeeper's clock, UNAVAILABLE),
Qwen (``tb-run`` and SHORTGRACE), Gemini and Opus (the symmetry reduction), with the constants in the **real order** (expiry < grace < wait) and
every check split from the write it guards.  Each *flag* turns one rule on or off (or one hazard in), so that a rule with no ablation that
loses is a rule nothing checks (the pattern of tools/protocol_model.py and tools/view_model.py).

The world: one object ``h``, named by an old layer L0.  One put P relies on ``h`` (deduplication).  A delete record R hides L0, in one of
four scenarios: "old" (R written long ago, past its ``free-after``), "new" (the person may write R at any moment; an undo may cancel it), and
"r1" / "r2" (R was written before t=0 and is still inside its wait, so that an undo and EARLY can be reached at a short TMAX: in "new"
nothing can be freed before t=5, and a final configuration run there only is **vacuous**).  A housekeeper has 0.11's shape: write its run
file (``hkrun``: its "now" is that listed time), read, **tombstone, then re-read, then rename back at once** what a reading names or delete
the tombstones that a done file proves a grace old (``tomb-first``: the draft's and the code's order), remove expired pending files.  P
writes its pending file (it may come back unreadable, or be lost), reads it back and checks presence (uploads if absent); it may renew; it
writes its layer (which may be lost, or stamped a second early by a stepping server clock: ``skew``); it lists the layer and deletes its
pending file.  An unreadable pending file stops a housekeeper (fail closed) until its put deletes it (``rm-unreadable``).  A tombstone has an
identity (``<sha>.gc-<run>``: an age origin, a serial, the true time it was made).  Times are listed (server) seconds.

**The deadline rule (draft 11, section 4): a deadline is met only by a write whose listed time is at or before it; an act with no listed
time (a delete, a rename) can never meet one; every instant compared is the listed time of a write-once file; and housekeeping treats a
pending file as expired only after ``expires + drift``** (``margin``: a lease's allowance against a server clock that steps back or two nodes
that stamp the store).

Predicates (each reported separately, the shortest trail of each):
  LOSS       the view (P's counted layer, or L0 when R does not hide it) names ``h`` and no copy of ``h`` is left
  EARLY      no copy of ``h`` is left while R is still inside its wait (``undo`` is promised until ``free-after``: section 7)
  SILENT     the put finished (said "stored") and its layer does not count      USILENT   the undo finished (said "back") and R still hides L0
  SHORTGRACE a tombstone was deleted less than a grace after ``h`` left ``blobs/`` (D12's "recoverable by the tool for a week" is shorter)
  Together LOSS and EARLY are the model's form of **KEEP ⊇ READABLE**.  UNAVAILABLE (information): a reading names ``h`` and ``h`` is only in
  a tombstone.  ``stats["gone"]`` counts the states in which ``h`` is gone: a final configuration whose precondition is unreachable proves nothing.

Flags (a configuration is a frozenset of them):
  two-hk         two housekeepers (symmetry-reduced: the pair is kept in one order; ``nosym`` turns the reduction off, to check it is exact)
  split-layer    P's "is my newest pending unexpired?" check and its layer write are two steps; afterwards it reads the layer's listed time
  layer-valid    a layer counts only if listed at or before the ``expires`` of the pending file it names; a late layer is ignored
  lost-layer, layer-rb   the layer write may be lost; layer-rb: the put lists its layer before deleting its pending file
  split-undo     undo's check and its removal of R are two steps (kept for the record)
  undo-record    undo writes a write-once record that cancels R only if listed at or before the undo's ``expires``
  lost-undo, undo-rb   the undo record write may be lost; undo-rb: undo lists its record before it says "back"
  undo-pend      undo is a put: a pending file naming ``h`` (read back), ``h`` present or its tombstone renamed back, else refuse
  undo-server    undo judges its window by the server's time (without it: a clock SK behind: **not a rule**, SAFE either way)
  split-read     a housekeeper's read and re-read are two listings (``pending/`` then ``layers/`` and ``deletes/``); not with tomb-first
  lf             with split-read: ``layers/`` first (the order rule 5 forbids)
  keep-deleted   the keep set holds L0's object while R is inside its wait
  rescue-now     a housekeeper that sees a tombstone a reading names renames it back at once, whatever its age
  hkrun          the housekeeper's "now" is the listed time of the run file it writes first (a step of its own, then any stall)
  hkclock        the housekeeper's now runs HK seconds ahead (the hazard; with hkrun: the run file stamped ahead of the layers)
  tomb-first     tombstone, then re-read, then rename back (atomic read only)
  tb-run         (hazard) a tombstone is aged from its run file's listed time, not from the done file: the run that acts late deletes it at once
  dies           (round 23, B4) a housekeeper may die after it tombstoned (an exception, a kill): its tombstones stay with no done file, an orphan for the next run to adopt
  tb-orphan      (hazard, round 23, B4) a run deletes at once a tombstone it did not make and whose run has no done file (its files are gone, or the run is still going): instead of adopting
                 it (rename to its own suffix, re-read, rescue what a reading names, age it from its own done file).  The state of an orphan and of a dead run's tombstone is the same
                 here (no done file), so the final's rule is already the adoption: this flag is the hazard that skips it
  skew           (hazard) a layer's listed time may be SKEWK seconds earlier than its commit (a server clock step back, two Pro nodes)
  margin         housekeeping judges a pending file expired only after expires + MARGIN (the drift allowance)
  rmargin        a delete record frees its bytes at rec + WAIT + MARGIN (the code's record-side drift; SAFE_ALONE only: the finals do not carry it, round 18)
  budget         (with tomb-first) a run over BUDGET seconds by a local monotonic clock renames back its own tombstones and stops
  ttl2, ttlmax   a pending file stores its own ttl (the setting changed between two writes); ttlmax: the put keeps the LATEST expires it wrote
  rm-unreadable  the put deletes its own unreadable pending file by exact name before writing again
  lost           a pending write may answer success and never be stored; only a read-back sees it     noRB   no read-back
  draft7         a renewal listed after the old pending file expired is still trusted (no lapse rule)
  putclock       P judges its deadline by its own clock, SK behind
  no-reread      the re-read left out
  stop-unreadable the run **stops** when it meets an unreadable pending file (the draft's words, section 4 (6); its tombstones stay): without it the housekeeper blocks until the put removes the file (the older model)
  late-undo      the undo may start after the delete record's free-after (the message refuses; the protocol does not: round 16, GLM E3: it makes ``undo-pend`` an ablation)

    python tools/pending_model.py [TMAX [E G WAIT [FLAG,FLAG ...]]]       # PM_STATES=1 prints the state after every step of a losing trail
"""

from __future__ import annotations

import os
import sys
from collections import deque

E, E2, G, WAIT, SK, HK, SKEWK, BUDGET, MARGIN = 1, 2, 2, 3, 3, 1, 1, 0, 1
TMAX = 3


def init(scn):
    rec0 = {"old": -WAIT, "new": None, "r1": 1 - WAIT, "r2": 2 - WAIT}[scn]
    return (0, True, frozenset(), rec0, frozenset(), "start", None, 0, None, None, None, 0, False)


def kP(pend, hn):
    return any(ok and hn <= t + ttl for _, t, ok, ttl in pend)


def cP(pend, hn):
    return any(ok and hn > t + ttl for _, t, ok, ttl in pend)


def kL(s, v, hn):
    rec = s[3]
    return s[7] == 2 or rec is None or ("keep-deleted" in v and hn < rec + WAIT)


def cL(s, hn, v=frozenset()):
    """A delete record frees its bytes at ``rec + WAIT``; with ``rmargin`` at ``rec + WAIT + MARGIN``, the drift the code adds on the record side too (``overlay.py``:
    ``max(record, layer) + wait + drift``).  Round 18, GLM G4: the final does not carry it (every corpus row would move) and ``SAFE_ALONE`` keeps ``F11A | rmargin`` SAFE;
    the model's atomic reads cannot lose without it, so the record-side drift is tested in the code, not here."""
    return s[3] is not None and hn - (MARGIN if "rmargin" in v else 0) >= s[3] + WAIT


def unreadable(pend):
    return any(not ok for _, _, ok, _ in pend)


def _norm(x):
    """A value with every frozenset (at any depth) turned into a sorted tuple, so its ``repr`` is a function of content (round 19, Gemini: a frozenset inside a tuple kept its build order)."""
    if isinstance(x, frozenset):
        return ("fs", tuple(sorted((_norm(y) for y in x), key=repr)))
    if isinstance(x, tuple):
        return tuple(_norm(y) for y in x)
    return x


def _key(h):
    """A content key for a housekeeper snapshot.  ``repr`` of a frozenset depends on how it was built, not on its content, so two equal states got two canonical forms (a pair
    and its swap): round 18, GLM G1; round 19: also a frozenset inside a tuple.  A string, because sorting a set of tuples can meet ``None`` beside an int (a tombstone's ``done``)."""
    if h is None:
        return "0"
    return "1" + repr(_norm(h))


def steps(s, scn, v):
    now, present, tombs, rec, pend, ph, dl, lay, h1, h2, u, tc, sg = s

    def S(**k):
        d = dict(now=now, present=present, tombs=tombs, rec=rec, pend=pend, ph=ph, dl=dl, lay=lay, h1=h1, h2=h2, u=u, tc=tc, sg=sg)
        d.update(k)
        if "two-hk" in v and "nosym" not in v and _key(d["h1"]) > _key(d["h2"]):
            d["h1"], d["h2"] = d["h2"], d["h1"]
        return (d["now"], d["present"], d["tombs"], d["rec"], d["pend"], d["ph"], d["dl"], d["lay"], d["h1"], d["h2"], d["u"], d["tc"], d["sg"])

    if now < TMAX:
        yield "tick", S(now=now + 1)
    ttls = (E, E2) if "ttl2" in v else (E,)
    # --- the put ---
    if ph in ("start", "renew"):
        for ttl in ttls:
            tl = f" ttl={ttl}" if "ttl2" in v else ""
            for ok in (True, False):
                yield f"P writes pending{tl}{'' if ok else ' (unreadable)'}", S(pend=pend | {("P", now, ok, ttl)}, ph=("rb" if ph == "start" else "rrb", now, ok, ttl))
            if "lost" in v:
                yield f"P writes pending{tl} (reported ok, LOST)", S(ph=("rb" if ph == "start" else "rrb", now, "lost", ttl))
    if isinstance(ph, tuple) and ph[0] != "Lq":
        kind, t, ok, ttl = ph
        lost_but_trusted = False
        if ok == "lost" and "noRB" in v:
            ok, lost_but_trusted = True, True
        if ok == "lost":
            yield "P reads back: not there, writes again", S(ph="start" if kind == "rb" else "renew")
        elif not ok:
            if "rm-unreadable" in v:       # the put deletes its own unreadable file by exact name (it protects nothing the put needs)
                yield "P reads back: unreadable, deletes it, writes again", S(ph="start" if kind == "rb" else "renew", pend=pend - {("P", t, False, ttl)})
            else:
                yield "P reads back: unreadable, writes again", S(ph="start" if kind == "rb" else "renew")
        else:
            drop = frozenset(x for x in pend if x[0] == "P" and x[1] < t)
            ndl = t + ttl
            if "ttlmax" in v and dl is not None:
                ndl = max(dl, ndl)
            if lost_but_trusted and kind == "rb":
                yield "P trusts its lost pending, checks presence" + ("" if present else ", uploads"), S(present=True, dl=t + ttl, ph="ok")
            elif lost_but_trusted:
                yield "P trusts its lost renewal", S(dl=ndl, ph="ok")
            elif kind == "rb":
                yield "P reads back, checks presence" + ("" if present else ", uploads"), S(present=True, dl=t + ttl, ph="ok", pend=pend - drop)
            elif "draft7" in v or t <= dl:
                yield "P renewal read back", S(dl=ndl, ph="ok", pend=pend - drop)
            else:
                yield "P renewal late: rechecks" + ("" if present else ", uploads"), S(present=True, dl=t + ttl, ph="ok", pend=pend - drop)
    if ph == "ok":
        clock = now - SK if "putclock" in v else now
        if clock <= dl:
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
        yield "P sees its layer late, rechecks h" + ("" if present else ": absent, uploads"), S(present=True, ph="L")
    if ph == "L" and any(o == "P" for o, _, _, _ in pend):
        yield "P deletes its pending", S(pend=frozenset(x for x in pend if x[0] != "P"), ph="done")
    # --- the person (unchanged; the undo's pending file has ttl E) ---
    if scn == "new" and rec is None and u is None:
        yield "person deletes L0 (R written)", S(rec=now)
    uclock = now - SK if ("undo-skew" in v or ("undo-pend" in v and "undo-server" not in v)) else now
    nou = frozenset(x for x in pend if x[0] != "U")
    if rec is not None and scn != "old" and u is None and (uclock < rec + WAIT or "late-undo" in v):
        if "undo-pend" in v:
            yield "undo writes pending naming h (read back)", S(u=("p", now), pend=pend | {("U", now, True, E)})
        else:
            yield "undo removes R", S(rec=None, u="done")
    if isinstance(u, tuple) and u[0] == "p":
        if present:
            yield "undo: h present", S(u=("ok", u[1]))
        elif tombs:
            yield "undo renames h's tombstone back", S(present=True, tombs=tombs - {min(tombs, key=lambda t: t[1])}, u=("ok", u[1]))
        else:
            yield "undo refuses: bytes gone", S(u="refused", pend=nou)
    if isinstance(u, tuple) and u[0] == "ok":
        if "undo-record" in v:
            if now <= u[1] + E:
                yield "undo writes its undo record (listed in time: R cancelled)", S(rec=None, u="L")
                if "lost-undo" in v:
                    yield "undo writes its undo record (reported ok, LOST)", S(u=("uq", u[1]) if "undo-rb" in v else "L")
            else:
                yield "undo writes its undo record (listed LATE: ignored); new pending", S(u=("p", now), pend=nou | {("U", now, True, E)})
        elif now <= u[1] + E:
            if "split-undo" in v:
                yield "undo checks its pending is unexpired: ok", S(u=("go", u[1]))
            else:
                yield "undo removes R (before its pending expires)", S(rec=None, u="L")
        else:
            yield "undo past expiry: new pending", S(u=("p", now), pend=nou | {("U", now, True, E)})
    if isinstance(u, tuple) and u[0] == "uq":
        yield "undo lists its record: absent, writes again", S(u=("ok", u[1]))
    if isinstance(u, tuple) and u[0] == "go":
        yield "undo removes R" + (" (LATE)" if now > u[1] + E else ""), S(rec=None, u="post")
    if u == "post":
        if present:
            yield "undo rechecks h: present", S(u="L")
        elif tombs:
            yield "undo rechecks h: renames its tombstone back", S(present=True, tombs=tombs - {min(tombs, key=lambda t: t[1])}, u="L")
        else:
            yield "undo rechecks h: GONE, reports", S(u="L")
    if u == "L":
        yield "undo deletes its pending", S(u="done", pend=nou)
    # --- the housekeepers ---
    split = "split-read" in v
    tf = "tomb-first" in v
    assert not (tf and split), "tomb-first is built for the atomic read only"
    first, second = (("L", "P") if "lf" in v else ("P", "L"))
    for idx, snap in ((8, h1), (9, h2))[:2 if "two-hk" in v else 1]:
        name = f"H{idx - 7}"
        cur = now + HK if "hkclock" in v else now          # the original model's now: the true time (or a clock of its own) at each listing

        def put_snap(val, idx=idx):
            return S(**{("h1" if idx == 8 else "h2"): val})

        M = MARGIN if "margin" in v else 0             # margin: a pending file is expired for housekeeping only after expires + MARGIN

        def keepc(hn):
            return kP(pend, hn - M) or kL(s, v, hn), cP(pend, hn - M) or cL(s, hn, v)

        def part(which, hn):
            if which == "P":
                if unreadable(pend):
                    return None
                return kP(pend, hn - M), cP(pend, hn - M), frozenset(x for x in pend if hn - M > x[1] + x[3])
            return kL(s, v, hn), cL(s, hn, v), frozenset()

        if snap is None and "hkrun" in v:
            yield f"{name} writes its run file (its now: {cur})", put_snap(("W", cur, now))
            continue
        if snap is None or snap[0] == "W":
            hn = snap[1] if snap else cur
            t0 = snap[2] if snap else now                    # the true start of the run (a local monotonic clock measures the budget)
            if not split:
                if unreadable(pend):
                    if "stop-unreadable" in v:
                        yield f"{name} stops: an unreadable pending file (its tombstones stay)", put_snap(None)
                    continue
                k, c = keepc(hn)
                ex = frozenset(x for x in pend if hn - M > x[1] + x[3])
                if tf:
                    yield f"{name} reads (keep={k}, cand={c})", put_snap(("T", hn, k, c, tombs, ex, t0, frozenset()))
                else:
                    yield f"{name} reads (keep={k}, cand={c})", put_snap(("R", hn, k, c, tombs, ex, "no-reread" in v))
            else:
                p = part(first, hn)
                if p is None:
                    if "stop-unreadable" in v:
                        yield f"{name} stops: an unreadable pending file (its tombstones stay)", put_snap(None)
                    continue
                yield f"{name} reads {'pending/' if first == 'P' else 'layers/+deletes/'}", put_snap(("half", hn, p, tombs))
            continue
        rn = snap[1] if "hkrun" in v else cur                # the instant the later listings of this run compare with
        if snap[0] in ("T", "RR", "A") and "budget" in v and now - snap[6] > BUDGET:     # over its time budget: undo its own tombstones, stop
            made = snap[7] & tombs
            yield f"{name} over budget: renames back {len(made)}", S(present=present or bool(made), tombs=tombs - made,
                                                                   **{("h1" if idx == 8 else "h2"): None})
            continue
        if snap[0] == "T":                                   # tomb-first: tombstone what the first read made a candidate
            _, rt, k, c, seen, ex, t0, made = snap
            if present and c and not k:
                new = (rt if "tb-run" in v else now, tc, now, None)    # (age origin, serial, true time it was made, done file of the run that made or adopted it)
                yield f"{name} tombstones h", S(present=False, tombs=tombs | {new}, tc=tc + 1,
                                                 **{("h1" if idx == 8 else "h2"): ("RR", rt, k, c, seen | {new}, ex, t0, made | {new})})
            else:
                yield f"{name} tombstones nothing", put_snap(("RR", rt, k, c, seen, ex, t0, made))
            continue
        if snap[0] == "RR":
            _, rt, k, c, seen, ex, t0, made = snap
            if "dies" in v and made:
                yield f"{name} dies after tombstoning: no done file", put_snap(None)
            if unreadable(pend):
                if "stop-unreadable" in v:
                    yield f"{name} stops: an unreadable pending file (its tombstones stay)", put_snap(None)
                continue
            k2, c2 = keepc(rn)
            yield f"{name} re-reads (keep={k2})", put_snap(("A", rt, k or k2, c and c2, seen, ex & pend, t0, made))
            continue
        if snap[0] == "A":
            _, rt, k, c, seen, ex, t0, made = snap
            mine = seen & tombs
            old = {t for t in mine if ((rt - t[0] >= G) if "tb-run" in v else ((t[3] is not None and rt - t[3] >= G) or ("tb-orphan" in v and t[3] is None and t not in made)))}   # 0.11: a done file a grace old
            def closed(tb):                                   # this run's done file: what it made or adopted and leaves is dated now
                return frozenset((t[0], t[1], t[2], now) if (t in mine and t[3] is None) else t for t in tb)
            if k:
                back = mine if "rescue-now" in v else old
                yield f"{name} renames back {len(back)}" if back else f"{name} acts (nothing)", S(
                    present=present or bool(back), tombs=closed(tombs - back), pend=pend - ex, **{("h1" if idx == 8 else "h2"): None})
            else:
                yield f"{name} deletes {len(old)} old tombstone(s)", S(tombs=closed(tombs - old), pend=pend - ex, sg=sg or any(now - t[2] < G for t in old),
                                                                        **{("h1" if idx == 8 else "h2"): None})
            continue
        if snap[0] == "half":
            _, rt, p1, seen = snap
            p2 = part(second, rn)
            if p2 is None:
                if "stop-unreadable" in v:
                    yield f"{name} stops: an unreadable pending file (its tombstones stay)", put_snap(None)
                continue
            k, c, ex = p1[0] or p2[0], p1[1] or p2[1], p1[2] | p2[2]
            yield f"{name} reads {'layers/+deletes/' if second == 'L' else 'pending/'} (keep={k}, cand={c})", put_snap(("R", rt, k, c, seen, ex, "no-reread" in v))
            continue
        if snap[0] == "rhalf":
            _, rt, k, c, seen, ex, p1 = snap
            p2 = part(second, rn)
            if p2 is None:
                if "stop-unreadable" in v:
                    yield f"{name} stops: an unreadable pending file (its tombstones stay)", put_snap(None)
                continue
            yield f"{name} re-reads the second listing", put_snap(("R", rt, k or p1[0] or p2[0], c and (p1[1] or p2[1]), seen, ex & pend, True))
            continue
        _, rt, k, c, seen, ex, reread = snap
        if not reread:
            if split:
                p1 = part(first, rn)
                if p1 is None:
                    if "stop-unreadable" in v:
                        yield f"{name} stops: an unreadable pending file (its tombstones stay)", put_snap(None)
                    continue
                yield f"{name} re-reads the first listing", put_snap(("rhalf", rt, k, c, seen, ex, p1))
            else:
                if unreadable(pend):
                    if "stop-unreadable" in v:
                        yield f"{name} stops: an unreadable pending file (its tombstones stay)", put_snap(None)
                    continue
                k2, c2 = keepc(rn)
                yield f"{name} re-reads pending/ and R", put_snap(("R", rt, k or k2, c and c2, seen, ex & pend, True))
            continue
        mine = seen & tombs
        old = {t for t in mine if ((rt - t[0] >= G) if "tb-run" in v else (t[3] is not None and rt - t[3] >= G))}       # 0.11: a done file a grace old
        pr, tb, ntc, nsg = present, set(tombs), tc, sg
        if k:
            back = mine if "rescue-now" in v else old
            if back:
                pr, tb = True, tb - back
        else:
            tb -= old
            nsg = sg or any(now - t[2] < G for t in old)
        tb = {(t[0], t[1], t[2], now) if (t in mine and t[3] is None) else t for t in tb}   # this run's done file dates what it leaves
        if pr and c and not k:
            pr, tb, ntc = False, tb | {(rt if "tb-run" in v else now, tc, now, now)}, tc + 1
        yield (f"{name} acts" + (" (rescues)" if k and mine and ("rescue-now" in v or old) else " (deletes a tombstone)" if (not k and old) else "")
               + (" (tombstones h)" if present and not pr else ""),
               S(present=pr, tombs=frozenset(tb), pend=pend - ex, tc=ntc, sg=nsg, **{("h1" if idx == 8 else "h2"): None}))


_SEEN = {"half": 3, "rhalf": 4, "R": 4, "T": 4, "RR": 4, "A": 4}      # where a housekeeper snapshot keeps the tombstones it saw
_EX = {"rhalf": 5, "R": 5, "T": 5, "RR": 5, "A": 5}                     # ... and the pending files it will delete
_MADE = {"T": 7, "RR": 7, "A": 7}                                       # ... and the tombstones this run made (the budget rule only)
_K = {"rhalf": 2, "R": 2, "T": 2, "RR": 2, "A": 2}                      # ... and whether it already saw something that keeps the object


def canon(s, v, collapse_blocked=False):
    """A reduction of the state (``search(..., reduce=True)``).  It is a **stutter** reduction, not a bisimulation (round 16, Opus E4 and GLM E2): no predicate
    differs inside a class (57 configurations, GLM), and ``tests/test_pending_model.py`` compares verdicts and shortest-trail lengths with the unreduced search; the
    commutation of ``canon`` with every step is the deep test ``test_canon_commutes_with_the_steps``.

    Four steps, in this order: (1) a tombstone a snapshot saw but that is gone is dropped from the snapshot (a serial never comes back); (2) **a housekeeper that
    already saw something that keeps the object, has no live tombstone to touch, no pending file to delete, and is not blocked on an unreadable pending file is a
    stutter: its act changes nothing, so the snapshot becomes ``None``** (Gemini's ``canon_plus``; a blocked one is kept, it cannot start a new run); (3) the
    serials left are renumbered by rank, ``tc`` is their count; (4) a tombstone's ages are cut where they stop changing an answer (``made`` at ``now - G``, the age
    origin at the oldest instant a later run could compare with, minus ``G``), **computed from the snapshots that remain** (so ``canon`` is idempotent).  The two
    housekeepers' snapshots are put in order.  Step (2)'s condition is for one object (parenthesise every subtraction of flags: ``A | {x} - {y}`` parses as ``A | ({x} - {y})``): with two objects it is "no candidate" as well (``pending_model2``).
    """
    now, present, tombs, rec, pend, ph, dl, lay, h1, h2, u, tc, sg = s

    def prune(h):
        if h is None or h[0] not in _SEEN:
            return h
        h = list(h)
        i = _SEEN[h[0]]
        h[i] = frozenset(x for x in h[i] if x in tombs)
        if h[0] in _MADE:
            h[_MADE[h[0]]] = frozenset(x for x in h[_MADE[h[0]]] if x in tombs)
        return tuple(h)

    blocked = unreadable(pend) and not collapse_blocked           # ``collapse_blocked``: the looser relation the simulation test compares in

    def stutter(h):
        if h is not None and h[0] in _K and h[_K[h[0]]] and not h[_SEEN[h[0]]] and not h[_EX[h[0]]] and not blocked:
            return None
        return h

    h1, h2 = stutter(prune(h1)), stutter(prune(h2))
    live = sorted({x[1] for x in tombs} | {x[1] for h in (h1, h2) if h is not None and h[0] in _SEEN for x in h[_SEEN[h[0]]]})
    rank = {old: new for new, old in enumerate(live)}
    low = min([now] + [h[1] for h in (h1, h2) if h is not None])

    def tomb(x):
        age, ser, made, done = x
        return (max(age, low - G) if low - age >= G else age, rank[ser], max(made, now - G) if now - made >= G else made,
                max(done, low - G) if done is not None and low - done >= G else done)

    def snap(h):
        if h is None:
            return None
        if h[0] in _SEEN:
            h = list(h)
            i = _SEEN[h[0]]
            h[i] = frozenset(tomb(x) for x in h[i])
            if h[0] in _MADE:
                h[_MADE[h[0]]] = frozenset(tomb(x) for x in h[_MADE[h[0]]])
                if "budget" not in v:
                    h[6] = 0
            h = tuple(h)
        elif h[0] == "W" and "budget" not in v:
            h = ("W", h[1], 0)
        return h

    tombs = frozenset(tomb(x) for x in tombs)
    h1, h2 = snap(h1), snap(h2)
    if "two-hk" in v and "nosym" not in v and _key(h1) > _key(h2):
        h1, h2 = h2, h1
    return (now, present, tombs, rec, pend, ph, dl, lay, h1, h2, u, len(live), sg)


def violations(s, scn):
    now, present, tombs, rec, pend, ph, dl, lay, h1, h2, u, tc, sg = s
    gone = not present and not tombs
    out = []
    if gone and (lay == 2 or rec is None):
        out.append("LOSS")
    if gone and scn != "old" and rec is not None and now < rec + WAIT:
        out.append("EARLY")
    if ph == "done" and lay != 2:
        out.append("SILENT")
    if u == "done" and rec is not None:
        out.append("USILENT")
    if sg:
        out.append("SHORTGRACE")
    return out


def search(v, scn, cap=4_000_000, stats=None, reduce=False):
    v = frozenset(v)
    start = init(scn)
    if reduce:
        start = canon(start, v)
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
            if reduce:
                n = canon(n, v)
            if n not in seen:
                seen[n] = (s, step)
                q.append(n)
    if stats is not None:
        stats.update(gone=gone, unavailable=una)
    return len(seen), found


def run(flags, scn, tmax=None, consts=None, stats=None, cap=4_000_000, reduce=False):
    """``search`` with a TMAX and constants set for the call; ``consts``: a dict of any of E, E2, G, WAIT, SK, HK, SKEWK, BUDGET, MARGIN."""
    g = globals()
    keys = ("TMAX", "E", "E2", "G", "WAIT", "SK", "HK", "SKEWK", "BUDGET", "MARGIN")
    old = {k: g[k] for k in keys}
    if tmax is not None:
        g["TMAX"] = tmax
    if isinstance(consts, tuple):                 # (E, G, WAIT): the older calling convention
        consts = {"E": consts[0], "G": consts[1], "WAIT": consts[2]}
    g.update(consts or {})
    try:
        return search(flags, scn, cap=cap, stats=stats, reduce=reduce)
    finally:
        g.update(old)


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
    """Replay a trail and print the state after every step."""
    flags = frozenset(flags)
    s, t = init(scn), 0
    print(f"     t=0  start: {s}")
    for step in trail:
        s = next(n for lab, n in steps(s, scn, flags) if lab == step)
        if step == "tick":
            t += 1
            continue
        print(f"     t={t}  {step}\n           -> {s}")


# ---- the configurations ------------------------------------------------------------------------------------------------------------------
F10 = frozenset({"split-layer", "layer-valid", "split-undo", "undo-record", "undo-pend", "undo-server", "split-read", "keep-deleted", "lost",
                 "lost-layer", "layer-rb", "lost-undo", "undo-rb", "rescue-now"})
F10A = F10 - {"split-read"}                       # the atomic read (tomb-first is built for it)
# draft 11: tomb-first (the code's order), the run file's listed time, the drift allowance against a stepping clock, the put's own unreadable file deleted
F11A = F10A | {"tomb-first", "hkrun", "margin", "rm-unreadable", "skew"}
F11S = F10 | {"hkrun", "margin", "rm-unreadable", "skew"}       # the split read, in the model's order (tomb-first is built for the atomic read only)
FINAL = {                             # (flags, TMAX, scenarios).  Two housekeepers pass the 4M-state cap with tomb-first or the split read
    "draft 11, atomic read, tomb-first, one housekeeper": (F11A, 3, ("old", "r1")),
    "draft 11, split read, one housekeeper": (F11S, 3, ("old", "r1")),
}
# An ablation is a pair: the smallest configuration that holds the rule (must be SAFE) and the same without it (must lose: LOSS, EARLY, SILENT,
# USILENT or SHORTGRACE), in the scenarios and at the TMAX named (and with the constants, if a fifth item is given).
_L = frozenset({"split-layer", "layer-valid", "keep-deleted"})
_U = frozenset({"undo-pend", "undo-server", "keep-deleted"})
_T = _L | {"tomb-first", "rescue-now"}
ABLATIONS = {                         # name -> (with the rule, without it, scenarios, TMAX[, consts])
    "layer_counts_even_if_listed_late": (_L, _L - {"layer-valid"}, ("old",), 3),
    "undo_removes_the_record_after_a_stall": (_U | {"split-undo", "undo-record"}, _U | {"split-undo"}, ("new",), 5),
    "keep_set_without_a_dead_puts_deleted_layers_objects": (_U, _U - {"keep-deleted"}, ("new",), 4),
    "layers_first_and_no_reread": (frozenset({"split-read", "lf"}), frozenset({"split-read", "lf", "no-reread"}), ("old",), 3),
    "no_readback_of_the_pending_file_with_a_lost_write": (_L | {"lost"}, _L | {"lost", "noRB"}, ("old",), 5),
    "renewal_trusted_after_the_old_expiry": (_L - {"keep-deleted"}, (_L - {"keep-deleted"}) | {"draft7"}, ("old",), 3),
    "housekeeper_with_a_clock_of_its_own": (_L | {"hkrun"}, _L | {"hkclock"}, ("old",), 3),
    "no_readback_of_the_layer_with_a_lost_write": (_L | {"lost-layer", "layer-rb"}, _L | {"lost-layer"}, ("old",), 3),
    "no_readback_of_the_undo_record_with_a_lost_write": (_U | {"undo-record", "lost-undo", "undo-rb"}, _U | {"undo-record", "lost-undo"}, ("r1",), 3),
    "no_drift_allowance_against_a_clock_step": (_L | {"skew", "margin"}, _L | {"skew"}, ("old",), 4),
    "a_tombstone_aged_from_its_run_file": (_T | {"hkrun"}, _T | {"hkrun", "tb-run"}, ("old",), 3),
    "an_orphan_tombstone_is_adopted_not_deleted": (_T | {"hkrun", "dies"}, _T | {"hkrun", "dies", "tb-orphan"}, ("old",), 4),
    "the_put_keeps_the_latest_expires_it_wrote": (_L | {"ttl2"}, _L | {"ttl2", "ttlmax"}, ("old",), 4, {"E": 3, "E2": 1, "G": 4, "WAIT": 5}),
    "undo_writes_a_pending_file_when_it_may_start_after_free_after": (_U | {"late-undo"}, (_U - {"undo-pend"}) | {"late-undo"}, ("r1",), 3),
}
SAFE_ALONE = {                        # not ablations: each rule alone is enough, or the clock does not matter; each must stay SAFE (TMAX 3)
    "layers_first_alone (the re-read saves it)": F10 | {"lf"},
    "no_reread_alone (pending-first saves it)": F10 | {"no-reread"},
    "the_clients_clock_for_a_put (the listed time of the layer judges)": F10 | {"putclock"},
    "undo_server_off (undo's window by a slow clock: not a rule)": F10 - {"undo-server"},
    "record_side_drift (the code's ``free-after + drift``: the model's atomic reads cannot lose without it, round 18 GLM G4)": F11A | {"rmargin"},
}
SCENARIOS = ("old", "new", "r1", "r2")


_ACTORS = (("P ", "put"), ("H1 ", "housekeeper 1"), ("H2 ", "housekeeper 2"), ("undo", "undo"), ("person", "person"), ("tick", "clock"))


BASES = {"F11A": F11A, "F11S": F11S}
#: Each rule of the final, removed from the final itself (round 16, GLM E1 and Gemini E5: a trail of a *smaller* configuration is not a trail the code can follow, since
#: the code has every rule).  name -> (base, flags removed, flags added, scenario, TMAX, constants, rules that mask it).  A row whose rule is masked has no loss alone:
#: it is listed with the extra rule removed too, and the replay prints it as "not checked against the code".
RULES = {
    "layer_counts_even_if_listed_late": ("F11A", {"layer-valid"}, set(), "old", 5, {}, []),
    "keep_set_keeps_a_dead_puts_deleted_layers_objects": ("F11A", {"keep-deleted"}, set(), "new", 5, {}, []),
    "renewal_trusted_after_the_old_expiry": ("F11A", set(), {"draft7"}, "old", 5, {}, []),
    "pending_file_trusted_after_a_lost_write": ("F11A", set(), {"noRB"}, "old", 5, {}, []),
    "layers_first_and_no_reread": ("F11S", set(), {"lf", "no-reread"}, "old", 3, {}, []),
    "housekeeper_with_a_clock_of_its_own": ("F11A", set(), {"hkclock"}, "old", 3, {}, []),
    "a_tombstone_aged_from_its_run_file": ("F11A", set(), {"tb-run"}, "old", 3, {}, []),
    "an_orphan_tombstone_is_adopted_not_deleted": ("F11A", set(), {"dies", "tb-orphan"}, "old", 4, {}, []),
    "no_readback_of_the_layer": ("F11A", {"layer-rb"}, set(), "old", 3, {}, []),
    "no_readback_of_the_undo_record": ("F11A", {"undo-rb"}, set(), "r1", 3, {}, []),
    "undo_removes_the_record_after_a_stall": ("F11A", {"undo-record"}, set(), "new", 5, {}, []),
    "undo_writes_a_pending_file_when_it_may_start_late": ("F11A", {"undo-pend"}, {"late-undo"}, "r1", 3, {}, []),
    "no_drift_allowance_against_a_clock_step": ("F11A", {"margin", "rescue-now"}, set(), "old", 5, {}, ["rescue-now"]),
    "the_put_keeps_the_latest_expires_it_wrote": ("F11A", {"rescue-now"}, {"ttl2", "ttlmax"}, "old", 4, {"E": 3, "E2": 1, "G": 4, "WAIT": 5}, ["rescue-now"]),
    # the same two rules in the split-read final, where nothing masks them (round 18, GLM G4): rows the replay can check as they stand once a housekeeper exists
    "no_drift_allowance_in_the_split_read": ("F11S", {"margin"}, set(), "old", 5, {}, []),
    "the_put_keeps_the_latest_expires_it_wrote_in_the_split_read": ("F11S", set(), {"ttl2", "ttlmax"}, "old", 4, {"E": 3, "E2": 1, "G": 4, "WAIT": 5}, []),
}


#: The same changes as ``tools/mutate_check.py --edit FILE OLD NEW`` edits (round 18, Gemini; D51), for the rows whose removal is a text edit of shipped code: ``rule`` -> a list
#: of ``(file, old, new)`` (each ``old`` occurs once in its file, after the earlier edits of that file), and the tests that must go red.  A row with no entry is removed by a test
#: subclass (the replay) or needs the housekeeper's later slices; ``tests/test_pending_model.py`` checks that every ``old`` still occurs once, so a mutation cannot rot.
EDITS = {
    "housekeeper_with_a_clock_of_its_own": ([("git_remote_seafile/blob/overlay_hk.py", "now = run_file.listed", "now = int(self.local_now())")], ["tests.test_overlay_hk"]),
    "a_tombstone_aged_from_its_run_file": ([("git_remote_seafile/blob/runs.py", "run.finished is not None and me.started - run.finished >= grace_seconds",
                                             "run.finished is not None and me.started - run.started >= grace_seconds")], ["tests.test_blob_runs"]),
    "layer_counts_even_if_listed_late": ([("git_remote_seafile/blob/overlay_put.py", "if layer.listed > expires:", "if False:"),
                                          ("git_remote_seafile/blob/overlay.py", "return sorted((x for x in self.layers if x.mtime <= x.obj[\"expires\"]), key=lambda x: x.key)",
                                           "return sorted(self.layers, key=lambda x: x.key)")], ["tests.test_overlay_put", "tests.test_blob_overlay"]),
}


#: The change to the code that removes each rule (D24: a rule is removed by mutation, never by a switch in shipped code).  ``writer``: ``git_remote_seafile/blob/overlay_put.py``
#: (a test subclass in ``tests/test_overlay_replay.py`` for the rows replayed there); ``housekeeper``: not built yet, the text is the specification it is written to.
MUTATIONS = {
    "layer_counts_even_if_listed_late": "writer: drop the ``layer.listed > expires`` test after the layer is listed (a late layer is taken as stored); core: ``valid_layers`` counts a late layer",
    "keep_set_keeps_a_dead_puts_deleted_layers_objects": "core: ``keep_set`` frees a deleted layer's objects before its records' time (the gone-layer branch drops the window)",
    "pending_file_trusted_after_a_lost_write": "writer: ``write_pending`` skips ``read_back`` and the listing check (a pending file reported ok is trusted)",
    "layers_first_and_no_reread": "housekeeper: read ``layers/`` and ``deletes/`` before ``pending/`` and skip the re-read before the delete",
    "housekeeper_with_a_clock_of_its_own": "housekeeper: ``now`` is ``time.time()``, not the listed time of its run file",
    "a_tombstone_aged_from_its_run_file": "housekeeper / ``runs.deletable``: a tombstone's age is measured from its run file's listed time, not from the ``.done`` file of the run that made it",
    "renewal_trusted_after_the_old_expiry": "retired in round 22 (the renewals were cut: a pending file's lease is fixed at 24 hours); kept as the record of a protocol the code no longer has",
    "an_orphan_tombstone_is_adopted_not_deleted": "housekeeper (slice 3d, built round 23): a tombstone whose run has no file in ``gc/runs`` is deleted at once by the run that finds it instead of being renamed to the run's own suffix, re-read and aged from its done file",
    "no_readback_of_the_layer": "writer (replayed): ``write_record`` for a layer believes the answer and does not list the folder (two mutants: the local clock as its time; the size check dropped)",
    "no_readback_of_the_undo_record": "undo writer: the undo record is not listed before the command says back",
    "undo_removes_the_record_after_a_stall": "undo writer: no undo record; the delete record is removed or the undo is not judged by its ``expires``",
    "undo_writes_a_pending_file_when_it_may_start_late": "undo writer: no pending file and no presence check before the undo record (a late undo)",
    "no_drift_allowance_against_a_clock_step": "core: ``keep_set`` drops ``drift`` from the pending expiry (and the housekeeper's ``rescue-now`` is off: the row is masked)",
    "no_drift_allowance_in_the_split_read": "core: ``keep_set`` drops ``drift`` from the pending expiry, with a housekeeper that reads ``pending/`` before it tombstones and ``layers/`` after (no ``rescue-now`` change)",
    "the_put_keeps_the_latest_expires_it_wrote_in_the_split_read": "writer: after a renewal the layer records the **first** pending file's ``expires`` (``max`` of the two) instead of the newest's, with the split-read housekeeper",
    "the_put_keeps_the_latest_expires_it_wrote": "writer: after a renewal the put keeps the older file's ``expires`` (and the housekeeper's ``rescue-now`` is off: the row is masked)",
}


def trails():
    """The corpus the code's trace replay will run (the gate; ``SeafileStub.pause`` holds a request between two steps).

    One row per rule of **the final**: the shortest losing trail of the final with that rule removed (``base`` with ``remove`` taken out and ``add`` put in), as
    ``[time, actor, step]`` rows (a ``tick`` is a row of its own: the replayer sets the clock there).  ``masked_by`` names the rules that hide the loss when this one
    is removed alone (the row then removes them too, and the replay prints it as *not checked against the code*).  ``mutation`` is filled in when the code exists
    (the change that removes the rule, run through ``tools/mutate_check.py``: a rule is removed by mutation, not by a switch in shipped code: D24).
    ``tools/pending_trails.json`` is this function's output and a test compares them (deep).
    """
    out = []
    for name, (base, remove, add, scn, tmax, consts, masked) in RULES.items():
        flags = (BASES[base] - remove) | add
        _, f = run(flags, scn, tmax, consts or None, reduce=True)
        lost = sorted(k for k in f if k != "UNFINISHED")
        for kind in lost or [None]:
            rows, t = [], 0
            for step in (f[kind] if kind else []):
                if step == "tick":
                    t += 1
                actor = next((a for pre, a in _ACTORS if step.startswith(pre)), "?")
                rows.append([t, actor, step])
            out.append({"rule": name, "base": base, "remove": sorted(remove), "add": sorted(add), "scenario": scn, "tmax": tmax, "constants": dict(consts),
                        "ends_in": kind, "steps": rows, "masked_by": masked, "mutation": MUTATIONS[name],
                        **({"edits": [list(e) for e in EDITS[name][0]], "red_in": EDITS[name][1]} if name in EDITS else {})})
    return out


def main(argv) -> int:
    if len(argv) > 1 and argv[1] == "--trails":
        import json
        print(json.dumps(trails(), indent=1, sort_keys=True))
        return 0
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
            vac = "" if st["gone"] else "  VACUOUS: h is never gone"
            print(f"== {name}, R {scn}, TMAX {tmax}: {n} states, {verdict(f)}; gone in {st['gone']} states{vac}", flush=True)
            bad |= 1 if (f or vac) else 0
    for name, (with_, without, scns, tmax, *rest) in ABLATIONS.items():
        consts = rest[0] if rest else None
        for scn in scns:
            n1, f1 = run(with_, scn, tmax, consts)
            n2, f2 = run(without, scn, tmax, consts)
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
