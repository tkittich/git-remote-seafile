"""The repairs of round 16 to the overlay core (DESIGN_REVIEW_TRIAGE_R16.md J9, J12, J14 to J16, J18, J19, J21)."""

from __future__ import annotations

import time
import unittest

from git_remote_seafile.blob import format_v1 as fmt
from git_remote_seafile.blob import overlay as ov
from tests.test_blob_overlay import delete_obj, h, layer_obj, listing


def pend(seq, objs, ttl=100, nonce="1" * 16):
    return {"v": 1, "kind": "pending", "nonce": nonce, "seq": seq, "ttl": ttl, "machine": "m", "for": "put", "objects": sorted(objs)}


class TheVerdict(unittest.TestCase):
    def test_an_unreadable_pending_file_stops_the_run_and_is_named(self):
        path, data, _ = fmt.encode("pending", pend(1, [h(1)]))
        st = ov.load(listing(("layer", layer_obj(2, [("a", 2)]), 10)) + [(path, 5, data[:-3] + b"zzz")])
        self.assertEqual(st.invalid, {"pending": 1})
        verdict, why = st.verdict(now=20)
        self.assertEqual(verdict, "refuse")
        self.assertIn("1 in pending/", why)

    def test_a_file_that_is_not_a_v1_name_under_our_folders_is_counted_not_skipped(self):
        st = ov.load([("layers/7/0000000001-" + "a" * 64, 1, b""), ("layers/notes.txt", 1, b""), ("blobs/ab/x", 1, b"")])
        self.assertEqual(st.invalid, {"layers": 2})

    def test_a_later_format_does_not_hide_other_invalid_counts(self):
        future = fmt.canon({"v": 9, "kind": "delete"})
        import hashlib
        rid = hashlib.sha256(future).hexdigest()
        st = ov.load([(f"deletes/0/0000000001-{rid}", 1, future), ("pending/0000000001-" + "b" * 64, 1, b"junk")])
        self.assertTrue(st.too_new)
        self.assertEqual(st.invalid, {"pending": 1})
        self.assertEqual(st.verdict(now=5)[0], "refuse")

    def test_a_copied_store_with_every_layer_late_refuses_even_on_a_cold_machine(self):
        lay = layer_obj(1, [("a", 1)], expires=100)
        st = ov.load(listing(("layer", lay, 9999), ("pending", pend(2, [h(1)]), 1000)))
        self.assertEqual((len(st.valid_layers()), len(st.late_layers())), (0, 1))
        self.assertEqual(st.verdict(now=20000, cache_valid_layers=0)[0], "refuse")

    def test_a_clock_that_stepped_back_or_is_grossly_wrong_refuses(self):
        st = ov.load(listing(("layer", layer_obj(1, [("a", 1)]), 5000)))
        self.assertEqual(st.verdict(now=6000, local_now=6000), ("free", ""))
        self.assertEqual(st.verdict(now=4000)[0], "refuse")
        self.assertEqual(st.verdict(now=6000, local_now=6000 + ov.CLOCK_SANITY + 1)[0], "refuse")

    def test_fewer_valid_layers_than_the_cache_knew_refuses(self):
        st = ov.load(listing(("layer", layer_obj(1, [("a", 1)]), 10)))
        self.assertEqual(st.verdict(now=20, cache_valid_layers=2)[0], "refuse")


