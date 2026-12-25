"""Round 21 repairs of housekeeping slice 1 (decisions D100 and D101; DESIGN_REVIEW_TRIAGE_R21.md): a run file or a done file that does not land is a refusal or a note, the run files of
old runs that left nothing go, a run is adoptable only when provably dead, the presence of the batch is proved once, a due object is one the store lists, the housekeeper takes its root
again.  Run with ``unittest``, not pytest."""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_hk import _WithAStore  # noqa: E402

from git_remote_seafile.blob import freshness  # noqa: E402
from git_remote_seafile.blob import overlay as ov  # noqa: E402
from git_remote_seafile.blob import overlay_hk as hk  # noqa: E402
from git_remote_seafile.blob import runs  # noqa: E402
from git_remote_seafile.blob.store import StoreError  # noqa: E402


class TheRunFiles(_WithAStore):
    def fail_write(self, suffix: str) -> None:
        real = self.hk.writer.write_named

        def flaky(folder, name, data):
            if name.endswith(suffix):
                raise StoreError(f"could not write {folder}/{name}: 502")
            return real(folder, name, data)

        self.hk.writer.write_named = flaky                              # type: ignore[method-assign]

    def test_a_run_file_that_does_not_land_is_a_refusal_not_a_traceback(self):
        self.writer.put([self.spec])
        self.fail_write(".json")
        report = self.hk.free()
        self.assertFalse(report.decided)
        self.assertIn("could not start a run", report.refused)

    def test_a_done_file_that_does_not_land_is_a_note_and_the_decision_stands(self):
        self.writer.put([self.spec])
        self.fail_write(".done")
        report = self.hk.free()
        self.assertTrue(report.decided, report.refused)
        self.assertTrue(any("done file" in n for n in report.notes), report.notes)

    def test_the_files_of_old_runs_that_left_nothing_are_removed_a_grace_later(self):
        self.writer.put([self.spec])
        for _ in range(3):
            self.assertTrue(self.hk.free().decided)
            self.stub.clock += 10
        self.assertEqual(len(runs.runs(self.store)), 3)
        self.stub.clock += hk.GRACE + 100
        last = self.hk.free()
        self.assertTrue(last.decided, last.refused)
        left = runs.runs(self.store)
        self.assertEqual(sorted(left), [last.run], "the three runs a grace old are gone, with both of their files")

    def test_a_run_file_that_may_hold_tombstones_is_never_removed(self):
        """A 0.11 run file names what it quarantined: a run that may not adopt those (a guard blocks it) leaves the files, which the tombstones need."""
        self.writer.put([self.spec])
        runs.start(self.store, "old11", ["d" * 64])
        runs.finish(self.store, "old11")
        self.stub.clock += hk.GRACE + 100
        self.stub.faults["keep_days"] = 3
        report = self.hk.free()
        self.assertTrue(report.blocked)
        self.assertTrue(report.decided, report.refused)
        self.assertIn("old11", runs.runs(self.store))


class TheAdoption(_WithAStore):
    def test_a_run_is_adoptable_only_when_provably_dead(self):
        """Round 21 (GLM): a run inside its budget has no done file either; adopting it turned two live housekeepers into dead runs."""
        self.client.upload_file(self.rid, f"{self.store.root}/gc/runs", "live.json", b"{}", replace=False)
        self.stub.clock += 60
        self.client.upload_file(self.rid, f"{self.store.root}/gc/runs", "me.json", b"{}", replace=False)
        self.assertEqual(runs.adoptable(self.store, "me", 120 + ov.DRIFT), set(), "60 s after its run file is inside the budget")
        self.stub.clock += 200 + ov.DRIFT
        self.client.upload_file(self.rid, f"{self.store.root}/gc/runs", "later.json", b"{}", replace=False)
        self.assertEqual(runs.adoptable(self.store, "later", 120 + ov.DRIFT), {"live", "me"})
        with self.assertRaises(StoreError):
            runs.adoptable(self.store, "nobody", 0)


class ThePresenceAndTheDueList(_WithAStore):
    def blob_listings(self) -> "list[str]":
        return [p for m, p in self.stub.log if m == "GET" and "/dir/?p=" in p and f"p={self.store.root}/blobs" in p]

    def test_nothing_due_lists_no_folder_of_blobs(self):
        self.writer.put([self.spec])
        self.hk.free()                                                  # the weekly sweep, which lists every folder, is done
        self.stub.log.clear()
        report = self.hk.free()
        self.assertTrue(report.decided, report.refused)
        self.assertEqual(report.due, [])
        self.assertEqual(self.blob_listings(), [], "round 21 (GLM F6): there was nothing to ask")

    def test_a_fan_out_folder_is_listed_once_for_a_decision(self):
        self.writer.put([self.spec])
        self.delete("docs/a.txt")
        self.hk.free()                                                  # the weekly sweep, which lists every folder, is done
        self.stub.clock = 1000 + 100 + ov.DRIFT + 10
        self.stub.faults["keep_days"] = 3                               # a blocked run decides and renames nothing: every listing below is the decision's
        self.stub.log.clear()
        report = self.hk.free()
        self.assertTrue(report.decided, report.refused)
        self.assertEqual(len(report.due), 1)
        fan_out = [p for p in self.blob_listings() if f"p={self.store.root}/blobs/" in p]
        self.assertEqual(len(fan_out), 1, fan_out)                      # two before D100: the batch and the rows each proved it

    def test_an_object_the_store_does_not_list_is_not_due(self):
        r = self.writer.put([self.spec])
        self.delete("docs/a.txt")
        self.stub.files[self.store.repo_id].pop(f"{self.store.root}/blobs/{r.objects[0][:2]}/{r.objects[0]}")      # gone from the store
        self.stub.clock = 1000 + 100 + ov.DRIFT + 10
        report = self.hk.free()
        self.assertTrue(report.decided, report.refused)
        self.assertEqual(report.due, [])
        self.assertEqual(report.bytes_due, 0)
        self.assertEqual(report.dates[0]["objects"], 0)


class TheHousekeepersRoot(_WithAStore):
    def test_a_chain_mismatch_takes_the_root_again_and_the_run_decides(self):
        """Round 21 (DeepSeek): 3 of 7 refusals beside one writer were chain mismatches, the case D55 re-takes for a put."""
        self.writer.put([self.spec])
        real = self.hk.writer.stale_reads
        calls = {"n": 0}

        def mismatching(*a, **k):
            calls["n"] += 1
            if calls["n"] == 1:
                raise freshness.NotFresh("the listing of /store/layers is not the folder /store named")
            return real(*a, **k)

        self.hk.writer.stale_reads = mismatching                        # type: ignore[method-assign]
        report = self.hk.free()
        self.assertTrue(report.decided, report.refused)
        self.assertEqual(calls["n"], 2)

    def test_a_root_that_never_matches_refuses_after_three_tries_and_closes_the_run(self):
        self.writer.put([self.spec])

        def always(*a, **k):
            raise freshness.NotFresh("the listing of /store/layers is not the folder /store named")

        self.hk.writer.stale_reads = always                             # type: ignore[method-assign]
        report = self.hk.free()
        self.assertFalse(report.decided)
        self.assertIn("not the folder", report.refused)
        self.assertTrue(any(p.endswith(".done") for p in report.wrote), "a refusal past the run file still closes the run")


if __name__ == "__main__":
    unittest.main()
