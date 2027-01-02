"""test_cli.py - Unit tests for CLI entry points and subcommands."""

from __future__ import annotations

import io
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from git_remote_seafile.cli import _COMMANDS, main, print_command_help
from git_remote_seafile.client import SeafileAuthError



_SERVER_TEST = None


def setUpModule():
    """The doctor's write-once probe is tested in test_servertest; these tests drive `doctor` with a mock client that stores nothing."""
    global _SERVER_TEST
    import unittest.mock
    _SERVER_TEST = unittest.mock.patch("git_remote_seafile.servertest.write_once_problem", return_value=None)
    _SERVER_TEST.start()


def tearDownModule():
    _SERVER_TEST.stop()


class TestDoctor(unittest.TestCase):
    def _run(self, url=None, landed=b"git-seafile doctor", listing=(), **overrides):
        client = MagicMock()
        client.list_dir.return_value = list(listing)
        client.list_dir_checked.return_value = list(listing)
        client.server_url = "https://s.example"
        client.session.get.return_value = MagicMock(status_code=200, json=lambda: {"email": "me@x"})
        client.get_file_bytes.return_value = landed
        client.delete_entry.return_value = True
        helper = MagicMock(client=client, library_name="lib", repo_path="/git-repo",
                           repo_id="rid", path_defaulted=True)
        for k, v in overrides.items():
            setattr(helper, k, v)
        argv = ["git-remote-seafile", "doctor"] + ([url] if url else [])
        out = io.StringIO()
        with patch.object(sys, "argv", argv), patch("sys.stdout", out),              patch("git_remote_seafile.cli.SeafileClient", return_value=client),              patch("git_remote_seafile.cli.RemoteHelper", return_value=helper),              patch("git_remote_seafile.cli.get_local_work_tree", return_value=None),              patch("git_remote_seafile.cli.discover_local_synced_libraries", return_value=[]),              patch("git_remote_seafile.cli.check_preflight_safety", return_value=[]):
            code = main()
        return code, out.getvalue(), client

    def test_login_only(self):
        code, out, _ = self._run()
        self.assertEqual(code, 0)
        self.assertIn("logged in to https://s.example as me@x", out)

    def test_full_run_interprets_the_url_and_probes_a_write(self):
        code, out, client = self._run("seafile://lib")
        self.assertEqual(code, 0, out)
        self.assertIn("library 'lib', path '/git-repo'", out)
        self.assertIn("no path was given", out)
        self.assertIn("can write and delete", out)
        client.upload_file.assert_called_once()
        client.delete_entry.assert_called_once()

    def test_an_account_answer_that_is_not_an_object_fails_without_a_traceback(self):
        """A 200 carrying a JSON array (or no JSON) is a proxy or a login page;
        it killed the first step of ``doctor`` with an AttributeError."""
        def not_json():
            raise ValueError("no json")

        for body in (lambda: ["not", "an", "object"], not_json):
            client = MagicMock()
            client.server_url = "https://s.example"
            client.session.get.return_value = MagicMock(status_code=200, json=body)
            out = io.StringIO()
            with patch.object(sys, "argv", ["git-remote-seafile", "doctor"]), \
                    patch("sys.stdout", out), \
                    patch("git_remote_seafile.cli.SeafileClient", return_value=client):
                code = main()
            self.assertEqual(code, 1, out.getvalue())
            self.assertIn("[FAIL]", out.getvalue())
            self.assertIn("not a Seafile account object", out.getvalue())

    def test_conflict_copies_under_the_repository_fail_the_check_and_name_the_fix(self):
        """A copy under refs/ blocks gc for good; nothing found it before (ROADMAP S14)."""
        copy = "main (SFConflict me 2026-10-12-10-00-00)"
        code, out, _ = self._run("seafile://lib/x", listing=[{"name": copy, "type": "file"}])
        self.assertEqual(code, 1, out)
        self.assertIn("[FAIL] 1 Seafile conflict copy(ies) under /git-repo", out)
        self.assertIn(copy, out)
        self.assertIn("Hint: keep the file that holds", out)
        self.assertNotIn("Next:", out)

    def test_a_walk_that_stopped_at_its_limit_is_not_reported_as_ok(self):
        """REVIEW.af9e9e1 T4.2: a check that did not finish cannot print a green line."""
        with patch("git_remote_seafile.cli.find_conflict_copies", return_value=([], True)):
            code, out, _ = self._run("seafile://lib/x")
        self.assertEqual(code, 0, out)
        self.assertIn("Warning: stopped after listing 5000 directories", out)
        self.assertNotIn("no Seafile conflict copies", out)
        self.assertIn("Next:", out)

    def test_a_clean_repository_passes_the_conflict_check(self):
        code, out, _ = self._run("seafile://lib/x", listing=[{"name": "main", "type": "file"}])
        self.assertEqual(code, 0, out)
        self.assertIn("no Seafile conflict copies under /git-repo", out)

    def test_a_probe_that_does_not_round_trip_fails(self):
        code, out, _ = self._run("seafile://lib/x", landed=b"something else")
        self.assertEqual(code, 1)
        self.assertIn("[FAIL] write probe", out)


