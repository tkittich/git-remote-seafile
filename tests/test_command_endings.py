"""How ``upgrade`` ends where a terminal or a late check decides it: answered no, and the look after the upgrade (step 3 of the report refactor).

The golden table runs the commands as a script does, with no terminal; these two endings need an answer from a person and a check
that fails after the work is done, so they are driven in-process with plain fakes for the server side.
"""

from __future__ import annotations

import contextlib
import io
import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from git_remote_seafile import cli, doctor2, upgrade2  # noqa: E402


class _Helper:
    client = object()
    repo_id = "r"
    repo_path = "/p"
    path_defaulted = False


def run_upgrade(*args: str, answer: str = "n", found=None):
    out, err = io.StringIO(), io.StringIO()
    with patch.object(cli, "RemoteHelper", lambda *a, **k: _Helper()), \
            patch.object(upgrade2, "describe", lambda *a, **k: ("old", ["This repository is in the old format."])), \
            patch.object(upgrade2, "upgrade", lambda *a, **k: "Upgraded."), \
            patch.object(doctor2, "check", lambda *a, **k: found if found is not None else []), \
            patch("sys.stdin.isatty", lambda: True), patch("builtins.input", lambda prompt="": answer), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli._cmd_upgrade(["seafile://lib/p", *args])
    return rc, out.getvalue(), err.getvalue()


class UpgradeEndings(unittest.TestCase):
    def test_a_no_to_the_question_changes_nothing_and_is_a_no(self):
        rc, out, _err = run_upgrade()
        self.assertEqual(rc, 1)
        self.assertIn("Nothing was changed.", out)
        self.assertNotIn("Upgraded.", out)

    def test_a_yes_goes_ahead_and_a_clean_look_afterwards_is_a_success(self):
        rc, out, _err = run_upgrade(answer="y", found=[("ok", "fine")])
        self.assertEqual(rc, 0, out)
        self.assertIn("[ ok ] checked: the log, its lists and every packfile it names are there", out)

    def test_a_look_afterwards_that_finds_a_fault_is_a_no_and_says_which(self):
        rc, out, _err = run_upgrade("--yes", found=[("FAIL", "a packfile is gone")])
        self.assertEqual(rc, 1)
        self.assertIn("[FAIL] a packfile is gone", out)
        self.assertNotIn("[ ok ] checked", out)

    def test_a_late_warning_is_said_and_does_not_fail_the_upgrade(self):
        rc, out, _err = run_upgrade("--yes", found=[("warn", "keep an eye on it")])
        self.assertEqual(rc, 0)
        self.assertIn("Warning: keep an eye on it", out)


if __name__ == "__main__":
    unittest.main()
