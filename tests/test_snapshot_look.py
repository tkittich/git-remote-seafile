"""What git follows, leaves out or does not see changed, and the snapshot tool has to (``snapshot/embedded.py``; W646 to W652)."""

from __future__ import annotations

import contextlib
import ctypes
import functools
import io
import itertools
import os
import pathlib
import subprocess
import sys
import time
import types
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import test_snapshot_payload as payload  # noqa: E402
from test_snapshot_capture import _Fixture  # noqa: E402

from git_remote_seafile.snapshot import embedded, gitrun, payload_guards, payload_manifest, payload_restore, run_settings  # noqa: E402


class _Run(_Fixture):
    def run_well(self, *extra: object) -> str:
        rc, out, err = self.snapshot(*extra)
        self.assertEqual(rc, 0, out + err)
        return out + err

    def stored(self, name: str) -> str:
        return payload._git(self.vault, "show", f"snapshot:{name}")

    def small_only(self) -> str:
        """A run with nothing that asks for a list of the files: every file goes to git, by ``git add`` of the whole folder where that is the way."""
        rc, out, err = self.run_tool(self.src, "--vault", self.vault, "--no-push", "--no-payload")
        self.assertEqual(rc, 0, out + err)
        return out + err


@unittest.skipUnless(os.name == "nt", "git sees the change time elsewhere")
class AFileThatLooksUnchanged(_Run):
    def test_written_in_place_with_its_size_and_its_old_time(self):
        """W646: `no changes since the last snapshot`, and a restore of the old content, "verified byte-exact"."""
        self.write("cfg.ini", b"port=8080\n")
        self.write("other.ini", b"port=1\n")
        path = self.src / "cfg.ini"
        before = path.stat()
        self.run_well()
        with open(path, "r+b") as handle:
            handle.write(b"port=9090\n")
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual((path.stat().st_size, path.stat().st_mtime_ns), (before.st_size, before.st_mtime_ns))
        self.run_well()
        self.assertEqual(self.stored("cfg.ini").strip(), "port=9090")
        self.assertEqual(self.stored("other.ini").strip(), "port=1")

    def test_two_files_that_change_names(self):
        self.write("a.txt", b"aaaa\n")
        self.write("b.txt", b"bbbb\n")
        for name in ("a.txt", "b.txt"):
            os.utime(self.src / name, ns=(10**18, 10**18))
        self.run_well()
        os.rename(self.src / "a.txt", self.src / "c")
        os.rename(self.src / "b.txt", self.src / "a.txt")
        os.rename(self.src / "c", self.src / "b.txt")
        self.run_well()
        self.assertEqual((self.stored("a.txt").strip(), self.stored("b.txt").strip()), ("bbbb", "aaaa"))

    def write_unseen(self, name: str, data: bytes) -> None:
        path = self.src / name
        before = path.stat()
        path.write_bytes(data)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))

    def held(self, name: str) -> "contextlib.AbstractContextManager[object]":
        """Opened by another program that shares it with nobody."""
        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.CreateFileW.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        return contextlib.closing(types.SimpleNamespace(close=functools.partial(kernel32.CloseHandle, kernel32.CreateFileW(str(self.src / name), 0x80000000, 0, None, 3, 0, None))))

    def test_one_that_is_held_open_and_did_not_change_stops_no_run(self):
        """Review of W646: the newest file of the source was read again in every run, and a program that held it open stopped them all."""
        self.write("a.txt", b"1111\n")
        self.write("b.txt", b"1111\n")
        self.run_well()
        self.write("b.txt", b"22222\n")
        self.run_well()
        with self.held("b.txt"):
            self.assertNotIn("cannot be read now", self.run_well())
        self.write_unseen("b.txt", b"33333\n")
        with self.held("b.txt"):
            self.assertIn("1 file(s) may have been written since the last snapshot and cannot be read now, for example b.txt", self.run_well())
        self.run_well()
        self.assertEqual(self.stored("b.txt").strip(), "33333")

    def test_windows_network_share_error_is_unreadable_not_gone(self):
        from git_remote_seafile.snapshot import prewrite
        for code in (15, 53, 67):
            err = FileNotFoundError(2, "network path not found")
            err.winerror = code
            with unittest.mock.patch.object(prewrite.os, "lstat", side_effect=err):
                self.assertEqual(prewrite.lstat_says(self.src / "b.txt"), "unreadable")

    def test_a_clock_that_was_ahead_hides_no_later_change(self):
        """Review of W646: the newest time seen stood for all files."""
        self.write("a.txt", b"1111\n")
        self.write("b.txt", b"1111\n")
        self.run_well()
        ahead, real = (time.time_ns() + 7 * 3600 * 10**9) // 100 + 116444736000000000, embedded._names
        with unittest.mock.patch.object(embedded, "_names", lambda folder: {n: ahead if n == "a.txt" else t for n, t in real(folder).items()}):
            self.run_well()
            self.write_unseen("b.txt", b"9999\n")
            self.run_well()
        self.assertEqual(self.stored("b.txt").strip(), "9999")

    def test_a_clock_that_was_ahead_hides_no_change_of_a_new_file(self):
        """Second review of W646: a file first stored by the last run was judged by this computer's clock at that time."""
        self.write("a.txt", b"1111\n")
        self.run_well()
        self.write("new.txt", b"1111\n")
        real = time.time_ns
        with unittest.mock.patch.object(time, "time_ns", lambda: real() + 3600 * 10**9):
            self.run_well()
        self.write_unseen("new.txt", b"9999\n")
        self.run_well()
        self.assertEqual(self.stored("new.txt").strip(), "9999")

    def test_a_change_while_the_folders_are_listed_is_seen_by_the_next_run(self):
        """Review of W646: a file of a folder listed first, and then a newer one in the next folder."""
        self.write("a/x.txt", b"1111\n")
        self.write("b/y.txt", b"1111\n")
        self.run_well()
        self.run_well()
        real = embedded._names

        def names(folder: str) -> "dict[str, int]":
            found = real(folder)
            if folder.endswith("\\a") and self.stored("b/y.txt").strip() == "1111":
                self.write_unseen("a/x.txt", b"7777\n")
                self.write("b/y.txt", b"333333\n")
            return found

        with unittest.mock.patch.object(embedded, "_names", names):
            self.run_well()
        self.run_well()
        self.assertEqual(self.stored("a/x.txt").strip(), "7777")

    def test_a_record_that_cannot_be_read_says_nothing_about_any_file(self):
        self.write("a.txt", b"1111\n")
        self.run_well()
        self.run_well()
        (self.vault / ".git" / embedded._LOOKED).write_bytes(b"\0" * 18)
        self.write_unseen("a.txt", b"9999\n")
        self.assertIn("every git-stored file is read again", self.run_well())
        self.assertEqual(self.stored("a.txt").strip(), "9999")

    def test_a_deleted_file_is_not_called_unreadable(self):
        self.write("a.txt")
        self.write("b.txt")
        self.run_well()
        (self.src / "b.txt").unlink()
        self.assertNotIn("cannot be read", self.run_well())

    def test_the_listing_has_the_change_time_of_the_file(self):
        self.write("caf\u00e9.txt")
        names = embedded._names(str(payload_restore.extended_path(self.src)))
        path = self.src / "caf\u00e9.txt"
        self.assertEqual(names["caf\u00e9.txt"] * 100, payload_guards.change_time_ns(path, os.lstat(path)))
        self.assertEqual({n for n in names if n not in (".", "..")}, set(os.listdir(self.src)))


