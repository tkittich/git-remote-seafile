"""The two-object, two-path pending model (tools/pending_model2.py, GLM-5.4's port; DESIGN_REVIEW_TRIAGE_R16.md J32)."""

from __future__ import annotations

import importlib.util
import os
import pathlib
import sys
import unittest

_SPEC = importlib.util.spec_from_file_location("pending_model2", pathlib.Path(__file__).resolve().parent.parent / "tools" / "pending_model2.py")
pm2 = importlib.util.module_from_spec(_SPEC)
sys.modules["pending_model2"] = pm2
_SPEC.loader.exec_module(pm2)

DEEP = bool(os.environ.get("PENDING_MODEL_DEEP"))
ALL = frozenset(pm2.FINAL)
ONE = ALL - {"two-objects", "second-path", "late-undo"}


def lost(found):
    return {k for k in found if k != "UNFINISHED"}


class ThePortAgreesWithTheOneObjectModel(unittest.TestCase):
    def test_one_object_the_final_is_safe_and_not_vacuous_and_two_rules_still_lose(self):
        st: dict = {}
        _, f = pm2.run(ONE, "old", 3, stats=st, reduce=True)
        self.assertEqual(f, {})
        self.assertEqual(st["gone"], 110)                       # the one-object model's own count
        self.assertIn("SILENT", lost(pm2.run(ONE - {"layer-rb"}, "old", 3, reduce=True)[1]))

    def test_one_object_with_a_late_undo_loses_without_the_undo_pending_file(self):
        self.assertEqual(pm2.run(ONE | {"late-undo"}, "r1", 3, reduce=True)[1], {})
        self.assertIn("LOSS", lost(pm2.run((ONE | {"late-undo"}) - {"undo-pend"}, "r1", 3, reduce=True)[1]))


class TwoObjectsTwoPaths(unittest.TestCase):
    def test_the_final_is_safe_and_not_vacuous(self):
        st: dict = {}
        _, f = pm2.run(ALL, "old", 3, stats=st, reduce=True)
        self.assertEqual(f, {})
        self.assertGreater(st["gone"], 0)

    def test_taking_per_entry_out_loses_and_taking_undo_pend_out_loses(self):
        self.assertIn("LOSS", lost(pm2.run(ALL - {"per-entry"}, "old", 3, reduce=True)[1]))
        self.assertIn("LOSS", lost(pm2.run(ALL - {"undo-pend"}, "r1", 3, reduce=True)[1]))

    @unittest.skipUnless(DEEP, "about a minute: PENDING_MODEL_DEEP=1")
    def test_the_final_in_r1_is_safe_and_entry_level_is_a_rule(self):
        st: dict = {}
        _, f = pm2.run(ALL, "r1", 3, stats=st, reduce=True)
        self.assertEqual(f, {})
        self.assertGreater(st["gone"], 10000)
        self.assertIn("LOSS", lost(pm2.run(ALL - {"entry-level"}, "r1", 3, reduce=True)[1]))


if __name__ == "__main__":
    unittest.main()
