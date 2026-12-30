"""Whose login is used, whose answer counts as done, and what a set-up command keeps (release review 2: W587 to W591)."""
from __future__ import annotations

import io
import json
import os
import pathlib
import sqlite3
import sys
import time
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import e2e_harness  # noqa: E402
import test_gitcred_client  # noqa: E402
import test_lfs_setup  # noqa: E402
import test_login  # noqa: E402
import test_upgrade2  # noqa: E402

from git_remote_seafile import children, cli, client_credentials, gitcred, lfs_setup, servertest  # noqa: E402
from git_remote_seafile import client as client_mod  # noqa: E402
from git_remote_seafile.client import SeafileAPIError, SeafileAuthError, SeafileClient  # noqa: E402
from git_remote_seafile.report import CommandReport  # noqa: E402

Handler = e2e_harness._Handler
URL = test_gitcred_client.URL
PAGE = b"\r\n<!DOCTYPE html><html><body>Please sign in</body></html>"


class TheServerThatTheEnvironmentNames(test_gitcred_client._StoreCase):
    """W668: ``SEAFILE_SERVER`` without a token was passed over, and the push went to the server of the saved login."""

    def setUp(self) -> None:
        super().setUp()
        (self.home / ".git-seafile.json").write_text(json.dumps({"server": URL, "token": "saved"}), encoding="utf-8")

    def test_is_the_one_that_is_used_or_nothing_is(self) -> None:
        with patch.dict(os.environ, {"SEAFILE_SERVER": "https://other.example"}):
            with self.assertRaises(SeafileAuthError) as caught:
                SeafileClient()
            self.assertIn("SEAFILE_SERVER names this server, and no login is saved for exactly this address", str(caught.exception))
            self.assertEqual(SeafileClient(URL).token, "saved")          # the address says which
            gitcred.approve("https://other.example", "seafile-token", "from-git")
            self.assertEqual((SeafileClient().server_url, SeafileClient().token), ("https://other.example", "from-git"))
        with patch.dict(os.environ, {"SEAFILE_SERVER": URL + "/"}):
            self.assertEqual(SeafileClient().token, "saved")

    def test_a_token_without_it_is_mentioned_once(self) -> None:
        with patch.dict(os.environ, {"SEAFILE_TOKEN": "x", "SEAFILE_SERVER": " "}), patch("sys.stderr", io.StringIO()) as err, patch.object(client_credentials, "_SAID_UNUSED", []):
            for _ in range(3):
                self.assertEqual(SeafileClient().token, "saved")
        self.assertEqual(err.getvalue().count("SEAFILE_TOKEN is set without SEAFILE_SERVER, so it is not used"), 1)

    def test_a_password_in_it_is_not_printed(self) -> None:
        with patch.dict(os.environ, {"SEAFILE_SERVER": "https://me:SECRETPW@h.example"}), self.assertRaises(SeafileAuthError) as caught:
            SeafileClient()
        self.assertIn("https://h.example", str(caught.exception))
        self.assertNotIn("SECRETPW", str(caught.exception))


