"""A ref at the snapshot's commit does not mean the repository holds it (two-writer sweep 2026-12-26, a library put back while a push ran)."""

from __future__ import annotations

import pathlib
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_snapshot_payload import REPO_ID, _PayloadFixture  # noqa: E402

from git_remote_seafile.snapshot import gitrun  # noqa: E402


class TheRemoteLacksWhatItsLogNames(_PayloadFixture):
    def take_the_packs_away(self):
        files = self.stub.files[REPO_ID]
        gone = [name for name in files if name.startswith("/pvault/objects/pack2/")]
        self.assertTrue(gone)
        for name in gone:
            del files[name]
        self.stub.listing_cache.clear()

    def refused(self, result):
        rc, out, err = result
        self.assertEqual(rc, 1, out + err)
        self.assertNotIn("push complete", out)
        self.assertNotIn("already has this snapshot", out)
        self.assertIn("git-remote-seafile repair seafile://testlib/pvault", err)
        self.assertNotIn("the push retry failed", err)          # not a failed retry, and the branch is not rolled back: the log does name the commit

    def test_a_run_with_nothing_new_says_so(self):
        self.assertEqual(self.snapshot()[0], 0)
        self.take_the_packs_away()
        self.refused(self.snapshot())

    def test_a_push_that_failed_after_the_ref_moved_is_not_called_complete(self):
        self.assertEqual(self.snapshot()[0], 0)
        (self.src / "small.txt").write_bytes(b"changed\n")
        real = gitrun.git

        def git(git_dir, work_tree, args, **kwargs):
            done = real(git_dir, work_tree, args, **kwargs)
            if args[0] != "push":
                return done
            self.take_the_packs_away()
            return subprocess.CompletedProcess(done.args, 1, done.stdout, done.stderr)

        with patch.object(gitrun, "git", git):
            self.refused(self.snapshot())


if __name__ == "__main__":
    unittest.main()
