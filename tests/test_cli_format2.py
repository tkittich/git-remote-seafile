"""The commands of a world without the lock: what the removed ones say, and set-head, gc and repair on the log."""

from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import format1  # noqa: E402
from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git, run_helper  # noqa: E402

from git_remote_seafile import cli, repolog, upgrade2  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
URL = "seafile://testlib/cmd"


class CommandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls._tmp = tempfile.TemporaryDirectory(prefix="grs-cmd2-")
        cls.work = pathlib.Path(cls._tmp.name)
        cls.env = make_helper_env(cls.work / "bin", cls.stub.base_url, REPO_ROOT)

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()
        cls._tmp.cleanup()

    def setUp(self):
        self.stub.reset()
        self.client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        self.rid = self.client.get_repo_id("testlib")
        self.src = init_repo(self.work / f"src-{self.id().rsplit('.', 1)[-1]}", self.env)
        commit_file(self.src, "a.txt", "one\n", "first", self.env)
        run_git(["remote", "add", "origin", URL], self.src, self.env)

    def old_format(self):
        format1.push(self.client, self.rid, "/cmd", self.src, self.env, ["refs/heads/main"])

    def new_format(self):
        self.old_format()
        upgrade2.upgrade(self.client, self.rid, "/cmd", say=lambda text: None)

    def run_cmd(self, *args, check=False):
        return run_helper(list(args), self.src, self.env, check=check)

    def test_the_commands_of_the_lock_say_there_is_none(self):
        for command in ("unlock", "lock-status"):
            with self.subTest(command):
                done = self.run_cmd(command, URL)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("no lock in the 0.12 format", done.stderr)

    def test_gc_by_an_account_that_is_not_the_owner_says_it_deletes_no_folder(self):
        """W15: said before anything is deleted, so the person knows why an old copy of the refs is still there."""
        import contextlib
        import io
        import os
        from unittest.mock import patch

        from git_remote_seafile import cli

        self.new_format()
        out = io.StringIO()
        with patch.dict(os.environ, self.env), \
                patch.object(SeafileClient, "hidden_history_risk", return_value="this account is not the library's owner"), \
                contextlib.redirect_stdout(out):
            code = cli._cmd_gc([URL])
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("Note: this account is not the library's owner; this run deletes no folder.", out.getvalue())

    def test_the_removed_gc_options_say_what_to_do(self):
        self.new_format()
        for option, words in (("--prune", "gc --full"), ("--tail", "merges small packfiles by itself"), ("--min-packs=3", "seafile.gcthreshold")):
            with self.subTest(option):
                done = self.run_cmd("gc", URL, option)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(words, done.stderr)

    def test_gc_and_repair_of_an_old_format_repository_say_to_upgrade(self):
        self.old_format()
        for command in ("gc", "repair"):
            with self.subTest(command):
                done = self.run_cmd(command, URL)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("run 'git-remote-seafile upgrade", done.stderr)

    def test_set_head_writes_the_log_and_the_clone_sees_it(self):
        self.new_format()
        run_git(["branch", "other"], self.src, self.env)
        run_git(["push", "origin", "other"], self.src, self.env)
        done = self.run_cmd("set-head", URL, "other", check=True)
        self.assertIn("Updated remote HEAD", done.stdout)
        self.assertEqual(repolog.read_head(self.client, self.rid, "/cmd").state.head, "refs/heads/other")
        dst = self.work / f"clone-{self.id().rsplit('.', 1)[-1]}"
        run_git(["clone", URL, str(dst)], self.work, self.env)
        self.assertEqual(run_git(["branch", "--show-current"], dst, self.env).stdout.strip(), "other")

    def test_set_head_refuses_a_branch_that_does_not_exist(self):
        self.new_format()
        done = self.run_cmd("set-head", URL, "nothing")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("does not exist", done.stderr)
        self.assertEqual(repolog.read_head(self.client, self.rid, "/cmd").state.head, "refs/heads/main")