class TheDesktopClientsAccount(test_gitcred_client._StoreCase):
    """W587: git's store did not answer, and the push went on as whoever the desktop client was signed in as."""

    def accounts(self, *names: "str | None", columns: str = "url TEXT, username TEXT, token TEXT, lastVisited INTEGER") -> None:
        path = self.home / "accounts.db"
        path.unlink(missing_ok=True)
        db = sqlite3.connect(path)
        db.execute(f"CREATE TABLE Accounts ({columns})")
        for n, name in enumerate(names):
            if "username" in columns:
                db.execute("INSERT INTO Accounts VALUES (?,?,?,?)", (URL, name, f"token-of-{name}", n))
            else:
                db.execute("INSERT INTO Accounts VALUES (?,?,?)", (URL, f"token-{n}", n))
        db.commit()
        db.close()
        patcher = patch("git_remote_seafile.client.get_candidate_db_paths", return_value=[path])
        patcher.start()
        self.addCleanup(patcher.stop)

    def settings(self, **more: str) -> None:
        (self.home / ".git-seafile.json").write_text(json.dumps({"server": URL, **more}), encoding="utf-8")

    def test_completes_a_server_that_was_named_without_its_scheme(self) -> None:
        """Check of W779: ``SEAFILE_SERVER=cloud.example`` was refused before the account that names it in full was looked at."""
        self.accounts("bob@x.org")
        for typed in (URL.partition("://")[2], "me:pw@" + URL.partition("://")[2]):
            with self.subTest(typed), patch.dict("os.environ", {"SEAFILE_SERVER": typed}):
                client = SeafileClient()
                self.assertEqual((client.server_url, client.token), (URL, "token-of-bob@x.org"))

    def test_is_not_used_for_the_one_the_settings_name(self) -> None:
        for more in ({"credential_store": "git"}, {}):
            with self.subTest(more):
                self.settings(username="alice@x.org", **more)
                self.accounts("bob@x.org", "carol@x.org")
                with self.assertRaises(SeafileAuthError) as caught:
                    SeafileClient(URL)
                self.assertIn("signed in there as bob@x.org, carol@x.org, not as alice@x.org", str(caught.exception))
                self.assertIn("git credential helper had nothing", str(caught.exception))
                self.assertIn("login", str(caught.exception))

    def test_that_an_older_client_left_is_not_used_in_silence(self) -> None:
        """W763: the newer client's file could not be read, and every request went out as the account of the older one."""
        self.accounts("old@x.org")
        damaged = self.home / "new" / "accounts.db"
        damaged.parent.mkdir()
        damaged.write_bytes(b"no database at all" * 100)
        with patch("git_remote_seafile.client.get_candidate_db_paths", return_value=[damaged, self.home / "accounts.db"]), patch.object(client_credentials, "_SAID_PASSED_OVER", []), \
                patch("sys.stderr", io.StringIO()) as err:
            for _again in range(2):
                self.assertEqual(SeafileClient(URL).token, "token-of-old@x.org")
        self.assertEqual(err.getvalue().count(f"{damaged} could not be read"), 1, err.getvalue())
        self.assertIn("the login of old@x.org in", err.getvalue())
        self.assertIn("accounts.db is used instead", err.getvalue())
        with patch("git_remote_seafile.client.get_candidate_db_paths", return_value=[damaged]), self.assertRaises(SeafileAuthError) as caught:
            SeafileClient()          # an address without a server
        self.assertIn(f"{damaged} could not be read", str(caught.exception))

    def test_that_the_settings_name_is_found_behind_a_later_one(self) -> None:
        self.settings(username="Alice@x.org", credential_store="git")
        self.accounts("alice@x.org", "bob@x.org")
        self.assertEqual(SeafileClient(URL).token, "token-of-alice@x.org")

    def test_that_has_no_name_is_not_taken_for_the_one_the_settings_name(self) -> None:
        self.settings(username="alice@x.org", credential_store="git")
        self.accounts("x", columns="url TEXT, token TEXT, lastVisited INTEGER")
        with self.assertRaises(SeafileAuthError) as caught:
            SeafileClient(URL)
        self.assertIn("an account it does not name", str(caught.exception))

    def test_is_used_as_before_where_no_account_is_named(self) -> None:
        self.accounts("alice@x.org", "bob@x.org")
        self.assertEqual(SeafileClient(URL).token, "token-of-bob@x.org")          # the last one visited
        self.accounts("x", columns="url TEXT, token TEXT, lastVisited INTEGER")
        self.assertEqual(SeafileClient(URL).token, "token-0")


class LfsSetup(test_lfs_setup._Repo):
    """W588: ``path`` set by hand was kept, and the arguments that belong to it were replaced."""

    def setUp(self) -> None:
        super().setUp()
        test_lfs_setup.git(self.repo, "remote", "add", "origin", "seafile://code/proj")

    def by_hand(self, args: str) -> None:
        test_lfs_setup.git(self.repo, "config", f"{lfs_setup.AGENT}.path", "C:/py/python.exe")
        test_lfs_setup.git(self.repo, "config", f"{lfs_setup.AGENT}.args", args)

    def args(self) -> str:
        return str(self.cfg(f"{lfs_setup.AGENT}.args"))

    def test_keeps_what_stands_before_the_command(self) -> None:
        for before in ("-m git_remote_seafile ", '"C:/my tools/launch.py" ', '"C:/my lfs-transfer tools/launch.py" ', "'/opt/my lfs-transfer tools/launch.py' ", "/opt/it's/launch.py ", "tool run git-remote-seafile "):
            with self.subTest(before):
                self.by_hand(f"{before}lfs-transfer seafile://code/old")
                self.assertEqual(lfs_setup.stale_lfs_destination(), ("seafile://code/old", ["seafile://code/proj"]))
                rc, out, err = self.setup_lfs()
                self.assertEqual((rc, self.args()), (0, f"{before}lfs-transfer seafile://code/proj"), err)
                self.assertIn("the LFS destination was seafile://code/old", out)
                self.assertIn(f"keeping what {lfs_setup.AGENT}.args starts with: {before.strip()}", out)
                self.assertNotIn("Warning", err)
                self.assertIsNone(lfs_setup.stale_lfs_destination())
                self.assertIn("nothing to change", self.setup_lfs()[1])

    def test_reads_an_odd_value_at_once(self) -> None:
        began = time.monotonic()
        for odd in ("''" * 5000, "'a b'" * 5000, '"" ' * 5000, "x'" * 5001, "a " * 20000):
            self.assertIsNone(lfs_setup._command_of(odd))
        self.assertLess(time.monotonic() - began, 20)

    def test_still_tells_an_address_the_shell_changes(self) -> None:
        self.by_hand("-m git_remote_seafile lfs-transfer seafile://code/pr$oj")
        self.assertEqual(lfs_setup.broken_lfs_address(), "seafile://code/pr$oj")
        self.by_hand('lfs-transfer "seafile://code/an lfs-transfer folder"')
        self.assertEqual(lfs_setup.stale_lfs_destination(), ("seafile://code/an lfs-transfer folder", ["seafile://code/proj"]))
        self.by_hand("lfs-transfer seafile://code/an lfs-transfer folder")
        self.assertEqual(lfs_setup.stale_lfs_destination(), ("seafile://code/an lfs-transfer folder", ["seafile://code/proj"]))

    def test_refuses_arguments_it_cannot_place_the_address_in(self) -> None:
        self.by_hand("--wrapper seafile://code/old")
        rc, out, err = self.setup_lfs()
        self.assertEqual((rc, self.args()), (1, "--wrapper seafile://code/old"))
        self.assertIn("Nothing was changed", err)
        self.assertEqual(self.cfg("lfs.standalonetransferagent"), "")
        # both ways out that it names work
        test_lfs_setup.git(self.repo, "config", "--local", "--remove-section", lfs_setup.AGENT)
        self.assertEqual(self.setup_lfs()[0], 0)
        self.assertEqual(self.args(), "lfs-transfer seafile://code/proj")


