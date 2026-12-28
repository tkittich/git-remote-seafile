"""Round 18 repairs of the writer (decisions D33 to D36; DESIGN_REVIEW_TRIAGE_R18.md): one proved root for every decision, outcomes, cleanup, renewal cost.

Each test was red on ``539e275``.  Run with ``unittest``, not pytest (the stub's subprocess handles).  The probes behind them are Opus's and Gemini's round 18 reports.
"""

from __future__ import annotations

import pathlib
import re
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_blob_store import StoreCase  # noqa: E402

from git_remote_seafile.blob import format_v1 as fmt  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402
from git_remote_seafile.blob.store import StoreError  # noqa: E402
from git_remote_seafile.client import SeafileAPIError  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent / "git_remote_seafile" / "blob"


class _Base(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.store.check_root(create=True)
        self.stub.faults["listing_ids"] = 1
        self.stub.faults["replace_copies"] = 1
        self.stub.clock = 1000

    def writer(self, cls=op.OverlayWriter, **kw):
        kw.setdefault("ttl", 100)
        kw.setdefault("now", lambda: float(self.stub.clock or 0))
        return cls(self.store, "m1", **kw)

    def file(self, name: str, data: bytes) -> op.FileSpec:
        p = self.work / name
        p.write_bytes(data)
        return op.FileSpec(f"docs/{name}", p, 1)

    def present(self, digest: str) -> bool:
        return any(k.endswith("/" + digest) for k in self.stub.files[self.rid])

    def lag_after_witness(self, w: op.OverlayWriter, snapshot, pred) -> None:
        """From the moment the witness has passed, the listings ``pred(path, actor)`` picks are answered by the lagging replica holding ``snapshot``."""
        real = w.witness

        def witness(pending):
            root = real(pending)
            self.stub.lagging_replica(snapshot, pred)
            return root

        w.witness = witness                                            # type: ignore[method-assign]


class OneProvedRoot(_Base):
    """D33: the root listing that showed the pending file is the root every later decision of the put descends from (PROTOCOL I9)."""

    def test_the_presence_check_is_not_fed_by_a_lagging_replica(self):
        spec = self.file("x.bin", b"x" * 1000)
        self.store.put(spec.source)
        digest = op.sha256_file(spec.source)[0]
        snap = self.stub.snapshot()                                    # the replica lags from here
        for k in [k for k in self.stub.files[self.rid] if k.endswith("/" + digest)]:
            self.stub.files[self.rid].pop(k)                           # housekeeping freed it: nothing named it
        root = self.store.root
        w = self.writer()
        self.lag_after_witness(w, snap, lambda p, a: p in (root, f"{root}/blobs", f"{root}/blobs/{digest[:2]}"))
        r = w.put([spec])
        self.assertEqual((r.stored, r.outcome), (False, "unknown"), r.why)          # the replica never showed the layer: not called stored
        self.assertTrue(self.present(digest), "the replica's old listing was believed, and the object was not sent")
        self.stub.lag.clear()
        r = self.writer().put([spec])                                  # and it goes through once the replica is gone
        self.assertTrue(r.stored, r.why)
        self.assertTrue(self.present(digest), "stored, and no copy of the object exists")

    def test_the_claim_is_not_fed_by_a_lagging_replica(self):
        a = self.file("a.txt", b"alpha")
        first = self.writer().put([a])
        snap = self.stub.snapshot()
        self.stub.clock = 1010
        self.writer().write_record("delete", {"v": 1, "kind": "delete", "nonce": "d" * 16, "seq": first.seq + 5, "wait": 100, "machine": "p",
                                              "path": "docs/a.txt", "layer": None})
        self.stub.clock = 1020
        a.source.write_bytes(b"alpha2")
        root = self.store.root
        w2 = self.writer()
        real_entries = w2._entries

        def entries(folder):                                           # step 2's read of deletes/ is answered by the replica too
            if folder.startswith("deletes"):
                self.stub.lagging_replica(snap, lambda p, a: p.startswith(f"{root}/deletes"))
                try:
                    return real_entries(folder)
                finally:
                    self.stub.lag.clear()
            return real_entries(folder)

        w2._entries = entries                                          # type: ignore[method-assign]
        self.lag_after_witness(w2, snap, lambda p, a: p == root or p.startswith(f"{root}/deletes"))
        r = w2.put([a])
        self.assertEqual((r.stored, r.outcome), (False, "unknown"), r.why)
        self.assertGreater(r.seq, first.seq + 5, "claimed below a delete record made before it")
        self.stub.lag.clear()
        r = self.writer().put([a])
        self.assertTrue(r.stored, r.why)
        honest = self.writer().read_store()
        layer = next(x for x in honest.valid_layers() if x.id == r.layer.id)
        self.assertFalse(honest.hiding(layer, "docs/a.txt") and not r.hidden_by, "landed hidden under a delete and the person was not told")
        self.assertGreater(r.seq, first.seq + 5, "claimed below a delete record made before it")

    def test_no_second_root_listing_in_the_writer_or_the_housekeeper(self):
        """The grep guard: ``freshness._root(`` appears once in each module, in the witness (the housekeeper proves its own run file through it)."""
        for name, limit in (("overlay_put.py", 1), ("overlay_hk.py", 1)):
            n = len(re.findall(r"freshness\._root\(", (ROOT / name).read_text(encoding="utf-8")))
            self.assertLessEqual(n, limit, f"{name} lists the root {n} times: a second root is a second witness")


class OutcomesAndCleanup(_Base):
    def test_a_layer_over_the_cap_only_with_its_real_parents_is_refused_before_the_flag(self):
        w = self.writer()
        w.client.upload_file(w.repo, f"{w.store.root}/blobs/00", f"{0:064x}", b"x", replace=False)          # the folders of what the layers name are there, or the put stops at them
        for i in range(40):
            w.write_record("layer", {"v": 1, "kind": "layer", "seq": i + 1, "parents": [], "expires": 10 ** 9, "machine": f"m{i}", "complete": [],
                                     "links": {"skipped": [], "followed": []}, "tree": {"": {"mtime_ns": 0, "entries": [[f"f{i}", "f", 1, 1, 0, f"{i:064x}"]]}}})
        spec = self.file("a.txt", b"alpha")
        digest = op.sha256_file(spec.source)[0]
        tree = op.tree_of([(spec, digest, 5)], [])
        _, planned, _ = fmt.encode("layer", {"v": 1, "kind": "layer", "seq": 0, "parents": [], "expires": 0, "machine": "m1", "complete": [],
                                             "links": {"skipped": [], "followed": []}, "tree": tree})
        old = fmt.MAX_COMPRESSED
        fmt.MAX_COMPRESSED = len(planned) + 40
        try:
            with self.assertRaises(StoreError):                        # a StoreError, not a FormatError
                w.put([spec])
        finally:
            fmt.MAX_COMPRESSED = old
        self.assertEqual(len(w.read_store().pending), 1, "no layer landed, but the object was uploaded: the newest pending file names it until it expires (round 19, D60)")

    def test_an_api_error_around_the_layer_write_is_unknown_not_a_traceback(self):
        w = self.writer()
        real = w.write_record

        def boom(kind, obj):
            if kind == "layer":
                raise SeafileAPIError("the listing after the layer upload failed")
            return real(kind, obj)

        w.write_record = boom                                          # type: ignore[method-assign]
        r = w.put([self.file("a.txt", b"alpha")])
        self.assertEqual(r.outcome, "unknown", r.why)
        self.assertEqual(len(w.read_store().pending), 1, "a layer may have landed: the pending file stays")

    def test_every_attempt_late_leaves_no_late_layer_behind(self):
        self.stub.faults["stamp_skew"] = ("/layers/", 10_000)
        w = self.writer()
        r = w.put([self.file("a.txt", b"alpha")])
        self.assertEqual(r.outcome, "not stored")
        st = w.read_store()
        self.assertEqual((len(st.late_layers()), len(st.pending)), (0, 1))     # no late layer; the newest pending file stays for the uploaded object (round 19, D60)
        self.assertNotEqual(st.verdict(None)[0], "refuse")

    def test_a_failing_look_for_hiding_deletes_is_a_note_not_a_failed_put(self):
        w = self.writer()
        real = w._read_after

        def flaky(st, layer):
            raise SeafileAPIError("502")                               # the look after the layer fails (round 21: it reads nothing again, so this is the whole look)

        w._read_after = flaky                                          # type: ignore[method-assign]
        r = w.put([self.file("a.txt", b"alpha")])
        self.assertTrue(r.stored, r.why)
        self.assertTrue(any("delete" in n for n in r.notes), r.notes)
        self.assertTrue(callable(real))

    def test_a_deleted_pending_file_is_not_listed_again_by_the_cleanup(self):
        w = self.writer()
        self.stub.log.clear()
        w.put([self.file("a.txt", b"alpha")])
        listings = [p for m, p in self.stub.log if m == "GET" and "/dir/" in p and "pending" in p]
        self.assertLessEqual(len(listings), 6, listings)         # 7 before round 18: the cleanup listed a deleted file again; the stale check reuses the witness's pending listing (round 20, D77)


class TheSettings(_Base):
    """D107 and D111 (round 21): one table of settings; ``pending-expiry`` is not one any more, and a record an older version wrote is ignored (the lease never exceeds the grace)."""

    def test_the_refusals(self):
        from git_remote_seafile.blob import settings
        self.assertIn("not a setting any more", settings.refusal("pending-expiry", 6 * 3600))
        self.assertEqual(settings.refusal("wait", 10 ** 8), "")                                 # about 3 years: inside the format's bound
        self.assertIn("at most 3650 days", settings.refusal("wait", 10 ** 9))                    # round 24: a wait the format cannot hold would make every delete fail
        self.assertIn("2 hours", settings.refusal("wait", 0))                                  # round 19, D64: a wait below the drift makes the chain false
        self.assertIn("2 hours", settings.refusal("wait", 3600))
        self.assertEqual(settings.refusal("wait", 7200), "")
        for value in ("off", "report-only", "tombstone", "auto"):
            self.assertIn("setting is gone", settings.refusal("housekeeping", value))

    def test_a_put_uses_the_fixed_lease_whatever_an_older_setting_says(self):
        w = op.OverlayWriter(self.store, "m1", now=lambda: float(self.stub.clock or 0))
        w.write_record("setting", {"v": 1, "kind": "setting", "seq": 1, "nonce": "4" * 16, "name": "pending-expiry", "value": 30 * 86400, "machine": "m1"})
        seen = []
        real = w.write_pending

        def spy(seq, objects, ttl, *a, **k):
            seen.append(ttl)
            return real(seq, objects, ttl, *a, **k)

        w.write_pending = spy                                          # type: ignore[method-assign]
        r = w.put([self.file("a.txt", b"alpha")])
        self.assertTrue(r.stored, r.why)
        self.assertEqual(seen, [24 * 3600])
        self.assertEqual(r.notes, [])


class RenewalCost(_Base):
    def pending_uploads(self, skew: float) -> int:
        specs = [self.file(f"f{i}.txt", f"data {i}".encode()) for i in range(10)]
        self.stub.log.clear()
        w = self.writer(now=lambda: float(self.stub.clock or 0) + skew)
        self.assertTrue(w.put(specs).stored)
        return sum(1 for m, p in self.stub.log if m == "UPLOAD" and "/pending/" in p)

    def test_a_local_clock_that_is_wrong_does_not_decide_how_often_to_renew(self):
        self.assertEqual(self.pending_uploads(95), 1)


if __name__ == "__main__":
    unittest.main()
