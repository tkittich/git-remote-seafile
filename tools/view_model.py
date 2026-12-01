#!/usr/bin/env python3
"""An exhaustive small model of the overlay view of the blob redesign (BLOB_FOR_A_PERSON.md draft 11, sections 2, 5 and 7).

Stdlib only.  Grown from the round 11 and 12 review models (Opus), with the rules made switchable so that each rule has an
*ablation*: a rule with no ablation that goes red is a rule nothing checks (the pattern of tools/protocol_model.py).

One machine runs every sequence of up to DEPTH commands:
  put x | put d | put f | put t   a short put (lands at once): the file d/x, the folder d (complete for d/), the file d, the loose top file t;
  put T                   the binding's own folder put (``put ~``): every entry in it (d now holds only x), the subfolder d complete for itself, loose files added;
                          **never complete for the top** (section 5 rule 2: ``top`` below); the loose file t, deleted locally, stays in the view;
  B d | B x ... E | X | R a long put: B hashes it, claims ``seq`` and writes its pending file; E lands the layer; X its pending file
                          expires and housekeeping removes it; R the put wakes and writes a new pending file (rule 4 of section 4);
  del P | undo P          a delete record for a path; ``undo`` removes every record naming it;
  dela N | unda N         ``delete --at ID`` / ``undo --at ID`` of a layer;
  tick                    the server's clock moves.
Every id order is tried (ids are hashes).  ``seq`` is claimed when the pending file is written and kept by the layer; the order is
(seq, id); a delete record hides the path in layers older than itself.

Rules (``Cfg``); the defaults are draft 11:
  counter  "all"     seq counts layers, delete records and pending files;  "layers": layers and pending only (draft 6)
  hide     "seq"     a delete hides the path in layers older than itself (a later put shows again);  "all": in every layer
                     (draft 6's literal "from every layer");  "off": a delete hides nothing
  rule4    True      a newer entry at p/c shadows an older file at p (the view is always a tree)
  repend   "restart" a put whose pending expired keeps its seq unless the listing shows another file at or above it; "keep": always
                     keeps it;  "new": always takes a new one
  at_date  "dall"    delete records apply to every --at DATE reading;  "dfilt": only those listed at or before DATE
  at_id    "front"   --at ID is the layer and everything it had seen (its ``front``: the puts still pending **when its ``seq`` was
                     claimed**, and again when a re-pend claims a new one);  "plain": every layer with a smaller (seq, id)
  top      True      a put of the binding's own folder is never complete for the top (False: it clears what the other puts stored)
  complete True      a put of a folder is complete for it (False: a folder put only adds)
  rule4a   True      a newer file at p shadows everything older under p/ (the first half of rule 4; ``rule4`` is the second half)

Checks: ``now`` (the view equals the replay of what the person did, in hashing order), ``at`` (the same at every listed second),
``tree`` (no path under a file), ``atid`` (without deletes, ``--at ID`` read when ID landed equals ``--at ID`` read at the end),
``atsep`` (two ``--at DATE`` readings with no layer landing between them agree: delete records apply to every reading, ``dall``).
Two machines (overlapping claims; ``--at ID`` stable) and "already there" with a put in flight are in the archived claims_model (grs-specs/archive-models).
**``front`` and the parents of draft 11 are the same on one machine** (a layer pending at a claim is in ``front``, a landed one is a parent), so this
model's ``atid`` is right for one machine; ``--at ID`` with two machines, deletes and undos is the archived parents_model (grs-specs/archive-models).  The undo record is not here:
``undo`` removes the record (equivalent for one machine; a cancelled record applies to no reading).
``hidden`` is information, not a violation: a put that landed already hidden by a delete made during it (the put says so).

    python tools/view_model.py [DEPTH]          # default 4: about 15 seconds per configuration; depth 5 (the two repend ablations) without ``t`` and ``T``
"""

from __future__ import annotations

import itertools
import sys
from dataclasses import dataclass, replace

