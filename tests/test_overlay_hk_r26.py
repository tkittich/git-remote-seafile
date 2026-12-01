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

        def switched(hk_, wanted, run):
            if not landed:
                landed.append(1)
                self.mode("tombstone")                                   # lands after the decision, before the settle root the re-read descends from
            return real(hk_, wanted, run)

        gc._settle = switched                                            # type: ignore[assignment]
        try:
            report = self.hk.report()
        finally:
            gc._settle = real                                            # type: ignore[assignment]
        self.assertEqual(report.deleted, [], "the delete happens in this run, so the setting that landed first counts")
        self.assertEqual(len(self.tombstones_of(h)), 1)

    def test_the_old_tombstones_a_run_deletes_do_not_use_up_its_own_limit(self):
        old, first = self.first_run("old.txt", b"old bytes")             # a leftover of a tombstone-mode run
        new = self.put_and_delete("new.txt", b"new bytes")
        self.due_time()
        self.after_a_grace()
        real = gc.BATCH_OBJECTS
        gc.BATCH_OBJECTS = 1
        try:
            report = self.hk.report()
        finally:
            gc.BATCH_OBJECTS = real
        self.assertIn(f"{old}.gc-{first.run}", report.deleted, "the old leftover goes (slice 3a)")
        self.assertEqual(self.tombstones_of(new), [], f"and this run's own tombstone is deleted too, not left for a week (deleted={report.deleted})")
