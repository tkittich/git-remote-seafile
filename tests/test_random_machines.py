"""A few fixed seeds of ``random_machines.py`` with every suite (the long runs are a job of their own, ``sweeps.yml``), and proof that a trial notices what it looks for."""

from __future__ import annotations

import pathlib
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import random_machines  # noqa: E402
import two_writer_sweep as sweep  # noqa: E402
from git_remote_seafile import gc2  # noqa: E402


class AFewSeeds(unittest.TestCase):
    def played(self, profile: str, seed: int, steps: int) -> None:
        done, bad, log = random_machines.run_trial(profile, seed, steps)
        self.assertEqual((done, bad), (steps, []), "\n".join(log))

    def test_three_machines_that_push_and_clean_up(self):
        self.played("git", 5, 4)

    def test_two_machines_with_snapshots_and_one_that_cleans_up(self):
        self.played("vault", 6, 3)


class WhatATrialNotices(unittest.TestCase):
    def setUp(self):
        self.trial = random_machines.Trial(1, "git")
        self.addCleanup(self.trial.close)
        self.trial.begin()

    def judged(self):
        with self.assertRaises(random_machines.Stopped):
            self.trial.judge_now(False, None)
        return "\n".join(self.trial.bad)

    def test_a_packfile_that_vanishes(self):
        name = next(n for n in self.trial.files if "/objects/pack2/" in n and n.endswith(".pack"))
        del self.trial.files[name]
        self.assertTrue(self.judged())

    def test_a_push_that_was_told_ok_and_is_not_in_its_ref(self):
        self.trial.told["main"] = ["1" * 40]
        self.assertIn("LOST: 111111111111 was pushed to main", self.judged())

    def test_a_list_that_leaves_the_log_before_its_time(self):
        self.trial.waiting["replaced-1-aaaaaaaa"] = time.time() + self.trial.days * 86400 + 7200
        self.assertIn("the list replaced-1-aaaaaaaa is gone 2 hours too early", self.judged())

    def test_a_cleanup_that_retires_and_deletes_in_one_go(self):
        """No judgment sees the list, so only what was in use a moment ago tells."""
        trial = self.trial
        for _ in range(2):
            trial.new_commit("a")
            trial.git("a", "push", "-q", "origin", "main")
        trial.judge_now(False, None)
        with mock.patch.dict(gc2.KEEP_SECONDS, {"replaced": 0, "removed": 0}):
            for _ in range(2):
                gc2.gc(trial.client, trial.rid, sweep.REPO, threshold=2, now=time.time() + 5)
        self.assertIn("was in use a moment ago, and it is deleted already", self.judged())

    def test_a_deleted_branch_that_is_there(self):
        self.trial.gone.add("main")
        self.assertIn("main was deleted, was told ok, and is there", self.judged())

    def test_damage_beside_a_command_that_writes_nothing_is_not_excused(self):
        name = next(n for n in self.trial.files if "/objects/pack2/" in n and n.endswith(".pack"))
        del self.trial.files[name]
        with self.assertRaises(random_machines.Stopped):
            self.trial.judge_now(True, subprocess.CompletedProcess([], 9), writes=False)

    def test_an_entry_written_into_a_library_put_back_is_set_aside_as_doctor_says(self):
        """The person's part, which the sweep left out (its first violation on GitHub, git seed 8188): a push that was killed after its entry leaves that one above a gap, and no command may guess."""
        trial = self.trial
        trial.moments.append((sweep._server(trial), {"main": []}, False))
        for _ in range(3):
            trial.new_commit("a")
            trial.git("a", "push", "-q", "origin", "main")
        late = max(n for n in trial.files if "/log/0/" in n)
        entry = trial.files[late]
        trial.library_goes_back()
        trial.files[late] = entry
        self.assertIn("the log cannot be read", "".join(sweep.judge(trial, False)))
        trial.judge_now(True, subprocess.CompletedProcess([], 1, "", ""))
        self.assertEqual(trial.bad, [])
        self.assertIn(f"a person renames {late} to {late.rpartition('/')[2]}.stray", "\n".join(trial.log))
        self.assertIn(f"{late}.stray", trial.files)
        for who in random_machines.MACHINES:
            last = trial.run_it(who, "push", lambda who=who: trial.work_on(who, "main"), "")
            self.assertEqual(trial.follow(last, True).returncode, 0, last.done.stderr)

    def test_a_library_put_back_to_when_damage_was_recorded(self):
        """Only the library went back and not what the trial knew of it, so the old record was called wrong (git seed 9189)."""
        for damaged in (True, False):
            self.trial.moments[:] = [(sweep._server(self.trial), {}, damaged)]
            self.trial.damaged = False
            self.trial.library_goes_back()
            self.assertEqual(self.trial.damaged, damaged)

    def test_a_repair_that_asks_for_a_folder_gets_it(self):
        """git seed 700227: the library was put back under a ``gc`` to before it had a folder of lists; ``repair`` says to make it, and the sweep stopped there."""
        trial = self.trial
        for _ in range(2):
            trial.new_commit("a")
            trial.git("a", "push", "-q", "origin", "main")
        gc2.gc(trial.client, trial.rid, sweep.REPO, threshold=2, now=time.time() + 5)
        trial.client.delete_entry(trial.rid, f"{sweep.REPO}/lists2")
        refused = trial.cli("repair", random_machines.URL, who="a")
        self.assertIn("make an empty folder", refused.stdout + refused.stderr)
        self.assertEqual(sweep.repair_as_told(trial, "a").returncode, 0)
        self.assertEqual(sweep.judge(trial, True), [])

    def test_a_refusal_without_advice(self):
        play = self.trial.run_it("a", "doctor", lambda: (subprocess.CompletedProcess([], 1, "", "nothing you can do"), None), "")
        self.trial.follow(play, False)
        self.assertIn("ran alone and is refused without advice", "".join(self.trial.bad))

    def test_a_traceback(self):
        self.trial.run_it("a", "doctor", lambda: (subprocess.CompletedProcess([], 1, "", "Traceback (most recent call last):\n"), None), "")
        self.assertIn("a traceback of doctor", "".join(self.trial.bad))

    def test_judging_in_the_middle_of_a_command_is_not_counted_and_not_killed_with_it(self):
        count = self.trial.base / "count"
        self.trial.env["GRS_DIE"] = f"{count}|1|before|all"
        self.assertEqual(self.trial.judged_apart(), [])
        self.assertFalse(count.exists())
        self.assertIn("GRS_DIE", self.trial.env, "the command goes on as it was")

    def test_another_command_is_blamed_for_what_it_broke_and_not_for_what_it_found(self):
        gone, recorded = "p.pack is gone or damaged", "refs/heads/main is recorded as broken and nothing was damaged"
        for before, after, blamed in (([], [recorded], [recorded]), ([gone], [recorded], []), ([gone], [gone], []), ([gone], [gone, "q.pack is gone or damaged"], ["q.pack is gone or damaged"]),
                                      (["the log cannot be read: x"], [gone], [])):
            with self.subTest(before=before, after=after), mock.patch.object(self.trial, "judged_apart", side_effect=[before, after]):
                self.trial.bad.clear()
                self.trial.meanwhile(lambda: random_machines.Play("b", "gc", None, "", None, False), True)
                self.assertEqual(self.trial.bad, [f"{text} (after gc of b)" for text in blamed])

    def test_a_command_that_ends_waits_for_what_happens_in_the_middle_of_it(self):
        """A killed one ends at once, and the server's thread still judged: both changed the same settings, and the trial broke (vault seed 500175)."""
        trial, begun = self.trial, threading.Event()

        def judged_apart():
            with trial.event:
                die = trial.env.pop("GRS_DIE")
                begun.set()
                time.sleep(0.5)
                trial.env["GRS_DIE"] = die
        beside = threading.Thread(target=judged_apart)

        def act():
            beside.start()
            begun.wait(10)
            return subprocess.CompletedProcess([], 9, "", ""), None
        trial.run_it("a", "push ", act, "", kill=True)
        beside.join()
        self.assertNotIn("GRS_DIE", trial.env)

    def test_what_was_found_is_told_when_the_folder_cannot_be_removed(self):
        with mock.patch.object(random_machines.Trial, "begin", side_effect=ValueError("the find")), mock.patch.object(random_machines.failure_sweep, "_remove", side_effect=PermissionError("held")):
            _played, bad, _log = random_machines.run_trial("git", 1, 0)
        self.assertIn("the find", bad[0])
        self.assertIn("its folder cannot be removed: held", bad[1])

    def test_a_folder_that_is_held_for_a_moment_is_removed(self):
        folder = self.trial.base / "held"
        folder.mkdir()
        real, calls = random_machines.shutil.rmtree, []

        def rmtree(*args, **kw):
            calls.append(args)
            if len(calls) < 3:
                raise PermissionError("used by another process")
            real(*args, **kw)
        with mock.patch.object(random_machines.failure_sweep.shutil, "rmtree", rmtree):
            random_machines.failure_sweep._remove(folder)
        self.assertEqual((folder.exists(), len(calls)), (False, 3))

    def test_a_command_that_is_killed_leaves_no_answer(self):
        self.trial.env["GRS_DIE"] = f"{self.trial.base / 'count'}|1|before|one"
        done = self.trial.cli("doctor", random_machines.URL, who="a")
        self.assertEqual((done.returncode, done.stdout), (9, ""))


