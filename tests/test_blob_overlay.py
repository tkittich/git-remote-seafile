"""The overlay core (git_remote_seafile/blob/overlay.py) against the exhaustive view model (tools/view_model.py) and the draft's keep rules."""

from __future__ import annotations

import importlib.util
import itertools
import pathlib
import sys
import unittest

from git_remote_seafile.blob import format_v1 as fmt
from git_remote_seafile.blob import overlay as ov

_SPEC = importlib.util.spec_from_file_location("view_model", pathlib.Path(__file__).resolve().parent.parent / "tools" / "view_model.py")
vm = importlib.util.module_from_spec(_SPEC)
sys.modules["view_model"] = vm
_SPEC.loader.exec_module(vm)


def hx(n: int) -> str:
    return f"{n:064x}"


def h(v) -> str:
    return hx(0xAB000000 + int(v))


def tree_of(files, complete) -> dict:
    """A tree object per folder from ``[(path, version)]``, with the folder entries every parent needs, and a tree for each complete folder."""
    t: dict = {"": {}}
    for c in complete:
        parts = c.split("/")
        for i in range(len(parts)):
            t.setdefault("/".join(parts[:i + 1]), {})
            t["/".join(parts[:i])][parts[i]] = ["d"]
    for p, v in files:
        parts = p.split("/")
        for i in range(len(parts) - 1):
            t.setdefault("/".join(parts[:i + 1]), {})
            t["/".join(parts[:i])][parts[i]] = ["d"]
        t["/".join(parts[:-1])][parts[-1]] = ["f", 1, 0, 0, h(v)]
    tree = {}
    for folder, ents in t.items():
        rows = [[n, "d"] if e == ["d"] else [n, "f", e[1], e[2], e[3], e[4]] for n, e in sorted(ents.items(), key=lambda kv: kv[0].encode())]
        tree[folder] = {"mtime_ns": 0, "entries": rows}
    return tree


def layer_obj(seq, files, complete=(), expires=10**9, parents=()):
    return {"v": 1, "kind": "layer", "seq": seq, "parents": list(parents), "expires": expires, "machine": "m",
            "complete": sorted(c for c in complete if c), "links": {"skipped": [], "followed": []}, "tree": tree_of(files, [c for c in complete if c])}


class AgainstTheViewModel(unittest.TestCase):
    def test_the_core_view_equals_the_model_view_and_the_oracle(self):
        vm.CFG = vm.Cfg()
        vm.PUTSET = tuple(vm.PUTS)
        checked = [0]

        def check(st):
            live, now, nid, log, fl = st
            sids = sorted(o.sid for o in live if o.kind in "LP")
            for perm in itertools.permutations(range(len(sids))):
                rank = dict(zip(sids, perm, strict=True))
                ids = {o.sid: hx(rank[o.sid] + 1) for o in live if o.kind in "LP"}
                store = ov.Store()
                for o in live:
                    if o.kind == "L":
                        store.layers.append(ov.Rec("layer", ids[o.sid], layer_obj(o.seq, o.files, o.complete), o.t, ""))
                    elif o.kind == "P":
                        obj = {"v": 1, "kind": "delete", "nonce": "00000000000000aa", "seq": o.seq, "wait": 10, "machine": "m", "path": o.path,
                               "layer": ids[o.layer] if o.layer is not None else None}
                        store.deletes.append(ov.Rec("delete", ids[o.sid], obj, o.t, ""))
                want = {p: h(v) for p, v in vm.view(live, rank).items()}
                got = store.view()
                self.assertEqual(got, want, (log, rank))
                self.assertEqual(got, {p: h(v) for p, v in vm.oracle(log).items()}, (log, rank))
                checked[0] += 1

        def go(st, d):
            check(st)
            if d:
                for op in vm.ops(st):
                    go(vm.apply(st, op), d - 1)

        go(((), 0, 0, (), None), 3)
        self.assertGreater(checked[0], 1000)


def listing(*specs):
    """Encode ``(kind, record, listed mtime)`` into ``(path, mtime, bytes)`` as a listing and a read would give them."""
    out = []
    for kind, obj, mtime in specs:
        path, data, _ = fmt.encode(kind, obj)
        out.append((path, mtime, data))
    return out


def delete_obj(seq, path, wait=50):
    return {"v": 1, "kind": "delete", "nonce": "00000000000000aa", "seq": seq, "wait": wait, "machine": "m", "path": path, "layer": None}


