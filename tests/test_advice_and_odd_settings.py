"""What two searches of 2026-12-29 found: the advice of every refusal, followed to the end, and every odd setting (W654 to W664)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import subprocess
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_doctor_library import _Helper, run_doctor  # noqa: E402
import test_overlay_cli  # noqa: E402
from test_overlay_cli import ADDRESS, _Cli  # noqa: E402
from test_snapshot_capture import _Fixture  # noqa: E402

from git_remote_seafile import cli  # noqa: E402
from git_remote_seafile.blob import names, overlay_hk, overlay_put, overlay_session  # noqa: E402
from git_remote_seafile.blob.cli_common import undo_command  # noqa: E402
from git_remote_seafile.client import SeafileAPIError, SeafileAuthError, SeafileClient  # noqa: E402
from git_remote_seafile.safety import SafetyError, check_preflight_safety  # noqa: E402
from git_remote_seafile.url import shell_quote  # noqa: E402


class ATokenAndAServer(unittest.TestCase):
    def test_a_line_break_after_the_token_is_no_part_of_it(self):
        self.assertEqual(SeafileClient("https://s.example.com", "abc123\r\n").session.headers["Authorization"], "Token abc123")

    def test_a_token_no_header_can_carry_is_never_printed(self):
        """W655: the error of the library behind the requests held the header, token and all."""
        for token in ("secret\nother", "sécret", "sec ret"):
            with self.assertRaises(SeafileAuthError) as caught:
                SeafileClient("https://s.example.com", token)
            self.assertNotIn(token[:3], str(caught.exception))
            self.assertIn("holds a character that is in no token", str(caught.exception))

    def test_a_password_with_a_slash_in_the_server_setting_is_never_printed(self):
        """The "/" ends the host for a parser, so nothing before it looked like a password (W692)."""
        for server in ("https://me:S3cret/x@h.example", "http://me:S3cret#x@h.example", "http://me:S3cret/x@h.example/seafile"):
            err = io.StringIO()
            with self.subTest(server), contextlib.redirect_stderr(err), self.assertRaisesRegex(SeafileAuthError, "is not the address of a Seafile server") as caught:
                SeafileClient(server, "abc123")
            self.assertNotIn("S3cret", str(caught.exception) + err.getvalue())
            with self.subTest(server, by="the environment"), contextlib.redirect_stderr(err), mock.patch.dict("os.environ", {"SEAFILE_SERVER": server, "SEAFILE_TOKEN": "abc123"}):
                with self.assertRaises(SeafileAuthError) as caught:
                    SeafileClient()
            self.assertNotIn("S3cret", str(caught.exception) + err.getvalue())

    def test_a_server_that_is_no_address_is_no_network_fault(self):
        for server in ("s.example.com", "http://[::1", "ftp://x", "https://"):
            with self.subTest(server), self.assertRaisesRegex(SeafileAuthError, "is not the address of a Seafile server"):
                SeafileClient(server, "abc")
        for server in ("ftp://me:s3cret@x", "me:s3cret@s.example.com", "htps://me:s3/cret@s.example.com"):
            with self.assertRaises(SeafileAuthError) as caught:
                SeafileClient(server, "abc")
            self.assertNotIn("s3", str(caught.exception))
        self.assertEqual(SeafileClient("https://me:s3cret@s.example.com/sf/", "abc").server_url, "https://s.example.com/sf")          # `doctor` prints it


class ACommandToPaste(unittest.TestCase):
    def test_a_name_is_one_word_and_read_as_it_is(self):
        self.assertEqual([shell_quote(n) for n in ("a/b.txt", "a b", "x&y", "it's")], ["a/b.txt", '"a b"', '"x&y"', '"it\'s"'])
        self.assertEqual(shell_quote("$HOME"), "'$HOME'")
        self.assertEqual(shell_quote("it's $5"), "'it''s $5'" if os.name == "nt" else "'it'\\''s $5'")
        self.assertEqual([shell_quote("C:\\a\\b"), shell_quote("C:\\my dir\\")], ['"C:\\a\\b"', '"C:\\my dir\\\\"'] if os.name == "nt" else ["'C:\\a\\b'", "'C:\\my dir\\'"])
        self.assertEqual(undo_command("-dash.txt"), "sfblob undo -- -dash.txt")

    def test_what_doctor_says_to_type_is_one_command_and_not_two_with_a_sign_old_windows_shells_refuse(self):
        _code, out, _err = run_doctor(_Helper(exists=True))
        self.assertNotIn("&&", out)


class TheHelperIsAskedForNoAddress(unittest.TestCase):
    def test_git_is_told_so_and_reads_no_help_text(self):
        """W656: ``git clone seafile::lib/x`` read the help as a repository with nothing in it, and ended well."""
        with mock.patch.object(cli, "_a_program_is_talking", return_value=True), mock.patch("sys.stdout", io.StringIO()) as out, mock.patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(cli._run_helper(["origin", "lib/x"]), 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("is no address of ours: write seafile://LIBRARY/PATH", err.getvalue())


class TheSafetyCheck(unittest.TestCase):
    def test_a_working_tree_that_is_the_library_is_not_sent_to_another_folder_of_it(self):
        client = types.SimpleNamespace(get_repo_id=lambda _name: "r", server_url="https://s.example.com")
        root = pathlib.Path(os.path.realpath(os.getcwd()))
        for tree, offered in ((root, False), (root / "tests", True)):
            with self.assertRaises(SafetyError) as caught:
                check_preflight_safety(client, "Docs", "/tests", local_worktree=tree, push_mode=True,
                                       synced_libs=[{"repo_id": "r", "name": "Docs", "worktree": root, "server_url": "https://s.example.com"}])
            self.assertEqual("ignored subfolder" in str(caught.exception), offered)


class AStore(_Cli):
    def test_no_login_is_said_in_words(self):
        self.ok("init", ADDRESS)
        self.machine.open_store = mock.Mock(side_effect=SeafileAuthError("Could not find Seafile credentials"))
        code, _out, err = self.sf("ls")
        self.assertEqual(code, 1)
        self.assertIn("Error: Could not find Seafile credentials", err)
        self.assertIn("Hint: git-remote-seafile login", err)

    def test_a_list_of_stores_this_version_does_not_know_is_left_alone(self):
        self.ok("init", ADDRESS)
        path = self.cfg / overlay_session.CONFIG_FILE
        good = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps(good), encoding="utf-8-sig")          # as Notepad and Windows PowerShell write it
        self.ok("ls")
        for bad, said in (({**good, "v": 2}, "written by a later version"), ({"v": 1, "stores": {"lib": {}}}, "holds no address for lib"), ({"v": 1, "stores": {"lib": 5}}, "holds no address")):
            path.write_text(json.dumps(bad), encoding="utf-8")
            before = path.read_bytes()
            code, _out, err = self.sf("init", "seafile://other/store")
            self.assertEqual(code, 1)
            self.assertIn(said, err)
            self.assertEqual(path.read_bytes(), before)

    def test_already_there_is_not_said_of_a_store_whose_marker_is_gone(self):
        self.ok("init", ADDRESS)
        self.write("d/a.txt")
        self.ok("put", "d")
        files = self.stub.files[self.rid]
        del files[next(path for path in files if path.endswith("/.seafile-store"))]
        self.stub.listing_cache.clear()
        self.store._marker_checked, self.store.marker = False, {}
        code, out, err = self.sf("put", "d")
        self.assertNotEqual(code, 0, out)
        self.assertIn("the marker was deleted or renamed", err)

    def test_a_password_in_an_address_without_its_scheme(self):
        out = self.ok("init", "me:s3cret@host.example.com/lib/x", "--store", "one")
        self.assertNotIn("s3cret", out + (self.cfg / overlay_session.CONFIG_FILE).read_text(encoding="utf-8"))

    def test_an_older_version_says_what_was_deleted_from_it_since(self):
        """W682: part of a version came back with "proved 1 file" and exit 0, while the time to undo ran out."""
        self.ok("init", ADDRESS)
        for name in ("a", "early", "keep"):
            self.write(f"d/{name}.txt", name.encode())
        self.write("d/a.txt.bak")          # `ls d/a.txt` lists names like it when there is no such path
        self.ok("put", "d")
        self.ok("delete", "d/early.txt", "--yes")          # before the version that is asked for: never a part of it
        os.unlink(self.home / "d" / "early.txt")
        self.write("d/keep.txt", b"kept")
        self.ok("put", "d/keep.txt")          # not the folder: that would clear what older layers hold in it
        first = json.loads(self.ok("ls", "--history", "d", "--json"))["history"][0]["layer"]
        self.stub.clock += 100
        for argv in (("get", "d", "--at", first, "-o", "q0"), ("ls", "d", "--at", first)):
            self.assertNotIn("deleted since", "".join(self.sf(*argv)[1:]))
        self.ok("delete", "d/a.txt", "--yes")
        for argv in (("get", "d", "--at", first, "-o", "q"), ("ls", "d", "--at", first), ("ls", "/", "--at", first)):
            code, _out, err = self.sf(*argv)
            self.assertEqual(code, 0, err)
            self.assertIn("1 file of the version of", err)
            self.assertIn("was deleted since and is left out (first: d/a.txt): `sfblob ls --deleted` lists", err)
        self.stub.clock += 50          # the version of a minute ago: between the put and the delete
        self.assertIn("(first: d/a.txt)", self.sf("ls", "d", "--at", "1min")[2])
        self.assertEqual(json.loads(self.ok("get", "d", "--at", first, "-o", "j", "--json"))["deleted_since"], ["d/a.txt"])
        for argv in (("get", "d/a.txt", "--at", first, "-o", "r"), ("ls", "d/a.txt", "--at", first), ("cat", "d/a.txt"), ("ls", "d/keep.txt", "--at", first)):
            code, _out, err = self.sf(*argv)
            if "d/a.txt" in argv and "--at" in argv:
                self.assertEqual(code, 1)
                self.assertIn("was in the store as of", err)
            else:
                self.assertNotIn("deleted since", err)
        self.assertIn("(without what was deleted after it)", self.ok("ls", "--history", "d"))
        self.ok("undo", "d/a.txt")
        self.assertNotIn("deleted since", self.sf("get", "d", "--at", first, "-o", "s")[2])
        self.assertEqual((self.home / "s" / "d" / "a.txt").read_bytes(), b"a")

    def test_a_version_whose_layer_was_deleted_says_that_an_older_one_is_given(self):
        self.ok("init", ADDRESS)
        for data in (b"one", b"two"):
            self.write("d/a.txt", data)
            self.ok("put", "d/a.txt")
            self.stub.clock += 100
        second = json.loads(self.ok("ls", "--history", "d/a.txt", "--json"))["history"][0]["layer"]
        self.ok("delete", "--at", second, "--yes")
        for argv in (("get", "d", "--at", second, "-o", "q"), ("ls", "d", "--at", second), ("ls", "d/a.txt", "--at", second)):
            code, _out, err = self.sf(*argv)
            self.assertEqual(code, 0, err)
            self.assertIn("an older version is given of 1 file (first: d/a.txt)", err)
            self.assertNotIn("left out", err)
        self.assertIn("older version", str(test_overlay_cli.GetToStandardOutput.raw(self, "cat", "d/a.txt", "--at", second)[2]))

    def test_a_file_the_deleted_version_did_not_hold_is_named_too(self):
        self.ok("init", ADDRESS)
        self.write("d/a.txt", b"one")
        gone = self.write("d/gone.txt", b"gone")
        self.ok("put", "d")
        self.stub.clock += 100
        os.remove(gone)
        self.write("d/a.txt", b"two")
        self.ok("put", "d")
        second = json.loads(self.ok("ls", "--history", "d/a.txt", "--json"))["history"][0]["layer"]
        self.ok("delete", "--at", second, "--yes")
        self.assertIn("an older version is given of 2 files (first: d/a.txt)", self.sf("get", "d", "--at", second, "-o", "q")[2])

    def test_a_deleted_file_is_not_answered_with_another_of_its_name(self):
        """In folder d, `a.txt` is d/a.txt: when that was deleted since, the one in the home folder is not the answer."""
        self.ok("init", ADDRESS)
        for place in ("a.txt", "d/a.txt"):
            self.write(place, place.encode())
        self.ok("put", "a.txt", "d/a.txt")
        layer = json.loads(self.ok("ls", "--history", "d/a.txt", "--json"))["history"][0]["layer"]
        self.ok("delete", "d/a.txt", "--yes")
        os.remove(os.path.join(self.home, "d", "a.txt"))
        self.cwd = os.path.join(self.home, "d")
        for argv in (("ls", "a.txt", "--at", layer), ("get", "a.txt", "--at", layer, "-o", "q")):
            code, out, err = self.sf(*argv)
            self.assertEqual(code, 1, out + err)
            self.assertIn("was deleted since", err)

    def test_undo_of_a_name_that_is_two(self):
        """W657: ``delete`` prints the stored name; pasted in the folder it came from, it is also the name of a file below, and that one came back."""
        self.ok("init", ADDRESS)
        self.write("foo/foo/x.txt")
        self.write("foo/x.txt")
        self.ok("put", "foo")
        self.ok("delete", "foo/foo/x.txt", "--yes")
        self.cwd = str(self.home / "foo")
        self.assertIn("sfblob undo foo/x.txt", self.ok("delete", "x.txt", "--yes"))
        code, _out, err = self.sf("undo", "foo/x.txt")
        self.assertEqual(code, 1)
        self.assertIn("may mean foo/foo/x.txt or foo/x.txt", err)
        at = err.rpartition("--at ")[2].split()[0]
        self.assertIn("back: foo/x.txt", self.ok("undo", "--at", at))

    def test_the_undo_that_delete_prints_works_in_the_folder_it_was_printed_in(self):
        """W666: ``docs`` typed in ``docs`` was read as ``docs/docs`` under the deleted folder, and the answer was that there is nothing to bring back."""
        self.ok("init", ADDRESS)
        self.write("docs/a.txt")
        self.write("docs/b.txt")
        self.ok("put", "docs")
        self.cwd = str(self.home / "docs")
        self.ok("delete", "a.txt", "--yes")
        self.assertIn("sfblob undo docs", self.ok("delete", ".", "--yes"))
        self.ok("undo", "docs/a.txt")
        self.assertIn("back: docs", self.ok("undo", "docs"))
        self.assertEqual(set(overlay_put.OverlayWriter(self.store, "z").read_store().view()), {"docs/a.txt", "docs/b.txt"})

    def test_two_readings_under_one_delete_are_two(self):
        self.ok("init", ADDRESS)
        self.write("docs/docs/c.txt")
        self.write("docs/a.txt")
        self.ok("put", "docs")
        self.cwd = str(self.home / "docs")
        self.ok("delete", ".", "--yes")
        code, _out, err = self.sf("undo", "docs")
        self.assertEqual(code, 1)
        self.assertIn("may mean docs/docs or docs", err)
        self.assertIn("sfblob undo docs/docs   (for docs/docs, run in your home folder)", err)
        self.ok("undo", "--at", err.rpartition("--at ")[2].split()[0])
        self.assertEqual(set(overlay_put.OverlayWriter(self.store, "z").read_store().view()), {"docs/a.txt", "docs/docs/c.txt"})

    def test_a_folder_of_which_only_layers_is_gone_is_no_store_of_011(self):
        from git_remote_seafile.blob import cli_common
        with mock.patch.object(self.store, "_list", side_effect=lambda path, **_k: [{"name": n, "type": "dir"} for n in ("blobs", "deletes", "settings")] if path == self.store.root else [{"name": "aa"}] if path.endswith("blobs") else []):
            self.assertIsNone(cli_common._store_made_by_011(self.store))

    def test_a_marker_of_a_root_from_a_windows_editor_and_a_damaged_one(self):
        self.assertEqual(names.parse_marker("\ufeff" + names.marker_text("work")), "work")
        with self.assertRaises(names.NamesError) as caught:
            names.parse_marker("", self.home)
        self.assertIn(str(self.home), str(caught.exception))
        self.assertIn("sfblob root NAME", caught.exception.hint)

    def test_a_history_entry_that_cannot_be_read_may_be_a_restore(self):
        client = types.SimpleNamespace()
        for odd in (None, "text", {"time": 5}, {"description": None}, {"description": 7, "time": None}):
            client._json_or_none = lambda path, odd=odd, **_kw: {"data": [odd, {"description": "x", "time": 5}]}
            if odd == {"time": 5}:
                self.assertIsNone(overlay_hk.last_revert(client, "r"))
            else:
                with self.subTest(odd), self.assertRaises(overlay_hk.HistoryUnanswered):
                    overlay_hk.last_revert(client, "r")


class DoctorOnAStore(unittest.TestCase):
    def test_it_sets_the_history_that_free_asks_for(self):
        helper = _Helper(exists=True)
        with mock.patch("git_remote_seafile.doctor2.store_here", return_value="/st is an sfblob store"):
            code, out, err = run_doctor(helper, "--set-history", "14")
            self.assertEqual(code, 0, out + err)
            helper.client.set_history_limit.assert_called_once_with("rid", 14)
            self.assertEqual(run_doctor(_Helper(exists=True))[0], 1)
            helper.client.set_history_limit.side_effect = SeafileAPIError("HTTP 500")
            self.assertEqual(run_doctor(helper, "--set-history", "14")[0], 1)


class AVault(_Fixture):
    def setUp(self) -> None:
        super().setUp()
        self.write("a.txt")
        self.write("keep/no.txt")
        rc, out, err = self.snapshot("--exclude", "keep")
        self.assertEqual(rc, 0, out + err)

    def test_settings_that_are_gone_stop_the_run(self):
        """W654: the next run stored what ``--exclude`` had kept out."""
        config = self.vault / ".git" / "config"
        config.write_bytes(b"")
        rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0)
        self.assertIn("what --exclude kept out", out + err)
        self.assertNotIn("no.txt", self.git(self.vault, "ls-tree", "-r", "--name-only", "snapshot"))

    def test_a_damaged_index_is_made_again_when_asked(self):
        index = self.vault / ".git" / "index"
        index.write_bytes(b"DIRC")
        rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0)
        self.assertIn("Run the command again with --rebuild-index", out + err)
        rc, out, err = self.snapshot("--rebuild-index")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("no changes since the last snapshot", out)

    def test_a_branch_whose_commit_is_missing_is_damaged(self):
        blob = self.git(self.vault, "rev-parse", "snapshot:a.txt").strip()
        for named in ("1" * 40, blob):
            (self.vault / ".git" / "refs" / "heads" / "snapshot").write_text(named + "\n", encoding="ascii")
            rc, out, err = self.snapshot()
            self.assertNotEqual(rc, 0)
            self.assertIn("the vault's branch snapshot is damaged", out + err)

    def test_a_new_branch_gets_a_name_later_commands_can_use(self):
        for name in ("HEAD", "@", "a..b", "x.lock", "a b", "refs/heads/snapshot"):
            rc, out, err = self.snapshot("--branch", name)
            self.assertNotEqual(rc, 0, name)
            self.assertIn(f"--branch {name}: that is no good name", out + err)
        self.assertIn("--branch snapshot", out + err)
        self.git(self.vault, "update-ref", "refs/heads/refs/heads/old", "snapshot")          # one from before goes on
        rc, out, err = self.snapshot("--branch", "refs/heads/old")
        self.assertEqual(rc, 0, out + err)

    def test_the_persons_git_settings_stop_no_snapshot(self):
        settings = {"push.gpgSign": "true", "diff.orderFile": "nosuch", "protocol.file.allow": "never"}
        env = {"GIT_CONFIG_PARAMETERS": " ".join(f"'{key}={value}'" for key, value in settings.items()), "GIT_ICASE_PATHSPECS": "1", "GIT_ATTR_SOURCE": "nosuch", "GIT_CONFIG": str(self.src / "nosuch")}
        self.write("a.txt", b"other\n")
        with mock.patch.dict(os.environ, env):
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)

    def git(self, where: object, *args: str) -> str:
        return subprocess.run(["git", "-C", str(where), *args], check=True, capture_output=True, text=True).stdout


if __name__ == "__main__":
    unittest.main()
