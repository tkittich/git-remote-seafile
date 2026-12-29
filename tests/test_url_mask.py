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
