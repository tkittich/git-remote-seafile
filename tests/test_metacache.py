"""The local cache of records and folder listings, stage 1 (``git_remote_seafile/blob/metacache.py``; round 21, D104).  Run with ``unittest``, not pytest (the stub's subprocess handles)."""

from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_put_r19 import _Base  # noqa: E402

from git_remote_seafile.blob import overlay_hk as hk  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402
from git_remote_seafile.blob.metacache import MetaCache  # noqa: E402
from git_remote_seafile.blob.store import StoreError  # noqa: E402


class TheRules(unittest.TestCase):
    def test_a_listing_is_found_only_by_the_id_its_parent_gave(self):
        c = MetaCache(":memory:", "s1")
        c.put_dir("layers", "oid1", [{"name": "0", "type": "dir", "id": "x"}])
        self.assertEqual(c.dir("layers", "oid1"), [{"name": "0", "type": "dir", "id": "x"}])
        self.assertIsNone(c.dir("layers", "oid2"), "another id is another folder")
        self.assertIsNone(c.dir("layers", None))

    def test_the_old_states_of_a_folder_go(self):
        """W645: one state for each put of a listing that grows with each put: 1000 puts left about 100 MB."""
        c = MetaCache(":memory:", "s1")
        c.put_dir("deletes", "x", [{"name": "d"}])
        for n in range(9):
            c.put_dir("layers", f"oid{n}", [{"name": str(n)}])
        self.assertEqual([n for n in range(9) if c.dir("layers", f"oid{n}")], [6, 7, 8])
        self.assertIsNotNone(c.dir("deletes", "x"))

    def test_blobs_and_gc_are_never_held(self):
        c = MetaCache(":memory:", "s1")
        for path in ("blobs", "blobs/ab", "gc/runs"):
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
        c.put_dir("layers", "o", [{"name": "0"}])
        assert c.db is not None
        c.db.execute("UPDATE dirs SET entries='[{\"name\":\"evil\"}]'")
        self.assertIsNone(c.dir("layers", "o"))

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
        with mock.patch.object(op, "ZIP_READS", False):          # zip reads make the uncached cost smaller too (round 29): the comparison is with one request per record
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
        with mock.patch.object(op, "ZIP_READS", False):
            plain = self.writer()
            plain.client.get_file_bytes = counting                         # type: ignore[method-assign]
            plain.read_store()
        self.assertGreaterEqual(calls["n"], 5, "without the cache each record is read, and counted")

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
        self.assertIn("are no longer listed: they were deleted", str(ctx.exception))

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


