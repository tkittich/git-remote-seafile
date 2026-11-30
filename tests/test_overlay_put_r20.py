"""Round 20 changes of the writer (decisions D77, D79; DESIGN_REVIEW_TRIAGE_R20.md): the put reads each record once, a vanished file is not a corrupt one.
Run with ``unittest``, not pytest (the stub's subprocess handles)."""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_put_r19 import _Base  # noqa: E402

from git_remote_seafile.blob import overlay_put as op  # noqa: E402
from git_remote_seafile.blob.store import StoreError  # noqa: E402



class TheReadsOfAPut(_Base):
    def delete_records(self, n: int) -> None:
        w = self.writer(machine="m2")
        for i in range(n):
            w.write_record("delete", {"v": 1, "kind": "delete", "nonce": f"{i:016x}", "seq": i + 1, "wait": 600, "machine": "person", "path": f"gone/{i}", "layer": None})

    def counted_put(self, n_deletes: int) -> int:
        self.delete_records(n_deletes)
        w = self.writer()
        calls = {"n": 0}
        real = w.client.get_file_bytes

        def counting(*a, **k):
            calls["n"] += 1
            return real(*a, **k)

        w.client.get_file_bytes = counting                              # type: ignore[method-assign]
        r = w.put([self.file("a.txt", b"alpha")])
        self.assertTrue(r.stored, r.why)
        return calls["n"]

    def test_the_after_read_does_not_read_every_record_again(self):
        """Opus, Gemini, DeepSeek: a put read every record twice, so its cost grew twice as fast as the store (4,104 requests at 1,000 delete records)."""
        few, many = self.counted_put(3), self.counted_put(23)
        self.assertLessEqual(many - few, 20 + 6, f"{few} file reads with 3 delete records, {many} with 23: about one read per record, not two")

    def test_the_stale_check_reuses_the_witness_listing_of_pending(self):
        w = self.writer()
        w.put([self.file("a.txt", b"alpha")])
        root = self.store.root
        self.stub.log.clear()
        w.put([self.file("b.txt", b"beta")])
        listed = [p for m, p in self.stub.log if m == "GET" and f"p={root}/pending" in p and "/dir/" in p and "/file/" not in p]
        self.assertLessEqual(len(listed), 5, listed)             # 6 before D77: the stale check listed pending/ again through the same root


class ARestartedPut(_Base):
    """D78 (Opus, DeepSeek; ``claims_model.restarts``): the second attempt of a put whose stale check restarted starts from its first read plus the records the witness root showed,
    and does not read the store again; a record that lands after the first pending file is concurrent with it and does not restart the put again."""

    def put_beside_a_landing(self, land_on_call: int):
        w = self.writer()
        other = self.writer(machine="m2")
        reads = {"n": 0}
        real_read = w.read_store

        def counting():
            reads["n"] += 1
            return real_read()

        w.read_store = counting                                        # type: ignore[method-assign]
        landed: list = []
        real = w.write_pending
        calls = {"n": 0}

        def pending(*a, **k):
            out = real(*a, **k)
            calls["n"] += 1
            if calls["n"] == land_on_call:
                landed.append(other.put([self.file("b.txt", b"beta")]))
            return out

        w.write_pending = pending                                      # type: ignore[method-assign]
        r = w.put([self.file("a.txt", b"alpha")])
        return w, r, landed[0], reads["n"]

    def test_the_second_attempt_does_not_read_the_store_again(self):
        w, r, theirs, reads = self.put_beside_a_landing(1)
        self.assertTrue(r.stored, r.why)
        self.assertEqual(r.restarts, ["stale"])
        self.assertEqual(reads, 1, "one read to start: neither the restart nor the look after the layer reads the store again (D95)")
        mine = next(layer for layer in w.read_store().layers if layer.id == r.layer.id)
        self.assertIn(theirs.layer.id, mine.obj["parents"], "the layer the witness showed is an ancestor of this put's layer")
        self.assertGreater(r.seq, theirs.seq)

    def test_a_layer_landing_after_the_first_pending_file_does_not_restart_it_again(self):
        w2 = self.writer()
        other = self.writer(machine="m3")
        first = {"n": 0}
        real = w2.write_pending

        def pending(*a, **k):
            out = real(*a, **k)
            first["n"] += 1
            if first["n"] == 1:
                other.put([self.file("c.txt", b"gamma")])                # missed by the read: the first restart
            elif first["n"] == 2:
                other.put([self.file("d.txt", b"delta")])                # after the held pending file: concurrent
            return out

        w2.write_pending = pending                                     # type: ignore[method-assign]
        r2 = w2.put([self.file("e.txt", b"epsilon")])
        self.assertTrue(r2.stored, r2.why)
        self.assertEqual(r2.restarts, ["stale"])


