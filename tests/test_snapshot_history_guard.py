"""test_snapshot_history_guard.py - retention refuses a history with holes (ROADMAP V7).

``--payload-gc --payload-delete`` deletes whatever no manifest in the history names.  A vault
read in place that is shallow, partial or missing an object would make live payload objects look
unreferenced, so it is refused before anything is decided.
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "tools"))

import seafile_snapshot as snap  # noqa: E402

try:
    from _helpers import remove_tree  # noqa: E402
except ImportError:  # run as ``python -m unittest tests.<module>``
    from tests._helpers import remove_tree  # noqa: E402

SHA = "a" * 64


def git(repo, *args, check=True):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=check)


class TestIncompleteHistory(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="grs-history-"))
        self.addCleanup(remove_tree, self.tmp)
        self.vault = self.tmp / "vault"
        self.vault.mkdir()
        git(self.vault, "init", "-q", "-b", "snapshot")
        git(self.vault, "config", "user.email", "a@b")
        git(self.vault, "config", "user.name", "n")
        (self.vault / "a.txt").write_text("before payload mode\n")
        git(self.vault, "add", "a.txt")
        git(self.vault, "commit", "-qm", "old snapshot, no manifest")
        (self.vault / ".seafile-payload").mkdir()
        manifest = {"format": 2, "files": [{"path": "big.bin", "size": 5, "sha256": SHA,
                                          "mode": "100644", "mtime_ns": 1}]}
        (self.vault / ".seafile-payload" / "manifest.json").write_text(json.dumps(manifest))
        git(self.vault, "add", ".")
        git(self.vault, "commit", "-qm", "snapshot with a manifest")

    def read(self, vault=None):
        return snap._hashes_in_history(None, vault or self.vault)

    def test_a_complete_vault_is_read_and_a_commit_without_a_manifest_is_not_a_hole(self):
        history = self.read()
        self.assertEqual(list(history.hashes), [SHA])

    def test_a_vault_that_lost_a_manifest_blob_is_refused(self):
        blob = git(self.vault, "rev-parse", "HEAD:.seafile-payload/manifest.json").stdout.strip()
        loose = self.vault / ".git" / "objects" / blob[:2] / blob[2:]
        os.chmod(loose, 0o666)
        loose.unlink()
        with self.assertRaises(snap.SnapshotError) as ctx:
            self.read()
        self.assertIn("the history to read is incomplete", str(ctx.exception))
        self.assertIn("not in its object store", str(ctx.exception))

    def test_a_vault_that_lost_a_manifest_blob_is_refused_on_the_deleting_path_too(self):
        """Review c305b0a fable-S2-1: with a remote the vault was read through an alternate and
        nothing walked its objects, so the lost manifest read as "no manifest"."""
        remote = self.tmp / "remote.git"
        git(self.tmp, "clone", "-q", "--bare", str(self.vault), str(remote))
        blob = git(self.vault, "rev-parse", "HEAD:.seafile-payload/manifest.json").stdout.strip()
        loose = self.vault / ".git" / "objects" / blob[:2] / blob[2:]
        os.chmod(loose, 0o666)
        loose.unlink()
        with self.assertRaises(snap.SnapshotError) as ctx:
            snap._hashes_in_history(str(remote), self.vault)
        self.assertIn("the history to read is incomplete", str(ctx.exception))

    def test_a_vault_with_a_damaged_manifest_is_refused_with_and_without_a_remote(self):
        """W518: the object file is there and empty, as after a power cut.  git answers "missing" and exit 0, and the walk that finds a deleted one finds nothing."""
        remote = self.tmp / "remote.git"
        git(self.tmp, "clone", "-q", "--bare", str(self.vault), str(remote))
        manifest = {"format": 2, "files": [{"path": "big.bin", "size": 6, "sha256": "b" * 64, "mode": "100644", "mtime_ns": 2}]}
        (self.vault / ".seafile-payload" / "manifest.json").write_text(json.dumps(manifest))
        git(self.vault, "commit", "-qam", "not pushed yet")
        blob = git(self.vault, "rev-parse", "HEAD:.seafile-payload/manifest.json").stdout.strip()
        loose = self.vault / ".git" / "objects" / blob[:2] / blob[2:]
        os.chmod(loose, 0o666)
        for data in (b"", b"not an object"):
            loose.write_bytes(data)
            for source in (None, str(remote)):
                with self.subTest(data=data, remote=bool(source)), self.assertRaises(snap.SnapshotError):
                    self.fail(f"what is in use: {sorted(snap._hashes_in_history(source, self.vault).hashes)}")

    def test_a_pushed_snapshot_whose_copy_in_the_vault_is_damaged_keeps_its_large_files(self):
        """The history is fetched into a repository that borrows the vault's objects, so the damaged copy hides the good one of the remote."""
        remote = self.tmp / "remote.git"
        git(self.tmp, "clone", "-q", "--bare", str(self.vault), str(remote))
        blob = git(self.vault, "rev-parse", "HEAD:.seafile-payload/manifest.json").stdout.strip()
        loose = self.vault / ".git" / "objects" / blob[:2] / blob[2:]
        os.chmod(loose, 0o666)
        for data in (b"", b"not an object"):
            loose.write_bytes(data)
            with self.subTest(data):
                try:
                    found = sorted(snap._hashes_in_history(str(remote), self.vault).hashes)
                except snap.SnapshotError:
                    continue          # refused: nothing is taken out of use
                self.assertEqual(found, [SHA])

    def test_a_vault_that_is_only_behind_the_remote_does_not_say_what_the_newest_snapshot_needs(self):
        """Review of 0.10.24 (R5): retention on another machine may have removed what an old tip needed."""
        remote, ahead = self.tmp / "remote.git", self.tmp / "other"
        git(self.tmp, "clone", "-q", "--bare", str(self.vault), str(remote))
        git(self.tmp, "clone", "-q", str(remote), str(ahead))
        git(ahead, "config", "user.email", "a@b")
        git(ahead, "config", "user.name", "n")
        manifest = {"format": 2, "files": [{"path": "big.bin", "size": 6, "sha256": "b" * 64, "mode": "100644", "mtime_ns": 2}]}
        (ahead / ".seafile-payload" / "manifest.json").write_text(json.dumps(manifest))
        git(ahead, "commit", "-qam", "a newer snapshot from elsewhere")
        git(ahead, "push", "-q", "origin", "snapshot")
        self.assertEqual(list(snap._hashes_in_history(str(remote), self.vault, 1, newest=True).hashes), ["b" * 64])
        self.assertEqual(sorted(snap._hashes_in_history(str(remote), self.vault, 1).hashes), [SHA, "b" * 64], "what is kept does not change")

    def test_an_unpushed_snapshot_counts_as_the_newest(self):
        remote = self.tmp / "remote.git"
        git(self.tmp, "clone", "-q", "--bare", str(self.vault), str(remote))
        manifest = {"format": 2, "files": [{"path": "big.bin", "size": 6, "sha256": "b" * 64, "mode": "100644", "mtime_ns": 2}]}
        (self.vault / ".seafile-payload" / "manifest.json").write_text(json.dumps(manifest))
        git(self.vault, "commit", "-qam", "not pushed yet")
        self.assertEqual(sorted(snap._hashes_in_history(str(remote), self.vault, 1, newest=True).hashes), [SHA, "b" * 64])

    def test_a_shallow_vault_is_refused(self):
        shallow = self.tmp / "shallow"
        git(self.tmp, "clone", "-q", "--depth", "1", self.vault.as_uri(), str(shallow))
        with self.assertRaises(snap.SnapshotError) as ctx:
            self.read(shallow)
        self.assertIn("it is a shallow repository", str(ctx.exception))

    def test_a_partial_clone_is_refused(self):
        git(self.vault, "config", "remote.origin.promisor", "true")
        with self.assertRaises(snap.SnapshotError) as ctx:
            self.read()
        self.assertIn("it is a partial clone", str(ctx.exception))
        self.assertIn("Use a full clone of the vault", str(ctx.exception))

    def test_the_guard_is_quiet_for_a_scratch_repository_fetched_from_a_remote(self):
        # walk=False is the remote path: git's own connectivity check covers it.
        snap.require_complete_history(self.vault / ".git", walk=False)


if __name__ == "__main__":
    unittest.main()