class WhatPayloadGcAdvises(unittest.TestCase):
    """W554: the advice is followed with the folders as they are, and it must bring the files back."""

    def setUp(self):
        self.trial = random_machines.Trial(1, "vault")
        self.addCleanup(self.trial.close)
        self.trial.begin()
        for name in [n for n in self.trial.files if f"/{random_machines.payload2.FOLDER}/" in n]:
            del self.trial.files[name]

    def test_an_unchanged_folder_brings_its_file_back(self):
        folder = self.trial.work / "a" / "tree"
        before = {p.name: p.read_bytes() for p in folder.iterdir()}
        play = self.trial.run_it("m", "payload gc", lambda: (sweep.PGC.run(self.trial), None), "")
        self.assertEqual(play.done.returncode, 3, play.done.stdout + play.done.stderr)
        self.assertEqual((self.trial.follow(play, False).returncode, self.trial.bad), (0, []), self.trial.log)
        self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()}, before, "the folder is the one that lost its file")

    def test_a_record_that_was_set_aside_is_accepted_as_it_says(self):
        """Seed 25076 on GitHub, 2026-12-31: a library put back, ``repair``, and the refusal that names the option was taken for one without advice."""
        self.trial.accepted = []
        record = f"--payload-accept-rewrite refs/cleanup-record={'a' * 12}"
        self.assertTrue(self.trial.do_as_told("m", subprocess.CompletedProcess([], 1, record, ""), "payload gc"))
        self.assertEqual(self.trial.accepted, record.split())
        self.assertFalse(self.trial.do_as_told("m", subprocess.CompletedProcess([], 1, f"--payload-accept-rewrite refs/heads/x={'a' * 12}", ""), "payload gc"))

    def test_advice_that_brings_nothing_back_is_noticed(self):
        with mock.patch.object(self.trial, "snapshot", lambda who, changed=True: (subprocess.CompletedProcess([], 0, "", ""), None)):
            (self.trial.work / "b" / "tree" / "big.bin").write_bytes(b"b")
            self.trial.take_again()
        self.assertIn("a snapshot of a's unchanged folder did not upload its large file again", self.trial.bad)


class ShrinkHistoryTests(unittest.TestCase):
    def test_reduces_fifty_ops_with_two_op_failure_to_exact_two(self):
        ops = list(range(50))

        def fails(seq: list[int]) -> bool:
            return 7 in seq and 42 in seq

        self.assertEqual(random_machines.shrink_history(ops, fails), [7, 42])

    def test_empty_and_passing_inputs(self):
        self.assertEqual(random_machines.shrink_history([], lambda seq: True), [])
        ops = [1, 2, 3]
        self.assertEqual(random_machines.shrink_history(ops, lambda seq: False), [1, 2, 3])


if __name__ == "__main__":
    unittest.main()
