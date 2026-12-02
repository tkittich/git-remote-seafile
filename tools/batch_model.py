"""An exhaustive small model of a **batched put** (``DESIGN_BATCHED_TRANSFER.md`` sections 9 to 11) beside today's put and one housekeeper.  Written from Opus's round 29 review model, extended
for revision 3.  Stdlib only; ``tests/test_batch_model.py`` runs every configuration; ``python tools/batch_model.py [-v]``.

One object X (its hash name).  Two machines put X; one housekeeper (two tombstone runs at most) may tombstone X and, on its re-read, rescue or delete; it also removes the staging folder of a put
whose pending file has expired **before** it deletes that pending file.  Contents: "g" the right bytes, "b" other bytes of the same size, "t" a truncated part.  Names in ``blobs/xx``: "X", the
numbered copies "X1"/"X2" (``X (1)``), the tombstone "T".

Actor programs (each step is one request or one decision; a machine may crash before any step): "B" = staging, list staging, batch move, confirm, layer (the design); "A" = POST straight to X
(rejected); "OLD" = today's ``Store.put``.

Flags (the design is ``DESIGN``; each hazard removes one rule or adds one fault, and must make its predicate fire or the rule is not needed):
  src-change, trunc, lost-move, dup-move  source and server faults (F9: a move may answer 200 and move nothing, or land twice)
  hash-sent         the client hashes each part's bytes as sent         trust-status   the move's 200 is taken as presence (no confirm listing)
  unproved-confirm  the confirm may be answered by a listing from before X was tombstoned (a lagging replica, F16)
  put-dedupe        after its confirm the put deletes the copies with X's file id      hk-copies   the housekeeper does the same for copies a dead put left
  orphan-staging    the housekeeper removes a staging folder that has no pending file (a suspended put made it after its pending file was gone)
  orphan-copies     the housekeeper handles ``X (N)`` when X is gone: renamed onto X when kept, deleted when not
  sweep-age         the housekeeper removes a live put's staging folder (an age rule)

Predicates, in final states (every machine done, crashed or failed, the housekeeper idle):
  LOSS          a counted layer names X and no copy of X with the right bytes is in blobs/
  NAMED-ABSENT  a counted layer names X and X is not under its own name with the right bytes
  NAMED-WRONG   a counted layer names X and X under its own name holds other bytes of the right size
  LEAK          a numbered copy is left that nothing collects
  STUCK         (progress) nothing is left to do and a staging folder or an expired pending file remains: no housekeeper step would ever remove it

Not modelled: latency and the run budget, more than one object, a kill sweep at every request index (those are tests of the built code).
"""
from __future__ import annotations

import sys
from collections import deque

NAMES = ("X", "X1", "X2", "T")


