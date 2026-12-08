"""A branch written by someone else while a push is on its way is not overwritten.

The push lock cannot promise that: a machine that sleeps in the middle of a push wakes after its
lease was taken over, and its write is still to be sent (reproduced on Seafile Pro 13.0.29, where
the other push had reported success and was gone).  The ref update is therefore conditional on the
server (``update-api?head=``), which does not depend on the lock.
"""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import REPO_ID, commit_file, init_repo, run_git  # noqa: E402
from test_e2e import E2ETestCase  # noqa: E402


class TestAWriteMadeAfterTheCheckWins(E2ETestCase):
    def _repo(self, name: str) -> pathlib.Path:
        src = init_repo(self.work / f"src-{name}", self.env)
        commit_file(src, "a.txt", "one\n", "c1", self.env)
        run_git(["remote", "add", "origin", self.url(name)], src, self.env)
        run_git(["push", "origin", "main"], src, self.env)
        commit_file(src, "b.txt", "two\n", "c2", self.env)
        return src

    def _rival_writes_before_ours(self, name: str, value: bytes) -> str:
        """Between the push's last look at the ref and its write, *value* lands."""
        ref = f"/{name}/refs/heads/main"
        self.stub.get_hooks.append((lambda path: "/update-link/" in path,
                                    lambda: self.stub.files[REPO_ID].__setitem__(ref, value)))
        return ref

    def test_the_other_value_stays_and_the_push_is_rejected(self):
        for name, options in (("lost", ()), ("forced", ("--force",))):
            src = self._repo(name)
            rival = b"1" * 40 + b"\n"
            ref = self._rival_writes_before_ours(name, rival)
            proc = run_git(["push", *options, "origin", "main"], src, self.env, check=False)
            self.stub.get_hooks.clear()
            self.assertNotEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("fetch first", proc.stderr)
            self.assertIn("SFConflict", proc.stderr)
            self.assertEqual(self.stub.files[REPO_ID][ref], rival, proc.stderr)

    def test_an_ordinary_update_leaves_no_copy(self):
        src = self._repo("plain")
        run_git(["push", "origin", "main"], src, self.env)
        head = run_git(["rev-parse", "HEAD"], src, self.env).stdout.strip()
        files = self.stub.files[REPO_ID]
        self.assertEqual(files["/plain/refs/heads/main"].decode().strip(), head)
        self.assertEqual([f for f in files if "SFConflict" in f], [])


if __name__ == "__main__":
    unittest.main()
