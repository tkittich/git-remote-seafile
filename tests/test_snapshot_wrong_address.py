"""``restore``, ``drill`` and the payload tools pointed at the wrong place: the code repository, or an address with nothing at it."""

from __future__ import annotations

import pathlib
import subprocess
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_snapshot_payload import _git  # noqa: E402
from test_snapshot_tool import _SnapshotFixture  # noqa: E402


class ARepositoryThatIsNoVault(_SnapshotFixture):
    """The remote is a code repository: ``main``, and no snapshot was ever pushed to it."""

    def setUp(self):
        super().setUp()
        self.push_code()

    def push_code(self, *branches: str) -> None:
        for branch in branches:
            _git(self.code, "branch", branch)
        subprocess.run(["git", "push", "-q", str(self.remote), "--all"], cwd=self.code, check=True, capture_output=True)

    def refused(self, *command: object) -> str:
        rc, out, err = self.run_tool(*command, "--remote", self.remote)
        self.assertEqual(rc, 1, out + err)
        self.assertIn("is not a snapshot vault", err)
        self.assertNotIn("byte-exact", out)
        return err

    def test_a_drill_does_not_pass_on_it(self):
        self.assertIn("(branches: main)", self.refused("drill"))

    def test_a_restore_refuses_it_and_the_ref_it_names_restores_the_branch(self):
        err = self.refused("restore", "--into", self.tmp / "refused")
        self.assertIn("name it with --ref main", err)
        rc, out, err = self.restore_to(self.restored, "--ref", "main")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((self.restored / "README.md").read_bytes(), b"hello\n")

    def test_several_branches_are_not_offered_as_snapshots(self):
        self.push_code("dev")
        self.assertIn("(branches: dev, main)", self.refused("drill"))

    def test_an_explicit_ref_may_name_any_branch_and_a_commit_before_it(self):
        (self.code / "README.md").write_bytes(b"second\n")
        _git(self.code, "commit", "-qam", "second")
        self.push_code("dev")
        for ref, content in (("dev", b"second\n"), ("dev~1", b"hello\n")):
            with self.subTest(ref=ref):
                into = self.tmp / ref
                rc, out, err = self.restore_to(into, "--ref", ref)
                self.assertEqual(rc, 0, out + err)
                self.assertEqual((into / "README.md").read_bytes(), content)

    def test_an_explicit_branch_restores_too(self):
        rc, out, err = self.run_tool("drill", "--remote", self.remote, "--branch", "main")
        self.assertEqual(rc, 0, out + err)


class AVaultWhoseBranchHasAnotherName(_SnapshotFixture):
    def test_its_only_branch_is_still_found(self):
        self.assertEqual(self.snapshot("--remote", self.remote, "--branch", "nightly", "--message", "before the holidays")[0], 0)
        rc, out, err = self.run_tool("drill", "--remote", self.remote)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("restoring its only branch 'nightly'", out)

    def test_a_snapshot_from_before_the_version_trailer_counts(self):
        _git(self.code, "checkout", "-q", "-b", "nightly")
        _git(self.code, "commit", "-q", "--allow-empty", "-m", "snapshot 2026-09-01T02:30:00+07:00 on laptop")
        subprocess.run(["git", "push", "-q", str(self.remote), "nightly"], cwd=self.code, check=True, capture_output=True)
        rc, out, err = self.run_tool("drill", "--remote", self.remote)
        self.assertEqual(rc, 0, out + err)


if __name__ == "__main__":
    unittest.main()
