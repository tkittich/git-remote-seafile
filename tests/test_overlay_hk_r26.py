"""Round 26 (Opus, BUG 1): a run that finds its own bookkeeping disagreeing renames nothing: an object the view still names must not become a tombstone (repro by Opus, verified red before the fix)."""

from __future__ import annotations

import pathlib
import sys
import unittest  # noqa: F401

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_gc3a import _Auto  # noqa: E402

from git_remote_seafile.blob import overlay as ov  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402


class ADisagreementQuarantinesAnObjectTheViewNames(_Auto):
    def test_an_in_use_candidate_is_not_renamed(self):
        p = self.work / "live.txt"
        p.write_bytes(b"live bytes")
        r = self.writer.put([op.FileSpec("docs/live.txt", p, 1)])
        self.assertTrue(r.stored, r.why)
        h = r.objects[0]
        self.due_time()
        real = ov.Store.keep_set

        def broken(self_, now, *a, **k):                                 # a keep_set defect: the live object is called a candidate
            keep, cand = real(self_, now, *a, **k)
            return set(keep) - {h}, set(cand) | {h}

        ov.Store.keep_set = broken                                       # type: ignore[method-assign]
        try:
            report = self.hk.report()
        finally:
            ov.Store.keep_set = real                                     # type: ignore[method-assign]
        self.assertEqual(report.disagreement, [h], "the cheap check saw it")
        self.assertEqual(report.deleted, [], "and nothing was deleted (the guard on the delete holds)")
        self.assertEqual(self.names_in(h), [h], f"but the view's object was renamed: {self.names_in(h)} (tombstoned={report.tombstoned})")



from git_remote_seafile.blob import overlay_gc as gc  # noqa: E402


class TheOwnDeleteHonoursTheModeAndHasItsOwnLimit(_Auto):
    def test_a_mode_that_lands_between_the_decision_and_the_re_read_is_honoured(self):
        h = self.put_and_delete()
        self.due_time()
        real, landed = gc._settle, []

        def switched(hk_, wanted, run, witness):
            if not landed:
                landed.append(1)
                self.mode("tombstone")                                   # lands after the decision, before the settle root the re-read descends from
            return real(hk_, wanted, run, witness)

        gc._settle = switched                                            # type: ignore[assignment]
        try:
            report = self.hk.report()
        finally:
            gc._settle = real                                            # type: ignore[assignment]
        self.assertEqual(report.deleted, [], "the delete happens in this run, so the setting that landed first counts")
        self.assertEqual(len(self.tombstones_of(h)), 1)


class TheDuplicateRuleIsPartOfTheRunsOwnDelete(_Auto):
    def test_a_put_that_uploads_the_object_again_between_the_rename_and_the_settle_leaves_no_tombstone(self):
        """Round 26, ONE (3c folded into ``_delete_own``): the put found the object absent (a tombstone is not presence) and uploaded it again under its own name; a pending file names
        it.  This run's own tombstone is then a duplicate (the same file id beside it): it goes at once, the bytes stay, and no tombstone waits for a later run."""
        h = self.put_and_delete()
        self.due_time()
        data = (self.work / "a.txt").read_bytes()
        client = self.hk.client
        real = client.rename_entry_result
        landed = []

        def renamed_then_reuploaded(repo_id, path, new_name):
            out = real(repo_id, path, new_name)
            if not landed and path.endswith("/" + h):
                landed.append(1)
                self.stub.files[self.rid][self.blob(h)] = data                  # the put's upload lands under the object's own name
                self.writer.write_pending(99, [h], 100)                         # and its pending file names it: the keep set holds it
            return out

        client.rename_entry_result = renamed_then_reuploaded                    # type: ignore[method-assign]
        try:
            report = self.hk.report()
        finally:
            client.rename_entry_result = real                                   # type: ignore[method-assign]
        self.assertTrue(landed, "the drill ran")
        self.assertEqual(self.tombstones_of(h), [], (report.deleted, report.notes))
        self.assertEqual(self.names_in(h), [h])
        self.assertEqual(self.stub.files[self.rid][self.blob(h)], data)


