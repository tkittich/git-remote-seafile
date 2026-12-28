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
        borrowed = self.work / f"other-{self.tag}"
        run_git(["init", str(borrowed)], self.work, self.env)
        clones = []
        # a shallow one, and one made with --filter, are whole all the same: the helper downloads every object; one that borrows has the rest in the other store (W598)
        for i, flags in enumerate(((), ("--filter=blob:none",), ("--reference", str(borrowed)), ("--depth", "1"))):
            clones.append(self.work / f"sb-{self.tag}-{i}")
            run_git(["clone", "--single-branch", "--branch", "main", *flags, f"seafile://testlib{REPO}", str(clones[-1])], self.work, self.env)
            run_git(["gc", "--prune=now"], clones[-1], self.env)
        commit_file(self.src, "f2", "f2\n", "f2", self.env)
        self.push("origin", "feature")
        for dst in clones:
            with self.subTest(dst.name):
                said = run_git(["fetch", "origin", "feature"], dst, self.env).stderr
                self.assertIn("Downloading them again", said)
                run_git(["rev-list", "--objects", "FETCH_HEAD"], dst, self.env)
                again = run_git(["fetch", "origin", "feature"], dst, self.env).stderr
                self.assertNotIn("Downloading them again", again)

    def test_heals_a_partial_clone_of_another_server_and_does_not_download_it_each_time(self):
        """W598: only the newest commit was asked for, so after a prune the fetch failed for good."""
        for text in ("old\n", "new\n"):          # the old one is in no checkout, so the clone never gets it
            commit_file(self.src, "changed", text, text, self.env)
        self.push("origin", "main")
        other = self.work / f"other-{self.tag}.git"
        run_git(["clone", "--bare", str(self.src), str(other)], self.work, self.env)
        for name in ("allowFilter", "allowAnySHA1InWant"):
            run_git(["config", f"uploadpack.{name}", "true"], other, self.env)
        run_git(["checkout", "-b", "feature"], self.src, self.env)
        commit_file(self.src, "f1", "f1\n", "f1", self.env)
        self.push("origin", "feature")
        dst, ours = self.work / f"partial-{self.tag}", f"seafile://testlib{REPO}"
        run_git(["clone", "--filter=blob:none", other.resolve().as_uri(), str(dst)], self.work, self.env)
        self.assertNotIn("Downloading them again", run_git(["fetch", ours, "feature"], dst, self.env).stderr)
        self.assertNotIn("Downloading them again", run_git(["fetch", ours, "feature"], dst, self.env).stderr)
        run_git(["reflog", "expire", "--expire=now", "--all"], dst, self.env)
        (dst / ".git/FETCH_HEAD").unlink()
        run_git(["gc", "--prune=now"], dst, self.env)
        commit_file(self.src, "f2", "f2\n", "f2", self.env)
        self.push("origin", "feature")
        self.assertIn("Downloading them again", run_git(["fetch", ours, "feature"], dst, self.env).stderr)
        self.assertNotIn("Downloading them again", run_git(["fetch", ours, "feature"], dst, self.env).stderr)
        run_git(["checkout", "--detach", "FETCH_HEAD"], dst, self.env)
        run_git(["gc", "--prune=now"], dst, self.env)          # drops what the other server promised, and only that
        commit_file(self.src, "f3", "f3\n", "f3", self.env)
        self.push("origin", "feature")
        self.assertNotIn("Downloading them again", run_git(["fetch", ours, "feature"], dst, self.env).stderr)

    def test_heals_a_partial_clone_that_was_pointed_at_seafile(self):
        """The server that promised the rest is not asked any more, so nothing is left out on purpose."""
        for text in ("old\n", "new\n"):
            commit_file(self.src, "changed", text, text, self.env)
        self.push("origin", "main")
        other, dst = self.work / f"o-{self.tag}.git", self.work / f"pointed-{self.tag}"
        run_git(["clone", "--bare", str(self.src), str(other)], self.work, self.env)
        for name in ("allowFilter", "allowAnySHA1InWant"):
            run_git(["config", f"uploadpack.{name}", "true"], other, self.env)
        run_git(["clone", "--filter=blob:none", other.resolve().as_uri(), str(dst)], self.work, self.env)
        run_git(["remote", "set-url", "origin", f"seafile://testlib{REPO}"], dst, self.env)
        for name in ("one", "two"):
            commit_file(self.src, name, name, name, self.env)
            self.push("origin", "main")
            run_git(["fetch", "origin"], dst, self.env)
            missing = run_git(["rev-list", "--objects", "--missing=print", "--quiet", "origin/main"], dst, {**self.env, "GIT_NO_LAZY_FETCH": "1"}).stdout
            self.assertNotIn("?", missing)
            run_git(["gc", "--prune=now"], dst, self.env)

    def test_heals_a_clone_that_is_shallow_from_another_server_and_does_not_download_it_each_time(self):
        self.push("origin", "main")
        commit_file(self.src, "m2", "2\n", "m2", self.env)
        run_git(["checkout", "-b", "feature"], self.src, self.env)
        commit_file(self.src, "f1", "f1\n", "f1", self.env)
        run_git(["checkout", "main"], self.src, self.env)
        dst = self.work / f"shallow-{self.tag}"
        run_git(["clone", "--single-branch", "--branch", "main", "--depth", "1", self.src.resolve().as_uri(), str(dst)], self.work, self.env)
        run_git(["remote", "set-url", "origin", f"seafile://testlib{REPO}"], dst, self.env)
        self.push("origin", "main", "feature")
        run_git(["fetch", "origin", "feature"], dst, self.env)
        self.assertTrue((dst / ".git/shallow").exists(), "setup")
        (dst / ".git/FETCH_HEAD").unlink()
        run_git(["gc", "--prune=now"], dst, self.env)
        run_git(["checkout", "feature"], self.src, self.env)
        commit_file(self.src, "f2", "f2\n", "f2", self.env)
        self.push("origin", "feature")
        self.assertIn("Downloading them again", run_git(["fetch", "origin", "feature"], dst, self.env).stderr)
        self.assertNotIn("Downloading them again", run_git(["fetch", "origin", "feature"], dst, self.env).stderr)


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
    def test_a_partial_clone_of_another_server_may_lack_what_that_server_promised(self):
        """Its history is never whole here: asked for that, every fetch would download every pack again."""
        made = helper.RemoteHelper.__new__(helper.RemoteHelper)
        for present, partial, whole, served in ((True, True, True, True), (True, True, False, False), (True, False, False, False), (True, False, True, True), (False, True, True, False)):
            with patch.object(helper.RemoteHelper, "_objects_present", return_value=present), patch.object(helper, "lacks_objects_on_purpose", return_value=partial), \
                    patch.object(helper, "tips_lack_history", return_value=not whole) as asked:
                self.assertEqual(made._served(["a" * 40]), served, (present, partial, whole))
                self.assertEqual([c.kwargs["promised"] for c in asked.call_args_list], [partial] if present else [])

    def test_only_a_partial_clone_of_another_server_lacks_objects_on_purpose(self):
        urls = {"ours": b"seafile://lib/x\n", "a.b": b"https://example.com/x.git\n"}
        for remotes, answer in (([], False), (["ours"], False), (["a.b"], True), (["ours", "a.b"], True)):
            def git(*args, remotes=remotes):
                if "--get-regexp" in args:
                    return "".join(f"remote.{r}.promisor true\n" for r in remotes).encode(), b"", 0 if remotes else 1
                return urls[args[-1][len("remote."):-len(".url")]], b"", 0
            with patch.object(git_util, "_repo_git", git):
                self.assertEqual(git_util.lacks_objects_on_purpose(), answer, remotes)
        with patch.object(git_util, "_repo_git", side_effect=git_util.GitError("no git")):
            self.assertTrue(git_util.lacks_objects_on_purpose(), "cannot tell: no walk that could never end well")

    def test_a_walk_that_did_not_end_is_not_a_history_that_is_missing(self):
        """Every pack of a very large repository would be downloaded again."""
        with patch.object(git_util, "run_git", side_effect=git_util.GitError("timed out")):
            self.assertFalse(git_util.tips_lack_history(["a" * 40]))
        with patch.object(git_util, "run_git", return_value=(b"", b"fatal: bad object", 128)):
            self.assertTrue(git_util.tips_lack_history(["a" * 40]))


del PushCase, UpgradeCase

if __name__ == "__main__":
    unittest.main()
