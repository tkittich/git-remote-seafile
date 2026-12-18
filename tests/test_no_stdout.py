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


if __name__ == "__main__":
    unittest.main()
