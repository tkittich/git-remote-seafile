"""What a snapshot captures and what a restore gives back (reviews r54 and r55)."""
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

    def source_git(self, *args: str) -> None:
        subprocess.run(["git", "-C", str(self.src), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                       check=True, capture_output=True)


class ExcludeAnchorTests(_Fixture):
    def test_only_a_directory_the_tool_found_is_anchored(self):
        found = snap.literal_exclude("build")
        self.assertTrue(snap.exclude_matches("build/out.o", found))
        self.assertFalse(snap.exclude_matches("tools/build/make.py", found))
        # A typed one keeps its meaning: narrowing it would start uploading what it left out (r57).
        for typed in ("/.env", "./.env", ".env"):
            self.assertTrue(snap.exclude_matches("app/.env", typed), typed)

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

    def test_default_excludes_keeps_a_committed_folder_of_the_same_name_deeper(self):
        self.write(".gitignore", b"/build/\n")
        self.write("pyproject.toml", b"[project]\n")
        self.write("build/out.o")
        self.write("tools/build/make.py")
        self.source_git("init", "-q")
        self.source_git("add", ".")
        self.source_git("commit", "-qm", "x")
        rc, out, err = self.snapshot("--default-excludes")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("tools/build/make.py", self.vault_files())
        self.assertNotIn("build/out.o", self.vault_files())


class MachineGitConfigTests(_Fixture):
    def global_config(self, text: str) -> None:
        path = self.case / "global.gitconfig"
        path.write_text("[user]\n\tname = t\n\temail = t@example.invalid\n" + text, encoding="utf-8", newline="\n")
        self.env = {**self.env, "GIT_CONFIG_GLOBAL": str(path)}      # this test's own, not the class's

    def captured(self, rel: str) -> str:
        return payload._git(self.vault, "show", f"snapshot:{rel}")

    def test_a_global_hook_and_ignore_stat_do_not_reach_the_vault(self):
        hooks = self.case / "hooks"
        hooks.mkdir()
        (hooks / "pre-push").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8", newline="\n")
        os.chmod(hooks / "pre-push", 0o755)
        self.global_config(f"[core]\n\thooksPath = {hooks.as_posix()}\n\tignoreStat = true\n")
        self.write("a.txt", b"one\n")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.write("a.txt", b"two, longer\n")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.captured("a.txt").strip(), "two, longer")

    def test_assume_unchanged_marks_in_the_vault_are_cleared(self):
        self.write("a.txt", b"one\n")
        self.assertEqual(self.snapshot()[0], 0)
        subprocess.run(["git", f"--git-dir={self.vault / '.git'}", f"--work-tree={self.src}",
                        "update-index", "--assume-unchanged", "a.txt"], check=True, capture_output=True, cwd=self.src)
        self.write("a.txt", b"two, longer\n")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.captured("a.txt").strip(), "two, longer")

    def test_the_run_leaves_the_environment_as_it_found_it(self):
        with unittest.mock.patch.dict(os.environ, {"GIT_GRAFT_FILE": "x"}):
            before = dict(os.environ)
            with snap.pinned_git_environment():
                self.assertNotIn("GIT_GRAFT_FILE", os.environ)
                hooks = subprocess.run(["git", "config", "core.hooksPath"], capture_output=True, text=True,
                                       cwd=self.case).stdout.strip()
                self.assertEqual(os.listdir(hooks), [], hooks)      # a folder of the run's own, empty
                self.assertEqual(os.environ["GIT_NO_REPLACE_OBJECTS"], "1")
            self.assertEqual(dict(os.environ), before)


