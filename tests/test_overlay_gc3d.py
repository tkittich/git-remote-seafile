"""Housekeeping slice 3d, B4 (git_remote_seafile/blob/overlay_gc.py ``quarantine``: the orphan sweep; DESIGN_REVIEW_TRIAGE_R23.md B4; the model row ``an_orphan_tombstone_is_adopted_not_deleted``):
once a grace, a run lists every fan-out folder and adopts a ``*.gc-<run>`` whose run has no file in ``gc/runs`` like a dead run's tombstone (rename to its own suffix, re-read, rescue what a
reading names).  Opus F-A and F-B leaked such names for ever; this makes every leak of that kind a delay.  Run with ``unittest``, not pytest."""

from __future__ import annotations

import json
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _limits import limited  # noqa: E402
from test_overlay_gc3a import _Auto  # noqa: E402

from git_remote_seafile.blob import overlay as ov  # noqa: E402
from git_remote_seafile.blob import overlay_hk as hk  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402


class TheSweep(_Auto):
    def done_body(self, run: str) -> "dict":
        return json.loads(self.stub.files[self.rid][f"{self.store.root}/gc/runs/{run}.done"])

    def lose_the_files_of(self, run: str) -> None:
        for suffix in (".json", ".done"):
            self.stub.files[self.rid].pop(f"{self.store.root}/gc/runs/{run}{suffix}", None)

    def orphan(self, name: str = "a.txt", data: bytes = b"alpha") -> "tuple[str, str]":
        """A tombstone whose run left no file: a run tombstoned, then its two files were lost (F-A, F-B)."""
        h = self.put_and_delete(name, data)
        self.stub.clock += 100 + ov.DRIFT + 10                          # the delete's wait and the drift have passed
        first = self.leave()
        self.assertEqual(first.tombstoned, [h], (first.refused, first.notes))
        self.lose_the_files_of(first.run)
        self.assertEqual(self.tombstones_of(h), [f"{h}.gc-{first.run}00"])
        return h, first.run

    def test_a_tombstone_whose_run_left_no_file_is_adopted_to_the_runs_own_suffix(self):
        h, gone = self.orphan()
        self.stub.clock += 60
        r = self.hk.report()
        self.assertTrue(r.decided, r.refused)
        self.assertEqual(r.orphans_adopted, [f"{h}.gc-{gone}00"])
        self.assertEqual(r.adopted, [h])
        self.assertEqual(r.deleted, [f"{h}.gc-{r.run}00"], "adopted to this run's suffix, then deleted with its own after the re-read (round 25, B1)")
        self.assertEqual(self.tombstones_of(h), [])
        self.assertEqual(self.done_body(r.run)["swept"], True)
        self.assertEqual(self.done_body(r.run)["tombstones"], {})

    def test_a_blocked_run_does_not_say_it_swept(self):
        """Round 12, F6: a run that was blocked never looked at the numbered copies, and its done body said "swept", so no run swept again for a week."""
        h, first = self.first_run()
        path = f"{self.store.root}/gc/runs/{first.run}.done"
        self.stub.files[self.rid][path] = json.dumps({"tombstones": {h[:2]: [h]}, "adopted": []}).encode()      # no mark: a sweep is due
        self.stub.clock += 100 + ov.DRIFT + 10
        self.stub.faults["keep_days"] = 3                               # the library's history is too short: the run is blocked
        r = self.hk.report()
        self.assertTrue(r.blocked, r.notes)
        self.assertNotIn("swept", self.done_body(r.run))

    def test_a_tombstone_whose_run_has_its_files_is_not_an_orphan(self):
        h, first = self.first_run()
        path = f"{self.store.root}/gc/runs/{first.run}.done"
        self.stub.files[self.rid][path] = json.dumps({"tombstones": {h[:2]: [h]}, "adopted": []}).encode()      # a done body without the mark: a sweep is due
        self.stub.clock += 60
        r = self.hk.report()
        self.assertEqual(r.orphans_adopted, [], "its run has files: not an orphan")
        self.assertEqual(r.adopted, [h], "round 26, ONE: a finished run's leftover is adopted as a dead run's is")
        self.assertEqual(self.tombstones_of(h), [])
        self.assertEqual(self.done_body(r.run)["swept"], True)

    def test_a_named_orphan_is_adopted_then_rescued_by_the_re_read(self):
        h, gone = self.orphan()
        self.writer.write_pending(99, [h], 100)                         # an unexpired pending file names it
        self.stub.clock += 60
        r = self.hk.report()
        self.assertEqual(r.orphans_adopted, [f"{h}.gc-{gone}00"])
        self.assertEqual(r.rescued, [h])
        self.assertEqual(self.names_in(h), [h], "the object is under its own name again")

    def test_a_sweep_runs_once_a_grace(self):
        h, gone = self.orphan()
        self.stub.clock += 60
        first = self.hk.report()
        self.assertEqual(len(first.orphans_adopted), 1)
        h2, gone2 = self.orphan("b.txt", b"beta")                       # a second orphan inside the grace of the sweep
        self.stub.clock += 60
        second = self.hk.report()
        self.assertEqual(second.orphans_adopted, [], "the sweep is not due: a done file within the grace says it swept")
        self.assertEqual(self.tombstones_of(h2), [f"{h2}.gc-{gone2}00"])
        self.stub.clock += hk.GRACE + 100
        third = self.hk.report()
        self.assertEqual(third.orphans_adopted, [f"{h2}.gc-{gone2}00"])

    @limited(20)
    def test_a_sweep_stopped_by_the_limit_is_not_marked_and_the_next_run_finishes_it(self):
        keep = self.work / "keep.txt"
        keep.write_bytes(b"visible")
        self.writer.put([op.FileSpec("keep.txt", keep, 1)])             # the store has a layer: it is an overlay store
        fake = "f" * 16
        for i in range(25):
            sha = f"{i:064x}"
            path = f"{self.store.root}/blobs/{sha[:2]}/{sha}.gc-{fake}"
            self.stub.files[self.rid][path] = f"x{i}".encode()
            self.stub.birth[(self.rid, path)] = 1000
        self.stub.clock += 60
        first = self.hk.report()
        self.assertTrue(first.decided, first.refused)
        self.assertEqual(len(first.orphans_adopted), 20)
        self.assertNotIn("swept", self.done_body(first.run))
        self.stub.clock += 60
        second = self.hk.report()
        self.assertEqual(len(second.orphans_adopted), 5)
        self.assertEqual(self.done_body(second.run)["swept"], True)

    def test_report_only_and_a_run_that_refuses_adopt_nothing(self):
        h, gone = self.orphan()
        self.stub.clock += 2
        self.writer.write_record("setting", {"v": 1, "kind": "setting", "seq": 1, "nonce": "7" * 16, "name": "housekeeping", "value": "report-only", "machine": "m1"})
        r = self.hk.report()
        self.assertEqual(r.orphans_adopted, [])
        self.assertEqual(self.tombstones_of(h), [f"{h}.gc-{gone}00"])


if __name__ == "__main__":
    unittest.main()
