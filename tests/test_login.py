"""test_login.py - ``git-remote-seafile login`` trades a password for a stored token."""

from __future__ import annotations

import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from git_remote_seafile import gitcred, login
from git_remote_seafile.cli import main
from git_remote_seafile.login import (
    LoginError,
    normalise_server,
    obtain_token,
    run_login,
    save_credentials,
)

SECRET_PASSWORD = "correct horse battery staple"


def _resp(status=200, body=None, headers=None):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = body if body is not None else {}
    r.headers = headers or {}
    return r


class ALoginThatStaysHere(unittest.TestCase):
    def test_no_proxy_sees_a_request_to_this_computer(self):
        """W795: plain HTTP is allowed to a loopback address because nobody is on the way; with HTTP_PROXY set the proxy was, and got the password and the token."""
        import http.server
        import threading

        from git_remote_seafile.client import SeafileClient
        from git_remote_seafile.login import request_token
        seen: "dict[str, list[str]]" = {"proxy": [], "server": []}

        def serve(who: str) -> str:
            class Handler(http.server.BaseHTTPRequestHandler):
                def do_GET(self) -> None:
                    self.rfile.read(int(self.headers.get("Content-Length") or 0))
                    seen[who].append(self.path)
                    body = b'{"token": "t"}'
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                do_POST = do_GET

                def log_message(self, *args: object) -> None:
                    pass
            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            return f"127.0.0.1:{server.server_address[1]}"
        proxy, here = serve("proxy"), serve("server")
        with patch.dict(os.environ, {"HTTP_PROXY": f"http://{proxy}", "http_proxy": f"http://{proxy}", "ALL_PROXY": f"http://{proxy}", "NO_PROXY": "", "no_proxy": ""}):
            self.assertEqual(request_token(f"http://{here}", "me", "made-up").status_code, 200)
            client = SeafileClient(server_url=f"http://{here}", token="made-up")
            for session in (client.session, client._file_session):
                self.assertEqual(session.get(f"http://{here}/api2/x").status_code, 200)
            self.assertEqual((seen["proxy"], len(seen["server"])), ([], 3))
            self.assertEqual(client._file_session.get("http://seafile.example/x").status_code, 200)          # any other host as before
        self.assertEqual(seen["proxy"], ["http://seafile.example/x"])