class ANameOfAnotherCase(_Run):
    def setUp(self) -> None:
        super().setUp()
        self.write("probe")
        if not (self.src / "PROBE").exists():
            self.skipTest("this disk keeps names apart by case")

    def test_a_renamed_file_and_folder_are_stored_under_the_new_name(self):
        """W647: the small files kept the old name for good, and large ones had the new: on Linux one folder came back as two."""
        self.write("ReadMe", b"r\n")
        self.write("Data/x.txt")
        self.write("Data/y.bin", os.urandom(5000))
        self.run_well()
        os.rename(self.src / "ReadMe", self.src / "README")
        os.rename(self.src / "Data", self.src / "data")
        self.write("data/new.txt")
        self.run_well()
        files = self.vault_files()
        self.assertEqual([f for f in files if f.lower() in ("readme", "data/x.txt", "data/new.txt")], ["README", "data/new.txt", "data/x.txt"])
        rc, out, err, into = self.restore("back")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(sorted(n for n in os.listdir(into) if n.lower() in ("readme", "data")), ["README", "data"])


class NamesAndKindsGitRefuses(_Run):
    """W649: each stopped every run of a source with default options, on Linux: no backup at all."""

    def test_a_name_git_keeps_for_itself(self):
        self.write("keep.txt")
        self.write("sub/git~1", b"mine\n")
        self.assertIn("a name git keeps for its own folder", self.small_only())
        self.assertIn("keep.txt", self.vault_files())

    @unittest.skipUnless(hasattr(os, "mkfifo"), "no named pipes here")
    def test_a_file_that_is_a_pipe_now(self):
        for run in (self.small_only, self.run_well):
            self.write("log", b"text\n")
            run()
            (self.src / "log").unlink()
            os.mkfifo(self.src / "log")
            self.write("keep.txt")
            with self.subTest(run=run.__name__):
                self.assertIn("a named pipe, a socket or a device now and are not in the snapshot: log", run())
                self.assertIn("keep.txt", self.vault_files())
                self.assertNotIn("log", self.vault_files())
                run()
            (self.src / "log").unlink()


