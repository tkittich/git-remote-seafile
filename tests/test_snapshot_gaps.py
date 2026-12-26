"""A ref at the snapshot's commit does not mean the repository holds it (two-writer sweep 2026-12-26, a library put back while a push ran)."""

from __future__ import annotations

import pathlib
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_snapshot_payload import REPO_ID, _PayloadFixture  # noqa: E402

from git_remote_seafile.snapshot import common, gitrun, payload_upload  # noqa: E402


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

    def test_a_check_that_could_not_be_made_does_not_roll_the_branch_back(self):
        self.assertEqual(self.snapshot()[0], 0)
        (self.src / "small.txt").write_bytes(b"changed\n")
        real = gitrun.git

        def git(git_dir, work_tree, args, **kwargs):
            done = real(git_dir, work_tree, args, **kwargs)
            return done if args[0] != "push" else subprocess.CompletedProcess(done.args, 1, done.stdout, done.stderr)

        def unreachable(self):
            raise common.SnapshotError("checking that the remote repository is whole: no answer")

        with patch.object(gitrun, "git", git), patch.object(payload_upload.Repository, "missing", unreachable):
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 1, out + err)
        self.assertIn("could not be checked", err)
        self.assertNotIn("did not take", out + err)
        self.assertNotIn("push complete", out)


if __name__ == "__main__":
    unittest.main()