class _Fixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.config = Path(self._tmp.name) / ".git-seafile.json"
        # No test may reach the developer's own credential store: git sees only this file, with no helper.
        self._git_home("helper =")

    def _git_home(self, helper_line):
        home = Path(self._tmp.name)
        cfg = home / "gitconfig"
        cfg.write_text(f"[credential]\n\t{helper_line}\n", encoding="utf-8")
        env = {"GIT_CONFIG_GLOBAL": str(cfg), "GIT_CONFIG_NOSYSTEM": "1", "HOME": str(home),
               "USERPROFILE": str(home), "PATH": os.environ.get("PATH", ""),
               "SYSTEMROOT": os.environ.get("SYSTEMROOT", "")}
        patcher = patch.dict("os.environ", env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        return home

    def login(self, args, answers, post, **kw):
        """Run the command with scripted prompts; returns (rc, stdout, stderr)."""
        answers = list(answers)
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            rc = run_login(
                args,
                ask=lambda prompt: answers.pop(0),
                ask_secret=lambda prompt: SECRET_PASSWORD,
                post=post,
                config_path=self.config,
                interactive=True,
                **kw,
            )
        return rc, out.getvalue(), err.getvalue()


class TestLogin(_Fixture):
    def test_a_token_is_saved_and_the_password_is_not(self):
        post = MagicMock(return_value=_resp(200, {"token": "tok123"}))
        rc, out, err = self.login(["seafile.example.com", "--user", "me@example.com"], [], post)
        self.assertEqual(rc, 0, err)
        saved = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(saved, {"server": "https://seafile.example.com", "token": "tok123",
                                 "username": "me@example.com"})
        self.assertNotIn(SECRET_PASSWORD, self.config.read_text(encoding="utf-8"))
        self.assertNotIn(SECRET_PASSWORD, out + err)
        self.assertNotIn("tok123", out + err)
        self.assertNotIn("the file held", err, "there was no other account to speak of")
        self.assertIn("(the password is not)", out)
        self.assertIn("Next: git-remote-seafile doctor", out)
        if os.name != "nt":
            self.assertEqual(self.config.stat().st_mode & 0o777, 0o600, "others can read the token")
        url = post.call_args.args[0]
        self.assertEqual(url, "https://seafile.example.com/api2/auth-token/")
        self.assertEqual(post.call_args.kwargs["data"]["password"], SECRET_PASSWORD)

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_the_file_is_owner_only(self):
        post = MagicMock(return_value=_resp(200, {"token": "tok"}))
        self.login(["https://s.example", "--user", "u"], [], post)
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)

    def test_it_asks_for_what_it_was_not_given(self):
        post = MagicMock(return_value=_resp(200, {"token": "tok"}))
        rc, out, err = self.login([], ["s.example", "me"], post, known_server="https://s.example")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(self.config.read_text(encoding="utf-8"))["username"], "me")

    def test_a_two_factor_code_is_asked_for_and_sent_in_the_otp_header(self):
        need_otp = _resp(400, {}, {"X-Seafile-OTP": "required"})
        post = MagicMock(side_effect=[need_otp, _resp(200, {"token": "tok"})])
        rc, out, err = self.login(["https://s.example", "--user", "u"], ["123456"], post)
        self.assertEqual(rc, 0, err)
        self.assertEqual(post.call_args_list[1].kwargs["headers"], {"X-SEAFILE-OTP": "123456"})

    def test_a_wrong_password_saves_nothing_and_says_so(self):
        post = MagicMock(return_value=_resp(400, {"non_field_errors": ["bad"]}))
        rc, out, err = self.login(["https://s.example", "--user", "u"], [], post)
        self.assertEqual(rc, 1)
        self.assertIn("refused that username or password", err)
        self.assertFalse(self.config.exists())

    def test_a_second_account_replaces_the_first_with_a_note_and_keeps_other_keys(self):
        self.config.write_text(json.dumps({"server": "https://old.example", "token": "old",
                                           "extra": 1}), encoding="utf-8")
        post = MagicMock(return_value=_resp(200, {"token": "new"}))
        rc, out, err = self.login(["https://s.example", "--user", "u"], [], post)
        self.assertEqual(rc, 0, err)
        self.assertIn("Note: the file held an account for https://old.example", err)
        saved = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual((saved["server"], saved["token"], saved["extra"]),
                         ("https://s.example", "new", 1))

    def test_plain_http_is_refused_before_the_password_is_asked_for(self):
        post = MagicMock()
        rc, out, err = self.login(["http://seafile.example.com", "--user", "u"], [], post)
        self.assertEqual(rc, 1)
        self.assertIn("is plain HTTP", err)
        post.assert_not_called()
        self.assertEqual(normalise_server("http://localhost:8000"), "http://localhost:8000")

    def test_a_password_in_the_address_is_refused_and_never_printed_or_saved(self):
        """fable-B3 (review dfd2269): ``login https://user:secret@host`` printed the password
        and wrote it to the config file beside "the password is not" saved."""
        post = MagicMock()
        rc, out, err = self.login(["https://me:hunter2@seafile.example.com", "--user", "u"], [], post)
        self.assertEqual(rc, 1)
        self.assertIn("user name or password in it", err)
        self.assertNotIn("hunter2", out + err)
        post.assert_not_called()
        self.assertFalse(self.config.exists())

    def test_an_address_with_one_slash_is_refused_without_its_password(self):
        for typed in ("https:/me:s3cret@host", "HTTP:me:s3cret@host"):
            with self.assertRaises(login.LoginError) as said:
                login.normalise_server(typed)
            self.assertIn("needs two slashes after", str(said.exception))
            self.assertNotIn("s3cret", str(said.exception))
        self.assertEqual(login.normalise_server("https:8443"), "https://https:8443")          # a machine of that name

    def test_a_public_name_that_starts_with_127_is_not_loopback(self):
        # A prefix test accepted these, and a password then travelled over plain HTTP.
        for server in ("http://127.example.com", "http://127.0.0.1.nip.io", "http://localhost.example.com"):
            with self.subTest(server=server):
                with self.assertRaises(LoginError):
                    normalise_server(server)
        # `http://[::1]` with no port lost its host to a cut at the last colon
        # (review 4f1cdd4, deepseek-v4.1-flash G1.1).
        for server in ("http://127.0.0.1:8000", "http://localhost", "http://[::1]:8000",
                       "http://[::1]", "http://LOCALHOST."):
            with self.subTest(server=server):
                self.assertEqual(normalise_server(server), server)

    def test_a_redirect_is_not_followed_and_the_password_is_not_sent_on(self):
        post = MagicMock(return_value=_resp(307, headers={"Location": "https://elsewhere.example/api2/auth-token/"}))
        rc, out, err = self.login(["seafile.example.com", "--user", "u"], [], post)
        self.assertEqual(rc, 1)
        self.assertIn("redirected the login to elsewhere.example", err)
        self.assertFalse(self.config.exists())
        self.assertIs(post.call_args.kwargs["allow_redirects"], False)
        self.assertEqual(post.call_count, 1)

    def test_it_needs_a_terminal(self):
        err = io.StringIO()
        with patch("sys.stderr", err):
            rc = run_login([], interactive=False, config_path=self.config)
        self.assertEqual(rc, 1)
        self.assertIn("needs a terminal", err.getvalue())

    def test_an_unknown_option_is_a_usage_error(self):
        with patch("sys.stderr", io.StringIO()) as err:
            rc = run_login(["--password", "x"], interactive=True, config_path=self.config)
        self.assertEqual(rc, 2)
        self.assertIn("Usage: git-remote-seafile login", err.getvalue())

    def test_an_address_nobody_can_read_and_a_password_with_a_slash(self):
        for raw in ("https://me:S3cret/x@host.example", "me:S3cret#x@host.example"):
            with self.subTest(raw), self.assertRaisesRegex(LoginError, "user name or password in it") as caught:
                normalise_server(raw)
            self.assertNotIn("S3cret", str(caught.exception))
        for raw in ("htps://me:S3cret@host.example", "ftp://me:S3cret/x@host.example"):
            with self.subTest(raw), self.assertRaisesRegex(LoginError, "'[a-z]+://host.example' is not an http") as caught:
                normalise_server(raw)
            self.assertNotIn("S3cret", str(caught.exception))
        self.assertEqual(normalise_server("https://host.example/@sea"), "https://host.example/@sea")
        for raw in ("https://[::1", "https://a.example:port", "https://:443"):
            with self.subTest(raw), self.assertRaisesRegex(LoginError, "is not a server address"):
                normalise_server(raw)

    def test_a_settings_file_with_a_server_nobody_can_read(self):
        """Mended by hand: the login ended in a traceback, after the password was given."""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "settings.json"
            path.write_text('{"server": "https://a.example:port", "token": "t"}', encoding="utf-8")
            note = save_credentials(path, "https://a.example", "new", "me")
            self.assertIn("held an account for https://a.example:port", note or "")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["server"], "https://a.example")
            for held in ("https://me:S3cret/x@old.example", "https://me:S3cret@old.example"):
                path.write_text(json.dumps({"server": held, "token": "t"}), encoding="utf-8")
                self.assertIn("held an account for https://old.example;", save_credentials(path, "https://a.example", "new", "me") or "")

    def test_a_server_that_is_not_seafile_is_named(self):
        with self.assertRaises(LoginError) as ctx:
            obtain_token("https://s.example", "u", "p", ask=input,
                         post=MagicMock(return_value=_resp(404)))
        self.assertIn("has no Seafile API", str(ctx.exception))
        for answer in (_resp(500), _resp(200, {"token": ""}), _resp(200, {"token": 5}), _resp(200, {})):
            with self.subTest(answer.status_code), self.assertRaises(LoginError) as ctx:
                obtain_token("https://s.example", "u", "p", ask=input, post=MagicMock(return_value=answer))
            self.assertNotIn("has no Seafile API", str(ctx.exception))

    def test_ctrl_c_at_a_prompt_cancels_and_saves_nothing(self):
        def interrupt(prompt):
            raise KeyboardInterrupt

        err = io.StringIO()
        with patch("sys.stdout", io.StringIO()), patch("sys.stderr", err):
            rc = run_login(["https://s.example", "--user", "u"], ask_secret=interrupt,
                           config_path=self.config, interactive=True)
        self.assertEqual(rc, 1)
        self.assertIn("login cancelled; nothing was saved", err.getvalue())
        self.assertFalse(self.config.exists())

    def test_a_token_that_cannot_be_written_is_reported(self):
        post = MagicMock(return_value=_resp(200, {"token": "tok"}))
        with patch("git_remote_seafile.login.save_credentials", side_effect=PermissionError("denied")):
            rc, out, err = self.login(["https://s.example", "--user", "u"], [], post)
        self.assertEqual(rc, 1)
        self.assertIn("the token could not be saved to", err)

    def test_an_unreadable_credentials_file_is_not_written_over(self):
        self.config.write_text('{"server": "https://old.example", "token": "keep",}', encoding="utf-8")
        before = self.config.read_bytes()
        post = MagicMock(return_value=_resp(200, {"token": "tok"}))
        rc, _out, err = self.login(["https://s.example", "--user", "u"], [], post)
        self.assertEqual(rc, 1, err)
        self.assertIn("is not valid JSON", err)
        self.assertEqual(self.config.read_bytes(), before)

    def test_save_is_atomic_and_leaves_no_temp_file(self):
        save_credentials(self.config, "https://s.example", "t", "u")
        self.assertEqual(sorted(p.name for p in self.config.parent.iterdir()), [self.config.name, "gitconfig"])

    def test_save_retries_permission_error_on_windows(self):
        from git_remote_seafile import login as login_mod

        real_replace = login_mod.os.replace
        calls = [0]

        def flaky_replace(src, dst):
            calls[0] += 1
            if calls[0] == 1:
                raise PermissionError("locked")
            return real_replace(src, dst)

        with patch.object(login_mod.os, "name", "nt"), patch.object(login_mod.os, "replace", flaky_replace), \
                patch.object(login_mod.time, "sleep"):
            save_credentials(self.config, "https://s.example", "t", "u")
        self.assertEqual(calls[0], 2)
        self.assertEqual(json.loads(self.config.read_text(encoding="utf-8"))["token"], "t")

    def test_it_is_a_listed_subcommand(self):
        out = io.StringIO()
        with patch("sys.argv", ["git-remote-seafile", "login", "--bogus"]), \
                patch("sys.stderr", io.StringIO()):
            self.assertEqual(main(), 2)
        with patch("sys.argv", ["git-remote-seafile", "--help"]), patch("sys.stdout", out):
            main()
        self.assertIn("login [<server>]", out.getvalue())


