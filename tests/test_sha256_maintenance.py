"""``gc``, ``gc --full`` and ``repair`` of a SHA-256 repository in format 2 (round 12, P2-2).

The scratch repository's object format came from the *names* of the packs, and format 2 names end ``-<start>-<8 hex>``, so it always said SHA-1 and every merge,
``gc --full`` and ``repair`` of a SHA-256 repository failed ("SHA1 mismatch").  The log records the format; a name is only a spelling (class Q)."""

from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import SeafileStub, commit_file, make_helper_env, run_git  # noqa: E402

from git_remote_seafile import gc2, repair2, repolog  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
REPO = "/sha256"
URL = f"seafile://testlib{REPO}"


class Sha256Maintenance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls._tmp = tempfile.TemporaryDirectory(prefix="grs-sha256-")
        cls.work = pathlib.Path(cls._tmp.name)
        cls.env = make_helper_env(cls.work / "bin", cls.stub.base_url, REPO_ROOT)

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()
        cls._tmp.cleanup()

    def setUp(self):
        self.stub.reset()
        self.client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        self.rid = self.client.get_repo_id("testlib")
        self.tag = self.id().rsplit(".", 1)[-1]
        self.src = self.work / f"src-{self.tag}"
        run_git(["init", "--object-format=sha256", "-b", "main", str(self.src)], self.work, self.env)
        run_git(["remote", "add", "origin", URL], self.src, self.env)
        for i in range(5):
            commit_file(self.src, f"f{i}.txt", f"{i}\n", f"c{i}", self.env)
            run_git(["push", "origin", "main"], self.src, self.env)

    def head(self) -> repolog.Head:
        found = repolog.read_head(self.client, self.rid, REPO)
        assert found is not None
        return found

    def test_the_log_says_sha256_and_the_pack_names_do_not(self):
        state = self.head().state
        self.assertEqual(state.object_format, "sha256")
        from git_remote_seafile.scratch import detect_object_format
        self.assertEqual(detect_object_format([p.name for p in state.packs]), "sha1", "the names cannot tell: that is the reason the log's record is used")

    def test_small_packs_are_merged_and_the_clone_still_works(self):
        report = gc2.gc(self.client, self.rid, REPO, threshold=3, freeze_bytes=10 ** 9)
        self.assertEqual(report.merged, 5, report.notes)
        self.assertFalse(report.notes, report.notes)
        self.assertEqual(len(self.head().state.packs), 1)
        dst = self.work / f"clone-{self.tag}"
        run_git(["clone", URL, str(dst)], self.work, self.env)
        self.assertEqual(run_git(["rev-parse", "--show-object-format"], dst, self.env).stdout.strip(), "sha256")
        run_git(["fsck"], dst, self.env)

    def test_gc_full_works(self):
        report = gc2.gc(self.client, self.rid, REPO, threshold=99, freeze_bytes=10 ** 9, full_run=True)
        self.assertFalse(report.notes, report.notes)
        dst = self.work / f"clone-{self.tag}"
        run_git(["clone", URL, str(dst)], self.work, self.env)
        run_git(["fsck"], dst, self.env)

    def test_repair_of_a_sound_repository_reads_every_pack(self):
        before, judged, real = self.head(), [], repair2._judge_pack

        def judge(client, repo_id, base, pack, tmp):
            judged.append(pack.name)
            return real(client, repo_id, base, pack, tmp)

        with patch.object(repair2, "_judge_pack", judge):
            told = repair2.repair(self.client, self.rid, REPO)
        self.assertEqual(told.outcome, repair2.CLEAN, told)
        self.assertIn("nothing to repair", told)
        self.assertEqual(sorted(judged), sorted(p.name for p in before.state.packs))
        self.assertEqual(len(judged), 5)
        self.assertEqual(self.head(), before)
