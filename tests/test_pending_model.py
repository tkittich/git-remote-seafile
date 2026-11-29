"""The pending file, ``undo`` and housekeeping, checked over every interleaving (tools/pending_model.py; BLOB_FOR_A_PERSON.md draft 9, sections 4 and 7).

What these tests pin:

* with the draft's rules on, in the **real order of the constants** (expiry < grace < wait), with every check split from the write it guards, no
  interleaving loses an object that a reading can still return (LOSS) or frees one inside an `undo`'s promise (EARLY);
* each rule is an **ablation pair**: the smallest configuration that holds the rule is SAFE, the same without it loses.  The rules: a layer
  counts only if listed in time; `undo` is a write-once record; the keep set holds a deleted layer's objects until `free-after`; the read order
  *together with* no re-read; the read-back of the pending file with a lost write; the renewal lapse rule;
* two things are **not** rules: the read order and the re-read are each enough alone (round 13 E5), and a put's own clock does not matter once
  the layer's listed time judges (it stays SAFE);
* the constants are not equal: equal constants hide the keep-set rule (round 13: Opus E4, DeepSeek E1, Gemini E2), and a test fails if they are.

``PENDING_MODEL_DEEP=1`` runs everything (about 2 minutes: the pair of housekeepers, the scenarios with a delete in flight, and the two ablations that need TMAX 5);
the default run is the part that finishes in about 15 seconds.
"""

from __future__ import annotations

import importlib.util
import os
import pathlib
import sys
import unittest

_PATH = pathlib.Path(__file__).resolve().parent.parent / "tools" / "pending_model.py"
_SPEC = importlib.util.spec_from_file_location("pending_model", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
pm = importlib.util.module_from_spec(_SPEC)
sys.modules["pending_model"] = pm
_SPEC.loader.exec_module(pm)

DEEP = os.environ.get("PENDING_MODEL_DEEP") == "1"


def lost(found):
    return {k for k in found if k != "UNFINISHED"}


class TheConstants(unittest.TestCase):
    def test_they_are_in_the_real_order_and_not_equal(self):
        self.assertLess(pm.E, pm.G)
        self.assertLess(pm.G, pm.WAIT)

    def test_equal_constants_hide_the_keep_set_rule(self):
        # the reason for the test above: with expiry = grace = wait the model is SAFE without the rule, for a reason the design does not have
        flags = frozenset({"undo-pend", "undo-server"})
        _, found = pm.run(flags, "new", 4, consts=(2, 2, 2))
        self.assertEqual(lost(found), set(), "equal constants no longer hide the rule: update this test")
        _, found = pm.run(flags, "new", 4, consts=(1, 2, 3))
        self.assertIn("EARLY", found)


class TheDraftsRules(unittest.TestCase):
    def test_every_final_configuration_is_safe(self):
        for name, (flags, tmax) in pm.FINAL.items():
            for scn in (pm.SCENARIOS if DEEP else ("old",)):
                if not DEEP and "two-hk" in flags:
                    continue
                with self.subTest(name, scn=scn):
                    states, found = pm.run(flags, scn, tmax + (1 if DEEP and "two-hk" not in flags else 0))
                    self.assertEqual(found, {}, found)
                    self.assertGreater(states, 50000, "the search is not exploring")


class EachRuleIsAnAblationPair(unittest.TestCase):
    def test_with_the_rule_safe_and_without_it_loses(self):
        for name, (with_, without, scns, tmax) in pm.ABLATIONS.items():
            for scn in scns:
                if tmax >= 5 and not DEEP:
                    continue
                with self.subTest(name, scn=scn):
                    _, f1 = pm.run(with_, scn, tmax)
                    self.assertEqual(f1, {}, f"with the rule '{name}' the base config is not SAFE: {f1}")
                    _, f2 = pm.run(without, scn, tmax)
                    self.assertTrue(lost(f2), f"removing '{name}' loses nothing: the model cannot see the rule")


class NotRules(unittest.TestCase):
    def test_the_read_order_and_the_reread_are_each_enough_alone(self):
        # round 13 E5: the re-read cannot go red by itself; it matters only when the read is split and layers/ comes first, and then either
        # the order or the re-read is enough.  The pair ablation above is the check; these two stay SAFE.
        for name, flags in pm.SAFE_ALONE.items():
            for scn in (pm.SCENARIOS if DEEP else ("old",)):
                with self.subTest(name, scn=scn):
                    _, found = pm.run(flags, scn, 3)
                    self.assertEqual(found, {}, found)


if __name__ == "__main__":
    unittest.main()
