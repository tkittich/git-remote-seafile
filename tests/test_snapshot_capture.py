"""What a snapshot captures and what a restore gives back (ported from the 0.10 line)."""
from __future__ import annotations

import errno
import os
import pathlib
import subprocess
import sys
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import test_snapshot_payload as payload  # noqa: E402
from tests.cooldown import faked_sleep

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


class PortedExcludeAnchorTests(_Fixture):
    def test_a_slash_pattern_means_the_top_folder_only_in_a_new_vault(self):
        """P17 (decided 2026-12-10): `/private` is the top folder, as git reads it; the vault remembers that it reads it so."""
        self.write("private/a.txt")
        self.write("notes/Private/b.txt")
        self.write("keep.txt")
        rc, out, err = self.snapshot("--exclude", "/private")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(sorted(f for f in self.vault_files() if f.endswith(("a.txt", "b.txt", "keep.txt"))), ["keep.txt", "notes/Private/b.txt"])
        self.assertNotIn("does not limit it to the top folder", out)
        self.assertEqual(payload._git(self.vault, "config", "--get", "snapshot.excludeanchor").strip(), "true")
        self.assertEqual(payload._git(self.vault, "config", "--get-all", "snapshot.exclude").strip(), "/private", "remembered as typed")
        self.write("more.txt")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("private/a.txt", self.vault_files(), "the remembered pattern reads the same way on the next run")
        self.assertIn("notes/Private/b.txt", self.vault_files())

    def test_a_vault_that_remembers_a_slash_pattern_keeps_its_old_meaning_until_the_person_says_otherwise(self):
        self.write("private/a.txt")
        self.write("notes/Private/b.txt")
        self.write("keep.txt")
        self.assertEqual(self.snapshot("--exclude", "/private")[0], 0)
        payload._git(self.vault, "config", "--unset-all", "snapshot.excludeanchor")           # a vault of 0.10: it never knew the flag
        self.write("again.txt")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("has always meant every folder of that name at any depth", out)
        self.assertIn("snapshot.excludeanchor true", out)
        self.assertNotIn("notes/Private/b.txt", self.vault_files(), "nothing that was kept off the server starts to be uploaded")
        payload._git(self.vault, "config", "snapshot.excludeanchor", "true")                  # the one confirmation
        self.write("third.txt")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("notes/Private/b.txt", self.vault_files())
        self.assertNotIn("private/a.txt", self.vault_files())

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
        said = snap._case_pair_note(("data", "caf\u00e9", "cafe\u0301"))
        self.assertNotIn("only in case", said)
        self.assertIn("A macOS folder cannot hold both", said)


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
        self.assertEqual(rc, 3, out + err)          # the edited file differs from the snapshot: said, and in the exit status (round 11b, B1)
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
        limits: "list[object]" = []
        spawn = snap.gitrun._spawn

        def watched(cmd, **how):
            if "fsck" in cmd:
                limits.append((bool(how["status"]), how["stall_limit"]))
            return spawn(cmd, **how)

        with unittest.mock.patch.object(snap.gitrun, "_spawn", watched):
            rc, out, err, _ = self.restore("partial", "--verify")
        self.assertEqual(limits, [(True, None)], "a large one was killed after ten minutes (W759)")
        self.assertEqual(rc, 3, out + err)          # "is not complete" and a success status were two answers to one question (round 11b, B1)
        self.assertIn("git fsck: object store intact", out, "--verify is not dropped")
        self.assertIn("differ from the snapshot", out)
        self.assertIn("notes.txt", out)
        self.assertNotIn("is complete", out)
        self.assertFalse((into / "notes.txt").exists())

    def test_links_written_as_text_end_a_continued_restore_as_they_end_a_fresh_one(self):
        """Round 12, P3-5: the fresh ending exited 0 ("verified ... for the files written"), the continued one exited 3 ("is not complete") for the same fact."""
        into = self._failed_restore()
        snap.payload_restore.in_restored(into, "config", snap.payload_restore._AS_TEXT_MARK, "1 symbolic link(s) written as text files")
        rc, out, err, _ = self.restore("partial")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("Warning: the first run wrote 1 symbolic link(s) written as text files", out)
        self.assertIn("is complete", out)

    def test_the_advice_for_a_link_written_as_text_follows_what_this_account_can_do(self):
        from git_remote_seafile.snapshot import restore_names
        said = restore_names.links_as_text_advice(windows=True, links_work_here=True)
        self.assertIn("core.symlinks", said)
        self.assertNotIn("Developer Mode", said)
        self.assertIn("Developer Mode", restore_names.links_as_text_advice(windows=True, links_work_here=False))

    def test_a_restore_that_could_not_say_its_last_words_can_be_run_again(self):
        """W631: everything was there, and the mark was gone before the last lines: "delete it", or a folder that is not empty."""
        def full(words):
            def said(*args, **kwargs):
                if args and words in str(args[0]):
                    raise OSError(errno.ENOSPC, "No space left on device")
                print(*args, **kwargs)
            return said

        self.write("notes.txt", b"hello\n")
        self.write("big.bin", os.urandom(5000))
        self.assertEqual(self.snapshot()[0], 0)
        with unittest.mock.patch.object(snap.restore_run, "print", full(" files from "), create=True):
            rc, out, err, into = self.restore("told")
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("run the same command again", err)
        self.assertNotIn("delete it", err)
        with unittest.mock.patch.object(snap.payload_restore, "print", full("is complete"), create=True):
            rc, out, err, _ = self.restore("told")
        self.assertNotEqual(rc, 0, out + err)
        rc, out, err, _ = self.restore("told")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("is complete", out)

    def test_a_whole_restore_without_large_files_is_not_called_partial_for_its_last_words(self):
        self.write("notes.txt", b"hello\n")
        self.assertEqual(self.snapshot()[0], 0)

        def full(*args, **kwargs):
            if args and " files from " in str(args[0]):
                raise OSError(errno.ENOSPC, "No space left on device")
            print(*args, **kwargs)

        with unittest.mock.patch.object(snap.restore_run, "print", full, create=True), \
                unittest.mock.patch.object(snap.payload_restore, "mark_restore_pending"):          # as for a snapshot with no large-file list
            rc, out, err, into = self.restore("told")
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("The files are all in", err)
        self.assertNotIn("delete it", err)
        self.assertEqual((into / "notes.txt").read_bytes(), b"hello\n")

    def test_a_continued_restore_that_got_everything_says_nothing_else(self):
        into = self._failed_restore()
        rc, out, err, _ = self.restore("partial", "--branch", "snapshot")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("is complete", out)
        for alarm in ("Warning", "Note:", "partial downloads", "fsck", "recorded as lost", "None"):
            self.assertNotIn(alarm, out + err)
        self.assertEqual((into / "big.bin").read_bytes(), (self.src / "big.bin").read_bytes())

    def test_a_restore_is_not_continued_with_another_snapshot(self):
        into = self._failed_restore()
        rc, out, err, _ = self.restore("partial", "--ref", "HEAD~1")
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("'HEAD~1' is not that commit there", err)
        self.assertFalse((into / "big.bin").exists())

    def test_a_continued_restore_whose_repository_fails_its_check_stops(self):
        self._failed_restore()
        real = snap.gitrun.git

        def git(repo, tree, args, **kw):
            return subprocess.CompletedProcess(args, 1, "missing blob", "") if args[0] == "fsck" else real(repo, tree, args, **kw)

        with unittest.mock.patch.object(snap.gitrun, "git", git):
            rc, out, err, _ = self.restore("partial", "--verify")
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("git fsck failed", err)

    def test_what_is_in_the_way_is_named(self):
        here = self.src.parent / "in-the-way"
        (here / "folder").mkdir(parents=True)
        (here / "mine.bin").write_bytes(b"x")
        way = snap.payload_restore._what_is_in_the_way
        self.assertEqual(way(here / "folder", {}, "folder"), "a folder")
        self.assertIn("a file with other content", way(here / "mine.bin", {}, "mine.bin"))
        self.assertEqual(way(here / "mine.bin", {str(here): {"MINE.bin", "other"}}, "mine.bin"), "this filesystem treats the name as the same as MINE.bin")

    def test_a_continued_restore_that_cannot_compare_does_not_call_itself_complete(self):
        self._failed_restore()
        real = snap.gitrun.git
        with unittest.mock.patch.object(
            snap.gitrun, "git", lambda repo, tree, args, **k: subprocess.CompletedProcess(args, 128, "", "fatal: injected") if "diff" in args else real(repo, tree, args, **k)
        ):
            rc, out, err, _ = self.restore("partial")
        self.assertEqual(rc, 3, out + err)          # "cannot tell" is not "all there" (round 11b, B1)
        self.assertIn("could not compare the other files with the snapshot", out)
        self.assertNotIn("is complete", out)

    def test_a_large_file_this_disk_cannot_name_is_not_called_restored(self):
        """P45: the run ended "is complete" (continued) or "verified byte-exact" with the file missing."""
        self._failed_restore()
        refuse = unittest.mock.patch.object(
            snap.restore_names, "destination_name_problem", lambda into: lambda rel: "is refused here" if rel == "big.bin" else None)
        with refuse:
            rc, out, err, into = self.restore("partial")
        self.assertEqual(rc, 3, out + err)
        self.assertIn("were not restored", out.replace("were not\nrestored", "were not restored"))
        self.assertNotIn("is complete", out)
        self.assertFalse((into / "big.bin").exists())
        with refuse:
            rc, out, err, into = self.restore("fresh")
        self.assertEqual(rc, 3, out + err)
        self.assertIn("1 large file(s) not restored", out)
        with refuse:
            rc, out, err = self.run_tool("drill", "all", "--remote", self.remote)
        self.assertEqual(rc, 3, out + err)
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
        rc, out, err = self.run_tool("restore", "--remote", self.remote + "-other", "--into", into)
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("it was made from", err)
        manifest = into / snap.payload_upload.PAYLOAD_MANIFEST
        manifest.write_bytes(manifest.read_bytes() + b" ")
        rc, out, err, _ = self.restore("partial")
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("has been changed", err)
        self.assertFalse((into / "big.bin").exists())


