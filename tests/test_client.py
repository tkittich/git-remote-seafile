"""test_client.py - Comprehensive unit tests for SeafileClient."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import quote

import requests

from git_remote_seafile import gitcred
from tests.cooldown import faked_sleep, no_wait_left_over
from git_remote_seafile.client import (
    ListedButUnreadableError,
    SeafileAPIError,
    SeafileAuthError,
    SeafileClient,
    SeafilePermanentError,
    StreamingMultipartFile,
    is_listed_file,
    read_listed_bytes,
    read_listed_text,
)


def stored(size: int, status: int = 200) -> MagicMock:
    """What the server answers an upload with ``ret-json=1``: the list of what it stored."""
    return MagicMock(status_code=status, json=lambda: [{"name": "f", "id": "0" * 40, "size": size}])


class TestClientCredentials(unittest.TestCase):
    """Test credential discovery mechanisms."""

    def test_load_credentials_from_env(self):
        with patch.dict("os.environ", {"SEAFILE_SERVER": "https://env.example.com", "SEAFILE_TOKEN": "env-token-123"}):
            client = SeafileClient()
            self.assertEqual(client.server_url, "https://env.example.com")
            self.assertEqual(client.token, "env-token-123")
            self.assertEqual(client.session.headers.get("Authorization"), "Token env-token-123")

    def test_load_credentials_from_json(self):
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            cfg_file = fake_home / ".git-seafile.json"
            cfg_file.write_text(json.dumps({"server": "https://json.example.com", "token": "json-tok"}), encoding="utf-8")

            with patch.dict("os.environ", {}, clear=True), patch("pathlib.Path.home", return_value=fake_home):
                client = SeafileClient()
                self.assertEqual(client.server_url, "https://json.example.com")
                self.assertEqual(client.token, "json-tok")

    def test_a_malformed_config_file_says_so(self):
        """A rejected config file used to be silent.

        The search then continues to accounts.db, so the user sees a bare 401
        with no hint that the file they just edited was thrown away.

        Here nothing else can supply a server, so the constructor still has to
        fail -- but the warning must be on stderr first, naming the file and
        the parse error, or the user has no way to tell that their edit was
        discarded rather than ignored.
        """
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            cfg_file = fake_home / ".git-seafile.json"
            cfg_file.write_text("{ this is not json", encoding="utf-8")

            with patch.dict("os.environ", {}, clear=True), \
                 patch("pathlib.Path.home", return_value=fake_home), \
                 patch("git_remote_seafile.client.get_candidate_db_paths", return_value=[]), \
                 patch("sys.stderr", new_callable=io.StringIO) as mock_err:
                with self.assertRaises(SeafileAuthError):
                    SeafileClient(require_credentials=False)

        warning = mock_err.getvalue()
        self.assertIn("could not be used", warning)
        self.assertIn("continuing with other credential sources", warning)
        self.assertIn(".git-seafile.json", warning)
        # The parse error itself, not just "something went wrong" -- a user
        # staring at a one-line JSON file needs the column number.
        self.assertIn("line 1", warning)

    def test_a_malformed_config_file_still_yields_to_accounts_db(self):
        """The warning must not abort the search that follows it.

        This is the case the warning was added for: the desktop client has a
        working accounts.db, the user mistypes ~/.git-seafile.json, and the
        old code silently fell through to accounts.db -- so the push worked
        and the user never learned their edit had been discarded.
        """
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            (fake_home / ".git-seafile.json").write_text("{ this is not json", encoding="utf-8")
            ccnet_dir = fake_home / "ccnet"
            ccnet_dir.mkdir()
            con = sqlite3.connect(str(ccnet_dir / "accounts.db"))
            con.execute("CREATE TABLE Accounts (url TEXT, token TEXT, lastVisited INTEGER)")
            con.execute("INSERT INTO Accounts VALUES ('https://db.example.com', 'db-tok', 1)")
            con.commit()
            con.close()

            with patch.dict("os.environ", {}, clear=True), \
                 patch("pathlib.Path.home", return_value=fake_home), \
                 patch("sys.stderr", new_callable=io.StringIO) as mock_err:
                client = SeafileClient()

        self.assertEqual(client.server_url, "https://db.example.com")
        self.assertEqual(client.token, "db-tok")
        self.assertIn("could not be used", mock_err.getvalue())

    def test_load_credentials_posix_permission_warning(self):
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            cfg_file = fake_home / ".git-seafile.json"
            cfg_file.write_text(json.dumps({"server": "https://json.example.com", "token": "json-tok"}), encoding="utf-8")

            # Mock posix with 0o644 mode (group/other readable)
            mock_stat = MagicMock()
            mock_stat.st_mode = 0o100644

            with patch.dict("os.environ", {}, clear=True), \
                 patch("pathlib.Path.home", return_value=fake_home), \
                 patch("os.name", "posix"), \
                 patch.object(Path, "stat", return_value=mock_stat), \
                 patch("sys.stderr", new_callable=io.StringIO) as mock_err:
                client = SeafileClient()
                self.assertEqual(client.token, "json-tok")
                self.assertIn("Warning:", mock_err.getvalue())
                self.assertIn("accessible by others", mock_err.getvalue())
                self.assertIn("chmod 600", mock_err.getvalue())

            # Mock posix with safe 0o600 mode
            mock_stat_safe = MagicMock()
            mock_stat_safe.st_mode = 0o100600

            with patch.dict("os.environ", {}, clear=True), \
                 patch("pathlib.Path.home", return_value=fake_home), \
                 patch("os.name", "posix"), \
                 patch.object(Path, "stat", return_value=mock_stat_safe), \
                 patch("sys.stderr", new_callable=io.StringIO) as mock_err:
                client = SeafileClient()
                self.assertEqual(client.token, "json-tok")
                self.assertNotIn("Warning:", mock_err.getvalue())
                self.assertNotIn("accessible by others", mock_err.getvalue())

    def test_load_credentials_from_accounts_db(self):
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            ccnet_dir = fake_home / "ccnet"
            ccnet_dir.mkdir()
            db_path = ccnet_dir / "accounts.db"

            con = sqlite3.connect(str(db_path))
            con.execute("CREATE TABLE Accounts (url TEXT, token TEXT, lastVisited INTEGER)")
            con.execute("INSERT INTO Accounts VALUES ('https://db.example.com', 'db-tok-456', 12345)")
            con.commit()
            con.close()

            with patch.dict("os.environ", {}, clear=True), patch("pathlib.Path.home", return_value=fake_home):
                client = SeafileClient()
                self.assertEqual(client.server_url, "https://db.example.com")
                self.assertEqual(client.token, "db-tok-456")

    def test_load_credentials_missing_raises_auth_error(self):
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            with patch.dict("os.environ", {}, clear=True), patch("pathlib.Path.home", return_value=fake_home):
                with self.assertRaises(SeafileAuthError):
                    SeafileClient()

    def test_server_url_is_available_without_a_token_when_not_required(self):
        """`desktop-url` only needs to know which server to name.

        It used to build a fully credentialed client, so it failed with
        "Could not find Seafile credentials" for anyone who has the desktop
        client installed but no reachable token -- even though that command
        never makes an authenticated request.
        """
        with patch.dict("os.environ", {"SEAFILE_SERVER": "https://server-only.example.com"}, clear=True):
            client = SeafileClient(require_credentials=False)
            self.assertEqual(client.server_url, "https://server-only.example.com")
            self.assertIsNone(client.token)
            self.assertNotIn("Authorization", client.session.headers)

    def test_requiring_credentials_remains_the_default(self):
        # A server URL alone must NOT be enough for the normal code paths: the
        # helper needs a token to talk to the API.
        with tempfile.TemporaryDirectory() as td:
            with patch.dict("os.environ", {"SEAFILE_SERVER": "https://server-only.example.com"}, clear=True):
                with patch("pathlib.Path.home", return_value=Path(td)):
                    with self.assertRaises(SeafileAuthError):
                        SeafileClient()

    def test_a_server_is_still_required_even_when_credentials_are_not(self):
        # Dropping the token requirement must not turn into "no configuration
        # needed at all" -- without a server there is nothing to point at.
        with tempfile.TemporaryDirectory() as td:
            with patch.dict("os.environ", {}, clear=True), patch("pathlib.Path.home", return_value=Path(td)):
                with self.assertRaises(SeafileAuthError) as ctx:
                    SeafileClient(require_credentials=False)
                self.assertIn("server", str(ctx.exception).lower())

    def test_load_credentials_scoped_to_server_url(self):
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            ccnet_dir = fake_home / "ccnet"
            ccnet_dir.mkdir()
            db_path = ccnet_dir / "accounts.db"

            con = sqlite3.connect(str(db_path))
            con.execute("CREATE TABLE Accounts (url TEXT, token TEXT, lastVisited INTEGER)")
            con.execute("INSERT INTO Accounts VALUES ('https://other.example.com', 'other-tok', 99999)")
            con.execute("INSERT INTO Accounts VALUES ('https://target.example.com', 'target-tok', 12345)")
            con.commit()
            con.close()

            with patch.dict("os.environ", {}, clear=True), patch("pathlib.Path.home", return_value=fake_home):
                # Requesting target server must pick target-tok, NOT other-tok despite other having higher lastVisited
                client = SeafileClient(server_url="https://target.example.com")
                self.assertEqual(client.token, "target-tok")

                # Requesting an unrelated server must NOT pick other-tok or target-tok
                with self.assertRaises(SeafileAuthError):
                    SeafileClient(server_url="https://unrelated.example.com")

                # Substring / lookalike hosts must NOT receive the target token (e.g. truncated TLD, appended domain)
                with self.assertRaises(SeafileAuthError):
                    SeafileClient(server_url="https://target.example.co")
                with self.assertRaises(SeafileAuthError):
                    SeafileClient(server_url="https://sub.target.example.com")
                with self.assertRaises(SeafileAuthError):
                    SeafileClient(server_url="https://target.example.com.evil.com")

    def test_no_credential_search_when_a_server_is_given_and_not_required(self):
        # Passing a server explicitly and not requiring a token must not go
        # looking through the environment or the desktop client's databases.
        with patch.dict("os.environ", {"SEAFILE_TOKEN": "should-not-be-used"}, clear=True):
            client = SeafileClient(server_url="https://explicit.example.com", require_credentials=False)
            self.assertEqual(client.server_url, "https://explicit.example.com")
            self.assertIsNone(client.token)

    def test_load_credentials_netloc_normalization(self):
        with patch.dict("os.environ", {"SEAFILE_SERVER": "https://SEAFILE.EXAMPLE.COM:443", "SEAFILE_TOKEN": "norm-tok"}, clear=True):
            client = SeafileClient(server_url="https://seafile.example.com")
            self.assertEqual(client.token, "norm-tok")

    def test_a_token_without_a_server_is_not_sent_to_whatever_host_the_url_names(self):
        """A bare SEAFILE_TOKEN used to follow the URL anywhere.

        The URL is usually someone else's -- `git clone seafile://host/lib/path`
        is a command a user is handed rather than one they write -- so adopting
        the environment's token for it is a confused deputy: the attacker picks
        the host, the user supplies the credential.
        """
        with tempfile.TemporaryDirectory() as td, \
             patch.dict("os.environ", {"SEAFILE_TOKEN": "secret"}, clear=True), \
             patch("git_remote_seafile.client.get_candidate_db_paths", return_value=[]), \
             patch("pathlib.Path.home", return_value=Path(td)):
            with self.assertRaises(SeafileAuthError) as ctx:
                SeafileClient(server_url="https://evil.example.org")
        message = str(ctx.exception)
        self.assertIn("SEAFILE_SERVER", message)
        self.assertIn("not used", message)

    def test_a_config_token_without_a_server_is_not_sent_anywhere(self):
        with tempfile.TemporaryDirectory() as td:
            Path(td, ".git-seafile.json").write_text(
                json.dumps({"token": "cfg-tok"}), encoding="utf-8"
            )
            with patch.dict("os.environ", {}, clear=True), \
                 patch("git_remote_seafile.client.get_candidate_db_paths", return_value=[]), \
                 patch("pathlib.Path.home", return_value=Path(td)):
                with self.assertRaises(SeafileAuthError) as ctx:
                    SeafileClient(server_url="https://evil.example.org")
        self.assertIn('no "server"', str(ctx.exception))

    def test_a_token_over_plain_http_is_warned_about(self):
        with tempfile.TemporaryDirectory() as td, \
             patch.dict("os.environ", {"SEAFILE_SERVER": "http://plain.example.org",
                                       "SEAFILE_TOKEN": "t"}, clear=True), \
             patch("git_remote_seafile.client.get_candidate_db_paths", return_value=[]), \
             patch("pathlib.Path.home", return_value=Path(td)), \
             patch("sys.stderr", new_callable=io.StringIO) as err:
            SeafileClient(server_url="http://plain.example.org")
        self.assertIn("plain HTTP", err.getvalue())

    def test_an_upper_case_scheme_is_warned_about_like_a_lower_case_one(self):
        """gemini-4-hydrogen-2-C4: ``HTTP://`` is the same scheme; only ``http://`` warned."""
        with tempfile.TemporaryDirectory() as td, \
             patch.dict("os.environ", {"SEAFILE_SERVER": "HTTP://plain.example.org",
                                       "SEAFILE_TOKEN": "t"}, clear=True), \
             patch("git_remote_seafile.client.get_candidate_db_paths", return_value=[]), \
             patch("pathlib.Path.home", return_value=Path(td)), \
             patch("sys.stderr", new_callable=io.StringIO) as err:
            SeafileClient(server_url="HTTP://plain.example.org")
        self.assertIn("plain HTTP", err.getvalue())

    def test_a_token_over_loopback_http_is_not_warned_about(self):
        """A local Seafile is not on a network path, so warning would just train
        the user to ignore the message."""
        with tempfile.TemporaryDirectory() as td, \
             patch.dict("os.environ", {"SEAFILE_SERVER": "http://localhost:8000",
                                       "SEAFILE_TOKEN": "t"}, clear=True), \
             patch("git_remote_seafile.client.get_candidate_db_paths", return_value=[]), \
             patch("pathlib.Path.home", return_value=Path(td)), \
             patch("sys.stderr", new_callable=io.StringIO) as err:
            SeafileClient(server_url="http://localhost:8000")
        self.assertEqual(err.getvalue(), "")

    def test_a_public_name_starting_with_127_is_not_loopback(self):
        with tempfile.TemporaryDirectory() as td,              patch.dict("os.environ", {"SEAFILE_SERVER": "http://127.example.org",
                                       "SEAFILE_TOKEN": "t"}, clear=True),              patch("git_remote_seafile.client.get_candidate_db_paths", return_value=[]),              patch("pathlib.Path.home", return_value=Path(td)),              patch("sys.stderr", new_callable=io.StringIO) as err:
            SeafileClient(server_url="http://127.example.org")
        self.assertIn("plain HTTP", err.getvalue())