class AnAnswerThatIsNotSeafiles(test_upgrade2.UpgradeCase):
    """W589: a page, or a 307 to one, read as "done"."""

    def writes(self) -> "dict[str, object]":
        return {"PUT": lambda: self.client.set_history_limit(self.rid, 30), "DELETE": lambda: self.client.delete_entry(self.rid, "/x/f"), "POST": lambda: self.client.mkdir_p(self.rid, "/new/folder")}

    def test_a_page_with_status_200_is_not_done(self) -> None:
        self.files["/x/f"] = b"1"

        def page(h: "e2e_harness._Handler") -> None:
            h._drain()
            h._send(200, PAGE, "text/html")
        for method, write in self.writes().items():
            with self.subTest(method), patch.object(Handler, f"do_{method}", page), self.assertRaises(SeafileAPIError) as caught:
                write()          # type: ignore[operator]
            self.assertIn("web page and not by Seafile", str(caught.exception))
        self.assertIn("/x/f", self.files)

    def test_a_page_in_answer_to_an_upload_does_not_print_the_link(self) -> None:
        """W751: the path of an upload link is its token."""
        links: "list[str]" = []
        real = Handler.do_POST

        def page(h: "e2e_harness._Handler") -> None:
            if not h.path.startswith("/upload/"):
                return real(h)
            h._drain()
            links.append(h.path.partition("?")[0])
            h._send(200, PAGE, "text/html")

        def send(chunked: bool, replace: bool) -> None:
            with patch.object(client_mod, "CHUNKED_UPLOAD_MIN_BYTES", 4 if chunked else 10**9), patch.object(client_mod, "UPLOAD_CHUNK_BYTES", 4):
                self.client.upload_file(self.rid, "/x", "f", io.BytesIO(b"hello world"), replace=replace)
        for chunked, over in ((False, True), (False, False), (True, True)):
            links.clear()
            with self.subTest(chunked=chunked, over=over), patch.object(Handler, "do_POST", page), self.assertRaises(SeafileAPIError) as caught:
                send(chunked, over)
            self.assertTrue(links)
            self.assertIn("web page and not by Seafile", str(caught.exception))
            self.assertNotIn(links[0], str(caught.exception))

    def test_a_write_sent_on_elsewhere_is_not_done(self) -> None:
        for status, host in ((307, ""), (308, ""), (307, "localhost")):          # another host is another server, whatever the path
            def elsewhere(h: "e2e_harness._Handler", status: int = status, host: str = host) -> None:
                h._drain()
                there = h.headers["Host"].startswith("localhost") if host else h.path.startswith("/portal")
                h.send_response(200 if there else status)
                if not there:
                    h.send_header("Location", f"http://{host}:{h.server.server_address[1]}{h.path}" if host else "/portal/sign-in")
                h.send_header("Content-Length", "0")
                h.end_headers()
            for method, write in self.writes().items():
                with self.subTest((status, host, method)), patch.object(Handler, f"do_{method}", elsewhere), self.assertRaises(SeafileAPIError) as caught:
                    write()          # type: ignore[operator]
                self.assertIn("nothing was written", str(caught.exception))

    def test_a_write_sent_on_to_the_same_address_is_followed(self) -> None:
        self.files["/x/f"] = b"1"
        real, asked = Handler.do_DELETE, []

        def slash(h: "e2e_harness._Handler") -> None:
            asked.append(h.path)
            path, _, query = h.path.partition("?")
            if len(asked) > 1:
                return real(h)
            h._drain()
            h.send_response(308)
            h.send_header("Location", f"{path.rstrip('/')}/?{query}")
            h.send_header("Content-Length", "0")
            h.end_headers()
        with patch.object(Handler, "do_DELETE", slash):
            self.client.delete_entry(self.rid, "/x/f")
        self.assertEqual(len(asked), 2)
        self.assertNotIn("/x/f", self.files)

    def test_a_setting_that_does_not_read_back_is_not_made(self) -> None:
        def quiet(h: "e2e_harness._Handler") -> None:
            h._drain()
            h._json({"success": True})
        out, err = io.StringIO(), io.StringIO()
        helper = MagicMock(client=self.client, repo_id=self.rid)
        with patch.object(Handler, "do_PUT", quiet), patch("sys.stdout", out), patch("sys.stderr", err):
            self.assertFalse(cli._doctor_history(helper, 30, CommandReport()))
        self.assertIn("the setting reads -1", out.getvalue() + err.getvalue())
        self.assertNotIn("now keeps", out.getvalue() + err.getvalue())

    def test_a_setting_that_cannot_be_read_is_said(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with patch.object(SeafileClient, "get_history_limit", return_value=None), patch("sys.stdout", out), patch("sys.stderr", err):
            self.assertTrue(cli._doctor_history(MagicMock(client=self.client, repo_id=self.rid), None, CommandReport()))
        self.assertIn("how long the library keeps its history could not be read", out.getvalue() + err.getvalue())

    def test_a_probe_file_that_stays_is_told(self) -> None:
        self.client.mkdir_p(self.rid, "/probe")

        def quiet(h: "e2e_harness._Handler") -> None:
            h._drain()
            h._json({"success": True})
        with patch.object(Handler, "do_DELETE", quiet):
            self.assertIn("still there", servertest.store_problem(self.client, self.rid, "/probe") or "")
        self.assertIsNone(servertest.store_problem(self.client, self.rid, "/probe"))


class Login(test_login._Fixture):
    def test_judges_a_damaged_file_before_it_asks_or_stores_anything(self) -> None:
        """W590: the token was in git's store when the file turned out to be damaged, and the run ended in a traceback."""
        self._git_home("helper = store --file " + str(pathlib.Path(self._tmp.name) / "cred").replace("\\", "/"))
        for text in ('{"server": "https://old.example", "token": "keep",}', "[1]"):
            for extra in ((), ("--store", "credential"), ("--store", "file")):
                with self.subTest((text, extra)):
                    self.config.write_text(text, encoding="utf-8")
                    post = MagicMock(return_value=test_login._resp(200, {"token": "tok"}))
                    rc, _out, err = self.login(["https://s.example", "--user", "u", *extra], [], post)
                    self.assertEqual(rc, 1)
                    self.assertIn("nothing was changed", err)
                    post.assert_not_called()
                    self.assertIsNone(gitcred.fill("https://s.example", "u").found)
                    self.assertEqual(self.config.read_text(encoding="utf-8"), text)

    def test_says_where_the_token_is_when_the_file_cannot_be_written(self) -> None:
        self._git_home("helper = store --file " + str(pathlib.Path(self._tmp.name) / "cred").replace("\\", "/"))
        post = MagicMock(return_value=test_login._resp(200, {"token": "tok"}))
        for failure in (PermissionError("denied"), test_login.LoginError("damaged meanwhile")):
            with self.subTest(failure), patch("git_remote_seafile.login.save_credentials", side_effect=failure):
                rc, _out, err = self.login(["https://s.example", "--user", "u"], [], post)
            self.assertEqual(rc, 1)
            self.assertIn("the token is in git's credential store as 'seafile-token+u'", err)

    @unittest.skipUnless(gitcred.have_git(), "git is not installed")
    def test_takes_a_name_the_machines_code_page_does_not_have(self) -> None:
        """W591"""
        store = pathlib.Path(self._tmp.name) / "cred"
        self._git_home("helper = store --file " + str(store).replace("\\", "/"))
        with patch.object(children.locale, "getpreferredencoding", return_value="cp1252"):
            self.assertTrue(gitcred.approve("https://s.example", "seafile-token+สมชาย@x.org", "tok"))
            self.assertTrue(gitcred.approve("https://s.example", "seafile-token+rené@x.org", "tok2"))
            self.assertEqual(getattr(gitcred.fill("https://s.example", "สมชาย@x.org").found, "token", None), "tok")
        self.assertIn(b"ren%c3%a9", store.read_bytes().lower())


if __name__ == "__main__":
    os.environ.setdefault("GIT_TERMINAL_PROMPT", "0")
    unittest.main()
