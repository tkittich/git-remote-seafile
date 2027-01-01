"""A first push or snapshot that was stopped between its packfiles and its log entry (W533): the next one makes the repository, and everything else says what happened and what to type.

Until then ``doctor`` said to run ``doctor``, and every later snapshot was refused, for ever.
"""

from __future__ import annotations

import contextlib
import io
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import failure_sweep  # noqa: E402
import two_writer_sweep as sweep  # noqa: E402
from e2e_harness import run_git  # noqa: E402
from git_remote_seafile import remote2, repair2, repolog, upgrade2  # noqa: E402
from git_remote_seafile.snapshot import branches, gitrun, lock, profile  # noqa: E402

PACKAGE = pathlib.Path(__file__).resolve().parent.parent / "git_remote_seafile"
SAID = "a first push or snapshot is still running on another machine, or was stopped before it was finished"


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
        vault = self.w.work / who / "vault.git"
        if not (vault / ".git").exists() and not (vault / "HEAD").exists():
            run_git(["init", "-q", str(vault)], self.w.work, self.w.env)
            run_git(["symbolic-ref", "HEAD", "refs/heads/snapshot"], vault, self.w.env)
            run_git(["config", "snapshot.payload", "100K"], vault, self.w.env)
        return self.w.snapshot_tool(str(self.w.work / "a" / "tree"), "--vault", str(vault), "--remote", sweep.URL, who="a")

    def forget_what_this_vault_saw(self):
        """The process died before the entry: the vault never saw one."""
        for name in (self.w.work / "a" / "vault.git").rglob(remote2._SEEN_FILE):
            name.unlink()

    def test_the_next_snapshot_makes_the_repository_and_says_so(self):
        self.forget_what_this_vault_saw()
        done = self.snapshot()
        said = done.stdout + done.stderr
        self.assertEqual(done.returncode, 0, said)
        self.assertIn("Warning: testlib:/sweep holds packfiles and no log: a first push was stopped here, or is still running on another machine, and this one makes the repository", " ".join(said.split()))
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


class AFirstPushThatStoppedBeforeItsMarker(unittest.TestCase):
    """W544: a first push makes ``refs/heads`` a moment before the marker is in it.  Killed there, it left an empty folder at which every push, snapshot, clone and ``doctor`` stopped."""

    def setUp(self):
        self.w = failure_sweep.World()
        self.addCleanup(self.w.close)
        self.client, self.rid = failure_sweep._client(self.w)

    def only_an_empty_folder(self):
        files, dirs = self.w.stub.files.setdefault(self.rid, {}), self.w.stub.dirs.setdefault(self.rid, set())
        for name in [n for n in files if n.startswith("/sweep/")]:
            del files[name]
        for name in [n for n in dirs if n.startswith("/sweep")]:
            dirs.discard(name)
        dirs.update(("/sweep", "/sweep/refs", "/sweep/refs/heads"))
        self.w.stub.listing_cache.clear()

    def test_the_next_push_makes_the_repository_and_a_clone_reads_it(self):
        self.only_an_empty_folder()
        self.assertEqual([e["name"] for e in self.client.list_dir(self.rid, "/sweep/refs")], ["heads"])
        self.assertEqual(self.client.list_dir(self.rid, "/sweep/refs/heads"), [])
        early = run_git(["clone", "-q", failure_sweep.URL, str(self.w.work / "early")], self.w.work, self.w.env, check=False)
        self.assertEqual(early.returncode, 0, early.stderr)
        self.assertIn("nothing has been pushed to this address yet", early.stderr)
        failure_sweep._repo_with_one_push(self.w)          # asserts that the push went through
        run_git(["clone", "-q", failure_sweep.URL, str(self.w.work / "fresh")], self.w.work, self.w.env)

    def test_beside_packfiles_of_the_old_format_it_still_stops(self):
        """There the branches may be there and not listed."""
        self.only_an_empty_folder()
        self.w.stub.files[self.rid][f"/sweep/objects/pack/pack-{'a' * 40}.pack"] = b"PACK"
        cloned = run_git(["clone", "-q", failure_sweep.URL, str(self.w.work / "fresh")], self.w.work, self.w.env, check=False)
        self.assertNotEqual(cloned.returncode, 0)
        self.assertIn("twice answered empty", cloned.stderr)


