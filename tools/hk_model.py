"""Round 25 (Opus): a SPLIT housekeeper model; round 26 (Opus): extended with B1 and the removals asked about (two housekeepers, run files, tombstones, adoption, grace).

The put/undo/keep-set protocol is abstracted to one environment actor, the READER (pending file, then presence; a tombstone is not presence).  A run: W run file, R read, T tombstone and
adopt, RR re-read and rescue, D delete, F done file; it may die after W.  Flags:

  delete-own     B1 (overlay_gc._delete_own): in phase D a run also deletes the tombstones it MADE or ADOPTED, by exact name, when its
                 re-read says keep is false.  (In the repository's model, D deletes only OTHER runs' tombstones a grace after their done
                 file, so the model never contained B1.)
  no-adopt       adoption removed: T adopts nothing.
  no-old         slice 3a removed: D deletes no tombstone of another run (finished or not).
  adopt-finished one rule instead of adoption + 3a: T adopts the tombstones of a FINISHED run too (as well as a provably dead one),
                 so they go through this run's re-read and delete-own (grace 0).
  adopt-any      hazard: T adopts every tombstone that is not its own, live runs included (= adopt-live, kept under its own name here).
  rescue-may-fail  a rename back in RR may not land (the tombstone stays, h stays absent).
  dup-own        3c folded into _delete_own: D also deletes this run's own tombstones when the settle listing (taken at RR, before the
                 rescue) showed h under its own name, whatever keep says.
  dup-old        3c as built: D deletes another FINISHED run's tombstone a grace old when h was listed under its own name, whatever keep says.
  (RR renames back only when h is not listed, as the code does; the repository model renamed back regardless.)

New predicate (information, not safety):
  LEAK  every housekeeper is idle, h is not needed (need == 0) or is listed under its own name, and a tombstone is left although another
        run FINISHED that started after the tombstone was made and after the run whose suffix it carries was finished (G before) or
        provably dead (more than BUDGET after its start).  It is what "no tombstone survives a run" means when runs may die.

LOSS and SHORTGRACE are the repository model's.  With G = 0, SHORTGRACE cannot fire: the grace is the trash's job (D12).
"""
from __future__ import annotations

import sys
import time
from collections import deque


def model(flags, G, TMAX, BUDGET=1, nhk=2, cap=3_000_000, per_hk=None):
    flags = frozenset(flags)
    RUNS_PER_HK = per_hk or (2 if nhk == 1 else 1)
    nruns = nhk * RUNS_PER_HK
    start = (0, True, frozenset(), (None,) * nruns, (None,) * nhk, 0, False)

    def runs_of(i):
        return [i + nhk * j for j in range(RUNS_PER_HK)]

    def adoptable(runs_seen, r, rt):
        st = runs_seen[r]
        if st is None:
            return False
        if "adopt-any" in flags:
            return True
        if st[1] is not None:
            return "adopt-finished" in flags
        return rt - st[0] > BUDGET

    def steps(s):
        now, present, tombs, runs, hks, need, sg = s
        if now < TMAX:
            yield "tick", (now + 1, present, tombs, runs, hks, need, sg)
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
                if "no-adopt" not in flags:
                    for t in sorted(seen & tombs, key=repr):
                        if t[0] != r and adoptable(runs_seen, t[0], rt):
                            nt.discard(t)
                            a = (r, t[1], None)
                            nt.add(a)
                            nmine.add(a)
                            label.append(f"adopts {t[0]}'s tombstone")
                yield f"H{i} r{r} " + (", ".join(label) or "renames nothing"), put(("RR", r, rt, keep, seen, frozenset(nmine), frozenset(nmade), runs_seen, nlate),
                                                                                  present=npres, tombs=frozenset(nt))
            elif ph == "RR":
                k2 = keep if "no-reread" in flags else (keep or need >= 1)
                back = (mine | seen) & tombs if k2 and not present else frozenset()     # the code renames back only when ``<sha>`` is not listed (overlay_gc._run)
                npres = present or bool(back)
                yield f"H{i} r{r} re-reads (keep={k2})" + (f", renames back {len(back)}" if back else ""), put(("D", r, rt, (k2, present), seen, mine - back, made, runs_seen, nlate),
                                                                                                                   present=npres, tombs=tombs - back)
                if back and "rescue-may-fail" in flags:
                    yield f"H{i} r{r} re-reads (keep={k2}), its renames back do not land", put(("D", r, rt, (k2, present), seen, mine, made, runs_seen, nlate))
            elif ph == "D":
                keep, own_listed = keep
                old, own = set(), set()
                if own_listed and "dup-own" in flags:
                    own |= set(mine & tombs)              # fold of 3c into _delete_own: h is listed under its own name in the proved settle state
                if own_listed and "dup-old" in flags:     # 3c as built: another finished run's tombstone a grace old, h listed beside it
                    for t in seen & tombs:
                        st = runs_seen[t[0]]
                        if t[0] != r and st is not None and st[1] is not None and rt - st[1] >= G:
                            old.add(t)
                if not keep:
                    if "no-old" not in flags:
                        for t in seen & tombs:
                            if t[0] == r:
                                continue
                            st = runs_seen[t[0]]
                            if st is not None and st[1] is not None and rt - st[1] >= G:
                                old.add(t)
                    if "delete-own" in flags:
                        own = set(mine & tombs)
                nsg = sg or any(now - t[1] < G for t in old)
                yield f"H{i} r{r} deletes {len(old)} old + {len(own)} own tombstone(s)", put(("F", r, rt, keep, seen, mine, made, runs_seen, nlate),
                                                                                             tombs=tombs - old - own, sg=nsg)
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
        if (need == 0 or present) and tombs and all(x is None for x in hks):
            for t in tombs:
                owner = runs[t[0]]
                for j, r2 in enumerate(runs):
                    if r2 is None or r2[1] is None or j == t[0] or owner is None or r2[0] <= t[1]:
                        continue
                    settled = (owner[1] is not None and r2[0] - owner[1] > G) or (owner[1] is None and r2[0] - owner[0] > BUDGET)
                    if settled:                           # a later run that FINISHED saw this tombstone under a suffix whose run was finished (a grace ago) or provably dead
                        out.append("LEAK")
                        break
                if "LEAK" in out:
                    break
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


