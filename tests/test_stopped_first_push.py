"""A first push or snapshot that was stopped between its packfiles and its log entry (W533): the next one makes the repository, and everything else says what happened and what to type.

Until then ``doctor`` said to run ``doctor``, and every later snapshot was refused, for ever.
"""

from __future__ import annotations

import pathlib
import re
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import failure_sweep  # noqa: E402
import two_writer_sweep as sweep  # noqa: E402
from e2e_harness import run_git  # noqa: E402
from git_remote_seafile import remote2, repair2, repolog, upgrade2  # noqa: E402

PACKAGE = pathlib.Path(__file__).resolve().parent.parent / "git_remote_seafile"
SAID = "a first push or snapshot was stopped before it was finished"


class AStoppedFirstSnapshot(unittest.TestCase):
    def setUp(self):
        self.w = sweep.World()
        self.addCleanup(self.w.close)
        sweep.new_vault(self.w)
        self.first = self.snapshot()
        self.assertEqual(self.first.returncode, 0, self.first.stdout + self.first.stderr)
        for name in [n for n in self.w.files if n.startswith(f"{sweep.REPO}/log/")]:          # what the server holds when the process dies before its log entry
            del self.w.files[name]

    def snapshot(self, who="a"):
        return self.w.snapshot_tool("--source", str(self.w.work / "a" / "tree"), "--vault", str(self.w.work / who / "vault.git"), "--remote", sweep.URL, "--payload-min-size", "100K", who="a")

    def forget_what_this_vault_saw(self):
        """The process died before the entry: the vault never saw one."""
        for name in (self.w.work / "a" / "vault.git").rglob(remote2._SEEN_FILE):
            name.unlink()

    def test_the_next_snapshot_makes_the_repository_and_says_so(self):
        self.forget_what_this_vault_saw()
        done = self.snapshot()
        said = done.stdout + done.stderr
        self.assertEqual(done.returncode, 0, said)
        self.assertIn("a first push was stopped here, and this one makes the repository", " ".join(said.split()))
        self.assertEqual(sweep.judge(self.w, False), [])

    def test_a_vault_that_has_seen_an_entry_is_not_let_through(self):
        """There the log was, and it is gone: that is a library put back, or a folder deleted."""
        done = self.snapshot()
        self.assertNotEqual(done.returncode, 0)
        self.assertFalse([n for n in self.w.files if n.startswith(f"{sweep.REPO}/log/")])
        self.assertIn("--accept-rollback", done.stdout + done.stderr)

    def test_a_clone_and_doctor_say_what_happened_and_never_an_empty_repository(self):
        cloned = run_git(["clone", "-q", sweep.URL, str(self.w.work / "fresh")], self.w.work, self.w.env, check=False)
        checked = self.w.cli("doctor", sweep.URL, who="m")
        for done in (cloned, checked):
            said = done.stdout + done.stderr
            self.assertNotEqual(done.returncode, 0, said)
            self.assertIn(SAID, said)
            self.assertIn("restore it from the library's trash first", said)
            self.assertNotIn("doctor <url>", said)


class APlainFirstPush(unittest.TestCase):
    def test_it_goes_through_and_names_the_other_reading(self):
        w = failure_sweep.World()
        self.addCleanup(w.close)
        src = failure_sweep._repo_with_one_push(w)
        rid = failure_sweep._client(w)[1]
        for name in [n for n in w.stub.files[rid] if n.startswith("/sweep/log/")]:
            del w.stub.files[rid][name]
        for name in (src / ".git").rglob(remote2._SEEN_FILE):
            name.unlink()
        for ref in run_git(["for-each-ref", "--format=%(refname)", "refs/remotes"], src, w.env).stdout.split():
            run_git(["update-ref", "-d", ref], src, w.env)
        done = run_git(["push", "origin", "main"], src, w.env, check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("its log/ folder was deleted or moved", done.stderr)


class WhatRepairSaysWithoutALog(unittest.TestCase):
    """W543: a repair whose log is gone when it looks said "run upgrade first" of any place, and ``upgrade`` then said there was nothing to upgrade."""

    def setUp(self):
        self.w = failure_sweep.World()
        self.addCleanup(self.w.close)

    def said(self):
        client, rid = failure_sweep._client(self.w)
        with self.assertRaises(upgrade2.UpgradeError) as caught:
            repair2.repair(client, rid, "/sweep")
        return str(caught.exception)

    def test_a_library_put_back_to_before_the_repository(self):
        failure_sweep._repo_with_one_push(self.w)
        files = self.w.stub.files[failure_sweep._client(self.w)[1]]
        for name in [n for n in files if n.startswith("/sweep/")]:
            del files[name]
        said = self.said()
        self.assertIn("so there is nothing to repair", said)
        self.assertNotIn("upgrade", said)

    def test_a_repository_in_the_old_format(self):
        failure_sweep.upgrade(self.w)
        self.assertIn("run 'git-remote-seafile upgrade", self.said())


class ALogThatVanishesUnderAWriter(unittest.TestCase):
    def test_the_change_says_so(self):
        with self.assertRaisesRegex(repolog.LogRolledBack, "nothing was written; run the command again"):
            repolog.still_there(None)

    def test_no_change_answers_it_with_a_bare_assertion(self):
        """``commit`` gives a change ``None`` when there is no log: an ``assert`` there ends in an error without a word."""
        found = [f"{path.name}: {line.strip()}" for path in PACKAGE.rglob("*.py") for line in path.read_text(encoding="utf-8").splitlines()
                 if re.match(r"\s*assert (?:state|parent|seen) is not None", line)]
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
