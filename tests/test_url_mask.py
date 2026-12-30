"""A password typed in a URL is in no message that names the URL (round 12, P1-7c; class AB: ``mask_url`` was used at some sites and not at the parse errors)."""

from __future__ import annotations

import io
import pathlib
import sys
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from git_remote_seafile import cli, url  # noqa: E402
from git_remote_seafile.client import LibraryNotFoundError  # noqa: E402
from git_remote_seafile.report import CommandReport  # noqa: E402


class NoPasswordInAServersAddress(unittest.TestCase):
    """W772, W773: found one spelling and one source at a time in six reviews; here every spelling meets every place that reads or prints one."""

    HOST = "sf.example"
    LOGINS = ("me:s3cret@", "me:s3cret%40", "me%40x.org:s3cret@", "me@x.org:s3cret@", ":s3cret@", "s3cret@", "me:[s3cret@", "me:a\\s3cret@", "me:a?s3cret@", "me:a#s3cret@", "me:a/s3cret@", "me:a/s3cret%40", "me:a b s3cret@",
              "me:12%2Fs3cret@", "me:%2Fs3cret@", "me:%23s3cret@", "me:1%3Fs3cret@", "me%2Fs3cret@", "s3cret%40", "x%23:s3cret@", "me:12%2Fs3cret%40")
    SCHEMES = ("https://", "http://", "HTTP://", "http:/", "http:///", "", "seafile://", "seafile://http://", "ftp://", " http://", "https:")

    def spellings(self):
        return [scheme + login + self.HOST for scheme in self.SCHEMES for login in self.LOGINS]

    def test_the_two_functions(self):
        for typed in self.spellings():
            with self.subTest(typed=typed):
                self.assertTrue(url.holds_login(typed))
                self.assertNotIn("s3cret", url.shown_server(typed))
                self.assertTrue(url.shown_server(typed).endswith(self.HOST))
                kept = url.server_without_login(typed)
                self.assertTrue("s3cret" not in kept or url.holds_login(kept))
        for plain in ("https://sf.example", "http://sf.example:8000/seafile", "https://sf.example/team@files", "sf.example/a%40b", "https://[::1]:80", "https://h:/a:b@c", ""):
            with self.subTest(plain=plain):
                self.assertFalse(url.holds_login(plain))
                self.assertEqual((url.server_without_login(plain), url.shown_server(plain)), (plain, plain))
        self.assertEqual(url.server_without_login("https://me:s3cret@sf.example/team@files"), "https://sf.example/team@files")          # never the folder's name for a host

    def test_from_every_source_with_a_token_and_without(self):
        import contextlib
        import io
        import json
        import os
        import tempfile
        from pathlib import Path
        from unittest import mock

        from git_remote_seafile import client_credentials, login
        from git_remote_seafile.client import SeafileClient
        with tempfile.TemporaryDirectory() as home:
            config = Path(home) / ".git-seafile.json"
            for typed in self.spellings():
                for source in ("variable", "file", "file and git", "accounts.db"):
                    for token in ("t0ken", None):
                        with self.subTest(typed=typed, source=source, token=token):
                            env = {"HOME": home, "USERPROFILE": home}
                            config.unlink(missing_ok=True)
                            if source == "variable":
                                env.update(SEAFILE_SERVER=typed, **({"SEAFILE_TOKEN": token} if token else {}))
                            elif source != "accounts.db":
                                config.write_text(json.dumps({"server": typed, **({"token": token} if token else {}), **({"credential_store": "git"} if source == "file and git" else {})}), encoding="utf-8")
                                config.chmod(0o600)
                            row = (typed, token, "me") if source == "accounts.db" else None
                            said = io.StringIO()
                            with mock.patch.dict(os.environ, env), contextlib.redirect_stderr(said), \
                                    mock.patch.object(client_credentials._client(), "get_candidate_db_paths", lambda name, there=row: [config] if there else []), \
                                    mock.patch.object(client_credentials, "open_live_sqlite_ro", lambda path: contextlib.nullcontext(object())), \
                                    mock.patch.object(SeafileClient, "_account_row", lambda self, con, there=row: there), \
                                    mock.patch.object(client_credentials.gitcred, "_run", return_value=(1, "")):
                                for name in ("SEAFILE_SERVER", "SEAFILE_TOKEN"):
                                    if name not in env:
                                        os.environ.pop(name, None)
                                try:
                                    said.write(SeafileClient().server_url)
                                except Exception as ex:  # noqa: BLE001 - its text is what is looked at
                                    said.write(str(ex))
                            self.assertNotIn("s3cret", said.getvalue())
                with self.subTest(typed=typed, source="login"):
                    with self.assertRaises(login.LoginError) as refused:
                        login.normalise_server(typed)
                    self.assertNotIn("s3cret", str(refused.exception))
                    config.write_text(json.dumps({"server": typed, "token": "old"}), encoding="utf-8")
                    self.assertNotIn("s3cret", login.save_credentials(config, "https://other.example", "new", "me") or "")