class TestAnOptionTheCommandDoesNotHaveIsRefused(unittest.TestCase):
    """fable-B6 (review dfd2269): ``repair <url> --dryrun`` ran the real repair and
    ``gc <url> --tial`` the full pruning compaction, each exiting 0."""

    def _main(self, *argv):
        err = io.StringIO()
        with patch.object(sys, "argv", ["git-remote-seafile", *argv]), patch("sys.stderr", err),                 patch("git_remote_seafile.cli._cmd_repair") as repair,                 patch.dict("git_remote_seafile.cli._HANDLERS", {"repair": lambda rest: repair(rest) or 0}, clear=False):
            code = main()
        return code, err.getvalue(), repair

    def test_a_misspelt_option_stops_before_anything_runs(self):
        code, err, repair = self._main("repair", "seafile://lib/x", "--dryrun")
        self.assertEqual(code, 2)
        self.assertIn("no such option '--dryrun' for", err)
        repair.assert_not_called()

    def test_the_options_the_command_lists_still_pass(self):
        from git_remote_seafile.cli import _unknown_option

        self.assertIsNone(_unknown_option("repair", ["seafile://lib/x", "--dry-run"]))
        self.assertIsNone(_unknown_option("gc", ["seafile://lib/x", "--full"]))
        self.assertIsNone(_unknown_option("upgrade", ["seafile://lib/x", "--yes"]))
        self.assertEqual(_unknown_option("gc", ["seafile://lib/x", "--ful"]), "--ful")
        self.assertEqual(_unknown_option("upgrade", ["seafile://lib/x", "--ues"]), "--ues")


class TestAWordTheCommandDoesNotTakeIsRefused(unittest.TestCase):
    """Scan V9: ``doctor url1 url2`` looked at url1 only and exited 0."""

    def test_a_second_url_stops_before_anything_runs(self):
        err = io.StringIO()
        with patch.object(sys, "argv", ["git-remote-seafile", "doctor", "seafile://lib/a", "seafile://lib/b"]), patch("sys.stderr", err), \
                patch.dict("git_remote_seafile.cli._HANDLERS", {"doctor": lambda rest: 0}, clear=False):
            code = main()
        self.assertEqual(code, 2)
        self.assertIn("command takes no 'seafile://lib/b'", err.getvalue())

    def test_a_url_git_lfs_split_at_a_space_still_gets_the_advice_that_fixes_it(self):
        err = io.StringIO()
        with patch.object(sys, "argv", ["git-remote-seafile", "lfs-transfer", "seafile://lib/My", "Docs"]), patch("sys.stderr", err):
            code = main()
        self.assertNotEqual(code, 0)
        self.assertIn("more than one URL", err.getvalue())

    def test_every_command_says_how_many_words_it_takes(self):
        from git_remote_seafile import cli

        self.assertEqual(sorted(cli._MOST_WORDS), sorted(set(cli._HANDLERS) - {"snapshot", "lfs-transfer"}))
        self.assertIsNone(cli._extra_word("doctor", ["seafile://lib/a", "--set-history", "30"]))
        self.assertIsNone(cli._extra_word("login", ["https://host", "--user", "me@example.com"]))
        self.assertEqual(cli._extra_word("version", ["extra"]), "extra")
        self.assertIsNone(cli._extra_word("set-head", ["seafile://lib/a", "main"]))


class TestCtrlCIsNotATraceback(unittest.TestCase):
    """fable-B8 (review dfd2269): an interrupt left ``cli.main`` as a traceback."""

    def test_an_interrupt_ends_with_a_line_and_exit_130(self):
        err = io.StringIO()
        with patch("git_remote_seafile.cli._main", side_effect=KeyboardInterrupt), patch("sys.stderr", err):
            self.assertEqual(main(), 130)
        self.assertIn("Error: interrupted: the run was stopped", err.getvalue())


class TestTerminationUnwinds(unittest.TestCase):
    def test_sigterm_runs_finally_blocks_so_a_lock_ticket_is_released(self):
        """A bare SIGTERM skipped ``RemoteLock.__exit__`` and left the ticket on
        the server for a full lease; it must unwind like an exception."""
        import signal

        from git_remote_seafile.cli import _unwind_on_termination

        saved = {n: signal.getsignal(n) for n in (signal.SIGTERM,)}
        try:
            _unwind_on_termination()
            released = []
            with self.assertRaises(SystemExit) as ctx:
                try:
                    signal.raise_signal(signal.SIGTERM)
                finally:
                    released.append("ticket deleted")
            self.assertEqual(released, ["ticket deleted"])
            self.assertEqual(ctx.exception.code, 128 + int(signal.SIGTERM))
        finally:
            for number, handler in saved.items():
                signal.signal(number, handler)

    def test_main_installs_the_handler_before_anything_else(self):
        import signal

        before = signal.getsignal(signal.SIGTERM)
        try:
            with patch.object(sys, "argv", ["git-remote-seafile", "--version"]),                     patch("sys.stdout", new_callable=io.StringIO):
                main()
            self.assertNotEqual(signal.getsignal(signal.SIGTERM), before)
        finally:
            signal.signal(signal.SIGTERM, before)




