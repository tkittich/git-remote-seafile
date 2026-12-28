"""A command run with no stdout at all (``>&-``, pythonw, a service) does its work (round 12, P2-10; class AB: round 10 covered stderr only)."""

from __future__ import annotations

import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from git_remote_seafile import cli  # noqa: E402


class NoStdout(unittest.TestCase):
    def test_main_runs_and_puts_stdout_back_as_it_was(self):
        seen = []

        def command() -> int:
            print("this goes nowhere")
            seen.append(sys.stdout is not None)
            return 0

        with patch.object(sys, "stdout", None), patch.object(cli, "_main", command):
            self.assertEqual(cli.main(), 0)
            self.assertIsNone(sys.stdout)
        self.assertEqual(seen, [True])

    def test_every_entry_point_has_the_one_place_that_answers_for_a_missing_stdout(self):
        """Round 12, P5-8: P2-10 was fixed in ``cli.main`` only; ``sfblob`` and ``git seafile-snapshot --json`` died on their first ``print``."""
        from git_remote_seafile.blob import overlay_cli
        from git_remote_seafile.report import stderr_may_close
        from git_remote_seafile.snapshot import cli as snapshot_cli

        for entry in (overlay_cli.main, snapshot_cli.main):
            with self.subTest(entry=entry.__module__):
                self.assertTrue(hasattr(entry, "__wrapped__"), "the entry point is wrapped by stderr_may_close")
        with patch.object(sys, "stdout", None):
            with stderr_may_close():
                print("goes nowhere")
                self.assertIsNotNone(sys.stdout)
            self.assertIsNone(sys.stdout)

    def test_a_command_without_git_is_told_so_and_nothing_else(self):
        """`restore` and a snapshot said "close the program that holds it" (W638)."""
        from git_remote_seafile import children
        from git_remote_seafile.report import local_failure
        with patch("git_remote_seafile.children.subprocess.Popen", side_effect=FileNotFoundError(2, "The system cannot find the file specified")):
            with self.assertRaises(OSError) as caught:
                children.run(["git", "--version"])
            said = local_failure(caught.exception)
            self.assertIn("git is not installed, or is not on PATH", said)
            self.assertNotIn("Close the program", said)
            with self.assertRaises(FileNotFoundError) as missing:
                children.run(["git", "--version"], cwd="no/such/folder")
        self.assertNotIn("not installed", str(missing.exception))

    def test_a_machine_without_git_is_told_so_in_words(self):
        """Round 12, P5-13: "[WinError 2]" and, in ``sfblob``, "close what holds it"."""
        from git_remote_seafile import git_util
        with patch("git_remote_seafile.git_util.subprocess.Popen", side_effect=FileNotFoundError(2, "The system cannot find the file specified")):
            with self.assertRaises(git_util.GitError) as caught:
                git_util.run_git(["--version"])
        self.assertIn("git is not installed, or is not on PATH", str(caught.exception))
        self.assertIsInstance(caught.exception, OSError)


if __name__ == "__main__":
    unittest.main()
