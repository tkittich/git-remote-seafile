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


class PortedExcludeAnchorTests(_Fixture):
    def test_a_slash_pattern_that_reaches_deeper_is_said(self):
        self.write("private/a.txt")
        self.write("notes/Private/b.txt")
        self.write("keep.txt")
        rc, out, err = self.snapshot("--exclude", "/private")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("also left out notes/Private", out)
        self.assertIn("does not limit it to the top folder", out)
        self.assertEqual([f for f in self.vault_files() if f.endswith(("a.txt", "b.txt", "keep.txt"))], ["keep.txt"])

    def test_a_pattern_that_stays_at_the_top_says_nothing_more(self):
        self.assertEqual(snap.deeper_exclude_note(["private/a.txt"], ["/private"]), "")
        self.assertEqual(snap.deeper_exclude_note(["notes/private/b"], ["private"]), "", "no slash, no surprise")


class PortedCasePairTests(_Fixture):
    def sensitive_folder(self, rel: str):
        folder = self.src / rel
        folder.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            subprocess.run(["fsutil", "file", "setCaseSensitiveInfo", str(folder), "enable"],
                           capture_output=True)
        (folder / "x.txt").write_bytes(b"lower\n")
        (folder / "X.txt").write_bytes(b"UPPER\n")
        if len(os.listdir(folder)) != 2:
            self.skipTest("this volume cannot hold two names differing only in case")
        return folder

    def test_both_files_of_a_pair_are_recorded_and_it_is_said(self):
        self.write("Readme.txt")                      # the probe answers from here first
        folder = self.sensitive_folder("data")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("data/x.txt", self.vault_files())
        self.assertIn("data/X.txt", self.vault_files())
        if os.name == "nt":
            self.assertIn("names that differ only in case", out + err)
        # One of the two deleted later leaves the other, and only the other.
        (folder / "x.txt").unlink()
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual([f for f in self.vault_files() if f.startswith("data/")], ["data/X.txt"])

    def test_a_rename_by_case_elsewhere_leaves_one_spelling(self):
        self.write("Readme.txt")
        self.sensitive_folder("data")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        os.rename(self.src / "Readme.txt", self.src / "README.txt")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual([f for f in self.vault_files() if f.lower() == "readme.txt"], ["README.txt"])

    def test_an_embedded_repository_renamed_by_case_is_recorded_once(self):
        self.write("Readme.txt")
        self.sensitive_folder("data")
        self.write("Lib/x.py", b"print()\n")
        subprocess.run(["git", "-C", str(self.src / "Lib"), "init", "-q"], check=True, capture_output=True)
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        os.rename(self.src / "Lib", self.src / "lib")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual([f for f in self.vault_files() if f.lower() == "lib/x.py"], ["lib/x.py"])

    def test_a_pair_is_found_and_reported_whatever_the_disk(self):
        """The same without a volume that can hold a pair: the listing is made up."""
        listing = [(str(self.src), ["data"], ["Readme.txt"]),
                   (str(self.src / "data"), [], ["x.txt", "X.txt"])]
        (self.src / "data").mkdir(parents=True, exist_ok=True)
        with unittest.mock.patch.object(snap.payload_restore, "walk_long", return_value=iter(listing)):
            self.assertEqual(snap.folder_with_case_pair(self.src), ("data", "x.txt", "X.txt"))
        with unittest.mock.patch.object(snap.payload_restore, "walk_long", return_value=iter(listing)):
            self.assertIsNone(snap.folder_with_case_pair(self.src, ["data"]), "an excluded folder is not asked")
        with unittest.mock.patch.object(snap.payload_restore, "walk_long", return_value=iter(listing)):
            self.assertIsNone(snap.folder_with_case_pair(self.src, ["X.txt"]), "an excluded pair is no pair")
        self.assertIn("A real run records both", snap._case_pair_note(("data", "x", "X"), preview=True))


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

    def test_a_large_file_this_disk_cannot_name_is_not_called_restored(self):
        """P45: the run ended "is complete" (continued) or "verified byte-exact" with the file missing."""
        self._failed_restore()
        refuse = unittest.mock.patch.object(
            snap.restore_names, "destination_name_problem", lambda into: lambda rel: "is refused here" if rel == "big.bin" else None)
        with refuse:
            rc, out, err, into = self.restore("partial")
        self.assertIn("were not restored", out.replace("were not\nrestored", "were not restored"))
        self.assertNotIn("is complete", out)
        self.assertFalse((into / "big.bin").exists())
        with refuse:
            rc, out, err, into = self.restore("fresh")
        self.assertIn("1 large file(s) not restored", out)
        with refuse:
            rc, out, err = self.run_tool("drill", "all", "--remote", self.remote)
        self.assertIn("every downloaded payload file matches", out)
        self.assertNotIn("every sampled payload file", out)
        self.assertNotIn("verified byte-exact against", out)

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
        rc, out, err = self.run_tool("restore", "--remote", self.remote + "-other", "--into", into)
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
