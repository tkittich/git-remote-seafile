"""``config`` and ``status`` through the overlay commands (git_remote_seafile/blob/overlay_cli.py; draft 12 sections 3 and 9).  Run with ``unittest``, not pytest."""

from __future__ import annotations

import json
import pathlib
import re
import shlex
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

from git_remote_seafile.blob import cli_status, format_v1 as fmt  # noqa: E402
from git_remote_seafile.blob.store import Store  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402


class TheConfig(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)

    def test_a_bare_config_lists_the_settings_with_their_defaults(self):
        out = self.ok("config")
        self.assertNotIn("housekeeping", out)
        self.assertIn("wait = 7 days  (the default; nothing was set)", out)

    def test_setting_a_value_writes_a_record_and_shows_it(self):
        self.stub.clock += 2
        self.assertIn("wait = 3d", self.ok("config", "wait", "3d"))
        self.assertIn("wait = 3 days", self.ok("config", "wait"))

    def test_a_wait_that_is_too_short_a_removed_setting_and_a_bad_length_are_refused_with_the_fix(self):
        code, _o, err = self.sf("config", "wait", "1h")
        self.assertEqual(code, 1)
        self.assertIn("wait must be at least 2 hours", err)
        code, _o, err = self.sf("config", "housekeeping", "auto")
        self.assertEqual(code, 1)
        self.assertIn("the housekeeping setting is gone: no command frees space by itself", err)
        code, _o, err = self.sf("config", "wait", "soon")
        self.assertIn("write it as 7d, 2w, 12h or 90min", err)
        code, _o, err = self.sf("config", "pending-expiry", "6h")
        self.assertIn("not a setting any more", err)

    def test_dry_run_writes_nothing_and_a_delete_uses_the_wait_that_was_set(self):
        before = set(self.stub.files[self.rid])
        self.assertIn("would set wait = 3d", self.ok("config", "wait", "3d", "--dry-run"))
        self.assertEqual(set(self.stub.files[self.rid]), before)
        self.stub.clock += 2
        self.ok("config", "wait", "3d")
        self.write("a.txt")
        self.ok("put", "a.txt")
        self.machine.confirm = lambda q: True
        self.ok("delete", "a.txt")
        rec = self.writer.read_store().deletes[0]
        self.assertEqual(rec.obj["wait"], 3 * 86400)


