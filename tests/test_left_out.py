"""0.10.24, second part: a mistyped path, a partial restore or cleanup, an unanswerable prune guard and a broken times record are not success."""

from __future__ import annotations

import contextlib
import io
import os
import pathlib
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import SeafileStub  # noqa: E402

from git_remote_seafile import cli, git_util  # noqa: E402
from git_remote_seafile import snapshot_tool as snap  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402


class AMistypedPathIsNotAHealthyRepository(unittest.TestCase):
    def setUp(self) -> None:
        stub = SeafileStub().start()
        self.addCleanup(stub.stop)
        env = patch.dict(os.environ, {"SEAFILE_SERVER": stub.base_url, "SEAFILE_TOKEN": "t"})
        env.start()
        self.addCleanup(env.stop)

    def command(self, *args: str) -> "tuple[int, str]":
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with patch.object(sys, "argv", ["git-remote-seafile", *args]):
                code = cli.main()
        return code, out.getvalue() + err.getvalue()

    def test_a_repository_that_holds_only_large_files_is_not_refused(self):
        client = SeafileClient()
        client.upload_file(client.get_repo_id("testlib"), "/only/lfs/objects/ab", "x", b"x", replace=False)
        code, text = self.command("lock-status", "seafile://testlib/only")
        self.assertEqual(code, 0, text)

    def test_the_commands_that_act_on_a_repository_refuse(self):
        for args in (["gc"], ["gc", "--tail"], ["lock-status"], ["unlock"]):
            with self.subTest(command=args):
                code, text = self.command(*args, "seafile://testlib/no/such")
                self.assertNotEqual(code, 0, text)
                self.assertIn("there is no repository at this URL", text)


class APruneGuardThatCannotAnswerDoesNotAnswerNo(unittest.TestCase):
    def test_git_that_cannot_list_tracking_branches_raises(self):
        with patch.object(git_util, "_repo_git", side_effect=lambda *args: (b"", b"", 0) if args[0] == "rev-parse" else (b"", b"fatal: broken", 128)), patch.object(git_util, "_fetch_destinations", return_value=["refs/remotes/o/"]):
            with self.assertRaisesRegex(git_util.GitError, "could not list this clone's tracking branches"):
                git_util.remote_tracking_refs("o")

    def test_a_record_that_cannot_be_read_raises_and_one_that_is_not_there_does_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            record = pathlib.Path(tmp) / "o"
            with patch.object(git_util, "advertised_record_path", return_value=record):
                self.assertEqual(git_util.read_advertised_refs("o", "seafile://x"), [])
                record.write_bytes(b"\xff\xfe not text")
                with self.assertRaisesRegex(git_util.GitError, "cannot be read"):
                    git_util.read_advertised_refs("o", "seafile://x")

    def test_a_record_that_cannot_be_written_is_said(self):
        with tempfile.TemporaryDirectory() as tmp:
            blocker = pathlib.Path(tmp) / "file"
            blocker.write_bytes(b"")
            err = io.StringIO()
            with patch.object(git_util, "advertised_record_path", return_value=blocker / "o"), contextlib.redirect_stderr(err):
                git_util.write_advertised_refs("o", "seafile://x", ["refs/heads/main"])
            self.assertIn("could not be recorded", err.getvalue())


class OutsideACloneThereIsNothingToPrune(unittest.TestCase):
    def test_a_remote_named_on_the_command_line_has_no_tracking_refs(self):
        with patch.object(git_util, "_repo_git", return_value=(b"", b"fatal: not a git repository", 128)), patch.object(git_util, "_fetch_destinations", return_value=["refs/remotes/o/"]):
            self.assertEqual(git_util.remote_tracking_refs("o"), [])

    def test_real_git_outside_a_repo_returns_empty_and_broken_or_unowned_repo_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            plain = root / "plain"
            plain.mkdir()
            old = os.getcwd()
            try:
                os.chdir(plain)
                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("GIT_DIR", None)
                    self.assertEqual(git_util.remote_tracking_refs("origin"), [])
            finally:
                os.chdir(old)
            repo = root / "repo"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            empty_cfg = root / "empty-gitconfig"
            empty_cfg.write_text("", encoding="utf-8", newline="\n")
            old = os.getcwd()
            try:
                os.chdir(repo)
                with patch.dict(os.environ, {
                    "GIT_TEST_ASSUME_DIFFERENT_OWNER": "1",
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": str(empty_cfg),
                }, clear=False):
                    os.environ.pop("GIT_DIR", None)
                    os.environ.pop("GIT_CONFIG_COUNT", None)
                    with self.assertRaisesRegex(git_util.GitError, "could not list this clone's tracking branches"):
                        git_util.remote_tracking_refs("origin")
            finally:
                os.chdir(old)
            (repo / ".git" / "config").write_text("[bad\n", encoding="utf-8", newline="\n")
            with patch.dict(os.environ, {"GIT_DIR": str(repo / ".git")}):
                with self.assertRaisesRegex(git_util.GitError, "could not list this clone's tracking branches"):
                    git_util.remote_tracking_refs("origin")


class ABrokenRecordOfFileTimesIsSaid(unittest.TestCase):
    def test_it_warns_and_a_missing_one_does_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            into = pathlib.Path(tmp)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(snap.apply_recorded_mtimes(into), (0, 0))
            self.assertEqual(err.getvalue(), "")
            (into / ".seafile-payload").mkdir()
            (into / ".seafile-payload" / "mtimes.json").write_text("not json", encoding="utf-8", newline="\n")
            with contextlib.redirect_stderr(err):
                snap.apply_recorded_mtimes(into)
            self.assertIn("the record of file times cannot be read", err.getvalue())

    def test_non_mapping_files_in_mtimes_warns_and_unwritable_mtimes_setting_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            into = root / "into"
            (into / ".seafile-payload").mkdir(parents=True)
            (into / ".seafile-payload" / "mtimes.json").write_text('{"format": 1, "files": []}', encoding="utf-8", newline="\n")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(snap.apply_recorded_mtimes(into), (0, 0))
            self.assertIn("the record of file times cannot be read", err.getvalue())

            vault = root / "vault"
            subprocess.run(["git", "init", "-q", str(vault)], check=True)
            (vault / ".git" / "config.lock").write_bytes(b"locked")
            args = types.SimpleNamespace(record_mtimes=True, no_record_mtimes=False)
            with self.assertRaisesRegex(snap.SnapshotError, "could not update the vault's memory"):
                snap.remember_record_mtimes(vault, args, dry_run=False)


if __name__ == "__main__":
    unittest.main()