@unittest.skipUnless(os.name == "nt", "junctions are of Windows")
class Junctions(_Run):
    def link(self, rel: str, to: str) -> None:
        (self.src / rel).parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["cmd", "/c", "mklink", "/J", str(self.src / rel), str(self.src / to)], check=True, capture_output=True)

    def packages(self) -> None:
        for name in "abc":
            self.write(f"packages/{name}/index.js", name.encode())
        for name, others in (("a", "bc"), ("b", "ca"), ("c", "ab")):
            for other in others:
                self.link(f"packages/{name}/node_modules/{other}", f"packages/{other}")

    def test_packages_that_lead_to_each_other(self):
        """W650: git listed each package again under every way to it, which did not end."""
        self.packages()
        real, listed = subprocess.Popen.__init__, []

        def start(process, args, *rest, **options):
            if isinstance(args, list) and "ls-files" in args and "-o" in args and "--directory" not in args:          # that one ends at the first file of a folder
                listed.append(args)
                self.assertIn("-X", args, "git goes into the junctions, and does not come back")
            return real(process, args, *rest, **options)

        with unittest.mock.patch.object(subprocess.Popen, "__init__", start):
            said = self.run_well()
            self.assertEqual(self.run_tool("status", self.src, "--vault", self.vault)[0], 0)
        self.assertGreater(len(listed), 1)
        self.assertIn("6 path(s) are behind a Windows junction", said)
        self.assertEqual([f for f in self.vault_files() if f.startswith("packages/")], [f"packages/{name}/index.js" for name in "abc"])
        said = self.run_well("--exclude", "node_modules")
        self.assertNotIn("junction", said, "what is excluded on purpose is not warned of")
        for name in "abc":          # none now: what is written for git goes too
            for other in os.listdir(self.src / "packages" / name / "node_modules"):
                os.rmdir(self.src / "packages" / name / "node_modules" / other)
        self.run_well()
        self.assertFalse((self.vault / ".git" / embedded._JUNCTIONS).exists())

    def test_one_whose_target_is_gone_and_one_with_an_odd_name(self):
        self.write("there/x.txt")
        self.write("[a] x/f.txt")
        for rel in ("gone", "[a] y"):
            self.link(rel, "there")
        self.link("dead", "nowhere")
        said = self.run_well()
        self.assertIn("3 path(s) are behind a Windows junction", said)
        self.assertEqual([f for f in self.vault_files() if f.endswith(".txt") and "/" in f and not f.startswith(".sea")], ["[a] x/f.txt", "there/x.txt"])

    def test_no_walk_goes_into_one(self):
        self.packages()
        from git_remote_seafile.snapshot import fsutil
        folders = [folder for folder, _dirs, _files in itertools.islice(fsutil.walk_long(self.src, onerror=self.fail), 100)]          # without the rule it does not end
        self.assertEqual(len([f for f in folders if "node_modules" in f]), 3)


