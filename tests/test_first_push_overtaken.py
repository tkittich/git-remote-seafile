"""A library restore that overtakes a first push or a first snapshot, and large files that are lost with their index: following the printed advice ends in a repository that can be restored.

The repository goes back to nothing while the command runs, so the entry it then writes names files that are gone, and their folders with them.
"""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import two_writer_sweep as sweep  # noqa: E402

from git_remote_seafile import payload2  # noqa: E402


class AFirstCommandOvertakenByARestore(unittest.TestCase):
    """W490: the push and the snapshot say to run repair, and repair refused for the folders that had gone."""

    def overtaken(self, pair: str) -> None:
        ran, found = sweep.run_pair(pair, only=lambda request: f"/upload-link/?p={sweep.REPO}/log/" in request)
        self.assertGreater(ran, 0, "setup: no point was run")
        self.assertEqual(found, [])

    def test_a_push(self):
        self.overtaken("first/put_back")

    def test_a_snapshot_with_a_large_file(self):
        self.overtaken("first_snapshot/put_back")


class ALargeFileLostWithItsIndex(unittest.TestCase):
    def test_the_next_snapshot_stores_and_lists_it_again_though_nothing_changed(self):
        """W493: the snapshot uploaded it, listed it nowhere and said ok, each time; a restore failed."""
        w = sweep.World()
        self.addCleanup(w.close)
        sweep.new_vault(w)
        self.assertEqual(sweep.SNAP_A.run(w).returncode, 0)
        for name in [n for n in w.files if "/payload2/" in n or "/lists2/index" in n]:
            del w.files[name]
        w.stub.listing_cache.clear()
        mended = w.cli("repair", sweep.URL, who="a/vault.git")
        self.assertEqual(mended.returncode, 0, mended.stdout + mended.stderr)
        self.assertNotEqual(sweep._restore(w).returncode, 0, "setup: the large file is gone")
        again = sweep.SNAP_A.run(w)
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertIn("nothing to push", again.stdout, "setup: a push would have listed it")
        restored = sweep._restore(w)
        self.assertEqual(restored.returncode, 0, restored.stdout + restored.stderr)
        stored = [n for n in w.files if "/payload2/" in n]
        self.assertEqual(sweep.SNAP_A.run(w).returncode, 0)
        self.assertEqual([n for n in w.files if "/payload2/" in n], stored, "the run after it uploads nothing")
        self.assertEqual(len(payload2.read_listing(w.client, w.rid, sweep.REPO, w.head().state.indexes).names), 1)


if __name__ == "__main__":
    unittest.main()