class CarriageReturnTests(_Fixture):
    """W339: a carriage return is a legal byte of a file name, and git's output must reach the tool as git wrote it."""

    def test_git_output_keeps_a_carriage_return(self):
        self.write("a.txt")
        self.source_git("init", "-q")
        said = subprocess.run(["git", "-C", str(self.src), "hash-object", "-w", "--stdin"], input=b"one\rtwo\r\nthree\n", check=True, capture_output=True)
        read = snap.git(self.src / ".git", None, ["cat-file", "blob", said.stdout.decode().strip()], cwd=self.src).stdout
        self.assertEqual(read, "one\rtwo\r\nthree\n")

    @unittest.skipIf(os.name == "nt", "NTFS takes no carriage return in a name")
    def test_a_file_whose_name_has_a_carriage_return_is_stored_and_followed(self):
        self.write("notes\r", b"version 1")
        self.write("gone\r", b"delete me")
        self.write("keep.txt")
        rc, out, err = self.snapshot("--exclude", "node_modules")
        self.assertEqual(rc, 0, out + err)
        self.write("notes\r", b"version 2, edited")
        (self.src / "gone\r").unlink()
        rc, out, err = self.snapshot("--exclude", "node_modules")
        self.assertEqual(rc, 0, out + err)
        held = subprocess.run(["git", "-C", str(self.vault), "ls-tree", "-r", "-z", "--name-only", "snapshot"], check=True, capture_output=True).stdout.split(b"\0")
        self.assertIn(b"notes\r", held)
        self.assertNotIn(b"gone\r", held)
        self.assertEqual(subprocess.run(["git", "-C", str(self.vault), "cat-file", "blob", "snapshot:notes\r"], check=True, capture_output=True).stdout, b"version 2, edited")


