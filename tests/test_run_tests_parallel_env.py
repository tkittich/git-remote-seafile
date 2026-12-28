"""The suite runner gives every worker the machine a CI runner has: what is set up on this one must not make a test pass."""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "tools"))

import run_tests_parallel  # noqa: E402


class AFreshMachine(unittest.TestCase):
    def test_git_does_not_know_who_the_user_is(self):
        """Two tests that needed a git identity passed here, where the shell pointed git at a configuration with one, and failed on every runner (2026-12-28)."""
        with tempfile.TemporaryDirectory() as folder:
            config = pathlib.Path(folder) / "mine"
            config.write_text("[user]\n\tname = Me\n\temail = me@example.com\n", encoding="utf-8")
            mine = {**os.environ, "GIT_CONFIG_GLOBAL": str(config), "GIT_AUTHOR_NAME": "Me", "GIT_COMMITTER_EMAIL": "me@example.com", "GIT_CONFIG_NOSYSTEM": "1"}
            env = run_tests_parallel._like_a_fresh_machine(mine, pathlib.Path(folder) / "home")
            asked = subprocess.run(["git", "config", "--get", "user.name"], cwd=folder, env=env, capture_output=True, text=True)
            self.assertEqual((asked.returncode, asked.stdout), (1, ""))
            self.assertEqual([n for n in env if n.startswith(("GIT_AUTHOR", "GIT_COMMITTER"))], [])


if __name__ == "__main__":
    unittest.main()