class TestStderrEncoding(unittest.TestCase):
    def test_main_makes_stderr_utf8_with_replacement(self):
        fake_err = MagicMock()
        with patch.object(sys, "argv", ["git-remote-seafile", "version"]),              patch("sys.stdout", new_callable=io.StringIO), patch("sys.stderr", fake_err):
            main()
        fake_err.reconfigure.assert_called_with(encoding="utf-8", errors="replace")


class TestCLIBasics(unittest.TestCase):
    def test_help(self):
        with patch.object(sys, "argv", ["git-remote-seafile"]):
            with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
                code = main()
                self.assertEqual(code, 0)
                self.assertIn("git-remote-seafile - Git remote helper", mock_out.getvalue())

        for arg in ["-h", "--help", "help"]:
            with patch.object(sys, "argv", ["git-remote-seafile", arg]):
                with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
                    code = main()
                    self.assertEqual(code, 0)
                    self.assertIn("Commands:", mock_out.getvalue())

    def test_version(self):
        for arg in ["-v", "--version", "version"]:
            with patch.object(sys, "argv", ["git-remote-seafile", arg]):
                with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
                    code = main()
                    self.assertEqual(code, 0)
                    self.assertRegex(mock_out.getvalue(), r"^git-remote-seafile \d")


class TestCLICommandHelp(unittest.TestCase):
    """D17: `--help` worked only with no subcommand, and the options existed
    nowhere but the strings that happened to print on a usage error."""

    def _run(self, argv: list[str]) -> tuple[int, str]:
        with patch.object(sys, "argv", ["git-remote-seafile", *argv]):
            with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
                code = main()
        return code, mock_out.getvalue()

    def test_every_subcommand_has_its_own_help(self):
        for name, usage, _, _ in _COMMANDS:
            with self.subTest(command=name):
                code, output = self._run([name, "--help"])
                self.assertEqual(code, 0)
                if name == "snapshot":
                    # The snapshot tool renders its own (much longer) help.
                    self.assertIn("--no-payload", output)
                    continue
                self.assertTrue(
                    output.startswith(f"Usage: {usage}\n"),
                    f"{name} --help printed {output!r}",
                )

    def test_the_listing_and_the_command_help_agree(self):
        """Both render from _COMMANDS, so the usage line cannot drift."""
        for name, usage, _, _ in _COMMANDS:
            with self.subTest(command=name):
                with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
                    print_command_help(name)
                self.assertTrue(mock_out.getvalue().startswith(f"Usage: {usage}\n"))

    def test_the_help_flags_are_documented(self):
        _, listing = self._run([])
        self.assertIn("--full", listing)
        self.assertIn("--yes", listing)
        self.assertIn("--accept-rollback", listing)

        _, gc_help = self._run(["gc", "--help"])
        self.assertIn("--full", gc_help)

        _, upgrade_help = self._run(["upgrade", "--help"])
        self.assertIn("--yes", upgrade_help)

    def test_subcommand_help_never_reaches_the_network(self):
        with patch("git_remote_seafile.cli.RemoteHelper") as mock_helper_cls:
            code, _ = self._run(["gc", "--help"])
        self.assertEqual(code, 0)
        mock_helper_cls.assert_not_called()


class TestCLIFlagPlacement(unittest.TestCase):
    """D14: an option written before the URL was read as the URL.

    `unlock --force seafile://host/lib` reported "library not found:
    '--force'", and `gc --min-packs 3 seafile://host/lib` reported
    "library not found: '--min-packs'".
    """






class TestDoctorChecksTheLogin(unittest.TestCase):
    def _run(self, client):
        out = io.StringIO()
        with patch("git_remote_seafile.cli.SeafileClient", **client), \
                patch.object(sys, "argv", ["git-remote-seafile", "doctor"]), patch("sys.stdout", out):
            code = main()
        return code, out.getvalue()

    def _answering(self, status, body=None):
        client = MagicMock(server_url="https://seafile.example.com")
        answer = MagicMock(status_code=status)
        answer.json.return_value = body
        client.session.get.return_value = answer
        return {"return_value": client}

    def test_a_good_login_names_the_account(self):
        code, out = self._run(self._answering(200, {"email": "dev@example.com"}))
        self.assertEqual(code, 0, out)
        self.assertIn("logged in to https://seafile.example.com as dev@example.com", out)

    def test_an_answer_that_names_no_account_is_an_error(self):
        # A proxy or captive portal can answer 200 with some JSON; only an
        # account object (it always carries the email) means "authenticated".
        for body in (["not", "an", "object"], {}, {"detail": "please sign in"}, {"email": ""}, {"email": None}, {"email": 7}):
            code, out = self._run(self._answering(200, body))
            self.assertEqual(code, 1, body)
            self.assertNotIn("logged in to", out, body)
            self.assertIn("not a Seafile account object", out, body)

    def test_a_rejected_token_and_a_network_error_fail(self):
        code, out = self._run(self._answering(401))
        self.assertEqual(code, 1)
        self.assertIn("rejected the token (HTTP 401)", out)
        for busy in (429, 500, 502, 503):          # says nothing about the token
            code, out = self._run(self._answering(busy))
            self.assertEqual(code, 1)
            self.assertIn("busy or not working", out)
            self.assertNotIn("login'", out)
        code, out = self._run({"side_effect": RuntimeError("Network error")})
        self.assertEqual(code, 1)
        self.assertIn("no usable login: Network error", out)

    def test_with_no_url_the_settings_that_differ_are_shown(self):
        rows = [(MagicMock(key="seafile.autogc", meaning="merge packs"), "false", "git config"),
                (MagicMock(key="seafile.locklease", meaning="lease"), "60", "default")]
        with patch("git_remote_seafile.settings_report.effective_settings", return_value=rows), \
                patch("git_remote_seafile.settings_report.learned_pack_caps", return_value=[]):
            code, out = self._run(self._answering(200, {"email": "dev@example.com"}))
        self.assertEqual(code, 0, out)
        self.assertIn("seafile.autogc", out)
        self.assertNotIn("seafile.locklease", out)

    def test_the_commands_doctor_took_over_say_so(self):
        for command in ("check-auth", "config", "test", "check-safety"):
            err = io.StringIO()
            with patch.object(sys, "argv", ["git-remote-seafile", command]), patch("sys.stderr", err):
                self.assertEqual(main(), 2, command)
            self.assertIn(f"{command} was removed in 0.12", err.getvalue())


