"""The record cache admits a body under its file id only when the folder did not change (round 29, Gemini Q4).  Run with ``unittest``."""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_hk import _WithAStore  # noqa: E402

from git_remote_seafile.blob import overlay_put as op  # noqa: E402
from git_remote_seafile.blob.metacache import MetaCache  # noqa: E402


class TheAdmissionRule(_WithAStore):
    def setUp(self) -> None:
        super().setUp()
        self.cache = MetaCache(":memory:", "s1")
        self.addCleanup(self.cache.close)
        self.writer = op.OverlayWriter(self.store, "m1", ttl=100, now=self.now, cache=self.cache)
        self.writer.put([self.spec])
        self.layer = next(k for k in self.stub.files[self.rid] if "/layers/" in k)

    def test_a_file_replaced_between_the_listing_and_the_read_is_not_cached_under_the_old_id(self):
        valid = self.stub.files[self.rid][self.layer]
        corrupt = bytes(len(valid))                                    # the same length, not a record
        self.stub.files[self.rid][self.layer] = corrupt
        corrupt_id = self.stub.file_id(corrupt)

        def swap_back() -> None:
            self.stub.files[self.rid][self.layer] = valid

        self.stub.get_hooks = [(lambda path: "/file/" in path and "layers" in path, swap_back)]
        fresh = op.OverlayWriter(self.store, "m2", ttl=100, now=self.now, cache=self.cache)
        fresh.read_store()
        self.assertIsNone(self.cache.body(corrupt_id, len(valid)),
                          "the valid bytes read after the swap were cached under the id the listing gave for the corrupt file")

    def test_an_unchanged_folder_is_cached_as_before(self):
        fresh = op.OverlayWriter(self.store, "m2", ttl=100, now=self.now, cache=self.cache)
        entry = next(e for e in self.client_listing() if e["name"] in self.layer)
        fresh.read_store()
        self.assertIsNotNone(self.cache.body(entry["id"], entry["size"]))

    def client_listing(self):
        folder = self.layer.rpartition("/")[0]
        return self.store.client.list_dir_listing(self.rid, folder, fresh=True).entries


class TheColdReadByZip(_WithAStore):
    """Slice 2a: a folder of cold records comes in zip tasks, the same records as one by one, admitted to the cache by the same rule."""

    def many(self, n: int = 14) -> None:
        for i in range(n):
            src = self.work / f"f{i}.txt"
            src.write_bytes(f"content {i}".encode())
            op.OverlayWriter(self.store, "m1", ttl=100, now=self.now).put([op.FileSpec(f"d/f{i}.txt", src, 1)])

    def cold(self, **kw) -> "tuple[op.OverlayWriter, object]":
        cache = MetaCache(":memory:", "s1")
        self.addCleanup(cache.close)
        w = op.OverlayWriter(self.store, "m2", ttl=100, now=self.now, cache=cache)
        return w, cache

    def counted(self, fn):
        count = {"file": 0, "zip": 0}
        self.stub.get_hooks = [(lambda path: count.__setitem__("file", count["file"] + ("/file/" in path)) or False, lambda: None),
                               (lambda path: count.__setitem__("zip", count["zip"] + ("/zip-task/" in path)) or False, lambda: None)]
        out = fn()
        self.stub.get_hooks = []
        return out, count

    def test_the_same_store_is_read_with_far_fewer_file_requests(self):
        self.many()
        w, cache = self.cold()
        zipped, zc = self.counted(w.read_store)
        import git_remote_seafile.blob.overlay_put as mod
        old, mod.ZIP_READS = mod.ZIP_READS, False
        try:
            w2, _ = self.cold()
            single, sc = self.counted(w2.read_store)
        finally:
            mod.ZIP_READS = old
        self.assertEqual(sorted(f[0] for f in zipped.files), sorted(f[0] for f in single.files))
        self.assertEqual({f[0]: f[2] for f in zipped.files}, {f[0]: f[2] for f in single.files})
        self.assertGreater(zc["zip"], 0)
        self.assertLess(zc["file"], sc["file"] // 2)

    def test_the_zip_bodies_are_in_the_cache_afterwards(self):
        self.many()
        w, cache = self.cold()
        w.read_store()
        w3 = op.OverlayWriter(self.store, "m3", ttl=100, now=self.now, cache=cache)
        _, count = self.counted(w3.read_store)
        self.assertEqual((count["file"], count["zip"]), (0, 0))

    def test_a_server_that_refuses_the_task_is_read_one_by_one(self):
        self.many()
        self.stub.faults["zip_task"] = 403
        w, _ = self.cold()
        st = w.read_store()
        self.assertGreaterEqual(len(st.valid_layers()), 14)
        self.assertFalse(w._zip.usable)


if __name__ == "__main__":
    unittest.main()