class TheStatus(_Cli):
    def test_with_no_store_it_says_so_and_names_the_command(self):
        out = self.ok("status")
        self.assertIn("no store is set up on this machine", out)
        self.assertIn("next: sfblob init", out)

    def test_it_lists_the_store_its_files_housekeeping_and_the_history(self):
        self.ok("init", ADDRESS)
        self.write("docs/a.txt", b"12345")
        self.write("photos/b.jpg", b"1234567890")
        self.ok("put", "docs", "photos")
        out = self.ok("status")
        self.assertIn("store lib (seafile://lib/store)", out)
        self.assertIn("2 files, 15 bytes in 1 layer", out)
        self.assertIn("largest: photos 10 bytes, docs 5 bytes", out)
        self.assertIn("space last freed: never; wait 7 days", out)
        self.assertIn("the library keeps history for", out)

    def test_a_deleted_path_shows_both_dates_and_the_undo_command(self):
        self.ok("init", ADDRESS)
        self.write("a.txt")
        self.ok("put", "a.txt")
        self.machine.confirm = lambda q: True
        self.ok("delete", "a.txt")
        out = self.ok("status")
        self.assertIn("deleted: a.txt (undo until ", out)
        self.assertIn("sfblob undo a.txt", out)

    def test_several_stores_are_all_listed_and_roots_too(self):
        self.ok("init", ADDRESS)
        self.ok("init", "seafile://other/store")
        folder = self.elsewhere / "work"
        folder.mkdir()
        self.cwd = str(folder)
        self.ok("root", "work")
        out = self.ok("status")
        self.assertIn("store lib ", out)
        self.assertIn("store other ", out)
        self.assertIn(f"roots on this machine: +work -> {folder}", out)

    def test_json_carries_the_schema_and_each_store(self):
        self.ok("init", ADDRESS)
        doc = json.loads(self.ok("status", "--json"))
        self.assertEqual((doc["schema"], doc["ok"], doc["stores"][0]["store"]), (1, True, "lib"))

    def test_a_store_that_cannot_be_read_does_not_stop_the_others(self):
        self.ok("init", ADDRESS)
        self.ok("init", "seafile://other/store")
        real = self.machine.open_store

        def flaky(address: str):
            if "other" in address:
                raise overlay_cli_refusal("down")
            return real(address)

        from git_remote_seafile.blob import overlay_cli
        overlay_cli_refusal = lambda why: overlay_cli.Refusal("store", why)    # noqa: E731
        self.machine.open_store = flaky
        code, out, _e = self.sf("status")
        self.assertEqual(code, 1)
        self.assertIn("store lib ", out)
        self.assertIn("store other (seafile://other/store): could not be read: down", out)

    def test_an_unreadable_file_is_named_and_repair_deletes_it_by_name_after_a_yes(self):
        self.ok("init", ADDRESS)
        self.write("a.txt")
        self.ok("put", "a.txt")
        name = f"pending/0000000009-{'a' * 64}"
        self.stub.files[self.rid][f"{self.store.root}/{name}"] = b"not a record"
        self.stub.birth[(self.rid, f"{self.store.root}/{name}")] = 1000
        self.stub.clock = 9 * 86400          # past any put's lease: a younger one is left alone
        self.assertTrue(fmt.parse_path(name))
        code, out, _e = self.sf("status")
        self.assertEqual(code, 1)
        self.assertIn(f"unreadable file: {name}", out)
        self.assertIn("next: sfblob status --repair", out)
        self.machine.confirm = lambda q: False
        code, _o, err = self.sf("status", "--repair")
        self.assertIn("nothing was changed", err)
        self.assertIn(f"{self.store.root}/{name}", self.stub.files[self.rid])
        code, out, _e = self.sf("status", "--repair", "--yes")
        self.assertIn(f"deleted {name}", out)
        self.assertNotIn(f"{self.store.root}/{name}", self.stub.files[self.rid])

    def test_a_delete_the_server_answered_and_did_not_do_is_not_reported_as_done(self):
        """Round 12, F7: ``deleted <file>`` and exit 0 after a 200 that deleted nothing (a proxy's sign-in page answers 200)."""
        from unittest.mock import patch
        self.ok("init", ADDRESS)
        self.write("a.txt")
        self.ok("put", "a.txt")
        name = f"pending/0000000009-{'a' * 64}"
        self.stub.files[self.rid][f"{self.store.root}/{name}"] = b"not a record"
        self.stub.birth[(self.rid, f"{self.store.root}/{name}")] = 1000
        self.stub.clock = 9 * 86400          # past any put's lease: a younger one is left alone
        with patch.object(cli_status, "_delete_by_name", lambda writer, path: True):
            code, out, _e = self.sf("status", "--repair", "--yes")
        self.assertNotIn(f"deleted {name}", out)
        self.assertIn("still there", out)

    def test_a_name_this_version_does_not_know_is_left_alone_by_repair(self):
        self.ok("init", ADDRESS)
        self.write("a.txt")
        self.ok("put", "a.txt")
        odd = f"{self.store.root}/pending/from-the-future.txt"
        self.stub.files[self.rid][odd] = b"x"
        self.stub.birth[(self.rid, odd)] = 1000
        code, _o, err = self.sf("status", "--repair", "--yes")
        self.assertIn("is not a name this version knows: left alone", err)
        self.assertRegex(err, r"(?s)upgrade git-remote-seafile.*delete it in the library's web interface")          # the advice was to delete it, which may be a later version's record
        self.assertIn(odd, self.stub.files[self.rid])


