"""A branch must point at a commit (round 12, P1-1; class J: what git sends was assumed).

A plain git remote refuses a tree, a blob or a tag object for ``refs/heads/``; the helper accepted them, and then every ``git clone --mirror`` of the repository failed while ``doctor`` stayed green."""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_e2e import E2ETestCase  # noqa: E402
from e2e_harness import commit_file, init_repo, run_git  # noqa: E402


class BranchesArePointedAtCommits(E2ETestCase):
    def setUp(self):
        super().setUp()
        self.src = init_repo(self.work / f"src-{self.id().rsplit('.', 1)[-1]}", self.env)
        commit_file(self.src, "a.txt", "one\n", "first", self.env)
        run_git(["remote", "add", "origin", self.url("kinds")], self.src, self.env)
        run_git(["push", "origin", "main"], self.src, self.env)

    def test_a_tree_a_blob_and_a_tag_object_are_refused_as_branches_and_a_mirror_clone_still_works(self):
        tree = run_git(["rev-parse", "HEAD^{tree}"], self.src, self.env).stdout.strip()
        blob = run_git(["rev-parse", "HEAD:a.txt"], self.src, self.env).stdout.strip()
        run_git(["-c", "user.email=a@b", "-c", "user.name=A", "tag", "-a", "-m", "t", "v9"], self.src, self.env)
        for what, name in ((tree, "fromtree"), (blob, "fromblob"), ("v9", "fromtag")):
            done = run_git(["push", "origin", f"{what}:refs/heads/{name}"], self.src, self.env, check=False)
            self.assertNotEqual(done.returncode, 0, name)
            self.assertIn("must point at a commit", done.stdout + done.stderr, name)
        into = self.work / f"mirror-{self.id().rsplit('.', 1)[-1]}"
        run_git(["clone", "--mirror", self.url("kinds"), str(into)], self.work, self.env)

    def test_a_tag_may_still_name_a_tree_or_an_annotated_tag(self):
        run_git(["-c", "user.email=a@b", "-c", "user.name=A", "tag", "-a", "-m", "t", "v8"], self.src, self.env)
        done = run_git(["push", "origin", "v8:refs/tags/v8"], self.src, self.env, check=False)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_an_atomic_push_with_one_name_the_helper_refuses_writes_no_ref(self):
        """Round 12, P1-4: the rule "one refused, none written" was kept where the log refuses, and not where the name filter does."""
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        before = run_git(["ls-remote", "origin"], self.src, self.env).stdout
        done = run_git(["push", "--atomic", "origin", "main", "main:refs/notes/x"], self.src, self.env, check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertRegex(done.stderr, r"main -> main \(atomic push failed: another ref of this push was refused; no ref was updated\)")
        self.assertEqual(run_git(["ls-remote", "origin"], self.src, self.env).stdout, before, "no ref moved")


if __name__ == "__main__":
    unittest.main()
