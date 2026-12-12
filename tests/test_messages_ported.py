"""Messages that no test said until 2026-12-12 (they were listed in ``untested_messages.txt``; their 0.10 tests went with the old test files)."""

from __future__ import annotations

import contextlib
import io
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from git_remote_seafile import packs, refs, scratch  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402
from git_remote_seafile.helper import RemoteHelper  # noqa: E402


def _stderr():
    return contextlib.redirect_stderr(io.StringIO())


class CredentialMessageTests(unittest.TestCase):
    def test_a_stale_credential_git_will_not_erase_is_said(self):
        client = object.__new__(SeafileClient)
        client._git_credential_username = "bob"
        client.server_url = "https://seafile.example.com"
        err = io.StringIO()
        with patch("git_remote_seafile.client_credentials.gitcred.reject", return_value=False), contextlib.redirect_stderr(err):
            client._git_credential_failed()
        self.assertIn("could not erase the stale credential 'bob' from git's store", err.getvalue())


class DefaultedPathTests(unittest.TestCase):
    def test_a_url_with_no_path_says_where_the_repository_lives(self):
        helper = object.__new__(RemoteHelper)
        helper.path_defaulted = True
        helper._refs_cache = {}
        helper.raw_url = "seafile://code"
        helper.repo_path = "/git-repo"
        helper.library_name = "code"
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            helper._note_defaulted_path()
        self.assertIn("names no path, so this repository lives at '/git-repo' in library 'code'", err.getvalue())
        self.assertIn("seafile://code/git-repo", err.getvalue())


class EmptyRefFolderTests(unittest.TestCase):
    def test_an_empty_folder_no_ref_can_be_under_is_ignored_with_a_warning(self):
        """``solo (1)``: what an older client's push of ``solo/child`` over a branch ``solo`` leaves."""
        client = MagicMock()
        folders = {"/repo/refs/heads": [{"name": "solo (1)", "type": "dir"}], "/repo/refs/heads/solo (1)": []}
        client.list_dir.side_effect = lambda rid, path, **kw: folders.get(path, [])
        client.list_dir_listing.side_effect = lambda rid, path, **kw: folders.get(path, [])
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            found = list(refs.iter_refs(client, "rid", "/repo", "refs/heads"))
        self.assertEqual(found, [])
        self.assertIn("Warning: ignoring the empty folder refs/heads/solo (1)", err.getvalue())


class IndexSizeMismatchTests(unittest.TestCase):
    def _pair(self, module):
        calls = []

        def fetch(client, rid, path, dest, **kw):
            calls.append(path)
            pathlib.Path(dest).write_bytes(b"x" * 10)
            return "truncated" if path.endswith(".idx") else None

        return calls, fetch

    def test_a_truncated_index_is_said_and_regenerated_in_the_scratch_store(self):
        calls, fetch = self._pair(scratch)
        with tempfile.TemporaryDirectory() as td, patch.object(scratch, "fetch_pack_artifact", fetch), \
                patch.object(scratch, "run_git_checked", MagicMock()), patch.object(scratch, "_sha256_of", create=True, return_value="0"):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                try:
                    scratch.fetch_and_verify_pack_pair(MagicMock(), "rid", "/p", "pack-a.pack", 10, 10, pathlib.Path(td), pathlib.Path(td),
                                                       {}, lambda done, total: None)
                except Exception:
                    pass                    # what follows the message (index-pack on made-up bytes) is not under test
        self.assertIn("Warning: downloaded pack-a.idx size mismatch; will regenerate locally.", err.getvalue())

    def test_a_truncated_index_is_said_when_a_pack_is_installed(self):
        calls, fetch = self._pair(packs)
        with tempfile.TemporaryDirectory() as td, patch.object(packs, "fetch_pack_artifact", fetch):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                try:
                    packs.fetch_and_install_pack(MagicMock(), "rid", "/p", "pack-a.pack", git_dir=pathlib.Path(td), expected_size=10,
                                                 expected_idx_size=10, installer=lambda *a, **k: None)
                except Exception:
                    pass
        self.assertIn("Warning: downloaded pack-a.idx size mismatch; will regenerate locally.", err.getvalue())


class IncrementalRepackTests(unittest.TestCase):
    def test_a_failed_repack_is_a_note_and_the_snapshot_still_succeeds(self):
        from git_remote_seafile.snapshot import common, profile
        with tempfile.TemporaryDirectory() as td, \
                patch.object(profile, "_object_store_stats", return_value={"size": 512 * 1024, "count": 9}), \
                patch.object(profile.gitrun, "git", side_effect=common.SnapshotError("repack: disk full\nmore")):
            err, out = io.StringIO(), io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
                profile.auto_incremental_repack(pathlib.Path(td), pathlib.Path(td))
        self.assertIn("Note: incremental repack failed (repack: disk full); the snapshot itself succeeded", err.getvalue())
        self.assertIn("consolidating 9 loose object(s)", out.getvalue())


if __name__ == "__main__":
    unittest.main()