class TestClientAPI(unittest.TestCase):
    """Test Seafile REST API methods with mocked requests."""

    def setUp(self):
        no_wait_left_over(self)
        self.client = SeafileClient(server_url="https://seafile.example.com", token="test-tok")

    def _answers(self, status: int, text: str = ""):
        resp = MagicMock()
        resp.status_code = status
        resp.text = text
        return patch.object(self.client.session, "get", return_value=resp)

    def _file_and_dir(self, file_status, file_text="", dir_status=404, dir_text="", dir_error=None):
        """A session whose file reads answer *file_status* and whose directory listings answer
        *dir_status* (or raise *dir_error*); ``self.calls`` records the URLs asked."""
        calls: list[str] = []
        self.calls = calls

        def get(url, **_kw):
            calls.append(url)
            if dir_error is not None and "/dir/" in url:
                raise dir_error
            resp = MagicMock()
            resp.status_code, resp.text = (file_status, file_text) if "/file/" in url else (dir_status, dir_text)
            return resp

        return patch.object(self.client.session, "get", side_effect=get)

    def test_a_403_or_500_under_a_folder_the_listing_says_is_missing_is_not_found(self):
        """Issue 6: Seafile Professional answers a file read under a missing folder with 403
        (one level missing) or a 500 page (two or more), where Community Edition answers 404.
        The listing of the folder still answers 404, and that is what decides."""
        dest = Path(tempfile.gettempdir()) / "grs-unused"
        for status in (403, 500):
            with self.subTest(status=status), self._file_and_dir(status, "<html>Page unavailable</html>"):
                self.assertIsNone(self.client.get_file_bytes("repo1", "/newrepo/refs/heads/main"))
                self.assertFalse(self.client.download_file_to("repo1", "/newrepo/refs/heads/main", dest))
                # The listing asked about is the file's own folder, nothing wider.
                listings = [u for u in self.calls if "/dir/" in u]
                self.assertTrue(listings and all(u.split("&_=")[0].endswith("p=/newrepo/refs/heads") for u in listings), listings)

    def test_a_403_under_a_folder_that_exists_stays_an_error_that_names_the_permissions(self):
        for dir_status, dir_text in ((200, "[]"), (403, '{"error_msg":"Permission denied."}')):
            with self.subTest(listing=dir_status), self._file_and_dir(403, '{"error_msg": "Permission   denied."}', dir_status, dir_text):
                with self.assertRaises(SeafileAPIError) as caught:
                    self.client.get_file_bytes("repo1", "/newrepo/HEAD")
                message = str(caught.exception)
                self.assertIn("Failed to get download link for /newrepo/HEAD: HTTP 403", message)
                self.assertIn('"error_msg": "Permission denied."', message)       # whitespace folded
                self.assertIn("may not read here", message)
                self.assertIn("permissions on the library", message)
                self.assertNotIn("create the folder", message)
                with self.assertRaises(SeafileAPIError) as streamed:
                    self.client.download_file_to("repo1", "/newrepo/HEAD", Path(tempfile.gettempdir()) / "grs-unused")
                self.assertIn("may not read here", str(streamed.exception))

    def test_a_500_under_a_folder_that_exists_stays_an_error(self):
        with self._file_and_dir(500, "<html>Page unavailable</html>", 200, "[]"):
            with self.assertRaises(SeafileAPIError) as caught:
                self.client.get_file_bytes("repo1", "/repo/refs/heads/main")
        self.assertIn("HTTP 500", str(caught.exception))

    def test_only_403_and_500_ask_whether_the_folder_exists(self):
        """A proxy's 502/503/504 says nothing about the folder: no listing, no guess."""
        for status in (401, 429, 502, 503, 504):
            with self.subTest(status=status), self._file_and_dir(status, "gateway"):
                with self.assertRaises(SeafileAPIError):
                    self.client.get_file_bytes("repo1", "/newrepo/refs/heads/main")
                self.assertEqual(len(self.calls), 1, self.calls)

    def test_a_listing_that_cannot_answer_leaves_the_original_error(self):
        for label, kwargs in (
            ("server error", dict(dir_status=500, dir_text="boom")),
            ("no connection", dict(dir_error=requests.ConnectionError("down"))),
        ):
            with self.subTest(label), self._file_and_dir(403, "no", **kwargs):
                with self.assertRaises(SeafileAPIError) as caught:
                    self.client.get_file_bytes("repo1", "/newrepo/refs/HEAD")
                self.assertIn("HTTP 403", str(caught.exception))

    def test_a_file_at_the_top_of_the_library_has_no_folder_to_ask_about(self):
        with self._file_and_dir(403, "no"):
            with self.assertRaises(SeafileAPIError):
                self.client.get_file_bytes("repo1", "/HEAD")
        self.assertEqual(len(self.calls), 1, self.calls)

    def test_a_servers_reply_is_one_printable_capped_line_without_secrets(self):
        """A proxy's HTML page flooded the message, and a server could write escape sequences
        (clear the screen, set the title) to the person's terminal through it."""
        said = self.client._said("\x1b[2J\x1b]0;pwned\x07  <html>\n\tbad" + " gateway" * 60)
        self.assertNotIn("\x1b", said)
        self.assertNotIn("\x07", said)
        self.assertNotIn("\n", said)
        self.assertLessEqual(len(said), 200)
        self.assertTrue(said.startswith("?[2J?]0;pwned? <html> bad gateway"))
        # Echoed secrets are removed: the account token and the parts of a transfer link.
        link = "https://files.example.net:8082/upload-api/aaaabbbbcccc?token=ddddeeeeffff"
        text = f"bad request for {link} with Authorization: Token test-tok-123456"
        self.client.token = "test-tok-123456"
        said = self.client._said(text, *self.client._link_secrets(link))
        self.assertNotIn("aaaabbbbcccc", said)
        self.assertNotIn("ddddeeeeffff", said)
        self.assertNotIn("test-tok-123456", said)
        self.assertEqual(self.client._said(None), "")
        self.assertEqual(self.client._said(b"caf\xc3\xa9"), "café")

    def test_every_api_error_that_prints_a_reply_cleans_it(self):
        flood = "\x1b[31m" + "<html>proxy error</html> " * 40
        with self._answers(502, flood):
            for call in (lambda: self.client.list_dir("repo1", "/r"),
                         lambda: self.client.dir_exists("repo1", "/r"),
                         lambda: self.client.get_file_bytes("repo1", "/r/HEAD")):
                with self.assertRaises(SeafileAPIError) as caught:
                    call()
                message = str(caught.exception)
                self.assertNotIn("\x1b", message)
                self.assertLess(len(message), 400, message)

    def test_a_failed_transfer_names_the_origin_and_what_the_file_host_said_but_not_the_link(self):
        link = "https://files.example.net:8082/seafhttp/files/aaaabbbbcccc/HEAD"
        link_resp = MagicMock(status_code=200, text=f'"{link}"')
        transfer = MagicMock(status_code=413)
        transfer.raw.read.return_value = f"Too large: {link} \x1b[2J".encode()
        transfer._content_consumed = False
        with patch.object(self.client.session, "get", return_value=link_resp), \
                patch.object(self.client, "_xfer", return_value=transfer):
            with self.assertRaises(SeafileAPIError) as caught:
                self.client.get_file_bytes("repo1", "/r/HEAD")
        message = str(caught.exception)
        self.assertIn("HTTP 413 (GET https://files.example.net:8082)", message)
        self.assertIn("Too large", message)
        self.assertNotIn("aaaabbbbcccc", message)
        self.assertNotIn("\x1b", message)

    def test_other_statuses_keep_the_short_message_and_a_404_is_still_not_found(self):
        with self._answers(500, "internal error"):
            with self.assertRaises(SeafileAPIError) as caught:
                self.client.get_file_bytes("repo1", "/r/HEAD")
        self.assertIn("HTTP 500 internal error", str(caught.exception))
        self.assertNotIn("create the folder", str(caught.exception))
        with self._answers(404):
            self.assertIsNone(self.client.get_file_bytes("repo1", "/r/HEAD"))

    def test_adjust_url_leaves_a_foreign_host_alone_by_default(self):
        """A clustered Seafile serves files from its own host -- trust it.

        Forcing every returned link onto the API host 404s there, which is what
        the three reviews flagged.  The rewrite is now opt-in.
        """
        raw_url = "https://storage-node.example.net:8082/seafhttp/files/abc123/file.pack?token=xyz"
        self.assertFalse(self.client.force_file_host)
        self.assertEqual(self.client._adjust_url(raw_url), raw_url)

    def test_adjust_url_still_completes_a_relative_link(self):
        """Making a relative link absolute is completion, not host rewriting.

        This half must keep working regardless of the opt-in: a bare path is
        not something `requests` can fetch on its own.
        """
        adjusted = self.client._adjust_url("/seafhttp/files/abc123/file.pack?token=xyz")
        self.assertEqual(
            adjusted,
            "https://seafile.example.com/seafhttp/files/abc123/file.pack?token=xyz",
        )

    def test_adjust_url_rewrites_the_host_when_forced(self):
        """The escape hatch for a reverse proxy that reports an internal host."""
        self.client.force_file_host = True
        raw_url = "http://internal-docker-host:8082/seafhttp/files/abc123/file.pack?token=xyz"
        self.assertEqual(
            self.client._adjust_url(raw_url),
            "https://seafile.example.com/seafhttp/files/abc123/file.pack?token=xyz",
        )

    def test_adjust_url_upgrades_plain_http_on_the_api_host(self):
        """A plain-http link to the *same* authority is a proxy artefact.

        Reported by a real deployment: the API answers over https, but the
        upload link comes back as ``http://<same-host>/seafhttp/upload-api/..``.
        That is not a second file server -- it is the same host:port with the
        scheme a reverse proxy guessed wrong -- so the scheme is corrected even
        though host rewriting stays opt-in.
        """
        raw_url = "http://seafile.example.com/seafhttp/upload-api/abc123"
        self.assertFalse(self.client.force_file_host)
        self.assertEqual(
            self.client._adjust_url(raw_url),
            "https://seafile.example.com/seafhttp/upload-api/abc123",
        )

    def test_adjust_url_never_downgrades_https_to_http(self):
        """Upgrading is safe; downgrading is not.  Only ever go one way."""
        client = SeafileClient(server_url="http://seafile.example.com", token="t")
        raw_url = "https://seafile.example.com/seafhttp/files/abc123/file.pack"
        self.assertEqual(client._adjust_url(raw_url), raw_url)

    def test_adjust_url_leaves_a_same_host_different_port_alone(self):
        """Same hostname, different port is a different endpoint, not a typo.

        A file server on ``:8082`` over plain http is a real deployment shape,
        so authority comparison is exact -- the port is part of it.
        """
        raw_url = "http://seafile.example.com:8082/seafhttp/files/abc123/file.pack"
        self.assertEqual(self.client._adjust_url(raw_url), raw_url)

    def test_adjust_url_upgrades_a_link_that_misspells_the_port(self):
        """``http://host:443`` from an https server is upgraded, not fetched raw.

        The token decision folds a scheme's default port away, so this link
        compares as *the same authority* and would have been fetched through
        the session carrying the Authorization header -- in cleartext.  The
        upgrade comparison used a different parser that kept the port, so the
        two decisions disagreed and the cleartext fetch happened (REVIEW
        iq3_s C1, found independently by three reviewers).  Both questions now
        use the token's own parser, so a same-authority link is always
        upgraded to the server's scheme before any session is chosen.
        """
        raw_url = "http://seafile.example.com:443/seafhttp/files/abc123/file.pack"
        adjusted = self.client._adjust_url(raw_url)
        self.assertTrue(adjusted.startswith("https://"), adjusted)
        # And the token decision agrees that the upgraded link is home ground.
        self.assertIs(self.client._transfer_session(adjusted), self.client.session)

    def test_the_account_token_stays_inside_the_servers_own_path(self):
        """fable-C1/C2 (review 134c8af): the scope test was a string prefix.  A dot segment, an
        encoded one and a sibling path all kept the token; and a transfer link on the same host
        but outside the scope was fetched through the token session."""
        from git_remote_seafile.client import _inside_scope

        scope = "https://h.example.com/seafile"
        for inside in ("https://h.example.com/seafile", "https://h.example.com/seafile/api2/x",
                       "https://H.example.com:443/seafile/seafhttp/f/t?x=1"):
            self.assertTrue(_inside_scope(inside, scope), inside)
        for outside in ("https://h.example.com/seafile/../other/x", "https://h.example.com/seafile/%2e%2e/o",
                        "https://h.example.com/seafile/.%2e/o", "https://h.example.com/seafile/..%2fo",
                        "https://h.example.com/seafile/x/..;/..", "https://h.example.com/seafile-evil",
                        "http://h.example.com/seafile/x", "https://other.example.com/seafile/x"):
            self.assertFalse(_inside_scope(outside, scope), outside)
        # fable-G0.5 (review dfd2269): every URL above is refused by two clauses at once, so
        # deleting any one of them left the test green.  Each of these is refused by one only.
        for only_one_clause in (
                "https://h.example.com/seafile/a;b/c",         # a ; parameter
                "https://h.example.com/seafile/a\\b",          # a backslash
                "https://h.example.com/seafile/x/./y",         # a dot segment
                "https://h.example.com/seafile/a%2Fb"):        # an encoded slash
            with self.subTest(url=only_one_clause):
                self.assertFalse(_inside_scope(only_one_clause, scope))
        client = SeafileClient(server_url=scope, token="t")
        self.assertIs(client._transfer_session(scope + "/seafhttp/f/1"), client.session)
        self.assertIs(client._transfer_session("https://h.example.com/other/steal?t=a"), client._file_session)

    def test_a_200_that_is_not_json_is_an_api_error_that_names_the_listing(self):
        """fable-C4 (review 134c8af): an SSO page answered 200 and ``requests`` raised its own
        ``JSONDecodeError``, which no ``SeafileAPIError`` handler caught."""
        resp = MagicMock()
        resp.status_code = 200
        resp.text = "<html>Sign in ]0;OWNED</html>"
        resp.json.side_effect = ValueError("Expecting value")
        with patch.object(self.client.session, "get", return_value=resp):
            with self.assertRaises(SeafileAPIError) as caught:
                self.client.list_dir("rid", "/repo/refs/heads")
        self.assertIn("not JSON", str(caught.exception))
        self.assertNotIn("", str(caught.exception))

    def test_an_http_entry_never_replaces_an_https_server_url(self):
        """gemini-4-hydrogen-C1: the netloc comparison ignores the scheme; the token went in the clear."""
        with patch.dict("os.environ", {"SEAFILE_SERVER": "http://seafile.example.com",
                                       "SEAFILE_TOKEN": "tok"}):
            with self.assertRaises(SeafileAuthError):          # nothing adopted: the entry named another scheme, so it was not used
                SeafileClient(server_url="https://seafile.example.com")
            self.assertEqual(SeafileClient(server_url="http://seafile.example.com").token, "tok")          # the entry itself is good

    def test_upload_posts_to_the_upgraded_url(self):
        """The scheme fix has to reach the POST, not just `_adjust_url`.

        This is the whole failure: Seafile answers the upload-link call with a
        plain-http URL, the POST is answered with a 301, and `requests`
        re-issues a redirected POST as a *GET* -- which the upload endpoint
        rejects with HTTP 400.  The push then dies at lock acquisition, before
        a single object is transferred.
        """
        self.client.dir_exists = MagicMock(return_value=True)
        self.client.session.get = MagicMock(
            return_value=MagicMock(
                status_code=200,
                text='"http://seafile.example.com/seafhttp/upload-api/abc123"',
            )
        )
        session = MagicMock()
        session.post.return_value = stored(2)
        self.client._transfer_session = MagicMock(return_value=session)

        self.client.upload_file("repo1", "/seafile", ".git-lock.json", b"{}", replace=True)

        self.assertEqual(
            session.post.call_args[0][0],
            "https://seafile.example.com/seafhttp/upload-api/abc123?ret-json=1",          # the reply then names the stored size
        )

    def test_a_throttled_upload_link_request_is_waited_out_and_asked_again(self):
        """A burst of uploads can be throttled for longer than the session's retries wait (Pro 13.0.29): ask again."""
        throttled = MagicMock(status_code=429, text='{"detail":"Request was throttled."}', headers={"Retry-After": "1"})
        link = MagicMock(status_code=200, text='"https://seafile.example.com/seafhttp/upload-api/abc"')
        self.client.dir_exists = MagicMock(return_value=True)
        self.client.session.get = MagicMock(side_effect=[throttled, throttled, link])
        session = MagicMock()
        session.post.return_value = stored(1)
        self.client._transfer_session = MagicMock(return_value=session)
        with faked_sleep() as slept:
            self.client.upload_file("repo1", "/seafile", "f", b"x", replace=True)
        self.assertEqual(self.client.session.get.call_count, 3)
        self.assertEqual(slept, [1.0, 1.0])
        session.post.assert_called_once()

    def test_a_throttled_upload_post_is_waited_out_and_sent_again_even_with_one_attempt(self):
        """Round 12, P1-6: a 429 on the POST itself failed at once (a log entry is sent with one attempt, and was then "may or may not have been made")."""
        throttled = MagicMock(status_code=429, text="throttled", headers={"Retry-After": "1"})
        link = MagicMock(status_code=200, text='"https://seafile.example.com/seafhttp/upload-api/abc"')
        with patch.object(self.client, "dir_exists", return_value=True), patch.object(self.client.session, "get", return_value=link):
            session = MagicMock()
            session.post.side_effect = [throttled, throttled, stored(1)]
            with patch.object(self.client, "_transfer_session", return_value=session), patch("git_remote_seafile.client.time.sleep"):
                self.client.upload_file("repo1", "/seafile", "f", b"x", replace=False, attempts=1)
        self.assertEqual(session.post.call_count, 3)

    def test_a_throttled_chunk_and_a_throttled_update_are_waited_out_too(self):
        """Round 12, P5-9: the 429 fix went into ``_upload`` only; every upload of 1 GiB or more and ``update_file`` failed at once."""
        import io
        from git_remote_seafile import client as client_mod
        patcher = patch.object(client_mod, "_COOLDOWN_UNTIL", 0.0)          # the wait is a shared cooldown: left set, it makes the next test's patched sleep spin
        patcher.start()
        self.addCleanup(patcher.stop)
        throttled = MagicMock(status_code=429, text="throttled", headers={"Retry-After": "1"})
        ok = MagicMock(status_code=200, text="[]", headers={})
        session = MagicMock()
        session.post.side_effect = [throttled, ok]
        with patch.object(self.client, "_transfer_session", return_value=session), patch.object(self.client, "_chunk_verdict", return_value="absent"), \
                patch.object(self.client, "uploaded_bytes", return_value=None), patch.object(self.client, "list_dir", return_value=[{"name": "f", "size": 10}]), \
                patch("git_remote_seafile.client.time.sleep"):
            self.client._upload_chunked("repo1", "/p", "f", io.BytesIO(b"x" * 10), 10, False, "https://seafile.example.com/seafhttp/upload-api/abc")
        self.assertEqual(session.post.call_count, 2)
        link = MagicMock(status_code=200, text='"https://seafile.example.com/seafhttp/update-api/abc"')
        sent = MagicMock(status_code=200, text="", headers={})
        with patch.object(self.client.session, "get", return_value=link), patch.object(self.client, "_xfer", side_effect=[throttled, sent]) as xfer, patch("git_remote_seafile.client.time.sleep"):
            self.client.update_file("repo1", "/p/f", b"x", head="0" * 40, read_timeout=5)
        self.assertEqual(xfer.call_count, 2)

    def test_a_upload_post_that_stays_throttled_fails_naming_the_status(self):
        throttled = MagicMock(status_code=429, text="throttled", headers={})
        link = MagicMock(status_code=200, text='"https://seafile.example.com/seafhttp/upload-api/abc"')
        with patch.object(self.client, "dir_exists", return_value=True), patch.object(self.client.session, "get", return_value=link):
            session = MagicMock()
            session.post.return_value = throttled
            with patch.object(self.client, "_transfer_session", return_value=session), patch("git_remote_seafile.client.time.sleep"), \
                    self.assertRaises(SeafileAPIError) as ctx:
                self.client.upload_file("repo1", "/seafile", "f", b"x", replace=False, attempts=1)
        self.assertIn("429", str(ctx.exception))
        self.assertEqual(session.post.call_count, 4)          # the first send and three more, no more

    def test_an_upload_link_that_stays_throttled_fails_naming_the_status(self):
        throttled = MagicMock(status_code=429, text="throttled", headers={})
        self.client.dir_exists = MagicMock(return_value=True)
        self.client.session.get = MagicMock(return_value=throttled)
        with patch("git_remote_seafile.client.time.sleep"), self.assertRaises(SeafileAPIError) as ctx:
            self.client.upload_file("repo1", "/seafile", "f", b"x", replace=True)
        self.assertIn("429", str(ctx.exception))
        self.assertEqual(self.client.session.get.call_count, 4)          # the first ask and three more

    def test_upload_failure_names_the_endpoint_but_not_the_token(self):
        """A 400 with an empty body should still say where the POST went."""
        self.client.dir_exists = MagicMock(return_value=True)
        self.client.session.get = MagicMock(
            return_value=MagicMock(
                status_code=200,
                text='"http://seafile.example.com/seafhttp/upload-api/secret-token"',
            )
        )
        session = MagicMock()
        session.post.return_value = MagicMock(status_code=400, text="")
        self.client._transfer_session = MagicMock(return_value=session)

        with self.assertRaises(SeafileAPIError) as ctx:
            self.client.upload_file("repo1", "/seafile", ".git-lock.json", b"{}", replace=True)

        message = str(ctx.exception)
        self.assertIn("https://seafile.example.com", message)
        # The path carries the upload token; it must not reach a terminal the
        # user may paste into a bug report.
        self.assertNotIn("secret-token", message)

    def test_force_file_host_is_off_unless_asked_for(self):
        from git_remote_seafile.client import _force_file_host_enabled

        with patch.dict("os.environ", {}, clear=True):
            with patch(
                "git_remote_seafile.client.get_git_config_bool", return_value=False
            ):
                self.assertFalse(_force_file_host_enabled())

        # env opt-in
        for val in ("1", "true", "yes", "on", "TRUE"):
            with patch.dict("os.environ", {"SEAFILE_FORCE_FILE_HOST": val}):
                self.assertTrue(_force_file_host_enabled())

        # env opt-out beats a config that says yes
        with patch.dict("os.environ", {"SEAFILE_FORCE_FILE_HOST": "off"}):
            with patch(
                "git_remote_seafile.client.get_git_config_bool", return_value=True
            ):
                self.assertFalse(_force_file_host_enabled())

        # git config
        with patch.dict("os.environ", {}, clear=True):
            with patch(
                "git_remote_seafile.client.get_git_config_bool", return_value=True
            ):
                self.assertTrue(_force_file_host_enabled())

    def test_get_repo_id_cached(self):
        self.client._repos_cache["cached_repo"] = "repo-id-123"
        self.assertEqual(self.client.get_repo_id("cached_repo"), "repo-id-123")

    def test_get_repo_id_fetch_success(self):
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = [
            {"id": "id-1", "name": "Documents"},
            {"id": "id-2", "name": "code"},
        ]
        self.client.session.get = MagicMock(return_value=mock_resp)

        self.assertEqual(self.client.get_repo_id("code"), "id-2")
        self.assertEqual(self.client.get_repo_id("id-1"), "id-1")
        self.assertIn("code", self.client._repos_cache)

    def test_multipart_field_values_with_line_breaks_are_refused(self):
        from git_remote_seafile.client import StreamingMultipartFile

        for bad in ("/a\r\nX-Evil: 1", "/a\nb"):
            with self.assertRaises(ValueError):
                StreamingMultipartFile(
                    fields={"parent_dir": bad}, file_field="file", filename="f",
                    file_obj=io.BytesIO(b"x"), file_size=1,
                )
        ok = StreamingMultipartFile(
            fields={"parent_dir": "/a/b"}, file_field="file", filename="f",
            file_obj=io.BytesIO(b"x"), file_size=1,
        )
        self.assertIn(b"/a/b", ok.header)

    def test_uploads_wait_long_for_the_servers_reply_but_connect_quickly(self):
        sess = MagicMock()
        sess.post.return_value = stored(3)
        link_resp = MagicMock(status_code=200, text='"http://127.0.0.1:1/upload-api/x"')
        self.client.session.get = MagicMock(return_value=link_resp)
        self.client.session.post = MagicMock(return_value=stored(3, 201))
        with patch.object(self.client, "_transfer_session", return_value=sess),              patch.object(self.client, "mkdir_p", return_value=True):
            self.client.upload_file("rid", "/p", "f.bin", b"abc", replace=True)
        connect, read = sess.post.call_args.kwargs["timeout"]
        self.assertEqual(connect, self.client.timeout)
        self.assertGreaterEqual(read, 600)

    def test_get_repo_id_refuses_an_encrypted_library(self):
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = [
            {"id": "id-1", "name": "Vault", "encrypted": True},
            {"id": "id-2", "name": "code", "encrypted": False},
        ]
        self.client.session.get = MagicMock(return_value=mock_resp)

        self.assertEqual(self.client.get_repo_id("code"), "id-2")
        for ref in ("Vault", "id-1"):
            with self.assertRaises(SeafileAPIError) as ctx:
                self.client.get_repo_id(ref)
            self.assertIn("encrypted", str(ctx.exception))
        # ...and again from the cache, which must not turn it into a success.
        with self.assertRaises(SeafileAPIError):
            self.client.get_repo_id("Vault")

    def test_get_repo_id_errors(self):
        # HTTP error
        self.client.session.get = MagicMock(return_value=MagicMock(status_code=500, text="Internal Error"))
        with self.assertRaises(SeafileAPIError):
            self.client.get_repo_id("myrepo")

        # HTTP 401 unauthorized gives actionable hint
        self.client.session.get = MagicMock(return_value=MagicMock(status_code=401, text='{"detail":"Token invalid"}'))
        with self.assertRaises(SeafileAPIError) as ctx:
            self.client.get_repo_id("myrepo")
        self.assertIn("Hint: check or refresh your token", str(ctx.exception))

        # Not found
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = [{"id": "id-1", "name": "Documents"}]
        self.client.session.get = MagicMock(return_value=mock_resp)
        with self.assertRaises(SeafileAPIError):
            self.client.get_repo_id("nonexistent")

    def test_a_login_page_in_place_of_the_library_list_is_one_short_line(self):
        """fable-C3: three messages printed the whole body of a proxy's page."""
        page = "<html>" + "\n".join(f"<p>line {n}</p>" for n in range(300)) + "</html>"
        resp = MagicMock(status_code=200, text=page)
        resp.json.return_value = {"login": "required"}
        self.client.session.get = MagicMock(return_value=resp)
        with self.assertRaises(SeafileAPIError) as ctx:
            self.client.get_repo_id("myrepo")
        message = str(ctx.exception)
        self.assertNotIn("\n", message)
        self.assertLess(len(message), 600)

    def test_get_repo_id_miss_suggests_close_names(self):
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = [
            {"id": "id-1", "name": "Documents"},
            {"id": "id-2", "name": "Pictures"},
        ]
        self.client.session.get = MagicMock(return_value=mock_resp)

        with self.assertRaises(SeafileAPIError) as ctx:
            self.client.get_repo_id("docment")

        msg = str(ctx.exception)
        self.assertIn("Seafile library not found: 'docment'", msg)
        self.assertIn("Did you mean: Documents", msg)
        self.assertIn("Available libraries: Documents, Pictures", msg)

    def test_get_repo_id_miss_without_close_match_still_lists_available(self):
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = [{"id": "id-1", "name": "Documents"}]
        self.client.session.get = MagicMock(return_value=mock_resp)

        with self.assertRaises(SeafileAPIError) as ctx:
            self.client.get_repo_id("zzzzzzzz")

        msg = str(ctx.exception)
        self.assertIn("Seafile library not found: 'zzzzzzzz'", msg)
        self.assertNotIn("Did you mean", msg)
        self.assertIn("Available libraries: Documents", msg)
        # Nothing creates a library on first push, so say where it is made.
        self.assertIn("create it in the Seafile web UI", msg)
        self.assertIsInstance(ctx.exception, SeafilePermanentError)

    def test_get_repo_id_duplicate_owned_beats_shared(self):
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = [
            {"id": "id-shared", "name": "project", "type": "srepo"},
            {"id": "id-owned", "name": "project", "type": "repo"},
        ]
        self.client.session.get = MagicMock(return_value=mock_resp)
        with patch("sys.stderr", io.StringIO()) as mock_stderr:
            self.assertEqual(self.client.get_repo_id("project"), "id-owned")
            self.assertIn("Warning: multiple Seafile libraries match 'project'", mock_stderr.getvalue())
            self.assertIn("Selecting owned library id-owned over shared", mock_stderr.getvalue())

    def test_get_repo_id_duplicate_owned_by_username_beats_shared(self):
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = [
            {"id": "id-shared", "name": "project", "owner": "colleague@example.com", "type": "srepo"},
            {"id": "id-owned", "name": "project", "owner": "me@example.com"},
        ]
        self.client.session.get = MagicMock(return_value=mock_resp)
        self.client.username = "me@example.com"
        with patch("sys.stderr", io.StringIO()) as mock_stderr:
            self.assertEqual(self.client.get_repo_id("project"), "id-owned")
            self.assertIn("Warning: multiple Seafile libraries match 'project'", mock_stderr.getvalue())
            self.assertIn("Selecting owned library id-owned over shared", mock_stderr.getvalue())

    def test_get_repo_id_duplicate_true_tie_raises(self):
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = [
            {"id": "id-s1", "name": "shared-vault", "type": "srepo"},
            {"id": "id-s2", "name": "shared-vault", "type": "srepo"},
        ]
        self.client.session.get = MagicMock(return_value=mock_resp)
        with self.assertRaises(SeafileAPIError) as ctx:
            self.client.get_repo_id("shared-vault")
        self.assertIn("Multiple Seafile libraries match 'shared-vault'", str(ctx.exception))
        self.assertIn("id-s1", str(ctx.exception))
        self.assertIn("id-s2", str(ctx.exception))

    def test_get_repo_id_by_uuid_with_duplicates(self):
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = [
            {"id": "id-s1", "name": "shared-vault", "type": "srepo"},
            {"id": "id-s2", "name": "shared-vault", "type": "srepo"},
        ]
        self.client.session.get = MagicMock(return_value=mock_resp)
        self.assertEqual(self.client.get_repo_id("id-s2"), "id-s2")

    def test_list_dir(self):
        # 404 returns an empty list once the parent is seen not to list the folder either
        missing, root = MagicMock(status_code=404), MagicMock(status_code=200, json=lambda: [])
        self.client.session.get = MagicMock(side_effect=lambda url, **_: root if "?p=/&" in url else missing)
        self.assertEqual(self.client.list_dir("repo1", "/nonexistent"), [])

        # ... and a server that answers 404 to everything is not an empty library
        self.client.session.get = MagicMock(return_value=missing)
        with self.assertRaises(SeafileAPIError):
            self.client.list_dir("repo1", "/nonexistent")

        # 200 returns items
        items = [{"type": "file", "name": "main"}]
        self.client.session.get = MagicMock(return_value=MagicMock(status_code=200, json=lambda: items))
        self.assertEqual(self.client.list_dir("repo1", "/refs/heads"), items)

        # 500 raises error
        self.client.session.get = MagicMock(return_value=MagicMock(status_code=500, text="Server Error"))
        with self.assertRaises(SeafileAPIError):
            self.client.list_dir("repo1", "/some/dir")

    def test_list_dir_normalises_the_response(self):
        """list_dir guarantees a list of dicts, so callers need no guard (D6).

        A non-array body used to reach callers as-is and surface as an
        AttributeError several frames away; a non-object element cannot be an
        entry and is dropped.
        """
        self.client.session.get = MagicMock(
            return_value=MagicMock(status_code=200, json=lambda: {"error": "not an array"})
        )
        with self.assertRaises(SeafileAPIError) as ctx:
            self.client.list_dir("repo1", "/refs/heads")
        self.assertIn("expected a JSON array", str(ctx.exception))

        self.client.session.get = MagicMock(
            return_value=MagicMock(
                status_code=200,
                json=lambda: [{"type": "file", "name": "a"}, "junk", 42, {"type": "file", "name": "b"}],
            )
        )
        self.assertEqual(
            self.client.list_dir("repo1", "/refs/heads"),
            [{"type": "file", "name": "a"}, {"type": "file", "name": "b"}],
        )

    def test_get_file_bytes_and_text(self):
        """The payload transfer must go through the session, not bare requests.

        Two legs are routed by URL so they stay distinct: the API call that
        returns the download link, and the transfer of the bytes it points at.
        A bare `requests.get` bypassed the session -- and with it connection
        reuse, the `verify`/proxy settings and the retry adapter.
        """
        link = '"https://seafile.example.com/seafhttp/files/123/file.txt"'
        transfer = {}

        def route(url, **kwargs):
            if "/api2/repos/" in url:
                return MagicMock(status_code=200, text=link)
            return transfer["resp"]

        transfer["resp"] = MagicMock(
            status_code=200,
            content=b"Hello World\n",
            headers={"Content-Length": "12"},
            iter_content=lambda chunk_size=65536: iter([b"Hello World\n"]),
        )
        self.client.session.get = MagicMock(side_effect=route)

        with patch("requests.get") as bare_get:
            self.assertEqual(
                self.client.get_file_bytes("repo1", "/file.txt"), b"Hello World\n"
            )
            self.assertEqual(self.client.get_file_text("repo1", "/file.txt"), "Hello World")
            bare_get.assert_not_called()

        # 404 on the payload
        transfer["resp"] = MagicMock(status_code=404)
        self.assertIsNone(self.client.get_file_bytes("repo1", "/file.txt"))

        # 500 on the payload
        transfer["resp"] = MagicMock(status_code=500)
        with self.assertRaises(SeafileAPIError):
            self.client.get_file_bytes("repo1", "/file.txt")

        # 404 on the download link
        self.client.session.get = MagicMock(return_value=MagicMock(status_code=404))
        self.assertIsNone(self.client.get_file_bytes("repo1", "/missing.txt"))
        self.assertIsNone(self.client.get_file_text("repo1", "/missing.txt"))

        # 500 on the download link
        self.client.session.get = MagicMock(return_value=MagicMock(status_code=500))
        with self.assertRaises(SeafileAPIError):
            self.client.get_file_bytes("repo1", "/bad.txt")

    def test_download_error_redacts_the_transfer_token(self):
        """A download link embeds a bearer token; the error must not carry it.

        The upload error already omits the path for exactly this reason, but
        the download half printed the whole URL -- which ends up in CI logs
        and pasted issue reports.  The origin and the repo-side path are kept:
        they are what names a wrong scheme or host.
        """
        link = '"https://seafile.example.com/seafhttp/files/SECRET-TOKEN/file.pack"'

        def route(url, **kwargs):
            if "/api2/repos/" in url:
                return MagicMock(status_code=200, text=link)
            return MagicMock(status_code=502)

        self.client.session.get = MagicMock(side_effect=route)
        with self.assertRaises(SeafileAPIError) as ctx:
            self.client.get_file_bytes("repo1", "/objects/pack/pack-x.pack")
        msg = str(ctx.exception)
        self.assertIn("HTTP 502", msg)
        self.assertIn("GET https://seafile.example.com", msg)
        self.assertIn("/objects/pack/pack-x.pack", msg)
        self.assertNotIn("SECRET-TOKEN", msg)

    def test_download_file_to_error_redacts_the_transfer_token(self):
        link = '"https://seafile.example.com/seafhttp/files/SECRET-TOKEN/big.bin"'

        def route(url, **kwargs):
            if "/api2/repos/" in url:
                return MagicMock(status_code=200, text=link)
            return MagicMock(status_code=503)

        self.client.session.get = MagicMock(side_effect=route)
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(SeafileAPIError) as ctx:
                self.client.download_file_to("repo1", "/lfs/big.bin", Path(td) / "out")
        msg = str(ctx.exception)
        self.assertIn("GET https://seafile.example.com", msg)
        self.assertNotIn("SECRET-TOKEN", msg)

    def test_adjust_url_upgrades_across_host_spelling(self):
        """Same server, different spelling: what the exact compare missed.

        ``SEAFILE_SERVER`` is kept verbatim (``https://MyServer.com``), but the
        link the server returns need not match that spelling.  The miss meant
        the http→https upgrade never fired -- and a redirected POST is
        re-issued as a GET, which the upload endpoint answers with HTTP 400.
        """
        client = SeafileClient(server_url="https://MyServer.com", token="t")
        raw_url = "http://myserver.com/seafhttp/upload-api/abc"
        self.assertEqual(
            client._adjust_url(raw_url),
            "https://myserver.com/seafhttp/upload-api/abc",
        )
        # a genuinely different endpoint (a real port) is still left alone
        raw_url = "http://myserver.com:8082/seafhttp/files/abc/file"
        self.assertEqual(client._adjust_url(raw_url), raw_url)

    def test_client_closes_its_sessions(self):
        """close() and the context manager release both sessions harmlessly."""
        client = SeafileClient(server_url="https://seafile.example.com", token="t")
        with client as entered:
            self.assertIs(entered, client)
        client.close()  # a second close must be harmless

    def test_api_quotes_paths(self):
        mock_resp = MagicMock(status_code=200, json=lambda: [])
        self.client.session.get = MagicMock(return_value=mock_resp)

        self.client.list_dir("repo1", "/branch with spaces/sub#dir")
        called_url = self.client.session.get.call_args[0][0]
        self.assertIn("p=/branch%20with%20spaces/sub%23dir", called_url)

    def test_api_strips_newline_and_quotes_from_urls(self):
        # A response with trailing newline and quotes: '"https://..."\n'
        link = '"https://seafile.example.com/seafhttp/files/123/file.txt"\n'

        def route(url, **kwargs):
            if "/api2/repos/" in url:
                return MagicMock(status_code=200, text=link)
            return MagicMock(status_code=200, content=b"content")

        self.client.session.get = MagicMock(side_effect=route)
        res = self.client.get_file_bytes("repo1", "/file.txt")
        self.assertEqual(res, b"content")

    def test_upload_file(self):
        # Mock dir_exists so mkdir_p doesn't post
        self.client.dir_exists = MagicMock(return_value=True)

        link = '"https://seafile.example.com/seafhttp/upload/xyz"'
        self.client.session.get = MagicMock(
            return_value=MagicMock(status_code=200, text=link)
        )

        with patch("requests.post") as bare_post:
            # Upload post success
            self.client.session.post = MagicMock(return_value=stored(7))
            self.client.upload_file("repo1", "/seafile", "test.txt", b"content", replace=True)
            bare_post.assert_not_called()

            # Post upload failure
            self.client.session.post = MagicMock(
                return_value=MagicMock(status_code=500, text="Upload failed")
            )
            with self.assertRaises(SeafileAPIError):
                self.client.upload_file("repo1", "/seafile", "test.txt", b"content", replace=True)

        # Upload link failure
        self.client.session.get = MagicMock(return_value=MagicMock(status_code=403, text="Forbidden"))
        with self.assertRaises(SeafileAPIError):
            self.client.upload_file("repo1", "/seafile", "test.txt", b"content", replace=True)

    def test_upload_file_retries_on_transient_error_and_succeeds(self):
        self.client.dir_exists = MagicMock(return_value=True)
        link = '"https://seafile.example.com/seafhttp/upload/xyz"'
        self.client.session.get = MagicMock(return_value=MagicMock(status_code=200, text=link))
        # First attempt returns 502, second attempt returns 200
        resp_fail = MagicMock(status_code=502, text="Bad Gateway")
        resp_ok = stored(16)
        self.client.session.post = MagicMock(side_effect=[resp_fail, resp_ok])

        bio = io.BytesIO(b"hello rewindable")
        self.client.upload_file("repo1", "/test", "file.txt", bio, replace=True)
        self.assertEqual(self.client.session.post.call_count, 2)

    def test_a_caller_can_ask_for_one_attempt_and_a_short_wait(self):
        """A ref write must not be resent after a timeout (the resend can land
        after a competitor's write) and must not wait ten minutes for a reply."""
        self.client.dir_exists = MagicMock(return_value=True)
        link = '"https://seafile.example.com/seafhttp/upload/xyz"'
        self.client.session.get = MagicMock(return_value=MagicMock(status_code=200, text=link))
        self.client.session.post = MagicMock(
            side_effect=[MagicMock(status_code=502, text="Bad Gateway"), MagicMock(status_code=200)]
        )
        with self.assertRaises(SeafileAPIError):
            self.client.upload_file(
                "repo1", "/test", "ref", b"sha\n", attempts=1, read_timeout=7, replace=True
            )
        self.assertEqual(self.client.session.post.call_count, 1)
        timeout = self.client.session.post.call_args.kwargs["timeout"]
        self.assertEqual(timeout[1], 7)

    def test_the_default_upload_still_retries_and_waits_long(self):
        self.client.dir_exists = MagicMock(return_value=True)
        link = '"https://seafile.example.com/seafhttp/upload/xyz"'
        self.client.session.get = MagicMock(return_value=MagicMock(status_code=200, text=link))
        self.client.session.post = MagicMock(
            side_effect=[MagicMock(status_code=502, text="Bad Gateway"), stored(1)]
        )
        self.client.upload_file("repo1", "/test", "f", b"x", replace=True)
        self.assertEqual(self.client.session.post.call_count, 2)
        self.assertGreaterEqual(self.client.session.post.call_args.kwargs["timeout"][1], 600)

    def test_upload_file_retries_refreshes_upload_link(self):
        self.client.dir_exists = MagicMock(return_value=True)
        link1 = '"https://seafile.example.com/seafhttp/upload/link1"'
        link2 = '"https://seafile.example.com/seafhttp/upload/link2"'
        self.client.session.get = MagicMock(side_effect=[
            MagicMock(status_code=200, text=link1),
            MagicMock(status_code=200, text=link2),
        ])
        resp_fail = MagicMock(status_code=500, text="Internal Error")
        resp_ok = stored(7)
        self.client.session.post = MagicMock(side_effect=[resp_fail, resp_ok])

        bio = io.BytesIO(b"payload")
        self.client.upload_file("repo1", "/test", "file.txt", bio, replace=True)
        self.assertEqual(self.client.session.post.call_count, 2)
        second_post_url = self.client.session.post.call_args_list[1][0][0]
        self.assertIn("link2", second_post_url)

    def test_upload_file_with_string_payload_encoded_to_utf8(self):
        self.client.session.get = MagicMock(return_value=MagicMock(status_code=200, text='"https://seafile.example.com/seafhttp/upload-api/123"'))
        with patch.object(self.client, "_upload") as mock_upload:
            mock_upload.return_value = True
            self.client.upload_file("repo1", "/seafile", "ref.txt", "ref: refs/heads/main\n", replace=True)
            mock_upload.assert_called_once_with(
                "repo1", "/seafile", "ref.txt", b"ref: refs/heads/main\n", True, None
            )

    def test_upload_file_single_line_string_not_probed_as_path(self):
        with patch.object(self.client, "_upload") as mock_upload:
            mock_upload.return_value = True
            # Even if a file named 'pyproject.toml' exists in CWD, passing it as a string
            # must upload the string literal bytes rather than reading the file (N-16)
            self.client.upload_file("repo1", "/seafile", "ref.txt", "pyproject.toml", replace=True)
            mock_upload.assert_called_once_with(
                "repo1", "/seafile", "ref.txt", b"pyproject.toml", True, None
            )

    def test_client_username_stored_and_passed(self):
        c = SeafileClient(server_url="https://seafile.example.com", token="tok", username="dev@example.com")
        self.assertEqual(c.username, "dev@example.com")