@unittest.skipUnless(os.name == "nt", "a name that is not valid text is a Windows name")
class NotTextNameTests(_Fixture):
    def test_a_name_that_is_not_valid_text_is_said_and_nothing_crashes(self):
        """W340: the small one vanished without a word, the large one ended the run in a traceback."""
        self.write("keep.txt")
        self.write("a\ud800.txt")
        self.write("b\ud800.bin", b"x" * 5000)
        self.write("d\ud800/inside.txt")
        rc, out, err = self.snapshot("--payload-min-size", "1000")
        self.assertEqual(rc, 0, out + err)
        for name in ("a\\ud800.txt", "b\\ud800.bin", "d\\ud800/"):
            self.assertIn(name, out + err)
        self.assertIn("not valid text", out + err)
        self.assertIn("keep.txt", self.vault_files())


class StuckSnapshotTests(_Fixture):
    """Trees and settings that stopped every snapshot, or made one that could not be restored (W341-W344)."""

    def test_a_large_file_under_a_dot_git_look_alike_does_not_refuse_the_whole_restore(self):
        self.write("keep.bin", b"k" * 5000)
        self.write("work/.GIT/big.bin", b"x" * 5000)
        self.write("work/.GIT/small.txt")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("work/.GIT/big.bin", out + err)
        self.assertIn("work/.GIT/small.txt", out + err)
        rc, out, err, into = self.restore("out")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((into / "keep.bin").read_bytes(), b"k" * 5000)

    def test_a_broken_gitmodules_in_the_tree_does_not_stop_the_next_snapshot(self):
        self.write(".gitmodules", b'[submodule "x\n')
        self.write("a.txt")
        self.assertEqual(self.snapshot()[0], 0)
        self.write("b.txt")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("b.txt", self.vault_files())

    def test_a_machine_that_skips_the_index_hash_does_not_store_an_empty_tree(self):
        path = self.case / "global.gitconfig"
        path.write_text("[user]\n\tname = t\n\temail = t@example.invalid\n[core]\n\tsplitIndex = true\n[index]\n\tskipHash = true\n",
                        encoding="utf-8", newline="\n")
        self.env = {**self.env, "GIT_CONFIG_GLOBAL": str(path)}
        self.write("a.txt")
        for extra in ((), ("--exclude", "zzz")):
            self.write("b.txt", str(extra).encode())
            rc, out, err = self.snapshot(*extra)
            self.assertEqual(rc, 0, out + err)
            self.assertLessEqual({"a.txt", "b.txt"}, set(self.vault_files()))

    @unittest.skipUnless(os.name == "nt", "nul is a device name only on Windows")
    def test_a_file_named_nul_is_left_out_and_said(self):
        self.write("keep.txt")
        self.write("sub/keep.txt")
        for rel in ("nul", "sub/nul"):
            with open("\\\\?\\" + str(self.src / "x")[:-1] + rel.replace("/", "\\"), "wb") as f:
                f.write(b"n" * 5000)
        self.addCleanup(lambda: [os.unlink("\\\\?\\" + str(self.src / "x")[:-1] + r) for r in ("nul", "sub\\nul")])
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("nul", out + err)
        self.assertNotIn("Traceback", out + err)
        self.assertIn("sub/keep.txt", self.vault_files())


