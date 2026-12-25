"""``restore``, ``drill``, ``payload verify`` and ``payload gc`` without ``--remote``: the vault remembers it, as it does for a snapshot run."""

from __future__ import annotations

import os
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_snapshot_payload import _git, _PayloadFixture, snap  # noqa: E402


class WithoutARemote(_PayloadFixture):
    def setUp(self):
        super().setUp()
        self.vault = self.case / "src-vault"          # where a run without --vault puts it
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.src)

    def commands(self) -> "list[tuple[object, ...]]":
        self.count = getattr(self, "count", 0) + 1
        return [("drill",), ("restore", "--into", self.case / f"back{self.count}"), ("payload", "verify"), ("payload", "gc")]

    def test_each_command_takes_what_the_vault_remembers(self):
        self.assertEqual(self.snapshot("--branch", "nightly")[0], 0)
        for where in (self.src, self.src / "sub", self.vault):
            os.chdir(where)
            for command in self.commands():
                with self.subTest(where=where.name, command=command[:2]):
                    rc, out, err = self.run_tool(*command)
                    self.assertEqual(rc, 0, out + err)
                    self.assertIn(f"--remote was not given, so it is {self.remote}, which the vault {self.vault.resolve()} remembers", out)

    def test_the_branch_of_the_vault_is_taken_where_the_remote_has_several(self):
        self.assertEqual(self.snapshot("--branch", "nightly")[0], 0)
        (self.src / "small.txt").write_bytes(b"another\n")
        self.assertEqual(self.run_tool(self.src, "--vault", self.case / "v2", "--remote", self.remote, "--payload-min-size", "1000", "--branch", "snapshot")[0], 0)
        into = self.case / "back"
        rc, out, err = self.run_tool("restore", "--into", into)
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((into / "small.txt").read_bytes(), b"small\n")

    def test_a_typed_remote_wins(self):
        self.assertEqual(self.snapshot()[0], 0)
        rc, out, err = self.run_tool("drill", "--remote", "seafile://testlib/elsewhere")
        self.assertEqual(rc, 1, out + err)
        self.assertIn("nothing is at seafile://testlib/elsewhere", err)

    def test_a_named_vault_is_the_one_asked(self):
        self.assertEqual(self.snapshot()[0], 0)
        os.chdir(self.case)
        rc, out, err = self.run_tool("payload", "gc", "--payload-delete", "--vault", self.vault)
        self.assertEqual(rc, 0, out + err)

    def test_where_no_vault_remembers_one_the_command_line_is_wrong(self):
        self.assertEqual(self.snapshot("--no-push")[0], snap.EXIT_USAGE)          # the fixture types --remote
        self.assertEqual(self.run_tool(self.src, "--no-push")[0], 0)          # a vault that never pushed
        for command in self.commands():
            with self.subTest(command=command[:2]):
                rc, out, err = self.run_tool(*command)
                self.assertEqual(rc, snap.EXIT_USAGE, out + err)
                self.assertIn("requires --remote <url> (or ", err)
        rc, out, err = self.run_tool("payload", "verify", "--vault", self.vault)
        self.assertEqual(rc, snap.EXIT_USAGE, out + err)
        self.assertIn("remembers none", err)

    def test_the_vault_of_another_tree_with_that_name_is_not_asked(self):
        self.assertEqual(self.snapshot()[0], 0)
        _git(self.vault, "config", "snapshot.source", str(self.case / "another"))
        rc, out, err = self.run_tool("drill")
        self.assertEqual(rc, snap.EXIT_USAGE, out + err)


if __name__ == "__main__":
    unittest.main()
