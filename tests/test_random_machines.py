"""A few fixed seeds of ``random_machines.py`` with every suite (the long runs are a job of their own, ``sweeps.yml``), and proof that a trial notices what it looks for."""

from __future__ import annotations

import pathlib
import subprocess
import sys
import time
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import random_machines  # noqa: E402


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

    def test_a_traceback(self):
        self.trial.run_it("a", "doctor", lambda: (subprocess.CompletedProcess([], 1, "", "Traceback (most recent call last):\n"), None), "")
        self.assertIn("a traceback of doctor", "".join(self.trial.bad))

    def test_a_command_that_is_killed_leaves_no_answer(self):
        self.trial.env["GRS_DIE"] = f"{self.trial.base / 'count'}|1|before|one"
        done = self.trial.cli("doctor", random_machines.URL, who="a")
        self.assertEqual((done.returncode, done.stdout), (9, ""))


if __name__ == "__main__":
    unittest.main()
