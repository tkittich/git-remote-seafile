"""``doctor`` on a repository that is still in the old format says ``upgrade`` (round 11, Opus O3).

"No log" was read as "a new repository", so a 0.10 user's first command after installing 0.12 advised ``git push -u origin``: a push that
is refused.  The advice here is run, as AGENTS.md asks of every advice.
"""

from __future__ import annotations

import pathlib
import sys

import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import format1
from _helpers import remove_tree
from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git, run_helper
from git_remote_seafile.client import SeafileClient

ROOT = pathlib.Path(__file__).resolve().parent.parent


class DoctorOnAnOldRepository(unittest.TestCase):
    def setUp(self) -> None:
        self.stub = SeafileStub().start()
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="grs-docold-"))
        self.env = make_helper_env(self.tmp / "bin", self.stub.base_url, ROOT)
        self.client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        self.rid = self.client.get_repo_id("testlib")
        self.src = init_repo(self.tmp / "src", self.env)
        commit_file(self.src, "a.txt", "one\n", "first", self.env)
        self.addCleanup(lambda: (self.stub.stop(), remove_tree(self.tmp)))

    def _doctor(self, name: str):
        url = f"seafile://testlib/{name}"
        return url, run_helper(["doctor", url], self.src, self.env, check=False)

    def test_an_old_repository_is_told_to_upgrade_and_the_advice_works(self):
        format1.push(self.client, self.rid, "/old", self.src, self.env, ["refs/heads/main"])
        url, done = self._doctor("old")
        text = done.stdout + done.stderr
        self.assertEqual(done.returncode, 0, text)
        self.assertIn("old format", text)
        self.assertIn(f"Next: update every machine that uses it, then: git-remote-seafile upgrade {url}", text)
        self.assertNotIn("git push -u", text)
        advised = run_helper(["upgrade", url, "--dry-run"], self.src, self.env, check=False)          # the advised command, in this state
        self.assertEqual(advised.returncode, 0, advised.stdout + advised.stderr)

    def test_a_new_repository_is_still_told_to_push(self):
        self.stub.explicit_dirs = True          # as a real server: a folder is there once made, and stays when its last file goes
        url, done = self._doctor("fresh")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn(f"Next: git remote add origin {url}   and then: git push -u origin <branch>", done.stdout)
        self.assertNotIn("old format", done.stdout + done.stderr)
        self.assertIn("Note: there is no folder '/fresh' in library 'testlib'", done.stdout)
        self.assertIn("or the address is mistyped", done.stdout)
        self.assertNotIn("can read: 0 branch(es)", done.stdout)
        self.assertIn("restore it from the library's trash before anyone pushes here", done.stdout)
        self.assertIn("can write and delete in / (/fresh is not there; the first push makes it)", done.stdout)
        _url, again = self._doctor("fresh")
        self.assertIn("there is no folder '/fresh'", again.stdout, "a check that makes the folder hides a deleted one from the library's trash")
        self.assertEqual(again.returncode, 0)

    def test_a_repository_in_format_2_is_told_to_clone(self):
        run_git(["remote", "add", "origin", "seafile://testlib/new"], self.src, self.env)
        run_git(["push", "-q", "origin", "main"], self.src, self.env)
        url, done = self._doctor("new")
        self.assertIn(f"Next: git clone {url}", done.stdout)
        self.assertNotIn("mistyped", done.stdout + done.stderr)
        self.assertNotIn("old format", done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main()