def model(kinds, flags, init=None):
    flags = frozenset(flags)
    n = len(kinds)
    blobs0 = {} if init is None else {"X": init}
    # state: blobs (sorted tuple), per machine (pc, pend, layer, staging, aux, tries), hk (phase, runs), trunc_used
    start = (tuple(sorted(blobs0.items())), tuple(("start", "none", None, None, None, 0) for _ in range(n)), ("idle", 0), False)

    def freeze(b):
        return tuple(sorted(b.items()))

    def copy_slot(b):
        for c in ("X1", "X2"):
            if c not in b:
                return c
        return None

    def land(b, content):
        """A write onto X with replace=0, a rename or a batch move: the name if free, else a numbered copy (F9, F19)."""
        b = dict(b)
        if "X" not in b:
            b["X"] = content
        else:
            c = copy_slot(b)
            if c:
                b[c] = content
        return b

    def keep(ms, b):
        return any(m[1] == "live" for m in ms) or any(m[2] == "counted" for m in ms)

    def post_contents(trunc_used):
        out = ["g"]
        if "src-change" in flags and "hash-sent" not in flags:
            out.append("b")
        if "trunc" in flags and not trunc_used:
            out.append("t")
        return out

    def steps(s):
        bt, ms, hk, tu = s
        b = dict(bt)

        def S(i=None, m=None, **kw):
            nms = list(ms)
            if i is not None:
                nms[i] = m
            return (freeze(kw.get("b", b)), tuple(nms), kw.get("hk", hk), kw.get("tu", tu))

        for i, (pc, pend, layer, stg, aux, tries) in enumerate(ms):
            kind = kinds[i]
            M = f"M{i + 1}({kind})"

            def mm(**k):
                d = dict(pc=pc, pend=pend, layer=layer, stg=stg, aux=aux, tries=tries)
                d.update(k)
                return (d["pc"], d["pend"], d["layer"], d["stg"], d["aux"], d["tries"])

            if pend == "live" and (layer is None or pc in ("crashed", "failed")):
                yield f"{M}: its pending file expires (a suspended or dead machine)", S(i, mm(pend="exp"))
            if pc in ("done", "crashed", "failed"):
                continue
            if pc != "start":
                yield f"{M} crashes", S(i, mm(pc="crashed"))
            if pc == "start":
                yield f"{M} writes its pending file (witnessed)", S(i, mm(pc="presence", pend="live"))
            elif pc == "presence":
                if b.get("X") in ("g", "b"):          # the presence check compares sizes only (proved_presence, Store.put)
                    yield f"{M} presence: X listed at its size, no upload", S(i, mm(pc="layer"))
                else:
                    yield f"{M} presence: X absent or wrong size", S(i, mm(pc="send"))
            elif pc == "send":
                for c in post_contents(tu):
                    ntu = tu or c == "t"
                    if kind == "B":
                        yield f"{M} POSTs X to its staging ({c})", S(i, mm(pc="liststg", stg=c), tu=ntu)
                    elif kind == "A":
                        yield f"{M} POSTs X straight to blobs ({c})", S(i, mm(pc="listA"), b=land(b, c), tu=ntu)
                    else:  # OLD: the temporary is hashed as sent, so "b" never gets a name; a truncated temp is caught by the listed size
                        if c == "g":
                            yield f"{M} uploads its temporary and renames it onto X", S(i, mm(pc="listOLD", aux=_landing(b)), b=land(b, "g"))
            elif pc == "liststg":
                if stg is None:
                    yield f"{M} lists staging: X is gone (swept)", S(i, mm(pc="send" if tries < 1 else "failed", tries=tries + 1))
                elif stg in ("g", "b"):
                    yield f"{M} lists staging: X at its size", S(i, mm(pc="move"))
                else:
                    yield f"{M} lists staging: X at another size, sends again", S(i, mm(pc="send" if tries < 1 else "failed", tries=tries + 1, stg=None))
            elif pc == "move":
                if stg is None:
                    yield f"{M} batch move: the source is gone, 200, nothing moved", S(i, mm(pc="confirm"))
                else:
                    nb = land(b, stg)
                    yield f"{M} batch move lands", S(i, mm(pc="confirm", stg=None), b=nb)
                    if "dup-move" in flags:
                        yield f"{M} batch move lands TWICE (two moves of one source)", S(i, mm(pc="confirm", stg=None), b=land(nb, stg))
                    if "lost-move" in flags:
                        yield f"{M} batch move answers 200 and moves nothing", S(i, mm(pc="confirm"))
            elif pc == "confirm":
                if "unproved-confirm" in flags and "X" not in b and init is not None:
                    yield f"{M} confirm from a stale listing: it shows the X that was there before", S(i, mm(pc="layer"))
                if "trust-status" in flags:
                    yield f"{M} trusts the move's 200", S(i, mm(pc="layer"))
                elif b.get("X") in ("g", "b"):
                    nb = b
                    if "put-dedupe" in flags:
                        nb = {k: v for k, v in b.items() if not (k in ("X1", "X2") and v == b["X"])}
                    yield f"{M} confirm listing: X at its size" + (", deletes the copies with its id" if nb != b else ""), S(i, mm(pc="layer"), b=nb)
                else:
                    yield f"{M} confirm listing: X not there, stages again", S(i, mm(pc="send" if tries < 1 else "failed", tries=tries + 1))
            elif pc == "listA":
                if b.get("X") == "t":
                    yield f"{M} lists blobs: X at another size, will delete it", S(i, mm(pc="delA"))
                elif b.get("X") in ("g", "b"):
                    yield f"{M} lists blobs: X at its size", S(i, mm(pc="layer"))
                else:
                    yield f"{M} lists blobs: X absent, re-sends singly", S(i, mm(pc="send" if tries < 1 else "failed", tries=tries + 1))
            elif pc == "delA":
                nb = {k: v for k, v in b.items() if k != "X"}
                yield f"{M} deletes X by name (decided from its listing; X now holds {b.get('X')})", S(i, mm(pc="send" if tries < 1 else "failed", tries=tries + 1), b=nb)
            elif pc == "listOLD":
                ours = aux
                if ours == "X":
                    yield f"{M} lists: its rename landed on X", S(i, mm(pc="layer" if b.get("X") == "g" else "failed"))
                elif b.get("X") in ("g", "b"):
                    nb = {k: v for k, v in b.items() if k != ours}
                    yield f"{M} lists: X at its size, deletes its copy {ours}", S(i, mm(pc="layer"), b=nb)
                elif "X" not in b:                    # _commit_object: no object under the name, nothing to delete; our copy is renamed onto it
                    yield f"{M} lists: X absent, will rename {ours} onto X", S(i, mm(pc="renOLD"))
                else:                                 # the re-list right before the delete (payload_upload.py:387) is folded into this decision; the delete is a later request
                    yield f"{M} lists: X damaged, will delete it and rename {ours} onto X", S(i, mm(pc="delOLD"))
            elif pc == "delOLD":
                nb = {k: v for k, v in b.items() if k != "X"}
                yield f"{M} deletes X by name (X now holds {b.get('X')})", S(i, mm(pc="renOLD"), b=nb)
            elif pc == "renOLD":
                ours = aux
                if ours in b and "X" not in b:
                    nb = dict(b)
                    nb["X"] = nb.pop(ours)
                    yield f"{M} renames {ours} onto X", S(i, mm(pc="layer"), b=nb)
                else:
                    yield f"{M} rename of {ours} fails", S(i, mm(pc="failed"))
            elif pc == "layer":
                yield f"{M} writes its layer ({'counted' if pend == 'live' else 'LATE: ignored'})", S(i, mm(pc="rmpend", layer="counted" if pend == "live" else "late"))
            elif pc == "rmpend":
                yield f"{M} deletes its pending file", S(i, mm(pc="done", pend="none"))
        # --- the housekeeper ---
        phase, runs = hk
        if phase == "idle":                                   # cleanup after an expired put: not bounded by the tombstone runs
            for i, m in enumerate(ms):
                if m[1] == "exp":
                    nms = list(ms)
                    if "pending-first" in flags:
                        nms[i] = (m[0], "none", m[2], m[3], m[4], m[5])
                        yield f"H deletes M{i + 1}'s expired pending file (staging not looked at)", (freeze(b), tuple(nms), hk, tu)
                    else:
                        nms[i] = (m[0], "none", m[2], None, m[4], m[5])
                        yield f"H removes M{i + 1}'s staging folder, then its expired pending file", (freeze(b), tuple(nms), hk, tu)
        if phase == "idle":
            for i, m in enumerate(ms):
                if "orphan-staging" in flags and m[1] == "none" and m[3] is not None:
                    nms = list(ms)
                    nms[i] = (m[0], m[1], m[2], None, m[4], m[5])
                    yield f"H removes the staging folder of M{i + 1}, which has no pending file", (freeze(b), tuple(nms), hk, tu)
            copies = [k for k in ("X1", "X2") if k in b]
            if "orphan-copies" in flags and "X" not in b and "T" not in b and copies:
                nb = dict(b)
                if keep(ms, b):
                    nb["X"] = nb.pop(copies[0])
                    yield f"H renames {copies[0]} onto X (a kept object found only as a numbered copy)", S(b=nb)
                else:
                    nb.pop(copies[0])
                    yield f"H deletes {copies[0]}, a numbered copy of an object that is gone and not kept", S(b=nb)
        if phase == "idle" and runs < 2:
            if "X" in b and not keep(ms, b):
                nb = dict(b)
                nb["T"] = nb.pop("X")
                yield "H reads (X due), tombstones X", S(b=nb, hk=("tomb", runs + 1))
            if "sweep-age" in flags:
                for i, m in enumerate(ms):
                    if m[3] is not None:
                        nms = list(ms)
                        nms[i] = (m[0], m[1], m[2], None, m[4], m[5])
                        yield f"H sweeps M{i + 1}'s staging folder", (freeze(b), tuple(nms), (phase, runs + 1), tu)
        if phase == "tomb":
            nb = dict(b)
            if keep(ms, b):
                t = nb.pop("T")
                if "X" not in nb:
                    nb["X"] = t
                    what = "rescues T onto X"
                elif nb["X"] == t:
                    what = "deletes T (a duplicate: X has its id)"
                else:
                    nb["T"] = t
                    what = "leaves T (X has another id)"
            else:
                nb.pop("T")
                what = "deletes T"
            yield f"H re-reads, {what}", S(b=nb, hk=("idle", runs))
        if phase == "idle" and "hk-copies" in flags and "X" in b and any(b.get(k) == b["X"] for k in ("X1", "X2")):
            nb = {k: v for k, v in b.items() if not (k in ("X1", "X2") and v == b["X"])}
            yield "H deletes the numbered copies with X's file id (I7)", S(b=nb)

    def final(s):
        bt, ms, hk, _ = s
        return hk[0] == "idle" and all(m[0] in ("done", "crashed", "failed") for m in ms)

    def preds(s):
        bt, ms, _, _ = s
        b = dict(bt)
        out = set()
        if any(m[2] == "counted" for m in ms):
            if not any(b.get(k) == "g" for k in NAMES):
                out.add("LOSS")
            if b.get("X") != "g":
                out.add("NAMED-ABSENT" if b.get("X") != "b" else "NAMED-WRONG")
        collectable = "hk-copies" in flags and "X" in b
        orphaned = "orphan-copies" in flags and "X" not in b and "T" not in b
        if not orphaned and any(k in b and not (collectable and b[k] == b["X"]) for k in ("X1", "X2")):
            out.add("LEAK")                   # a copy no collector step would remove (with hk-copies: one whose id is not X's, or X is not listed)
        return out

    def stuck(s):
        return any(m[3] is not None or m[1] == "exp" for m in s[1])

    seen = {start: None}
    q = deque([start])
    found = {}
    while q:
        s = q.popleft()
        if final(s):
            for p in preds(s):
                found.setdefault(p, s)
        nexts = list(steps(s))
        if final(s) and stuck(s) and all(t == s for _, t in nexts):
            found.setdefault("STUCK", s)
        for label, t in nexts:
            if t not in seen:
                seen[t] = (s, label)
                q.append(t)

    def trail(s):
        out = []
        while seen[s] is not None:
            s, label = seen[s]
            out.append(label)
        return list(reversed(out))

    return len(seen), {p: trail(s) for p, s in found.items()}