class NoPasswordInAMessage(unittest.TestCase):
    def test_the_parse_errors_do_not_echo_it(self):
        for typed in ("seafile://alice:s3cret@host/lib/../x", "seafile://alice:s3cret@host:99999999/lib/x", "seafile://alice:s3cret@host/lib/a\\b", "seafile://alice:s3cret@host/lib/a?b"):
            with self.subTest(typed=typed):
                try:
                    url.parse_seafile_url(typed)
                except ValueError as exc:
                    self.assertNotIn("s3cret", str(exc))
                else:
                    self.skipTest(f"{typed} parses")

    def test_an_at_sign_written_as_40_and_an_https_with_one_slash(self):
        """W701: both spellings passed every place that hides a password."""
        for typed, shown in (("seafile://me%3As3cret%40host.example/lib/x", "seafile://host.example/lib/x"), ("seafile://me%3As3c%2Fret%40host/lib", "seafile://host/lib"),
                             ("seafile://https://me%3As3cret%40host/lib", "seafile://https://host/lib"), ("seafile://me%3As3cret%40files/x", "seafile://***@files/x"),
                             ("seafile://https:/me:s3cret@host/lib", "seafile://host/lib"),
                             ("seafile://me%3As3cret%40host.example/lib/a@b", "seafile://host.example/lib/a@b"), ("seafile://https://me%3As3cret%40host/lib/a@b", "seafile://https://host/lib/a@b"),
                             ("seafile://https:///me:s3cret@host/lib", "seafile://https://host/lib"),
                             ("seafile://https:/me%3As3cret%40host/lib", "seafile://https:/host/lib"), ("seafile://https://me:s3cret%40host.example/lib", "seafile://https://host.example/lib"),
                             ("seafile://https://[::1]:8000/lib/a%40b", None), ("seafile://Notes: 2026/a%40b", None),
                             ("seafile://a%3Ab/x", None), ("seafile://team%40files/x", None), ("seafile://lib/x:y%40z", None), ("seafile://https://h:8000/a%40b/c:d@e", None)):
            with self.subTest(typed=typed):
                self.assertEqual(url.mask_url(typed), shown or typed)
                if shown is None:
                    self.assertEqual(url.without_password(typed), typed)
                    continue
                try:
                    url.parse_seafile_url(typed)
                except ValueError as ex:
                    self.assertNotIn("s3c", str(ex))
        for typed in ("https:/me:s3cret@host", "seafile://https:/host/lib"):
            with self.assertRaisesRegex(ValueError, "with two slashes before the server's name"):
                url.parse_seafile_url(typed)

    def test_no_command_is_handed_one(self):
        """W705: each command had to hide it itself, and five places did not."""
        typed, clean = "seafile://https://me:s3cret@host/lib/x", "seafile://https://host/lib/x"
        for command in cli._HANDLERS:
            if command in ("snapshot", "login"):          # these read their own command lines
                continue
            given: "list[list[str]]" = []
            err = io.StringIO()
            with self.subTest(command=command), unittest.mock.patch.dict(cli._HANDLERS, {command: lambda rest, given=given: given.append(rest) or 0}), \
                    unittest.mock.patch.object(sys, "argv", ["git-remote-seafile", command, typed]), unittest.mock.patch.object(cli, "_is_git_invoking_the_helper", return_value=False), \
                    unittest.mock.patch("sys.stderr", err):
                cli._main()
            self.assertIn(given, ([[clean]], []), command)          # none: the command takes no address, and said so
            self.assertNotIn("s3cret", err.getvalue())

    def test_what_is_refused_is_said_without_it(self):
        for args in (["doctor", "seafile://lib/x", "seafile://me:s3cret@files/x"], ["lfs-transfer", "seafile://https://me:s3cret@host/my", "team"], ["lfs-setup", "https://me:s3cret@host/x"],
                     ["origin", "seafile::https://me:s3::cret@host/lib/x"], ["origin", "https://me:s3cret@host/lib"], ["https://me:s3cret@host/lib"]):
            err = io.StringIO()
            with self.subTest(args=args), unittest.mock.patch.object(sys, "argv", ["git-remote-seafile", *args]), unittest.mock.patch("sys.stderr", err), \
                    unittest.mock.patch.object(cli, "_a_program_is_talking", return_value=True):
                self.assertNotEqual(cli._main(), 0)
            self.assertIn("Error: ", err.getvalue())
            self.assertNotRegex(err.getvalue(), "s3cret|cret@|me:s3")

    def test_gits_own_prefix_hides_nothing_of_a_login(self):
        """W760: behind ``seafile::`` the address was not read as one, and its password was printed."""
        for prefix in ("seafile::", "SEAFILE::", "seafile::seafile://", "seafile::seafile::", "seafile://seafile::", "seafile:", " seafile:: "):
            for scheme in ("https://", "http://", "HTTPS://", "https:/"):
                for login in ("me:s3cret@", "me:a/s3cret%40", "me%40x.org:s3cret@", "me:s3cret/x@", ":s3cret@"):
                    typed = f"{prefix}{scheme}{login}host.example/lib/x"
                    with self.subTest(typed=typed):
                        for said in (url.mask_url(typed), url.without_password(typed), url.typed_address(typed)):
                            self.assertNotIn("s3cret", said)
                            self.assertIn("host.example/lib/x", said)
                    for short in (typed.partition("/lib/x")[0], typed.partition("/lib/x")[0] + "/"):          # a server and no library
                        for said in (url.mask_url(short), url.without_password(short), url.typed_address(short)):
                            self.assertNotIn("s3cret", said, short)
        for kept in ("seafile::https://host.example/lib/x", "seafile://seafile::lib/x"):
            self.assertEqual(url.mask_url(kept), kept)

    def test_the_address_of_a_library_stays_that_library_with_a_path_behind_it(self):
        """W706: ``my.lib/team`` is a library and a folder, and with one folder more ``my.lib`` was read as a server."""
        for typed, base in (("seafile://my.lib/team", "seafile://https://srv.example/my.lib"), ("seafile://team@files/team", "seafile://https://srv.example/team@files"),
                            ("seafile://testlib/my%20team", "seafile://testlib"), ("seafile://a%2525b/x", "seafile://a%2525b"), ("seafile://https://h:8443/my.lib/x", "seafile://https://h:8443/my.lib"),
                            ("seafile://host.example/lib/x", "seafile://https://host.example/lib")):
            with self.subTest(typed=typed):
                got = url.library_address(typed, "https://srv.example/")
                self.assertEqual((got, url.mask_url(got)), (base, base))
                self.assertEqual(url.parse_seafile_url(f"{got}/a/b").library_name, url.parse_seafile_url(typed).library_name)
        got = url.library_address("seafile://my.lib/team", "https://srv.example/seafile")          # W712: the path of a server there would be the library
        self.assertEqual((got, url.parse_seafile_url(f"{got}/a").library_name), ("seafile://https://srv.example/my.lib", "my.lib"))

    def test_a_place_is_named_without_the_start_of_a_password(self):
        for typed, place in (("seafile://me:s3c/ret@files", ("***", "files")), ("seafile://lib/a@b", ("lib", "/a@b")), ("seafile://https://host/Notes: 2026/me@home", ("Notes: 2026", "/me@home"))):
            self.assertEqual(url.mask_place(url.parse_seafile_url(typed)), place)

    def test_the_next_step_after_doctor_does_not_echo_it(self):
        class Helper:
            client = None
            repo_id = "x"
            repo_path = "/r"

        self.assertNotIn("s3cret", cli._next_step(Helper(), "seafile://alice:s3cret@host/lib/r", old_format=True))

    def test_no_library_is_made_with_a_password_in_its_name(self):
        """W676: ``seafile://user:password@LIBRARY/PATH``, typed without its server, with ``--create-library``."""
        class Helper:
            library_name = "me@x.org:s3cret@files"
            repo_path = "/r"
            server_url = None
            client = None

            @property
            def repo_id(self):
                raise LibraryNotFoundError("Seafile library not found: '***@files'.")

        with unittest.mock.patch.object(cli, "make_library", side_effect=AssertionError("made")):
            said = cli._ensure_library(Helper(), True, CommandReport())
        self.assertIn("a user name and password do not belong in the address", said)
        self.assertNotIn("s3cret", said)
        named = Helper()
        named.server_url = "https://host.example"          # with the server written out it is the library's name
        with unittest.mock.patch.object(cli, "make_library", side_effect=RuntimeError("asked for")):
            self.assertIn("asked for", cli._ensure_library(named, True, CommandReport()))

    def test_an_advised_command_names_the_address_and_not_its_password(self):
        """Walk-through of 2026-12-25: a refused push said ``upgrade <url>``, and the person had to know which address was meant."""
        text = "run 'git-remote-seafile upgrade <url>' once, or git remote set-url origin <url>"
        self.assertEqual(url.with_url(text, "seafile://alice:s3cret@host/lib/r"), "run 'git-remote-seafile upgrade seafile://https://host/lib/r' once, or git remote set-url origin <url>")
        self.assertEqual(url.with_url("git-remote-seafile doctor <url> --set-history 30", "seafile://My Library/r"), 'git-remote-seafile doctor "seafile://My Library/r" --set-history 30')
        self.assertEqual(url.with_url(text, ""), text)


if __name__ == "__main__":
    unittest.main()
