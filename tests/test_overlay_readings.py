"""A third route to the candidates, built from the readings (decision D73, round 19; DeepSeek, Gemini and GLM each built one).

"Freeable" = an object no command can still return.  The draft's first wording (in no view, no ``--at ID``, no ``--at DATE``, no unexpired pending file, not a deleted layer
inside its window) disagreed with the shipped routes in 14 % of comparisons: a path hidden by a record still inside its window is in **no** reading, and ``undo`` brings it
back.  Two clauses make it agree: **the undo window** (an entry a live record hides, before ``max(record, layer) + wait + drift``, is returnable) and **a gone layer is
governed by its layer delete alone**.  What the route proves: *nothing a reading can return is freed*; it cannot see the hidden direction (an object freed too early that no
reading shows), where the pair of routes and the models are the only checks.  Run with ``unittest`` or pytest (no stub).
"""

from __future__ import annotations

import random
import unittest
import unittest.mock

from git_remote_seafile.blob import format_v1 as fmt
from git_remote_seafile.blob import overlay as ov


def readings_candidates(st: ov.Store, now: int, *, drift: int = ov.DRIFT, undo_window: bool = True):
    """(keep, candidates) by the readings.  ``undo_window=False`` is the draft's wording (D44, the gate paragraph)."""
    # A doubtful record may only keep: what is freed is judged as if every undo counted, a late one too (the deadline is the server's now, not the undo's own ``expires``).
    original = ov.Store._undos_by_record
    with unittest.mock.patch.object(ov.Store, "_undos_by_record", lambda self, *, keeping=False: original(self, keeping=True)):
        return _readings_candidates(st, now, drift=drift, undo_window=undo_window)


def _readings_candidates(st: ov.Store, now: int, *, drift: int, undo_window: bool):
    layers = st.valid_layers()
    by_id = {x.id: x for x in layers}
    kept: set[str] = set()
    for layer in layers:                                          # --at ID for every layer
        kept.update(st.view(upto=layer.id).values())
    kept.update(st.view().values())                               # the live view
    for t in {x.mtime for x in (*layers, *st.deletes)}:           # --at DATE for every instant a reading can name
        kept.update(st.view(at_date=t).values())
    for pf in st.pending:                                         # an unexpired pending file, and an upgrade's at any age: it names what was there before it (W707)
        if pf.obj["for"] == "name" or not (now > pf.mtime + pf.obj["ttl"] + drift):
            kept.update(pf.obj["objects"])
    for lid, recs in st.gone_layers().items():                    # a deleted layer inside its window
        layer = by_id.get(lid)
        if layer is not None and not any(now >= max(d.mtime, layer.mtime) + d.obj["wait"] + drift for d in recs):
            kept.update(ov.files_of(layer).values())
    if undo_window:                                               # `undo` returns what a live record has not freed yet
        gone = st.gone_layers()
        for layer in layers:
            if layer.id in gone:                                  # a gone layer returns only through its own layer delete
                continue
            for p, h in ov.files_of(layer).items():
                hid = st.hiding(layer, p)
                if hid and not any(now >= max(d.mtime, layer.mtime) + d.obj["wait"] + drift for d in hid):
                    kept.add(h)
    universe: set[str] = set()
    replaced = {i for x in layers for i in x.obj.get("supersedes", ())}
    for late in st.late_layers():                                 # a late layer keeps what it names; one its own writer replaced does not
        universe.update(ov.files_of(late).values())
        if late.id not in replaced:
            kept.update(ov.files_of(late).values())
    for layer in layers:
        universe.update(ov.files_of(layer).values())
    for lid in st.gone_layers():
        if lid in by_id:
            universe.update(ov.files_of(by_id[lid]).values())
    for pf in st.pending:
        universe.update(pf.obj["objects"])
    return kept, universe - kept