class OldFormatRemoteTests(_Fixture):
    def test_a_remote_still_in_the_old_format_is_refused_before_anything_is_uploaded(self):
        """W357: every run sent every large file again and the push then refused."""
        rid = payload.REPO_ID
        base = "/" + self.remote.split("testlib/", 1)[1]
        self.stub.files.setdefault(rid, {})[f"{base}/refs/heads/other"] = b"0" * 39 + b"1\n"
        self.write("big.bin", b"x" * 5000)
        rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("upgrade", out + err)
        self.assertFalse([k for k in self.stub.files[rid] if "/payload2/" in k], "nothing was uploaded")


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
        from git_remote_seafile.snapshot import vault_store
        with unittest.mock.patch.object(vault_store, "ensure_byte_exact", lambda *a, **k: None):          # what 0.10's preview did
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
        from git_remote_seafile.snapshot import vault_store
        self.tree()
        for path in self.src.iterdir():          # git reads a file again that is as new as its index: half the time that alone found the converted one
            if path.is_file():
                os.utime(path, (1_700_000_000, 1_700_000_000))
        with unittest.mock.patch.object(vault_store, "ensure_byte_exact", lambda *a, **k: None):
            self.assertEqual(self.snapshot("--dry-run")[0], 0)
        real = os.lstat

        def closed(path, *args, **kwargs):
            if os.fspath(path).endswith("dos.txt") and sys._getframe(1).f_code.co_filename.endswith("vault_store.py"):          # only for this check: the search for large files stops the run
                looked.append(path)
                raise PermissionError(13, "Permission denied", os.fspath(path))
            return real(path, *args, **kwargs)

        looked: "list[object]" = []
        with unittest.mock.patch.object(os, "lstat", closed):
            self.snapshot()          # refused or not, it must not call the check done
        self.assertTrue(looked)
        noted = subprocess.run(["git", "-C", str(self.vault), "config", "--get", vault_store.INDEX_CHECKED_KEY], capture_output=True, text=True, env=self.env)
        self.assertEqual(noted.stdout, "", "the check was called done")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.stored("dos.txt"), b"one\r\ntwo\r\n")

    def test_an_older_vault_with_nothing_converted_is_not_read_again(self):
        """The whole index was dropped at first: a large vault was then read for longer than the stall limit, and one locked file stopped every run."""
        from git_remote_seafile.snapshot import vault_store
        self.tree()
        self.write("sub/plain.txt", b"one\ntwo\n")
        self.assertEqual(self.snapshot()[0], 0)
        payload._git(self.vault, "config", "--unset", "snapshot.indexchecked")
        found = []
        real = vault_store._stored_with_another_size
        with unittest.mock.patch.object(vault_store, "_stored_with_another_size", lambda *a: found.append(real(*a)) or found[-1]):
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(found, [([], True)], "asked once, and nothing found")
        self.assertNotIn("again, once", out)
        self.assertEqual(payload._git(self.vault, "config", "snapshot.indexchecked").strip(), "true")


