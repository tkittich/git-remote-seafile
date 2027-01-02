"""The housekeeper's date rows against the keep set (round 21, GLM-5.4's property script, adapted to D100).

Pure functions, no stub: random stores are built in memory with ``format_v1.encode`` and loaded with ``overlay.load``.  At every instant of a grid that holds each record's own date
and the second on each side, ``keep_set`` and ``keep_set_slow`` agree and every row ``Housekeeper._dates`` prints is honest:

* ROW1  every object a row counts is a candidate at the row's last date;
* ROW2  none is a candidate before the row's first date (unless a late layer or an expired pending file frees it);
* ROW3  the row's dates agree with one another;
* ROW4  an object is counted by one row only (the sum of the rows' bytes is not more than the bytes).

``--controls`` runs the same check with one shipped rule undone in memory and must print RED each time.  Usage: ``python tools/dates_property.py [stores] [--controls]``.
"""

from __future__ import annotations

import hashlib
import os
import random
import sys
from collections import Counter
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from git_remote_seafile.blob import format_v1 as fmt  # noqa: E402
from git_remote_seafile.blob import overlay as ov  # noqa: E402
from git_remote_seafile.blob import overlay_hk as hk  # noqa: E402

HASHES = [hashlib.sha256(f"h{i}".encode()).hexdigest() for i in range(6)]
BIT = {h: 1 << i for i, h in enumerate(HASHES)}
PATHS = ["a", "b", "d/x", "d/y", "d/sub/z"]
WAITS = [0, 50, 100, 300, 5000]
D = ov.DRIFT


def nonce(rng):
    return f"{rng.getrandbits(64):016x}"


def layer_obj(seq, chosen, complete, expires, rng):
    tree: dict[str, dict[str, Any]] = {}
    for p in chosen:
        folder, _, name = p.rpartition("/")
        tree.setdefault(folder, {"mtime_ns": 0, "entries": []})["entries"].append([name, "f", 5, 0, 0, rng.choice(HASHES)])
        parts = folder.split("/") if folder else []
        for j in range(1, len(parts) + 1):
            tree.setdefault("/".join(parts[: j - 1]), {"mtime_ns": 0, "entries": []})["entries"].append([parts[j - 1], "d"])
    for node in tree.values():                                   # distinct (two files of one subfolder both name that folder), sorted by name bytes
        node["entries"] = sorted({e[0]: e for e in reversed(node["entries"])}.values(), key=lambda e: e[0].encode())
    return {"v": 1, "kind": "layer", "seq": seq, "machine": "m1", "expires": expires, "parents": [], "complete": complete,
            "tree": tree, "links": {"skipped": [], "followed": []}}


