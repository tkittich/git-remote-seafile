"""Failures are never silent (AGENTS.md, Conventions).

A broad ``except`` that neither raises, uses the exception, nor writes anything can hide a failure
from the person it happened to.  Each one is listed here with why nobody needs to know.  A new one, or
a second one in a listed function, fails this test: say what went wrong, or add the reason.
"""

from __future__ import annotations

import ast
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from git_remote_seafile import cli, git_util, seafile_paths, utf8_mode
from git_remote_seafile.blob import names, overlay_cli, overlay_session
from git_remote_seafile.helper import RemoteHelper, _proto_error
from git_remote_seafile.snapshot import cli as snapshot_cli

_ROOT = Path(__file__).resolve().parent.parent
_SPEAKS = ("write", "print", "warn", "error", "note", "say", "fail", "die", "info", "log", "partial", "verdict")

SAFER = "the fallback is the cautious answer, and the step that acts on it reports"
ADVICE = "only an optional hint or status line is lost; the command's own result is unaffected"
CLEANUP = "removing a leftover that harms nothing if it stays"
COSMETIC = "progress display or console set-up; no data or result depends on it"
FALLBACK = "another way of getting the same thing is tried next, and that one reports"
REPORTED = "the caller turns this answer into its own message"

# (file, function): (number of quiet handlers, reason)
REVIEWED: dict[tuple[str, str], tuple[int, str]] = {
    ("upgrade2.py", "quota_short"): (1, ADVICE),
    ("cli.py", "_cmd_lfs_transfer"): (1, FALLBACK),
    ("cli.py", "_cmd_login"): (1, FALLBACK),
    ("cli.py", "_git_is_talking"): (1, "not git: the subcommand runs, or the word is refused, and either prints"),
    ("cli.py", "_a_program_is_talking"): (1, "not git: the subcommand runs, or the word is refused, and either prints"),
    ("cli.py", "_main"): (3, COSMETIC),
    ("client.py", "__init__"): (1, FALLBACK),
    ("client_credentials.py", "_account_row"): (1, FALLBACK),
    ("client.py", "_body_sample"): (1, ADVICE),
    ("client_credentials.py", "_credentials_from_config_file"): (1, ADVICE),
    ("client.py", "_record_server_date_header"): (1, "the lock says so when no reply carried a time"),
    ("client_base.py", "_transfer_authority"): (1, SAFER),
    ("client.py", "_upload"): (1, COSMETIC),
    ("client.py", "_wrong_stored_size"): (1, "the stored size is listed and checked by the caller"),
    ("client.py", "chunk_progress"): (1, COSMETIC),
    ("client.py", "download_file_to"): (2, COSMETIC),
    ("client.py", "get_file_bytes"): (1, CLEANUP),
    ("client.py", "is_listed_file"): (1, "one retry; the second failure is raised"),
    ("client.py", "read"): (1, COSMETIC),
    ("scratch.py", "fetch_and_verify_pack_pair"): (2, CLEANUP),
    ("git_util.py", "_repo_git"): (1, FALLBACK),
    ("git_util.py", "create_packfile"): (1, FALLBACK),
    ("git_util.py", "filter_existing_objects"): (1, FALLBACK),
    ("git_util.py", "install_packfile"): (1, FALLBACK),
    ("git_util.py", "objects_may_be_incomplete"): (1, SAFER),
    ("git_util.py", "sweep_stale_scratch"): (1, CLEANUP),
    ("helper.py", "_notice_due"): (2, "a notice is shown again rather than not at all"),
    ("helper.py", "_objects_present"): (1, SAFER),
    ("helper.py", "_warn_without_history"): (1, ADVICE),
    ("helper.py", "cmd_fetch"): (1, FALLBACK),
    ("lfs.py", "__init__"): (1, FALLBACK),
    ("lfs.py", "_drop_part"): (1, CLEANUP),
    ("snapshot/payload_guards.py", "_read_json_marker"): (1, ADVICE),
    ("snapshot/payload_guards.py", "_write_json_marker"): (1, REPORTED),
    ("snapshot/payload_guards.py", "change_time_ns"): (1, FALLBACK),
    ("snapshot/payload_guards.py", "quota_note"): (1, ADVICE),
    ("snapshot/payload_guards.py", "tool_version"): (1, ADVICE),
    ("snapshot/payload_upload.py", "one"): (1, CLEANUP),
    ("snapshot/payload_cli.py", "payload_store_line"): (1, ADVICE),
    ("snapshot/remote_ops.py", "_place"): (1, FALLBACK),
    ("snapshot/placement.py", "probe_link"): (3, ADVICE),
    ("snapshot/placement.py", "sweep_probe_debris"): (2, CLEANUP),
    ("servertest.py", "_write_once_probe"): (1, CLEANUP),
    ("client_files.py", "rename_entry_result"): (2, "the rename is applied; only the name it landed under is unknown, which the caller handles"),
    ("blob/opening.py", "quota_warning"): (1, ADVICE),
    ("blob/cli_common.py", "_quota_full"): (1, ADVICE),
    ("blob/cli_status.py", "_store_status"): (1, ADVICE),
    ("blob/hashcache.py", "hash_all"): (1, FALLBACK),
    ("blob/overlay_cli.py", "_libraries_here"): (1, ADVICE),
    ("blob/store.py", "_drop"): (1, CLEANUP),
}