class TheRound21Repairs(_Base):
    """D96 (Opus probes P1 and P4, DESIGN_REVIEW_TRIAGE_R21.md)."""

    def test_a_pending_file_that_finishes_between_the_listing_and_the_read_restarts_nothing(self):
        first = self.writer(machine="m0").put([self.file("z.txt", b"zero")])
        self.assertTrue(first.stored)
        w, o = self.writer(), self.writer(machine="m2")
        theirs: dict = {}
        real_wp = w.write_pending

        def wp(*a, **k):
            out = real_wp(*a, **k)
            if not theirs:
                theirs["p"], _ = o.write_pending(1, [], 100)          # another put's pending file below this claim, written after this put's read
            return out

        w.write_pending = wp                                           # type: ignore[method-assign]
        real_tn = w._too_new

        def tn(name, *rest):
            if theirs.get("p") and theirs["p"].path.rpartition("/")[2] in name and not theirs.get("gone"):
                theirs["gone"] = True
                o.delete_copies(theirs["p"])                          # its put finished and deleted it between the witness listing and this read
            return real_tn(name, *rest)

        w._too_new = tn                                                # type: ignore[method-assign]
        r = w.put([self.file("a.txt", b"alpha")])
        self.assertTrue(r.stored, r.why)
        self.assertEqual(r.restarts, [])

    def test_a_put_whose_renewals_all_fail_after_an_upload_keeps_its_real_lease(self):
        w = self.writer(renew_after=0.5)
        real_put = w.store.put

        def put_and_age(*a, **k):
            out = real_put(*a, **k)
            self.stub.clock = (self.stub.clock or 0) + 60              # the first object took 60 s: the next tick renews (ttl 100)
            return out

        w.store.put = put_and_age                                      # type: ignore[method-assign]
        real_wr = w.write_record
        seen = {"n": 0}

        def wr(kind, obj):
            if kind == "pending":
                seen["n"] += 1
                if seen["n"] > 1:                                      # every renewal write is answered and never listed
                    path, data, rid = op.fmt.encode(kind, obj)
                    lost = op.LostWrite("lost")
                    lost.written = op.Written(path, rid, 0, (path,), len(data))
                    raise lost
            return real_wr(kind, obj)

        w.write_record = wr                                            # type: ignore[method-assign]
        with self.assertRaises(StoreError):
            w.put([self.file("a.txt", b"alpha"), self.file("b.txt", b"beta")])
        self.assertTrue(w.uploaded)
        self.assertEqual(len(self.pending_files()), 1, "D60: the newest pending file that landed stays; the placeholder of a lost write is not it")

    def test_every_try_restarting_names_its_causes_in_plain_words(self):
        w = self.writer()
        other = self.writer(machine="m2")
        n = {"i": 0}
        real = w.write_pending

        def pending(*a, **k):
            out = real(*a, **k)
            n["i"] += 1
            other.put([self.file(f"o{n['i']}.txt", f"other {n['i']}".encode())])   # a layer the read missed, on every attempt: the stale check restarts each time
            return out

        w.write_pending = pending                                      # type: ignore[method-assign]
        r = w.put([self.file("a.txt", b"alpha")], attempts=1)
        self.assertFalse(r.stored)
        self.assertIn("another writer's records appeared", r.why)
        self.assertNotIn("not listed in time", r.why)