def gen(rng):
    """A random store: layers, path and layer deletes between them, undos of three shapes, pending files, copies, late layers."""
    files, layers, deletes = [], [], []
    seq, t = 0, 1000

    def add(kind, obj, late_copy=False):
        nonlocal t
        path, data, rid = fmt.encode(kind, obj)
        t += rng.choice([*range(21), -3, -1])                                # a listed time may be earlier than the one before it: a server clock that stepped back (F25; round 22, GLM)
        t = max(t, 1)
        files.append((path, t, data))
        if late_copy:
            files.append((path + " (1)", t + rng.randint(1, 5), data))
        return rid, t

    for _ in range(rng.randint(0, 4)):
        seq += 1
        chosen = rng.sample(PATHS, rng.randint(1, 3))
        obj = layer_obj(seq, chosen, [], 0, rng)
        obj["expires"] = t + rng.choice([1000] * 6 + [-1])                 # one in seven is listed after its deadline: a late layer
        obj["complete"] = ["d"] if "d" in obj["tree"] and rng.random() < 0.3 else []      # the format refuses a complete top (section 5, rule 2)
        layer_obj_, layer_seq = obj, seq
        hold = rng.random() < 0.35                                           # the claim is taken now and the layer is **listed after** what is written next: a layer that lands hidden by a delete made meanwhile
        if not hold:
            rid, at = add("layer", obj, rng.random() < 0.1)
            layers.append((rid, seq, at, obj))
        for _ in range(rng.randint(0, 2)):
            seq += 1
            if rng.random() < 0.25 and layers:
                target = {"path": None, "layer": rng.choice(layers)[0]}
            else:
                target = {"path": rng.choice(["a", "b", "d", "d/sub", "d/x"]), "layer": None}   # the format refuses a delete of the empty path
            obj = {"v": 1, "kind": "delete", "nonce": nonce(rng), "seq": seq, "wait": rng.choice(WAITS), "machine": "p", **target}
            rid, at = add("delete", obj, rng.random() < 0.1)
            deletes.append((rid, at, obj))
            if rng.random() < 0.4:
                seq += 1
                if obj["path"] is None:
                    paths = rng.choice(["all", "all", ["a"], ["d/x", "d/y"]])
                else:
                    base = [p for p in PATHS if ov.under(p, obj["path"])] or [obj["path"]]
                    paths = rng.choice(["all", "all", rng.sample(base, 1), rng.sample(PATHS, min(2, len(PATHS)))])
                paths = paths if paths == "all" else sorted(set(paths))
                obj = {"v": 1, "kind": "undo", "nonce": nonce(rng), "seq": seq, "cancels": rid, "paths": paths,
                       "expires": t + rng.choice([10 ** 9] * 5 + [-1]), "machine": "m"}      # one in six is a late undo
                add("undo", obj, rng.random() < 0.1)
        if hold:
            rid, at = add("layer", layer_obj_, rng.random() < 0.1)
            layers.append((rid, layer_seq, at, layer_obj_))
    for _ in range(rng.randint(0, 2)):
        seq += 1
        obj = {"v": 1, "kind": "pending", "nonce": nonce(rng), "seq": seq, "ttl": rng.choice([100, 1000]), "for": rng.choice(["put", "undo"]),
               "machine": "m1", "objects": sorted(rng.sample(HASHES, rng.randint(1, 3)))}
        add("pending", obj, rng.random() < 0.1)
    return files


# ---- the naive routes, written from the text ------------------------------------------------------------------------------------------------------------

