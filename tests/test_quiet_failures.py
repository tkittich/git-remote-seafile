"""Failures are never silent (AGENTS.md, Conventions).

A broad ``except`` that neither raises, uses the exception, nor writes anything can hide a failure
from the person it happened to.  Each one is listed here with why nobody needs to know.  A new one, or
a second one in a listed function, fails this test: say what went wrong, or add the reason.
"""

from __future__ import annotations

import ast
import io
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from git_remote_seafile import cli, git_util, seafile_paths
from git_remote_seafile.helper import RemoteHelper, _proto_error
from git_remote_seafile.lock import RemoteLock

_ROOT = Path(__file__).resolve().parent.parent
_SPEAKS = ("write", "print", "warn", "error", "note", "say", "fail", "die", "info", "log")

SAFER = "the fallback is the cautious answer, and the step that acts on it reports"
ADVICE = "only an optional hint or status line is lost; the command's own result is unaffected"
CLEANUP = "removing a leftover that harms nothing if it stays"
COSMETIC = "progress display or console set-up; no data or result depends on it"
FALLBACK = "another way of getting the same thing is tried next, and that one reports"
REPORTED = "the caller turns this answer into its own message"

# (file, function): (number of quiet handlers, reason)
REVIEWED: dict[tuple[str, str], tuple[int, str]] = {
    ("cli.py", "_cmd_lfs_transfer"): (1, FALLBACK),
    ("cli.py", "_cmd_login"): (1, FALLBACK),
    ("cli.py", "_is_git_invoking_the_helper"): (1, "not git: the subcommand runs and prints"),
    ("cli.py", "_main"): (3, COSMETIC),
    ("client.py", "__init__"): (1, FALLBACK),
    ("client.py", "_account_row"): (1, FALLBACK),
    ("client.py", "_body_sample"): (1, ADVICE),
    ("client.py", "_credentials_from_config_file"): (1, ADVICE),
    ("client.py", "_record_server_date_header"): (1, "the lock says so when no reply carried a time"),
    ("client.py", "_transfer_authority"): (1, SAFER),
    ("client.py", "_upload"): (1, COSMETIC),
    ("client.py", "_wrong_stored_size"): (1, "the stored size is listed and checked by the caller"),
    ("client.py", "chunk_progress"): (1, COSMETIC),
    ("client.py", "download_file_to"): (2, COSMETIC),
    ("client.py", "get_file_bytes"): (1, CLEANUP),
    ("client.py", "is_listed_file"): (1, "one retry; the second failure is raised"),
    ("client.py", "read"): (1, COSMETIC),
    ("gc.py", "_fetch_and_verify_pack_pair"): (2, CLEANUP),
    ("git_util.py", "_communicate"): (2, "reaping a killed process; the timeout is raised"),
    ("git_util.py", "_repo_git"): (1, FALLBACK),
    ("git_util.py", "_run_checked_sliced"): (1, "reaping a killed process; the timeout is raised"),
    ("git_util.py", "create_packfile"): (1, FALLBACK),
    ("git_util.py", "filter_existing_objects"): (1, FALLBACK),
    ("git_util.py", "install_packfile"): (1, FALLBACK),
    ("git_util.py", "objects_may_be_incomplete"): (1, SAFER),
    ("git_util.py", "sweep_stale_scratch"): (1, CLEANUP),
    ("helper.py", "_absent_ref_folders"): (1, SAFER),
    ("helper.py", "_auto_gc_advice"): (1, ADVICE),
    ("helper.py", "_drop_empty_folders"): (1, CLEANUP),
    ("helper.py", "_listed_as_file"): (1, SAFER),
    ("helper.py", "_listed_as_folder"): (1, SAFER),
    ("helper.py", "_notice_due"): (2, "a notice is shown again rather than not at all"),
    ("helper.py", "_objects_present"): (1, SAFER),
    ("helper.py", "_pack_hash_width"): (1, SAFER),
    ("helper.py", "_pack_names_on_remote"): (1, SAFER),
    ("helper.py", "_prune_empty_ref_parents"): (1, CLEANUP),
    ("helper.py", "_publish_ref"): (1, "the ref is read back; a copy left beside it is named by the next fetch"),
    ("helper.py", "_ref_after_failed_write"): (1, REPORTED),
    ("helper.py", "_remote_hash_width"): (1, SAFER),
    ("helper.py", "_upload_push_pack_once"): (3, "the git folder has a fallback; both cleanups report what stayed"),
    ("helper.py", "_warn_if_head_dangles"): (1, ADVICE),
    ("helper.py", "_warn_if_tracked_refs_may_be_hidden"): (1, ADVICE),
    ("helper.py", "_warn_lost_update"): (1, ADVICE),
    ("helper.py", "_warn_numbered_copies"): (1, ADVICE),
    ("helper.py", "_warn_without_history"): (1, ADVICE),
    ("helper.py", "cmd_fetch"): (1, FALLBACK),
    ("helper.py", "cmd_list"): (1, ADVICE),
    ("helper.py", "renew_during_compute"): (1, "the next fenced step checks the lease and reports"),
    ("lfs.py", "__init__"): (1, FALLBACK),
    ("lfs.py", "_classify"): (1, SAFER),
    ("lfs.py", "_drop_part"): (1, CLEANUP),
    ("lock.py", "_body_is_active"): (1, "an unreadable ticket is reported by the scan that reads it"),
    ("lock.py", "_delete_own_tickets"): (1, "a conflict copy not listed here expires with its lease"),
    ("lock.py", "_is_pid_alive"): (2, SAFER),
    ("lock.py", "_own_ticket_is_listed"): (1, REPORTED),
    ("lock.py", "_refresh_lease"): (1, SAFER),
    ("lock.py", "_scan_tickets"): (2, "an unreadable ticket raises just below in strict scans; a stale one is reaped by the next scan"),
    ("lock.py", "_ticket_is_gone"): (1, REPORTED),
    ("lock.py", "_warn_tickets_left"): (1, "cannot list, so it warns"),
    ("lock.py", "_watch_seconds"): (1, SAFER),
    ("prune.py", "_drop_quietly"): (1, CLEANUP),
    ("72_payload_guards.py", "_read_json_marker"): (1, ADVICE),
    ("72_payload_guards.py", "_write_json_marker"): (1, REPORTED),
    ("72_payload_guards.py", "change_time_ns"): (1, FALLBACK),
    ("72_payload_guards.py", "quota_note"): (1, ADVICE),
    ("72_payload_guards.py", "synced_payload_library_note"): (1, ADVICE),
    ("72_payload_guards.py", "tool_version"): (1, ADVICE),
    ("75_payload.py", "one"): (1, CLEANUP),
    ("78_payload_cli.py", "payload_store_line"): (1, ADVICE),
    ("80_remote.py", "_place"): (1, FALLBACK),
    ("81_placement.py", "probe_link"): (3, ADVICE),
    ("81_placement.py", "sweep_probe_debris"): (2, CLEANUP),
}