def family(rnd: random.Random, paths, nlayers: int, ndeletes: int, nundos: int, npending: int):
    """A random store as ``ov.load`` input: layers with parents, path and layer deletes, undos, pending files."""
    files = []
    seq = 1
    layer_ids: list[str] = []
    for _ in range(nlayers):
        chosen = sorted(rnd.sample(paths, rnd.randrange(1, len(paths) + 1)))
        chosen = [p for p in chosen if not any(q != p and (q.startswith(p + "/") or p.startswith(q + "/")) for q in chosen)]
        if not chosen:
            continue
        tree: dict = {"": {"mtime_ns": 0, "entries": []}}
        for p in chosen:
            parts = p.split("/")
            for k in range(len(parts) - 1):
                tree.setdefault("/".join(parts[:k + 1]), {"mtime_ns": 0, "entries": []})
            parent = "/".join(parts[:-1])
            tree[parent]["entries"].append([parts[-1], "f", 1, 0, 0, f"{rnd.randrange(1, 8):064x}"])
        for folder in list(tree):
            if folder:
                up = folder.rpartition("/")[0]
                if not any(e[0] == folder.rpartition("/")[2] for e in tree[up]["entries"]):
                    tree[up]["entries"].append([folder.rpartition("/")[2], "d"])
        for node in tree.values():
            node["entries"].sort(key=lambda e: e[0].encode())
        complete = []
        if rnd.random() < 0.3:
            cand = [f for f in tree if f]
            if cand:
                complete = [rnd.choice(cand)]
        parents = sorted(rnd.sample(layer_ids, min(len(layer_ids), rnd.randrange(0, 3)))) if layer_ids else []
        expires = 10**6 if rnd.random() < 0.85 else rnd.randrange(1, 20)
        obj = {"v": 1, "kind": "layer", "seq": seq, "parents": parents, "expires": expires, "machine": "m",
               "complete": complete, "links": {"skipped": [], "followed": []}, "tree": tree}
        path, data, rid = fmt.encode("layer", obj)
        files.append((path, rnd.randrange(1, 50), data))
        layer_ids.append(rid)
        seq += 1
    for j in range(ndeletes):
        by_layer = bool(layer_ids) and rnd.random() < 0.3
        obj = {"v": 1, "kind": "delete", "nonce": f"{j:016x}", "seq": seq, "wait": rnd.randrange(1, 30), "machine": "m",
               "path": None if by_layer else rnd.choice(paths + ["d"]), "layer": rnd.choice(layer_ids) if by_layer else None}
        path, data, rid = fmt.encode("delete", obj)
        files.append((path, rnd.randrange(1, 80), data))
        seq += 1
    deletes = [p for p, _, _ in files if p.startswith("deletes/") and not p.endswith(".undo")]
    for j in range(nundos):
        if not deletes:
            break
        obj = {"v": 1, "kind": "undo", "nonce": f"{1000 + j:016x}", "seq": seq, "cancels": deletes[rnd.randrange(len(deletes))].rpartition("-")[2],
               "paths": rnd.choice(["all", ["d"], ["d/x"], ["a", "d/y"]]), "expires": rnd.choice([10**9, rnd.randrange(1, 100)]), "machine": "m"}
        path, data, rid = fmt.encode("undo", obj)
        files.append((path, rnd.randrange(1, 100), data))
        seq += 1
    for j in range(npending):
        obj = {"v": 1, "kind": "pending", "nonce": f"{2000 + j:016x}", "seq": seq, "ttl": rnd.randrange(1, 40),
               "for": rnd.choice(["put", "undo", "name"]), "machine": "m",
               "objects": sorted({f"{rnd.randrange(1, 8):064x}" for _ in range(rnd.randrange(1, 3))})}
        path, data, rid = fmt.encode("pending", obj)
        files.append((path, rnd.randrange(1, 60), data))
        seq += 1
    return files


class TheThirdRoute(unittest.TestCase):
    PATHS = ["a", "d/x", "d/y", "d/e/z", "t", "d/e/w", "t/q"]

    def check(self, undo_window: bool, trials: int) -> int:
        rnd = random.Random(19)
        disagreements = 0
        for trial in range(trials):
            files = family(rnd, self.PATHS, rnd.randrange(1, 5), rnd.randrange(0, 4), rnd.randrange(0, 3), rnd.randrange(0, 3))
            st = ov.load(files)
            for now in (10, 40, 90, 200, 500):
                for drift in (0, 5, ov.DRIFT):
                    keep, cand = st.keep_set(now, drift=drift)
                    self.assertEqual((keep, cand), st.keep_set_slow(now, drift=drift), f"the shipped routes disagree at trial {trial}")
                    _, route = readings_candidates(st, now, drift=drift, undo_window=undo_window)
                    disagreements += route != cand
        return disagreements

    def test_with_the_undo_window_and_the_gone_layer_clause_the_route_agrees_with_the_keep_set(self):
        self.assertEqual(self.check(True, 300), 0)

    def test_the_drafts_first_wording_does_not(self):
        """The ablation: without the undo window the route frees what ``undo`` returns (so the clause is not decoration)."""
        self.assertGreater(self.check(False, 300), 0)


if __name__ == "__main__":
    unittest.main()