U = ("d", "d/x", "d/y", "t")
PUTS = {"x": ({"d/x"}, ()), "d": ({"d/x", "d/y"}, ("d",)), "f": ({"d"}, ()), "t": ({"t"}, ()), "T": ({"d/x"}, ("d",))}
DELS = ("d/x", "d")


def under(p, q):
    return q == "" or p == q or p.startswith(q + "/")


@dataclass(frozen=True)
class Cfg:
    counter: str = "all"
    hide: str = "seq"
    rule4: bool = True
    repend: str = "restart"
    at_date: str = "dall"
    at_id: str = "front"
    top: bool = True
    complete: bool = True
    rule4a: bool = True


@dataclass(frozen=True)
class O:      # L layer, P delete record (path or layer), Q pending.  front: puts still pending when it landed
    kind: str
    sid: int
    seq: int
    t: int = None
    put: int = -1
    files: tuple = ()
    complete: tuple = ()
    path: str = None
    layer: int = None
    front: tuple = ()


CFG = Cfg()
PUTSET = tuple(PUTS)               # the short puts tried; depth 5 uses a smaller set (the search is about 10 times larger per command)


def nextseq(live):
    kinds = "LPQ" if CFG.counter == "all" else "LQ"
    return max([o.seq for o in live if o.kind in kinds] + [0]) + 1


def view(live, rank, T=None, upto=None):
    key = lambda o: (o.seq, rank[o.sid])
    gone = {o.layer for o in live if o.kind == "P" and o.layer is not None}
    dels = [] if CFG.hide == "off" else [o for o in live if o.kind == "P" and o.path is not None
                                         and (T is None or CFG.at_date == "dall" or o.t <= T)]
    layers = [o for o in live if o.kind == "L" and o.sid not in gone and (T is None or o.t <= T) and (upto is None or upto(o, key))]
    if CFG.hide == "all":
        layers = [replace(s, files=tuple((p, v) for p, v in s.files if not any(under(p, q.path) for q in dels))) for s in layers]
    else:
        layers = [replace(s, files=tuple((p, v) for p, v in s.files
                                         if not any(under(p, q.path) and key(s) < key(q) for q in dels))) for s in layers]

    def covers(s, p):
        if CFG.complete and any(under(p, d) for d in s.complete):
            return True
        return any((under(p, q) if CFG.rule4a else p == q) or (CFG.rule4 and under(q, p)) for q, _ in s.files)

    out = {}
    for p in U:
        cov = [s for s in layers if covers(s, p)]
        if cov:
            v = dict(max(cov, key=key).files).get(p)
            if v is not None:
                out[p] = v
    return out


def oracle(log, T=None):          # log entries: ("put", n, files, comp, landed_t) | ("del", p, t) | ("undo", p) | ("dela"/"unda", n)
    undone, gone = set(), set()
    for i, e in enumerate(log):
        if e[0] == "undo":
            undone |= {k for k in range(i) if log[k][0] == "del" and log[k][1] == e[1]}
        if e[0] == "dela":
            gone.add(e[1])
        if e[0] == "unda":
            gone.discard(e[1])
    live_del = lambda k: log[k][0] == "del" and k not in undone and (T is None or CFG.at_date == "dall" or log[k][2] <= T)
    fs = {}
    for i, e in enumerate(log):
        if e[0] != "put" or e[1] in gone or e[4] is None or (T is not None and e[4] > T):
            continue
        files = {p: v for p, v in e[2] if not any(k > i and live_del(k) and under(p, log[k][1]) for k in range(len(log)))}
        for d in e[3]:
            fs = {p: v for p, v in fs.items() if not under(p, d)}
        for p in files:
            fs = {q: v for q, v in fs.items() if not (under(q, p) or under(p, q))}
        fs.update(files)
    return fs


