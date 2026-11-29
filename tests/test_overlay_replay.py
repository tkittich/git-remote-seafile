"""The trail corpus against the code (``tools/pending_trails.json``; the gate's hard condition: the replay).

A row is a losing trail of the final with one rule removed.  The replay runs the code's real writer on ``SeafileStub`` with the row's faults and asserts the predicate the
row ends in does **not** hold; and it runs a **mutant** (a test subclass that drops the rule: the repo's way, not a switch in shipped code, decision D24) and asserts the
predicate holds: a replay that cannot lose is no replay.  Rows that need a housekeeper, an undo or a person's delete are named below: they are replayed when those exist
(the test fails if a row appears or disappears from this list without a decision).  Run with ``unittest``, not pytest.
"""

from __future__ import annotations

import json
import pathlib
import sys
import threading
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_blob_store import StoreCase  # noqa: E402

from git_remote_seafile.blob import format_v1 as fmt  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402

CORPUS = json.loads((pathlib.Path(__file__).resolve().parent.parent / "tools" / "pending_trails.json").read_text(encoding="utf-8"))
ROWS = {c["rule"]: c for c in CORPUS}
PUT_SIDE = {"put", "clock"}
REPLAYED = {"no_readback_of_the_layer", "renewal_trusted_after_the_old_expiry"}        # the second: its put side (the housekeeper's half needs the housekeeper)


def hold_second_object(stub):
    """A hold on the upload of the **second** object of a put (the first is stored and protected by the pending file): returns a ``Pause``."""
    from e2e_harness import Pause
    hold, seen = Pause(), {"n": 0}

    def hook() -> None:
        seen["n"] += 1
        if seen["n"] == 2:
            hold()

    stub.request_hooks.append(("UPLOAD", lambda path: "/blobs/" in path, hook))
    return hold