class TestDesktopUrlOfALibraryTop(unittest.TestCase):
    @patch("git_remote_seafile.cli.SeafileClient")
    def test_desktop_url_of_a_library_top_folder_says_what_the_url_means(self, mock_client_cls):
        # The URL grammar cannot name a library itself: the id alone is read as the
        # library's default folder, a different place from the one pointed at.
        import sqlite3
        import tempfile
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        mock_client.server_url = "https://seafile.example.com"
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            (fake_home / "ccnet").mkdir()
            con = sqlite3.connect(str(fake_home / "ccnet" / "repo.db"))
            con.execute("CREATE TABLE RepoProperty (repo_id TEXT, key TEXT, value TEXT)")
            worktree_dir = fake_home / "Documents" / "myrepo"
            worktree_dir.mkdir(parents=True)
            con.execute("INSERT INTO RepoProperty VALUES ('r1', 'worktree', ?)", (str(worktree_dir),))
            con.commit()
            con.close()
            with patch("pathlib.Path.home", return_value=fake_home):
                with patch.object(sys, "argv", ["git-remote-seafile", "desktop-url", str(worktree_dir)]):
                    with patch("sys.stdout", new_callable=io.StringIO) as mock_out, \
                            patch("sys.stderr", new_callable=io.StringIO) as mock_err:
                        code = main()
        self.assertEqual(code, 0)
        self.assertEqual(mock_out.getvalue().strip(), "seafile://https://seafile.example.com/r1")
        self.assertIn("/git-repo", mock_err.getvalue())
        # this library records no server address, so the address is the default account's: said
        self.assertIn("records no server address", mock_err.getvalue())


class TestCLISetHeadAndLFSTransfer(unittest.TestCase):




    @patch("git_remote_seafile.cli.RemoteHelper")
    @patch("git_remote_seafile.lfs.LFSTransferAgent")
    def test_cli_lfs_transfer(self, mock_agent_cls, mock_helper_cls):
        mock_helper = MagicMock()
        mock_helper_cls.return_value = mock_helper
        mock_agent = MagicMock()
        mock_agent_cls.return_value = mock_agent

        with patch.object(sys, "argv", ["git-remote-seafile", "lfs-transfer", "seafile://code/repo"]):
            code = main()
            self.assertEqual(code, 0)
            mock_agent.run.assert_called_once()

    @patch("git_remote_seafile.cli.RemoteHelper")
    @patch("git_remote_seafile.lfs.LFSTransferAgent")
    def test_lfs_transfer_without_a_git_folder_falls_back_to_the_repository_folder_or_warns(
        self, mock_agent_cls, mock_helper_cls
    ):
        import tempfile

        mock_helper_cls.return_value = MagicMock()
        mock_agent_cls.return_value = MagicMock()
        with tempfile.TemporaryDirectory() as td:
            repo_git = Path(td) / "elsewhere" / ".git"
            repo_git.mkdir(parents=True)
            with patch("git_remote_seafile.git_util.get_git_dir", side_effect=RuntimeError("no git")), \
                    patch.dict(os.environ, {"GIT_DIR": str(repo_git)}), \
                    patch.object(sys, "argv", ["git-remote-seafile", "lfs-transfer", "seafile://code/repo"]):
                self.assertEqual(main(), 0)
            self.assertEqual(Path(mock_agent_cls.call_args.kwargs["git_dir"]).resolve(), repo_git.resolve())

            mock_agent_cls.reset_mock()
            env = {k: v for k, v in os.environ.items() if k != "GIT_DIR"}
            cwd = os.getcwd()
            try:
                os.chdir(td)                                     # a folder with no .git
                with patch("git_remote_seafile.git_util.get_git_dir", side_effect=RuntimeError("no git")), \
                        patch.dict(os.environ, env, clear=True), \
                        patch("sys.stderr", new_callable=io.StringIO) as err, \
                        patch.object(sys, "argv", ["git-remote-seafile", "lfs-transfer", "seafile://code/repo"]):
                    self.assertEqual(main(), 0)
            finally:
                os.chdir(cwd)
            self.assertIsNone(mock_agent_cls.call_args.kwargs["git_dir"])
            self.assertIn("found no git folder", err.getvalue())