class SilentlyLeftOutTests(_Fixture):
    """W372-W374: files of a tree left out, or left old, by a run that succeeded."""

    def nested(self, rel: str) -> None:
        self.write(f"{rel}/kept.txt")
        for args in (("init", "-q"), ("add", "kept.txt"), ("commit", "-qm", "c")):
            subprocess.run(["git", "-C", str(self.src / rel), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], check=True, capture_output=True)

    @unittest.skipUnless(os.name == "nt", "git refuses this name where NTFS could read it as .git")
    def test_a_path_git_will_not_store_in_a_nested_repository_stops_the_run(self):
        self.nested("lib")
        self.write("lib/sub/git~1", b"mine\n")
        rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("git~1", out + err)
        rc, out, err = self.snapshot("--exclude", "git~1")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("lib/kept.txt", self.vault_files())

    @unittest.skipUnless(os.name == "nt", "a name that is not valid text is a Windows name")
    def test_a_name_that_is_not_text_in_a_nested_repository_does_not_crash(self):
        self.nested("lib")
        self.write("lib/a\ud800.txt")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("not valid text", out + err)
        self.assertIn("lib/kept.txt", self.vault_files())

    def test_the_users_trustctime_setting_does_not_reach_a_run(self):
        from git_remote_seafile.snapshot import gitrun
        config = self.src.parent / "untrusting"
        config.write_text("[core]\n\ttrustctime = false\n", encoding="utf-8")
        with unittest.mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config)}), gitrun.pinned_git_environment():
            said = subprocess.run(["git", "config", "--get", "core.trustctime"], check=True, capture_output=True, text=True).stdout.strip()
        self.assertEqual(said, "true")

    def test_git_tidies_nothing_behind_the_back_of_a_run(self):
        """W536: the tidying that follows a fetch ends before the fetch does."""
        from git_remote_seafile.snapshot import gitrun
        subprocess.run(["git", "init", "-q", str(self.case / "from")], check=True)
        with unittest.mock.patch.dict(os.environ), gitrun.pinned_git_environment():
            for var in [name for name in os.environ if name.startswith("GIT_CONFIG_") and name != "GIT_CONFIG_PARAMETERS"]:          # the settings of this test run itself
                del os.environ[var]
            said = [subprocess.run(["git", "config", "--get", key], capture_output=True, text=True, check=False).stdout.strip() for key in ("maintenance.autoDetach", "gc.autoDetach")]
            subprocess.run(["git", "init", "-q", str(self.case / "into")], check=True)
            trace = subprocess.run(["git", "-C", str(self.case / "into"), "fetch", str(self.case / "from")], env={**os.environ, "GIT_TRACE": "1"}, capture_output=True, text=True, check=False).stderr
        self.assertEqual(said, ["false", "false"])
        self.assertNotIn(" --detach", trace)