class WhatTheSnapshotToolAsksGit(unittest.TestCase):
    """The fetch of a vault's history, seen from the processes it starts."""

    def test_only_the_question_whether_the_branch_is_there_may_take_packs_without_a_log_for_nothing(self):
        asked = []

        def run(cmd, **kwargs):
            asked.append((cmd, kwargs["env"].get("SEAFILE_MAY_BE_THE_FIRST_PUSH")))
            return subprocess.CompletedProcess(cmd, 0 if "ls-remote" in cmd else 128, "", "")

        with mock.patch.object(gitrun, "_run", run):
            self.assertIsNone(branches.fetch_remote_tip(pathlib.Path("v"), pathlib.Path("."), "seafile://x", "main"))
        self.assertEqual([("ls-remote" in cmd, flag) for cmd, flag in asked], [(False, None), (True, "1")])
        self.assertIn("maintenance.auto=false", asked[0][0])          # W545: the watchdog killed a run whose fetch was only tidying

    def tidied(self, answer):
        """What ``tidy`` asks git (without the question for the setting), with *answer* for each, and what it says."""
        asked, said = [], io.StringIO()
        vault = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(failure_sweep._remove, vault)

        def run(cmd, **kwargs):
            if "config" in cmd:
                return subprocess.CompletedProcess(cmd, 0 if self.setting else 1, self.setting, "")
            asked.append((cmd[2:], kwargs["stall_limit"]))
            self.assertIsNotNone(lock.VaultLock(vault).holder(), "without the lock another run writes where this removes")
            return answer(cmd)

        with mock.patch.object(gitrun, "_run", run), contextlib.redirect_stderr(said):
            profile.tidy(vault, pathlib.Path("."))
        self.assertIsNone(lock.VaultLock(vault).holder())
        return asked, said.getvalue()

    setting = ""
    BOTH = [(["maintenance", "run", "--auto", "--quiet"], None), (["gc", "--auto", "--quiet"], None)]

    def test_the_vault_is_tidied_under_its_lock_without_a_limit_and_a_failure_is_a_note(self):
        asked, said = self.tidied(lambda cmd: subprocess.CompletedProcess(cmd, 1, "", "git: 'maintenance' is not a git command. See 'git --help'." if "maintenance" in cmd else "the disk is full"))
        self.assertEqual(asked, self.BOTH)
        self.assertIn("Note: the vault was not tidied this time (the disk is full); the snapshot itself succeeded", said)

    def test_an_interrupt_while_tidying_does_not_fail_a_snapshot_that_is_stored(self):
        def stopped(cmd):
            raise KeyboardInterrupt

        asked, said = self.tidied(stopped)
        self.assertEqual(asked, self.BOTH[:1])
        self.assertIn("(it was interrupted); the snapshot itself succeeded", said)

    def test_a_git_that_does_not_start_does_not_fail_it_either(self):
        def none(cmd):
            raise OSError("no memory")

        self.assertIn("(no memory); the snapshot itself succeeded", self.tidied(none)[1])

    def test_a_vault_that_is_not_to_be_tidied_is_left_alone(self):
        self.setting = "false\n"
        self.assertEqual(self.tidied(lambda cmd: self.fail("asked")), ([], ""))

    def test_a_vault_another_run_holds_is_left_to_it(self):
        vault = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(failure_sweep._remove, vault)
        said = io.StringIO()
        with lock.VaultLock(vault), contextlib.redirect_stderr(said), mock.patch.object(gitrun, "_run", side_effect=AssertionError("asked")):
            profile.tidy(vault, pathlib.Path("."))
        self.assertIn("Note: the vault was not tidied this time", said.getvalue())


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
