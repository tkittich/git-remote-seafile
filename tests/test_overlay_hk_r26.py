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

