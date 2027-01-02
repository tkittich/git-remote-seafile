"""The git credential fallback inside SeafileClient's credential search (CREDENTIAL.md D2)."""

from __future__ import annotations

import contextlib
import http.server
import io
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from git_remote_seafile import cli, gitcred
from git_remote_seafile.client import SeafileAPIError, SeafileAuthError, SeafileClient
from git_remote_seafile.report import CommandReport

URL = "https://sf.example/seafile"


class _StoreCase(unittest.TestCase):
    """A home directory whose git config uses a `store` helper on a file of its own."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        store = str(self.home / "credentials").replace("\\", "/")
        config = self.home / "gitconfig"
        config.write_text(f"[credential]\n\thelper = store --file {store}\n", encoding="utf-8")
        env = {
            "GIT_CONFIG_GLOBAL": str(config),
            "GIT_CONFIG_NOSYSTEM": "1",
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "PATH": os.environ.get("PATH", ""),
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        }
        for patcher in (
            patch.dict("os.environ", env, clear=True),
            patch("pathlib.Path.home", return_value=self.home),
            patch("git_remote_seafile.client.get_candidate_db_paths", return_value=[]),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)


@unittest.skipUnless(gitcred.have_git(), "git is not installed")
class GitFallbackTests(_StoreCase):
    def test_the_token_comes_from_git_when_nothing_else_has_one(self) -> None:
        gitcred.approve(URL, "seafile-token", "from-git")
        client = SeafileClient(URL)
        self.assertEqual(client.token, "from-git")
        self.assertEqual(client.session.headers.get("Authorization"), "Token from-git")

    def test_the_account_name_is_tried_first(self) -> None:
        gitcred.approve(URL, "seafile-token+alice", "alices")
        gitcred.approve(URL, "seafile-token", "bare")
        self.assertEqual(SeafileClient(URL, username="alice").token, "alices")

    def test_git_is_never_run_when_a_token_is_already_known(self) -> None:
        with patch.dict("os.environ", {"SEAFILE_SERVER": "https://sf.example", "SEAFILE_TOKEN": "env"}), \
             patch.object(gitcred, "fill", side_effect=AssertionError("git must not be asked")):
            self.assertEqual(SeafileClient(URL).token, "env")

    def test_a_git_config_file_for_the_address_in_the_clear_changes_nothing(self) -> None:
        """The address typed is https; a file naming the same host over http must not take the token there."""
        (self.home / ".git-seafile.json").write_text('{"server": "http://sf.example/seafile", "credential_store": "git"}', encoding="utf-8")
        gitcred.approve(URL, "seafile-token", "bare")
        client = SeafileClient(URL)
        self.assertEqual((client.server_url, client.token, client._config_wants_git), (URL, "bare", False))
        (self.home / ".git-seafile.json").write_text('{"server": "http://sf.example/seafile", "token": "file"}', encoding="utf-8")
        client = SeafileClient(URL)
        self.assertEqual((client.server_url, client.token), (URL, "bare"))

    def test_a_config_for_another_server_does_not_lend_its_account(self) -> None:
        (self.home / ".git-seafile.json").write_text(
            '{"server": "https://other.example", "username": "alice"}', encoding="utf-8"
        )
        gitcred.approve(URL, "seafile-token+alice", "alices")
        gitcred.approve(URL, "seafile-token", "bare")
        self.assertEqual(SeafileClient(URL).token, "bare")

    def test_a_git_config_file_asks_git_before_the_desktop_clients_accounts(self) -> None:
        (self.home / ".git-seafile.json").write_text(
            '{"server": "https://sf.example/seafile", "username": "alice", "credential_store": "git"}',
            encoding="utf-8",
        )
        gitcred.approve(URL, "seafile-token+alice", "alices")
        with patch.object(SeafileClient, "_credentials_from_accounts_db", side_effect=AssertionError("too early")):
            self.assertEqual(SeafileClient(URL).token, "alices")

    def test_the_error_says_the_helper_was_tried(self) -> None:
        with self.assertRaises(SeafileAuthError) as ctx:
            SeafileClient(URL, username="alice")
        message = str(ctx.exception)
        self.assertIn("git credential helper", message)
        self.assertIn("seafile-token+alice", message)

    def test_a_server_with_nothing_to_ask_about_is_unchanged(self) -> None:
        with patch.object(gitcred, "fill", side_effect=AssertionError("no server, nothing to ask")):
            with self.assertRaises(SeafileAuthError):
                SeafileClient()

    def test_a_hostile_server_address_is_not_sent_to_git(self) -> None:
        with patch.object(gitcred, "_run", side_effect=AssertionError("must be refused first")):
            with self.assertRaises(SeafileAuthError):
                SeafileClient("https://user:p@w/x@sf.example/")


class PlaintextTokenNoticeTests(_StoreCase):
    def _config(self, body: str) -> None:
        path = self.home / ".git-seafile.json"
        path.write_text(body, encoding="utf-8")
        path.chmod(0o600)          # a config readable by others earns a "Warning:" on POSIX, which these tests do not mean to see

    def test_a_token_in_the_config_file_is_announced_as_deprecated(self) -> None:
        self._config('{"server": "https://sf.example/seafile", "token": "plain"}')
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            client = SeafileClient(URL)
        self.assertEqual(client.token, "plain")
        self.assertIn("Notice:", err.getvalue())
        self.assertIn("login --store credential", err.getvalue())
        self.assertNotIn("Warning:", err.getvalue())

    def test_no_notice_when_the_token_is_not_in_the_file(self) -> None:
        self._config('{"server": "https://sf.example/seafile", "credential_store": "git"}')
        gitcred.approve(URL, "seafile-token", "from-git")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            SeafileClient(URL)
        self.assertNotIn("stored as plain text", err.getvalue())


class _Resp:
    def __init__(self, status: int, body: object = None) -> None:
        self.status_code = status
        self._body = body if body is not None else []
        self.text = ""
        self.headers: dict[str, str] = {}

    def json(self) -> object:
        return self._body


@unittest.skipUnless(gitcred.have_git(), "git is not installed")
class ApproveAndRejectTests(_StoreCase):
    """R5: approve after a good answer, reject after a 401, never for a token that is not git's."""

    def _client(self, status: int) -> SeafileClient:
        client = SeafileClient(URL, username="alice")
        client.session.get = lambda *a, **k: _Resp(status)  # type: ignore[method-assign]
        return client

    def test_a_good_answer_approves_the_entry(self) -> None:
        gitcred.approve(URL, "seafile-token+alice", "alices")
        client = self._client(200)
        with patch.object(gitcred, "approve", wraps=gitcred.approve) as spy:
            with self.assertRaises(SeafileAPIError):
                client._resolve_repo_id("missing")  # 200, empty list: library not found, token fine
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(spy.call_args.args[1], "seafile-token+alice")

    def test_a_401_erases_our_entry(self) -> None:
        gitcred.approve(URL, "seafile-token+alice", "revoked")
        client = self._client(401)
        with self.assertRaises(SeafileAPIError):
            client._resolve_repo_id("x")
        self.assertIsNone(gitcred.fill(URL, "alice").found)

    def test_a_401_from_an_address_the_server_sent_it_on_to_keeps_the_entry(self) -> None:
        """W677: the token is never sent there, so that answer says nothing about it; it was erased, and scheduled runs stopped."""
        class Moved(http.server.BaseHTTPRequestHandler):
            seen: "list[str | None]" = []

            def do_GET(self) -> None:
                type(self).seen.append(self.headers.get("Authorization"))
                first = self.server is old
                self.send_response(301 if first else 401)
                if first:
                    self.send_header("Location", f"http://127.0.0.1:{new.server_port}{self.path}")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args: object) -> None:
                pass

        old, new = (http.server.ThreadingHTTPServer(("127.0.0.1", 0), Moved) for _ in range(2))
        for server in (old, new):
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{old.server_port}"
        gitcred.approve(url, "seafile-token+alice", "alices")
        client = SeafileClient(url, username="alice")
        with self.assertRaises(SeafileAPIError) as caught:
            client._resolve_repo_id("x")
        self.assertEqual(Moved.seen, ["Token alices", None])
        self.assertEqual(gitcred.fill(url, "alice").found.token, "alices")
        self.assertIn(f"sent the request on to http://127.0.0.1:{new.server_port}", str(caught.exception))
        self.assertIn("The login itself was not refused and is kept", str(caught.exception))
        said = io.StringIO()
        with patch.object(cli, "SeafileClient", return_value=client), contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            self.assertEqual(cli._doctor(None, CommandReport()), 1)
        self.assertIn("The login itself was not refused", said.getvalue())
        self.assertNotIn("rejected the token", said.getvalue())

    def test_a_403_keeps_the_entry(self) -> None:
        gitcred.approve(URL, "seafile-token+alice", "alices")
        client = self._client(403)
        with self.assertRaises(SeafileAPIError):
            client._resolve_repo_id("x")
        self.assertEqual(gitcred.fill(URL, "alice").found.token, "alices")

    def test_a_token_from_the_environment_is_never_rejected(self) -> None:
        gitcred.approve(URL, "seafile-token+alice", "alices")
        with patch.dict("os.environ", {"SEAFILE_SERVER": "https://sf.example", "SEAFILE_TOKEN": "env"}), \
             patch.object(gitcred, "reject", side_effect=AssertionError("not git's token")):
            client = self._client(401)
            with self.assertRaises(SeafileAPIError):
                client._resolve_repo_id("x")
        self.assertEqual(gitcred.fill(URL, "alice").found.token, "alices")

    def test_a_401_passes_the_used_token_to_reject(self) -> None:
        gitcred.approve(URL, "seafile-token+alice", "stale-tok")
        client = self._client(401)
        with patch.object(gitcred, "reject", return_value=True) as reject_mock:
            with self.assertRaises(SeafileAPIError):
                client._resolve_repo_id("x")
        reject_mock.assert_called_once_with(URL, "seafile-token+alice", token="stale-tok")


if __name__ == "__main__":
    unittest.main()
