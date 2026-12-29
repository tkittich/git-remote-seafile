"""A password typed in a URL is in no message that names the URL (round 12, P1-7c; class AB: ``mask_url`` was used at some sites and not at the parse errors)."""

from __future__ import annotations

import pathlib
import sys
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from git_remote_seafile import cli, url  # noqa: E402
from git_remote_seafile.client import LibraryNotFoundError  # noqa: E402
from git_remote_seafile.report import CommandReport  # noqa: E402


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
