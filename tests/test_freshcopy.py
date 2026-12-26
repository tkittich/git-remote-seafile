"""``freshcopy.copy_to_fresh_names``: a copy is counted only when a fresh listing shows it at the original's size (round 10 review, F6).

A real client on the stub, with one answer made wrong at a time (the ratchet on hand-made fake writes is for a reason: a fake that cannot be wrong is no proof)."""

from __future__ import annotations

import contextlib
import io
import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import SeafileStub  # noqa: E402

from git_remote_seafile import freshcopy, payload2  # noqa: E402
from git_remote_seafile.client import SeafileAPIError, SeafileClient, SeafileConnectionError  # noqa: E402

BASE = "/x"


class TheCountIsTheListing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()

    def setUp(self):
        self.stub.reset()
        self.client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        self.rid = self.client.get_repo_id("testlib")
        self.files = self.stub.files.setdefault(self.rid, {})
        self.client.mkdir_p(self.rid, f"{BASE}/src")
        for name, data in (("a", b"0123456789"), ("b", b"abcdefghij")):
            self.client.upload_file(self.rid, f"{BASE}/src", name, data, replace=False)

    def copy(self):
        with contextlib.redirect_stderr(io.StringIO()):
            return freshcopy.copy_to_fresh_names(self.client, self.rid, stage=f"{BASE}/stage", source=f"{BASE}/src", target=f"{BASE}/target",
                                                 names={"a": 10, "b": 10}, new_name=lambda old: old + "-1-new")

    def test_every_copy_that_arrived_at_its_size_is_counted(self):
        done, skipped = self.copy()
        self.assertEqual((done, skipped), ({"a": "a-1-new", "b": "b-1-new"}, 0))
        self.assertIn(f"{BASE}/target/a-1-new", self.files)
        self.assertIn(f"{BASE}/src/a", self.files, "the original is not touched")

    def test_a_copy_the_move_lost_is_not_counted_whatever_the_server_answered(self):
        real = self.client.move_entries
        with patch.object(self.client, "move_entries", lambda repo_id, src, names, dst: real(repo_id, src, [n for n in names if n != "b-1-new"], dst)):
            done, skipped = self.copy()
        self.assertEqual((done, skipped), ({"a": "a-1-new"}, 1))

    def test_a_copy_listed_at_another_size_is_not_counted(self):
        real = self.client.list_dir_checked

        def wrong(repo_id, path, *a, **k):
            return [{**e, "size": 11} if e.get("name") == "a-1-new" else e for e in real(repo_id, path, *a, **k) or []]

        with patch.object(self.client, "list_dir_checked", wrong):
            done, skipped = self.copy()
        self.assertEqual((done, skipped), ({"b": "b-1-new"}, 1))

    def test_a_listing_that_cannot_be_read_proves_nothing_arrived(self):
        with patch.object(self.client, "list_dir_checked", lambda *a, **k: None):
            done, skipped = self.copy()
        self.assertEqual((done, skipped), ({}, 2))

    def test_a_rename_that_lands_under_another_name_is_not_counted(self):
        real = self.client.rename_entry_result
        with patch.object(self.client, "rename_entry_result", lambda repo_id, path, new: real(repo_id, path, new + " (1)")):
            done, skipped = self.copy()
        self.assertEqual((done, skipped), ({}, 2))

    def test_a_rename_whose_connection_dropped_is_judged_by_the_listing(self):
        """The exception ended a repair or an upgrade half way, with the copy renamed."""
        real, calls = self.client.rename_entry_result, []
        for done_first in (True, False):
            with self.subTest(done_first=done_first):
                calls.clear()

                def dropped(repo_id, path, new, done_first=done_first):
                    calls.append(path)
                    if len(calls) > 1:
                        return real(repo_id, path, new)
                    if done_first:
                        real(repo_id, path, new)
                    raise SeafileConnectionError("the connection dropped")

                with patch.object(self.client, "rename_entry_result", dropped):
                    got = self.copy()
                self.assertEqual(got, ({"a": "a-1-new", "b": "b-1-new"}, 0) if done_first else ({}, 2))
                self.assertEqual(len(calls), 2 if done_first else 1, "no caller goes on without every copy, so nothing more is asked")
                for name in [n for n in self.files if "/src/" not in n]:
                    del self.files[name]
                self.stub.listing_cache.clear()

    def test_a_rename_that_was_done_and_answered_with_an_error_is_counted(self):
        self.stub.faults["rename_answer_lost"] = "stage/a"          # done, and the answer is a 500, as from a proxy
        self.assertEqual(self.copy(), ({"a": "a-1-new", "b": "b-1-new"}, 0))
        self.assertNotIn("rename_answer_lost", self.stub.faults)

    def test_the_folders_after_one_that_fell_short_are_counted_and_not_tried(self):
        found = {}
        for prefix, count in (("aa", 1), ("bb", 2), ("cc", 3)):
            names = [f"{prefix}{n:062d}" for n in range(count)]
            for name in names:
                self.client.upload_file(self.rid, f"{BASE}/old/{prefix}", name, b"0123456789", replace=False)
            found[prefix] = dict.fromkeys(names, 10)
        real, said = self.client.rename_entry_result, io.StringIO()
        with patch.object(self.client, "rename_entry_result", lambda r, path, new: (403, None) if "/bb" in path else real(r, path, new)), contextlib.redirect_stderr(said):
            adopted, skipped = payload2.copy_under_new_names(self.client, self.rid, BASE, f"{BASE}/old", found, 1)
        self.assertEqual((len(adopted), skipped), (1, 5))
        self.assertIn("HTTP 403", said.getvalue())

    def test_a_server_that_is_gone_stops_the_run(self):
        gone = SeafileConnectionError("the connection dropped")
        with patch.object(self.client, "rename_entry_result", side_effect=gone), patch.object(self.client, "list_dir", side_effect=gone), self.assertRaises(SeafileConnectionError):
            self.copy()

    def test_a_copy_the_server_refused_is_said_and_counted_never_raised(self):
        def refuse(*args, **kwargs):
            raise SeafileAPIError("HTTP 500")

        with patch.object(self.client, "copy_entries", refuse):
            done, skipped = self.copy()
        self.assertEqual((done, skipped), ({}, 2))

    def test_the_staging_folder_is_removed_only_when_it_is_empty(self):
        self.copy()
        freshcopy.remove_stage(self.client, self.rid, f"{BASE}/stage")
        self.assertEqual([n for n in self.files if n.startswith(f"{BASE}/stage")], [])
        real = self.client.move_entries
        with patch.object(self.client, "move_entries", lambda repo_id, src, names, dst: real(repo_id, src, [n for n in names if n != "a-1-new"], dst)):
            self.copy()
        freshcopy.remove_stage(self.client, self.rid, f"{BASE}/stage")
        self.assertTrue([n for n in self.files if n.startswith(f"{BASE}/stage")], "a staging folder that still holds something is left alone")


if __name__ == "__main__":
    unittest.main()