class ReservedFolderTests(_Fixture):
    """W375, W376: the folder of the tool's own records, under another spelling or holding the user's files."""

    def test_another_spelling_is_left_out_with_a_warning_and_the_snapshot_restores(self):
        self.write("keep.txt")
        self.write(".SEAFILE-PAYLOAD/notes.txt", b"mine\n")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn(".SEAFILE-PAYLOAD/notes.txt", out)
        self.assertNotIn(".SEAFILE-PAYLOAD/notes.txt", self.vault_files())
        rc, out, err, into = self.restore("into")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((into / "keep.txt").read_bytes(), b"x\n")

    def test_a_users_file_in_it_is_named(self):
        self.write("keep.txt")
        self.write(".seafile-payload/diary.txt")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn(".seafile-payload/diary.txt", out)


class ExcludeAnchorTests(_Fixture):
    """Ported from the 0.10 line (2026-12-12)."""

    def test_only_a_directory_the_tool_found_is_anchored(self):
        found = snap.literal_exclude("build")
        self.assertTrue(snap.exclude_matches("build/out.o", found))
        self.assertFalse(snap.exclude_matches("tools/build/make.py", found))
        # A typed one keeps its meaning: narrowing it would start uploading what it left out (r57).
        for typed in ("/.env", "./.env", ".env"):
            self.assertTrue(snap.exclude_matches("app/.env", typed), typed)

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
    """Ported from the 0.10 line (2026-12-12)."""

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
                self.assertTrue(os.path.isfile(hooks), hooks)      # nothing can be put in it
                self.assertEqual(os.environ["GIT_NO_REPLACE_OBJECTS"], "1")
            self.assertEqual(dict(os.environ), before)


