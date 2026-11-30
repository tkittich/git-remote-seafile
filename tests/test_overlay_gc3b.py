"""Housekeeping slice 3b (git_remote_seafile/blob/overlay_gc.py ``_delete_old`` tail and ``_delete_expired_pending``; DESIGN_REVIEW_TRIAGE_R18.md D38): remove the two files of a finished run once a
full inventory shows no ``*.gc-<run>`` left, and delete the pending files of puts that ended a grace ago.  Run with ``unittest``, not pytest."""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_gc3a import _Auto  # noqa: E402

from git_remote_seafile.blob import overlay_gc as gc  # noqa: E402
from git_remote_seafile.blob import overlay_hk as hk  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402
from git_remote_seafile.blob import runs  # noqa: E402


class TheRunFiles(_Auto):
    def run_files(self, run: str) -> "list[str]":
        prefix = f"{self.store.root}/gc/runs/"
        return sorted(k[len(prefix):] for k in self.stub.files[self.rid] if k.startswith(prefix + run))

    def test_a_finished_run_whose_tombstones_are_all_deleted_loses_its_two_files(self):
        h, first = self.first_run()
        self.assertEqual(self.run_files(first.run), [f"{first.run}.done", f"{first.run}.json"])
        self.after_a_grace()
        second = self.hk.report()
        self.assertEqual(second.deleted, [f"{h}.gc-{first.run}"])
        self.assertEqual(second.removed_runs, [first.run])
        self.assertEqual(self.run_files(first.run), [])

    def test_the_own_run_and_a_run_inside_its_grace_keep_their_files(self):
        h, first = self.first_run()
        self.stub.clock += hk.GRACE - 100
        second = self.hk.report()
        self.assertEqual(second.removed_runs, [])
        self.assertEqual(len(self.run_files(first.run)), 2)
        self.assertEqual(len(self.run_files(second.run)), 2)

    def test_a_run_that_still_has_a_tombstone_keeps_its_files(self):
        h, first = self.first_run()
        self.after_a_grace()
        again = self.work / "again.txt"
        again.write_bytes(b"alpha")
        self.writer.put([op.FileSpec("docs/again.txt", again, 1)])      # a reading names the object again: the audit leaves the tombstone
        second = self.hk.report()
        self.assertEqual((second.deleted, second.removed_runs), ([], []))
        self.assertEqual(len(self.run_files(first.run)), 2)

    def test_a_pass_stopped_by_the_limit_removes_no_run_file(self):
        for i in range(3):
            self.put_and_delete(f"g{i}.txt", f"data {i}".encode())
        self.due_time()
        first = self.hk.report()
        self.after_a_grace()
        real = gc.BATCH_BYTES
        gc.BATCH_BYTES = 6
        try:
            second = self.hk.report()
        finally:
            gc.BATCH_BYTES = real
        self.assertEqual(len(second.deleted), 1)
        self.assertEqual(second.removed_runs, [])
        self.assertEqual(len(self.run_files(first.run)), 2)
        third = self.hk.report()                                         # the next runs finish the batch and then the run's files go
        fourth = self.hk.report()
        self.assertIn(first.run, third.removed_runs + fourth.removed_runs)
        self.assertEqual(self.run_files(first.run), [])

    def test_a_failed_delete_leaves_the_files(self):
        h, first = self.first_run()
        self.after_a_grace()
        real = self.hk.client.delete_file_checked
        from git_remote_seafile.client import SeafileAPIError

        def failing(repo, path, *a, **k):
            if ".gc-" in path.rsplit("/", 1)[1]:
                raise SeafileAPIError("down")
            return real(repo, path, *a, **k)

        self.hk.client.delete_file_checked = failing                      # type: ignore[method-assign]
        second = self.hk.report()
        self.assertEqual((second.deleted, second.removed_runs), ([], []))
        self.assertEqual(len(self.run_files(first.run)), 2)

    def test_the_two_files_go_the_done_file_first(self):
        h, first = self.first_run()
        self.after_a_grace()
        order = []
        real = self.hk.client.delete_file_checked

        def watching(repo, path, *a, **k):
            order.append(path.rsplit("/", 1)[1])
            return real(repo, path, *a, **k)

        self.hk.client.delete_file_checked = watching                     # type: ignore[method-assign]
        self.hk.report()
        mine = [n for n in order if n.startswith(first.run)]
        self.assertEqual(mine, [f"{first.run}.done", f"{first.run}.json"])