class TestCLIUnknownCommand(unittest.TestCase):
    """A mistyped subcommand must not be handed to the remote-helper path.

    Git invokes the helper as ``git-remote-seafile <remote> <url>``, or with the
    URL alone.  The CLI treated *anything* it did not recognise as such a call,
    so ``git-remote-seafile chck-auth`` parsed "chck-auth" as the remote URL and
    failed with a baffling "library not found" or an authentication error --
    instead of simply saying the command does not exist.
    """

    @patch("git_remote_seafile.cli.RemoteHelper")
    def test_unknown_command_reports_usage_and_exits_2(self, mock_helper_cls):
        for typo in ("chck-auth", "verison", "lfs-transfe", "--bogus"):
            with self.subTest(arg=typo):
                mock_helper_cls.reset_mock()
                with patch.object(sys, "argv", ["git-remote-seafile", typo]):
                    with patch("sys.stdout", new_callable=io.StringIO) as out:
                        with patch("sys.stderr", new_callable=io.StringIO) as err:
                            code = main()
                self.assertEqual(code, 2, f"{typo}: expected exit 2, got {code}")
                self.assertIn("Commands:", out.getvalue(), f"{typo}: no help shown")
                self.assertIn(typo, err.getvalue(), f"{typo}: not named in the error")
                mock_helper_cls.assert_not_called()

    @patch("git_remote_seafile.cli.RemoteHelper")
    def test_invocation_without_a_seafile_url_is_not_a_helper_call(self, mock_helper_cls):
        # Two arguments, but neither is a seafile:// URL -- still a typo, not a
        # helper invocation.
        with patch.object(sys, "argv", ["git-remote-seafile", "origin", "not-a-seafile-url"]):
            with patch("sys.stdout", new_callable=io.StringIO) as out:
                with patch("sys.stderr", new_callable=io.StringIO):
                    code = main()
        self.assertEqual(code, 2)
        self.assertIn("Commands:", out.getvalue())
        mock_helper_cls.assert_not_called()


def _as_git_calls() -> io.TextIOWrapper:
    """git's first word on stdin: without it ``<word> <address>`` is a misspelt command, not git."""
    return io.TextIOWrapper(io.BufferedReader(io.BytesIO(b"capabilities\n")), encoding="utf-8")


class TestAnotherProgramThanGit(unittest.TestCase):
    """It may send another word first, or a word in pieces: only a misspelt command is refused (W432)."""

    @patch("git_remote_seafile.cli.RemoteHelper")
    def test_a_program_that_starts_with_another_word_or_in_pieces_is_served(self, mock_helper_cls):
        for said in (b"cap", b"list for-push\n", b"option verbosity 1\n"):
            stdin = io.TextIOWrapper(io.BufferedReader(io.BytesIO(said)), encoding="utf-8")
            with patch.object(sys, "argv", ["git-remote-seafile", "origin", "seafile://code/repo"]), patch("sys.stdin", stdin):
                self.assertEqual(main(), 0, said)


class TestCLIRemoteHelperInvocation(unittest.TestCase):
    @patch("git_remote_seafile.cli.RemoteHelper")
    def test_remote_helper_run(self, mock_helper_cls):
        mock_helper = MagicMock()
        mock_helper_cls.return_value = mock_helper

        with patch.object(sys, "argv", ["git-remote-seafile", "origin", "seafile://code/repo"]), patch("sys.stdin", _as_git_calls()):
            code = main()
            self.assertEqual(code, 0)
            mock_helper.run.assert_called_once()

    @patch("git_remote_seafile.cli.RemoteHelper")
    def test_remote_helper_fatal_error(self, mock_helper_cls):
        mock_helper = MagicMock()
        mock_helper_cls.return_value = mock_helper
        mock_helper.run.side_effect = RuntimeError("Fatal crash")

        with patch.object(sys, "argv", ["git-remote-seafile", "origin", "seafile://code/repo"]), patch("sys.stdin", _as_git_calls()):
            with patch("sys.stderr", new_callable=io.StringIO) as mock_err:
                code = main()
                self.assertEqual(code, 1)
                self.assertIn("git-remote-seafile fatal error: Fatal crash", mock_err.getvalue())


