"""``repair`` on a repository in format 2: it adds from a clone, never deletes, and says what it cannot do."""

from __future__ import annotations

import pathlib
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import format1  # noqa: E402
from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git, run_helper  # noqa: E402

from git_remote_seafile import lists2, repolog, upgrade2  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
REPO = "/rep"
URL = f"seafile://testlib{REPO}"


class Repair2Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls._tmp = tempfile.TemporaryDirectory(prefix="grs-repair2-")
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
        self.files = self.stub.files.setdefault(self.rid, {})
        self.tag = self.id().rsplit(".", 1)[-1]
        self.src = init_repo(self.work / f"src-{self.tag}", self.env)
        commit_file(self.src, "a.txt", "one\n", "first", self.env)
        run_git(["remote", "add", "origin", URL], self.src, self.env)
        format1.push(self.client, self.rid, REPO, self.src, self.env, ["refs/heads/main"])
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        format1.push(self.client, self.rid, REPO, self.src, self.env, ["refs/heads/main"])
        upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None)

    def repair(self, *extra, cwd=None, check=True):
        return run_helper(["repair", URL, *extra], cwd or self.src, self.env, check=check)

    def head(self):
        found = repolog.read_head(self.client, self.rid, REPO)
        assert found is not None
        return found

    def lose_the_newest_pack(self) -> str:
        pack = self.head().state.packs[-1].name
        del self.files[f"{REPO}/objects/pack2/{pack}"]
        return pack

    def test_a_healthy_repository_has_nothing_to_repair_and_nothing_changes(self):
        before = dict(self.files)
        done = self.repair()
        self.assertIn("nothing to repair", done.stdout)
        self.assertEqual(self.files, before)

    def test_a_lost_pack_is_replaced_from_the_clone_and_the_old_name_is_kept_as_damaged(self):
        lost = self.lose_the_newest_pack()
        done = self.repair()
        self.assertIn("Repaired", done.stdout)
        state = self.head().state
        self.assertNotIn(lost, [p.name for p in state.packs])
        damaged = [r for r in state.retired if r.kind == "damaged"]
        self.assertEqual(len(damaged), 1)
        self.assertIn(f"objects/pack2/{lost}", lists2.read_list(self.client, self.rid, REPO, damaged[0].name, damaged[0].sha256))
        dst = self.work / f"clone-{self.tag}"
        run_git(["clone", URL, str(dst)], self.work, self.env)
        self.assertEqual(run_git(["rev-parse", "HEAD"], dst, self.env).stdout.strip(), run_git(["rev-parse", "main"], self.src, self.env).stdout.strip())
        run_git(["fsck", "--connectivity-only"], dst, self.env)

    def test_it_deletes_nothing(self):
        self.lose_the_newest_pack()
        before = set(self.files)
        self.repair()
        self.assertEqual(before - set(self.files), set(), "nothing was removed")

    def test_a_dry_run_changes_nothing_and_says_what_is_wrong(self):
        self.lose_the_newest_pack()
        before = dict(self.files)
        done = self.repair("--dry-run", check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("missing or damaged", done.stdout)
        self.assertEqual(self.files, before)

    def test_a_shallow_clone_is_refused_and_uploads_nothing(self):
        """fable-B1 / gemini-4-hydrogen-2-B2: from a depth-1 clone the pack held the tip without its parents, verified, and the run said
        "repaired" with the ref still broken."""
        self.lose_the_newest_pack()
        shallow = self.work / f"shallow-{self.tag}"
        subprocess.run(["git", "clone", "-q", "--depth", "1", self.src.as_uri(), str(shallow)], check=True, capture_output=True)
        run_git(["remote", "add", "seafile", URL], shallow, self.env)
        before = dict(self.files)
        done = self.repair(cwd=shallow, check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("shallow", done.stderr)
        self.assertEqual(self.files, before, "nothing was uploaded")

    def test_a_pack_with_other_bytes_of_the_right_length_is_damaged_too(self):
        pack = self.head().state.packs[-1].name
        path = f"{REPO}/objects/pack2/{pack}"
        self.files[path] = b"x" * len(self.files[path])
        self.repair()
        self.assertNotIn(pack, [p.name for p in self.head().state.packs])

    def test_a_clone_that_lacks_the_objects_says_which_refs_stay_broken(self):
        self.lose_the_newest_pack()
        other = init_repo(self.work / f"empty-{self.tag}", self.env)
        done = self.repair(cwd=other)
        self.assertIn("Not repaired", done.stdout)
        self.assertTrue(self.head().state.broken)

    def test_it_needs_a_repository_in_format_2(self):
        done = run_helper(["repair", "seafile://testlib/nothing-here"], self.src, self.env, check=False)
        self.assertNotEqual(done.returncode, 0)


if __name__ == "__main__":
    unittest.main()
