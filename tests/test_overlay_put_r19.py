"""Round 19 repairs of the writer (decisions D55 to D59; DESIGN_REVIEW_TRIAGE_R19.md): an honest second writer is not a lagging replica, a failing renewal inside an upload is
recorded once, the after-read is proved, a name at the top of the seq range does not stop every put, a later format's record below the claim matters.

Run with ``unittest``, not pytest (the stub's subprocess handles).  The probes behind them are Opus's, Gemini's and GLM-5.4's round 19 reports.
"""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_blob_store import StoreCase  # noqa: E402

from git_remote_seafile.blob import format_v1 as fmt  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402
from git_remote_seafile.blob.store import StoreError  # noqa: E402

DELETE = {"v": 1, "kind": "delete", "nonce": "00000000000000b1", "seq": 50, "wait": 600, "machine": "other", "path": "docs/x.txt", "layer": None}


class _Base(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.store.check_root(create=True)
        self.stub.faults["listing_ids"] = 1
        self.stub.faults["replace_copies"] = 1
        self.stub.clock = 1000

    def writer(self, **kw):
        kw.setdefault("ttl", 100)
        kw.setdefault("now", lambda: float(self.stub.clock or 0))
        return op.OverlayWriter(self.store, kw.pop("machine", "m1"), **kw)

    def file(self, name: str, data: bytes) -> op.FileSpec:
        p = self.work / name
        p.write_bytes(data)
        return op.FileSpec(f"docs/{name}", p, 1)

    def pending_files(self) -> "list[str]":
        return sorted(k.rpartition("/")[2] for k in self.stub.files[self.rid] if "/pending/" in k)

    def once_after(self, obj, name: str, effect) -> None:
        """Run *effect* once, right after ``obj.name`` returns (another actor writes between two requests of this put)."""
        real = getattr(obj, name)
        done = {"n": 0}

        def wrapped(*a, **k):
            out = real(*a, **k)
            if not done["n"]:
                done["n"] = 1
                effect()
            return out

        setattr(obj, name, wrapped)


class HonestWriters(_Base):
    """D55: another writer changing a folder between the root listing and that folder's listing is not a stale cache."""

    def test_a_pending_file_written_between_the_root_and_the_pending_listing(self):
        other = self.writer(machine="m2")
        w = self.writer()
        self.once_after(w, "unproved_root", lambda: other.write_pending(1, [], 100))
        r = w.put([self.file("a.txt", b"alpha")])                     # NotFresh before round 19
        self.assertTrue(r.stored, r.why)

    def test_an_object_stored_between_the_witness_and_the_presence_check(self):
        other_file = self.file("o.txt", b"other")
        w = self.writer()
        self.once_after(w, "witness", lambda: self.store.put(other_file.source))
        r = w.put([self.file("a.txt", b"alpha")])
        self.assertTrue(r.stored, r.why)

    def test_a_lagging_replica_still_fails_closed_after_every_try(self):
        spec = self.file("a.txt", b"alpha")
        self.store.put(spec.source)
        snap = self.stub.snapshot()
        other_file = self.file("o.txt", b"other")
        self.store.put(other_file.source)                               # blobs/ changed since the snapshot
        root = self.store.root
        self.stub.lagging_replica(snap, lambda p, a: p == f"{root}/blobs")
        with self.assertRaises(StoreError):
            self.writer().put([spec])


class TheFanOutFolderIsProvedToo(_Base):
    def test_a_stale_shard_listing_beside_a_fresh_blobs_listing_is_not_believed(self):
        """Round 19 (Gemini, ``stale_model`` B3): only ``blobs/<xx>`` lags and a sibling keeps the shard in ``blobs/``, so ``blobs`` is fresh and the shard's own listing is the
        only thing that can be caught.  A mutant listing the shard without the id chain survived every test (the shipped row lagged both)."""
        spec = self.file("x.bin", b"x" * 1000)
        self.store.put(spec.source)
        digest = op.sha256_file(spec.source)[0]
        shard = digest[:2]
        root = self.store.root
        self.stub.files[self.rid][f"{root}/blobs/{shard}/{'f' * 64}"] = b"sibling"     # keeps ``blobs/<xx>`` listed once h is gone
        snap = self.stub.snapshot()
        for k in [k for k in self.stub.files[self.rid] if k.endswith("/" + digest)]:
            self.stub.files[self.rid].pop(k)                           # housekeeping freed it
        self.stub.lagging_replica(snap, lambda p, a: p == f"{root}/blobs/{shard}")
        with self.assertRaises(StoreError):                            # refused: nothing was decided from the replica
            self.writer().put([spec])
        self.stub.lag.clear()
        r = self.writer().put([spec])
        self.assertTrue(r.stored, r.why)
        self.assertTrue(any(k.endswith("/" + digest) for k in self.stub.files[self.rid]), "stored, and no copy of the object exists")






class TheObjectsOfAPutThatDied(_Base):
    """D60 (DeepSeek DS19-3, GLM G1/G3): objects uploaded by a put that failed were named by nothing, so no rule could ever free them."""

    def test_a_put_that_fails_after_uploading_leaves_its_newest_pending_file_and_the_object_is_a_dead_puts_after_the_expiry(self):
        from git_remote_seafile.blob import overlay_hk as hk
        w = self.writer()
        real = self.store.put

        def wrapped(path, progress=None, pin=None, presence=None):
            real(path, progress=progress, pin=pin, presence=presence)
            raise StoreError("the connection dropped after the object landed")

        self.store.put = wrapped                                         # type: ignore[method-assign]
        spec = self.file("a.txt", b"alpha")
        with self.assertRaises(StoreError):
            w.put([spec])
        digest = op.sha256_file(spec.source)[0]
        st = w.read_store()
        self.assertEqual([pf.obj["for"] for pf in st.pending], ["put"])
        self.store.put = real                                            # type: ignore[method-assign]
        self.stub.clock = 1000 + 100 + 3600 + 10                         # past the file's expires and the drift
        report = hk.Housekeeper(self.store, "m1", local_now=lambda: float(self.stub.clock or 0)).free()
        self.assertTrue(report.decided, report.refused)
        self.assertIn(digest, report.due)
        self.assertIn(digest, report.dead_puts)

    def test_an_object_only_a_late_layer_names_is_kept_in_both_routes(self):
        spec = self.file("a.txt", b"alpha")
        digest, size = op.sha256_file(spec.source)
        w = self.writer()
        tree = op.tree_of([(spec, digest, size)], [])
        self.store.put(spec.source)
        self.stub.clock = 1500
        w.write_record("layer", w.layer_obj(1, [], 1100, [], tree))      # listed at 1500, after its expires 1100: late
        valid = w.read_store()
        self.assertEqual(len(valid.late_layers()), 1)
        keep, cand = valid.keep_set(1600)
        _, slow = valid.keep_set_slow(1600)
        self.assertEqual((digest in cand, digest in slow, digest in keep), (False, False, True))


class AfterRead(_Base):
    def test_a_delete_served_by_a_lagging_replica_does_not_empty_hidden_by(self):
        """D57 (Opus O3): the delete landed before the layer; the replica serving ``deletes/`` is older.  The put must say so or warn; never stored with nothing said."""
        spec = self.file("x.txt", b"xx")
        w = self.writer()
        snap = self.stub.snapshot()
        root = self.store.root
        real = w.write_record

        def write_record(kind, obj):
            if kind == "layer":
                other = self.writer(machine="m2")
                other.write_record("delete", dict(DELETE, seq=obj["seq"] + 1))
                out = real(kind, obj)
                self.stub.lagging_replica(snap, lambda p, a: p == f"{root}/deletes" or p.startswith(f"{root}/deletes/"))
                return out
            return real(kind, obj)

        w.write_record = write_record                                    # type: ignore[method-assign]
        r = w.put([spec])
        self.assertTrue(r.stored, r.why)
        self.assertTrue(r.hidden_by or any("delete" in n for n in r.notes), f"stored, and nothing says a delete hides it: {r.hidden_by} {r.notes}")


class NamesAndKinds(_Base):
    def test_a_junk_name_at_the_top_of_the_seq_range_does_not_stop_the_put(self):
        self.stub.files[self.rid][f"{self.store.root}/pending/{fmt.MAX_SEQ:010d}-{'a' * 16}"] = b"junk"
        r = self.writer().put([self.file("a.txt", b"alpha")])             # a raw FormatError before round 19
        self.assertTrue(r.stored, r.why)

    def test_a_record_of_a_later_format_below_the_claim_stops_the_put(self):
        """D59: a delete that lands between the read and the witness, below the claim, and that this version cannot read: the filter let it through."""
        w = self.writer()
        late = {"v": 2, "kind": "delete", "nonce": "00000000000000c1", "seq": 1, "wait": 600, "machine": "new", "path": "docs/x.txt", "layer": None}
        _path, data, rid = None, None, None

        def effect():
            nonlocal _path, data, rid
            # a v2 record cannot be encoded by this version: store the bytes by hand under a v1 name that carries its hash
            import hashlib
            import json
            data = json.dumps(late, sort_keys=True, separators=(",", ":")).encode()
            rid = hashlib.sha256(data).hexdigest()
            self.stub.files[self.rid][f"{self.store.root}/deletes/0/{0:010d}-{rid}.delete"] = data

        self.once_after(w, "write_pending", effect)
        try:
            r = w.put([self.file("a.txt", b"alpha")])
        except StoreError as exc:
            self.assertIn("later format", str(exc))
            return
        self.assertIn("stale", r.restarts, "the record below the claim was filtered out")

    def test_a_pending_file_of_another_writer_at_or_above_the_claim_is_seen(self):
        """D59 (Gemini): ``pending/`` is in the stale check; the put's own pending file is not a record it missed."""
        w = self.writer()
        other = self.writer(machine="m2")
        self.once_after(w, "write_pending", lambda: other.write_pending(10, [], 100))
        r = w.put([self.file("a.txt", b"alpha")])
        self.assertTrue(r.stored, r.why)
        self.assertEqual(r.restarts.count("stale"), 1, r.restarts)


if __name__ == "__main__":
    unittest.main()