class TheKeepRule(unittest.TestCase):
    def test_the_earliest_hiding_record_frees_and_the_undo_date_is_the_earliest(self):
        lay = layer_obj(1, [("d/x", 1)])
        lay["tree"] = {"": {"mtime_ns": 0, "entries": [["d", "d"]]}, "d": {"mtime_ns": 0, "entries": [["x", "f", 1, 0, 0, h(1)]]}}
        st = ov.load(listing(("layer", lay, 10), ("delete", delete_obj(2, "d", 700), 20), ("delete", delete_obj(3, "d/x", 100), 21)))
        self.assertEqual(st.keep_set(now=120, drift=0)[1], set())
        self.assertEqual(st.keep_set(now=121, drift=0)[1], {h(1)})                       # the second delete (21 + 100) frees; the first (20 + 700) is not waited for

    def test_a_put_that_lands_hidden_still_has_its_own_window(self):
        hidden = layer_obj(1, [("a", 1)])                                                  # seq 1 < the delete's seq 2
        st = ov.load(listing(("delete", delete_obj(2, "a", 50), 20), ("layer", hidden, 5000)))
        self.assertEqual(st.view(), {})
        self.assertEqual(st.keep_set(now=4999 + 50, drift=0)[1], set())                  # the record's own time is long past, the entry's is not
        self.assertEqual(st.keep_set(now=5050, drift=0)[1], {h(1)})

    def test_a_deleted_layer_uses_the_earliest_record(self):
        lay = layer_obj(1, [("a", 1)])
        lid = fmt.encode("layer", lay)[2]
        d1 = {"v": 1, "kind": "delete", "nonce": "1" * 16, "seq": 2, "wait": 10, "machine": "m", "path": None, "layer": lid}
        d2 = dict(d1, nonce="2" * 16, seq=3, wait=500)
        st = ov.load(listing(("layer", lay, 10), ("delete", d1, 20), ("delete", d2, 21)))
        self.assertEqual(st.keep_set(now=29, drift=0)[1], set())
        self.assertEqual(st.keep_set(now=30, drift=0)[1], {h(1)})


class TheView(unittest.TestCase):
    def test_at_id_walks_through_a_late_parent_and_an_unknown_id_raises(self):
        a = layer_obj(1, [("a", 1)])
        ida = fmt.encode("layer", a)[2]
        b = layer_obj(2, [("b", 2)], parents=[ida], expires=100)                          # b is listed late: it never counts
        idb = fmt.encode("layer", b)[2]
        c = layer_obj(3, [("c", 3)], parents=[idb])
        idc = fmt.encode("layer", c)[2]
        st = ov.load(listing(("layer", a, 10), ("layer", b, 200), ("layer", c, 12)))
        self.assertEqual(set(st.view(upto=idc)), {"a", "c"})                              # a is not lost behind the late b
        with self.assertRaises(ov.UnknownLayer):
            st.view(upto=idb)
        with self.assertRaises(ov.UnknownLayer):
            st.view(upto="f" * 64)

    def test_a_partial_undo_of_a_layer_delete_is_ignored(self):
        lay = layer_obj(1, [("a", 1)])
        lid = fmt.encode("layer", lay)[2]
        d = {"v": 1, "kind": "delete", "nonce": "1" * 16, "seq": 2, "wait": 100_000, "machine": "m", "path": None, "layer": lid}
        did = fmt.encode("delete", d)[2]
        undo = {"v": 1, "kind": "undo", "nonce": "3" * 16, "seq": 3, "cancels": did, "paths": ["a"], "expires": 99, "machine": "m"}
        st = ov.load(listing(("layer", lay, 10), ("delete", d, 20), ("undo", undo, 30)))
        self.assertEqual(st.view(), {})
        st = ov.load(listing(("layer", lay, 10), ("delete", d, 20), ("undo", dict(undo, paths="all"), 30)))
        self.assertEqual(st.view(), {"a": h(1)})

    def test_a_large_view_is_not_quadratic(self):
        files = [(f"d{i % 100}/f{i}", i) for i in range(20000)]
        lay = layer_obj(1, files)
        lay["tree"] = {"": {"mtime_ns": 0, "entries": sorted(([f"d{k}", "d"] for k in range(100)), key=lambda e: e[0])}}
        for k in range(100):
            lay["tree"][f"d{k}"] = {"mtime_ns": 0, "entries": sorted(([f"f{i}", "f", 1, 0, 0, h(i)] for i in range(k, 20000, 100)), key=lambda e: e[0])}
        st = ov.load(listing(("layer", lay, 10), ("layer", layer_obj(2, [("d1/f1", 7)]), 11)))
        t = time.time()
        v = st.view()
        self.assertLess(time.time() - t, 2.0)
        self.assertEqual(len(v), 20000)
        self.assertEqual(v["d1/f1"], h(7))


if __name__ == "__main__":
    unittest.main()
