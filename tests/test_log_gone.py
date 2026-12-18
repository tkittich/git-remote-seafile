"""The whole ``log/`` folder of a repository that was upgraded is gone (round 12, P1-3; class D).

A machine that never saw the log read "no log" as "a new repository" and a push started a log 0 over the old one."""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import format1  # noqa: E402
from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git  # noqa: E402

from git_remote_seafile import repolog, upgrade2  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
REPO = "/gone"
URL = f"seafile://testlib{REPO}"


class TheLogFolderIsGone(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import tempfile
        cls.stub = SeafileStub().start()
        cls._tmp = tempfile.TemporaryDirectory(prefix="grs-gone-")
        cls.work = pathlib.Path(cls._tmp.name)
        cls.env = make_helper_env(cls.work / "bin", cls.stub.base_url, REPO_ROOT)

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()
        cls._tmp.cleanup()

    def test_an_upgraded_repository_without_its_log_is_not_a_new_one(self):
        self.stub.reset()
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        rid = client.get_repo_id("testlib")
        files = self.stub.files.setdefault(rid, {})
        src = init_repo(self.work / "src", self.env)
        commit_file(src, "a.txt", "one\n", "first", self.env)
        run_git(["remote", "add", "origin", URL], src, self.env)
        format1.push(client, rid, REPO, src, self.env, ["refs/heads/main"])
        upgrade2.upgrade(client, rid, REPO, say=lambda t: None, no_backup=True)
        for key in [k for k in files if k.startswith(f"{REPO}/log/")]:
            del files[key]
        other = init_repo(self.work / "other", self.env)
        commit_file(other, "o.txt", "other\n", "a machine that never saw the log", self.env)
        run_git(["remote", "add", "origin", URL], other, self.env)
        done = run_git(["push", "origin", "main:fresh"], other, self.env, check=False)
        self.assertNotEqual(done.returncode, 0)
        said = done.stdout + done.stderr          # round 12, P5-3: a stopped upgrade looks the same, so both readings are said
        self.assertIn("started and did not finish, or its log/ folder was deleted", said)
        self.assertIn("Run 'git-remote-seafile upgrade", said)
        self.assertFalse([k for k in files if k.startswith(f"{REPO}/log/")], "no log 0 was written over the old repository")
        listed = run_git(["ls-remote", URL], other, self.env, check=False)
        self.assertNotEqual(listed.returncode, 0)

    def test_every_command_gives_the_same_answer_for_an_upgraded_repository_that_has_pushes_since(self):
        """Round 12, P5-1: ``upgrade``, ``describe`` (gc, repair, set-head, ``upgrade --all``) and ``doctor`` judged "no log" on their own, and ``upgrade`` wrote a new entry 0 from the 0.10 refs,
        dropping every branch pushed since."""
        from git_remote_seafile import doctor2
        self.stub.reset()
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        rid = client.get_repo_id("testlib")
        files = self.stub.files.setdefault(rid, {})
        src = init_repo(self.work / "since", self.env)
        commit_file(src, "a.txt", "one\n", "first", self.env)
        run_git(["remote", "add", "origin", URL], src, self.env)
        format1.push(client, rid, REPO, src, self.env, ["refs/heads/main"])
        upgrade2.upgrade(client, rid, REPO, say=lambda t: None, no_backup=True)
        commit_file(src, "b.txt", "two\n", "after the upgrade", self.env)
        run_git(["push", "origin", "main:after-upgrade"], src, self.env)
        for key in [k for k in files if k.startswith(f"{REPO}/log/")]:
            del files[key]
        before = dict(files)
        with self.assertRaises(upgrade2.UpgradeError) as caught:
            upgrade2.describe(client, rid, REPO)
        self.assertIn("a log was here and is gone", str(caught.exception))
        with self.assertRaises(upgrade2.UpgradeError):
            upgrade2.upgrade(client, rid, REPO, say=lambda t: None, no_backup=True)
        self.assertEqual(files, before, "nothing was written")
        found = doctor2.check(client, rid, REPO)
        self.assertTrue(found and found[0][0] == "FAIL" and "a log was here" in found[0][1], found)

    def test_a_repository_made_in_format_2_without_its_log_is_not_a_new_one(self):
        """No marker and no set-aside folder: the packs a later push uploaded carry a start number above 0, which only a writer that saw entry 0 can have."""
        self.stub.reset()
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        rid = client.get_repo_id("testlib")
        files = self.stub.files.setdefault(rid, {})
        src = init_repo(self.work / "native", self.env)
        run_git(["remote", "add", "origin", URL], src, self.env)
        for i in range(3):
            commit_file(src, f"f{i}.txt", f"{i}\n", f"c{i}", self.env)
            run_git(["push", "origin", "main"], src, self.env)
        for key in [k for k in files if k.startswith(f"{REPO}/log/")]:
            del files[key]
        other = init_repo(self.work / "other2", self.env)
        commit_file(other, "o.txt", "other\n", "never saw the log", self.env)
        run_git(["remote", "add", "origin", URL], other, self.env)
        done = run_git(["push", "origin", "main:fresh"], other, self.env, check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("a log was here and is gone", done.stdout + done.stderr)

    def test_the_retry_of_a_first_push_that_stopped_goes_on(self):
        """A first push leaves its packs (start 0), list files and the marker before entry 0: none of that is proof of a log."""
        self.stub.reset()
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        rid = client.get_repo_id("testlib")
        files = self.stub.files.setdefault(rid, {})
        src = init_repo(self.work / "first", self.env)
        commit_file(src, "a.txt", "one\n", "first", self.env)
        run_git(["remote", "add", "origin", URL], src, self.env)
        run_git(["push", "origin", "main"], src, self.env)
        for key in [k for k in files if k.startswith(f"{REPO}/log/")]:
            del files[key]          # as if the push had stopped before entry 0
        retry = init_repo(self.work / "retry", self.env)          # a machine that never saw entry 0, as the retry of a push that did not get that far would be
        commit_file(retry, "a.txt", "one\n", "first again", self.env)
        run_git(["remote", "add", "origin", URL], retry, self.env)
        done = run_git(["push", "origin", "main"], retry, self.env, check=False)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_a_repository_that_never_had_a_log_is_still_new(self):
        self.stub.reset()
        other = init_repo(self.work / "fresh", self.env)
        commit_file(other, "o.txt", "other\n", "first", self.env)
        run_git(["remote", "add", "origin", URL], other, self.env)
        run_git(["push", "origin", "main"], other, self.env)
        self.assertIsNotNone(repolog.read_head(SeafileClient(server_url=self.stub.base_url, token="e2e-token"), SeafileClient(server_url=self.stub.base_url, token="e2e-token").get_repo_id("testlib"), REPO))


if __name__ == "__main__":
    unittest.main()