class TestCLIDesktopUrl(unittest.TestCase):
    def test_desktop_url_missing_arg(self):
        with patch.object(sys, "argv", ["git-remote-seafile", "desktop-url"]):
            with patch("sys.stderr", new_callable=io.StringIO) as mock_out:
                code = main()
                self.assertEqual(code, 2)
                self.assertIn("Usage:", mock_out.getvalue())

    @patch("git_remote_seafile.cli.SeafileClient")
    def test_desktop_url_matched_and_unmatched(self, mock_client_cls):
        import sqlite3
        import tempfile
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        mock_client.server_url = "https://seafile.example.com"

        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            ccnet_dir = fake_home / "ccnet"
            ccnet_dir.mkdir()
            rdb = ccnet_dir / "repo.db"

            con = sqlite3.connect(str(rdb))
            con.execute("CREATE TABLE RepoProperty (repo_id TEXT, key TEXT, value TEXT)")
            worktree_dir = fake_home / "Documents" / "myrepo"
            worktree_dir.mkdir(parents=True)
            con.execute("INSERT INTO RepoProperty VALUES ('r1', 'worktree', ?)", (str(worktree_dir),))
            con.commit()
            con.close()

            with patch("pathlib.Path.home", return_value=fake_home):
                # Matched.  The library segment is the *repo id* ('r1'), not the
                # worktree folder name ('myrepo'): the folder is user-named and
                # need not match the library on the server.
                with patch.object(sys, "argv", ["git-remote-seafile", "desktop-url", str(worktree_dir / "subdir")]):
                    with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
                        code = main()
                        self.assertEqual(code, 0)
                        self.assertIn("seafile://https://seafile.example.com/r1/subdir", mock_out.getvalue())

                # A server served under a path cannot be spelled in a
                # seafile:// URL (the segment after the host is the library),
                # so the short form is printed and the note names the setting.
                mock_client.server_url = "https://corp.example.com/seafile"
                with patch.object(sys, "argv", ["git-remote-seafile", "desktop-url", str(worktree_dir / "subdir")]):
                    with patch("sys.stdout", new_callable=io.StringIO) as mock_out,                             patch("sys.stderr", new_callable=io.StringIO) as mock_err:
                        code = main()
                        self.assertEqual(code, 0)
                        self.assertEqual(mock_out.getvalue().strip(), "seafile://r1/subdir")
                        self.assertIn("SEAFILE_SERVER=https://corp.example.com/seafile", mock_err.getvalue())

                # Matched with plain HTTP server
                mock_client.server_url = "http://seafile.local:8000"
                with patch.object(sys, "argv", ["git-remote-seafile", "desktop-url", str(worktree_dir / "subdir")]):
                    with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
                        code = main()
                        self.assertEqual(code, 0)
                        self.assertIn("seafile://http://seafile.local:8000/r1/subdir", mock_out.getvalue())

                # Matched with mixed-case scheme (RFC 3986: schemes are caseless).
                # The scheme is emitted lowercased; the host keeps its spelling.
                mock_client.server_url = "HTTP://Seafile.Local:8000"
                with patch.object(sys, "argv", ["git-remote-seafile", "desktop-url", str(worktree_dir / "subdir")]):
                    with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
                        code = main()
                        self.assertEqual(code, 0)
                        self.assertIn("seafile://http://Seafile.Local:8000/r1/subdir", mock_out.getvalue())

                # Matched with a bare host (no scheme at all).  The scheme is
                # supplied rather than emitted bare: a scheme-less first segment
                # is read as a *library* unless it looks like a host, so the old
                # bare spelling was the one form the grammar could misread.
                mock_client.server_url = "barehost.local"
                with patch.object(sys, "argv", ["git-remote-seafile", "desktop-url", str(worktree_dir / "subdir")]):
                    with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
                        code = main()
                        self.assertEqual(code, 0)
                        self.assertIn("seafile://https://barehost.local/r1/subdir", mock_out.getvalue())

                # Unmatched
                outside_path = fake_home / "outside" / "dir"
                outside_path.mkdir(parents=True)
                with patch.object(sys, "argv", ["git-remote-seafile", "desktop-url", str(outside_path)]):
                    with patch("sys.stderr", new_callable=io.StringIO) as mock_out:
                        code = main()
                        self.assertEqual(code, 1)
                        self.assertIn("Could not match", mock_out.getvalue())

    @patch("git_remote_seafile.cli.SeafileClient")
    def test_desktop_url_emits_a_url_the_parser_reads_back(self, mock_client_cls):
        """The generated URL must round-trip: repo id, quoting, and the root.

        A12.16: the command emitted the *folder* name, left spaces and '#' in a
        path unencoded, and rendered the library root as a '.' path component --
        which the URL grammar refuses outright, so the URL it printed could not
        be pasted back into a remote.
        """
        import sqlite3
        import tempfile

        from git_remote_seafile.url import parse_seafile_url

        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        mock_client.server_url = "https://seafile.example.com"

        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            ccnet_dir = fake_home / "ccnet"
            ccnet_dir.mkdir()
            rdb = ccnet_dir / "repo.db"
            con = sqlite3.connect(str(rdb))
            con.execute("CREATE TABLE RepoProperty (repo_id TEXT, key TEXT, value TEXT)")
            # A worktree whose *folder* name differs from the library name, and a
            # subfolder carrying a space and a '#' -- both meaningful in a URL.
            worktree_dir = fake_home / "Documents" / "Not The Library Name"
            (worktree_dir / "sub dir#1").mkdir(parents=True)
            con.execute(
                "INSERT INTO RepoProperty VALUES ('repo-uuid-42', 'worktree', ?)",
                (str(worktree_dir),),
            )
            con.commit()
            con.close()

            def run(path):
                with patch("pathlib.Path.home", return_value=fake_home):
                    with patch.object(
                        sys, "argv", ["git-remote-seafile", "desktop-url", str(path)]
                    ):
                        with patch("sys.stdout", new_callable=io.StringIO) as out:
                            code = main()
                return code, out.getvalue().strip()

            # 1. The library root: no path segment at all, and the URL still parses
            #    (a '.' component would have been refused).
            code, text = run(worktree_dir)
            self.assertEqual(code, 0)
            self.assertEqual(text, "seafile://https://seafile.example.com/repo-uuid-42")
            root = parse_seafile_url(text)
            self.assertEqual(root.library_name, "repo-uuid-42")
            self.assertEqual(root.repo_path, "/git-repo")

            # 2. A path with a space and a '#': encoded, so it survives the URL and
            #    reads back unchanged (a bare '#' would truncate it to a fragment).
            code, text = run(worktree_dir / "sub dir#1")
            self.assertEqual(code, 0)
            self.assertNotIn(" ", text)
            self.assertNotIn("#", text)
            nested = parse_seafile_url(text)
            self.assertEqual(nested.library_name, "repo-uuid-42")
            self.assertEqual(nested.repo_path, "/sub dir#1")

            # 3. Containment ignores case on Windows, where the filesystem does.
            #    Older Pythons compare `relative_to` case-sensitively there, so a
            #    differently-cased spelling of the same directory must still match
            #    rather than reporting "no library matched".
            if os.name == "nt":
                code, text = run(Path(str(worktree_dir).upper()))
                self.assertEqual(code, 0)
                self.assertIn("repo-uuid-42", text)

    @patch("git_remote_seafile.cli.SeafileClient")
    def test_desktop_url_builds_the_client_without_requiring_credentials(self, mock_client_cls):
        """The client must be constructed without demanding a token.

        `desktop-url` makes no authenticated request, so requiring credentials
        made it fail with "Could not find Seafile credentials" for users who
        have the desktop client installed but no reachable token -- the exact
        audience for the command.
        """
        import tempfile

        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        mock_client.server_url = "https://seafile.example.com"

        with tempfile.TemporaryDirectory() as td:
            with patch("pathlib.Path.home", return_value=Path(td)):
                with patch.object(sys, "argv", ["git-remote-seafile", "desktop-url", str(Path(td) / "x")]):
                    with patch("sys.stdout", new_callable=io.StringIO):
                        main()

        mock_client_cls.assert_called_once_with(require_credentials=False)

    @patch("git_remote_seafile.cli.SeafileClient")
    def test_desktop_url_names_the_real_problem_when_no_server_is_known(self, mock_client_cls):
        mock_client_cls.side_effect = SeafileAuthError("Could not determine the Seafile server URL.")

        with patch.object(sys, "argv", ["git-remote-seafile", "desktop-url", "/tmp/whatever"]):
            with patch("sys.stderr", new_callable=io.StringIO) as mock_out:
                code = main()

        self.assertEqual(code, 1)
        self.assertIn("Cannot determine the Seafile server", mock_out.getvalue())