def _speaks(handler: ast.ExceptHandler) -> bool:
    for node in ast.walk(handler):
        if isinstance(node, ast.Raise):
            return True
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if any(word in name.lower() for word in _SPEAKS):
                return True
    # A handler that uses the exception value keeps it for whoever reports it.
    return bool(handler.name) and any(
        isinstance(x, ast.Name) and x.id == handler.name for s in handler.body for x in ast.walk(s)
    )


def _broad(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return True
    names = [getattr(n, "id", getattr(n, "attr", "")) for n in ast.walk(handler.type)]
    return any(n in ("Exception", "BaseException") for n in names)


def quiet_handlers() -> dict[tuple[str, str], int]:
    files = [p for p in (_ROOT / "git_remote_seafile").glob("*.py") if p.name != "snapshot_tool.py"]
    files += list((_ROOT / "tools" / "_snapshot").glob("*.py"))
    found: dict[tuple[str, str], int] = {}
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        functions = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and _broad(node) and not _speaks(node):
                owner = max(
                    (f for f in functions if f.lineno <= node.lineno <= (f.end_lineno or f.lineno)),
                    key=lambda f: f.lineno, default=None,
                )
                key = (path.name, owner.name if owner else "<module>")
                found[key] = found.get(key, 0) + 1
    return found


class NoNewSilentFailureTests(unittest.TestCase):
    def test_every_quiet_handler_has_a_reason(self):
        found = quiet_handlers()
        listed = {key: count for key, (count, _) in REVIEWED.items()}
        unlisted = {k: v for k, v in found.items() if v > listed.get(k, 0)}
        gone = {k: v for k, v in listed.items() if v > found.get(k, 0)}
        self.assertEqual(
            unlisted, {},
            "an except that says nothing: report the failure (AGENTS.md), or list it with why not",
        )
        self.assertEqual(gone, {}, "listed handlers that are no longer there: shrink the list")


def _helper() -> RemoteHelper:
    helper = RemoteHelper("origin", "seafile://lib/repo", client=MagicMock())
    helper._repo_id = "repo1"
    return helper


class FailuresThatUsedToBeSilentTests(unittest.TestCase):
    def _protocol(self, lines: str) -> tuple[str, str]:
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdin", io.StringIO(lines)), patch("sys.stdout", out), patch("sys.stderr", err):
            _helper().run()
        return out.getvalue(), err.getvalue()

    def test_a_shallow_or_partial_clone_request_is_reported_once(self):
        out, err = self._protocol("option depth 1\noption filter blob:none\noption filter blob:none\n")
        self.assertEqual(out.split(), ["unsupported"] * 3)
        self.assertIn("--depth is ignored", err)
        self.assertEqual(err.count("--filter is ignored"), 1)
        self.assertIn("remotes do not support this", err)

    def test_the_filter_note_says_how_to_stop_it_repeating(self):
        _, err = self._protocol("option filter blob:none\n")
        self.assertIn("git config --unset remote.origin.partialclonefilter", err)

    def test_a_termination_during_the_snapshot_subcommand_is_reported(self):
        err = io.StringIO()
        with patch("git_remote_seafile.snapshot_tool.main", side_effect=cli._Terminated(143)), \
                patch("sys.argv", ["git-remote-seafile", "snapshot"]), patch("sys.stderr", err), \
                self.assertRaises(SystemExit):
            cli.main()
        self.assertIn("stopped by a termination signal", err.getvalue())

    def test_an_option_nobody_asked_for_stays_quiet(self):
        _, err = self._protocol("option deepen-relative false\noption followtags true\noption cloning true\n")
        self.assertEqual(err, "")

    def test_an_exception_without_text_still_gives_a_reason(self):
        out = io.StringIO()
        with patch("sys.stdout", out):
            _proto_error("refs/heads/main", TimeoutError())
        self.assertEqual(out.getvalue(), "error refs/heads/main TimeoutError (no further detail)\n")

    def test_a_deletion_that_cannot_be_read_back_is_reported(self):
        helper = _helper()
        helper.client.get_file_text.side_effect = OSError("gateway")
        err = io.StringIO()
        with patch("sys.stderr", err):
            self.assertFalse(helper._still_there("/repo/refs/heads/x", "abc"))
        self.assertIn("could not be read back after deleting it (gateway)", err.getvalue())

    def _release(self, delete, listed) -> str:
        client = MagicMock()
        lock = RemoteLock(client, "repo1", "/repo", lease=60)
        lock.acquired, lock._nonce = True, "abc123"
        client.delete_entry.side_effect = delete
        client.list_dir.return_value = [{"name": f"{lock._nonce}.json"}] if listed else []
        err = io.StringIO()
        with patch("sys.stderr", err):
            lock.release()
        return err.getvalue()

    def test_a_lock_ticket_that_could_not_be_removed_is_reported(self):
        for delete in (OSError("gateway"), lambda *a: False):
            said = self._release(delete, listed=True)
            self.assertIn("could not remove this run's lock file", said)
            self.assertIn("unlock --force", said)

    def test_a_ticket_that_is_already_gone_is_not_reported(self):
        self.assertEqual(self._release(lambda *a: False, listed=False), "")

    def test_a_repair_that_found_no_refs_does_not_say_all_is_well(self):
        out, err = io.StringIO(), io.StringIO()
        result = {"status": "clean", "refs": 0, "packs": 0}
        with patch.object(cli, "RemoteHelper"), patch("git_remote_seafile.config.RemoteConfig.load"), \
                patch("git_remote_seafile.repair.repair_remote", return_value=result), \
                patch("sys.stdout", out), patch("sys.stderr", err):
            code = cli._cmd_repair(["seafile://lib/mistyped"])
        self.assertEqual(code, 1, out.getvalue())
        self.assertIn("there is no branch or tag at this URL", err.getvalue())

    def test_a_restart_into_utf8_mode_that_fails_is_said(self):
        err = io.StringIO()
        with patch.object(cli.os, "name", "posix"), patch.object(cli.sys, "getfilesystemencoding", return_value="ascii"), \
                patch.object(cli.os, "execve", side_effect=OSError("no exec")), patch("sys.stderr", err), \
                patch.dict(cli.os.environ, {}, clear=False):
            cli.os.environ.pop("GRS_UTF8_RESTART", None)
            cli._restart_in_utf8_mode_if_needed(["origin", "seafile://lib/repo"])
        self.assertIn("could not restart in UTF-8 mode", err.getvalue())

    def test_a_latin_1_locale_restarts_too(self):
        with patch.object(cli.os, "name", "posix"), patch.object(cli.sys, "getfilesystemencoding", return_value="iso8859-1"), \
                patch.object(cli.os, "execve") as again, patch.dict(cli.os.environ, {}, clear=False):
            cli.os.environ.pop("GRS_UTF8_RESTART", None)
            cli._restart_in_utf8_mode_if_needed(["origin", "seafile://lib/repo"])
        again.assert_called_once()

    def test_no_second_restart_and_it_is_said_when_the_first_changed_nothing(self):
        err = io.StringIO()
        with patch.object(cli.os, "name", "posix"), patch.object(cli.sys, "getfilesystemencoding", return_value="ascii"), \
                patch.object(cli.os, "execve") as again, patch("sys.stderr", err), \
                patch.dict(cli.os.environ, {"GRS_UTF8_RESTART": ""}):
            cli._restart_in_utf8_mode_if_needed(["origin", "seafile://lib/repo"])
        again.assert_not_called()
        self.assertIn("UTF-8 mode could not be switched on", err.getvalue())

    def test_a_command_without_a_seafile_url_does_not_restart(self):
        with patch.object(cli.os, "name", "posix"), patch.object(cli.sys, "getfilesystemencoding", return_value="ascii"), \
                patch.object(cli.os, "execve") as again, patch.dict(cli.os.environ, {}, clear=False):
            cli.os.environ.pop("GRS_UTF8_RESTART", None)
            cli._restart_in_utf8_mode_if_needed(["version"])
        again.assert_not_called()

    def test_no_restart_where_names_can_be_encoded(self):
        with patch.object(cli.sys, "getfilesystemencoding", return_value="utf-8"), \
                patch.object(cli.os, "execve") as again:
            cli._restart_in_utf8_mode_if_needed(["origin", "seafile://lib/repo"])
        again.assert_not_called()

    def test_a_failing_object_query_is_reported(self):
        err = io.StringIO()
        with patch.object(git_util.subprocess, "Popen", side_effect=OSError("no git")), \
                patch("sys.stderr", err):
            self.assertEqual(git_util.filter_existing_objects(["a" * 40]), [])
        self.assertIn("could not be run", err.getvalue())

    def test_a_termination_signal_is_reported(self):
        err = io.StringIO()
        with patch.object(cli, "_main", side_effect=cli._Terminated(143)), patch("sys.stderr", err), \
                self.assertRaises(SystemExit):
            cli.main()
        self.assertIn("stopped by a termination signal", err.getvalue())

    def test_an_unreadable_seafile_ini_is_reported(self):
        err = io.StringIO()
        with patch.object(seafile_paths.Path, "is_file", return_value=True), \
                patch.object(seafile_paths.Path, "read_text", side_effect=PermissionError("denied")), \
                patch("sys.stderr", err):
            seafile_paths.get_seafile_data_dirs()
        self.assertIn("may be missed by the safety check", err.getvalue())


if __name__ == "__main__":
    unittest.main()
