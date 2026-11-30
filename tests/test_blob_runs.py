"""The run files of ``gc`` and the rule they serve (PROTOCOL.md section 9, rule ``done_file``; STORE.md D6).

A run deletes only the tombstones of a run that has a done file at least the grace old *by the run files' listed mtimes*; a run with no
done file is adopted, never deleted from.  The stub lets a test set the stored mtime of a file (the real server keeps it, F15).
"""

from __future__ import annotations

import pathlib
import sys
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_blob_store import ROOT, StoreCase  # noqa: E402

from git_remote_seafile.blob import runs, store  # noqa: E402

T0 = 1_700_000_000
DAY = runs.DAY


class RunFileTests(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.store.put(self.source)             # the marker

    def at(self, name: str, seconds: int) -> None:
        self.stub.mtimes[(self.rid, f"{ROOT}/gc/runs/{name}")] = seconds

    def make_run(self, name: str, started: int, finished: "int | None" = None, due: "list[str] | None" = None) -> None:
        runs.start(self.store, name, due or [])
        self.at(f"{name}.json", started)
        if finished is not None:
            runs.finish(self.store, name)
            self.at(f"{name}.done", finished)

    def test_a_retried_done_file_is_the_same_file_at_its_earliest_time(self):
        """Round 17 (Gemini, DeepSeek): a ` (1)` copy of ``<run>.done`` must not make a run that finished look dead (its tombstones adopted for ever)."""
        self.make_run("r1", T0, T0 + 10)
        body = self.stub.files[self.rid][f"{ROOT}/gc/runs/r1.done"]
        self.stub.files[self.rid][f"{ROOT}/gc/runs/r1 (1).done"] = body
        self.at("r1 (1).done", T0 + 500)
        self.at("r1.json", T0)
        known = runs.runs(self.store)
        self.assertEqual((known["r1"].started, known["r1"].finished), (T0, T0 + 10))
        self.assertEqual(set(known), {"r1"})
        self.stub.files[self.rid][f"{ROOT}/gc/runs/r2 (1).json"] = b"{}"
        self.at("r2 (1).json", T0 + 20)
        self.assertEqual(runs.runs(self.store)["r2"].started, T0 + 20)          # a run file that exists only as a copy is still the run's

    def test_a_run_file_is_written_first_and_carries_the_due_list(self):
        runs.start(self.store, "r1", ["ab" * 32, "cd" * 32])
        self.assertIn(f"{ROOT}/gc/runs/r1.json", self.stub.files[self.rid])
        body = self.stub.files[self.rid][f"{ROOT}/gc/runs/r1.json"]
        self.assertIn(b'"due"', body)
        self.assertIn(("ab" * 32).encode(), body)

    def test_a_run_that_ended_has_a_done_file_and_one_that_died_does_not(self):
        self.make_run("ended", T0, T0 + 60)
        self.make_run("died", T0)
        known = runs.runs(self.store)
        self.assertEqual((known["ended"].started, known["ended"].finished), (T0, T0 + 60))
        self.assertEqual((known["died"].started, known["died"].finished), (T0, None))

    def test_a_run_deletes_only_after_the_grace_between_the_run_files_not_before(self):
        self.make_run("old", T0, T0 + 10)
        self.make_run("soon", T0 + DAY - 5)                       # starts a few seconds short of a day after old ended... minus ten
        self.assertEqual(runs.deletable(self.store, "soon", DAY), set())
        self.make_run("later", T0 + 10 + DAY)                     # exactly the grace after old's done file
        self.assertEqual(runs.deletable(self.store, "later", DAY), {"old"})
        self.make_run("edge", T0 + DAY + 5)                       # past a day from old's *start*, short of a day from its done file (round 19, Gemini: a mutant aged from the start survived)
        self.assertEqual(runs.deletable(self.store, "edge", DAY), set())

    def test_the_grace_has_no_default(self):
        """Round 19 (DeepSeek): the default was one day, and a housekeeper that forgot the argument would delete after a day when the draft promises seven."""
        self.make_run("old", T0, T0 + 10)
        self.make_run("later", T0 + 10 + DAY)
        with self.assertRaises(TypeError):
            runs.deletable(self.store, "later")                    # type: ignore[call-arg]

    def test_a_run_with_no_done_file_is_adopted_and_never_deletable_however_old(self):
        self.make_run("died", T0)                                  # no done file
        self.make_run("now", T0 + 30 * DAY)
        self.assertEqual(runs.deletable(self.store, "now", DAY), set())
        self.assertEqual(runs.adoptable(self.store, "now", 0), {"died"})

    def test_a_run_is_never_in_its_own_set_and_needs_its_own_file(self):
        self.make_run("me", T0, T0 + 5)
        self.assertNotIn("me", runs.deletable(self.store, "me", DAY))
        with self.assertRaises(store.StoreError):
            runs.deletable(self.store, "no-such-run", DAY)

    def test_the_clock_is_the_servers_listed_mtime_not_the_local_one(self):
        # A local clock a year fast changes nothing: only the stored mtimes decide.
        self.make_run("old", T0, T0 + 10)
        self.make_run("new", T0 + 20)
        import time
        with unittest.mock.patch.object(time, "time", return_value=T0 + 400 * DAY):
            self.assertEqual(runs.deletable(self.store, "new", DAY), set())


if __name__ == "__main__":
    unittest.main()