def _speaks(handler: ast.ExceptHandler) -> bool:
    for node in ast.walk(handler):
        if isinstance(node, ast.Raise):
            return True
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if isinstance(func, ast.Attribute) and name in ("note", "say") and isinstance(func.value, ast.Name) and func.value.id in ("report", "out"):
                continue          # a Note or a plain line on the report does not make the command fail: a failure that is only said so passes as success (review of the report design, F8)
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
    package = _ROOT / "git_remote_seafile"
    files = sorted(package.rglob("*.py"))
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
                key = (path.relative_to(package).as_posix(), owner.name if owner else "<module>")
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
        with patch("git_remote_seafile.snapshot.cli.main", side_effect=cli._Terminated(143)), \
                patch("sys.argv", ["git-remote-seafile", "snapshot"]), patch("sys.stderr", err), \
                self.assertRaises(SystemExit):
            cli.main()
        self.assertIn("stopped by a termination signal", err.getvalue())

    def test_an_option_nobody_asked_for_stays_quiet(self):
        _, err = self._protocol("option deepen-relative false\noption followtags true\noption cloning true\n")
        self.assertEqual(err, "")

    def test_the_advice_about_a_filter_needs_a_remote_of_that_name(self):
        """W774: git gives the typed address for the name of a remote that is none; it was printed, password and all, in a command that cannot work."""
        err = io.StringIO()
        with patch("sys.stderr", err):
            helper = _helper()
            helper.remote_name = "seafile://http://me:s3cret@h.example/lib/x"
            helper._say_ignored("filter")
        self.assertIn("do not support this", err.getvalue())
        self.assertNotIn("s3cret", err.getvalue())
        self.assertNotIn("git config", err.getvalue())

    def test_an_exception_without_text_still_gives_a_reason(self):
        out = io.StringIO()
        with patch("sys.stdout", out):
            _proto_error("refs/heads/main", TimeoutError())
        self.assertEqual(out.getvalue(), "error refs/heads/main TimeoutError (no further detail)\n")


    def test_a_restart_into_utf8_mode_that_fails_is_said(self):
        err = io.StringIO()
        with patch.object(utf8_mode.os, "name", "posix"), patch.object(utf8_mode.sys, "getfilesystemencoding", return_value="ascii"), \
                patch.object(utf8_mode.os, "execve", side_effect=OSError("no exec")), patch("sys.stderr", err), \
                patch.dict(utf8_mode.os.environ, {}, clear=False):
            utf8_mode.os.environ.pop("GRS_UTF8_RESTART", None)
            utf8_mode.restart_if_needed(refuse=False)
        self.assertIn("could not restart in UTF-8 mode", err.getvalue())

    def test_a_restart_that_did_not_bring_utf8_mode_is_said(self):
        err = io.StringIO()
        with patch.object(utf8_mode.sys, "getfilesystemencoding", return_value="ascii"), patch("sys.stderr", err), \
                patch.dict(utf8_mode.os.environ, {"GRS_UTF8_RESTART": ""}, clear=False):
            utf8_mode.restart_if_needed(refuse=False)
        self.assertIn("UTF-8 mode could not be switched on; a branch or tag with non-ASCII characters cannot be pushed in this locale", err.getvalue())

    def test_no_restart_where_names_can_be_encoded(self):
        with patch.object(utf8_mode.sys, "getfilesystemencoding", return_value="utf-8"), \
                patch.object(utf8_mode.os, "execve") as again:
            utf8_mode.restart_if_needed(refuse=False)
        again.assert_not_called()

    def test_a_command_that_stores_files_is_refused_without_it(self):
        """W768: a snapshot in a Latin-1 locale left files out with exit 0."""
        err = io.StringIO()
        with patch.object(utf8_mode.sys, "getfilesystemencoding", return_value="iso8859-1"), patch("sys.stderr", err), \
                patch.dict(utf8_mode.os.environ, {"GRS_UTF8_RESTART": ""}, clear=False), self.assertRaises(SystemExit) as stop:
            utf8_mode.restart_if_needed(refuse=True)
        self.assertEqual(stop.exception.code, 1)
        self.assertIn("would be left out or stored under another name, so nothing was done", err.getvalue())

    def test_every_command_asks_for_it_first(self):
        for main, argv, refuse in ((cli.main, ["git-remote-seafile", "snapshot"], True), (cli.main, ["git-remote-seafile", "doctor"], False), (snapshot_cli.main, ["sfsnap"], True), (overlay_cli.main, ["sfblob"], True)):
            with self.subTest(argv=argv), patch.object(utf8_mode.sys, "argv", argv), patch.object(utf8_mode, "restart_if_needed", side_effect=SystemExit(7)) as asked:
                with self.assertRaises(SystemExit):
                    main()
                asked.assert_called_once_with(refuse=refuse)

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


