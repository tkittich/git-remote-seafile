"""A full ``gc`` that reads an old ref value deletes nothing it cannot give back (review r42: it deleted the pack of the newest commit)."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_harness import REPO_ID, SeafileStub, commit_file, init_repo, make_helper_env, run_git  # noqa: E402

from git_remote_seafile import gc  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


class AnOldRefAnswer(unittest.TestCase):
    def test_the_newest_commit_survives_a_gc_that_saw_the_ref_before_it(self):
        stub = SeafileStub().start()
        self.addCleanup(stub.stop)
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        work = Path(scratch.name)
        env = make_helper_env(work / "bin", stub.base_url, ROOT)
        src = init_repo(work / "src", env)
        run_git(["remote", "add", "origin", "seafile://testlib/gcrepo"], src, env)
        ref = "/gcrepo/refs/heads/main"
        values = []
        for name in ("a", "b"):
            commit_file(src, f"{name}.txt", f"{name}\n", f"commit {name}", env)
            run_git(["push", "-q", "origin", "main"], src, env)
            values.append(stub.files[REPO_ID][ref])
        stub.files[REPO_ID][ref] = values[0]          # what gc is told: the value before the second push
        result = gc.compact_repository(SeafileClient(server_url=stub.base_url, token="e2e-token"), REPO_ID, "/gcrepo", verbose=False, allow_low_disk=True)
        self.assertEqual(result["status"], "ok", result)
        made = [p.rsplit("/", 1)[-1] for p in stub.packs("/gcrepo") if p.endswith(".pack")]
        self.assertRegex(" ".join(made), r"^pack-gc[0-9a-f]{8}-[0-9a-f]{40}\.pack$", "a name of this run, never one an earlier run could have deleted (r44)")
        stub.files[REPO_ID][ref] = values[1]
        clone = run_git(["clone", "-q", "seafile://testlib/gcrepo", str(work / "clone")], work, env, check=False)
        self.assertEqual(clone.returncode, 0, clone.stderr)


if __name__ == "__main__":
    unittest.main()
