"""What a clone holds is what git can read, not what a file name or a record says (release review 1: W570, W571, W572)."""
from __future__ import annotations

import pathlib
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from e2e_harness import commit_file, run_git  # noqa: E402
from test_push2 import REPO, PushCase  # noqa: E402
from test_upgrade2 import REPO as OLD, UpgradeCase  # noqa: E402

from git_remote_seafile import gc2, git_util, helper, lists2  # noqa: E402


class AFetch(PushCase):
    def test_goes_on_after_an_install_that_stopped_before_the_index(self):
        self.push("origin", "main")
        dst = self.clone("c")
        commit_file(self.src, "f2", "f2\n", "f2", self.env)
        self.push("origin", "main")
        name = [p.name for p in self.head().state.packs][-1]
        (dst / ".git/objects/pack" / name).write_bytes(self.files[f"{REPO}/objects/pack2/{name}"])
        run_git(["fetch", "origin"], dst, self.env)
        self.assertEqual(run_git(["rev-parse", "origin/main"], dst, self.env).stdout, run_git(["rev-parse", "main"], self.src, self.env).stdout)

    def test_downloads_what_a_local_gc_pruned_when_only_the_newest_pack_is_new(self):
        self.push("origin", "main")
        run_git(["checkout", "-b", "feature"], self.src, self.env)
        commit_file(self.src, "f1", "f1\n", "f1", self.env)
        self.push("origin", "feature")
        dst = self.work / f"sb-{self.tag}"
        run_git(["clone", "--single-branch", "--branch", "main", f"seafile://testlib{REPO}", str(dst)], self.work, self.env)
        run_git(["gc", "--prune=now"], dst, self.env)
        commit_file(self.src, "f2", "f2\n", "f2", self.env)
        self.push("origin", "feature")
        said = run_git(["fetch", "origin", "feature"], dst, self.env).stderr
        self.assertIn("Downloading them again", said)
        run_git(["rev-list", "--objects", "FETCH_HEAD"], dst, self.env)
        again = run_git(["fetch", "origin", "feature"], dst, self.env).stderr
        self.assertNotIn("Downloading them again", again)


class TheCleanupAfterAnUpgrade(UpgradeCase):
    def test_deletes_the_packs_whatever_stem_an_earlier_version_gave_them(self):
        stems = ("tail-0a1b2c3d-", "tail-", "repair-", "gc20260101-")
        for i, path in enumerate(sorted(p for p in self.files if p.startswith(f"{OLD}/objects/pack/pack-") and p.endswith(".pack"))):
            leaf = path.rsplit("/", 1)[1][len("pack-"):-len(".pack")]
            for suffix in (".pack", ".idx"):
                old = f"{OLD}/objects/pack/pack-{leaf}{suffix}"
                self.files[f"{OLD}/objects/pack/pack-{stems[i % len(stems)]}{leaf}{suffix}"] = self.files.pop(old)
        self.upgrade()
        retired = [n for x in self.head().state.retired for n in lists2.read_list(self.client, self.rid, OLD, x.name, x.sha256)]
        self.assertTrue([n for n in retired if "/pack-tail-" in n])
        report = gc2.gc(self.client, self.rid, OLD, now=time.time() + 40 * 86400)
        self.assertFalse(report.notes)
        self.assertEqual([p for p in self.files if p.startswith(f"{OLD}/objects/pack/pack-") and "da39a3ee" not in p], [])


class WhatServed(unittest.TestCase):
    def test_a_clone_that_is_shallow_on_purpose_is_asked_for_the_tips_alone(self):
        """Its history is never whole: asked for that, every fetch would download every pack again."""
        made = helper.RemoteHelper.__new__(helper.RemoteHelper)
        for present, shallow, whole, served in ((True, True, False, True), (True, False, False, False), (True, False, True, True), (False, True, True, False)):
            with patch.object(helper.RemoteHelper, "_objects_present", return_value=present), patch.object(helper, "objects_may_be_incomplete", return_value=shallow), \
                    patch.object(helper, "tips_lack_history", return_value=not whole):
                self.assertEqual(made._served(["a" * 40]), served, (present, shallow, whole))

    def test_a_walk_that_did_not_end_is_not_a_history_that_is_missing(self):
        """Every pack of a very large repository would be downloaded again."""
        with patch.object(git_util, "run_git", side_effect=git_util.GitError("timed out")):
            self.assertFalse(git_util.tips_lack_history(["a" * 40]))
        with patch.object(git_util, "run_git", return_value=(b"", b"fatal: bad object", 128)):
            self.assertTrue(git_util.tips_lack_history(["a" * 40]))


del PushCase, UpgradeCase

if __name__ == "__main__":
    unittest.main()
