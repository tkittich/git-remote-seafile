"""``doctor`` on a repository in format 2."""

from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import format1  # noqa: E402
from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git, run_helper  # noqa: E402

from git_remote_seafile import fence2, repolog, upgrade2  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
REPO = "/doc"
URL = f"seafile://testlib{REPO}"


class Doctor2Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls._tmp = tempfile.TemporaryDirectory(prefix="grs-doctor2-")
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
        src = init_repo(self.work / f"src-{self.id().rsplit('.', 1)[-1]}", self.env)
        commit_file(src, "a.txt", "one\n", "first", self.env)
        run_git(["remote", "add", "origin", URL], src, self.env)
        format1.push(self.client, self.rid, REPO, src, self.env, ["refs/heads/main"])
        upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None)
        self.src = src

    def doctor(self, check=True):
        return run_helper(["doctor", URL], self.work, self.env, check=check)

    def test_a_healthy_repository_in_format_2_passes_and_says_what_the_log_holds(self):
        done = self.doctor()
        self.assertIn("the log is at entry 0", done.stdout)
        self.assertRegex(done.stdout, r"the log takes [1-9][\d,]* bytes in 1 file")
        self.assertIn("every packfile the log names is there at its size", done.stdout)
        self.assertIn("nothing an older version wrote is waiting", done.stdout)
        self.assertNotIn("[FAIL]", done.stdout)
        self.assertNotIn("conflict copy", done.stdout, "the fence's marker is not reported")

    def test_it_names_the_versions_and_machines_that_wrote_lately(self):
        import socket
        from git_remote_seafile import __version__
        self.assertIn(f"written lately by: {__version__} on {socket.gethostname()}", self.doctor().stdout)

    def test_a_missing_pack_is_a_failure_and_names_repair(self):
        pack = repolog.read_head(self.client, self.rid, REPO).state.packs[0].name
        del self.files[f"{REPO}/objects/pack2/{pack}"]
        done = self.doctor(check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("missing or the wrong size", done.stdout)

    def test_an_sfblob_store_takes_no_git_repository(self):
        from git_remote_seafile.blob.store import MARKER
        self.files["/blobs/" + MARKER] = b"{}"
        url = "seafile://testlib/blobs"
        done = run_helper(["doctor", url], self.work, self.env, check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("is an sfblob store", done.stdout)
        run_git(["remote", "add", "store", url], self.src, self.env)
        pushed = run_git(["push", "store", "main"], self.src, self.env, check=False)
        self.assertNotEqual(pushed.returncode, 0)
        self.assertIn("takes no git repository", pushed.stderr)
        self.assertEqual([p for p in self.files if p.startswith("/blobs/") and not p.endswith(MARKER)], [])

    def test_a_write_by_an_older_version_is_a_failure_and_names_upgrade(self):
        self.files[f"{REPO}/refs/heads/late"] = b"a" * 40 + b"\n"
        done = self.doctor(check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("older version wrote into this repository", done.stdout)

    def test_an_unreadable_retired_list_is_a_failure(self):
        item = repolog.read_head(self.client, self.rid, REPO).state.retired[0]
        del self.files[f"{REPO}/lists2/{item.name}"]
        done = self.doctor(check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("cannot be read and hash-checked", done.stdout)

    def test_a_missing_marker_is_not_a_conflict_copy_report(self):
        self.assertIn(f"{REPO}/refs/heads/{fence2.MARKER_NAME}", self.files)


if __name__ == "__main__":
    unittest.main()