class TheVerify(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        self.write("a.txt", b"alpha")
        self.ok("put", "a.txt")
        self.sha = next(iter(self.writer.read_store().view_entries().values()))[0]
        self.blob = f"{self.store.root}/blobs/{self.sha[:2]}/{self.sha}"

    def test_a_good_store_verifies(self):
        self.assertIn("checked 1 object", self.ok("status", "--verify"))
        self.assertIn("verified 1 object (their bytes too)", self.ok("status", "--verify", "--deep"))

    def test_verify_without_deep_says_what_it_did_not_look_at(self):
        """Walk-through 2026-12-25, find 13: "verified 1 object", exit 0, of an object whose bytes were damaged at the same size."""
        self.stub.files[self.rid][self.blob] = b"ALPHA"          # the same size, other bytes
        out = self.ok("status", "--verify")
        self.assertNotIn("verified", out)
        self.assertIn("checked 1 object: names and sizes only, no bytes were read", out)
        advised = re.findall(r"`sfblob (status [^`]*)`", out)
        self.assertEqual([shlex.split(x) for x in advised], [["status", "--verify", "--deep"]], out)
        code, out, _e = self.sf(*shlex.split(advised[0]))
        self.assertEqual(code, 1, out)
        self.assertIn("does not read back right", out)
        self.assertEqual(json.loads(self.ok("status", "--verify", "--json"))["stores"][0]["checked"], "names-and-sizes")
        _code, out, _e = self.sf("status", "--deep", "--json")
        self.assertEqual(json.loads(out)["stores"][0]["checked"], "bytes")

    def test_an_object_a_layer_names_that_is_gone_is_a_problem_with_the_path(self):
        del self.stub.files[self.rid][self.blob]
        code, out, _e = self.sf("status", "--verify")
        self.assertEqual(code, 1)
        self.assertIn("an object a layer names is not under its name and could not be brought back: a.txt", out)

    def test_an_object_only_a_tombstone_holds_is_brought_back(self):
        self.client.rename_entry_result(self.rid, self.blob, f"{self.sha}.gc-aaaaaaaaaaaaaaaa")
        out = self.ok("status", "--verify")
        self.assertIn("1 brought back from quarantine", out)
        self.assertIn(self.blob, self.stub.files[self.rid])

    def test_a_deep_verify_finds_bytes_that_do_not_hash(self):
        self.stub.files[self.rid][self.blob] = b"alphX"
        code, out, _e = self.sf("status", "--verify", "--deep")
        self.assertEqual(code, 1)
        self.assertIn("does not read back right", out)

    def test_a_deep_verify_that_could_not_read_a_file_does_not_call_it_damaged(self):
        """W632: it said "does not read back right" and to put an earlier version in its place, for a whole file."""
        with patch.object(SeafileClient, "download_file_to", return_value=False):
            code, out, _e = self.sf("status", "--verify", "--deep")
        self.assertEqual(code, 1)
        self.assertIn("could not be read, so it is not known whether it is whole", out)
        self.assertNotIn("does not read back right", out)
        self.assertIn("If every run says so, keep any copy you have", out)

    def test_a_deep_verify_looks_at_no_folder_twice(self):
        real, asked = SeafileClient.list_dir_checked, []

        def count(client, repo_id, path, *a, **k):
            asked.append(path)
            return real(client, repo_id, path, *a, **k)

        with patch.object(SeafileClient, "list_dir_checked", count):
            self.ok("status", "--verify", "--deep")
        self.assertEqual(len([p for p in asked if p.rstrip("/") == self.blob.rpartition("/")[0]]), 1, asked)

    def test_a_deep_verify_of_an_object_that_went_meanwhile_says_it_is_not_there(self):
        real = Store.prove

        def gone(store, ref, **k):
            self.stub.files[self.rid].pop(self.blob, None)
            return real(store, ref, **k)

        with patch.object(Store, "prove", gone):
            code, out, _e = self.sf("status", "--verify", "--deep")
        self.assertEqual(code, 1)
        self.assertIn("does not read back right", out)


class TheRevertGuard(_Cli):
    """B8 (round 23): the refusal after a reverted library names a command that works, and the machine's cache is one file per schema."""

    def setUp(self) -> None:
        super().setUp()
        self.machine.cache_dir = self.work / "meta"
        self.ok("init", ADDRESS)

    def test_a_reverted_library_is_refused_with_the_command_and_accepting_it_lets_the_put_go_on(self):
        self.write("a.txt", b"a")
        self.write("b.txt", b"b")
        self.ok("put", "a.txt")
        self.ok("put", "b.txt")
        self.assertTrue((self.work / "meta" / "meta-v2.sqlite").exists())
        layers = sorted(k for k in self.stub.files[self.rid] if "/layers/" in k)
        del self.stub.files[self.rid][layers[0]]                          # the library lost a layer this machine saw
        self.write("c.txt", b"c")
        code, _o, err = self.sf("put", "c.txt")
        self.assertEqual(code, 1)
        self.assertIn("sfblob status --accept-revert", err)
        self.assertIn("layer(s) this machine saw are no longer listed", err)
        code, out, err = self.sf("status", "--accept-revert", "--yes")
        self.assertEqual(code, 0, err)
        self.assertIn("this machine forgot the layers it has seen", out)
        self.assertEqual(self.sf("put", "c.txt")[0], 0)

    def test_without_a_cache_there_is_nothing_to_forget(self):
        self.machine.cache_dir = None
        out = self.ok("status", "--accept-revert")
        self.assertIn("this machine keeps no memory of the layers it has seen", out)


class TheRevertOfOneStore(_Cli):
    def test_accept_revert_with_two_stores_wants_one_named(self):
        """W389: without ``--store`` it forgot what every store had seen."""
        self.machine.cache_dir = self.work / "meta"
        self.ok("init", ADDRESS)
        self.ok("init", "seafile://other/store")
        code, out, err = self.sf("status", "--accept-revert", "--yes")
        self.assertNotEqual(code, 0, out)
        self.assertIn("one store at a time", out + err)


if __name__ == "__main__":
    unittest.main()