class AMistypedPathIsNotNothingToUpgrade(unittest.TestCase):
    """Scan V8 (W138): ``upgrade`` of a folder that is not there said there was nothing to upgrade and exited 0."""

    def test_upgrade_and_upgrade_all_refuse_it(self):
        from git_remote_seafile import upgrade2, upgrade_all

        class NotThere:
            def list_dir_checked(self, repo_id, path="/", fresh=False):
                return [] if path == "/" else None          # a library's root is always there

        for call in (lambda: upgrade2.require_folder(NotThere(), "r", "/no/such"), lambda: upgrade_all.find(NotThere(), "r", "/no/such")):
            with self.assertRaises(upgrade2.UpgradeError) as caught:
                call()
            self.assertIn("there is no folder /no/such in this library", str(caught.exception))


if __name__ == "__main__":
    unittest.main()


class DoctorNextStepTests(unittest.TestCase):
    """After a good `doctor <url>`: clone an existing repository, add the remote to a new one, and say when the state could not be read."""

    def test_the_line_says_what_to_type_and_what_could_not_be_read(self):
        from unittest.mock import patch
        helper = type("H", (), {"client": None, "repo_id": "r", "repo_path": "/p"})()
        with patch("git_remote_seafile.cli.repolog.read_head", return_value=None):
            self.assertIn("git remote add origin U", cli._next_step(helper, "U"))
        with patch("git_remote_seafile.cli.repolog.read_head", return_value=type("Head", (), {"seq": 0, "state": type("S", (), {"broken": (), "indexes": ()})()})()):
            self.assertIn("git clone U", cli._next_step(helper, "U"))
        with patch("git_remote_seafile.cli.repolog.read_head", side_effect=OSError("down")):
            text = cli._next_step(helper, "U")
        self.assertIn("could not be read to say what to type next (down)", text)

    def test_a_repository_with_a_ref_that_is_missing_objects_is_not_told_to_clone_it_plainly(self):
        """Round 12, P2-6: `git clone` and a plain fetch fail on such a ref, and the line said `git clone`."""
        from unittest.mock import patch
        helper = type("H", (), {"client": None, "repo_id": "r", "repo_path": "/p"})()
        head = type("Head", (), {"seq": 3, "state": type("S", (), {"broken": ("refs/heads/bad",), "indexes": ()})()})()
        with patch("git_remote_seafile.cli.repolog.read_head", return_value=head):
            text = cli._next_step(helper, "U")
        self.assertIn("refs/heads/bad", text)
        self.assertIn("--single-branch", text)
        self.assertIn("repair U", text)


class GcSaysTheHistoryLimitTests(unittest.TestCase):
    """Design 3.9: before gc deletes, it says how long the library can put a deleted file back."""

    def run_gc(self, days):
        import contextlib
        import io
        from unittest.mock import patch
        from git_remote_seafile import gc2
        from git_remote_seafile.report import CommandReport
        client = type("C", (), {"get_history_limit": lambda self, rid: days, "hidden_history_risk": lambda self, rid, noun="": None})()
        helper = type("H", (), {"client": client, "repo_id": "r", "repo_path": "/p", "raw_url": "seafile://l/p"})()
        out = io.StringIO()
        with patch.object(gc2, "gc", return_value=gc2.Report()), contextlib.redirect_stdout(out):
            cli._gc_format_2(helper, CommandReport())
        return out.getvalue()

    def test_the_limit_is_said_and_a_missing_history_is_warned_about(self):
        self.assertIn("the library keeps 30 days of history: what gc deletes can be put back from the library's trash until then", self.run_gc(30))
        self.assertIn("Warning: the library keeps no history", self.run_gc(0))


class DoctorAcceptRollbackAloneTests(unittest.TestCase):
    def test_the_options_it_would_ignore_are_refused(self):
        import contextlib
        import io
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = cli._cmd_doctor(["seafile://l/p", "--accept-rollback", "--set-history", "30"])
        self.assertEqual(code, 2)
        self.assertIn("--accept-rollback is run on its own", err.getvalue())
