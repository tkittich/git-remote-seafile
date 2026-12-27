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
from unittest.mock import Mock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import tempfile  # noqa: E402

from git_remote_seafile import cli, doctor2, upgrade2  # noqa: E402


class _Helper:
    client = object()
    repo_id = "r"
    repo_path = "/p"
    path_defaulted = False


def run_upgrade(*args: str, answer: str = "n", found=None, upgrade=lambda *a, **k: "Upgraded."):
    out, err = io.StringIO(), io.StringIO()
    with patch.object(cli, "RemoteHelper", lambda *a, **k: _Helper()), \
            patch.object(upgrade2, "describe", lambda *a, **k: ("old", ["This repository is in the old format."])), \
            patch.object(upgrade2, "upgrade", upgrade), \
            patch.object(doctor2, "check", lambda *a, **k: found if found is not None else []), \
            patch("sys.stdin.isatty", lambda: True), patch("builtins.input", lambda prompt="": answer), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli._cmd_upgrade(["seafile://lib/p", *args])
    return rc, out.getvalue(), err.getvalue()


class UpgradeEndings(unittest.TestCase):
    def test_a_no_to_the_question_changes_nothing_and_is_a_no(self):
        upgrade = Mock(return_value="Upgraded.")
        rc, out, _err = run_upgrade(upgrade=upgrade)
        self.assertEqual(rc, 1)
        upgrade.assert_not_called()
        self.assertIn("Nothing was changed.", out)
        self.assertNotIn("Upgraded.", out)

    def test_a_yes_goes_ahead_and_a_clean_look_afterwards_is_a_success(self):
        rc, out, _err = run_upgrade(answer="y", found=[doctor2.Finding("ok", "fine")])
        self.assertEqual(rc, 0, out)
        self.assertIn("[ ok ] checked: the log, its lists and every packfile it names are there", out)

    def test_a_look_afterwards_that_finds_a_fault_is_a_no_and_says_which(self):
        rc, out, _err = run_upgrade("--yes", found=[doctor2.Finding("FAIL", "a packfile is gone")])
        self.assertEqual(rc, 1)
        self.assertIn("[FAIL] a packfile is gone", out)
        self.assertNotIn("[ ok ] checked", out)

    def test_a_late_warning_is_said_and_does_not_fail_the_upgrade(self):
        rc, out, err = run_upgrade("--yes", found=[doctor2.Finding("warn", "keep an eye on it")])
        self.assertEqual(rc, 0)
        self.assertIn("Warning: keep an eye on it", err)          # on stderr, with the other progress (round 10, R10-9)
        self.assertNotIn("Warning:", out)


class _Client:
    def __init__(self, server_url="https://seafile.example.org", **_kw):
        self.server_url = server_url


def run_desktop_url(folder, libs, server="https://seafile.example.org"):
    out, err = io.StringIO(), io.StringIO()
    with patch.object(cli, "SeafileClient", lambda **kw: _Client(server)), patch.object(cli, "discover_local_synced_libraries", lambda: libs), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli._cmd_desktop_url([str(folder)])
    return rc, out.getvalue(), err.getvalue()


class DesktopUrl(unittest.TestCase):
    """The URL is the result (stdout); what is not the result is a Note on stderr."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name).resolve()
        (self.root / "sub").mkdir()

    def lib(self, **more):
        return {"worktree": self.root, "repo_id": "abc-123", "server_url": "https://seafile.example.org", **more}

    def test_a_folder_inside_a_library_prints_its_url_and_nothing_else(self):
        rc, out, err = run_desktop_url(self.root / "sub", [self.lib()])
        self.assertEqual((rc, out.strip(), err), (0, "seafile://https://seafile.example.org/abc-123/sub", ""))

    def test_the_top_folder_of_a_library_says_what_the_url_means_on_stderr(self):
        rc, out, err = run_desktop_url(self.root, [self.lib()])
        self.assertEqual(rc, 0)
        self.assertTrue(out.startswith("seafile://"))
        self.assertIn("Note: ", err)
        self.assertIn("is the top folder of its library", err)
        self.assertNotIn("Note:", out)

    def test_a_server_under_a_path_is_a_note_on_stderr_and_the_short_url_on_stdout(self):
        rc, out, err = run_desktop_url(self.root / "sub", [self.lib(server_url="https://host.example.org/seafile")])
        self.assertEqual((rc, out.strip()), (0, "seafile://abc-123/sub"))
        self.assertIn("this server is served under /seafile", err)

    def test_a_library_that_records_no_server_is_a_note_and_still_prints_the_url(self):
        rc, out, err = run_desktop_url(self.root / "sub", [self.lib(server_url="")])
        self.assertEqual(rc, 0)
        self.assertIn("the library records no server address", err)
        self.assertTrue(out.startswith("seafile://"))

    def test_a_folder_no_library_holds_is_an_error_with_no_url(self):
        rc, out, err = run_desktop_url(self.root / "sub", [])
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("Could not match", err)


if __name__ == "__main__":
    unittest.main()
