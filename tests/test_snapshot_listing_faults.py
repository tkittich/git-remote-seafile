"""A run whose listings do not agree with the disk leaves nothing out in silence (release review 18, the first on Linux: W768 to W771)."""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_snapshot_payload import _PayloadFixture  # noqa: E402

from git_remote_seafile.snapshot import gitrun, prewrite, stage  # noqa: E402

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_NO_RIGHTS = os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0)


class AListingThatIsWrongForAMoment(_PayloadFixture):
    def setUp(self):
        super().setUp()
        (self.src / "d").mkdir()
        (self.src / "d" / "a.txt").write_bytes(b"one\n")

    def stored(self) -> "list[str]":
        done = subprocess.run(["git", "-C", str(self.vault), "ls-tree", "-r", "--name-only", "snapshot"], capture_output=True, text=True, check=True, env=self.env)
        return done.stdout.splitlines()

    def test_a_new_file_that_only_the_first_listing_saw_is_not_left_out(self):
        with patch.object(prewrite, "_listed_changes", lambda *args, **kwargs: {}):
            rc, out, err = self.snapshot("--exclude", "nothing")
        self.assertEqual(rc, 0, out + err)          # it is there again: stored in the second try
        self.assertIn("d/a.txt", self.stored())

    def test_nor_one_whose_path_is_longer_than_260(self):
        """The second look at the disk took the plain form of the path, which Windows does not open."""
        from git_remote_seafile.snapshot import payload_restore
        name = "/".join(["deep" + "x" * 60] * 5) + "/new.txt"
        made = payload_restore.extended_path(self.src.resolve() / name)
        os.makedirs(os.path.dirname(made))
        self.addCleanup(shutil.rmtree, payload_restore.extended_path(self.src.resolve() / name.split("/")[0]), True)
        with open(made, "wb") as out_file:
            out_file.write(b"new")
        looked = []
        real = os.path.isfile
        with patch.object(prewrite, "_listed_changes", lambda *args, **kwargs: {}), patch.object(stage.os.path, "isfile", lambda p: looked.append(str(p)) or real(p)):
            rc, out, err = self.snapshot("--exclude", "nothing")
        self.assertEqual(rc, 0, out + err)
        self.assertIn(name, self.stored())
        if os.name == "nt":
            self.assertEqual([p for p in looked if p.endswith("new.txt") and not p.startswith("\\\\?\\")], [])

    def test_one_that_cannot_be_stored_ends_the_run_and_says_why(self):
        real = gitrun.git

        def git(git_dir, work_tree, args, **kwargs):          # the second try does nothing, as for a file that is a folder now
            return subprocess.CompletedProcess(args, 0, "", "") if args[:2] == ["update-index", "--add"] else real(git_dir, work_tree, args, **kwargs)

        with patch.object(prewrite, "_listed_changes", lambda *args, **kwargs: {}), patch.object(gitrun, "git", git):
            rc, out, err = self.snapshot("--exclude", "nothing")
        self.assertEqual(rc, 1, out + err)
        self.assertIn("changed while the run was in progress (a file that became a folder", err)
        self.assertIn("d/a.txt", err)
        self.assertNotIn("push complete", out)

    @unittest.skipUnless(os.name == "nt", "a name that Windows cannot open")
    def test_a_folder_named_as_left_out_does_not_stop_the_run(self):
        """Check of W769: the second listing warned of ``dir.`` again, and every run was refused."""
        folder = "\\\\?\\" + str(self.src.resolve()) + "\\dir."
        os.mkdir(folder)
        self.addCleanup(lambda: (os.unlink(folder + "\\x"), os.rmdir(folder)))
        with open(folder + "\\x", "wb") as made:
            made.write(b"x")
        for _ in range(2):
            rc, out, err = self.snapshot()
            self.assertEqual(rc, 0, out + err)
            self.assertIn("have a name Windows cannot open", out + err)

    def test_a_stored_file_that_git_calls_deleted_and_the_disk_does_not_stays(self):
        self.assertEqual(self.snapshot("--exclude", "nothing")[0], 0)
        (self.src / "small.txt").write_bytes(b"changed\n")
        real = gitrun.git

        def git(git_dir, work_tree, args, **kwargs):
            done = real(git_dir, work_tree, args, **kwargs)
            return subprocess.CompletedProcess(done.args, 0, done.stdout + "d/a.txt\0", done.stderr) if "--deleted" in args else done

        with patch.object(gitrun, "git", git):
            rc, out, err = self.snapshot("--exclude", "nothing")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("d/a.txt", self.stored())

    @unittest.skipIf(_NO_RIGHTS, "needs POSIX rights and an ordinary user")
    def test_a_folder_that_loses_its_rights_at_any_git_command(self):
        """The folder is closed at one git command after another: the run stores what is in it, or fails."""
        folder = self.src / "d"
        self.addCleanup(folder.chmod, 0o755)
        real = gitrun._run
        at, stopped = 0, True
        while stopped:
            at += 1
            stopped = False
            calls = 0
            (folder / f"new{at}.txt").write_bytes(b"%d\n" % at)

            def run(cmd, *args, **kwargs):
                nonlocal calls, stopped
                calls += 1
                if calls == at:  # noqa: B023 - called within this round
                    folder.chmod(0)
                    stopped = True
                return real(cmd, *args, **kwargs)

            with patch.object(gitrun, "_run", run):
                rc, out, err = self.snapshot("--exclude", "nothing")
            folder.chmod(0o755)
            if rc == 0:
                with self.subTest(at=at):
                    self.assertLessEqual({"d/a.txt", f"d/new{at}.txt"}, set(self.stored()), out + err)
        self.assertGreater(at, 20)

    @unittest.skipIf(os.name == "nt", "POSIX")
    def test_a_folder_that_is_a_link_to_itself_now_is_a_folder_that_is_gone(self):
        """W771: every later run was refused, "1 path(s) could not be read"."""
        self.assertEqual(self.snapshot()[0], 0)
        (self.src / "d" / "a.txt").unlink()
        (self.src / "d").rmdir()
        os.symlink("d", self.src / "d")
        for extra in ((), ("--exclude", "nothing")):
            rc, out, err = self.snapshot(*extra)
            self.assertEqual(rc, 0, out + err)
        self.assertIn("d", self.stored())

    def test_a_warning_that_git_cut_short_counts(self):
        """W770: git ends the line at 4,096 bytes, and the folder was left out with exit 0."""
        long = "x/" * 2050
        self.assertEqual(stage.unreadable_directories(f"warning: could not open directory '{long}\n"), [long.rstrip("/")])
        self.assertEqual(stage.unreadable_directories("warning: could not open directory 'aaa/yyy\nwarning: could not open directory 'secret/': Permission denied\n"), ["aaa/yyy", "secret"])

    @unittest.skipIf(os.name == "nt", "a path longer than the system takes")
    def test_the_folder_with_too_long_a_path_can_be_left_out(self):
        at = os.open(self.src, os.O_RDONLY)
        for name in ("long", *["y" * 200] * 21):
            os.mkdir(name, dir_fd=at)
            down = os.open(name, os.O_RDONLY, dir_fd=at)
            os.close(at)
            at = down
        os.close(os.open("deep", os.O_CREAT | os.O_WRONLY, dir_fd=at))
        os.close(at)
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.src / "long")], check=False)
        self.assertEqual(self.snapshot()[0], 1)
        rc, out, err = self.snapshot("--exclude", "long")
        self.assertEqual(rc, 0, out + err)

    @unittest.skipIf(os.name == "nt", "the locale names files on POSIX only")
    def test_a_locale_that_is_not_utf_8_leaves_nothing_out(self):
        """W768: git names files in UTF-8 and the disk was asked for them in the locale; the installed command never switched."""
        if sys.platform != "darwin":
            (self.src / "\u0e44\u0e17\u0e22.txt").write_bytes(b"thai\n")
        (self.src / "caf\u00e9").mkdir()
        (self.src / "caf\u00e9" / "x.txt").write_bytes(b"x\n")
        env = {k: v for k, v in self.env.items() if k not in ("LC_ALL", "LANG", "LC_CTYPE", "PYTHONUTF8", "PYTHONIOENCODING")}
        env.update(LC_ALL="C", PYTHONUTF8="0", PYTHONCOERCECLOCALE="0")
        done = subprocess.run([sys.executable, "-W", "ignore", str(_ROOT / "tools" / "seafile_snapshot.py"), str(self.src), "--vault", str(self.vault), "--remote", self.remote],
                              env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        listed = subprocess.run(["git", "-C", str(self.vault), "ls-tree", "-r", "-z", "--name-only", "snapshot"], capture_output=True, check=True, env=self.env).stdout.decode("utf-8").split("\0")
        self.assertIn("caf\u00e9/x.txt", listed)
        if sys.platform != "darwin":
            self.assertIn("\u0e44\u0e17\u0e22.txt", listed)


if __name__ == "__main__":
    unittest.main()
