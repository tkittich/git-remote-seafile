"""Git keeps refs as files, so ``a`` and ``a/b`` are never both there (the folder-of-branches loss of 0.10.9, in the log's form): a push is refused for it **within one push too**, and
no writer of the log can record it.  Found by the carry-over check of 2026-12-13.  Run with ``unittest``, not pytest."""

from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git  # noqa: E402

from git_remote_seafile import repolog, upgrade2  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[1]
REPO = "/nested"
URL = f"seafile://testlib{REPO}"


class NestedRefs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls._tmp = tempfile.TemporaryDirectory(prefix="grs-nested-")
        cls.work = pathlib.Path(cls._tmp.name)
        cls.env = make_helper_env(cls.work / "bin", cls.stub.base_url, ROOT)

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()
        cls._tmp.cleanup()

    def setUp(self):
        self.stub.reset()
        self.client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        self.rid = self.client.get_repo_id("testlib")
        self.src = init_repo(self.work / f"src-{self.id().rsplit('.', 1)[-1]}", self.env)
        commit_file(self.src, "a.txt", "1\n", "c1", self.env)
        run_git(["remote", "add", "origin", URL], self.src, self.env)
        run_git(["push", "origin", "main"], self.src, self.env)

    def refs(self) -> "list[str]":
        return sorted(repolog.read_head(self.client, self.rid, REPO).state.refs)

    def test_two_names_of_one_push_that_cannot_both_be_there(self):
        done = run_git(["push", "origin", "main:refs/heads/x", "main:refs/heads/x/y"], self.src, self.env, check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("cannot be inside another", done.stderr)
        self.assertEqual(self.refs(), ["refs/heads/main", "refs/heads/x"])

    def test_deleting_one_makes_room_for_the_other_in_the_same_push(self):
        run_git(["push", "origin", "main:refs/heads/f/login"], self.src, self.env)
        run_git(["push", "origin", ":refs/heads/f/login", "main:refs/heads/f"], self.src, self.env)
        self.assertEqual(self.refs(), ["refs/heads/f", "refs/heads/main"])

    def test_no_writer_can_record_it(self):
        from dataclasses import replace
        sha = repolog.read_head(self.client, self.rid, REPO).state.refs["refs/heads/main"]
        with self.assertRaises(repolog.LogError):
            repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, refs={**s.refs, "refs/heads/main/deeper": sha}), started_from=None)
        self.assertEqual(self.refs(), ["refs/heads/main"])

    def test_a_name_an_old_client_wrote_inside_a_ref_of_the_log_gets_a_name_beside_it(self):
        self.assertEqual(upgrade2._side_name("refs/heads/a/b", {"refs/heads/a"}), "refs/heads/a-b-from-old-client")
        self.assertEqual(upgrade2._side_name("refs/heads/a/b", {"refs/heads/a", "refs/heads/a-b-from-old-client"}), "refs/heads/a-b-from-old-client-2")
        self.assertEqual(upgrade2._side_name("refs/heads/a", {"refs/heads/a/b"}), "refs/heads/a-from-old-client")
        self.assertEqual(upgrade2._side_name("refs/foo/bar", {"refs/foo"}), "refs/foo-bar-from-old-client")          # two levels: looped for ever (round 6)
        self.assertEqual(upgrade2._side_name("refs/heads/a/b/c", {"refs/heads/a"}), "refs/heads/a-b-c-from-old-client")


if __name__ == "__main__":
    unittest.main()