class CaptureTests(_Fixture):
    """Ported from the 0.10 line (2026-12-12)."""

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
        real = snap.payload_upload.find_payload_files

        def walk_then_delete(*args, **kwargs):
            found = real(*args, **kwargs)
            (self.src / "movie.part").unlink()
            return found

        with unittest.mock.patch.object(snap.payload_upload, "find_payload_files", walk_then_delete):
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

        with unittest.mock.patch.object(snap.payload_upload, "hash_and_size", side_effect=snap.SnapshotError("cannot read big.bin")), \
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
        self.assertIn("point at a file or folder outside the source", out)
        self.assertIn("Photos", out)
        self.assertNotIn("  again", out)

    def test_a_payload_sized_file_held_open_says_what_to_do_as_git_does_for_a_small_one(self):
        """Round 12, P3-7: the payload hasher meets the file first and said "cannot read ...: [Errno 13]" with no next step."""
        target = self.src / "db.sqlite"
        target.write_bytes(b"x" * 10)
        with unittest.mock.patch("builtins.open", side_effect=PermissionError(13, "Permission denied")), self.assertRaises(snap.SnapshotError) as caught:
            snap.payload_upload._sha256_file(target)
        said = str(caught.exception)
        self.assertIn("another program may hold it open", said)
        self.assertIn("--exclude", said)
        self.assertNotIn("Errno", said)

    def test_a_folder_named_dot_git_that_is_no_repository_is_not_called_one(self):
        """Round 12, P3-8: git never stores a path under ``.git``, so ``notes/.git/todo.txt`` is not saved, and the run called it a repository whose history was left out."""
        self.write("inside/a.txt")
        (self.src / "notes" / ".git").mkdir(parents=True)
        (self.src / "notes" / ".git" / "todo.txt").write_text("buy milk\n", encoding="utf-8")
        (self.src / "notes" / "keep.txt").write_text("kept\n", encoding="utf-8")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("Warning: notes/.git is named .git and is no repository", err)
        self.assertIn("NOT in the snapshot", err)
        self.assertNotIn("embedded git repositories", out)

    def test_a_link_to_a_file_outside_the_source_is_said_too(self):
        """Round 12, P3-3: only folders were told, and a dotfile tree that links a shared file in kept a link and no content, in silence."""
        outside = self.case / "shared.yml"
        outside.write_text("shared: true\n", encoding="utf-8")
        self.write("inside/a.txt")
        try:
            os.symlink(outside, self.src / "config.yml")
        except (OSError, NotImplementedError):
            self.skipTest("symlinks need a privilege here")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("point at a file or folder outside the source", out)
        self.assertIn("config.yml", out)


class RestoreTests(_Fixture):
    """Ported from the 0.10 line (2026-12-12)."""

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

    def test_the_reserved_names_git_refuses_are_recognised(self):
        for name in ("aux .txt", "CONIN$", "conout$.log", "nul  ", "com1.tar.gz"):
            self.assertIsNotNone(snap.windows_name_problem(name), name)
        for name in ("auxiliary", "conin", "nullable.txt"):
            self.assertIsNone(snap.windows_name_problem(name), name)

    def test_a_short_outage_is_waited_out_and_a_full_disk_stops_at_once(self):
        calls = []

        class Client:
            def download_file_to(self, rid, source, part, max_bytes=0, **_kw):
                calls.append(1)
                if len(calls) < 3:
                    raise ConnectionError("dropped")
                part.write_bytes(b"abc")
                return True

        item = {"size": 3, "sha256": payload._sha(b"abc")}
        with unittest.mock.patch.object(snap.payload_restore, "_DOWNLOAD_WAITS", (0.0, 2.0, 10.0, 30.0)), \
                faked_sleep() as slept:
            why = snap._download_verified(Client(), "r", ["/o"], self.case / "out", item, self.case)
        self.assertIsNone(why)
        self.assertEqual(slept, [2.0, 10.0])

        class Full:
            def download_file_to(self, *args, **kwargs):
                raise OSError(28, "No space left on device")

        with self.assertRaises(snap.SnapshotError) as ctx:
            snap._download_verified(Full(), "r", ["/o"], self.case / "out2", item, self.case)
        self.assertIn("disk is full", str(ctx.exception))


