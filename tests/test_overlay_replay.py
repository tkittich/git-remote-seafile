"""The trail corpus against the code (``tools/pending_trails.json``; the gate's hard condition: the replay).

A row is a losing trail of the final with one rule removed.  The replay runs the code's real writer on ``SeafileStub`` with the row's faults and asserts the predicate the
row ends in does **not** hold; and it runs a **mutant** (a test subclass that drops the rule: the repo's way, not a switch in shipped code, decision D24) and asserts the
predicate holds: a replay that cannot lose is no replay.  Rows that need a housekeeper, an undo or a person's delete are named below: they are replayed when those exist
(the test fails if a row appears or disappears from this list without a decision).
"""

from __future__ import annotations

import json
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_blob_store import StoreCase  # noqa: E402

from git_remote_seafile.blob import overlay_put as op  # noqa: E402
from git_remote_seafile.blob import format_v1 as fmt  # noqa: E402

CORPUS = json.loads((pathlib.Path(__file__).resolve().parent.parent / "tools" / "pending_trails.json").read_text(encoding="utf-8"))
ROWS = {c["rule"]: c for c in CORPUS}
PUT_SIDE = {"put", "clock"}


class ThePutOnlyRows(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.store.check_root(create=True)
        self.stub.faults["listing_ids"] = 1
        self.stub.clock = 1000
        self.src = self.work / "a.txt"
        self.src.write_bytes(b"alpha")
        self.spec = op.FileSpec("docs/a.txt", self.src, 1)

    def replay(self, row: dict, writer_class=op.OverlayWriter):
        """Arm the stub with the row's faults (the put's steps that say a write was reported ok and lost), run the writer, return ``(result, store view)``."""
        for _, actor, step in row["steps"]:
            self.assertIn(actor, PUT_SIDE, "this row needs a housekeeper or an undo")
            if step.startswith("P writes layer") and "LOST" in step:
                self.stub.faults["drop_upload"] = "/layers/"
            if step.startswith("P writes pending") and "LOST" in step:
                self.stub.faults["drop_upload"] = "/pending/"
        writer = writer_class(self.store, "m1", ttl=100, now=lambda: float(self.stub.clock or 0))
        result = writer.put([self.spec])
        return result, writer.read_store()

    def silent(self, result: op.PutResult, store) -> bool:
        """The row's predicate SILENT: the put said stored and no layer counts."""
        return result.stored and not store.valid_layers()

    def test_no_readback_of_the_layer_the_code_stores_and_the_mutant_is_silent(self):
        row = ROWS["no_readback_of_the_layer"]
        self.assertEqual(row["ends_in"], "SILENT")
        result, store = self.replay(row)
        self.assertFalse(self.silent(result, store))
        self.assertEqual(len(store.valid_layers()), 1)
        self.stub.reset()
        self.setUp()

        class NoLayerListing(op.OverlayWriter):
            def write_record(self, kind, obj):          # the mutant: a layer upload that was answered is believed (no listing of the folder)
                if kind != "layer":
                    return super().write_record(kind, obj)
                path, data, rid = fmt.encode(kind, obj)
                folder, _, name = path.rpartition("/")
                self.client.mkdir_p(self.repo, self._folder(folder))
                self.client.upload_file(self.repo, self._folder(folder), name, data, replace=False)
                return op.Written(path, rid, 0, (path,), len(data))

        result, store = self.replay(row, NoLayerListing)
        self.assertTrue(self.silent(result, store), "the mutant must lose where the code does not: the replay would prove nothing")


class TheRowsStillToReplay(unittest.TestCase):
    def test_the_rows_that_need_a_housekeeper_an_undo_or_a_person_are_the_expected_ones(self):
        needs = {name for name, c in ROWS.items() if {r[1] for r in c["steps"]} - PUT_SIDE}
        self.assertEqual(len(ROWS), 13)
        self.assertEqual(needs, set(ROWS) - {"no_readback_of_the_layer"})


if __name__ == "__main__":
    unittest.main()
