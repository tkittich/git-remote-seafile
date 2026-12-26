"""What a file of a later version meets here: it is refused as that, never read as if it were understood, never called damage and never deleted (the format review of 2026-12-27; DESIGN.md
4.4, "Rules for later writers").  Run with ``unittest``, not pytest."""

from __future__ import annotations

import json
import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import test_payload2  # noqa: E402
import test_upgrade2  # noqa: E402

from git_remote_seafile import later, payload2, repolog, upgrade2  # noqa: E402
from git_remote_seafile.snapshot import payload_upload  # noqa: E402

SHA = "ab" * 32


def manifest(**changed) -> str:
    return json.dumps({"format": 2, "files": [{"path": "big.bin", "sha256": SHA, "size": 5, "mode": "100644", "mtime_ns": 1}], **changed})


class ALaterManifest(unittest.TestCase):
    """F1: a plain push read ``files`` whatever the format said, and passed a commit whose other files were nowhere."""

    def test_a_later_format_or_a_later_tool_is_newer_whatever_else_it_holds(self):
        for text in (manifest(format=3), manifest(format=3, files=[]), json.dumps({"format": 3, "parts": []}), manifest(min_git_remote_seafile="99.0"), manifest(min_git_remote_seafile="v99.0.0rc1")):
            with self.subTest(text), self.assertRaisesRegex(repolog.NewerFormat, "upgrade git-remote-seafile"):
                payload2.manifest_hashes(text, "x")

    def test_what_was_read_before_still_is(self):
        old = json.loads(manifest())
        del old["format"]
        for text in (manifest(), json.dumps(old), manifest(format=1), manifest(format=None), manifest(format="odd"), manifest(min_git_remote_seafile="0.9.0"), manifest(min_git_remote_seafile="odd"),
                     manifest(min_git_remote_seafile=None), manifest(extra=1)):
            with self.subTest(text):
                self.assertEqual(payload2.manifest_hashes(text, "x"), {SHA})

    def test_a_release_candidate_reads_what_asks_for_its_release(self):
        for have, needed, newer in (("0.12.0rc12", "0.12.0", False), ("0.12.0rc12", "0.12.1", True), ("0.12.0", "0.12.0rc1", False), ("0.12.0", "0.13", True)):
            with self.subTest((have, needed)), patch.object(later, "__version__", have):
                self.assertIs(later.asks_for_newer(needed), newer)

    def test_the_helper_and_the_snapshot_tool_know_the_same_format(self):
        self.assertEqual(payload2.MANIFEST_FORMAT, payload_upload.PAYLOAD_FORMAT)


class APushOfALaterManifest(test_payload2.PushCase):
    def test_it_is_refused_and_nothing_is_written(self):
        (self.src / ".seafile-payload").mkdir()
        test_payload2.commit_file(self.src, payload2.MANIFEST_PATH, manifest(format=3, files=[], parts=["x"]), "later", self.env)
        pushed = self.push_args()
        self.assertNotEqual(pushed.returncode, 0)
        self.assertIn("is in format 3: upgrade git-remote-seafile", pushed.stderr)
        self.assertNotIn("Traceback", pushed.stderr)
        self.assertIsNone(repolog.read_head(self.client, self.rid, test_payload2.REPO))


class AnUpgradeOverALaterManifest(test_upgrade2.UpgradeCase):
    def test_it_is_refused_before_the_lock_and_by_the_dry_run(self):
        """``upgrade`` passes over a manifest nobody can read; one of a later version can be read, by a later version."""
        self._vault_with([], [b"zzzz"])
        test_upgrade2.commit_file(self.src, ".seafile-payload/manifest.json", manifest(format=3), "later", self.env)
        test_upgrade2.format1.push(self.client, self.rid, test_upgrade2.REPO, self.src, self.env, ["refs/heads/main"])
        before = dict(self.files)
        for check_only in (True, False):
            with self.subTest(check_only=check_only), self.assertRaisesRegex(repolog.NewerFormat, "upgrade git-remote-seafile"):
                upgrade2.upgrade(self.client, self.rid, test_upgrade2.REPO, say=lambda text: None, sleep=lambda s: None, check_only=check_only)
            self.assertEqual({k for k in self.files if "/refs" in k or "/objects" in k or "lock" in k}, {k for k in before if "/refs" in k or "/objects" in k or "lock" in k})
        said = self.upgrade(check=False)
        self.assertNotEqual(said.returncode, 0)
        self.assertNotIn("Traceback", said.stderr)


if __name__ == "__main__":
    unittest.main()