class OddSourcesTests(_Fixture):
    def test_a_name_git_refuses_is_left_out_and_said_instead_of_stopping_every_run(self):
        """W402."""
        self.write("keep.txt")
        self.write("sub/git~1", b"mine\n")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("a name git keeps for its own folder", out + err)
        self.assertIn("keep.txt", self.vault_files())

    def test_a_text_file_named_dot_git_is_not_called_a_repository(self):
        """W406."""
        from git_remote_seafile.snapshot import embedded
        self.write("notes/.git", b"just some notes\n")
        self.write("clone/.git", b"gitdir: ../elsewhere\n")
        report = [("notes", 1), ("clone", 1)]
        self.assertEqual(embedded.not_repositories(self.src, report), [("notes", 1)])

    def test_a_time_that_cannot_be_read_is_said(self):
        """W564: the file was in the snapshot, its time was not, and nothing said so."""
        class Os:
            def __getattr__(self, name):
                return getattr(os, name)

            def lstat(self, path, *a, **k):
                if str(path).endswith("a.txt"):
                    raise PermissionError(13, "Permission denied", str(path))
                return os.lstat(path, *a, **k)
        from git_remote_seafile.snapshot import mtimes
        self.write("a.txt")
        with unittest.mock.patch.object(mtimes, "os", Os()):
            code, out, err = self.snapshot("--record-mtimes")
        self.assertEqual(code, 0, out + err)
        self.assertIn("Warning: the time of 1 file(s) could not be read and is not recorded, for example a.txt (Permission denied)", err)

    def test_a_time_before_1970_is_said(self):
        """W404."""
        self.write("old.txt")
        try:
            os.utime(self.src / "old.txt", (-1000, -1000))
        except (OSError, OverflowError):
            self.skipTest("this filesystem cannot hold such a time")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("have a time before 1970", out + err)


class SmallNoteTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "Windows has no execute bit to lose")
    def test_a_vault_that_keeps_no_execute_bit_is_said(self):
        """W403."""
        import io

        from git_remote_seafile.snapshot import vault_store
        with unittest.mock.patch("sys.stderr", io.StringIO()) as err:
            vault_store.say_if_modes_are_lost({"core.filemode": ["false"]})
        self.assertIn("keeps no execute permission", err.getvalue())

    @unittest.skipIf(os.name == "nt", "Windows has no execute bit to lose")
    def test_a_vault_that_keeps_the_execute_bit_says_nothing(self):
        import io

        from git_remote_seafile.snapshot import vault_store
        for config in ({}, {"core.filemode": ["true"]}, {"core.filemode": ["false", "True"]}):
            with self.subTest(config=config), unittest.mock.patch("sys.stderr", io.StringIO()) as err:
                vault_store.say_if_modes_are_lost(config)
                self.assertEqual(err.getvalue(), "")

    def test_a_setting_is_read_as_a_yes_or_a_no(self):
        """It was answered as the text "false", which counts as yes wherever it is asked "is it?"."""
        from git_remote_seafile.snapshot import vault_store
        for values, expected in ((None, False), (["false"], False), (["off"], False), (["YES"], True), (["false", "1"], True)):
            self.assertIs(vault_store._config_bool(values), expected, values)

    def test_a_link_windows_cannot_read_is_named_with_the_way_on(self):
        """W405."""
        from git_remote_seafile.snapshot import common, gitrun
        failed = subprocess.CompletedProcess(["git"], 128, "", "error: open(\"a/link\"): Function not implemented\nerror: unable to index file 'a/link'\nfatal: adding files failed")
        with unittest.mock.patch.object(gitrun, "_run", return_value=failed), self.assertRaisesRegex(common.SnapshotError, "is a link Windows cannot read"):
            gitrun.git(pathlib.Path("g"), pathlib.Path("w"), ["add", "-A"], cwd=pathlib.Path("."))


if __name__ == "__main__":
    unittest.main()
