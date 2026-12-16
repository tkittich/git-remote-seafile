"""test_standing_jobs.py - a command a scheduler repeats on a store or repository that did not change must not become a failed job (round 8; the snapshot tool's own matrix is
test_snapshot_tool.AStandingJobIsQuietTheSecondTime).  Each runs twice: the second run exits 0 and says no ``Warning:``.  The first may warn, once."""
from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import run_helper  # noqa: E402
from test_overlay_cli import ADDRESS, _Cli  # noqa: E402
from test_upgrade2 import URL, UpgradeCase  # noqa: E402


class TheFileStore(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        self.write("d/a.txt", b"a")
        self.write("d/b.log", b"b")
        self.write("d/node_modules/x.js", b"x")

    def test_the_second_run_exits_0_and_warns_of_nothing(self) -> None:
        jobs = (("put", "d"), ("put", "d", "--exclude", "*.log"), ("put", "d", "--exclude", "never-exists-anywhere"), ("free",), ("status",), ("status", "--verify"), ("ls",))
        for job in jobs:
            with self.subTest(job=job):
                self.sf(*job)
                code, out, err = self.sf(*job)
                self.assertEqual(code, 0, out + err)
                self.assertNotIn("Warning:", out + err)


class Gc(UpgradeCase):
    def test_the_second_run_exits_0_and_warns_of_nothing(self) -> None:
        # A library that keeps its full history is warned about on every run, on purpose: gc frees no disk space there until the setting is changed.
        self.stub.faults["keep_days"] = 30
        self.upgrade()
        for options in ((), ("--full",)):
            with self.subTest(options=options):
                run_helper(["gc", URL, *options], self.src, self.env, check=False)
                done = run_helper(["gc", URL, *options], self.src, self.env, check=False)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertNotIn("Warning:", done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main()