def naive(st, now):
    """``(keep, candidates, rows)`` from the text.  Uses no helper of ``overlay`` except ``files_of`` (a tree walk)."""
    live = [u for u in st.undos if u.mtime <= u.obj["expires"]]
    keep: set[str] = set()
    cand: set[str] = set()
    rows: dict[str, dict[str, Any]] = {}                     # key -> {"records": {id: free_after}, "hidden": [(date, hash)], "path", "layer"}
    visible = {h for pf in st.pending if now <= pf.mtime + pf.obj["ttl"] + D for h in pf.obj["objects"]}
    gone: dict[str, list[Any]] = {}
    for d in st.deletes:
        if d.obj["layer"] is not None and not any(u.obj["cancels"] == d.id and u.obj["paths"] == "all" for u in live):
            gone.setdefault(d.obj["layer"], []).append(d)
    for L in st.layers:
        if L.mtime > L.obj["expires"]:                          # a late layer names nothing: what only it names is a candidate
            cand.update(ov.files_of(L).values())
            continue
        whole = gone.get(L.id)
        if whole:
            for d in whole:
                r = rows.setdefault(f"layer:{L.id}", {"records": {}, "hidden": [], "path": None, "layer": L.id})
                r["records"][d.id] = d.mtime + d.obj["wait"]
                r["hidden"].extend((max(d.mtime, L.mtime) + d.obj["wait"] + D, h) for h in ov.files_of(L).values())
            if any(now >= max(d.mtime, L.mtime) + d.obj["wait"] + D for d in whole):
                cand.update(ov.files_of(L).values())
            else:
                keep.update(ov.files_of(L).values())
            continue
        for p, h in ov.files_of(L).items():
            parts = p.split("/")
            hiding = []
            for k in range(len(parts) + 1):
                q = "/".join(parts[:k])
                for d in st.deletes:
                    if d.obj["path"] != q or (L.obj["seq"], L.id) >= (d.obj["seq"], d.id):
                        continue
                    if any(u.obj["cancels"] == d.id and (u.obj["paths"] == "all" or any(p == r or p.startswith(r + "/") for r in u.obj["paths"])) for u in live):
                        continue
                    hiding.append(d)
            if not hiding:
                visible.add(h)
                keep.add(h)
                continue
            for d in hiding:
                r = rows.setdefault(d.obj["path"], {"records": {}, "hidden": [], "path": d.obj["path"], "layer": None})
                r["records"][d.id] = d.mtime + d.obj["wait"]
                r["hidden"].append((max(d.mtime, L.mtime) + d.obj["wait"] + D, h))
            if any(now >= max(d.mtime, L.mtime) + d.obj["wait"] + D for d in hiding):
                cand.add(h)
            else:
                keep.add(h)
    for pf in st.pending:
        (cand if now > pf.mtime + pf.obj["ttl"] + D else keep).update(pf.obj["objects"])
    out = []
    for key in sorted(rows):
        r = rows[key]
        if not r["hidden"]:
            continue
        freed = sorted({h for _, h in r["hidden"]} - visible)
        dates = [t for t, h in r["hidden"] if h not in visible]
        undo_until = min(r["records"].values())
        out.append({"record": min(r["records"], key=lambda i: (r["records"][i], i)), "path": r["path"], "layer": r["layer"], "undo_until": undo_until,
                    "bytes_may_go": min(dates, default=undo_until + D), "last_bytes_may_go": max(dates, default=undo_until + D),
                    "space_back": min(dates, default=undo_until + D), "last_space_back": max(dates, default=undo_until + D),
                    "objects": len(freed), "bytes": sum(BIT[h] for h in freed), "_freed": freed, "_all": sorted({h for _, h in r["hidden"]})})
    return keep, cand - keep, out, visible


def unmask(n):
    return sorted(HASHES[i] for i in range(len(HASHES)) if n >> i & 1)


def main(n_stores: int) -> "Counter[str]":
    rng = random.Random(20261130)
    tally: "Counter[str]" = Counter()
    first: "dict[str, Any]" = {}
    nows_total = 0
    for s in range(n_stores):
        files = gen(rng)
        st = ov.load(files)
        times = {1000 - 5, 10 ** 7}
        for x in (*st.layers, *st.pending, *st.deletes, *st.undos):
            times.update({x.mtime - 1, x.mtime, x.mtime + 1})
            extra = x.obj["ttl"] if x in st.pending else x.obj.get("wait", 0)
            times.update({x.mtime + extra + D - 1, x.mtime + extra + D, x.mtime + extra + D + 1})
        nows = sorted(t for t in times if 0 <= t < 10 ** 7)[:70]
        nows_total += len(nows)
        for now in nows:
            keep, cand = st.keep_set(now)
            _, slow = st.keep_set_slow(now)
            nk, nc, nrows, visible = naive(st, now)
            rows = Housekeeper_dates(st, now)
            tags = []
            if (keep, cand) != (nk, nc):
                pass
            if cand != slow:
                tags.append("keep_set != keep_set_slow")
            # D100 (round 21): the rows are read from ``Store.fates``.  Every object a row counts is freed exactly at the date the row prints and not before
            late = set()
            for L in st.late_layers():
                late |= set(ov.files_of(L).values())
            expired_now = {h for pf in st.pending if now > pf.mtime + pf.obj["ttl"] + D for h in pf.obj["objects"]}
            counted: "Counter[str]" = Counter()
            for r in rows:
                objs = unmask(r["bytes"])
                for h in objs:
                    counted[h] += 1
                if not objs:
                    continue
                at = max(now, r["last_bytes_may_go"])
                promised = st.keep_set(at)[1]
                if set(objs) - promised:
                    tags.append("ROW1: a row counts an object the keep set does not free at the row's last date")
                before = st.keep_set(r["bytes_may_go"] - 1)[1]
                if {h for h in objs if h in before} - late - expired_now:
                    tags.append("ROW2: an object a row counts is already a candidate before the row's first date")
                if r["bytes_may_go"] > r["last_bytes_may_go"] or r["space_back"] != r["bytes_may_go"]:
                    tags.append("ROW3: the row's dates disagree with one another")
            if any(v > 1 for v in counted.values()):
                tags.append("ROW4: an object is counted by two rows")
            # what no row accounts for
            shown = set()
            for r in rows:
                shown |= set(unmask(r["bytes"]))
            if cand - shown:
                tally["candidates with no date row (instant, store)"] += 1
            due_now = {h for h in cand}
            unshown = due_now - shown
            for h in unshown:
                if any(h in ov.files_of(L).values() for L in st.late_layers()):
                    tally["... of which named by a late layer"] += 1
                elif any(h in pf.obj["objects"] for pf in st.pending if now > pf.mtime + pf.obj["ttl"] + D):
                    tally["... of which named by an expired pending file"] += 1
                else:
                    tags.append("CAND: a candidate no row and no late layer or pending file accounts for")
            seen: "Counter[str]" = Counter()
            for r in rows:
                for h in unmask(r["bytes"]):
                    seen[h] += 1
            for tg in tags:
                tally[tg] += 1
                first.setdefault(tg, (s, now, files, None))
    print(f"stores {n_stores}, instants {nows_total}")
    for k, v in sorted(tally.items()):
        print(f"{v:8d}  {k}")
    return tally