class TestModuleEntryPoint(unittest.TestCase):
    """``python -m git_remote_seafile`` is a documented way to run the tool.

    The CHANGELOG advertises it ("to allow running the tool directly via
    ``python -m git_remote_seafile``"), so the wiring has to keep working: the
    module must reach ``cli.main`` and hand its return value to ``sys.exit``,
    because that exit status is what the shell -- and git -- actually sees.

    Run through ``runpy`` rather than a subprocess on purpose: a child process's
    coverage is invisible to the parent run, so a subprocess test would leave
    ``__main__.py`` at 0% while claiming to cover it.
    """

    def test_running_the_module_dispatches_to_the_cli(self):
        import runpy

        with patch("sys.argv", ["git-remote-seafile", "--version"]), patch(
            "git_remote_seafile.cli.main", return_value=0
        ) as mock_main, patch("sys.exit") as mock_exit:
            runpy.run_module("git_remote_seafile.__main__", run_name="__main__")

        mock_main.assert_called_once()
        mock_exit.assert_called_once_with(0)

    def test_a_failing_command_still_sets_a_nonzero_exit_status(self):
        """A non-zero return from main must reach sys.exit unchanged.

        If the entry point swallowed the status, every failure -- a locked
        repository, an unreachable server, a bad URL -- would look like success
        to any script driving the tool.
        """
        import runpy

        with patch("sys.argv", ["git-remote-seafile", "test", "seafile://code/repo"]), patch(
            "git_remote_seafile.cli.main", return_value=3
        ), patch("sys.exit") as mock_exit:
            runpy.run_module("git_remote_seafile.__main__", run_name="__main__")

        mock_exit.assert_called_once_with(3)