class TheRules(unittest.TestCase):
    def test_a_late_layer_does_not_count_and_a_copy_counts_once_at_its_earliest_time(self):
        good = layer_obj(1, [("a", 1)], expires=100)
        late = layer_obj(2, [("a", 2)], expires=100)
        files = listing(("layer", good, 100), ("layer", late, 101))
        path, data, _ = fmt.encode("layer", good)
        files.append((path + " (1)", 120, data))
        st = ov.load(files)
        self.assertEqual(len(st.layers), 2)                          # the copy did not make a third
        self.assertEqual(st.view(), {"a": h(1)})
        self.assertEqual(len(st.late_layers()), 1)

    def test_a_delete_hides_older_layers_and_keeps_the_object_until_free_after(self):
        st = ov.load(listing(("layer", layer_obj(1, [("d/x", 1)]), 10), ("delete", delete_obj(2, "d"), 20)))
        self.assertEqual(st.view(), {})
        self.assertEqual(st.keep_set(now=69, drift=0), ({h(1)}, set()))
        self.assertEqual(st.keep_set(now=70, drift=0), (set(), {h(1)}))
        self.assertEqual(st.keep_set(now=70 + ov.DRIFT - 1), ({h(1)}, set()))          # the drift allowance on free-after
        self.assertEqual(st.keep_set(now=70 + ov.DRIFT), (set(), {h(1)}))

    def test_the_same_bytes_under_two_names_survive_the_delete_of_one(self):
        st = ov.load(listing(("layer", layer_obj(1, [("a", 1), ("b", 1)]), 10), ("delete", delete_obj(2, "a", 1), 20)))
        self.assertEqual(st.keep_set(now=1000, drift=0), ({h(1)}, set()))

    def test_a_live_undo_cancels_for_its_paths_only_and_a_late_one_not_at_all(self):
        lay = layer_obj(1, [("a", 1), ("b", 2)])
        d_a, d_b = delete_obj(2, "a", 100_000), delete_obj(3, "b", 100_000)
        did = fmt.encode("delete", d_a)[2]
        undo = {"v": 1, "kind": "undo", "nonce": "00000000000000aa", "seq": 4, "cancels": did, "paths": ["a"], "expires": 50, "machine": "m"}
        st = ov.load(listing(("layer", lay, 10), ("delete", d_a, 20), ("delete", d_b, 21), ("undo", undo, 40)))
        self.assertEqual(st.view(), {"a": h(1)})                   # the undo's own `expires` (50) is not what counts
        deadline = 20 + 100_000 - ov.DRIFT
        late = ov.load(listing(("layer", lay, 10), ("delete", d_a, 20), ("undo", undo, deadline + 1)))
        self.assertEqual(late.view(), {"b": h(2)})                   # an undo listed after its delete's deadline cancels nothing

    def test_pending_objects_are_kept_until_expires_plus_drift(self):
        pend = {"v": 1, "kind": "pending", "nonce": "00000000000000aa", "seq": 1, "ttl": 100, "machine": "m", "for": "put", "objects": [h(9)]}
        st = ov.load(listing(("pending", pend, 1000)))
        self.assertEqual(st.keep_set(now=1100 + ov.DRIFT)[0], {h(9)})
        self.assertEqual(st.keep_set(now=1100 + ov.DRIFT + 1), (set(), {h(9)}))

    def test_tips_next_seq_and_at_id(self):
        a = layer_obj(1, [("a", 1)])
        ida = fmt.encode("layer", a)[2]
        b = layer_obj(2, [("b", 2)], parents=[ida])
        idb = fmt.encode("layer", b)[2]
        c = layer_obj(2, [("c", 3)], parents=[ida])                  # a second machine that saw only a
        st = ov.load(listing(("layer", a, 10), ("layer", b, 11), ("layer", c, 12)))
        self.assertEqual(st.next_seq(), 3)
        self.assertEqual(len(st.tips()), 2)
        self.assertEqual(set(st.view(upto=idb)), {"a", "b"})

    def test_a_broken_file_is_counted_and_other_paths_are_skipped(self):
        path, data, _ = fmt.encode("layer", layer_obj(1, [("a", 1)]))
        st = ov.load([(path, 5, data[:-4] + b"zzzz"), ("blobs/ab/ignored", 1, b"")])
        self.assertEqual((st.invalid, st.too_new), ({"layers": 1}, False))


if __name__ == "__main__":
    unittest.main()
