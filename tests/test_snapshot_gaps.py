"""A ref at the snapshot's commit does not mean the repository holds it (two-writer sweep 2026-12-26, a library put back while a push ran)."""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_snapshot_payload import REPO_ID, _PayloadFixture  # noqa: E402

from git_remote_seafile.snapshot import branches, common, gitrun, lock, payload_manifest, payload_upload, stage  # noqa: E402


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


class CannotTellIsNotNothingThere(_PayloadFixture):
    """The silent-failure scan of 2026-12-14, the snapshot rows still open on 2026-12-26."""

    def vault_git(self) -> pathlib.Path:
        return self.vault / ".git" if (self.vault / ".git").is_dir() else self.vault

    def test_a_broken_branch_ref_is_not_a_vault_with_no_commits(self):
        self.assertEqual(self.snapshot()[0], 0)
        (self.vault_git() / "refs" / "heads" / "snapshot").write_bytes(b"")
        gitrun._TIP_READS.clear()
        with self.assertRaisesRegex(common.SnapshotError, "snapshot"):
            branches.current_tip(self.vault_git(), self.src, "snapshot")

    def test_a_manifest_that_cannot_be_read_is_not_a_snapshot_with_no_large_files(self):
        self.assertEqual(self.snapshot()[0], 0)
        real = gitrun.git

        def git(git_dir, work_tree, args, **kwargs):
            if args[0] in ("show", "cat-file") and args[-1].endswith(payload_upload.PAYLOAD_MANIFEST):
                return subprocess.CompletedProcess(args, 128, "", "fatal: loose object is corrupt")
            return real(git_dir, work_tree, args, **kwargs)

        tip = branches.current_tip(self.vault_git(), self.src, "snapshot")
        gitrun._MANIFEST_TEXT.clear()
        with patch.object(gitrun, "git", git):
            for read in (payload_upload.manifest_of, payload_manifest.load_manifest):
                with self.subTest(read=read.__name__), self.assertRaises(common.SnapshotError):
                    read(self.vault_git(), self.src, tip)

    def test_a_large_file_restored_without_its_time_is_said(self):
        self.assertEqual(self.snapshot()[0], 0)
        real = os.utime

        def utime(path, *a, **k):
            if str(path).endswith(".bin"):
                raise PermissionError(13, "denied")
            return real(path, *a, **k)

        with patch.object(os, "utime", utime):
            rc, out, err, _into = self.restore("timeless")
        self.assertIn("the time or the executable bit", err, out)

    def test_a_folder_git_cannot_open_is_found_whatever_its_name_holds(self):
        said = "warning: could not open directory 'node_modules'old/': Permission denied\nwarning: could not open directory ''quoted/': Permission denied\n"
        self.assertEqual(stage.unreadable_directories(said), ["node_modules'old", "'quoted"])
        self.assertEqual(stage.unreadable_directories("warning: could not open directory 'a\nb/': Permission denied\n"), ["a\nb"])

    def test_a_lock_file_that_cannot_be_read_is_held(self):
        held = lock.VaultLock(self.case)
        held.path.write_text("elsewhere 1", encoding="utf-8")
        os.utime(held.path, (0, 0))          # old enough to be reclaimed if it read as empty
        real = pathlib.Path.read_text

        def read_text(path, *a, **k):
            if path == held.path:
                raise PermissionError(13, "denied")
            return real(path, *a, **k)

        with patch.object(pathlib.Path, "read_text", read_text):
            self.assertIsNotNone(held.holder())
            self.assertFalse(held._reclaim_if_stale())
        self.assertTrue(held.path.exists())


if __name__ == "__main__":
    unittest.main()
