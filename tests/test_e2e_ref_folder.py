"""A push never replaces a folder of refs with a ref, nor makes a folder over a ref.

Found 2026-12-05 on v0.10.8 (CE and Pro 13.0.29): ``replace=1`` onto a folder replaces it with the
file (haiwen/seafile#3130), so pushing ``feature`` removed every ``feature/...`` branch and said
``[new branch]``; and pushing ``solo/child`` over a branch ``solo`` left an empty folder
``solo (1)`` that stopped every later listing.
"""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import REPO_ID, commit_file, init_repo, run_git, run_helper  # noqa: E402
from test_e2e import E2ETestCase  # noqa: E402


class TestAPushNeverReplacesAFolderOfRefs(E2ETestCase):
    def _repo(self, name: str, *branches: str) -> pathlib.Path:
        src = init_repo(self.work / f"src-{name}", self.env)
        commit_file(src, "a.txt", "one\n", "c1", self.env)
        run_git(["remote", "add", "origin", self.url(name)], src, self.env)
        run_git(["push", "origin", "main"], src, self.env)
        for branch in branches:
            run_git(["push", "origin", f"main:refs/heads/{branch}"], src, self.env)
        return src

    def _refs(self, name: str) -> list[str]:
        out = run_git(["ls-remote", self.url(name)], self.work, self.env).stdout
        return sorted(line.split("\t")[1] for line in out.splitlines() if "refs/" in line)

    def _push(self, src: pathlib.Path, spec: str, *options: str):
        return run_git(["push", *options, "origin", spec], src, self.env, check=False)

    def test_a_branch_named_like_a_folder_is_refused(self):
        src = self._repo("over", "feature/login", "feature/search")
        before = self._refs("over")
        for options in ((), ("--force",)):
            proc = self._push(src, "main:refs/heads/feature", *options)
            self.assertNotEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("folder", proc.stderr)
            self.assertEqual(self._refs("over"), before)

    def test_a_tag_named_like_a_folder_is_refused(self):
        src = self._repo("tags")
        self.assertEqual(self._push(src, "main:refs/tags/rel/1").returncode, 0)
        self.assertNotEqual(self._push(src, "main:refs/tags/rel").returncode, 0)
        self.assertIn("refs/tags/rel/1", self._refs("tags"))

    def test_a_branch_below_a_branch_is_refused_and_the_remote_stays_readable(self):
        src = self._repo("below", "solo")
        proc = self._push(src, "main:refs/heads/solo/child")
        self.assertNotEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("may or may not have been written", proc.stderr)
        self.assertEqual(self._refs("below"), ["refs/heads/main", "refs/heads/solo"])
        self.assertEqual([d for d in self.stub.dirs.get(REPO_ID, ()) if "(1)" in d], [])

    def test_the_empty_folder_an_older_client_left_does_not_stop_the_listing(self):
        src = self._repo("left", "solo")
        self.stub.dirs.setdefault(REPO_ID, set()).add("/left/refs/heads/solo (1)")
        self.assertEqual(self._refs("left"), ["refs/heads/main", "refs/heads/solo"])
        self.assertEqual(self._push(src, "main:refs/heads/other").returncode, 0)

    def test_a_numbered_copy_of_a_ref_does_not_stop_gc_or_the_listing(self):
        src = self._repo("copy", "v1.0")
        files = self.stub.files[REPO_ID]
        files["/copy/refs/heads/main (1)"] = files["/copy/refs/heads/main"]
        files["/copy/refs/heads/v1 (1).0"] = files["/copy/refs/heads/main"]
        self.assertEqual(self._refs("copy"), ["refs/heads/main", "refs/heads/v1.0"])
        commit_file(src, "b.txt", "two\n", "c2", self.env)
        run_git(["push", "origin", "main"], src, self.env)          # a second pack, so gc has work to do
        proc = run_helper(["gc", self.url("copy"), "--min-packs", "2"], src, self.env, check=False)
        said = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, said)
        self.assertNotIn("Refusing", said)
        self.assertEqual(len([p for p in self.stub.packs("/copy") if p.endswith(".pack")]), 1, said)

    def test_a_folder_that_appears_after_the_check_is_not_replaced_by_a_new_branch(self):
        src = self._repo("late")

        def another_push_makes_the_folder():
            self.stub.files[REPO_ID]["/late/refs/heads/topic/one"] = self.stub.files[REPO_ID]["/late/refs/heads/main"]

        # between the folder check and the write: the upload link is asked for in that gap
        self.stub.get_hooks.append((lambda path: "upload-link" in path and "refs/heads" in path.replace("%2F", "/"),
                                    another_push_makes_the_folder))
        proc = self._push(src, "main:refs/heads/topic")
        self.stub.get_hooks.clear()
        self.assertNotEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("/late/refs/heads/topic/one", self.stub.files[REPO_ID])


if __name__ == "__main__":
    unittest.main()