class TheReadIsRevalidatedByFolderId(_Base):
    """D95 (round 21: Opus P2, DeepSeek DS21-1; PROTOCOL I9 step 1): the read keeps the id of every folder it listed; the witness root lists again only what changed, in any shard."""

    def long_layer(self, w, seq: int, name: str):
        p = self.work / name
        p.write_bytes(name.encode())
        digest, size = op.sha256_file(p)
        spec = op.FileSpec(f"long/{name}", p, 1)
        w.store.put(p)
        return w.write_record("layer", w.layer_obj(seq, [], 10 ** 9, [], op.tree_of([(spec, digest, size)], [])))

    def delete_obj(self, seq: int, path: str, nonce: int) -> dict:
        return {"v": 1, "kind": "delete", "nonce": f"{nonce:016x}", "seq": seq, "wait": 600, "machine": "other", "path": path, "layer": None}

    def test_a_layer_in_an_older_shard_that_landed_before_the_witness_is_a_parent(self):
        o = self.writer(machine="m2")
        o.write_record("delete", self.delete_obj(1500, "gone/a", 1))     # the store has moved on: the newest shards are 1 and 2
        o.write_record("delete", self.delete_obj(2500, "gone/b", 2))
        self.long_layer(o, 1501, "mid1.bin")
        self.long_layer(o, 2501, "mid2.bin")
        w = self.writer()
        landed: dict = {}
        real = w.write_pending

        def pending(*a, **k):
            out = real(*a, **k)
            if not landed:
                landed["L"] = self.long_layer(o, 5, "long.bin")         # a long put claimed seq 5 long ago and lands now, in shard 0
            return out

        w.write_pending = pending                                        # type: ignore[method-assign]
        r = w.put([self.file("a.txt", b"alpha")])
        self.assertTrue(r.stored, r.why)
        self.assertEqual(r.restarts, ["stale"])
        st = w.read_store()
        self.assertIn(landed["L"].id, st.ancestors(r.layer.id), "the layer the witness showed is an ancestor of this put's layer")

    def test_an_unchanged_store_costs_no_listing_of_layers_for_the_stale_check(self):
        w = self.writer()
        for i in range(10):
            w.put([self.file(f"f{i}.txt", f"d{i}".encode())])
        self.stub.log.clear()
        r = self.writer().put([self.file("new.txt", b"new")])
        self.assertTrue(r.stored, r.why)
        dirs = [p for m, p in self.stub.log if m == "GET" and "/dir/" in p]
        self.assertLessEqual(len(self.stub.log), 56, f"{len(self.stub.log)} requests at 10 layers (61 before D95)")
        self.assertLessEqual(len(dirs), 21, f"{len(dirs)} listings at 10 layers (26 before D95)")


class TheLedgerExitRule(_Base):
    """D113 (round 21, Opus Cut 3.5): five flags became one ledger and one exit rule."""

    def run_settle(self, outcome: str, uploaded: bool, in_flight: bool = False) -> "list[str]":
        w = self.writer()
        ledger = op._Ledger()
        ledger.pending = [op.Written("pending/0/a", "a", 5, ("pending/0/a",), 1), op.Written("pending/0/b", "b", 6, ("pending/0/b",), 1), op.Written("pending/0/c", "c", 0, ("pending/0/c",), 1)]
        ledger.late = [op.Written("layers/0/late", "l", 9, ("layers/0/late",), 1)]
        ledger.in_flight = in_flight
        gone: list[str] = []
        w.delete_copies = lambda x, written=None: (gone.append(x.id), written.remove(x) if written is not None and x in written else None)   # type: ignore[method-assign,assignment]
        ledger.settle(w, outcome, uploaded)
        return gone

    def test_stored_removes_every_pending_file_and_the_late_layers(self):
        self.assertEqual(sorted(self.run_settle("stored", True)), ["a", "b", "c", "l"])

    def test_not_stored_after_an_upload_keeps_the_newest_listed_pending_file(self):
        self.assertEqual(sorted(self.run_settle("not stored", True)), ["a", "c", "l"], "b is the newest that landed; c is the placeholder of a lost write")

    def test_not_stored_before_any_upload_removes_everything(self):
        self.assertEqual(sorted(self.run_settle("not stored", False)), ["a", "b", "c", "l"])

    def test_an_unknown_layer_keeps_every_pending_file_but_not_the_late_layers(self):
        self.assertEqual(self.run_settle("unknown", True), ["l"])
        self.assertEqual(self.run_settle("not stored", True, in_flight=True), ["l"])


class AVanishedFile(_Base):
    def test_a_file_deleted_between_the_listing_and_the_read_is_not_an_invalid_record(self):
        """DeepSeek: a pending file its put deleted a moment ago read back as ``b""`` and made ``verdict`` refuse the run for 'a file that is not a valid record'."""
        w = self.writer()
        other = self.writer(machine="m2")
        pending, _ = other.write_pending(1, [], 100)
        real = w.client.get_file_bytes

        def vanishing(repo, path, *a, **k):
            if pending.path.rpartition("/")[2] in path:
                return None                                           # the 404 of a file that was deleted after it was listed
            return real(repo, path, *a, **k)

        w.client.get_file_bytes = vanishing                            # type: ignore[method-assign]
        st = w.read_store()
        self.assertEqual(st.invalid_total(), 0, st.invalid)
        self.assertEqual(st.verdict(None)[0], "free")


if __name__ == "__main__":
    unittest.main()
