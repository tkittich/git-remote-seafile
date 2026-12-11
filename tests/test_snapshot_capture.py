"""What a snapshot captures and what a restore gives back (ported from the 0.10 line)."""
from __future__ import annotations

import os
import subprocess
import unittest
import unittest.mock

import test_snapshot_payload as payload

snap = payload.snap


class _Fixture(payload._PayloadFixture):
    def vault_files(self, branch: str = "snapshot") -> "list[str]":
        return payload._git(self.vault, "ls-tree", "-r", "--name-only", branch).splitlines()

    def write(self, rel: str, data: bytes = b"x\n") -> None:
        path = self.src / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


class ResumedRestoreTests(_Fixture):
    def _failed_restore(self):
        """A restore whose large file fails to download: returns the destination."""
        self.write("notes.txt", b"hello\n")
        self.write("big.bin", os.urandom(5000))
        self.assertEqual(self.snapshot()[0], 0)
        with unittest.mock.patch.object(snap.payload_restore, "_download_verified", return_value="the link dropped"):
            rc, out, err, into = self.restore("partial")
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("run the same command again to continue", err)
        self.assertEqual((into / "notes.txt").read_bytes(), b"hello\n")
        self.assertFalse((into / "big.bin").exists())
        return into

    def test_a_restore_that_failed_downloading_continues_when_run_again(self):
        into = self._failed_restore()
        (into / "notes.txt").write_bytes(b"edited since\n")
        (into / ".git" / "grs-restore-999999").mkdir()          # what a killed run leaves
        rc, out, err, _ = self.restore("partial")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("continuing the unfinished restore", out)
        self.assertIn("which may not be the newest", out)
        self.assertIn("left partial downloads", out)
        self.assertIn("grs-restore-999999", out)
        self.assertEqual((into / "big.bin").read_bytes(), (self.src / "big.bin").read_bytes())
        self.assertEqual((into / "notes.txt").read_bytes(), b"edited since\n", "nothing is overwritten")
        rc, out, err, _ = self.restore("partial")
        self.assertNotEqual(rc, 0, "a finished restore is a non-empty folder like any other")
        self.assertIn("destination is not empty", err)

    def test_a_continued_restore_says_what_differs_and_does_not_call_itself_complete(self):
        into = self._failed_restore()
        (into / "notes.txt").unlink()
        rc, out, err, _ = self.restore("partial", "--verify")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("git fsck: object store intact", out, "--verify is not dropped")
        self.assertIn("differ from the snapshot", out)
        self.assertIn("notes.txt", out)
        self.assertNotIn("is complete", out)
        self.assertFalse((into / "notes.txt").exists())

    def test_a_continued_restore_that_cannot_compare_does_not_call_itself_complete(self):
        self._failed_restore()
        real = snap.payload_restore.in_restored
        with unittest.mock.patch.object(
            snap.payload_restore, "in_restored", lambda into, *args: None if "diff" in args else real(into, *args)
        ):
            rc, out, err, _ = self.restore("partial")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("could not compare the other files with the snapshot", out)
        self.assertNotIn("is complete", out)

    def test_a_continued_restore_remembers_what_the_first_run_left_out(self):
        self.write("notes.txt", b"hello\n")
        self.write("big.bin", os.urandom(5000))
        self.assertEqual(self.snapshot()[0], 0)
        with unittest.mock.patch.object(snap.payload_restore, "_download_verified", return_value="the link dropped"), \
                unittest.mock.patch.object(snap.restore_names, "report_names_not_restored_as_named",
                                           side_effect=lambda into, rev, skip, bad, said, **kw: said.append("x") or bad):
            self.assertNotEqual(self.restore("left-out")[0], 0)
        rc, out, err, _ = self.restore("left-out")
        self.assertEqual(rc, 0, "as the first run would: the exit status is not what says it")
        self.assertIn("could not restore everything", out)
        self.assertNotIn("is complete", out)

    def test_a_restore_with_another_commit_checked_out_is_not_continued(self):
        into = self._failed_restore()
        subprocess.run(["git", "-C", str(into), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                        "commit", "--allow-empty", "-qm", "mine"], check=True, capture_output=True)
        rc, out, err, _ = self.restore("partial")
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("another commit has been checked out", err)
        self.assertNotIn("run the same command again", err)

    def test_a_continued_restore_does_not_overwrite_a_file_in_the_way(self):
        into = self._failed_restore()
        (into / "big.bin").write_bytes(b"mine")
        rc, out, err, _ = self.restore("partial")
        self.assertNotEqual(rc, 0, out + err)
        self.assertEqual((into / "big.bin").read_bytes(), b"mine")

    def test_an_unfinished_restore_is_not_continued_from_something_else(self):
        into = self._failed_restore()
        rc, out, err = self.run_tool("--restore", "--remote", self.remote + "-other", "--into", into)
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("it was made from", err)
        manifest = into / snap.payload_upload.PAYLOAD_MANIFEST
        manifest.write_bytes(manifest.read_bytes() + b" ")
        rc, out, err, _ = self.restore("partial")
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("has been changed", err)
        self.assertFalse((into / "big.bin").exists())


if __name__ == "__main__":
    unittest.main()