class TheExpiredPendingFiles(_Auto):
    def pending_names(self) -> "list[str]":
        prefix = f"{self.store.root}/pending/"
        return sorted(k[len(prefix):] for k in self.stub.files[self.rid] if k.startswith(prefix))

    def dead_put(self) -> None:
        self.writer.write_pending(99, ["c" * 64], 100)                    # a put that never finished: ttl 100 from the listed time

    def test_a_pending_file_past_expiry_drift_and_grace_is_deleted_by_name(self):
        self.dead_put()
        self.assertEqual(len(self.pending_names()), 1)
        self.stub.clock += 100 + hk.ov.DRIFT + hk.GRACE + 10
        report = self.hk.report()
        self.assertTrue(report.decided, report.refused)
        self.assertEqual(len(report.pending_deleted), 1)
        self.assertEqual(self.pending_names(), [])

    def test_before_the_grace_it_stays_and_an_unexpired_one_is_never_touched(self):
        self.dead_put()
        self.stub.clock += 100 + hk.ov.DRIFT + 10                         # expired, the grace not yet over
        self.assertEqual(self.hk.report().pending_deleted, [])
        self.assertEqual(len(self.pending_names()), 1)

    def test_an_undo_pending_file_and_other_modes_are_left(self):
        self.writer.write_pending(98, ["d" * 64], 100, kind="undo")
        self.stub.clock += 100 + hk.ov.DRIFT + hk.GRACE + 10
        self.assertEqual(self.hk.report().pending_deleted, [])
        self.assertEqual(len(self.pending_names()), 1)

    def test_a_tombstone_mode_run_deletes_nothing(self):
        self.stub.clock += 2
        self.writer.write_record("setting", {"v": 1, "kind": "setting", "nonce": "8" * 16, "name": "housekeeping", "value": "tombstone", "machine": "m1"})
        self.dead_put()
        self.stub.clock += 100 + hk.ov.DRIFT + hk.GRACE + 10
        self.assertEqual(self.hk.report().pending_deleted, [])
        self.assertEqual(len(self.pending_names()), 1)

    def test_at_most_twenty_a_run(self):
        for i in range(25):
            self.writer.write_pending(100 + i, [f"{i:064x}"], 100)
        self.stub.clock += 100 + hk.ov.DRIFT + hk.GRACE + 10
        self.assertEqual(len(self.hk.report().pending_deleted), gc.BATCH_OBJECTS)
        self.assertEqual(len(self.pending_names()), 5)


class TheRound23Fixes(_Auto):
    """Opus, round 23 (F-A, F-B): a leaked tombstone is one no run's files or done body lists any more."""

    def test_a_lost_adoption_rename_does_not_close_the_dead_run(self):
        h = self.put_and_delete()
        self.due_time()
        dead = "d" * 16
        root = self.store.root
        self.stub.files[self.rid][f"{root}/gc/runs/{dead}.json"] = b'{"run":"dddddddddddddddd","due":[],"mode":"auto"}'
        self.stub.files[self.rid][self.blob(h) + f".gc-{dead}"] = self.stub.files[self.rid].pop(self.blob(h))
        self.stub.birth[(self.rid, f"{root}/gc/runs/{dead}.json")] = 1000
        self.stub.birth[(self.rid, self.blob(h) + f".gc-{dead}")] = 1000
        self.after_a_grace()
        self.stub.faults["rename_lost"] = f".gc-{dead}"                  # the adoption rename is answered and moves nothing, once
        r = self.hk.report()
        self.assertEqual(self.names_in(h), [f"{h}.gc-{dead}"], "setup: the rename did not land")
        self.assertIn(dead, runs.runs(self.store), "the dead run's files stay while its tombstone is under its suffix")
        self.after_a_grace()
        r2 = self.hk.report()                                           # a later run adopts it again
        self.assertEqual(r2.adopted, [h], (r.notes, r2.notes))
        self.assertNotIn(dead, runs.runs(self.store))

    def test_a_folder_listing_that_disagrees_with_its_parent_is_not_whole(self):
        h = self.put_and_delete()
        self.due_time()
        before = self.stub.snapshot()                                   # the fan-out folder as it was before the tombstone existed
        first = self.hk.report()
        self.assertEqual(first.tombstoned, [h])
        self.after_a_grace()
        folder = f"{self.store.root}/blobs/{h[:2]}"
        window = {"on": False}
        self.stub.lagging_replica(before, lambda p, actor: window["on"] and p == folder)
        real = gc._delete_old

        def wrapped(*a, **k):                                           # the lag sits on the delete pass's inventory of this one folder
            window["on"] = True
            try:
                return real(*a, **k)
            finally:
                window["on"] = False

        gc._delete_old = wrapped
        try:
            second = self.hk.report()
        finally:
            gc._delete_old = real
            self.stub.lag.clear()
        self.assertNotIn(first.run, second.removed_runs)
        self.assertIn(first.run, runs.runs(self.store))


if __name__ == "__main__":
    unittest.main()