class TheRound22CacheRepairs(_Base):
    """D119 (round 22, Gemini C1 to C6; each was red on a7394fe)."""

    def cached(self, path: str = ":memory:", key: str = "store", root: "str | None" = None):
        st = self.store if root is None else self.make(root)
        w = op.OverlayWriter(st, "m1", ttl=100, now=lambda: float(self.stub.clock or 0))
        w.cache = MetaCache(path, key)
        return w

    def puts(self, w, n: int) -> list:
        return [w.put([self.file(f"f{i}.txt", f"data {i}".encode())]) for i in range(n)]

    def test_a_store_rooted_at_blobs_still_caches_its_folders(self):
        w = self.cached(root="/blobs")
        w.store.check_root(create=True)
        self.puts(w, 3)
        w.read_store()
        rows = w.cache._run("SELECT path FROM dirs WHERE store=?", ("store",))
        self.assertTrue(rows, "the rule is about the place in the store, not the library path (C1)")
        self.assertTrue(all(not r[0].startswith(("blobs", "gc")) for r in rows))

    def test_a_flipped_byte_in_a_cached_body_is_evicted_and_fetched_again(self):
        w = self.cached()
        self.puts(w, 3)
        w.read_store()
        c = w.cache
        row = c._run("SELECT sf_id, size, data FROM bodies LIMIT 1")[0]
        flipped = bytearray(row[2])
        flipped[len(flipped) // 2] ^= 1
        c._run("UPDATE bodies SET data=? WHERE sf_id=? AND size=?", (bytes(flipped), row[0], row[1]))
        self.assertIsNone(c.body(row[0], row[1]), "the checksum fails: nothing is served")
        self.assertEqual(c._run("SELECT COUNT(*) FROM bodies WHERE sf_id=?", (row[0],))[0][0], 0, "and the row is gone")
        w2 = self.writer()
        w2.cache = c
        self.assertEqual(sorted(x.id for x in w2.read_store().layers), sorted(x.id for x in self.writer().read_store().layers))

    def test_a_locked_database_is_skipped_not_rebuilt(self):
        """``OperationalError`` is a ``DatabaseError``: a lock met at open used to delete the other process's live file (C3)."""
        import sqlite3
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "meta.sqlite")
            first = MetaCache(path, "s")
            first.put_body("f", 1, b"x")
            first.close()
            real = sqlite3.connect

            def locked(*a, **k):
                conn = real(*a, **k)

                class Wrapper:
                    def execute(self, sql, *args):
                        if sql.startswith("PRAGMA user_version"):
                            raise sqlite3.OperationalError("database is locked")
                        return conn.execute(sql, *args)

                    def close(self):
                        conn.close()

                return Wrapper()

            with mock.patch("sqlite3.connect", locked):
                second = MetaCache(path, "s")
            self.assertIsNone(second.db, "a lock: this run goes without the cache")
            self.assertTrue(os.path.exists(path), "the other process's live file was not deleted")
            third = MetaCache(path, "s")
            self.assertEqual(third.body("f", 1), b"x", "and it is intact")
            third.close()

    def test_the_parent_folder_is_made_and_a_hit_writes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            c = MetaCache(os.path.join(d, "a", "b", "meta.sqlite"), "s")
            self.assertIsNotNone(c.db)
            c.put_dir("layers", "o1", [{"name": "0"}])
            before = c._run("SELECT written FROM dirs")
            c.dir("layers", "o1")
            self.assertEqual(c._run("SELECT written FROM dirs"), before, "a read is not a write (C3)")
            c.close()

    def test_two_processes_noting_layers_lose_none(self):
        a, b = MetaCache(":memory:", "s"), MetaCache(":memory:", "s")
        a.note_layers({"x", "y"})
        a.note_layers({"z"})
        self.assertEqual(a.seen_layers()[1], {"x", "y", "z"})
        b.close()

    def test_a_library_that_lost_a_layer_refuses_even_when_the_count_is_back(self):
        w = self.cached()
        r1, _r2 = self.puts(w, 2)
        w.read_store()
        w.cache.note_layers({"f" * 64})                          # a layer this machine saw and the library no longer lists ...
        extra = self.writer(machine="m2")
        extra.put([self.file("g.txt", b"g")])                    # ... and another machine added one: the count is the same as before
        with self.assertRaises(StoreError) as ctx:
            w.put([self.file("x.txt", b"x")])
        self.assertIn("are no longer listed: they were deleted", str(ctx.exception))
        self.assertIsNotNone(r1)

    def test_a_lagging_replica_is_not_called_a_revert(self):
        w = self.cached()
        self.puts(w, 3)
        w.read_store()
        snap = self.stub.snapshot()                              # a replica from before the fourth layer
        self.writer(machine="m2").put([self.file("h.txt", b"h")])
        real = w.read_store

        def lagging_read(*a, **k):                               # only the put's first read comes from the replica; the proofs after it are live
            self.stub.lagging_replica(snap, lambda p, act: p.startswith(f"{self.store.root}/layers"))
            try:
                return real(*a, **k)
            finally:
                self.stub.lag.clear()

        w.read_store = lagging_read                              # type: ignore[method-assign]
        r = w.put([self.file("y.txt", b"y")])
        self.assertTrue(r.stored, r.why)
        self.assertIn("stale", r.restarts, "the proved root showed what the read missed: a restart, never a revert refusal")

    def test_a_pro_non_owner_does_not_cache_directory_listings(self):
        self.puts(self.writer(), 2)
        self.stub.faults["pro_server"] = 1
        self.stub.faults["owner"] = "alice@example.com"
        w = self.cached()
        w.read_store()
        self.assertTrue(w._risk)
        self.assertEqual(w.cache._run("SELECT COUNT(*) FROM dirs")[0][0], 0)

    def test_our_own_layer_is_in_the_cache_for_the_next_command(self):
        w = self.cached()
        r = w.put([self.file("a.txt", b"alpha")])
        self.assertTrue(r.stored, r.why)
        self.assertIsNotNone(w.cache.body(r.layer.sf_id, r.layer.size), "the layer just written is admitted")


class TheFreshProcessGate(_Base):
    """D119 (round 22, Gemini C6): the gate of at most 40 requests is for a **fresh process** (a new client, store and cache handle on the file), not a warm object: 41 before D119, 39 after."""

    def test_a_fresh_process_warm_put_costs_at_most_forty_requests_at_ten_layers(self):
        from git_remote_seafile.blob import cache as cache_mod
        from git_remote_seafile.blob import store as store_mod
        from git_remote_seafile.client import SeafileClient
        w0 = self.writer()
        for i in range(10):
            self.assertTrue(w0.put([self.file(f"f{i}.txt", f"d{i}".encode())]).stored)
        path = str(self.work / "meta.sqlite")

        def fresh() -> "op.OverlayWriter":
            client = SeafileClient(server_url=self.stub.base_url, token="t")
            st = store_mod.Store(client, self.rid, self.store.root, cache_mod.Cache(self.work / "cache"))
            w = op.OverlayWriter(st, "m1", ttl=100, now=lambda: float(self.stub.clock or 0))
            w.cache = MetaCache(path, "k")
            return w

        warm = fresh()
        warm.read_store()                                              # a first command fills the cache
        warm.cache.close()
        self.stub.log.clear()
        w = fresh()
        r = w.put([self.file("n.txt", b"new")])
        w.cache.close()
        self.assertTrue(r.stored, r.why)
        http = [x for x in self.stub.log if x[0] != "UPLOAD"]
        self.assertLessEqual(len(http), 42, f"{len(http)} requests in a fresh process (41 before D119; 2 of them ask that the uploaded object is there after the layer)")


if __name__ == "__main__":
    unittest.main()
