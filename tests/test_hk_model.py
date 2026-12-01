"""The split housekeeper model (tools/hk_model.py: Opus, rounds 25 and 26): two housekeepers, run files, tombstones, adoption.  What the code does today, and ONE (the single rule round 26
proposes: an ``auto`` run adopts the tombstones of dead and finished runs, re-reads, and deletes what no reading names, with the duplicate rule folded in and no grace) are safe; the
hazards are caught.

A blind spot, found when this was folded in: ``LEAK`` cannot see a duplicate tombstone that every later run adopts again and never deletes (the tombstone is always the newest run's),
so ``ONE - dup-own`` reads SAFE.  The duplicate rule stays on the reasoning of round 23 (B5: it stops duplicates pinning run files for ever), not on this model."""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest

_SPEC = importlib.util.spec_from_file_location("hk_model", pathlib.Path(__file__).resolve().parent.parent / "tools" / "hk_model.py")
hk = importlib.util.module_from_spec(_SPEC)
sys.modules["hk_model"] = hk
_SPEC.loader.exec_module(hk)


def kinds(flags, G, tmax, nhk, per_hk):
    _, found, _ = hk.model(flags, G, tmax, 1, nhk, per_hk=per_hk)
    return sorted(found)


class TheHousekeeperModel(unittest.TestCase):
    def test_the_code_today_is_safe_with_one_housekeeper_and_two(self):
        self.assertEqual(kinds(hk.TODAY, 0, 7, 1, 3), [])
        self.assertEqual(kinds(hk.TODAY, 0, 6, 2, 1), [])

    def test_the_one_rule_is_safe_and_leaks_nothing(self):
        self.assertEqual(kinds(hk.ONE, 0, 7, 1, 3), [])
        self.assertEqual(kinds(hk.ONE, 0, 6, 2, 1), [])

    def test_the_one_rule_survives_a_rescue_that_does_not_land(self):
        self.assertEqual(kinds(hk.ONE | {"rescue-may-fail"}, 0, 7, 1, 3), [])

    def test_without_adoption_or_the_duplicate_rule_a_tombstone_outlives_a_later_run(self):
        self.assertEqual(kinds(hk.TODAY | {"no-adopt"}, 0, 7, 1, 3), ["LEAK"])
        self.assertEqual(kinds(hk.B1, 0, 7, 1, 3), ["LEAK"])             # B1 alone: no 3c (the duplicate rule)

    def test_a_run_that_does_not_re_read_loses_the_object(self):
        self.assertEqual(kinds(hk.ONE | {"no-reread"}, 0, 6, 2, 1), ["LOSS"])

    def test_a_reader_that_takes_a_tombstone_for_presence_loses_the_object(self):
        self.assertEqual(kinds(hk.ONE | {"tomb-is-presence"}, 0, 6, 2, 1), ["LOSS"])


if __name__ == "__main__":
    unittest.main()