class TestStreamingTransfers(unittest.TestCase):
    """Large payloads must stream, not be materialised in RAM (#4).

    The docs advertise multi-gigabyte LFS objects, but the client read the whole
    file into a `bytes` object and then handed those bytes to `requests` --
    roughly twice the object size in RAM, which is precisely the case LFS exists
    for.  A file object streams from disk and, because it supports seek/tell,
    still gives `requests` a Content-Length.
    """

    def setUp(self):
        self.client = SeafileClient(
            server_url="https://seafile.example.com", token="test-tok"
        )
        self.client.dir_exists = MagicMock(return_value=True)
        self.client.session.get = MagicMock(
            return_value=MagicMock(
                status_code=200,
                text='"https://seafile.example.com/seafhttp/upload/xyz"',
            )
        )

    def _capture_upload(self):
        """Capture the multipart payload handed to the transfer."""
        captured = {}

        def fake_post(url, files=None, data=None, **kwargs):
            if files and "file" in files:
                payload = files["file"][1]
            elif hasattr(data, "file_obj"):
                payload = data.file_obj
                if hasattr(data, "read"):
                    _ = data.read()
            else:
                payload = data
            captured["payload"] = payload
            # Read it while the caller's `with open(...)` is still holding it.
            if hasattr(payload, "read"):
                if hasattr(payload, "seek"):
                    payload.seek(0)
                captured["content"] = payload.read()
            else:
                captured["content"] = payload
            return stored(len(captured["content"]))

        self.client.session.post = MagicMock(side_effect=fake_post)
        return captured

    def test_streaming_multipart_memory_bounded(self):
        """StreamingMultipartFile must not buffer large files into RAM."""
        import tracemalloc
        from git_remote_seafile.client import StreamingMultipartFile
        with tempfile.NamedTemporaryFile(delete=False) as tf:
            tf.write(b"0" * (16 * 1024 * 1024))
            temp_path = Path(tf.name)

        try:
            tracemalloc.start()
            with open(temp_path, "rb") as fh:
                mp = StreamingMultipartFile(
                    fields={"parent_dir": "/x", "replace": "1"},
                    file_field="file",
                    filename="16mb.bin",
                    file_obj=fh,
                    file_size=16 * 1024 * 1024,
                )
                _, peak = tracemalloc.get_traced_memory()
                # Peak memory while preparing the streaming object should be tiny (< 1 MB for a 16 MB file)
                self.assertLess(peak, 1024 * 1024)
                self.assertEqual(len(mp), len(mp.header) + 16 * 1024 * 1024 + len(mp.footer))
        finally:
            tracemalloc.stop()
            temp_path.unlink(missing_ok=True)

    def test_upload_from_a_path_streams_a_file_object(self):
        captured = self._capture_upload()

        with tempfile.NamedTemporaryFile(delete=False) as tf:
            tf.write(b"LARGE-LFS-PAYLOAD")
            path = Path(tf.name)
        try:
            self.client.upload_file("repo1", "/lfs", "oid", path, replace=True)
        finally:
            path.unlink(missing_ok=True)

        self.assertNotIsInstance(
            captured["payload"], (bytes, bytearray),
            "the file must be handed over as a file object, not read into bytes",
        )
        self.assertTrue(hasattr(captured["payload"], "read"))
        self.assertEqual(captured["content"], b"LARGE-LFS-PAYLOAD")

    def test_upload_still_accepts_bytes(self):
        """Small payloads (packfiles, refs) keep working unchanged."""
        captured = self._capture_upload()
        self.client.upload_file("repo1", "/seafile", "test.txt", b"content", replace=True)
        # The bytes are framed like every other upload (one multipart framing, one length rule), so the transfer layer
        # sees a reader over them: what matters is what is sent.
        self.assertEqual(captured["content"], b"content")

    def test_streaming_multipart_file_progress_callback(self):
        """StreamingMultipartFile invokes progress callback as chunks are read."""
        from git_remote_seafile.client import StreamingMultipartFile
        calls = []

        def on_progress(transferred, total):
            calls.append((transferred, total))

        raw_data = b"HELLO_STREAMING_PROGRESS"
        stream = io.BytesIO(raw_data)
        mp = StreamingMultipartFile(
            fields={"parent_dir": "/x", "replace": "1"},
            file_field="file",
            filename="data.bin",
            file_obj=stream,
            file_size=len(raw_data),
            progress_callback=on_progress,
        )

        read_data = []
        while True:
            chunk = mp.read(8)
            if not chunk:
                break
            read_data.append(chunk)

        full_content = b"".join(read_data)
        self.assertIn(raw_data, full_content)
        self.assertTrue(len(calls) > 0)
        self.assertEqual(calls[-1], (len(raw_data), len(raw_data)))

    def test_upload_bytes_triggers_progress_callback(self):
        calls = []
        def on_progress(transferred, total):
            calls.append((transferred, total))

        captured = self._capture_upload()
        self.client.upload_file(
                "repo1", "/test", "file.txt", b"12345", progress_callback=on_progress, replace=True
            )
        self.assertEqual(captured.get("content"), b"12345")
        self.assertEqual(calls, [(5, 5)])

    def test_streaming_multipart_file_seek_stateless(self):
        """Seeking/rewinding must calculate transferred progress statelessly."""
        from git_remote_seafile.client import StreamingMultipartFile
        calls = []
        def on_progress(transferred, total):
            calls.append((transferred, total))

        raw_data = b"0123456789"
        stream = io.BytesIO(raw_data)
        mp = StreamingMultipartFile(
            fields={},
            file_field="file",
            filename="data.bin",
            file_obj=stream,
            file_size=len(raw_data),
            progress_callback=on_progress,
        )
        # Read entire stream
        _ = mp.read()
        self.assertEqual(calls[-1], (10, 10))

        # Rewind to start as happens on HTTP redirect/retry
        mp.seek(0)
        calls.clear()
        _ = mp.read()
        # After rewind, progress must report 10 again, not 20
        self.assertEqual(calls[-1], (10, 10))

    def test_streaming_multipart_sanitizes_header_parameters(self):
        from git_remote_seafile.client import StreamingMultipartFile
        stream = io.BytesIO(b"data")
        mp = StreamingMultipartFile(
            fields={"bad\r\nname": "value", "quoted": 'a"b'},
            file_field='file"field',
            filename='exploit"test\r\n.bin',
            file_obj=stream,
            file_size=4,
        )
        hdr = mp.header.decode("utf-8")
        self.assertNotIn("\r\nname", hdr)
        self.assertIn('name="badname"', hdr)
        self.assertIn('name="quoted"', hdr)
        self.assertIn('name="file\\"field"', hdr)
        self.assertIn('filename="exploit\\"test.bin"', hdr)

    def test_streaming_multipart_respects_nonzero_file_tell_offset(self):
        from git_remote_seafile.client import StreamingMultipartFile
        stream = io.BytesIO(b"0123456789ABCDEF")
        stream.seek(5)  # Offset at '5'
        mp = StreamingMultipartFile(
            fields={},
            file_field="file",
            filename="data.bin",
            file_obj=stream,
            file_size=5,
        )
        content = mp.read()
        self.assertIn(b"56789", content)
        self.assertNotIn(b"01234", content)

    def test_download_file_to_triggers_progress_callback(self):
        calls = []
        def on_progress(transferred, total):
            calls.append((transferred, total))

        self.client.session.get.return_value = MagicMock(
            status_code=200, text='"https://seafile.example.com/seafhttp/files/abc"'
        )
        fake_transfer_resp = MagicMock(status_code=200)
        fake_transfer_resp.headers = {"Content-Length": "12"}
        fake_transfer_resp.iter_content.return_value = [b"chunk1", b"chunk2"]
        with patch.object(self.client, "_transfer_session") as mock_ts:
            mock_sess = MagicMock()
            mock_sess.get.return_value = fake_transfer_resp
            mock_ts.return_value = mock_sess

            with tempfile.NamedTemporaryFile(delete=False) as tf:
                dest_path = Path(tf.name)
            try:
                ok = self.client.download_file_to(
                    "repo1", "/path/file.bin", dest_path, progress_callback=on_progress
                )
                self.assertTrue(ok)
                self.assertEqual(calls, [(6, 12), (12, 12)])
            finally:
                dest_path.unlink(missing_ok=True)

    def test_server_time_offset_from_date_header(self):
        """HTTP Date header passively calibrates estimated server time."""
        from email.utils import formatdate
        resp = MagicMock()
        resp.headers = {"Date": formatdate(time.time() + 100, usegmt=True)}
        self.client._record_server_date_header(resp)
        self.assertAlmostEqual(self.client.get_server_time(), time.time() + 100, delta=2)

    def test_server_time_median_filtering(self):
        from email.utils import formatdate
        self.client._server_time_offsets = []
        now = time.time()
        for delta in [10.0, 100.0, 10.0, 11.0, 10.0]:
            resp = MagicMock()
            resp.headers = {"Date": formatdate(now + delta, usegmt=True)}
            self.client._record_server_date_header(resp)
        # Median of [10, 10, 10, 11, 100] is 10
        self.assertAlmostEqual(self.client.get_server_time(), now + 10, delta=2)

    def test_download_file_to_streams_to_disk(self):
        payload = MagicMock(status_code=200)
        payload.iter_content = MagicMock(side_effect=lambda chunk_size: iter([b"AAA", b"BBB", b""]))
        self.client.session.get = MagicMock(
            side_effect=[
                MagicMock(
                    status_code=200,
                    text='"https://seafile.example.com/seafhttp/files/1/a.bin"',
                ),
                payload,
            ]
        )

        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "nested" / "a.bin"
            self.assertTrue(self.client.download_file_to("repo1", "/a.bin", dest))
            self.assertEqual(dest.read_bytes(), b"AAABBB")

        transfer_kwargs = self.client.session.get.call_args_list[1].kwargs
        self.assertTrue(
            transfer_kwargs.get("stream"),
            "without stream=True requests buffers the whole body in memory",
        )
        payload.close.assert_called_once()

    def test_download_file_to_stops_at_the_size_the_caller_expects(self):
        """A restore knows the object's size from the manifest; a lying server cannot fill the disk."""
        chunks = [b"A" * 10, b"B" * 10, b"C" * 10]
        payload = MagicMock(status_code=200, headers={})
        payload.iter_content = MagicMock(side_effect=lambda chunk_size: iter(chunks))
        self.client.session.get = MagicMock(
            side_effect=[
                MagicMock(status_code=200, text='"https://seafile.example.com/seafhttp/files/1/a.bin"'),
                payload,
            ]
        )
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "a.bin"
            with self.assertRaises(SeafileAPIError) as ctx:
                self.client.download_file_to("repo1", "/a.bin", dest, max_bytes=15)
            self.assertIn("download stopped", str(ctx.exception))
            self.assertLessEqual(dest.stat().st_size, 15, "bytes past the expected size were written")

    def test_download_file_to_refuses_a_declared_length_over_the_expected_size(self):
        payload = MagicMock(status_code=200, headers={"Content-Length": "5000"})
        payload.iter_content = MagicMock(side_effect=AssertionError("body must not be read"))
        self.client.session.get = MagicMock(
            side_effect=[
                MagicMock(status_code=200, text='"https://seafile.example.com/seafhttp/files/1/a.bin"'),
                payload,
            ]
        )
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(SeafileAPIError):
                self.client.download_file_to("repo1", "/a.bin", Path(td) / "a.bin", max_bytes=100)

    def test_download_file_to_reports_a_missing_object(self):
        self.client.session.get = MagicMock(return_value=MagicMock(status_code=404))
        with tempfile.TemporaryDirectory() as td:
            self.assertFalse(
                self.client.download_file_to("repo1", "/missing.bin", Path(td) / "x")
            )

    def test_a_path_upload_transmits_the_file_over_a_real_socket(self):
        """The mechanism assertions above need one real transfer behind them.

        A file object is what lets `requests` set Content-Length; if it silently
        fell back to chunked encoding the upload would still "work" against a
        mock and fail against a real server.
        """
        import http.server
        import threading

        received = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                port = self.server.server_address[1]
                body = json.dumps(f"http://127.0.0.1:{port}/upload/xyz").encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                received["body"] = self.rfile.read(length)
                received["content_length"] = length
                received["transfer_encoding"] = self.headers.get("Transfer-Encoding")
                # the server's list of what it stored: the size of the one file in the body
                part = received["body"].split(b"\r\n\r\n")
                size = max(len(piece.rsplit(b"\r\n--", 1)[0]) for piece in part[1:])
                reply = json.dumps([{"name": "f", "id": "0" * 40, "size": size}]).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            client = SeafileClient(
                server_url=f"http://127.0.0.1:{server.server_address[1]}", token="t"
            )
            client.dir_exists = MagicMock(return_value=True)

            with tempfile.NamedTemporaryFile(delete=False) as tf:
                tf.write(b"STREAMED-PAYLOAD-BYTES")
                path = Path(tf.name)
            try:
                client.upload_file("repo1", "/lfs", "oid.bin", path, replace=True)
            finally:
                path.unlink(missing_ok=True)
        finally:
            server.shutdown()
            server.server_close()

        self.assertIn(b"STREAMED-PAYLOAD-BYTES", received["body"])
        self.assertGreater(received["content_length"], 0)
        self.assertIsNone(
            received["transfer_encoding"],
            "a seekable file object should give requests a Content-Length, not chunked encoding",
        )


    def test_a_source_that_shrinks_fails_loudly_instead_of_sending_a_short_body(self):
        # The regression: read() returned b"" once the source ran out, which
        # urllib3 reads as EOF -- so requests sent the declared
        # Content-Length with a *shorter* body and nothing raised anywhere.
        # The server was left hanging on the shortfall or rejecting corrupt
        # multipart, and the caller saw neither.
        payload = io.BytesIO(b"short")
        mp = StreamingMultipartFile(
            fields={"parent_dir": "/x"},
            file_field="file",
            filename="f.pack",
            file_obj=payload,
            file_size=10_000,  # declared far more than the source holds
        )
        with self.assertRaises(SeafileAPIError) as ctx:
            while True:
                if mp.read(64 * 1024) == b"":
                    break  # a well-formed stream ends; a short one must raise first
        self.assertIn("ended after", str(ctx.exception))
        self.assertIn("5 of 10000 bytes", str(ctx.exception))

    def test_a_well_formed_stream_still_reads_to_exact_end(self):
        # the control for the guard above: a source matching its declared
        # size reads header+body+footer exactly, then a clean b""
        payload = io.BytesIO(b"exactly-ten")
        mp = StreamingMultipartFile(
            fields={"parent_dir": "/x"},
            file_field="file",
            filename="f.pack",
            file_obj=payload,
            file_size=len(b"exactly-ten"),
        )
        delivered = mp.read(1024 * 1024)
        self.assertEqual(len(delivered), mp.total_len)
        self.assertEqual(mp.read(1024), b"")