class StateFilesThatCannotBeReadAreNotEmpty(unittest.TestCase):
    """sfblob's own files: read as empty, the next save writes over what was there."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)

    def test_a_damaged_list_of_roots(self):
        path = self.root / "roots.json"
        self.assertEqual(names.Roots(path).load(), {})
        for damaged in (b"{", b"[]"):
            path.write_bytes(damaged)
            with self.assertRaises(names.NamesError):
                names.Roots(path).add("work", str(self.root))
            self.assertEqual(path.read_bytes(), damaged)

    def test_a_damaged_list_of_stores(self):
        machine = MagicMock(config_dir=self.root)
        self.assertEqual(overlay_session.load_config(machine)["stores"], {})
        for damaged in (b"{", b"{}"):
            (self.root / overlay_session.CONFIG_FILE).write_bytes(damaged)
            with self.assertRaises(overlay_session.Refusal):
                overlay_session.load_config(machine)

    def test_a_root_marker_that_cannot_be_read(self):
        (self.root / names.MARKER).write_text(names.marker_text("work"), encoding="utf-8")
        with patch.object(Path, "read_text", side_effect=PermissionError(13, "denied")):
            with self.assertRaises(names.NamesError):
                names.default_reader(self.root)
            with self.assertRaises(names.NamesError), patch.object(Path, "write_text") as written:
                names.write_marker(str(self.root), "other")
            written.assert_not_called()


class ASuccessThatOnlyNotesIsQuiet(unittest.TestCase):
    """A failure turned into a Note on the report exits 0: it is not speaking about a failure (review of the report design, F8)."""

    def handler(self, body: str) -> ast.ExceptHandler:
        tree = ast.parse(f"try:\n    work()\nexcept Exception:\n    {body}\n")
        return tree.body[0].handlers[0]  # type: ignore[attr-defined]

    def test_a_note_or_a_plain_line_on_the_report_does_not_count(self):
        for body in ("report.note('it failed')", "report.say('it failed')", "out.note('it failed')"):
            with self.subTest(body):
                self.assertFalse(_speaks(self.handler(body)))

    def test_an_error_a_warning_a_partial_failure_a_verdict_a_raise_or_a_print_does(self):
        for body in ("report.error('x')", "report.warn('x')", "report.partial('x')", "report.verdict('x', ok=False)", "raise", "print('x')"):
            with self.subTest(body):
                self.assertTrue(_speaks(self.handler(body)))


if __name__ == "__main__":
    unittest.main()
