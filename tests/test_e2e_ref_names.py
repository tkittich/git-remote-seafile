"""Branch names that end in, or hold, a space that is no ASCII space, and a push that git did not finish sending (release review 6: W693, W694)."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers import requires_non_ascii_names  # noqa: E402
from e2e_harness import SeafileStub, init_repo, make_helper_env, run_git  # noqa: E402

from git_remote_seafile import git_util  # noqa: E402

URL = "seafile://testlib/code/p"


class OddEndings(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.stub = SeafileStub().start()
        self.addCleanup(self.stub.stop)
        self.env = make_helper_env(self.root / "bin", self.stub.base_url, Path(__file__).resolve().parents[1])
        self.repo = init_repo(self.root / "r", self.env)
        self.commit("base")
        self.git("remote", "add", "origin", URL)

    def git(self, *args, check=True):
        return run_git(list(args), self.repo, self.env, check=check)

    def commit(self, name):
        (self.repo / name).write_text(name, encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", name)
        return self.git("rev-parse", "HEAD").stdout.strip()

    def remote(self):
        return {name: sha for sha, name in (line.split("\t") for line in git_util.lines(self.git("ls-remote", "origin").stdout))}

    @requires_non_ascii_names
    def test_a_branch_whose_name_ends_in_a_wide_space_is_not_the_one_without_it(self):
        self.git("checkout", "-qb", "foo")
        theirs = self.commit("theirs")
        self.git("push", "origin", "foo")
        for number, space in enumerate("\u3000\u00a0\u2003\u2028\u0085"):
            with self.subTest(space=ascii(space)):
                self.git("checkout", "-q", "--orphan", f"other{number}")
                self.commit(f"mine{number}")
                self.git("branch", "foo" + space)
                done = self.git("push", "--force", "origin", "foo" + space, check=False)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("a name with a space in it, of any kind: rename the branch", done.stderr)
                self.assertEqual(self.remote(), {"refs/heads/foo": theirs, "HEAD": theirs})

    def test_a_push_that_git_did_not_finish_sending_is_not_carried_out(self):
        self.git("branch", "feature")
        self.git("branch", "feature-old")
        self.git("push", "origin", "feature", "feature-old")
        before = self.remote()
        for sent in (b"push :refs/heads/feature", b"push :refs/heads/feature\n", b"push :refs/heads/feature-old\npush :refs/heads/feature"):
            with self.subTest(sent=sent):
                done = subprocess.run([sys.executable, str(self.root / "bin" / "_grs_launcher.py"), "origin", URL], cwd=self.repo,
                                      env={**self.env, "GIT_DIR": str(self.repo / ".git")}, input=b"list for-push\n" + sent, capture_output=True, check=False)
                self.assertNotEqual(done.returncode, 0)
                self.assertNotIn(b"ok refs/", done.stdout)
                self.assertIn(b"git stopped before it had sent the whole push: nothing was pushed", done.stderr)
                self.assertEqual(self.remote(), before)

    @requires_non_ascii_names
    def test_the_names_this_clone_tracks_are_whole(self):
        """``fetch --prune`` is judged by them."""
        sha = self.git("rev-parse", "HEAD").stdout.strip()
        names = {"foo\u3000", "a\u2028b"}
        for name in names:
            self.git("update-ref", f"refs/remotes/origin/{name}", sha)
        with unittest.mock.patch.dict(os.environ, {"GIT_DIR": str(self.repo / ".git")}):
            self.assertEqual(set(git_util.remote_tracking_refs("origin")), {f"refs/remotes/origin/{name}" for name in names})
            self.assertEqual(set(git_util.tracked_remote_names("origin")), {f"refs/heads/{name}" for name in names})


if __name__ == "__main__":
    unittest.main()