class _Base(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.store.check_root(create=True)
        self.stub.faults["listing_ids"] = 1
        self.stub.faults["replace_copies"] = 1
        self.stub.clock = 1000
        self.src = self.work / "a.txt"
        self.src.write_bytes(b"alpha")
        self.spec = op.FileSpec("docs/a.txt", self.src, 1)

    def writer(self, cls=op.OverlayWriter):
        return cls(self.store, "m1", ttl=100, now=lambda: float(self.stub.clock or 0))

    def silent(self, result: op.PutResult, store) -> bool:
        """SILENT: the put said stored and **its layer** does not count (not 'no layer counts': the replay may start from a store that has layers)."""
        return result.stored and result.layer is not None and result.layer.id not in {x.id for x in store.valid_layers()}


class TheLayerReadBackRow(_Base):
    def replay(self, row: dict, writer_class=op.OverlayWriter):
        """Arm the stub with the row's faults (the put's steps that say a write was reported ok and lost), run the writer, return ``(result, store)``."""
        for _, actor, step in row["steps"]:
            self.assertIn(actor, PUT_SIDE, "this row needs a housekeeper or an undo")
            if step.startswith("P writes layer") and "LOST" in step:
                self.stub.faults["drop_upload"] = "/layers/"
        w = self.writer(writer_class)
        result = w.put([self.spec])
        return result, w.read_store()

    def test_the_code_stores_and_two_mutants_are_silent(self):
        row = ROWS["no_readback_of_the_layer"]
        self.assertEqual(row["ends_in"], "SILENT")
        result, store = self.replay(row)
        self.assertFalse(self.silent(result, store))
        self.assertEqual(len(store.valid_layers()), 1)

        class Believes(op.OverlayWriter):
            """Mutant 1 (narrow): on a layer that is not listed, believe the answer and take the local clock as its time (the rule removed, nothing else)."""

            def write_record(self, kind, obj):
                try:
                    return super().write_record(kind, obj)
                except op.LostWrite:
                    if kind != "layer":
                        raise
                    path, data, rid = fmt.encode(kind, obj)
                    return op.Written(path, rid, int(self.now()), (path,), len(data))

        class SizeBlind(op.OverlayWriter):
            """Mutant 2: list the folder but accept the name at any size (J17's guard removed): a cut layer is believed."""

            def write_record(self, kind, obj):
                if kind != "layer":
                    return super().write_record(kind, obj)
                path, data, rid = fmt.encode(kind, obj)
                folder, _, name = path.rpartition("/")
                self.client.mkdir_p(self.repo, self._folder(folder))
                self.client.upload_file(self.repo, self._folder(folder), name, data, replace=False)
                listed = [int(e["mtime"]) for e in self._entries(folder) if fmt.parse_path(f"{folder}/{e['name']}") and fmt.parse_path(f"{folder}/{e['name']}")[2] == rid]
                if not listed:
                    raise op.LostWrite("not there")
                return op.Written(path, rid, min(listed), (path,), len(data))

        for mutant, fault in ((Believes, "drop_upload"), (SizeBlind, "corrupt_upload")):
            with self.subTest(mutant.__name__):
                self.stub.reset()
                self.setUp()
                self.stub.faults[fault] = "/layers/"
                w = self.writer(mutant)
                res = w.put([self.spec])
                self.assertTrue(self.silent(res, w.read_store()), "the mutant must lose where the code does not: the replay would prove nothing")


class TheRenewalRow(_Base):
    """``renewal_trusted_after_the_old_expiry`` (LOSS in 22): its put side.  The trail: the put's lease lapses between two objects, a housekeeper frees an object the put relied
    on, the renewal is trusted, the layer lands in time naming the freed object.  The code rechecks presence of every object on a proved listing; the mutant (``draft7``:
    a renewal is trusted) does not."""

    def scenario(self, writer_class):
        second = self.work / "b.txt"
        second.write_bytes(b"beta")
        specs = [self.spec, op.FileSpec("docs/b.txt", second, 1)]
        digest_a = op.sha256_file(self.src)[0]
        w = self.writer(writer_class)
        gate = hold_second_object(self.stub)
        out: dict = {}
        t = threading.Thread(target=lambda: out.update(r=w.put(specs)))
        t.start()
        self.assertTrue(gate.reached.wait(10))
        self.stub.clock = 5000                                            # the put slept past its lease (1000 + 100)
        for key in [k for k in self.stub.files[self.rid] if k.endswith(digest_a)]:
            self.stub.files[self.rid].pop(key)                            # the housekeeper's free stands for itself here (the corpus row's last steps)
        gate.release()
        t.join(40)
        return out["r"], w.read_store(), digest_a

    def loses(self, result, store, digest_a) -> bool:
        """LOSS: a layer that counts names an object no copy of which is left."""
        present = any(k.endswith(digest_a) for k in self.stub.files[self.rid])
        return result.stored and digest_a in set(store.view().values()) and not present

    def test_the_code_rechecks_presence_after_a_lapsed_renewal_and_the_mutant_loses(self):
        row = ROWS["renewal_trusted_after_the_old_expiry"]
        self.assertEqual(row["ends_in"], "LOSS")
        result, store, digest = self.scenario(op.OverlayWriter)
        self.assertTrue(result.stored)
        self.assertFalse(self.loses(result, store, digest))

        class Trusts(op.OverlayWriter):
            """The ``draft7`` mutant: a renewal listed after the old expiry is trusted (no witness, no presence recheck)."""

            def _renew(self, pending, expires, seq, objects, ttl, written):
                new, new_expires, _ = super()._renew(pending, expires, seq, objects, ttl, written)
                return new, new_expires, False

        self.stub.reset()
        self.setUp()
        result, store, digest = self.scenario(Trusts)
        self.assertTrue(self.loses(result, store, digest), "the mutant must lose where the code does not: the replay would prove nothing")


class TheRowsStillToReplay(unittest.TestCase):
    def test_the_rows_that_need_a_housekeeper_an_undo_or_a_person_are_the_expected_ones(self):
        needs = {name for name, c in ROWS.items() if {r[1] for r in c["steps"]} - PUT_SIDE}
        self.assertEqual(len(ROWS), 13)
        self.assertEqual(needs, set(ROWS) - {"no_readback_of_the_layer"})          # the renewal row has a housekeeper in it: its put side is replayed above
        self.assertTrue(REPLAYED <= set(ROWS))


if __name__ == "__main__":
    unittest.main()