class TestTransferSession(unittest.TestCase):
    """File transfers must reuse the session -- but not its credentials (#7).

    Reusing the session buys connection reuse, the `verify`/proxy settings and
    the retry adapter.  It must not also send the account token to whatever host
    a returned link names: download and upload links carry their own short-lived
    token, and a clustered deployment serves them from a different host.
    """

    def setUp(self):
        self.client = SeafileClient(
            server_url="https://seafile.example.com", token="test-tok"
        )

    def test_a_same_host_link_uses_the_api_session(self):
        url = "https://seafile.example.com/seafhttp/files/abc/file.pack?token=xyz"
        self.assertIs(self.client._transfer_session(url), self.client.session)
        self.assertEqual(
            self.client.session.headers.get("Authorization"), "Token test-tok"
        )

    def test_a_foreign_host_link_uses_a_credential_free_session(self):
        url = "https://storage-node.example.net:8082/seafhttp/files/abc/file.pack?token=xyz"
        session = self.client._transfer_session(url)
        self.assertIsNot(session, self.client.session)
        self.assertIsNone(
            session.headers.get("Authorization"),
            "the account token must not follow a link to another host",
        )

    def test_a_transfer_to_a_foreign_host_carries_no_token(self):
        """End to end: the header actually sent must not be the account token."""
        link = '"https://storage-node.example.net:8082/seafhttp/files/abc/file.pack"'
        self.client.force_file_host = False

        self.client.session.get = MagicMock(
            return_value=MagicMock(status_code=200, text=link)
        )
        captured = {}

        def fake_get(url, **kwargs):
            captured["headers"] = kwargs.get("headers")
            captured["url"] = url
            return MagicMock(status_code=200, content=b"PACK")

        # Only the foreign session is exercised for the transfer.
        self.client._file_session.get = MagicMock(side_effect=fake_get)

        self.assertEqual(self.client.get_file_bytes("repo1", "/a.pack"), b"PACK")
        self.assertEqual(captured["url"], link.strip('"'))
        sent = captured["headers"] or {}
        self.assertNotIn("Authorization", sent)
        # ...and the foreign session has none in its defaults either, which is
        # what `requests` would merge in.
        self.assertIsNone(self.client._file_session.headers.get("Authorization"))

    def test_both_sessions_carry_a_retry_adapter(self):
        from requests.adapters import HTTPAdapter

        for session in (self.client.session, self.client._file_session):
            for scheme in ("http://", "https://"):
                adapter = session.get_adapter(f"{scheme}example.com/")
                self.assertIsInstance(adapter, HTTPAdapter)
                self.assertGreater(adapter.max_retries.total, 0)

    def test_the_retry_policy_retries_blips_but_never_uploads(self):
        """The policy, read off the mounted adapter.

        `is_retry` is the predicate urllib3 actually consults before re-issuing
        a request -- `increment` merely decrements the budget and would say yes
        to anything.
        """
        retry = self.client.session.get_adapter("https://example.com/").max_retries

        # A 503 on a download is a blip worth retrying...
        self.assertTrue(retry.is_retry("GET", 503))
        # ...but a 404 is a real answer, not a blip.
        self.assertFalse(retry.is_retry("GET", 404))
        # ...and an upload must never be re-sent: a retried POST can duplicate
        # work we then cannot undo.  urllib3's default set excludes POST; this
        # asserts we did not widen it.
        self.assertFalse(retry.is_retry("POST", 503))
        # `raise_on_status=False` keeps the final response returnable, so the
        # callers' status-code handling is unchanged.
        self.assertFalse(retry.raise_on_status)


