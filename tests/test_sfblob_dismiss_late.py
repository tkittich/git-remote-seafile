"""the dismissal of late layers by ``sfblob status --repair`` (round 3, B(m)): killed puts left late layers that stop ``free`` for good once there are more than max(5, 5%) of them; one empty layer that names them in
``supersedes`` (a kind the format has) stops counting them, with nothing deleted.  A store that was copied (most layers late) is refused.  Run with ``unittest``, not pytest."""

from __future__ import annotations

import hashlib
import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

from git_remote_seafile.blob import overlay_put  # noqa: E402


class DismissLate(_Cli):
    def seed(self, on_time: int, late: int) -> None:
        self.ok("init", ADDRESS)
        for i in range(on_time + late):
            self.write(f"f{i}.txt", f"file {i}".encode())
            before = {k for k in self.stub.files[self.rid] if "/layers/" in k}
            self.ok("put", f"f{i}.txt")
            if i < late:                                                  # a put that landed too late: no later put builds on it, as a real one would not
                for key in {k for k in self.stub.files[self.rid] if "/layers/" in k} - before:
                    self.stub.birth[(self.rid, key)] = 9_000_000
        self.stub.clock = 9_000_100

    def verdict(self) -> str:
        return self.writer.read_store().verdict(None)[0]

    def test_a_dismissal_that_was_not_stored_is_not_reported_as_done(self):
        self.seed(8, 6)
        with patch.object(overlay_put.OverlayWriter, "put", return_value=overlay_put.PutResult("not stored", why="somebody else wrote")):
            code, out, err = self.sf("status", "--repair", "--yes")
        self.assertEqual(code, 1, out + err)
        self.assertNotIn("dismissed", out)
        self.assertIn("somebody else wrote", err)
        self.assertEqual(self.verdict(), "refuse")

    def test_six_late_layers_stop_freeing_and_one_dismissal_unblocks_it_without_deleting(self):
        self.seed(8, 6)
        self.assertEqual(self.verdict(), "refuse")
        before = {k for k in self.stub.files[self.rid] if "/layers/" in k}
        code, out, err = self.sf("status", "--repair", "--yes")
        self.assertEqual(code, 0, out + err)
        self.assertIn("only these layers hold", out)
        self.assertIn("f0.txt", out)
        after = {k for k in self.stub.files[self.rid] if "/layers/" in k}
        self.assertTrue(before < after and len(after) == len(before) + 1, "one layer is added and none is removed")
        self.assertEqual(self.verdict(), "free")

    def test_a_store_that_was_copied_is_refused_and_nothing_is_written(self):
        self.seed(2, 6)
        before = dict(self.stub.files[self.rid])
        code, out, err = self.sf("status", "--repair", "--yes")
        self.assertNotEqual(code, 0)
        self.assertIn("copied or synced", out + err)
        self.assertEqual(self.stub.files[self.rid], before)

    def test_it_says_the_next_free_frees_it_and_that_is_so(self):
        """W351: it promised "after the store's wait", and ``free`` deleted at once."""
        self.seed(8, 6)
        code, out, err = self.sf("status", "--repair", "--yes")
        self.assertEqual(code, 0, out + err)
        self.assertIn("freed by the next `sfblob free`", out)
        self.assertNotIn("after the store's wait", out)
        self.ok("free")
        stands = {k.rpartition("/")[2] for k in self.stub.files[self.rid] if "/blobs/" in k}
        for i in range(14):
            self.assertEqual(hashlib.sha256(f"file {i}".encode()).hexdigest() in stands, i >= 6, f"f{i}.txt")

    def test_a_file_a_deleted_name_also_holds_is_listed_as_given_up(self):
        """W352: ``delete`` had hidden the other name, and the repair said no file was only in the late layers."""
        self.ok("init", ADDRESS)
        for name in ("a.txt", "b.txt", "c.txt"):
            self.write(name, name.encode())
            self.ok("put", name)
        self.write("same.txt", b"the same bytes")
        self.ok("put", "same.txt")
        self.ok("delete", "same.txt", "--yes")
        self.write("copy.txt", b"the same bytes")
        before = {k for k in self.stub.files[self.rid] if "/layers/" in k}
        self.ok("put", "copy.txt")
        for key in {k for k in self.stub.files[self.rid] if "/layers/" in k} - before:
            self.stub.birth[(self.rid, key)] = 9_000_000
        self.stub.clock = 9_000_100
        code, out, err = self.sf("status", "--repair", "--dry-run")
        self.assertIn("copy.txt", out, out + err)
        self.assertNotIn("no file is only in these layers", out)

    def test_a_dry_run_writes_nothing(self):
        self.seed(8, 6)
        before = dict(self.stub.files[self.rid])
        _code, out, err = self.sf("status", "--repair", "--dry-run")
        self.assertIn("would stop being counted", out, err)
        self.assertEqual(self.stub.files[self.rid], before)


if __name__ == "__main__":
    unittest.main()