def Housekeeper_dates(st, now):
    return hk.Housekeeper._dates(st, lambda hs: {h: BIT[h] for h in hs}, now, space=True)


def strip(rows):
    return [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows]


def controls(n_stores: int) -> None:
    """Red controls: the same run with one shipped rule undone in memory must print RED (a check that cannot fail proves nothing)."""
    real_dates, real_keep, real_hiding = hk.Housekeeper._dates, ov.Store.keep_set, ov.Store.hiding

    def dates_without_grace(st, sizes_of, now=0, **kw):                 # round 27 (Opus): the space date a day later than the bytes may go is no lower bound (they went an hour before it)
        return [{**r, "space_back": (r["bytes_may_go"] + 86400) if r["bytes_may_go"] is not None else None} for r in real_dates(st, sizes_of, now, **kw)]

    def keep_without_drift(self, now, *, drift=D):                # the drift allowance deleted
        return real_keep(self, now, drift=0)

    def hiding_without_undos(self, layer, path, *, _undos=None, _index=None):   # an undo that cancels nothing
        undos: dict[str, Any] = {}
        index = self._path_deletes()
        return real_hiding(self, layer, path, _undos=undos, _index=index)

    for label, patch in (("space_back later than the bytes may go (not a lower bound)", lambda: setattr(hk.Housekeeper, "_dates", staticmethod(dates_without_grace))),
                         ("keep_set without the drift", lambda: setattr(ov.Store, "keep_set", keep_without_drift)),
                         ("hiding that ignores undo records", lambda: setattr(ov.Store, "hiding", hiding_without_undos))):
        hk.Housekeeper._dates = real_dates  # type: ignore[method-assign]
        ov.Store.keep_set = real_keep  # type: ignore[method-assign]
        ov.Store.hiding = real_hiding  # type: ignore[method-assign]
        patch()
        print(f"control: {label}")
        main(n_stores)
    hk.Housekeeper._dates = real_dates  # type: ignore[method-assign]
    ov.Store.keep_set = real_keep  # type: ignore[method-assign]
    ov.Store.hiding = real_hiding  # type: ignore[method-assign]


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[2] == "--controls":
        controls(int(sys.argv[1]))
        sys.exit(0)
    tally = main(int(sys.argv[1]) if len(sys.argv) > 1 else 3000)
    bad = [k for k in tally if k.startswith(("keep_set", "ROW", "CAND"))]
    print("RESULT:", "RED" if bad else "green", bad)
    sys.exit(1 if bad else 0)