class FoldersNamedDotGit(_Run):
    def test_every_one_is_told_of(self):
        """W648: told of only when another file of its folder went to git."""
        self.write("alone/.git/todo.txt")
        self.write("large/.git/todo.txt")
        self.write("large/big.dat", os.urandom(5000))
        self.write(".git/mine.txt")
        subprocess.run(["git", "init", "-q", str(self.src / "bare-of-files")], check=True, capture_output=True)
        subprocess.run(["git", "init", "-q", str(self.src / "outer")], check=True, capture_output=True)
        self.write("outer/f.txt")
        self.write("outer/in/.git/todo.txt")
        self.write("left/.git/todo.txt")
        said = self.run_well("--exclude", "left")
        warned = "".join(line for line in said.splitlines() if "is no repository" in line)
        for name in (".git,", "alone/.git", "large/.git", "outer/in/.git"):
            self.assertIn(name, warned)
        self.assertNotIn("left", warned)
        self.assertIn("bare-of-files (0 file(s))", said)
        self.assertIn("outer (1 file(s))", said)


class ALockGitLeft(_Run):
    def test_each_one_says_which_file_to_delete(self):
        """W653: only the lock of the index did."""
        self.write("a.txt")
        self.run_well()
        for n, name in enumerate(("index.lock", "refs/heads/snapshot.lock", "config.lock")):
            lock = self.vault / ".git" / name
            lock.write_bytes(b"")
            self.write("a.txt", b"x" * (n + 9))
            code, out, err = self.snapshot()
            self.assertNotEqual(code, 0)
            self.assertRegex(" ".join((out + err).split()), "delete the file [^ ]*" + name.replace(".", r"\.") + " and run again")
            lock.unlink()
        self.run_well()

    def test_git_is_asked_in_english_when_a_setting_is_written(self):
        """W675: under a Turkish locale git's words were not known, and nothing said which file to delete."""
        self.write("a.txt")
        self.run_well()
        asked = []
        real = gitrun._run

        def seen(cmd, **kwargs):
            if "config" in cmd and not any(word.startswith("--get") or word in ("--list", "-l") for word in cmd):
                asked.append((cmd, (kwargs.get("env") or os.environ).get("LANGUAGE")))
            return real(cmd, **kwargs)
        with unittest.mock.patch.dict(os.environ, {"LANGUAGE": "tr"}), unittest.mock.patch.object(gitrun, "_run", seen):
            run_settings.write_vault_setting(self.vault, "snapshot.payload", "true")
            run_settings.remember_settings(self.vault, self.src, remote=None, code_remote=None, exclude=["x"], branch="snapshot")
        self.assertTrue(len(asked) > 1)
        self.assertEqual([cmd for cmd, language in asked if language != "C"], [])


class TimesThatCannotBeRecorded(_Run):
    def test_a_time_after_2115_is_told_of(self):
        """W652: a small file came back with the time of the restore, a large one with one of 2116."""
        self.write("small.dat", b"s\n")
        self.write("large.dat", os.urandom(5000))
        far = 7258118400 * 10**9          # 2200-01-01
        for name in ("small.dat", "large.dat"):
            os.utime(self.src / name, ns=(far, far))
        if (self.src / "large.dat").stat().st_mtime_ns != far:
            self.skipTest("this disk cannot hold such a time")
        said = self.run_well()
        self.assertIn("1 file(s) have a time before 1970 or after 2115", said)
        self.assertIn("1 large file(s) have a time before 1970 or after 2115, for example large.dat", said)

    def test_a_file_that_was_only_written_is_not_on_a_fat_disk(self):
        """W651: on ext4 both times of such a file are the same."""
        said = {}
        for mtime in (1_700_000_000_123_456_789, 1_700_000_000_120_000_000):
            self.assertTrue(payload_guards.change_time_is_not_its_own(mtime, mtime), "the hour of distrust stays: a share may answer so too")
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.write("f", b"x")
                payload_manifest.build_manifest({"f": (1, mtime, "100644", 1, 1, mtime)}, self.src, {}, 1)
            said[mtime] = "no change time of its own" in out.getvalue()
        self.assertEqual(list(said.values()), [False, True])


if __name__ == "__main__":
    unittest.main()