@unittest.skipUnless(gitcred.have_git(), "git is not installed")
class TestLoginStoreCredential(_Fixture):
    """CREDENTIAL.md R7: approve, prove by read-back, only then drop the plaintext token."""

    def _login(self):
        post = MagicMock(return_value=_resp(200, {"token": "tok123"}))
        return self.login(["https://s.example", "--user", "me@example.com", "--store", "credential"], [], post)

    def test_the_token_goes_to_git_and_the_file_loses_its_token(self):
        home = self._git_home("helper = store --file " + str(Path(self._tmp.name) / "cred").replace("\\", "/"))
        self.config.write_text(json.dumps({"server": "https://s.example", "token": "old", "username": "x"}),
                               encoding="utf-8")
        rc, out, err = self._login()
        self.assertEqual(rc, 0, err)
        saved = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(saved, {"server": "https://s.example", "username": "me@example.com",
                                 "credential_store": "git"})
        found = gitcred.fill("https://s.example", "me@example.com").found
        self.assertEqual(found.token, "tok123")
        self.assertNotIn("tok123", out + err)
        self.assertIn("Logged in to https://s.example as me@example.com; the token is in git's credential store as", out)
        self.assertIn("a scheduled job that runs without your desktop session may not reach it", out)
        self.assertIn("Next: git-remote-seafile doctor", out)
        self.assertNotIn("None", out + err)
        self.assertEqual(home, Path(self._tmp.name))

    def _linked(self):
        shared = self.config.parent / "dotfiles"
        shared.mkdir()
        (shared / "s.json").write_text(json.dumps({"server": "https://s.example", "token": "old-token", "username": "x"}), encoding="utf-8")
        try:
            os.symlink(shared / "s.json", self.config)
        except OSError:
            self.skipTest("no symbolic links here")
        return shared / "s.json"

    def test_behind_a_link_the_file_it_leads_to_loses_the_token(self):
        """W778: the link was replaced, the message said that the file holds no token, and the old one stayed behind the link."""
        self._git_home("helper = store --file " + str(Path(self._tmp.name) / "cred").replace("\\", "/"))
        shared = self._linked()
        rc, _out, err = self._login()
        self.assertEqual(rc, 0, err)
        self.assertTrue(self.config.is_symlink())
        self.assertNotIn("token", json.loads(shared.read_text(encoding="utf-8")))

    def test_behind_a_link_into_a_folder_that_cannot_be_written(self):
        """Check of W778: this login could never succeed, where it had before; now the link is replaced and the file with the old token named."""
        from git_remote_seafile import login
        shared, real = self._linked(), login._write_settings

        def write(path, settings):
            if path != self.config:
                raise PermissionError(13, "Permission denied")
            real(path, settings)

        with patch.object(login, "_write_settings", write):
            note = save_credentials(self.config, "https://s.example", None, "u", credential_store="git")
        self.assertIn(f"{shared.name} still holds the token of an earlier login", note or "")
        self.assertEqual(json.loads(self.config.read_text(encoding="utf-8")), {"server": "https://s.example", "username": "u", "credential_store": "git"})

    def test_a_new_token_does_not_go_behind_a_link_and_the_old_one_is_named(self):
        shared = self._linked()
        note = save_credentials(self.config, "https://s.example", "new-token", "u")
        self.assertFalse(self.config.is_symlink())
        self.assertIn("still holds the token of an earlier login", note or "")
        self.assertIn("s.json", note or "")
        self.assertNotIn("new-token", shared.read_text(encoding="utf-8"))
        self.assertNotIn("old-token", note or "")

    def test_no_helper_leaves_the_existing_token_and_fails(self):
        self._git_home("helper =")
        original = json.dumps({"server": "https://s.example", "token": "old", "username": "x"})
        self.config.write_text(original, encoding="utf-8")
        rc, out, err = self._login()
        self.assertEqual(rc, 1)
        self.assertEqual(self.config.read_text(encoding="utf-8"), original)
        self.assertIn("did not keep the token", err)

    def test_a_failing_helper_leaves_the_existing_token_and_fails(self):
        self._git_home("helper = !exit 1")
        original = json.dumps({"server": "https://s.example", "token": "old", "username": "x"})
        self.config.write_text(original, encoding="utf-8")
        rc, out, err = self._login()
        self.assertEqual(rc, 1)
        self.assertEqual(self.config.read_text(encoding="utf-8"), original)

    def _default_login(self, *extra):
        post = MagicMock(return_value=_resp(200, {"token": "tok123"}))
        return self.login(["https://s.example", "--user", "me@example.com", *extra], [], post)

    def test_without_the_option_the_token_goes_to_git_when_git_can_keep_it(self):
        self._git_home("helper = store --file " + str(Path(self._tmp.name) / "cred").replace("\\", "/"))
        rc, out, err = self._default_login()
        self.assertEqual(rc, 0, err)
        self.assertNotIn("tok123", self.config.read_text(encoding="utf-8"))
        self.assertEqual(gitcred.fill("https://s.example", "me@example.com").found.token, "tok123")
        self.assertIn("a scheduled job that runs without your desktop session may not reach it", out)

    def test_without_the_option_and_without_a_helper_the_token_goes_to_the_file_and_it_is_said(self):
        rc, out, err = self._default_login()
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(self.config.read_text(encoding="utf-8"))["token"], "tok123")
        self.assertIn("git has no credential store that kept the token", err)

    def test_store_file_does_not_ask_git(self):
        self._git_home("helper = store --file " + str(Path(self._tmp.name) / "cred").replace("\\", "/"))
        rc, out, err = self._default_login("--store", "file")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(self.config.read_text(encoding="utf-8"))["token"], "tok123")
        self.assertFalse((Path(self._tmp.name) / "cred").exists())

    def test_a_file_that_already_holds_this_servers_token_keeps_it_in_the_file(self):
        self._git_home("helper = store --file " + str(Path(self._tmp.name) / "cred").replace("\\", "/"))
        self.config.write_text(json.dumps({"server": "https://s.example", "token": "old"}), encoding="utf-8")
        rc, out, err = self._default_login()
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(self.config.read_text(encoding="utf-8"))["token"], "tok123")
        self.assertIn("the file already holds a token for this server", err)

    def test_a_helper_that_forgets_by_itself_is_not_used_by_default(self):
        self._git_home("helper = cache --timeout=900")
        rc, out, err = self._default_login()
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(self.config.read_text(encoding="utf-8"))["token"], "tok123")
        self.assertIn("`cache`, which forgets the token after a while", err)

    def test_forgets_by_itself_recognizes_scoped_path_and_bang_cache_helpers(self):
        home = self._git_home("helper = store")
        for cfg, expected in (
            ("[credential]\n\thelper = cache\n", True),
            ('[credential "https://example.invalid"]\n\thelper = cache --timeout=300\n', True),
            ("[credential]\n\thelper = /usr/lib/git-core/git-credential-cache\n", True),
            ('[credential]\n\thelper = "C:/Program Files/Git/mingw64/libexec/git-core/git-credential-cache.exe"\n', True),
            ('[credential]\n\thelper = !"C:/Program Files/Git/cmd/git.exe" credential-cache\n', True),
            ("[credential]\n\thelper = !git credential-cache --timeout=300\n", True),
            ("[credential]\n\thelper = cache\n\thelper =\n\thelper = store\n", False),
            ("[credential]\n\thelper = store\n", False),
        ):
            with self.subTest(cfg=cfg.strip()):
                (home / "gitconfig").write_text(cfg, encoding="utf-8", newline="\n")
                self.assertEqual(gitcred.forgets_by_itself(), expected)

    def test_r16_unrelated_cache_helper_does_not_force_token_into_file(self):
        home = self._git_home("helper = store --file " + str(Path(self._tmp.name) / "cred").replace("\\", "/"))
        (home / "gitconfig").write_text(
            "[credential]\n\thelper = store --file " + str(Path(self._tmp.name) / "cred").replace("\\", "/") + "\n"
            '[credential "https://other.example"]\n\thelper = cache --timeout=300\n',
            encoding="utf-8",
            newline="\n",
        )
        rc, _out, err = self._default_login()
        self.assertEqual(rc, 0, err)
        self.assertNotIn("tok123", self.config.read_text(encoding="utf-8"))
        self.assertEqual(gitcred.fill("https://s.example", "me@example.com").found.token, "tok123")
        (home / "gitconfig").write_text(
            "[credential]\n\thelper = cache\n"
            '[credential "https://s.example"]\n\thelper =\n\thelper = store\n',
            encoding="utf-8",
            newline="\n",
        )
        self.assertFalse(gitcred.forgets_by_itself("https://s.example"))

    def test_the_other_values_of_store_are_a_usage_error(self):
        with patch("sys.stderr", io.StringIO()) as err:
            rc = run_login(["--store", "keyring"], interactive=True, config_path=self.config)
        self.assertEqual(rc, 2)
        self.assertIn("--store credential", err.getvalue())

    def test_surrogates_and_unicode_decode_error_fail_cleanly(self):
        post = MagicMock(return_value=_resp(200, {"token": "tok123"}))
        for bad_user in ("me\udc80",):
            rc, _out, err = self.login(["https://s.example", "--user", bad_user], ["secret"], post)
            self.assertEqual(rc, 1)
            self.assertIn("not valid UTF-8", err)
        with patch("sys.stderr", io.StringIO()) as err:
            rc = run_login(
                ["https://s.example", "--user", "me@example.com"],
                ask=lambda _p: "",
                ask_secret=lambda _p: "bad\udcff",
                post=post,
                interactive=True,
                config_path=self.config,
            )
        self.assertEqual(rc, 1)
        self.assertIn("not valid UTF-8", err.getvalue())
        def raise_unicode(_prompt):
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        with patch("sys.stderr", io.StringIO()) as err:
            rc = run_login(
                [],
                ask=raise_unicode,
                ask_secret=lambda _p: "secret",
                post=post,
                interactive=True,
                config_path=self.config,
            )
        self.assertEqual(rc, 1)
        self.assertIn("could not be decoded as UTF-8", err.getvalue())

    def test_redirect_control_chars_are_escaped(self):
        resp = MagicMock(status_code=302, headers={"Location": "https://evil\x1b.example\r/login"})
        post = MagicMock(return_value=resp)
        with self.assertRaises(LoginError) as ctx:
            obtain_token("https://s.example", "u", "p", ask=lambda _p: "", post=post)
        self.assertNotIn("\x1b", str(ctx.exception))
        self.assertIn("\\x1b", str(ctx.exception))

    def test_forgets_by_itself_with_none_ignores_unrelated_scoped_reset(self):
        import subprocess
        proc = subprocess.CompletedProcess(
            ["git", "config"], 0,
            "credential.helper cache\ncredential.https://other.example.helper \n", "",
        )
        with patch.object(gitcred.subprocess, "run", return_value=proc):
            self.assertTrue(gitcred.forgets_by_itself())
            self.assertFalse(gitcred.forgets_by_itself("https://other.example"))
            self.assertFalse(gitcred._scope_matches("https://", "https://s.example"))


if __name__ == "__main__":
    unittest.main()