def apply(st, op):
    live, now, nid, log, fl = st          # fl: (pending O, the put's log index) or (gone O, index) or None
    k, a = op
    if k == "tick":
        return live, now + 1, nid, log, fl
    if k in ("put", "B"):
        paths, comp = PUTS[a]
        n = sum(e[0] == "put" for e in log)
        layer_comp = comp + (("",) if (a == "T" and not CFG.top) else ())
        files = tuple((p, n) for p in sorted(paths))
        front = tuple(o.put for o in live if o.kind == "Q")
        if k == "put":
            return live + (O("L", nid, nextseq(live), now, n, files, layer_comp, front=front),), now, nid + 1, log + (("put", n, files, comp, now),), fl
        q = O("Q", nid, nextseq(live), put=n, files=files, complete=layer_comp, front=front)
        return live + (q,), now, nid + 1, log + (("put", n, files, comp, None),), (q, len(log))
    q, li = fl if fl else (None, None)
    if k == "X":
        return tuple(o for o in live if o is not q), now, nid, log, (replace(q, kind="gone"), li)
    if k == "R":
        seq, lg = q.seq, log
        if CFG.repend == "new" or (CFG.repend == "restart" and any(o.seq >= q.seq for o in live)):
            seq = nextseq(live)
            if CFG.repend == "restart":
                lg = log[:li] + log[li + 1:] + (log[li],)       # re-hashed: content is as of now
                li = len(lg) - 1
        nq = replace(q, kind="Q", sid=nid, seq=seq,
                     front=q.front if seq == q.seq else tuple(o.put for o in live if o.kind == "Q"))       # a new claim sees what is pending now
        return live + (nq,), now, nid + 1, lg, (nq, li)
    if k == "E":
        s = O("L", nid, q.seq, now, q.put, q.files, q.complete, front=q.front)
        lg = log[:li] + (log[li][:4] + (now,),) + log[li + 1:]
        return tuple(o for o in live if o is not q) + (s,), now, nid + 1, lg, None
    if k in ("del", "dela"):
        p = O("P", nid, nextseq(live), now, path=a if k == "del" else None,
              layer=None if k == "del" else next(o.sid for o in live if o.kind == "L" and o.put == a))
        return live + (p,), now, nid + 1, log + ((k, a, now) if k == "del" else (k, a),), fl
    if k == "undo":
        return tuple(o for o in live if not (o.kind == "P" and o.path == a)), now, nid, log + (("undo", a),), fl
    if k == "unda":
        lay = next(o.sid for o in live if o.kind == "L" and o.put == a)
        return tuple(o for o in live if not (o.kind == "P" and o.layer == lay)), now, nid, log + (("unda", a),), fl


def ops(st):
    live, now, nid, log, fl = st
    yield ("tick", None)
    for k in PUTSET:
        yield ("put", k)
    for p in DELS:
        yield ("del", p)
        yield ("undo", p)
    gone = {o.layer for o in live if o.kind == "P" and o.layer is not None}
    for o in live:
        if o.kind == "L":
            yield (("unda" if o.sid in gone else "dela"), o.put)
    if fl is None:
        for k in ("d", "x"):
            yield ("B", k)
    elif fl[0].kind == "Q":
        yield ("E", None)
        yield ("X", None)
    else:
        yield ("R", None)


