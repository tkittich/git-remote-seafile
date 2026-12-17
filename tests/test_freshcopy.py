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

from git_remote_seafile import freshcopy  # noqa: E402
from git_remote_seafile.client import SeafileAPIError, SeafileClient  # noqa: E402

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
        with patch.object(self.client, "rename_entry_result", lambda repo_id, path, new: (200, new + " (1)") if real(repo_id, path, new) else (200, None)):
            done, skipped = self.copy()
        self.assertEqual((done, skipped), ({}, 2))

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