def _landing(b):
    return "X" if "X" not in b else ("X1" if "X1" not in b else "X2")


#: The design (revision 3): hashed as sent, a confirm listing that is proved, the copies collected by the put and by the housekeeper, the server's faults on.
DESIGN = frozenset({"hash-sent", "lost-move", "dup-move", "put-dedupe", "hk-copies", "orphan-staging", "orphan-copies"})
#: (name, kinds, flags, X at the start, the predicates that must be found; empty means SAFE)
CONFIGS = [
    ("the design, two batched puts", ("B", "B"), DESIGN, None, frozenset()),
    ("the design, X due at the start", ("B", "B"), DESIGN, "g", frozenset()),
    ("the design beside today's put, a truncated part", ("B", "OLD"), DESIGN | {"trunc"}, "g", frozenset()),
    ("hazard: staging checked by size only", ("B", "B"), (DESIGN - {"hash-sent"}) | {"src-change"}, None, frozenset({"LOSS", "NAMED-WRONG"})),
    ("hazard: the move's 200 trusted", ("B", "B"), DESIGN | {"trust-status"}, None, frozenset({"LOSS"})),
    ("hazard: an unproved confirm", ("B", "B"), DESIGN | {"unproved-confirm"}, "g", frozenset({"NAMED-ABSENT"})),
    ("hazard: no collector for copies", ("B", "B"), DESIGN - {"put-dedupe", "hk-copies"}, None, frozenset({"LEAK"})),
    ("hazard: no rule for a staging folder without a pending file", ("B", "B"), DESIGN - {"orphan-staging"}, None, frozenset({"STUCK"})),
    ("hazard: no rule for a numbered copy without its original", ("B", "B"), DESIGN - {"orphan-copies"}, "g", frozenset({"LEAK"})),
    ("as built (6fa3176 plus round 30): no weekly collectors for copies, pending file deleted before staging is swept", ("B", "B"), (DESIGN - {"hk-copies", "orphan-copies"}) | {"pending-first"}, "g",
     frozenset({"LEAK"})),
    ("hazard: option A, direct, a truncated part, beside today's put", ("A", "OLD"), frozenset({"trunc"}), None, frozenset({"NAMED-ABSENT"})),
]


def main():
    verbose = "-v" in sys.argv
    bad = 0
    for name, kinds, flags, init, want in CONFIGS:
        states, found = model(kinds, flags, init)
        ok = (not found) if not want else want <= set(found)
        bad += 0 if ok else 1
        print(f"{'ok  ' if ok else 'FAIL'} {name}: {states} states: " + (", ".join(sorted(found)) or "SAFE"))
        if verbose or not ok:
            for predicate, trail in found.items():
                print(f"   {predicate} trail:")
                for k, step in enumerate(trail, 1):
                    print(f"     {k:2}. {step}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