def search(depth, cfg=None):
    """Every sequence of up to ``depth`` commands, every id order.  Returns ({check: (trail, ranks, got, want, pairs)}, pairs checked)."""
    global CFG, PUTSET
    CFG = cfg or Cfg()
    PUTSET = tuple(PUTS) if depth < 5 else ("x", "d", "f")
    found, cnt, n = {}, {}, [0]

    def check(st, trail):
        live, now, nid, log, fl = st
        sids = sorted(o.sid for o in live if o.kind in "LP")
        nodel = not any(e[0] in ("del", "dela", "undo", "unda") for e in log)
        for perm in itertools.permutations(range(len(sids))):
            rank = dict(zip(sids, perm))
            n[0] += 1
            bad = []
            got, want = view(live, rank), oracle(log)
            if any(q.startswith(p + "/") for p in got for q in got):
                bad.append(("tree", got, None))
            if got != want:
                bad.append(("now", got, want))
            for T in range(now + 1):
                if view(live, rank, T) != oracle(log, T):
                    bad.append(("at", (T, view(live, rank, T)), oracle(log, T)))
                    break
            for T in range(now):          # no layer lands in (T, T+1]: the two readings must agree (delete records apply to both)
                if not any(o.kind == "L" and T < o.t <= T + 1 for o in live) and view(live, rank, T) != view(live, rank, T + 1):
                    bad.append(("atsep", (T, view(live, rank, T)), (T + 1, view(live, rank, T + 1))))
                    break
            if trail and trail[-1][0] == "E":
                s = max((o for o in live if o.kind == "L"), key=lambda o: o.sid)
                if any(under(p, q.path) and (s.seq, rank[s.sid]) < (q.seq, rank[q.sid]) for p, _ in s.files for q in live
                       if q.kind == "P" and q.path):
                    cnt["hidden"] = cnt.get("hidden", 0) + 1
                    found.setdefault("hidden", (list(trail), {x: rank[x] for x in sids}, None, None))
            if nodel:
                for o in live:
                    if o.kind != "L":
                        continue
                    up = lambda s, key, o=o: key(s) <= key(o) and (CFG.at_id == "plain" or s.put not in o.front)
                    then = view(tuple(x for x in live if x.kind == "L" and x.sid <= o.sid), rank, upto=up)
                    if view(live, rank, upto=up) != then:
                        bad.append(("atid", then, view(live, rank, upto=up)))
            for v in {b[0] for b in bad}:
                cnt[v] = cnt.get(v, 0) + 1
            for v, g, w in bad:
                if v not in found:
                    found[v] = (list(trail), {x: rank[x] for x in sids}, g, w)

    def go(st, trail, d):
        if not d:
            return check(st, trail)
        for op in ops(st):
            go(apply(st, op), trail + [op], d - 1)

    for d in range(depth + 1):
        go(((), 0, 0, (), None), [], d)
    return {v: f + (cnt[v],) for v, f in found.items()}, n[0]


ABLATIONS = {                     # name -> (the rule taken away, the check that must go red, the depth at which it first does)
    "counter_without_deletes": (Cfg(counter="layers"), "now", 3),
    "delete_hides_every_layer": (Cfg(hide="all"), "now", 3),
    "delete_hides_nothing": (Cfg(hide="off"), "now", 3),
    "no_rule4_second_half": (Cfg(rule4=False), "tree", 3),
    "no_rule4_first_half": (Cfg(rule4a=False), "tree", 3),
    "a_folder_put_is_not_complete": (Cfg(complete=False), "now", 3),
    "the_binding_top_is_complete": (Cfg(top=False), "now", 3),
    "at_id_without_front": (Cfg(at_id="plain"), "atid", 3),
    "at_date_applies_only_earlier_deletes": (Cfg(at_date="dfilt"), "atsep", 3),    # the reading no check separated in draft 8: ``atsep`` does
    "repend_keeps_seq": (Cfg(repend="keep"), "now", 5),       # needs a long put, an expiry, a put and a re-pend: 5 commands (about 2 minutes)
    "repend_takes_a_new_seq_without_rehashing": (Cfg(repend="new"), "now", 5),
}


def main(argv) -> int:
    depth = int(argv[1]) if len(argv) > 1 else 4
    bad = 0
    for name, cfg in (("draft 11 (every rule)", Cfg()),) + tuple((f"without: {k}", v[0]) for k, v in ABLATIONS.items()):
        if depth < 5 and name.startswith("without: repend_"):
            print(f"== {name}: needs depth 5 (about 2 minutes); skipped at depth {depth}")
            continue
        res, n = search(depth, cfg)
        violations = {k: v for k, v in res.items() if k != "hidden"}
        print(f"== {name}: {n} (state, id order) pairs, {len(violations)} violation kind(s), put-lands-hidden {res.get('hidden', (0,) * 5)[4]}")
        for v, (trail, rank, got, want, c) in sorted(violations.items()):
            print(f"  {v} ({c} pairs): ops {trail}\n      id ranks {rank}\n      got  {got}\n      want {want}")
        if name.startswith("draft 11") and violations:
            bad = 1
    return bad


if __name__ == "__main__":
    sys.exit(main(sys.argv))
