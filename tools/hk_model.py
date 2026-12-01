"""Round 25, Opus, Cut 2 item 1: a SPLIT housekeeper model (two housekeepers, run files, tombstones, adoption, grace).

The put/undo/keep-set protocol is abstracted to one environment actor, the READER: it writes its pending file (need=1: every later
housekeeper read sees "keep"), then checks presence (h under its own name: relies on it, need=2; absent: uploads it again, need=2; a
tombstone is not presence: the put uploads anew, as Store.put does).  Everything F11A proves about puts, undo and the deadline rule is
assumed here; this model checks only what two housekeepers do to each other's tombstones.

A run (code: overlay_hk.Housekeeper.report + overlay_gc.quarantine + runs.py):
  W  write run file (its listed time rt is the run's now)
  R  read (atomic, through the proved root): keep?, the tombstones, the run files
  T  tombstone h if present and not keep; adopt the tombstones of runs PROVABLY DEAD (run file, no done file, rt - start > BUDGET)
  RR re-read keep; if keep: rename back every tombstone this run made or adopted (rescue-now: any tombstone it saw)
  D  delete each tombstone whose run's done file is >= G before rt (and keep was false in R and RR)
  F  write the done file
A run may die after W (no done file).  A run acts only while now - rt <= BUDGET (the code's budget, a local monotonic clock), except with
``overrun``: one step may land after the budget (a request in flight).

Hazard flags:  no-reread, adopt-live (adopt any tombstone whose run has no done file), adopt-keeps-age (an adopted tombstone keeps the
orphan's age: deletable G after the dead run's START), delete-unproved (D deletes the tombstones of any run with a done file, ignoring G)
Predicates:  LOSS  need==2 and no copy of h (neither h nor any tombstone)
             SHORTGRACE  a tombstone deleted less than G after h left blobs/ (the D12 promise to a person)
Usage:  python tools/hk_model.py           (the table in the report)
"""
from __future__ import annotations

import sys
from collections import deque

RUNS_PER_HK = 2


def model(flags, G, TMAX, BUDGET=1, nhk=2, cap=3_000_000, per_hk=None):
    flags = frozenset(flags)
    RUNS_PER_HK = per_hk or (2 if nhk == 1 else 1)
    # state: (now, present, tombs, runs, hks, need, sg)
    #   tombs: frozenset of (suffix_run, made, age_origin)   age_origin: None = the suffix run's done file; an int = keeps that age
    #   runs: tuple per run id (start, done) or None (never started)
    #   hks: tuple per housekeeper: None idle, or (phase, run, rt, keep, seen, mine, made_by_me, runs_seen, k_count)
    nruns = nhk * RUNS_PER_HK
    start = (0, True, frozenset(), (None,) * nruns, (None,) * nhk, 0, False)

    def runs_of(i):
        return [i + nhk * j for j in range(RUNS_PER_HK)]

    def provably_dead(runs_seen, r, rt):
        st = runs_seen[r]
        if st is None or st[1] is not None:
            return False
        return True if "adopt-live" in flags else rt - st[0] > BUDGET

    def steps(s):
        now, present, tombs, runs, hks, need, sg = s
        if now < TMAX:
            yield "tick", (now + 1, present, tombs, runs, hks, need, sg)
        # the reader
        if need == 0:
            yield "reader writes pending (listed)", (now, present, tombs, runs, hks, 1, sg)
        if need == 1 and not present and tombs and "tomb-is-presence" in flags:
            yield "reader: a tombstone is there, takes it for presence", (now, present, tombs, runs, hks, 2, sg)
        elif need == 1:
            yield ("reader: h present, relies on it" if present else "reader: h absent, uploads it"), (now, True, tombs, runs, hks, 2, sg)
        for i in range(nhk):
            h = hks[i]

            def put(nh, **kw):
                d = dict(now=now, present=present, tombs=tombs, runs=runs, need=need, sg=sg)
                d.update(kw)
                lst = list(hks)
                lst[i] = nh
                return (d["now"], d["present"], d["tombs"], d["runs"], tuple(lst), d["need"], d["sg"])

            if h is None:
                free = [r for r in runs_of(i) if runs[r] is None]
                if free:
                    r = free[0]
                    nr = list(runs)
                    nr[r] = (now, None)
                    yield f"H{i} writes run file r{r} (rt={now})", put(("R", r, now, False, frozenset(), frozenset(), frozenset(), None, 0), runs=tuple(nr))
                continue
            ph, r, rt, keep, seen, mine, made, runs_seen, late = h
            over = now - rt > BUDGET
            if over and ("overrun" not in flags or late >= 1):
                yield f"H{i} r{r} past its budget: dies (no done file)", put(None)
                continue
            nlate = late + (1 if over else 0) if "overrun" in flags else 0
            yield f"H{i} r{r} dies", put(None)
            if ph == "R":
                yield f"H{i} r{r} reads (keep={need >= 1})", put(("T", r, rt, need >= 1, tombs, mine, made, runs, nlate))
            elif ph == "T":
                nt, npres, nmine, nmade = set(tombs), present, set(mine), set(made)
                label = []
                if present and not keep:
                    t = (r, now, None)
                    nt.add(t)
                    npres = False
                    nmine.add(t)
                    nmade.add(t)
                    label.append("tombstones h")
                for t in sorted(seen & tombs, key=repr):
                    if t[0] != r and provably_dead(runs_seen, t[0], rt):
                        nt.discard(t)
                        origin = (runs_seen[t[0]][0] if "adopt-keeps-age" in flags else None)
                        a = (r, t[1], origin)
                        nt.add(a)
                        nmine.add(a)
                        label.append(f"adopts {t[0]}'s tombstone")
                yield f"H{i} r{r} " + (", ".join(label) or "renames nothing"), put(("RR", r, rt, keep, seen, frozenset(nmine), frozenset(), runs_seen, nlate),
                                                                                  present=npres, tombs=frozenset(nt))
            elif ph == "RR":
                k2 = keep if "no-reread" in flags else (keep or need >= 1)
                back = (mine | seen) & tombs if k2 else frozenset()
                npres = present or bool(back)
                yield f"H{i} r{r} re-reads (keep={k2})" + (f", renames back {len(back)}" if back else ""), put(("D", r, rt, k2, seen, mine - back, made, runs_seen, nlate),
                                                                                                                   present=npres, tombs=tombs - back)
            elif ph == "D":
                old = set()
                if not keep:
                    for t in seen & tombs:
                        if t[0] == r:
                            continue
                        if t[2] is not None:
                            if rt - t[2] >= G:
                                old.add(t)
                            continue
                        st = runs_seen[t[0]]
                        if st is not None and st[1] is not None and ("delete-unproved" in flags or rt - st[1] >= G):
                            old.add(t)
                nsg = sg or any(now - t[1] < G for t in old)
                yield f"H{i} r{r} deletes {len(old)} tombstone(s)", put(("F", r, rt, keep, seen, mine, made, runs_seen, nlate), tombs=tombs - old, sg=nsg)
            elif ph == "F":
                nr = list(runs)
                nr[r] = (runs[r][0], now)
                yield f"H{i} r{r} writes its done file", put(None, runs=tuple(nr))

    def bad(s):
        now, present, tombs, runs, hks, need, sg = s
        out = []
        if need == 2 and not present and not tombs:
            out.append("LOSS")
        if sg:
            out.append("SHORTGRACE")
        return out

    seen = {start: None}
    q = deque([start])
    found = {}
    gone_states = 0
    while q:
        if len(seen) > cap:
            found["UNFINISHED"] = []
            break
        s = q.popleft()
        if not s[1] and not s[2]:
            gone_states += 1
        for k in bad(s):
            if k not in found:
                trail, x = [], s
                while seen[x] is not None:
                    x, step = seen[x]
                    trail.append(step)
                found[k] = trail[::-1]
        for step, n in steps(s):
            if n not in seen:
                seen[n] = (s, step)
                q.append(n)
    return len(seen), found, gone_states


