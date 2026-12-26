"""A failed operation is not a fact about what exists (W110, W111, W113): only a listing that shows a file is gone may lead to leaving it out or calling it lost."""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import format1  # noqa: E402
from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git  # noqa: E402

from git_remote_seafile import payload2, repair2, repolog, upgrade2  # noqa: E402
from git_remote_seafile import snapshot as snap  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402


class AnUpgradedRepository(unittest.TestCase):
    def setUp(self) -> None:
        self.stub = SeafileStub().start()
        self.addCleanup(self.stub.stop)
        holder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(holder.cleanup)
        self.base = pathlib.Path(holder.name)
        self.env = make_helper_env(self.base / "bin", self.stub.base_url, pathlib.Path(os.getcwd()))
        self.client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        self.addCleanup(self.client.close)
        self.rid = self.client.get_repo_id("testlib")
        self.files = self.stub.files.setdefault(self.rid, {})
        src = init_repo(self.base / "src", self.env)
        commit_file(src, "a.txt", "one\n", "first", self.env)
        run_git(["remote", "add", "origin", "seafile://testlib/r"], src, self.env)
        format1.push(self.client, self.rid, "/r", src, self.env, ["refs/heads/main"])
        upgrade2.upgrade(self.client, self.rid, "/r", say=lambda text: None)

    def head(self):
        return repolog.read_head(self.client, self.rid, "/r")

    def test_an_index_is_not_rebuilt_without_a_file_that_could_not_be_copied(self):
        name = "ab" * 32 + "-1-deadbeef"
        self.client.upload_file(self.rid, "/r/payload2/ab", name, b"the only copy", replace=False)
        listed = payload2.write_index(self.client, self.rid, "/r", self.head().top + 1, [name])
        repolog.commit(self.client, self.rid, "/r", lambda state: replace(state, indexes=state.indexes + (listed,)), started_from=None)
        del self.files[f"/r/lists2/{listed.name}"]          # the index is damaged: repair rebuilds it from what the folders hold
        with patch.object(SeafileClient, "copy_entries", lambda *args, **kw: False), self.assertRaisesRegex(upgrade2.UpgradeError, "the index was not rebuilt"):
            repair2.repair(self.client, self.rid, "/r")
        self.assertIn(listed.name, [item.name for item in self.head().state.indexes], "the damaged index stays, so the next run looks again")

    def test_a_take_in_records_nothing_as_lost_when_a_copy_fails(self):
        data = b"a large file written by an old version"
        sha = hashlib.sha256(data).hexdigest()
        other = init_repo(self.base / "old-client", self.env)
        (other / ".seafile-payload").mkdir()
        manifest = {"format": 2, "files": [{"path": "f.bin", "sha256": sha, "size": len(data), "mode": "100644", "mtime_ns": 1}]}
        commit_file(other, ".seafile-payload/manifest.json", json.dumps(manifest), "snapshot", self.env)
        run_git(["branch", "old"], other, self.env)
        format1.push(self.client, self.rid, "/r", other, self.env, ["refs/heads/old"])
        self.client.upload_file(self.rid, f"/r/payload/objects/{sha[:2]}", sha, data, replace=False)
        before = self.head().seq
        real = SeafileClient.copy_entries

        def refuse_the_large_files(client, repo_id, src_parent, names, dst):
            return False if "payload" in src_parent else real(client, repo_id, src_parent, names, dst)

        with patch.object(SeafileClient, "copy_entries", refuse_the_large_files), self.assertRaisesRegex(upgrade2.UpgradeError, "nothing was recorded as lost"):
            upgrade2.upgrade(self.client, self.rid, "/r", say=lambda text: None, sleep=lambda seconds: None)
        self.assertEqual(self.head().seq, before)
        self.assertEqual(self.head().state.lost, ())


class ARestoreReadsTheCommit(unittest.TestCase):
    def test_a_manifest_the_folder_does_not_show_is_not_a_snapshot_without_large_files(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            into = pathlib.Path(tmp)
            git = ["git", "-C", str(into), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
            subprocess.run([*git, "init", "-q"], check=True)
            (into / ".seafile-payload").mkdir()
            (into / snap.payload_upload.PAYLOAD_MANIFEST).write_text("not json", encoding="utf-8")
            subprocess.run([*git, "add", "-A"], check=True)
            subprocess.run([*git, "commit", "-qm", "c"], check=True)
            (into / snap.payload_upload.PAYLOAD_MANIFEST).unlink()
            with self.assertRaisesRegex(snap.SnapshotError, "manifest is unreadable"):
                snap.payload_restore.restore_payload("seafile://testlib/v", into, rev="HEAD")


if __name__ == "__main__":
    unittest.main()