B1 = {"delete-own"}
TODAY = B1 | {"dup-old"}                       # the code: _delete_own + adoption + 3a (grace from the done file) + 3c (dup, finished runs a grace old)
ONE = B1 | {"no-old", "adopt-finished", "dup-own"}     # proposed: one rule (adopt dead or finished, delete own; 3c folded in; no 3a)
ROWS = [
    # (name, flags, G, TMAX, BUDGET, nhk, per_hk)
    ("TODAY, 1 hk x3, G=0", TODAY, 0, 7, 1, 1, 3),
    ("TODAY, 1 hk x3, G=2", TODAY, 2, 7, 1, 1, 3),
    ("TODAY, 2 hk x1, G=0", TODAY, 0, 6, 1, 2, 1),
    ("TODAY + rescue-may-fail, 1 hk x3, G=0", TODAY | {"rescue-may-fail"}, 0, 7, 1, 1, 3),
    ("TODAY - 3c, 1 hk x3, G=0", B1, 0, 7, 1, 1, 3),
    ("TODAY - adoption, 1 hk x3, G=0", TODAY | {"no-adopt"}, 0, 7, 1, 1, 3),
    ("TODAY - 3a, 1 hk x3, G=0", TODAY | {"no-old"}, 0, 7, 1, 1, 3),
    ("ONE, 1 hk x3, G=0", ONE, 0, 7, 1, 1, 3),
    ("ONE + rescue-may-fail, 1 hk x3, G=0", ONE | {"rescue-may-fail"}, 0, 7, 1, 1, 3),
    ("ONE, 2 hk x1, G=0", ONE, 0, 6, 1, 2, 1),
    ("ONE + overrun + rescue-may-fail, 2 hk x1, G=0", ONE | {"overrun", "rescue-may-fail"}, 0, 6, 1, 2, 1),
    ("ONE - dup-own, 1 hk x3, G=0", ONE - {"dup-own"}, 0, 7, 1, 1, 3),
    ("ONE - adopt-finished (dead only), 1 hk x3, G=0", ONE - {"adopt-finished"}, 0, 7, 1, 1, 3),
    ("hazard: ONE, no re-read, 2 hk x1", ONE | {"no-reread"}, 0, 6, 1, 2, 1),
    ("hazard: ONE, tombstone taken for presence, 2 hk x1", ONE | {"tomb-is-presence"}, 0, 6, 1, 2, 1),
]


def main(argv):
    show_trails = "--trails" in argv
    only = [a for a in argv[1:] if not a.startswith("--")]
    for name, flags, G, T, B, n, per in ROWS:
        if only and not any(o in name for o in only):
            continue
        t0 = time.time()
        states, found, gone = model(flags, G, T, B, n, per_hk=per)
        print(f"{name:62s} TMAX {T}: {states:>8} states, gone in {gone:>6}: {verdict(found)}  [{time.time() - t0:.1f}s]", flush=True)
        if show_trails:
            for k, tr in found.items():
                if k != "UNFINISHED":
                    print(f"   {k}:")
                    show(tr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
