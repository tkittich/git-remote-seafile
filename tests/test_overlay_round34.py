"""Round 34: nothing is deleted on missing evidence."""
from __future__ import annotations

import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_hk import _WithAStore  # noqa: E402

from git_remote_seafile.blob import freshness  # noqa: E402
from git_remote_seafile.blob import overlay as ov  # noqa: E402
from git_remote_seafile.blob import overlay_hk as hk  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402


class AListedRecordThatCannotBeRead(_WithAStore):
    """Round 34, Gemini D1: a listed layer, delete or setting that answered 404 was left out of the read, and the housekeeper deleted what it kept."""

    def setUp(self) -> None:
        super().setUp()
        r = self.writer.put([self.spec])
        self.assertTrue(r.stored, r.why)
        self.writer.write_record("setting", {"v": 1, "kind": "setting", "nonce": "b" * 16, "name": "housekeeping", "value": "auto", "machine": "m1"})
        self.delete("docs/a.txt")
        self.stub.clock += 100 + ov.DRIFT + 10                 # the object is due: the control run below frees it

    def run_hk(self, missing: str) -> "hk.Report":
        """A run in which every download below the folder *missing* answers not-found, with nothing remembered from before."""
        real = self.store.client.get_file_bytes
        below = f"{self.store.root.rstrip('/')}/{missing}/"

        def gone(repo_id, path, *a, **k):
            return None if path.startswith(below) else real(repo_id, path, *a, **k)

        writer = op.OverlayWriter(self.store, "m2", now=self.now)
        with mock.patch.object(self.store.client, "get_file_bytes", side_effect=gone):
            return hk.Housekeeper(self.store, "m2", local_now=self.now, writer=writer).report()

    def objects(self) -> "set[str]":
        return {k for k in self.files() if "/blobs/" in k}

    def test_the_control_run_frees_the_due_object(self):
        before = self.objects()
        rep = self.run_hk("nothing-here")
        self.assertEqual(len(rep.deleted), 1, rep)
        self.assertNotEqual(self.objects(), before)

    def test_no_permanent_folder_may_be_missing(self):
        before = self.objects()
        for folder in ("layers", "deletes", "settings"):
            with self.subTest(folder=folder):
                rep = self.run_hk(folder)
                self.assertEqual((rep.deleted, rep.tombstoned), ([], []), folder)
                self.assertTrue(rep.refused, folder)
                self.assertEqual(self.objects(), before, folder)

    def test_a_pending_file_may_vanish(self):
        entry = {"name": "x", "id": "0" * 40, "size": 3, "mtime": 1}
        with mock.patch.object(self.store.client, "get_file_bytes", return_value=None):
            self.assertIsNone(self.writer._read("pending/x", entry))
            for rel in ("layers/0/x", "deletes/x", "settings/x"):
                with self.assertRaises(freshness.NotFresh, msg=rel):
                    self.writer._read(rel, entry)


if __name__ == "__main__":
    unittest.main()
