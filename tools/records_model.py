#!/usr/bin/env python3
"""Two machines delete the same path, ``undo PATH``, and the keep set as one function over entries (BLOB_FOR_A_PERSON.md draft 10, sections 3, 4(5), 7).

Stdlib only.  Opus's round 14 script (``two_deletes``), adopted.  tools/pending_model.py has one delete record R; the draft says "two machines that
delete the same path each write a record, and ``undo PATH`` removes all the unexpired ones", ``delete`` prints "the exact undo command and its last
date", and the keep set is "every layer's entries minus what a delete record past its ``free-after`` hides ...".  This model asks what those sentences
mean with two records.

World: layer L0 names p -> h.  Events, at most one of each kind per tick, in every order over ticks 0..T:
  d1, d2   machine 1 / 2 writes a delete record of p (once each); free-after = t + WAIT; it prints "undo until <date>"
  put      machine 2 puts p again (object hp), once, newer than any record written before it
  undo     ``undo p`` (any machine): cancels per the UNDO rule; reported "done" if it cancelled anything
  hk       housekeeping frees every object the KEEP rule does not keep (atomic: this model is about the function, not the race)
Predicates: LOSS (the view names a freed object); EARLY (before a printed date, the bytes the delete hid are freed); HOLLOW (an ``undo`` said "done" and
the path is still hidden).

KEEP rules   lit: an entry is dropped when ANY uncancelled record past its free-after hides it;  all: only when EVERY uncancelled record that hides it is past
UNDO rules   own: draft 9: cancel the uncancelled records naming p with free-after > now;  min: **draft 10**: a path's undo date is the EARLIEST free-after
             among the uncancelled records that hide its newest hidden layer; ``delete`` prints that date (and a delete of a path that is already
             hidden writes nothing, and prints the existing date); ``undo`` cancels every uncancelled record naming p until then

    python tools/records_model.py
"""
import itertools
import sys

WAIT, T = 3, 7


def run(keep, undo):
    bad = {}
    nodes = [0]

    def view(st):
        recs, layers = st["recs"], st["layers"]
        live = [r for r in recs if not r["x"]]
        vis = [L for L in layers if not any(r["seq"] > L["seq"] for r in live)]
        return max(vis, key=lambda L: L["seq"])["obj"] if vis else None

    def hidden_by(st, L):
        return [r for r in st["recs"] if not r["x"] and r["seq"] > L["seq"]]

    def kept(st, L, now):
        hs = hidden_by(st, L)
        if not hs:
            return True
        past = [r for r in hs if now >= r["fa"]]
        return not past if keep == "lit" else len(past) < len(hs)

    def undo_date(st):          # for "min": the earliest free-after among records hiding the newest hidden layer
        hid = [L for L in st["layers"] if hidden_by(st, L)]
        if not hid:
            return None
        L = max(hid, key=lambda L: L["seq"])
        return min(r["fa"] for r in hidden_by(st, L))

    def step(st, ev, now):
        st = {"recs": [dict(r) for r in st["recs"]], "layers": [dict(L) for L in st["layers"]], "freed": set(st["freed"]),
              "promises": list(st["promises"]), "log": st["log"] + [f"t={now} {ev}"], "seq": st["seq"], "done": set(st["done"])}
        if ev in ("d1", "d2"):
            before = view(st)                   # what this delete removes from the view (nothing, if p was already hidden)
            st["seq"] += 1
            r = {"m": ev, "seq": st["seq"], "fa": now + WAIT, "x": False}
            st["recs"].append(r)
            date = r["fa"] if undo == "own" else undo_date(st)
            st["promises"].append((ev, date, frozenset([before] if before else [])))
            st["count"] = st.get("count", 0)
        elif ev == "put":
            st["seq"] += 1
            st["layers"].append({"seq": st["seq"], "obj": "hp"})
        elif ev == "undo":
            names = [r for r in st["recs"] if not r["x"]]
            if undo == "own":
                c = [r for r in names if r["fa"] > now]
            else:
                d = undo_date(st)
                c = names if (d is not None and now < d) else []
            if not c:
                return None          # refused: nothing to check
            for r in c:
                r["x"] = True
            newest = max(st["layers"], key=lambda L: L["seq"])
            if hidden_by(st, newest):          # undo said "done" and the path is still not back
                st["hollow"] = now
        elif ev == "hk":
            for L in st["layers"]:
                if not kept(st, L, now):
                    st["freed"].add(L["obj"])
        st["done"].add(ev if ev in ("d1", "d2", "put") else "")
        return st

    def hidden_by_any(st):
        return [L for L in st["layers"] if hidden_by(st, L)]

    def check(st, now):
        v = view(st)
        if v is not None and v in st["freed"]:
            bad.setdefault("LOSS", st["log"])
        for m, d, objs in st["promises"]:
            if d is not None and now < d and objs & st["freed"]:
                bad.setdefault("EARLY", st["log"])
        if "hollow" in st:
            bad.setdefault("HOLLOW", st["log"])

    def go(st, now):
        nodes[0] += 1
        check(st, now)
        if now > T:
            return
        # one person event per tick (or none), then an eager housekeeper (the worst case for freeing)
        for e in [None] + [e for e in ("d1", "d2", "put") if e not in st["done"]] + ["undo"]:
            s2 = st if e is None else step(st, e, now)
            if s2 is None:
                continue
            check(s2, now)
            s2 = step(s2, "hk", now)
            check(s2, now)
            go(s2, now + 1)

    go({"recs": [], "layers": [{"seq": 0, "obj": "h"}], "freed": set(), "promises": [], "log": [], "seq": 0, "done": set()}, 0)
    bad["_nodes"] = nodes[0]
    return bad


def dedup():
    """One object under two names (deduplication: 'the same bytes are stored once'): ``delete a`` past its free-after.  The keep set's "minus" taken
    over objects frees what ``b`` still names; taken over entries (layer, path) it does not.  Returns {rule: the objects a reading still names that it frees}."""
    entries = {("L1", "a"): "h", ("L2", "b"): "h", ("L2", "c"): "g"}
    hidden = {("L1", "a")}                                   # by a delete record of `a` past its free-after
    readable = {o for e, o in entries.items() if e not in hidden}
    by_object = set(entries.values()) - {entries[e] for e in hidden}
    by_entry = {o for e, o in entries.items() if e not in hidden}
    return {name: sorted(readable - keep) for name, keep in (("minus over objects", by_object), ("minus over entries", by_entry))}


def main():
    for name, bad in dedup().items():
        print(f"== dedup, {name}: {'LOSS of ' + str(bad) if bad else 'SAFE'}")
    for keep in ("lit", "all"):
        for undo in ("own", "min"):
            bad = run(keep, undo)
            n = bad.pop("_nodes")
            print(f"== keep {keep}, undo {undo} ({n} nodes): {sorted(bad) or 'SAFE'}")
            for k, log in sorted(bad.items()):
                print(f"   {k}: {' | '.join(log)}")


if __name__ == "__main__":
    main()