def verdict(found):
    return ", ".join(f"{k} in {len(t)} steps" if k != "UNFINISHED" else "UNFINISHED" for k, t in sorted(found.items())) or "SAFE"


def show(trail):
    t = 0
    for step in trail:
        if step == "tick":
            t += 1
            continue
        print(f"      t={t}  {step}")


ROWS = [
    # (name, flags, G, TMAX, BUDGET, nhk)
    ("final, one housekeeper (2 runs), G=0", set(), 0, 6, 1, 1),
    ("final, one housekeeper (2 runs), G=2", set(), 2, 7, 1, 1),
    ("final, two housekeepers, G=0", set(), 0, 6, 1, 2),
    ("final, two housekeepers, G=1", set(), 1, 6, 1, 2),
    ("final, two housekeepers, G=2", set(), 2, 6, 1, 2),
    ("final + overrun (one step lands after the budget), G=2", {"overrun"}, 2, 6, 1, 2),
    ("A14: adoption keeps the orphan's age, G=2", {"adopt-keeps-age"}, 2, 6, 1, 2),
    ("hazard: adopt a LIVE run's tombstone, G=2", {"adopt-live"}, 2, 6, 1, 2),
    ("hazard: no re-read, G=2", {"no-reread"}, 2, 6, 1, 2),
    ("hazard: delete ignores the grace, G=2", {"delete-unproved"}, 2, 6, 1, 2),
    ("hazard: a reader takes a tombstone for presence, G=2", {"tomb-is-presence"}, 2, 6, 1, 2),
    ("hazard: a reader takes a tombstone for presence, G=4", {"tomb-is-presence"}, 4, 8, 1, 2),
]


def main(argv):
    show_trails = "--trails" in argv
    for name, flags, G, T, B, n in ROWS:
        states, found, gone = model(flags, G, T, B, n)
        print(f"{name:58s} TMAX {T} BUDGET {B}: {states:>8} states, gone in {gone:>6}: {verdict(found)}", flush=True)
        if show_trails:
            for k, tr in found.items():
                if k != "UNFINISHED":
                    print(f"   {k}:")
                    show(tr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