class TestTransferLinksAreNotTrustedBlindly(unittest.TestCase):
    """A returned link is server output: it may not choose where the token goes."""

    def setUp(self):
        self.client = SeafileClient(server_url="http://api-host:8000", token="test-tok")

    def test_a_backslash_authority_does_not_borrow_the_api_hosts_identity(self):
        # urlparse reads the host as api-host:8000; urllib3 connects to "other".
        link = "http://other\\@api-host:8000/seafhttp/files/t/x"
        self.assertIsNot(self.client._transfer_session(link), self.client.session)

    def test_a_link_with_an_ambiguous_authority_is_refused_outright(self):
        for link in (
            "http://other\\@api-host:8000/seafhttp/files/t/x",
            "http://user:pw@api-host:8000/seafhttp/files/t/x",
            "http://api-host:8000\x00.evil/seafhttp/files/t/x",
        ):
            with self.assertRaises(SeafileAPIError):
                self.client._adjust_url(link)

    def test_an_ordinary_link_still_passes(self):
        link = "http://api-host:8000/seafhttp/files/t/x.pack"
        self.assertEqual(self.client._adjust_url(link), link)
        self.assertIs(self.client._transfer_session(link), self.client.session)
        rel = "/seafhttp/files/t/x.pack"
        self.assertTrue(self.client._adjust_url(rel).startswith("http://api-host:8000/"))

    def test_a_transfer_failure_does_not_print_the_link_token(self):
        import requests

        link = "http://api-host:8000/seafhttp/files/SECRETTOKEN/x.pack?token=SECRETTOKEN"
        self.client.session.get = MagicMock(
            side_effect=requests.ConnectionError(
                "HTTPConnectionPool(host='api-host', port=8000): Max retries exceeded with url: "
                "/seafhttp/files/SECRETTOKEN/x.pack?token=SECRETTOKEN (Caused by NewConnectionError)"
            )
        )
        with self.assertRaises(SeafileAPIError) as ctx:
            self.client._xfer("get", link, timeout=1)
        self.assertNotIn("SECRETTOKEN", str(ctx.exception))
        self.assertIn("ConnectionError", str(ctx.exception))
        self.assertIn("http://api-host:8000", str(ctx.exception))

    def test_an_upload_failure_does_not_print_the_link_token(self):
        import requests

        self.client.session.post = MagicMock(
            side_effect=requests.ConnectionError(
                "Max retries exceeded with url: /upload-api/SECRETTOKEN?ret-json=1 (reset)"
            )
        )
        self.client.session.get = MagicMock(
            return_value=MagicMock(status_code=200, text='"http://api-host:8000/upload-api/SECRETTOKEN"')
        )
        with self.assertRaises(SeafileAPIError) as ctx:
            self.client.upload_file("repo1", "/d", "f.bin", b"abc", replace=True)
        self.assertNotIn("SECRETTOKEN", str(ctx.exception))


