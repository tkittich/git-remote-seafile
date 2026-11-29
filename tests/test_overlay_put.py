"""The writer of one overlay put (git_remote_seafile/blob/overlay_put.py) on the stub: the order of the writes, the read-backs, the lost and cut writes, a copy."""

from __future__ import annotations

import pathlib
import sys
import threading
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_blob_store import StoreCase  # noqa: E402

from git_remote_seafile.blob import format_v1 as fmt  # noqa: E402
from git_remote_seafile.blob import overlay as ov  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402


class _WithAWriter(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.store.check_root(create=True)
        self.stub.faults["listing_ids"] = 1
        self.stub.clock = 1000
        self.writer = op.OverlayWriter(self.store, "m1", ttl=100, now=lambda: float(self.stub.clock or 0))
        self.src = self.work / "a.txt"
        self.src.write_bytes(b"alpha")
        self.spec = op.FileSpec("docs/a.txt", self.src, 1700000000000000000)

    def files(self) -> "dict[str, bytes]":
        return dict(self.stub.files.get(self.rid, {}))


class ThePutHappyPath(_WithAWriter):
    def test_a_put_stores_the_object_a_layer_and_leaves_no_pending_file(self):
        r = self.writer.put([self.spec], complete=("docs",))
        self.assertTrue(r.stored, r.why)
        self.assertEqual(r.attempts, 1)
        st = self.writer.read_store()
        self.assertEqual(len(st.valid_layers()), 1)
        self.assertEqual(st.pending, [])
        self.assertEqual(st.view(), {"docs/a.txt": r.objects[0]})
        self.assertTrue(any(k.endswith(r.objects[0]) for k in self.files()))
        self.assertEqual(st.invalid, {})

    def test_the_second_put_records_the_first_as_its_parent_and_a_higher_seq(self):
        first = self.writer.put([self.spec])
        self.src.write_bytes(b"beta")
        self.stub.clock = 1001
        second = self.writer.put([op.FileSpec("docs/a.txt", self.src, 1)])
        st = self.writer.read_store()
        layer2 = next(x for x in st.layers if x.id == second.layer.id)
        self.assertEqual(layer2.obj["parents"], [first.layer.id])
        self.assertGreater(second.seq, first.seq)
        self.assertEqual(st.view(), {"docs/a.txt": second.objects[0]})

    def test_the_pending_file_names_the_objects_before_the_object_is_uploaded(self):
        seen: dict = {}
        hold = self.stub.pause("UPLOAD", "/blobs/")
        t = threading.Thread(target=lambda: seen.update(r=self.writer.put([self.spec])))
        t.start()
        self.assertTrue(hold.reached.wait(10))
        st = self.writer.read_store()                                   # the put is parked at its first object upload
        self.assertEqual(len(st.pending), 1)
        self.assertEqual(st.pending[0].obj["objects"], [op.sha256_file(self.src)[0]])
        self.assertEqual(st.layers, [])
        hold.release()
        t.join(20)
        self.assertTrue(seen["r"].stored)


class TheLostAndCutWrites(_WithAWriter):
    def test_a_pending_write_reported_ok_and_not_stored_is_written_again(self):
        self.stub.faults["drop_upload"] = "/pending/"
        r = self.writer.put([self.spec])
        self.assertTrue(r.stored)
        self.assertEqual(self.writer.read_store().view(), {"docs/a.txt": r.objects[0]})

    def test_a_cut_pending_file_is_not_trusted_it_is_listed_at_the_wrong_size(self):
        self.stub.faults["corrupt_upload"] = "/pending/"
        r = self.writer.put([self.spec])
        self.assertTrue(r.stored)
        self.assertEqual(self.writer.read_store().invalid, {})

    def test_a_layer_reported_ok_and_not_stored_is_written_again(self):
        self.stub.faults["drop_upload"] = "/layers/"
        r = self.writer.put([self.spec])
        self.assertTrue(r.stored)
        self.assertEqual(len(self.writer.read_store().valid_layers()), 1)

    def test_a_layer_listed_after_its_expires_does_not_count_and_the_put_starts_again(self):
        hold = self.stub.pause("UPLOAD", "/layers/")
        out: dict = {}
        t = threading.Thread(target=lambda: out.update(r=self.writer.put([self.spec])))
        t.start()
        self.assertTrue(hold.reached.wait(10))
        self.stub.clock = 5000                                            # the layer lands long after the pending file's deadline (1000 + 100)
        hold.release()
        t.join(30)
        self.assertTrue(out["r"].stored)
        self.assertEqual(out["r"].attempts, 2)
        st = self.writer.read_store()
        self.assertEqual((len(st.valid_layers()), len(st.late_layers())), (1, 1))
        self.assertEqual(st.view(), {"docs/a.txt": out["r"].objects[0]})


class TheRetriedUpload(_WithAWriter):
    def test_a_copy_of_the_same_record_is_one_record_and_the_put_deletes_every_copy(self):
        rec = {"v": 1, "kind": "pending", "nonce": "a" * 16, "seq": 1, "ttl": 100, "for": "put", "machine": "m1", "objects": []}
        w = self.writer.write_record("pending", rec)
        path, data, _ = fmt.encode("pending", rec)
        self.stub.faults["replace_copies"] = 1
        self.stub.clock = 1005
        self.writer.client.upload_file(self.writer.repo, self.writer._folder("pending"), path.rpartition("/")[2], data, replace=False)
        w2 = self.writer.write_record("pending", rec)
        self.assertEqual(len(w2.copies), 2)                             # the original and the ` (1)` copy the stub keeps (a later retry replaces that copy)
        self.assertEqual(w2.listed, w.listed)                           # the earliest copy's time
        self.assertEqual(len(ov.load([(c, 1, data) for c in w2.copies]).pending), 1)
        self.writer.delete_copies(w2)
        self.assertEqual(self.writer.read_store().pending, [])


if __name__ == "__main__":
    unittest.main()