class CaptureTests(_Fixture):
    def test_a_file_that_cannot_be_stat_ed_is_not_taken_for_deleted(self):
        self.write("docs/contract.txt")
        self.assertEqual(self.snapshot()[0], 0)
        (self.src / "docs" / "contract.txt").unlink()      # git now lists it as deleted
        real = os.lstat

        def denied(path, *args, **kwargs):
            if str(path).endswith("contract.txt"):
                raise PermissionError(13, "denied")
            return real(path, *args, **kwargs)

        with unittest.mock.patch.object(os, "lstat", denied):
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 1, out + err)
        self.assertIn("could not be read", err)
        self.assertIn("docs/contract.txt", self.vault_files())
        rc, out, err = self.snapshot()                     # really gone: an ordinary deletion
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("docs/contract.txt", self.vault_files())

    def test_a_payload_file_deleted_while_the_tree_is_read_is_left_out(self):
        self.write("keep.bin", os.urandom(3000))
        self.write("movie.part", os.urandom(4000))
        real = snap.find_payload_files

        def walk_then_delete(*args, **kwargs):
            found = real(*args, **kwargs)
            (self.src / "movie.part").unlink()
            return found

        with unittest.mock.patch.object(snap, "find_payload_files", walk_then_delete):
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("movie.part was deleted while the run read the tree", out)

    def test_an_unreadable_payload_file_is_not_taken_for_deleted(self):
        self.write("big.bin", os.urandom(3000))
        real = os.lstat

        def denied(path, *args, **kwargs):
            if str(path).endswith("big.bin"):
                raise PermissionError(13, "denied")
            return real(path, *args, **kwargs)

        with unittest.mock.patch.object(snap, "_sha256_file", side_effect=snap.SnapshotError("cannot read big.bin")), \
                unittest.mock.patch.object(os, "lstat", denied):
            self.assertEqual(snap.lstat_says(self.src / "big.bin"), "unreadable")
            with self.assertRaises(snap.SnapshotError):
                snap.build_manifest({"big.bin": (3000, 1, "100644", 1)}, self.src, {}, 1, quiet=True)

    def test_a_link_to_a_folder_outside_the_source_is_said(self):
        outside = self.case / "photos"
        outside.mkdir()
        self.write("inside/a.txt")
        try:
            os.symlink(outside, self.src / "Photos", target_is_directory=True)
            os.symlink(self.src / "inside", self.src / "again", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks need a privilege here")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("point at a folder outside the source", out)
        self.assertIn("Photos", out)
        self.assertNotIn("  again", out)


class CasePairTests(_Fixture):
    """Two names differing only in case, in one folder of an otherwise folding source (EDGE_CASES P19)."""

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
        with unittest.mock.patch.object(snap, "walk_long", return_value=iter(listing)):
            self.assertEqual(snap.folder_with_case_pair(self.src), ("data", "x.txt", "X.txt"))
        with unittest.mock.patch.object(snap, "walk_long", return_value=iter(listing)):
            self.assertIsNone(snap.folder_with_case_pair(self.src, ["data"]), "an excluded folder is not asked")
        with unittest.mock.patch.object(snap, "walk_long", return_value=iter(listing)):
            self.assertIsNone(snap.folder_with_case_pair(self.src, ["X.txt"]), "an excluded pair is no pair")
        self.assertIn("A real run records both", snap._case_pair_note(("data", "x", "X"), preview=True))


class RestoreTests(_Fixture):
    def push(self, *spec: str) -> None:
        proc = subprocess.run(["git", "-C", str(self.vault), "push", "-q", self.remote, *spec],
                              env={**os.environ, **self.env}, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_a_deleted_default_branch_does_not_stop_a_restore(self):
        self.write("notes.txt", b"hello\n")
        self.assertEqual(self.snapshot()[0], 0)
        payload._git(self.vault, "tag", "pin")
        self.push("refs/tags/pin", "snapshot:refs/heads/laptop", "snapshot:refs/heads/desktop")
        self.push(":refs/heads/snapshot")
        for name, args in (("tag", ("--ref", "pin")), ("branch", ("--branch", "laptop"))):
            rc, out, err, into = self.restore(name, *args)
            self.assertEqual(rc, 0, out + err)
            self.assertEqual((into / "notes.txt").read_bytes(), b"hello\n")
        self.push(":refs/heads/laptop", ":refs/heads/desktop")
        rc, out, err, into = self.restore("only-the-tag", "--ref", "pin")
        self.assertEqual(rc, 0, out + err)

    def _failed_restore(self):
        """A restore whose large file fails to download: returns the destination."""
        self.write("notes.txt", b"hello\n")
        self.write("big.bin", os.urandom(5000))
        self.assertEqual(self.snapshot()[0], 0)
        with unittest.mock.patch.object(snap, "_download_verified", return_value="the link dropped"):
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
        real = snap._in_restored
        with unittest.mock.patch.object(
            snap, "_in_restored", lambda into, *args: None if "diff" in args else real(into, *args)
        ):
            rc, out, err, _ = self.restore("partial")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("could not compare the other files with the snapshot", out)
        self.assertNotIn("is complete", out)

    def test_a_large_file_this_disk_cannot_name_is_not_called_restored(self):
        """P45: the run ended "is complete" (continued) or "verified byte-exact" with the file missing."""
        self._failed_restore()
        refuse = unittest.mock.patch.object(
            snap, "destination_name_problem", lambda into: lambda rel: "is refused here" if rel == "big.bin" else None)
        with refuse:
            rc, out, err, into = self.restore("partial")
        self.assertIn("were not restored", out.replace("were not\nrestored", "were not restored"))
        self.assertNotIn("is complete", out)
        self.assertFalse((into / "big.bin").exists())
        with refuse:
            rc, out, err, into = self.restore("fresh")
        self.assertIn("1 large file(s) not restored", out)
        with refuse:
            rc, out, err = self.run_tool("--restore-drill", "all", "--remote", self.remote)
        self.assertIn("every downloaded payload file matches", out)
        self.assertNotIn("every sampled payload file", out)
        self.assertNotIn("verified byte-exact against", out)

    def test_a_continued_restore_remembers_what_the_first_run_left_out(self):
        self.write("notes.txt", b"hello\n")
        self.write("big.bin", os.urandom(5000))
        self.assertEqual(self.snapshot()[0], 0)
        with unittest.mock.patch.object(snap, "_download_verified", return_value="the link dropped"), \
                unittest.mock.patch.object(snap, "report_names_not_restored_as_named",
                                           side_effect=lambda into, rev, skip, bad, said: said.append("x") or bad):
            self.assertNotEqual(self.restore("left-out")[0], 0)
        rc, out, err, _ = self.restore("left-out")
        self.assertEqual(rc, 3, "as the first run would: what is left out is in the exit status")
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
        manifest = into / snap.PAYLOAD_MANIFEST
        manifest.write_bytes(manifest.read_bytes() + b" ")
        rc, out, err, _ = self.restore("partial")
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("has been changed", err)
        self.assertFalse((into / "big.bin").exists())

    def test_the_reserved_names_git_refuses_are_recognised(self):
        for name in ("aux .txt", "CONIN$", "conout$.log", "nul  ", "com1.tar.gz"):
            self.assertIsNotNone(snap.windows_name_problem(name), name)
        for name in ("auxiliary", "conin", "nullable.txt"):
            self.assertIsNone(snap.windows_name_problem(name), name)

    def test_a_short_outage_is_waited_out_and_a_full_disk_stops_at_once(self):
        calls = []

        class Client:
            def download_file_to(self, rid, source, part, max_bytes=0):
                calls.append(1)
                if len(calls) < 3:
                    raise ConnectionError("dropped")
                part.write_bytes(b"abc")
                return True

        item = {"size": 3, "sha256": payload._sha(b"abc")}
        slept = []
        with unittest.mock.patch.object(snap, "_DOWNLOAD_WAITS", (0.0, 2.0, 10.0, 30.0)), \
                unittest.mock.patch.object(snap.time, "sleep", slept.append):
            why = snap._download_verified(Client(), "r", "/o", self.case / "out", item, self.case)
        self.assertIsNone(why)
        self.assertEqual(slept, [2.0, 10.0])

        class Full:
            def download_file_to(self, *args, **kwargs):
                raise OSError(28, "No space left on device")

        with self.assertRaises(snap.SnapshotError) as ctx:
            snap._download_verified(Full(), "r", "/o", self.case / "out2", item, self.case)
        self.assertIn("disk is full", str(ctx.exception))


class PreviewFirstTests(_Fixture):
    """W369: a preview staged before the vault was made byte-exact, and the next run stored what the preview had converted."""

    def stored(self, rel: str) -> bytes:
        return subprocess.run(["git", "-C", str(self.vault), "cat-file", "blob", f"snapshot:{rel}"], check=True, capture_output=True).stdout

    def tree(self) -> None:
        self.write(".gitattributes", b"* text=auto\n")
        self.write("dos.txt", b"one\r\ntwo\r\n")

    def test_a_preview_before_the_first_snapshot_changes_no_byte(self):
        self.tree()
        rc, out, err = self.snapshot("--dry-run")
        self.assertEqual(rc, 0, out + err)
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("again, once", out)          # the preview staged nothing converted, so there is nothing to read again
        self.assertEqual(self.stored("dos.txt"), b"one\r\ntwo\r\n")

    def test_a_vault_an_older_preview_had_converted_is_read_again_once(self):
        self.tree()
        with unittest.mock.patch.object(snap, "ensure_byte_exact", lambda *a, **k: None):          # what a preview did up to 0.10.24
            rc, out, err = self.snapshot("--dry-run")
        self.assertEqual(rc, 0, out + err)
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("reading 1 file(s) again, once", out)
        self.assertEqual(self.stored("dos.txt"), b"one\r\ntwo\r\n")
        self.write("more.txt")
        rc, out, err = self.snapshot()
        self.assertNotIn("again, once", out)

    def test_a_file_that_could_not_be_looked_at_is_checked_by_the_next_run(self):
        """The check was called done, so once its folder could be entered again the file stayed converted for good."""
        self.tree()
        with unittest.mock.patch.object(snap, "ensure_byte_exact", lambda *a, **k: None):
            self.assertEqual(self.snapshot("--dry-run")[0], 0)
        real = os.lstat

        def closed(path, *args, **kwargs):
            if os.fspath(path).endswith("dos.txt"):
                raise PermissionError(13, "Permission denied", os.fspath(path))
            return real(path, *args, **kwargs)

        with unittest.mock.patch.object(os, "lstat", closed):
            self.snapshot()          # refused or not, it must not call the check done
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.stored("dos.txt"), b"one\r\ntwo\r\n")

    def test_an_older_vault_with_nothing_converted_is_not_read_again(self):
        """The whole index was dropped at first: a large vault was then read for longer than the stall limit, and one locked file stopped every run."""
        self.tree()
        self.write("sub/plain.txt", b"one\ntwo\n")
        self.assertEqual(self.snapshot()[0], 0)
        payload._git(self.vault, "config", "--unset", "snapshot.indexchecked")
        found = []
        real = snap._stored_with_another_size
        with unittest.mock.patch.object(snap, "_stored_with_another_size", lambda *a: found.append(real(*a)) or found[-1]):
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(found, [([], True)], "asked once, and nothing found")
        self.assertNotIn("again, once", out)
        self.assertEqual(payload._git(self.vault, "config", "snapshot.indexchecked").strip(), "true")


if __name__ == "__main__":
    unittest.main()