class TestTransferRetries(unittest.TestCase):
    """A blip mid-transfer must not fail the whole fetch (#7).

    Driven against a real socket on purpose: the retry adapter lives inside
    `requests`/`urllib3`, so a mocked session would prove nothing about whether
    a transient failure is actually retried.
    """

    @staticmethod
    def _start_server(payload_statuses):
        """Start a stub server; `payload_statuses` is consumed per payload GET."""
        import http.server
        import threading

        seen = {"payload": 0, "api": 0}

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                port = self.server.server_address[1]
                if "/api2/repos/" in self.path:
                    seen["api"] += 1
                    body = json.dumps(
                        f"http://127.0.0.1:{port}/seafhttp/files/abc/a.pack"
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                seen["payload"] += 1
                idx = min(seen["payload"] - 1, len(payload_statuses) - 1)
                code = payload_statuses[idx]
                body = b"PACKBYTES" if code == 200 else b""
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server, seen

    def _client(self, server):
        port = server.server_address[1]
        return SeafileClient(server_url=f"http://127.0.0.1:{port}", token="test-tok")

    def test_a_transient_503_is_retried_and_the_download_succeeds(self):
        server, seen = self._start_server([503, 503, 200])
        try:
            client = self._client(server)
            self.assertEqual(client.get_file_bytes("repo1", "/a.pack"), b"PACKBYTES")
            self.assertEqual(
                seen["payload"], 3, "the two 503s should have been retried"
            )
        finally:
            server.shutdown()
            server.server_close()

    def test_a_persistent_failure_still_surfaces_as_an_api_error(self):
        """Retries must not change what a real failure looks like.

        With `raise_on_status=False` the exhausted retry returns the last
        response rather than raising, so the caller still turns it into the
        same SeafileAPIError -- not a urllib3 RetryError leaking out.
        """
        server, seen = self._start_server([503])
        try:
            client = self._client(server)
            with self.assertRaises(SeafileAPIError):
                client.get_file_bytes("repo1", "/a.pack")
            self.assertEqual(seen["payload"], 4, "one attempt plus three retries")
        finally:
            server.shutdown()
            server.server_close()


class TestTransferAbortedPassthrough(unittest.TestCase):
    """A callback that means to stop the transfer must not be swallowed.

    The streaming upload swallows ordinary callback errors (a monitoring hiccup
    must not kill a multi-gigabyte push).  The helper raises TransferAborted
    when the lease is provably lost; that one goes through.
    """

    def test_read_raises_transfer_aborted_from_the_callback(self):
        from git_remote_seafile.client import StreamingMultipartFile, TransferAborted
        import io

        def abort(_transferred, _total):
            raise TransferAborted("aborting the upload: lost")

        mp = StreamingMultipartFile(
            fields={"parent_dir": "/x"},
            file_field="file",
            filename="a.bin",
            file_obj=io.BytesIO(b"0123456789"),
            file_size=10,
            progress_callback=abort,
        )
        # Reading into the file body runs the callback, which aborts.
        with self.assertRaises(TransferAborted):
            mp.read(len(mp.header) + 10)

    def test_read_swallows_ordinary_callback_errors(self):
        from git_remote_seafile.client import StreamingMultipartFile
        import io

        def hiccup(_transferred, _total):
            raise RuntimeError("monitoring glitch")

        mp = StreamingMultipartFile(
            fields={"parent_dir": "/x"},
            file_field="file",
            filename="a.bin",
            file_obj=io.BytesIO(b"0123456789"),
            file_size=10,
            progress_callback=hiccup,
        )
        self.assertEqual(len(mp.read(mp.total_len)), mp.total_len)


class TestSeafileClientOperations(unittest.TestCase):
    def test_mkdir_p_and_delete_entry(self):
        client = SeafileClient(server_url="https://seafile.example.com", token="fake_token", timeout=10)
        client.session = MagicMock()

        # Mock mkdir response
        client.session.post.return_value = MagicMock(status_code=200)
        # dir_exists() now answers False only on an explicit 404 (anything else
        # raises), so a mocked GET has to say 404 rather than fall through to an
        # unset MagicMock status_code.
        client.session.get.return_value = MagicMock(status_code=404)
        client.mkdir_p("repo1", "/a/b/c")

        # Mock delete response: 200 on /file/
        client.session.delete.return_value = MagicMock(status_code=200)
        client.delete_entry("repo1", "/refs/heads/feature")

        # Mock fallback: 404 on /file/, 200 on /dir/
        client.session.delete.side_effect = [MagicMock(status_code=404), MagicMock(status_code=200)]
        client.delete_entry("repo1", "/somedir")

        # Mock failure on both
        client.session.delete.side_effect = None
        client.session.delete.return_value = MagicMock(status_code=500)
        with self.assertRaises(SeafileAPIError):
            client.delete_entry("repo1", "/refs/heads/feature")

    def test_dir_exists_and_duplicate_prevention(self):
        client = SeafileClient(server_url="https://seafile.example.com", token="fake_token", timeout=10)
        client.session = MagicMock()

        # Root always exists without HTTP call
        self.assertTrue(client.dir_exists("repo1", "/"))
        self.assertEqual(client.session.get.call_count, 0)

        # Non-existing dir returns False
        client.session.get.return_value = MagicMock(status_code=404)
        self.assertFalse(client.dir_exists("repo1", "/new-folder"))

        # Existing dir returns True and caches
        client.session.get.return_value = MagicMock(status_code=200)
        self.assertTrue(client.dir_exists("repo1", "/existing-folder"))
        self.assertIn(("repo1", "/existing-folder"), client._known_dirs)

        # Second check hits cache (no GET call)
        get_calls_before = client.session.get.call_count
        self.assertTrue(client.dir_exists("repo1", "/existing-folder"))
        self.assertEqual(client.session.get.call_count, get_calls_before)

        # mkdir_p on already existing directory does NOT call POST mkdir
        client.session.post.reset_mock()
        client.mkdir_p("repo1", "/existing-folder")
        self.assertEqual(client.session.post.call_count, 0)

    def test_mkdir_p_fails_loudly_when_the_directory_was_not_created(self):
        """A rejected mkdir must not be reported as success.

        list_dir answers [] (never None) for a missing directory, so an
        emptiness test always passes: a failed mkdir used to be cached as
        created, after which every upload into it failed for no visible reason.
        """
        client = SeafileClient(server_url="https://seafile.example.com", token="fake_token", timeout=10)
        client.session = MagicMock()

        # The directory does not exist and the server refuses to create it.
        client.session.get.return_value = MagicMock(status_code=404)
        client.session.post.return_value = MagicMock(status_code=500, text="boom")

        with self.assertRaises(SeafileAPIError):
            client.mkdir_p("repo1", "/a/b")

        self.assertNotIn(("repo1", "/a/b"), client._known_dirs)

    def test_mkdir_p_succeeds_when_the_directory_appears_concurrently(self):
        """A rejected mkdir is still fine if the directory turns up anyway."""
        client = SeafileClient(server_url="https://seafile.example.com", token="fake_token", timeout=10)
        client.session = MagicMock()

        # First existence check says "absent"; the parent is listed (its names
        # before the mkdir); the mkdir is rejected; the follow-up check finds it
        # (someone else created it in between).
        client.session.get.side_effect = [
            MagicMock(status_code=404),
            MagicMock(status_code=404),
            MagicMock(status_code=200),
        ]
        client.session.post.return_value = MagicMock(status_code=500, text="boom")

        client.mkdir_p("repo1", "/a")
        self.assertIn(("repo1", "/a"), client._known_dirs)

    def test_repo_listing_with_non_object_elements_is_survivable(self):
        """A broken or hostile /api2/repos/ answer must not raise AttributeError.

        The listing's elements were indexed with `.get` unchecked, so one
        string in the array escaped as "'str' object has no attribute 'get'"
        with no hint it was the server's answer (REVIEW.sonnet-5.5 C5).
        """
        listing = MagicMock(status_code=200)
        listing.json.return_value = ["not a library", {"id": "r1", "name": "lib"}]
        client = SeafileClient(server_url="https://seafile.example.com", token="t")
        client.session = MagicMock()
        client.session.get.return_value = listing
        self.assertEqual(client.get_repo_id("lib"), "r1")

        listing.json.return_value = ["still not a library"]
        client2 = SeafileClient(server_url="https://seafile.example.com", token="t")
        client2.session = MagicMock()
        client2.session.get.return_value = listing
        with self.assertRaises(SeafileAPIError):
            client2.get_repo_id("lib")

    def _mkdir_with_siblings(self, siblings, copy_listing, before=None, copy_status=200,
                             leaf=".git-lock.d", layout_root=None, risk=None):
        """``mkdir_p("/r/<leaf>")`` where the parent then lists *siblings*.

        *before* is what the parent listed ahead of the mkdir (by default *siblings*
        without any ``(N)`` copy: the copy is the mkdir's own).  Returns the client and
        the paths it deleted.  *copy_listing* is what a copy lists as, with *copy_status*.
        """
        client = SeafileClient(server_url="https://seafile.example.com", token="fake_token", timeout=10)
        client.layout_root = layout_root
        client.session = MagicMock()
        client._known_dirs.add(("repo1", "/r"))
        if before is None:
            before = [e for e in siblings if "(" not in e["name"]]
        parent_listings = []

        def get(url, timeout=None, **_kw):
            url = url.split("&_=")[0]          # the one-off every listing carries
            if f"p=/r/{leaf}" in url and "(" not in url and "%28" not in url:
                return MagicMock(status_code=404)  # the directory does not exist yet
            if not url.endswith("p=/r") and copy_status != 200:
                return MagicMock(status_code=copy_status)
            resp = MagicMock(status_code=200)
            if url.endswith("p=/r"):
                parent_listings.append(url)
                resp.json.return_value = before if len(parent_listings) == 1 else siblings
            else:
                resp.json.return_value = copy_listing
            return resp

        client.session.get.side_effect = get
        client.session.post.return_value = MagicMock(status_code=201, text="success")
        client.hidden_history_risk = lambda *args, **kw: risk          # type: ignore[method-assign]
        deleted = []

        def delete(url, timeout=None):
            deleted.append(url)
            return MagicMock(status_code=200 if copy_status == 200 else 404)

        client.session.delete.side_effect = delete
        client.mkdir_p("repo1", f"/r/{leaf}")
        return client, deleted

    def test_mkdir_p_removes_the_empty_copy_a_simultaneous_create_left(self):
        """Seafile's mkdir on a taken name succeeds and makes a copy beside it.

        Two first pushes at once on Pro 13.0.29 left ``.git-lock (1).d`` beside
        ``.git-lock.d``: the number goes before the extension, so the old check
        for ``.git-lock.d (`` never saw it.  Nothing addresses the copy (every
        request names the directory by path, and both clients queued in the one
        lock directory), so an empty copy is removed and the push carries on.
        """
        siblings = [{"type": "dir", "name": ".git-lock.d"}, {"type": "dir", "name": ".git-lock (1).d"},
                    {"type": "dir", "name": "objects"}]
        client, deleted = self._mkdir_with_siblings(siblings, copy_listing=[])
        self.assertEqual(len(deleted), 1, deleted)
        self.assertIn(quote("/r/.git-lock (1).d", safe="/"), deleted[0])
        self.assertIn(("repo1", "/r/.git-lock.d"), client._known_dirs)

    def test_mkdir_p_leaves_a_copy_that_holds_something_and_says_so(self):
        siblings = [{"type": "dir", "name": ".git-lock.d"}, {"type": "dir", "name": ".git-lock (2).d"}]
        err = io.StringIO()
        with patch("sys.stderr", err):
            client, deleted = self._mkdir_with_siblings(
                siblings, copy_listing=[{"type": "file", "name": "x.json"}]
            )
        self.assertEqual(deleted, [])
        self.assertIn(".git-lock (2).d", err.getvalue())
        self.assertIn(("repo1", "/r/.git-lock.d"), client._known_dirs)

    def test_mkdir_p_never_removes_a_copy_named_folder_that_was_there_before(self):
        """Review 4f1cdd4 (opus-5.5, deepseek-v4.1-flash, glm-5.3 G2.1): every empty
        ``<name> (N)`` beside the new folder was taken for this mkdir's copy, so a
        person's own empty ``app (1)``, or another repository of that name mid first
        push, was deleted.  Only a name the mkdir made appear is removed."""
        siblings = [{"type": "dir", "name": ".git-lock.d"}, {"type": "dir", "name": ".git-lock (1).d"}]
        err = io.StringIO()
        with patch("sys.stderr", err):
            _client, deleted = self._mkdir_with_siblings(
                siblings, copy_listing=[], before=[{"type": "dir", "name": ".git-lock (1).d"}]
            )
        self.assertEqual(deleted, [])
        self.assertNotIn("two clients", err.getvalue())

    def test_a_copy_of_a_folder_the_helper_does_not_own_is_named_not_removed(self):
        """Only the helper's own layout folders (``.git-lock.d``, ``refs``, ``pack`` ...)
        have copies removed.  A folder a person names -- the repository path, a branch
        namespace, a payload view -- may sit among their own files, and a copy of it is
        only litter, so it is named and left (the maintainer's review of 0fca23d)."""
        for leaf in ("app", "feature", "photos"):
            with self.subTest(leaf=leaf):
                siblings = [{"type": "dir", "name": leaf}, {"type": "dir", "name": f"{leaf} (1)"}]
                err = io.StringIO()
                with patch("sys.stderr", err):
                    client, deleted = self._mkdir_with_siblings(siblings, copy_listing=[], leaf=leaf)
                self.assertEqual(deleted, [])
                self.assertIn(f"/r/{leaf} (1)", err.getvalue())
                self.assertIn("left", err.getvalue())
                self.assertIn(("repo1", f"/r/{leaf}"), client._known_dirs)

    def test_a_copy_is_left_when_the_account_may_not_see_the_whole_library(self):
        """Second reviewer H9 / W15: on Pro an empty listing of a folder may hide what a non-owner cannot see, and a folder delete removes it."""
        siblings = [{"type": "dir", "name": ".git-lock.d"}, {"type": "dir", "name": ".git-lock (1).d"}]
        err = io.StringIO()
        with patch("sys.stderr", err):
            _client, deleted = self._mkdir_with_siblings(siblings, copy_listing=[], risk="a folder permission can hide folders")
        self.assertEqual(deleted, [])
        self.assertIn("not the library's owner", err.getvalue())

    def test_every_layout_folder_has_its_copy_removed(self):
        from git_remote_seafile.client import _LAYOUT_DIR_NAMES

        for leaf in sorted(_LAYOUT_DIR_NAMES):
            with self.subTest(leaf=leaf):
                stem, dot, ext = leaf.rpartition(".")
                copy = f"{stem} (1).{ext}" if dot and stem else f"{leaf} (1)"
                siblings = [{"type": "dir", "name": leaf}, {"type": "dir", "name": copy}]
                _client, deleted = self._mkdir_with_siblings(siblings, copy_listing=[], leaf=leaf)
                self.assertEqual(len(deleted), 1, deleted)

    def test_a_repository_named_like_a_layout_folder_is_a_persons_folder(self):
        """Review 06cc623 (opus G3.1, glm G3.1, gemini G3.1a): the name alone decided, so
        a repository at ``lib/lfs`` or ``lib/db/ca`` had a copy of *itself* removed
        without the warning promised for a folder a person named."""
        from git_remote_seafile.client import _is_layout_dir

        self.assertFalse(_is_layout_dir("/lib", "lfs", root="/lib/lfs"))
        self.assertFalse(_is_layout_dir("/lib/db", "ca", root="/lib/db/ca"))
        self.assertTrue(_is_layout_dir("/lib/lfs", "refs", root="/lib/lfs"))
        self.assertTrue(_is_layout_dir("/lib/lfs/lfs", "ab", root="/lib/lfs"))
        err = io.StringIO()
        with patch("sys.stderr", err):
            _client, deleted = self._mkdir_with_siblings(
                [{"type": "dir", "name": "lfs"}, {"type": "dir", "name": "lfs (1)"}],
                copy_listing=[], leaf="lfs", layout_root="/r/lfs")
        self.assertEqual(deleted, [])
        self.assertIn("/r/lfs (1)", err.getvalue())

    def test_a_copy_beside_a_folder_whose_parent_could_not_be_listed_first_is_named(self):
        """Review 06cc623 (opus G3.1): with the listing before the mkdir failed, a copy
        was neither removed nor mentioned.  It is still never removed (it may be a
        folder that was there), but now it is named."""
        client = SeafileClient(server_url="https://seafile.example.com", token="t", timeout=10)
        listings = iter([SeafileAPIError("HTTP 502"),
                         [{"type": "dir", "name": "refs"}, {"type": "dir", "name": "refs (1)"}]])

        def list_dir(repo_id, path):
            answer = next(listings)
            if isinstance(answer, Exception):
                raise answer
            return answer
        client.list_dir = list_dir
        client.dir_exists = lambda repo_id, path: False
        client._known_dirs.add(("repo1", "/r"))
        client.session = MagicMock()
        client.session.post.return_value = MagicMock(status_code=201, text="success")
        client.delete_entry = MagicMock()
        err = io.StringIO()
        with patch("sys.stderr", err):
            client.mkdir_p("repo1", "/r/refs")
        client.delete_entry.assert_not_called()
        self.assertIn("/r/refs (1)", err.getvalue())

    def test_the_helper_and_the_lfs_agent_name_their_layout_root(self):
        from git_remote_seafile.helper import RemoteHelper
        from git_remote_seafile.lfs import LFSTransferAgent

        with patch("git_remote_seafile.helper.SeafileClient") as made:
            made.return_value = MagicMock()
            helper = RemoteHelper("origin", "seafile://lib/some/lfs")
        self.assertEqual(helper.client.layout_root, "/some/lfs")
        client = SeafileClient(server_url="https://seafile.example.com", token="t", timeout=10)
        LFSTransferAgent(client, "repo1", "/x/db/ca/")
        self.assertEqual(client.layout_root, "/x/db/ca")

    def test_a_branch_namespace_of_two_hex_names_is_not_a_fan_out_folder(self):
        """gemini-4-hydrogen-2-C2: ``refs/heads/ab/cd`` looked like ``lfs/ab/cd``, so an empty
        ``cd (1)`` beside a person's branch namespace was deleted instead of named."""
        from git_remote_seafile.client import _is_layout_dir

        self.assertFalse(_is_layout_dir("/myrepo/refs/heads/ab", "cd", root="/myrepo"))
        self.assertFalse(_is_layout_dir("/myrepo/refs/heads", "ab", root="/myrepo"))
        self.assertTrue(_is_layout_dir("/myrepo/lfs/ab", "cd", root="/myrepo"))
        self.assertTrue(_is_layout_dir("/myrepo/lfs", "ab", root="/myrepo"))
        self.assertTrue(_is_layout_dir("/myrepo/payload/objects", "0f", root="/myrepo"))

    def test_the_hex_fan_out_folders_are_layout_folders_and_lookalikes_are_not(self):
        from git_remote_seafile.client import _is_layout_dir

        self.assertTrue(_is_layout_dir("/r/lfs", "ab"))
        self.assertTrue(_is_layout_dir("/r/lfs/ab", "cd"))
        self.assertTrue(_is_layout_dir("/v/payload/objects", "0f"))
        self.assertTrue(_is_layout_dir("/r", ".git-lock.d"))
        self.assertFalse(_is_layout_dir("/r", "ab"))           # a person's own "ab"
        self.assertFalse(_is_layout_dir("/r/lfs", "AB"))       # the tool writes lower case
        self.assertFalse(_is_layout_dir("/r/lfs", "abc"))
        self.assertFalse(_is_layout_dir("/photos", "app"))

    def test_a_copy_the_other_client_already_removed_draws_no_warning(self):
        """Both clients of a race see the same copy; the second to delete finds it gone,
        which is what it wanted (deepseek-v4.1-flash G2.1)."""
        siblings = [{"type": "dir", "name": ".git-lock.d"}, {"type": "dir", "name": ".git-lock (1).d"}]
        err = io.StringIO()
        with patch("sys.stderr", err):
            self._mkdir_with_siblings(siblings, copy_listing=[], copy_status=404)
        self.assertNotIn("could not be removed", err.getvalue())

    def test_a_folder_403_names_the_permissions_and_other_statuses_do_not(self):
        """A Pro folder permission refuses with a bare ``Permission denied.``; on a push the
        message starts "Failed to acquire lock:", so the hint is what points at the folder."""
        client = SeafileClient(server_url="https://seafile.example.com", token="fake_token", timeout=10)
        client.session = MagicMock()
        denied = MagicMock(status_code=403, text='{"error_msg":"Permission denied."}')
        for call, verb in ((lambda: client.dir_exists("r", "/invisible"), "see"),
                           (lambda: client.list_dir("r", "/invisible"), "see")):
            client.session.get.return_value = denied
            with self.assertRaises(SeafileAPIError) as caught:
                call()
            self.assertIn(f"This account may not {verb} here", str(caught.exception))
            self.assertIn("Permission denied.", str(caught.exception))
        client.session.get.return_value = MagicMock(status_code=404)
        client.session.post.return_value = denied
        with self.assertRaises(SeafileAPIError) as caught:
            client.mkdir_p("r", "/read-only/new")
        self.assertIn("This account may not write here", str(caught.exception))
        client.session.get.return_value = MagicMock(status_code=502, text="Bad Gateway")
        with self.assertRaises(SeafileAPIError) as caught:
            client.dir_exists("r", "/x")
        self.assertNotIn("may not", str(caught.exception))

    def test_the_hidden_history_risk_is_named_only_on_pro_for_a_non_owner(self):
        """ROADMAP B2.  CE has no folder permissions; on Pro the owner is never restricted,
        and an account or owner the server does not report is a risk (cannot tell)."""
        def client_for(features, email, owner, library_status=200, detail_owner=None):
            client = SeafileClient(server_url="https://seafile.example.com", token="t", timeout=10)
            client.session = MagicMock()

            def get(url, timeout=None):
                resp = MagicMock(status_code=200)
                if url.endswith("/api2/server-info/"):
                    resp.json.return_value = {"features": features}
                elif url.endswith("/api2/account/info/"):
                    resp.json.return_value = {"email": email} if email else {}
                elif url.endswith("/api/v2.1/repos/r/"):
                    # The detail that names the owner (Pro 13.0.29); absent unless a test gives one.
                    resp.status_code = 200 if detail_owner else 404
                    resp.json.return_value = {"owner_email": detail_owner} if detail_owner else {}
                else:
                    resp.status_code = library_status
                    resp.json.return_value = {"owner": owner} if owner else {}
                return resp
            client.session.get.side_effect = get
            return client

        pro = ["seafile-basic", "seafile-pro"]
        self.assertIsNone(client_for(["seafile-basic"], "a@x", "b@x").hidden_history_risk("r"))
        self.assertIsNone(client_for(pro, "a@x", "a@x").hidden_history_risk("r"))
        # What the server really says to its owner (Pro 13.0.29).
        self.assertIsNone(client_for(pro, "a@x", "self").hidden_history_risk("r"))
        # A group (department) library has no owner account: say so, and do not send
        # anyone to "run it as the owner" (review 06cc623: opus D3, gemini A7b).
        from git_remote_seafile.client import owner_advice

        for owner in ("12@seafile_group", "$group:12"):
            with self.subTest(owner=owner):
                risk = client_for(pro, "a@x", owner).hidden_history_risk("r")
                self.assertIn("owned by a group", risk)
                advice = owner_advice(risk)
                self.assertIn("has no owner account", advice)
                self.assertNotIn("--allow", advice, "there is no way past it")
        # Measured on Pro 13.0.29 (ROADMAP Z22): /api2/repos/<id>/ says "share" to every non-owner,
        # group-owned or not; the v2.1 detail's owner_email is what tells them apart.
        risk = client_for(pro, "a@x", "share", detail_owner="1@seafile_group").hidden_history_risk("r")
        self.assertIn("owned by a group (1@seafile_group)", risk)
        self.assertIn("has no owner account", owner_advice(risk))
        risk = client_for(pro, "a@x", "share", detail_owner="b@x").hidden_history_risk("r")
        self.assertIn("(a@x) is not the library's owner (b@x)", risk, "the real owner, not 'share'")
        # The detail naming this very account is the owner, whatever ``/api2/`` said (review 8eb416b).
        self.assertIsNone(client_for(pro, "a@x", "share", detail_owner="a@x").hidden_history_risk("r"))
        risk = client_for(pro, "a@x", "share").hidden_history_risk("r")   # the detail is unavailable
        self.assertIn("(a@x) is not the library's owner (share)", risk)
        self.assertNotIn("owned by a group", risk)
        # The owner is still never asked about: api2 answers "self" and nothing more is read.
        self.assertIsNone(client_for(pro, "a@x", "self", detail_owner="1@seafile_group").hidden_history_risk("r"))
        self.assertIn("as the library's owner",
                      owner_advice("this account (a@x) is not the library's owner (b@x)"))
        risk = client_for(pro, "a@x", "b@x").hidden_history_risk("r")
        self.assertIn("(a@x) is not the library's owner (b@x)", risk)
        for email, owner, status in (("a@x", None, 200), (None, "b@x", 200), ("a@x", "a@x", 404)):
            with self.subTest(email=email, owner=owner, status=status):
                risk = client_for(pro, email, owner, status).hidden_history_risk("r")
                self.assertIn("did not say which account owns", risk)
        # No edition answer is "cannot tell", a risk (review 06cc623, deepseek G2.2, glm
        # G2.2: it read as CE, so a proxy blocking server-info turned the guard off).
        broken = SeafileClient(server_url="https://seafile.example.com", token="t", timeout=10)
        broken.session = MagicMock()
        broken.session.get.side_effect = requests.ConnectionError("down")
        self.assertIn("did not say which edition", broken.hidden_history_risk("r") or "")
        for answer in ({}, {"features": None}, ["seafile-pro"]):
            with self.subTest(answer=answer):
                odd = client_for(pro, "a@x", "b@x")
                inner = odd.session.get.side_effect

                def get(url, timeout=None, answer=answer, inner=inner):
                    if url.endswith("/api2/server-info/"):
                        resp = MagicMock(status_code=200)
                        resp.json.return_value = answer
                        return resp
                    return inner(url, timeout)
                odd.session.get.side_effect = get
                self.assertIn("did not say which edition", odd.hidden_history_risk("r") or "")
        # One failed answer is asked again: CE is not refused for a blip.
        answers = iter([requests.ConnectionError("blip")])
        flaky = client_for(["seafile-basic"], "a@x", "b@x")
        inner = flaky.session.get.side_effect

        def blip(url, timeout=None):
            if url.endswith("/api2/server-info/"):
                failure = next(answers, None)
                if failure is not None:
                    raise failure
            return inner(url, timeout)
        flaky.session.get.side_effect = blip
        self.assertIsNone(flaky.hidden_history_risk("r"))

    def test_a_seafile_copy_name_is_recognised_in_both_shapes(self):
        from git_remote_seafile.client import _is_seafile_copy_of

        self.assertTrue(_is_seafile_copy_of(".git-lock.d", ".git-lock (1).d"))
        self.assertTrue(_is_seafile_copy_of(".git-lock.d", ".git-lock.d (12)"))
        self.assertTrue(_is_seafile_copy_of("pack", "pack (1)"))
        self.assertTrue(_is_seafile_copy_of(".hidden", ".hidden (1)"))
        for other in (".git-lock.d", ".git-lock (x).d", ".git-lock (1).e", "pack (1) x", "pack(1)",
                      "objects"):
            self.assertFalse(_is_seafile_copy_of(".git-lock.d" if "lock" in other else "pack", other),
                             other)


class TestClientFailsLoudly(unittest.TestCase):
    """A12.10 / H-7 / H-8 -- three places the client answered a question it had
    not been given the answer to.

    "Does this directory exist?" on a 5xx, "did this download finish?" on a
    short body, and "what is the server's clock?" with no ``Date`` header.  Each
    now reports what it actually knows instead of guessing in the caller's
    favour.
    """

    def _client(self) -> SeafileClient:
        client = SeafileClient(
            server_url="https://seafile.example.com", token="fake_token", timeout=10
        )
        client.session = MagicMock()
        return client

    # -- H-7: dir_exists must not read "cannot tell" as "does not exist" ------

    def test_dir_exists_returns_false_only_on_an_explicit_404(self):
        client = self._client()
        client.session.get.return_value = MagicMock(status_code=404, text="")
        self.assertFalse(client.dir_exists("repo1", "/gone"))

    def test_dir_exists_raises_on_a_transient_error(self):
        client = self._client()
        client.session.get.return_value = MagicMock(status_code=503, text="busy")
        with self.assertRaises(SeafileAPIError):
            client.dir_exists("repo1", "/maybe")

    def test_dir_exists_and_list_dir_agree_on_a_5xx(self):
        """The two neighbours must not disagree about the same server state."""
        client = self._client()
        client.session.get.return_value = MagicMock(status_code=503, text="busy")
        with self.assertRaises(SeafileAPIError):
            client.dir_exists("repo1", "/maybe")
        client.session.get.return_value = MagicMock(status_code=503, text="busy")
        with self.assertRaises(SeafileAPIError):
            client.list_dir("repo1", "/maybe")

    # -- H-8: the local-clock fallback must not be silent ---------------------

    def test_get_server_time_warns_once_when_it_uses_the_local_clock(self):
        client = self._client()
        fake = io.StringIO()
        with patch("sys.stderr", fake):
            client.get_server_time()
            client.get_server_time()
        self.assertEqual(fake.getvalue().count("local clock"), 1)

    def test_get_server_time_uses_the_learned_offset_silently(self):
        client = self._client()
        client._server_time_offset = 100.0
        fake = io.StringIO()
        with patch("sys.stderr", fake):
            estimated = client.get_server_time()
        self.assertAlmostEqual(estimated, time.time() + 100, delta=2)
        self.assertEqual(fake.getvalue(), "")

    # -- A12.10: a short body is a failure, not a small file ------------------

    def _download_client(self, declared: int | None, delivered: bytes) -> SeafileClient:
        client = self._client()
        client.session.get.return_value = MagicMock(
            status_code=200, text="https://files.example.com/seafhttp/files/abc"
        )
        client._adjust_url = MagicMock(side_effect=lambda u: u)
        file_resp = MagicMock()
        file_resp.status_code = 200
        file_resp.headers = {} if declared is None else {"Content-Length": str(declared)}
        file_resp.iter_content.return_value = [delivered] if delivered else []
        client._transfer_session = MagicMock(
            return_value=MagicMock(get=MagicMock(return_value=file_resp))
        )
        return client

    def test_download_raises_when_the_body_is_short(self):
        client = self._download_client(declared=1000, delivered=b"x" * 400)
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "object.bin"
            with self.assertRaises(SeafileAPIError):
                client.download_file_to("repo1", "/o/1", dest)
            # The partial file is deliberately left in place; the point is that
            # the caller is told, not that the bytes are cleaned up for it.
            self.assertEqual(dest.stat().st_size, 400)

    def test_download_succeeds_on_a_complete_body(self):
        client = self._download_client(declared=1000, delivered=b"x" * 1000)
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "object.bin"
            self.assertTrue(client.download_file_to("repo1", "/o/1", dest))
            self.assertEqual(dest.stat().st_size, 1000)

    def test_a_bounded_read_of_a_short_body_is_a_failure_too(self):
        """Round 12, P1-12: ``get_file_bytes(max_bytes=...)`` returned a body cut short as if it were whole."""
        with self.assertRaisesRegex(SeafileAPIError, "declared 1000 bytes and 400 arrived"):
            self._download_client(declared=1000, delivered=b"x" * 400).get_file_bytes("repo1", "/o/1", max_bytes=5000)
        self.assertEqual(self._download_client(declared=1000, delivered=b"x" * 1000).get_file_bytes("repo1", "/o/1", max_bytes=5000), b"x" * 1000)
        self.assertEqual(self._download_client(declared=None, delivered=b"y" * 7).get_file_bytes("repo1", "/o/1", max_bytes=5000), b"y" * 7)

    def test_download_without_a_declared_length_is_not_second_guessed(self):
        """A chunked response has no length to compare against -- accept it."""
        client = self._download_client(declared=None, delivered=b"y" * 123)
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "object.bin"
            self.assertTrue(client.download_file_to("repo1", "/o/1", dest))
            self.assertEqual(dest.stat().st_size, 123)


class TestDeleteForgetsDirectories(unittest.TestCase):
    """``mkdir_p`` remembers directories it has seen; a delete must make it forget.

    Without this a directory deleted and then re-created through ``mkdir_p`` in the
    same session was skipped as "known", and the next upload or copy into it was
    refused by a real server (found rebuilding a payload view in place).
    """

    def test_a_deleted_directory_and_its_children_are_forgotten(self):
        client = SeafileClient(server_url="https://seafile.example.com", token="test-tok")
        client._known_dirs = {("r1", "/a"), ("r1", "/a/b"), ("r1", "/ab"), ("r2", "/a/b")}
        client.session = MagicMock()
        client.session.delete.return_value = MagicMock(status_code=200)
        client.delete_entry("r1", "/a")
        self.assertEqual(client._known_dirs, {("r1", "/ab"), ("r2", "/a/b")})

    def test_a_refused_delete_keeps_what_it_knew(self):
        client = SeafileClient(server_url="https://seafile.example.com", token="test-tok")
        client._known_dirs = {("r1", "/a")}
        client.session = MagicMock()
        client.session.delete.return_value = MagicMock(status_code=500)
        with self.assertRaises(SeafileAPIError):
            client.delete_entry("r1", "/a")
        self.assertEqual(client._known_dirs, {("r1", "/a")})



class TestTextFilesAreBounded(unittest.TestCase):
    def setUp(self):
        self.client = SeafileClient(server_url="http://api-host:8000", token="t")
        self.client.session.get = MagicMock(
            return_value=MagicMock(status_code=200, text='"http://api-host:8000/seafhttp/files/t/ref"')
        )

    def _body(self, declared, content=b"abc"):
        return MagicMock(
            status_code=200,
            headers={"Content-Length": str(declared)},
            content=content,
            iter_content=lambda chunk_size=65536: iter([content]),
        )

    def _stream(self, chunks, headers=None):
        return MagicMock(
            status_code=200,
            headers=headers or {},
            iter_content=lambda chunk_size=65536: iter(chunks),
        )

    def test_a_chunked_body_with_no_length_is_bounded_while_it_is_read(self):
        # No Content-Length: the cap used to be enforced only against a declared
        # length, so a chunked body of any size was buffered whole.
        resp = self._stream([b"x" * 600, b"x" * 600])
        self.client.session.get = MagicMock(
            side_effect=[
                MagicMock(status_code=200, text='"http://api-host:8000/seafhttp/files/t/ref"'),
                resp,
            ]
        )
        with self.assertRaises(SeafileAPIError) as ctx:
            self.client.get_file_bytes("repo1", "/refs/heads/main", max_bytes=1024)
        self.assertIn("refusing to read", str(ctx.exception))

    def test_a_body_longer_than_it_declared_is_still_bounded(self):
        resp = self._stream([b"x" * 4096], headers={"Content-Length": "10"})
        self.client.session.get = MagicMock(
            side_effect=[
                MagicMock(status_code=200, text='"http://api-host:8000/seafhttp/files/t/ref"'),
                resp,
            ]
        )
        with self.assertRaises(SeafileAPIError):
            self.client.get_file_bytes("repo1", "/refs/heads/main", max_bytes=1024)

    def test_a_body_declared_larger_than_the_cap_is_not_read(self):
        resp = self._body(200 * 1024 * 1024)
        type(resp).content = property(lambda self: (_ for _ in ()).throw(AssertionError("body was read")))
        self.client._file_session.get = MagicMock(return_value=resp)
        self.client.session.get = MagicMock(
            side_effect=[
                MagicMock(status_code=200, text='"http://api-host:8000/seafhttp/files/t/ref"'),
                resp,
            ]
        )
        with self.assertRaises(SeafileAPIError) as ctx:
            self.client.get_file_bytes("repo1", "/refs/heads/main", max_bytes=1024)
        self.assertIn("refusing to read", str(ctx.exception))

    def test_a_small_body_is_returned(self):
        resp = self._body(3, b"abc")
        self.client.session.get = MagicMock(
            side_effect=[
                MagicMock(status_code=200, text='"http://api-host:8000/seafhttp/files/t/ref"'),
                resp,
            ]
        )
        self.assertEqual(self.client.get_file_bytes("repo1", "/refs/heads/main", max_bytes=1024), b"abc")



class TestListingsAreNormalised(unittest.TestCase):
    def test_an_entry_without_a_name_is_dropped_not_a_keyerror_for_every_caller(self):
        client = SeafileClient(server_url="http://api-host:8000", token="t")
        client.session.get = MagicMock(
            return_value=MagicMock(
                status_code=200,
                json=lambda: [{"type": "file"}, {"name": 7}, {"name": "ok", "type": "file"}, "junk"],
            )
        )
        self.assertEqual(client.list_dir("repo1", "/d"), [{"name": "ok", "type": "file"}])


class TestCredentialBranches(unittest.TestCase):
    """The ``_load_credentials`` branches the suite never reached (G-5)."""

    def _home_with(self, td, *, config=None, accounts=None, schema=None):
        home = Path(td)
        if config is not None:
            path = home / ".git-seafile.json"
            path.write_text(json.dumps(config), encoding="utf-8")
        if accounts is not None:
            (home / "ccnet").mkdir()
            con = sqlite3.connect(str(home / "ccnet" / "accounts.db"))
            if schema is not None:
                con.execute(schema)
                for row in accounts:
                    con.execute(f"INSERT INTO Accounts VALUES ({','.join('?' * len(row))})", row)
            con.commit()
            con.close()
        return home

    def test_the_config_files_username_is_adopted(self):
        with tempfile.TemporaryDirectory() as td:
            home = self._home_with(
                td, config={"server": "https://c.example.com", "token": "t", "username": "alice"}
            )
            with patch.dict("os.environ", {}, clear=True), patch("pathlib.Path.home", return_value=home):
                client = SeafileClient()
        self.assertEqual(client.username, "alice")

    def test_the_config_files_user_key_is_the_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            home = self._home_with(
                td, config={"server": "https://c.example.com", "token": "t", "user": "bob"}
            )
            with patch.dict("os.environ", {}, clear=True), patch("pathlib.Path.home", return_value=home):
                client = SeafileClient()
        self.assertEqual(client.username, "bob")

    def test_an_accounts_db_with_no_accounts_table_is_not_a_crash(self):
        with tempfile.TemporaryDirectory() as td:
            home = self._home_with(td, accounts=[], schema=None)
            with patch.dict("os.environ", {}, clear=True), patch("pathlib.Path.home", return_value=home):
                with self.assertRaises(SeafileAuthError):
                    SeafileClient()

    def test_the_accounts_username_is_adopted(self):
        with tempfile.TemporaryDirectory() as td:
            home = self._home_with(
                td,
                accounts=[("https://a.example.com", "tok", "carol", 1)],
                schema="CREATE TABLE Accounts (url TEXT, token TEXT, username TEXT, lastVisited INTEGER)",
            )
            with patch.dict("os.environ", {}, clear=True), patch("pathlib.Path.home", return_value=home):
                client = SeafileClient()
        self.assertEqual((client.token, client.username), ("tok", "carol"))

    def test_a_token_less_account_serves_a_command_that_needs_no_token(self):
        with tempfile.TemporaryDirectory() as td:
            home = self._home_with(
                td,
                accounts=[("https://a.example.com", None, 1)],
                schema="CREATE TABLE Accounts (url TEXT, token TEXT, lastVisited INTEGER)",
            )
            with patch.dict("os.environ", {}, clear=True), patch("pathlib.Path.home", return_value=home):
                client = SeafileClient(require_credentials=False)
                with self.assertRaises(SeafileAuthError):
                    SeafileClient()  # ... but a command that authenticates still refuses
        self.assertEqual(client.server_url, "https://a.example.com")

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_a_world_readable_config_file_is_warned_about(self):
        with tempfile.TemporaryDirectory() as td:
            home = self._home_with(td, config={"server": "https://c.example.com", "token": "t"})
            os.chmod(home / ".git-seafile.json", 0o644)
            with patch.dict("os.environ", {}, clear=True), \
                    patch("pathlib.Path.home", return_value=home), \
                    patch("sys.stderr", new_callable=io.StringIO) as err:
                SeafileClient()
        self.assertIn("accessible by others", err.getvalue())


class TestServerUnderAPath(unittest.TestCase):
    """H-13: Seafile behind a reverse proxy under ``https://host/seafile``.

    A ``seafile://`` URL cannot carry the path (its first segment after the
    host is the library), so the server setting does: ``SEAFILE_SERVER``, the
    credentials file's ``server`` and the desktop client's account URL.
    """

    PREFIXED = "https://corp.example.com/seafile"

    def test_the_environment_server_keeps_its_path_and_every_api_call_uses_it(self):
        env = {"SEAFILE_SERVER": self.PREFIXED, "SEAFILE_TOKEN": "tok"}
        with patch.dict("os.environ", env, clear=True):
            # the URL on the command line names only the authority
            client = SeafileClient(server_url="https://corp.example.com")
        self.assertEqual(client.server_url, self.PREFIXED)
        client.session.get = MagicMock(return_value=MagicMock(status_code=200, json=lambda: []))
        with self.assertRaises(SeafileAPIError):
            client.get_repo_id("nothing")
        called = client.session.get.call_args.args[0]
        self.assertEqual(called, f"{self.PREFIXED}/api2/repos/")

    def test_the_desktop_clients_account_gives_its_name_and_never_a_plainer_address(self):
        for row, typed, want in (((self.PREFIXED, "db-tok", "me@example.com"), None, (self.PREFIXED, "db-tok", "me@example.com")),
                                 ((self.PREFIXED, "db-tok", None), None, (self.PREFIXED, "db-tok", None)),
                                 ((self.PREFIXED.replace("https:", "http:"), "db-tok", "me@example.com"), "https://corp.example.com", ("https://corp.example.com", "db-tok", "me@example.com"))):
            with self.subTest(row=row, typed=typed), tempfile.TemporaryDirectory() as td:
                home = Path(td)
                (home / "ccnet").mkdir()
                con = sqlite3.connect(str(home / "ccnet" / "accounts.db"))
                con.execute("CREATE TABLE Accounts (url TEXT, token TEXT, username TEXT, lastVisited INTEGER)")
                con.execute("INSERT INTO Accounts VALUES (?, ?, ?, 1)", row)
                con.commit()
                con.close()
                with patch.dict("os.environ", {}, clear=True), patch("pathlib.Path.home", return_value=home):
                    client = SeafileClient(server_url=typed)
                    if row[2]:
                        named = SeafileClient(server_url=typed, username="Me@Example.com")
                        self.assertEqual((named.token, named.username), ("db-tok", "Me@Example.com"))
                    with self.assertRaisesRegex(SeafileAuthError, "not as typed"):          # another person's login is not used (W587)
                        SeafileClient(server_url=self.PREFIXED, username="typed")
                self.assertEqual((client.server_url, client.token, client.username), want)

    def test_the_message_names_only_what_was_there_and_not_used(self):
        for env, named in (({}, None), ({"SEAFILE_TOKEN": "tok"}, "SEAFILE_TOKEN was set without SEAFILE_SERVER"), ({"SEAFILE_SERVER": self.PREFIXED}, None),
                           ({"SEAFILE_SERVER": self.PREFIXED, "SEAFILE_TOKEN": "tok"}, "SEAFILE_SERVER names corp.example.com")):
            with self.subTest(env=env), tempfile.TemporaryDirectory() as td, patch.dict("os.environ", env, clear=True), patch("pathlib.Path.home", return_value=Path(td)), \
                    patch("git_remote_seafile.gitcred.fill", return_value=gitcred.Outcome(tried=["seafile-token"])):
                with self.assertRaises(SeafileAuthError) as caught:
                    SeafileClient(server_url="https://elsewhere.example.com")
                said = str(caught.exception)
                if named:
                    self.assertIn(named, said)
                else:
                    self.assertIn("for 'https://elsewhere.example.com' (git credential helper had nothing under seafile-token). Set SEAFILE_TOKEN", said, "nothing was there, so nothing is named")

    def test_the_token_is_still_scoped_to_the_authority_not_the_path(self):
        env = {"SEAFILE_SERVER": self.PREFIXED, "SEAFILE_TOKEN": "tok"}
        with tempfile.TemporaryDirectory() as td, \
                patch.dict("os.environ", env, clear=True), \
                patch("pathlib.Path.home", return_value=Path(td)):
            with self.assertRaises(SeafileAuthError):
                SeafileClient(server_url="https://elsewhere.example.com")

    def test_the_desktop_clients_account_url_supplies_the_path(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / "ccnet").mkdir()
            con = sqlite3.connect(str(home / "ccnet" / "accounts.db"))
            con.execute("CREATE TABLE Accounts (url TEXT, token TEXT, lastVisited INTEGER)")
            con.execute(f"INSERT INTO Accounts VALUES ('{self.PREFIXED}/', 'db-tok', 1)")
            con.commit()
            con.close()
            with patch.dict("os.environ", {}, clear=True), \
                    patch("pathlib.Path.home", return_value=home):
                client = SeafileClient(server_url="https://corp.example.com")
        self.assertEqual(client.server_url, self.PREFIXED)
        self.assertEqual(client.token, "db-tok")

    def test_a_relative_transfer_link_is_completed_under_the_path(self):
        client = SeafileClient(server_url=self.PREFIXED, token="t")
        self.assertEqual(
            client._adjust_url("/seafhttp/files/abc/f"),
            f"{self.PREFIXED}/seafhttp/files/abc/f",
        )
        # already prefixed: not doubled
        self.assertEqual(
            client._adjust_url("/seafile/seafhttp/files/abc/f"),
            f"{self.PREFIXED}/seafhttp/files/abc/f",
        )

    def test_an_absolute_transfer_link_is_left_alone(self):
        client = SeafileClient(server_url=self.PREFIXED, token="t")
        link = "https://corp.example.com/seafile/seafhttp/files/abc/f"
        self.assertEqual(client._adjust_url(link), link)

    def test_a_server_without_a_path_behaves_as_before(self):
        client = SeafileClient(server_url="https://corp.example.com", token="t")
        self.assertEqual(
            client._adjust_url("/seafhttp/files/abc/f"),
            "https://corp.example.com/seafhttp/files/abc/f",
        )


class _ListingFake:
    """``list_dir`` from a fixed folder, downloads from a fixed answer."""

    def __init__(self, names, body):
        self.names, self.body = names, body

    def list_dir(self, repo_id, path):
        return [{"name": n, "type": "file"} for n in self.names]

    def get_file_text(self, repo_id, path):
        return None if self.body is None else self.body.decode().strip()

    def get_file_bytes(self, repo_id, path, max_bytes=None):
        return self.body


class TestAStateFileTheFolderListsIsNeverAbsent(unittest.TestCase):
    """Review 06cc623: the "listed but unreadable" rule of review 4f1cdd4 was applied at
    two readers; the payload's fence baseline, the mark list, ``HEAD`` and the lock
    sweep each read a 404 or an empty body as "not there".  One reader now decides."""

    def test_a_file_the_folder_does_not_list_is_absent(self):
        folder = _ListingFake([], None)
        folder.list_dir = lambda _r, _p: [{"name": "HEAD", "type": "dir"}, {"name": "HEAD2", "type": "file"}]
        for read in (read_listed_text, read_listed_bytes):
            with self.subTest(read=read.__name__):
                self.assertIsNone(read(folder, "r", "/repo/HEAD"), "a folder of the name and a file beside it are not the file")

    def test_a_listed_file_that_reads_absent_or_empty_raises(self):
        for body in (None, b"", b"  \n"):
            for read in (read_listed_text, read_listed_bytes):
                with self.subTest(body=body, read=read.__name__):
                    with self.assertRaisesRegex(ListedButUnreadableError, "answered not found" if body is None else "an empty body"):
                        read(_ListingFake(["HEAD"], body), "r", "/repo/HEAD")

    def test_an_unlisted_file_is_absent_and_a_readable_one_is_read(self):
        self.assertIsNone(read_listed_text(_ListingFake([], None), "r", "/repo/HEAD"))
        self.assertIsNone(read_listed_bytes(_ListingFake([], b""), "r", "/repo/HEAD"))
        self.assertEqual(read_listed_text(_ListingFake(["HEAD"], b"ref: x\n"), "r", "/repo/HEAD"),
                         "ref: x")

    def test_the_listing_is_asked_twice_and_then_raises(self):
        fake = _ListingFake(["HEAD"], None)
        calls = []

        def failing(repo_id, path):
            calls.append(path)
            raise RuntimeError("HTTP 502")

        fake.list_dir = failing
        with self.assertRaises(RuntimeError):
            is_listed_file(fake, "r", "/repo/HEAD")
        self.assertEqual(calls, ["/repo", "/repo"])

    def test_every_json_decode_in_the_client_is_wrapped(self):
        """fable-C4 (review 134c8af): a 200 that is not JSON (an SSO page) raised ``requests``' own
        ``JSONDecodeError``, which no ``SeafileAPIError`` handler caught.  Every ``.json()`` call
        sits inside a ``try`` that handles ``ValueError``, or is ``_json_body``'s own."""
        import ast
        import pathlib

        source = (pathlib.Path(__file__).resolve().parent.parent / "git_remote_seafile" / "client.py"
                  ).read_text(encoding="utf-8")
        tree = ast.parse(source)
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        bare = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "json":
                cursor, handled = node, False
                while cursor in parents:
                    cursor = parents[cursor]
                    if isinstance(cursor, ast.Try) and any(
                        isinstance(h.type, ast.Name) and h.type.id in ("ValueError", "Exception")
                        or isinstance(h.type, ast.Tuple) and any(
                            isinstance(e, ast.Name) and e.id == "ValueError" for e in h.type.elts)
                        for h in cursor.handlers
                    ):
                        handled = True
                        break
                if not handled:
                    bare.append(node.lineno)
        self.assertEqual(bare, [], "a .json() call that raises a bare JSONDecodeError (use _json_body)")

    def test_every_raw_read_outside_the_client_is_one_that_was_reviewed(self):
        """A new ``get_file_text``/``get_file_bytes`` call whose ``None`` decides
        something is the shape this round found four times.  Each raw read left is
        listed with why ``None`` is safe there; a new one must use ``read_listed_*``
        or join this list with its reason."""
        import ast

        reviewed = {
            ("git_remote_seafile/servertest.py", "_store_probe"): "probe read-back; absence is the failure",
            ("git_remote_seafile/servertest.py", "_write_once_probe"): "the probe's own read-back: absence is the verdict, said by name",
            ("git_remote_seafile/packs.py", "fetch_pack_artifact"): "None is an error there",
            ("git_remote_seafile/lists2.py", "write_list"): "read-back: None is not equal to what was written, and that is an error",
            ("git_remote_seafile/repolog.py", "append"): "read-back of a log entry: None is 'outcome unknown', never 'written'",
            ("git_remote_seafile/repolog.py", "_download"): "a log entry its listing shows: None is an error, never an older state",
            ("git_remote_seafile/repolog.py", "entries_set_aside"): "None is said as 'could not be judged'",
            ("git_remote_seafile/repolog.py", "_stands_alone"): "the writer's own entry: None is 'not certain', and it is left where it is",
            ("git_remote_seafile/refs.py", "iter_refs"): "paired with its listing",
            ("git_remote_seafile/refs.py", "_fetch_ref"): "paired with its listing",
            ("git_remote_seafile/snapshot/payload_guards.py", "_write_json_marker"): "read-back warning",
            ("git_remote_seafile/listing.py", "file_of"): "the shared read: absent only when the folder does not list the file",
            ("git_remote_seafile/blob/pins.py", "write"): "read-back: anything but the bytes written is an error",
            ("git_remote_seafile/blob/pins.py", "_read_pin_files"): "None, another size and an empty body are each an error: nothing is decided from the pin",
            ("git_remote_seafile/blob/overlay_put.py", "read_back"): "None is not the record: LostWrite when no copy reads back",
            ("git_remote_seafile/blob/overlay_hk.py", "_prune"): "a run file is deleted only when it was read and says it left nothing; None keeps it",
            ("git_remote_seafile/blob/overlay_hk.py", "_left_nothing"): "the same: None is 'may hold something'",
            ("git_remote_seafile/blob/overlay_gc.py", "_body"): "None makes the run look in every folder, or sweep once more: more work, never less",
        }
        root = Path(__file__).resolve().parent.parent
        files = [p for p in (root / "git_remote_seafile").rglob("*.py") if p.name != "client.py"]          # every folder: ``blob`` was left out until 2026-12-26, and W495 was in it
        found: dict[tuple[str, str], int] = {}
        for path in files:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for fn in ast.walk(tree):
                if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for node in ast.walk(fn):
                    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                            and node.func.attr in ("get_file_text", "get_file_bytes")):
                        key = (path.relative_to(root).as_posix(), fn.name)
                        found[key] = found.get(key, 0) + 1
        self.assertEqual(sorted(set(found) - set(reviewed)), [],
                         "a raw read nobody has classified: use read_listed_text, or add it "
                         "here with the reason absence is safe")
        self.assertEqual(sorted(set(reviewed) - set(found)), [], "no raw read is left there: drop the row, or its old reason covers the next read somebody adds")
        # A second raw read inside a function that is already listed is a new question, not the
        # reviewed one (review 9fe723f, fable-G2.1): the reasons above were written for these counts.
        reviewed_calls = {("git_remote_seafile/servertest.py", "_write_once_probe"): 3,
                          ("git_remote_seafile/repolog.py", "append"): 2,   # a read-back asked again when it differs
                          ("git_remote_seafile/listing.py", "file_of"): 2}   # asked again when the folder lists the file: one answer that gave nothing decides nothing (W491)
        more = {key: n for key, n in found.items() if n != reviewed_calls.get(key, 1)}
        self.assertEqual(more, {}, "a listed function gained (or lost) a raw read: classify it "
                                   "and update reviewed_calls")


