"""The local cache of records and folder listings, stage 1 (``git_remote_seafile/blob/metacache.py``; round 21, D104).  Run with ``unittest``, not pytest (the stub's subprocess handles)."""

from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_put_r19 import _Base  # noqa: E402

from git_remote_seafile.blob import overlay_hk as hk  # noqa: E402
from git_remote_seafile.blob.metacache import MetaCache  # noqa: E402
from git_remote_seafile.blob.store import StoreError  # noqa: E402


class TheRules(unittest.TestCase):
    def test_a_listing_is_found_only_by_the_id_its_parent_gave(self):
        c = MetaCache(":memory:", "s1")
        c.put_dir("/store/layers", "oid1", [{"name": "0", "type": "dir", "id": "x"}])
        self.assertEqual(c.dir("/store/layers", "oid1"), [{"name": "0", "type": "dir", "id": "x"}])
        self.assertIsNone(c.dir("/store/layers", "oid2"), "another id is another folder")
        self.assertIsNone(c.dir("/store/layers", None))

    def test_blobs_and_gc_are_never_held(self):
        c = MetaCache(":memory:", "s1")
        for path in ("/store/blobs", "/store/blobs/ab", "/store/gc/runs"):
            c.put_dir(path, "o", [{"name": "x"}])
            self.assertIsNone(c.dir(path, "o"), path)

    def test_another_store_never_reads_these_rows(self):
        a = MetaCache(":memory:", "store-a")
        a.put_body("f1", 3, b"abc")
        self.assertEqual(a.body("f1", 3), b"abc")
        a.key = "store-b"
        self.assertIsNone(a.body("f1", 3))

    def test_a_body_is_stored_only_at_its_listed_size_and_a_wrong_length_is_not_served(self):
        c = MetaCache(":memory:", "s")
        c.put_body("f1", 5, b"abc")
        self.assertIsNone(c.body("f1", 5))
        c.put_body("f1", 3, b"abc")
        self.assertEqual(c.body("f1", 3), b"abc")
        self.assertIsNone(c.body("f1", 4))
        self.assertIsNone(c.body(None, 3))

    def test_a_row_whose_checksum_fails_is_not_served(self):
        c = MetaCache(":memory:", "s")
        c.put_dir("/store/layers", "o", [{"name": "0"}])
        assert c.db is not None
        c.db.execute("UPDATE dirs SET entries='[{\"name\":\"evil\"}]'")
        self.assertIsNone(c.dir("/store/layers", "o"))

    def test_a_corrupt_database_is_deleted_and_made_again(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "meta.sqlite")
            with open(path, "wb") as fh:
                fh.write(b"this is not a database" * 100)
            c = MetaCache(path, "s")
            c.put_body("f", 1, b"x")
            self.assertEqual(c.body("f", 1), b"x")
            c.close()

    def test_the_layers_seen_only_grow(self):
        c = MetaCache(":memory:", "s")
        c.note_layers({"a", "b"})
        c.note_layers({"c"})
        n, ids = c.seen_layers()
        self.assertEqual((n, ids), (3, {"a", "b", "c"}))
        c.forget()
        self.assertEqual(c.seen_layers()[0], 0)


class TheWriterWithACache(_Base):
    def cached(self, **kw):
        w = self.writer(**kw)
        w.cache = MetaCache(":memory:", "store")
        return w

    def many_puts(self, w, n: int) -> None:
        for i in range(n):
            self.assertTrue(w.put([self.file(f"f{i}.txt", f"data {i}".encode())]).stored)

    def requests_of_one_put(self, w) -> int:
        self.stub.log.clear()
        r = w.put([self.file("new.txt", b"new")])
        self.assertTrue(r.stored, r.why)
        return len(self.stub.log)

    def test_a_warm_put_costs_fewer_requests_than_the_same_put_without_a_cache(self):
        plain = self.writer()
        self.many_puts(plain, 10)
        without = self.requests_of_one_put(self.writer())
        w = self.cached()
        w.read_store()                                                 # warm: the first read fills the cache
        with_cache = self.requests_of_one_put(w)
        self.assertLess(with_cache, without - 10, f"{with_cache} requests with the cache, {without} without, at 10 layers")

    def test_a_warm_put_does_not_grow_with_the_delete_records(self):
        """Round 21 (D104; measured at 10 layers and 1,000 records: 2,059 requests without the cache, 30 with it warm): the put gate is <= 40 after the cache."""
        self.many_puts(self.writer(), 10)
        other = self.writer(machine="m2")
        for i in range(150):
            other.write_record("delete", {"v": 1, "kind": "delete", "nonce": f"{i:016x}", "seq": i + 1, "wait": 600, "machine": "person", "path": f"gone/{i}", "layer": None})
        w = self.cached()
        w.read_store()
        self.assertLessEqual(self.requests_of_one_put(w), 40)
        self.assertGreater(self.requests_of_one_put(self.writer()), 300, "the same store without the cache: two requests per record")

    def test_records_are_read_from_the_cache_not_the_server(self):
        self.many_puts(self.writer(), 5)
        w = self.cached()
        w.read_store()
        calls = {"n": 0}
        real = w.client.get_file_bytes

        def counting(*a, **k):
            calls["n"] += 1
            return real(*a, **k)

        w.client.get_file_bytes = counting                             # type: ignore[method-assign]
        w2 = self.writer()
        w2.cache = w.cache
        w2.client.get_file_bytes = counting                            # type: ignore[method-assign]
        w2.read_store()
        self.assertEqual(calls["n"], 0, "a second machine-process reading the same store reads no record body")

    def test_a_layer_another_writer_adds_is_seen_through_the_cache(self):
        w = self.cached()
        self.many_puts(w, 3)
        w.read_store()
        other = self.writer(machine="m2")
        theirs = other.put([self.file("theirs.txt", b"theirs")])
        st = w.read_store()
        self.assertIn(theirs.layer.id, {x.id for x in st.layers}, "the root's id for layers/ changed, so the cached listing is not used")

    def test_a_put_that_finds_fewer_layers_than_this_machine_saw_refuses(self):
        w = self.cached()
        self.many_puts(w, 3)
        w.read_store()                                                 # this machine has now seen all three
        w.cache.note_layers({"f" * 64})                                # a layer this machine saw and the library no longer lists (a reverted library)
        with self.assertRaises(StoreError) as ctx:
            w.put([self.file("x.txt", b"x")])
        self.assertIn("reverted", str(ctx.exception))

    def test_the_housekeeper_lists_every_folder_itself(self):
        w = self.cached()
        self.many_puts(w, 3)
        h = hk.Housekeeper(self.store, "m1", writer=w, local_now=lambda: float(self.stub.clock or 0))
        w.read_store()                                                 # the cache is warm
        self.stub.log.clear()
        h._pre(hk.Report())
        listed = [p for m, p in self.stub.log if m == "GET" and "/dir/" in p and "layers" in p]
        self.assertTrue(listed, "the housekeeper's read listed layers/ though the cache held it")

    def test_a_cached_put_stores_the_same_layer_as_an_uncached_one(self):
        a = self.cached()
        self.many_puts(a, 3)
        self.assertEqual(sorted(x.id for x in a.read_store().layers), sorted(x.id for x in self.writer().read_store().layers))


if __name__ == "__main__":
    unittest.main()
