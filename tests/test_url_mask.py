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
              "me:12%2Fs3cret@", "me:%2Fs3cret@", "me:%23s3cret@", "me:1%3Fs3cret@", "me%2Fs3cret@", "s3cret%40", "x%23:s3cret@", "me:12%2Fs3cret%40",
              # W779: the password goes on behind what reads as the host, or its start reads as a port
              "me:p@s3cret/s3cret@", "me:p%40s3cret/s3cret@", "me:p%40s3cret#s3cret@", "me:p@s3cret?s3cret%40", "me:12/s3cret@", "me:/s3cret@", "me:80#s3cret@", "me:x://s3cret@", "me:s3cret://@",
              # W780: what a parser takes for a "/", "?", "#" or "@"
              "me:s3cret\uff1f@", "me:s3cret\uff0fx@", "me:s3cret\u2105@", "me:s3cret\uff20", "me:p\uff20s3cret/s3cret@")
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
        for plain in ("https://sf.example", "http://sf.example:8000/seafile", "https://sf.example/team@files", "sf.example/a%40b", "https://[::1]:80", "https://[::1]:80/a@b", ""):
            with self.subTest(plain=plain):
                self.assertFalse(url.holds_login(plain))
                self.assertEqual((url.server_without_login(plain), url.shown_server(plain)), (plain, plain))
        both = "https://me:s3cret@sf.example/team@files"          # the password may go on behind the host: refused, never guessed at (W779)
        self.assertEqual(url.server_without_login(both), both)
        self.assertTrue(url.holds_login(both))

    def test_no_request_goes_to_a_piece_of_a_password(self):
        """W779: the login was cut at the first "@", and the token went to what came next."""
        import os
        import tempfile
        from unittest import mock

        from git_remote_seafile.client import SeafileClient
        with tempfile.TemporaryDirectory() as home:
            for typed in self.spellings():
                try:
                    os.fsencode(typed)
                except UnicodeEncodeError:
                    continue          # a C locale: no variable can hold it
                with self.subTest(typed=typed), mock.patch.dict(os.environ, {"HOME": home, "USERPROFILE": home, "SEAFILE_SERVER": typed, "SEAFILE_TOKEN": "t0ken"}):
                    try:
                        server = SeafileClient().server_url
                    except Exception:  # noqa: BLE001 - refused: nothing is sent
                        continue
                    self.assertEqual(url.urlparse(server).hostname, self.HOST)

    def test_a_typed_address(self):
        for prefix in ("seafile://", "seafile://https://", "seafile::seafile://http://", "gcrypt::https://", "hg::http://"):
            for login in self.LOGINS:
                typed = f"{prefix}{login}{self.HOST}/lib/path"
                with self.subTest(typed=typed):
                    if login in ("me:12/s3cret@", "me:80#s3cret@"):
                        continue          # reads as a host with a port, and a library with an "@" in its name: a known limit
                    if ":" in login.replace("%40", ""):
                        self.assertNotIn("s3cret", url.mask_url(typed))
                    if "::" in prefix:          # what stands before the address says which program reads it
                        self.assertTrue(url.mask_url(typed).startswith(prefix.partition("::")[0] + "::"), url.mask_url(typed))
                    try:
                        place = url.parse_seafile_url(typed)
                    except ValueError as ex:
                        self.assertNotIn("s3cret", str(ex))
                    else:
                        if place.server_url:
                            self.assertNotIn("s3cret", place.server_url)
        kept = "seafile://https://me@sf.example/team@files/x"
        self.assertEqual(url.parse_seafile_url(kept).library_name, "team@files")          # no password: nothing is in doubt

    def test_a_login_never_moves_the_address_to_another_server(self):
        """Check of W779: with "/" in the password and ``%40`` in a folder's name, the folder's name was taken for the server, and ``sfblob init`` asked that one."""
        for scheme in ("seafile://", "seafile://https://", "seafile::https://", "https://", "seafile://seafile://http://"):
            for login in (*self.LOGINS, "me@x.org:pw/s3cret%40", "me@x.org:pw/s3cret@", "me%3Apw/s3cret@"):
                if login in ("me:12/s3cret@", "me:80#s3cret@"):
                    continue          # the known limit above
                for path in ("/lib/x", "/lib/st%40other.example/x/y", "/lib/st@other.example/x/y", "/lib/st\uff20other.example/x/y"):
                    typed = scheme + login + self.HOST + path
                    with self.subTest(typed=typed):
                        try:
                            server = url.parse_seafile_url(url.typed_address(typed)).server_url
                        except (ValueError, url.argparse.ArgumentTypeError) as ex:
                            self.assertNotIn("s3cret", str(ex))
                            continue
                        self.assertIn(server, (None, f"https://{self.HOST}", f"http://{self.HOST}"))
                        if ":" in url.unquote(login):
                            self.assertNotIn("s3cret", url.mask_url(typed))

    def test_an_at_sign_in_a_folder_is_never_the_end_of_a_login(self):
        """Second check of W779: behind a blank, or a scheme with one slash, the "@" of a folder's name was taken for it."""
        for front in (" seafile://", "\tseafile://", " https://", " seafile://https://", "https:/", "seafile:/", "seafile://https:/", "seafile://https:///", "seafile://"):
            for login in ("", "me@", "me%40", "me@x.org@"):
                for folder in ("me%40other.example", "me@other.example", "me\uff20other.example"):
                    typed = f"{front}{login}cloud.example/lib/{folder}/a/b"
                    for how in (url.typed_address, url.store_address, url.mask_url):
                        with self.subTest(typed=typed, how=how.__name__):
                            try:
                                server = url.parse_seafile_url(how(typed)).server_url
                            except (ValueError, url.argparse.ArgumentTypeError):
                                continue
                            self.assertIn(server, (None, "https://cloud.example"))
        for typed in ("seafile://Notes: 2026/lib/me%40other.example/a/b", "seafile://Notes: 2026/lib/me@other.example/a/b"):
            with self.assertRaises((ValueError, url.argparse.ArgumentTypeError)):
                url.parse_seafile_url(url.typed_address(typed))

    def test_an_address_without_a_login_stays_as_it_is_typed(self):
        """Check of W779: ``host:8443`` was taken for a name and a password when a folder's name had ``%40`` in it, and a message named another place."""
        for host in ("host.example:8443", "host.example", "[::1]", "[::1]:8000", "https://host.example:8443", "http://[::1]:80", "https://host.example", "team", "Notes: 2026"):
            for path in ("/lib/team%40files", "/lib/a%40b/c%40d", "/team%40files/x", "/lib/a\uff20b", "/lib/a@b", "/a%40b"):
                typed = f"seafile://{host}{path}"
                if host == "Notes: 2026" and path.count("/") > 1 or "@" in path and "://" not in host and host != "team":
                    continue          # refused, or written with its server
                with self.subTest(typed=typed):
                    self.assertEqual((url.mask_url(typed), url.without_password(typed)), (typed, typed))

    def test_an_error_repeats_no_login_in_any_form(self):
        parser = url.AddressParser()
        parser.add_argument("--json", action="store_true")
        for words in (["--json=https://me:s3cret@h/x"], ["seafile::https://me:s3cret@h/x"], ["me:s3cret@h/lib/x"], ["--jso=me%3As3cret%40h"], ["--other=https://me:a=s3cret@h/x"], ["-xme:s3cret@h"]):
            said = io.StringIO()
            with self.subTest(words=words), unittest.mock.patch("sys.stderr", said), self.assertRaises(SystemExit):
                parser.parse_args(words)
            self.assertNotIn("s3cret", said.getvalue())
        for kept in ("mail@home", "C:/x@y", "c:\\a@b", "sha256:12", "HEAD@{1}"):
            self.assertEqual(url.mask_word(kept), kept)

    def test_only_an_address_is_refused_where_a_name_belongs(self):
        parser = url.AddressParser()
        url.refuse_address(parser, ["mail@home", "notes:/a@b", "C:/x@y", "me:x@y", "https://host/x", "+abs/x:/a@b"])
        for typed in ("https://me:pw@h/x", "seafile::https://me:pw@h/x", "https:\\me:pw@h", "seafile:/me:pw@h"):
            with self.subTest(typed=typed), unittest.mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
                url.refuse_address(parser, [typed])

    def test_a_message_or_an_exclude_may_hold_an_address(self):
        """Check of W782: a job with ``--message "https://tracker/@bob/12 fixed"`` made no snapshots any more."""
        from git_remote_seafile.snapshot import cli_args
        args = cli_args.parse_args([".", "--message", "https://tracker.example/@bob/12 fixed", "--exclude", "https:/a@b"])
        self.assertEqual(args.message, "https://tracker.example/@bob/12 fixed")

    def test_an_address_in_the_wrong_place(self):
        """W782: ``sfblob status seafile://http://me:password@host/...`` repeated it in the error."""
        import contextlib
        import io

        from git_remote_seafile.blob import overlay_cli
        from git_remote_seafile.snapshot import cli_args
        for typed in ("seafile://http://me:s3cret@h.example/lib/x", "https://me:a b/s3cret%40h.example/x", "seafile://me:s3cret@h.example/lib/x"):
            for words in ([typed], ["status", typed], ["ls", typed], ["delete", typed], ["get", "x", "-o", typed], ["free", typed], ["config", typed], ["forget", typed], ["upgrade", typed], ["x", "--vault", typed],
                          ["x", f"--vault={typed}"], ["restore", typed], ["drill", typed]):
                for run in (lambda words: overlay_cli.main(words), cli_args.parse_args):
                    with self.subTest(words=words, run=run):
                        said = io.StringIO()
                        with contextlib.redirect_stderr(said), contextlib.redirect_stdout(said), contextlib.suppress(SystemExit):
                            run(words)
                        self.assertNotIn("s3cret", said.getvalue())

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
                        if source == "variable" and os.name != "nt" and not typed.isascii() and sys.getfilesystemencoding() == "ascii":
                            continue          # a C locale: no variable can hold it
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
                             ("seafile://me%3As3cret%40host.example/lib/a@b", "seafile://b"), ("seafile://https://me%3As3cret%40host/lib/a@b", "seafile://https://b"),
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
                            self.assertTrue(said.lower().startswith(prefix.strip().lower()), said)
                    for short in (typed.partition("/lib/x")[0], typed.partition("/lib/x")[0] + "/"):          # a server and no library
                        for said in (url.mask_url(short), url.without_password(short), url.typed_address(short)):
                            self.assertNotIn("s3cret", said, short)
        for kept in ("seafile::https://host.example/lib/x", "seafile://seafile::lib/x"):
            self.assertEqual(url.mask_url(kept), kept)

    def test_a_password_of_digits_behind_one_slash_or_three(self):
        """W790: ``me:12`` read as a host and its port, so the address was printed and kept whole, and an e-mail address as the user named another server."""
        for prefix in ("seafile://https:/", "https:/", "seafile::https:/", " seafile://https:/", "seafile://https:///", "https:///", "seafile://https:", "https:"):
            for colon in (":", "%3A"):
                for user in ("me", "me@x.org", "me%40x.org"):
                    for sign in ("/", "?", "#", "%2F", "%3F", "%23"):
                        typed = f"{prefix}{user}{colon}12{sign}s3cret@host.example/lib/x"
                        with self.subTest(typed=typed):
                            self.assertNotIn("s3cret", url.mask_url(typed))
                            with self.assertRaises(ValueError) as refused:
                                url.parse_seafile_url(typed if "seafile" in prefix else "seafile://" + typed)
                            self.assertNotIn("s3cret", str(refused.exception))
                            self.assertNotIn("s3cret", url.shown_server(typed))
        for plain in ("seafile://https:///host/team@files/x", "seafile://https:lib/x@y", "seafile://https:8080/a@b"):          # no login: read as before
            self.assertEqual(url.mask_url(plain), plain)
        for plain in ("seafile:///team@files/x", "seafile:///host:8443/team@files/x"):          # the same place, written with two slashes (W809)
            self.assertEqual(url.mask_url(plain), url.mask_url(plain.replace("///", "//")))
        self.assertEqual(url.parse_seafile_url("seafile:///host:8443/team@files/x").library_name, "team@files")

    def test_a_slash_too_many_shows_no_password(self):
        """W794: ``seafile:///me:password@host/lib`` is read as with two slashes, and doctor, gc and lfs-setup printed the password; lfs-setup kept it."""
        for slashes in ("///", "////", "/////"):
            for server in ("host.example", "https://host.example"):
                typed = "seafile:" + slashes + server.replace("host", "me:s3cret@host") + "/lib/x"
                with self.subTest(typed=typed):
                    for made in (url.mask_url, url.without_password, url.typed_address):
                        self.assertNotIn("s3cret", made(typed))
                    self.assertEqual(url._place(url.without_password(typed)), url._place("seafile://https://host.example/lib/x"))
            for sign in "/?#":          # W809: that one ends the host for a parser, so no login was found behind the slashes
                for server in ("me:s3cret@host.example", "http://me:s3cret@host.example", "https://me:s3cret@host.example"):
                    typed = "seafile:" + slashes + server.replace("s3cret", f"s3{sign}cret") + "/lib/x"
                    with self.subTest(typed=typed):
                        self.assertEqual(url.mask_url(typed), url.mask_url(typed.replace(slashes, "//", 1)))
                        self.assertNotIn("cret", url.mask_url(typed))
                        self.assertNotIn("s3", url.mask_url(typed))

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

    def test_schemeless_double_slash_masks_password(self):
        self.assertEqual(url.mask_url("//user:s3cret@host.example/x"), "//host.example/x")
        self.assertNotIn("s3cret", url.mask_url("//user:s3cret@host.example/x"))


if __name__ == "__main__":
    unittest.main()