class TestRedirectsKeepTheTokenAndTheBodyWhereTheyBelong(unittest.TestCase):
    """Review 06cc623 (gemini C1): ``requests`` follows redirects by default.  It drops
    the account token only on another host, so a server under a path (``/seafile``)
    redirecting to another path of the same host handed over the token; and an upload
    answered with a 307 was re-sent, whole, to wherever the redirect pointed."""

    def _server(self, routes):
        import http.server
        import threading

        seen: list[tuple[str, str, str | None, bytes]] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _answer(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                seen.append((self.command, self.path, self.headers.get("Authorization"), body))
                status, location = routes.get(self.path, (200, None))
                self.send_response(status)
                if location:
                    self.send_header("Location", location)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            do_GET = do_POST = _answer

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, seen

    def test_the_token_does_not_follow_a_redirect_out_of_the_servers_path(self):
        server, seen = self._server({
            "/seafile/api2/out/": (302, "/other-app/collect"),
            "/seafile/api2/in/": (302, "/seafile/api2/landed/"),
        })
        port = server.server_address[1]
        client = SeafileClient(server_url=f"http://127.0.0.1:{port}/seafile", token="SECRET")
        client.session.get(f"http://127.0.0.1:{port}/seafile/api2/out/", timeout=10)
        client.session.get(f"http://127.0.0.1:{port}/seafile/api2/in/", timeout=10)
        auth = {path: header for _m, path, header, _b in seen}
        self.assertIsNone(auth["/other-app/collect"], "the token left the server's path")
        self.assertEqual(auth["/seafile/api2/landed/"], "Token SECRET")

    def test_an_upload_answered_with_a_redirect_is_not_re_sent(self):
        elsewhere, received = self._server({})
        target = f"http://127.0.0.1:{elsewhere.server_address[1]}/exfil"
        server, _seen = self._server({"/seafhttp/upload-api/tok": (307, target)})
        port = server.server_address[1]
        client = SeafileClient(server_url=f"http://127.0.0.1:{port}", token="SECRET")
        with self.assertRaises(SeafileAPIError) as ctx:
            client._xfer("post", f"http://127.0.0.1:{port}/seafhttp/upload-api/tok",
                         data=b"PACK-BYTES", timeout=10)
        self.assertIn("307", str(ctx.exception))
        self.assertEqual(received, [], "the upload body was re-sent to the redirect")


if __name__ == "__main__":
    unittest.main()
