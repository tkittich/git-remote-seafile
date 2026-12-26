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
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_blob_store import StoreCase  # noqa: E402

from git_remote_seafile.blob import format_v1 as fmt  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402

CORPUS = json.loads((pathlib.Path(__file__).resolve().parent.parent / "tools" / "pending_trails.json").read_text(encoding="utf-8"))
ROWS = {c["rule"]: c for c in CORPUS}
PUT_SIDE = {"put", "clock"}
REPLAYED = {"no_readback_of_the_layer"}        # the second: its put side (the housekeeper's half needs the housekeeper)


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
        seed = self.work / "seed.txt"                                      # every replay starts from a store with one valid layer in the target shard: a writer that accepts
        seed.write_bytes(b"seed")                                          # *any* layer file in the folder is silent beside it, and from an empty store it is not (round 18, Opus F5)
        self.assertTrue(self.writer().put([op.FileSpec("docs/seed.txt", seed, 1)]).stored)

    def writer(self, cls=op.OverlayWriter, local_skew: float = 0.0):
        """``local_skew``: this machine's clock is that many seconds from the server's.  A writer that judges a deadline by the local clock instead of a listed time is
        told apart from the code only when the two differ (round 18, Opus F5: the replay's local clock used to *be* the stub's clock)."""
        return cls(self.store, "m1", ttl=100, now=lambda: float(self.stub.clock or 0) + local_skew)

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
        self.assertEqual(len(store.valid_layers()), 2)                       # the seed layer and this put's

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

        class AnyLayer(op.OverlayWriter):
            """Mutant 3: the folder is listed and **any layer file in it** is taken for ours (the id test removed): silent beside an earlier layer, and from an empty store it is not."""

            def write_record(self, kind, obj):
                if kind != "layer":
                    return super().write_record(kind, obj)
                path, data, rid = fmt.encode(kind, obj)
                folder, _, name = path.rpartition("/")
                self.client.mkdir_p(self.repo, self._folder(folder))
                self.client.upload_file(self.repo, self._folder(folder), name, data, replace=False)
                listed = [int(e["mtime"]) for e in self._entries(folder) if e.get("type") != "dir" and (fmt.parse_path(f"{folder}/{e['name']}") or ("",))[0] == "layer"]
                if not listed:
                    raise op.LostWrite("not there")
                return op.Written(path, rid, min(listed), (path,), len(data))

        for mutant, fault in ((Believes, "drop_upload"), (SizeBlind, "corrupt_upload"), (AnyLayer, "drop_upload")):
            with self.subTest(mutant.__name__):
                self.stub.reset()
                self.setUp()
                self.stub.faults[fault] = "/layers/"
                w = self.writer(mutant)
                w._require_stored = lambda *a: None          # the last look would catch the mutant too: switched off, so the row proves the read-back by itself
                res = w.put([self.spec])
                self.assertTrue(self.silent(res, w.read_store()), "the mutant must lose where the code does not: the replay would prove nothing")




class TheRowsStillToReplay(unittest.TestCase):
    def test_the_rows_that_need_a_housekeeper_an_undo_or_a_person_are_the_expected_ones(self):
        needs = {name for name, c in ROWS.items() if {r[1] for r in c["steps"]} - PUT_SIDE}
        self.assertEqual(len(ROWS), 10)                                           # sixteen until round 26 took the renewal rows, the two grace rows and the undo pending file out (the undo row is the code's own form)
        self.assertEqual(needs, set(ROWS) - {"no_readback_of_the_layer"})          # the other rows have a housekeeper, an undo or a person in them; this one's put side is replayed above
        self.assertTrue(REPLAYED <= set(ROWS))


if __name__ == "__main__":
    unittest.main()