class TestRemoteNamedLikeASubcommand(unittest.TestCase):
    """git runs `git-remote-seafile <remote name> <url>`; a remote may be named `gc`."""

    URL = "seafile://lib/repo"

    def _stdin(self, payload: bytes):
        return io.TextIOWrapper(io.BufferedReader(io.BytesIO(payload)), encoding="utf-8")

    def _run(self, argv, *, git_dir, stdin_bytes, tty=False):
        env = {"GIT_DIR": ".git"} if git_dir else {}
        stdin = self._stdin(stdin_bytes)
        if tty:
            stdin.isatty = lambda: True  # type: ignore[method-assign]
        handler = MagicMock(return_value=0)
        with patch.object(sys, "argv", ["git-remote-seafile", *argv]), \
                patch.dict("os.environ", env, clear=False), \
                patch("sys.stdin", stdin), \
                patch("git_remote_seafile.cli._run_helper", return_value=0) as helper, \
                patch.dict("git_remote_seafile.cli._HANDLERS", {"gc": handler}):
            if not git_dir:
                os.environ.pop("GIT_DIR", None)
            main()
        return helper, handler

    def test_git_driving_a_remote_named_gc_reaches_the_helper_not_the_compactor(self):
        helper, handler = self._run(["gc", self.URL], git_dir=True, stdin_bytes=b"capabilities\n")
        helper.assert_called_once()
        handler.assert_not_called()

    def test_a_person_running_the_subcommand_still_gets_the_subcommand(self):
        # no GIT_DIR, and a terminal
        helper, handler = self._run(["gc", self.URL], git_dir=False, stdin_bytes=b"", tty=True)
        handler.assert_called_once()
        helper.assert_not_called()

    def test_a_hook_calling_the_subcommand_is_not_mistaken_for_git(self):
        # GIT_DIR is set in a hook, but what is on stdin is not the protocol
        helper, handler = self._run(
            ["gc", self.URL], git_dir=True, stdin_bytes=b"refs/heads/main abc refs/heads/main abc\n"
        )
        handler.assert_called_once()
        helper.assert_not_called()



class TestGitDrivingARemoteNamedLikeARemovedCommand(unittest.TestCase):
    def test_a_remote_named_test_still_reaches_the_helper(self):
        stdin = io.TextIOWrapper(io.BufferedReader(io.BytesIO(b"capabilities\n")), encoding="utf-8")
        with patch.object(sys, "argv", ["git-remote-seafile", "test", "seafile://lib/repo"]), \
                patch.dict("os.environ", {"GIT_DIR": ".git"}, clear=False), patch("sys.stdin", stdin), \
                patch("git_remote_seafile.cli._run_helper", return_value=0) as helper:
            self.assertEqual(main(), 0)
        helper.assert_called_once()


class AnAccountAnswerThatNamesNoAccount(unittest.TestCase):
    """Carried over from the 0.10 line (2026-12-13)."""

    @patch("git_remote_seafile.cli.SeafileClient")
    def test_check_auth_with_an_object_that_names_no_account_is_an_error(self, mock_client_cls):
        # A proxy or captive portal can answer 200 with some JSON object; only an
        # account object (it always carries the email) means "authenticated".
        for body in ({}, {"detail": "please sign in"}, {"email": ""}, {"email": None}, {"email": 7}):
            mock_client = MagicMock()
            mock_client_cls.return_value = mock_client
            mock_client.server_url = "https://seafile.example.com"
            mock_resp = MagicMock(status_code=200)
            mock_resp.json.return_value = body
            mock_client.session.get.return_value = mock_resp
            with patch.object(sys, "argv", ["git-remote-seafile", "doctor"]):
                with patch("sys.stderr", new_callable=io.StringIO) as mock_err, \
                        patch("sys.stdout", new_callable=io.StringIO) as mock_out:
                    code = main()
            self.assertEqual(code, 1, body)
            self.assertNotIn("logged in", mock_out.getvalue(), body)
            self.assertIn("not a Seafile account object", mock_out.getvalue() + mock_err.getvalue(), body)

    def test_unwind_on_termination_registers_sighup(self):
        from git_remote_seafile import cli as cli_mod
        registered: list[int] = []
        with patch("git_remote_seafile.cli.signal.SIGHUP", 99, create=True), \
                patch("git_remote_seafile.cli.signal.signal", side_effect=lambda sig, _h: registered.append(sig)):
            cli_mod._unwind_on_termination()
        self.assertIn(99, registered)

    def test_silent_open_pipe_does_not_hang_git_is_talking(self):
        import subprocess
        import time
        from git_remote_seafile import cli as cli_mod
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(5)"],
            stdout=subprocess.PIPE,
        )
        try:
            wrapped = io.TextIOWrapper(io.BufferedReader(proc.stdout))
            start = time.monotonic()
            with patch("sys.stdin", wrapped):
                self.assertFalse(cli_mod._git_is_talking(["doctor", "seafile://lib/repo"]))
                self.assertFalse(cli_mod._a_program_is_talking())
            self.assertLess(time.monotonic() - start, 1.5)
        finally:
            proc.kill()
            proc.wait()


if __name__ == "__main__":
    unittest.main()