class TheTrashIsTheSafetyNet(_Auto):
    def test_a_library_whose_trash_does_not_answer_frees_nothing_and_renames_nothing(self):
        """Round 26 (Opus, D12): the delete of a tombstone is safe because the library's trash holds it; with no answer from the trash route the run is blocked, like a history that is too short."""
        h = self.put_and_delete()
        self.due_time()
        self.stub.faults["trash"] = "unanswered"
        report = self.hk.report()
        self.assertTrue(report.blocked)
        self.assertTrue(any("the library's trash did not answer" in n for n in report.notes), report.notes)
        self.assertEqual((report.tombstoned, report.deleted), ([], []))
        self.assertEqual(self.names_in(h), [h])
        self.stub.faults.pop("trash")
        again = self.hk.report()
        self.assertEqual(again.deleted, [f"{h}.gc-{again.run}00"], "when the trash answers again the same run frees it")

    def test_report_only_does_not_ask_the_trash(self):
        self.mode("report-only")
        self.put_and_delete()
        self.due_time()
        self.stub.faults["trash"] = "unanswered"
        report = self.hk.report()
        self.assertFalse(report.blocked, report.notes)


class TwoTombstonesOfOneObjectAreBothDeleted(_Auto):
    def test_a_dead_runs_tombstone_and_a_reuploaded_object_leave_nothing_behind(self):
        """Round 27 (Opus, finding 1.1): a run died after renaming h (``h.gc-DEAD``); a put then uploaded h again (a tombstone is not presence) and h is due again.  The next auto run adopts the
        dead tombstone and renames h: the second lands as ``h (1).gc-RUN``.  The run used to delete the first name only, and the second was neither deleted nor in its done body."""
        from git_remote_seafile.blob import overlay as ov
        h = self.put_and_delete()
        self.due_time()
        dead = "d" * 16
        root = self.store.root
        self.stub.files[self.rid][f"{root}/gc/runs/{dead}.json"] = b'{"run":"dddddddddddddddd","due":[],"mode":"auto"}'
        self.stub.files[self.rid][self.blob(h) + f".gc-{dead}"] = self.stub.files[self.rid][self.blob(h)]
        self.stub.birth[(self.rid, f"{root}/gc/runs/{dead}.json")] = 1000
        self.stub.birth[(self.rid, self.blob(h) + f".gc-{dead}")] = 1000
        self.stub.clock += gc.BUDGET + ov.DRIFT + 10
        report = self.hk.report()
        self.assertEqual(len(report.deleted), 2, (report.deleted, report.notes))
        self.assertEqual(self.names_in(h), [], "no tombstone of the object is left, listed or not")


class AFinishedRunWhoseBodyCannotBeReadIsAdopted(_Auto):
    def test_its_tombstones_are_adopted_deleted_and_its_files_removed(self):
        """Round 27 (Opus, finding 1.2): the done body is unreadable (a cut upload, a format this version does not read): the run's tombstones were never adopted, never deleted, and every
        later run listed all 256 folders for ever."""
        h, first = self.first_run()
        self.stub.files[self.rid][f"{self.store.root}/gc/runs/{first.run}.done"] = b"\x00junk"
        if self.hk.writer.cache is not None:
            self.hk.writer.cache = None
        second = self.hk.report()
        self.assertEqual(second.adopted, [h], (second.notes, second.refused))
        self.assertEqual(self.tombstones_of(h), [])
        self.assertEqual(second.removed_runs, [first.run])
        third = self.hk.report()
        self.assertEqual((third.adopted, third.deleted), ([], []))


class TheServersTimeIsNotTheNewestRecord(_Auto):
    def history(self, time_: object) -> None:
        real = self.store.client._json_or_none

        def answer(path: str, **_kw):
            if "/history/" in path:
                return {"data": [{"commit_id": "c" * 40, "description": "Reverted library to status at 2026-12-01 05:47:00.", "time": time_}, {"commit_id": "b" * 40, "description": 'Added "x".', "time": 1}], "more": False}
            return real(path)

        self.store.client._json_or_none = answer                                      # type: ignore[method-assign]

    def test_a_library_restore_stops_blocking_when_the_run_is_a_week_past_it_on_a_quiet_store(self):
        """Round 27 (Gemini 6.3): "recent" was measured from the newest record, which never moves on a store nobody writes to: a restore blocked ``auto`` for ever."""
        from git_remote_seafile.blob import overlay as ov
        h = self.put_and_delete()
        self.due_time()
        newest = max(x.mtime for x in (*self.writer.read_store().layers, *self.writer.read_store().deletes))
        self.history(newest - 100)
        first = self.hk.report()
        self.assertTrue(first.blocked, "inside the week: blocked")
        self.stub.clock += 8 * 86400 + ov.DRIFT                                       # eight days later, and nobody wrote anything
        second = self.hk.report()
        self.assertFalse(second.blocked, second.notes)
        self.assertEqual(second.deleted, [f"{h}.gc-{second.run}00"])
