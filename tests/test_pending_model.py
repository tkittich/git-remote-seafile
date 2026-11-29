"""The pending file, ``undo`` and housekeeping, checked over every interleaving (tools/pending_model.py; BLOB_FOR_A_PERSON.md draft 10, sections 4 and 7).

What these tests pin:

* with the draft's rules on, in the **real order of the constants** (expiry < grace < wait), with every check split from the write it guards, no
  interleaving loses an object that a reading can still return (LOSS), frees one inside an `undo`'s promise (EARLY), reports "stored" for a put
  whose layer does not count (SILENT) or "back" for an undo whose delete still applies (USILENT);
* the final configuration is **not vacuous**: in "old" the object can be gone (a state count is not a vacuity check: round 14, Opus and Gemini);
* each rule is an **ablation pair**: the smallest configuration that holds the rule is SAFE, the same without it loses.  The rules: a layer
  counts only if listed in time; `undo` is a write-once record; the keep set holds a deleted layer's objects until `free-after`; the read order
  *together with* no re-read; the read-back of the pending file, of the layer and of the undo record with a lost write; the renewal lapse rule;
  a housekeeper's now is a listed time (never a clock of its own);
* three things are **not** rules: the read order and the re-read are each enough alone (round 13 E5), a put's own clock does not matter once
  the layer's listed time judges, and the grace has no safety role in a fresh-listing world (`G = 0` and `G < E` are SAFE; with tombstones told
  apart by identity, which `G = 0` with two housekeepers needs: GLM, round 14);
* the constants are not equal: equal constants hide the keep-set rule, and a test fails if they are.

``PENDING_MODEL_DEEP=1`` runs everything (about 6 minutes: the pair of housekeepers, the scenario with R written before t=0, the pairs that need
TMAX 4 and 5, and the final configuration with each of two rules taken out); the default run is the part that finishes in about 30 seconds.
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
    def test_the_final_configuration_is_safe_and_not_vacuous(self):
        for name, (flags, tmax, scns) in pm.FINAL.items():
            for scn in scns:
                if not DEEP and ("two-hk" in flags or scn != "old"):
                    continue
                with self.subTest(name, scn=scn):
                    st = {}
                    states, found = pm.run(flags, scn, tmax, stats=st)
                    self.assertEqual(found, {}, found)
                    self.assertGreater(states, 50000, "the search is not exploring")
                    if scn == "old":
                        self.assertGreater(st["gone"], 0, "h is never gone: the final run is vacuous for every rule that frees")

    def test_a_run_in_new_cannot_free_anything_so_it_is_not_a_final_run(self):
        # round 14 E1: nothing can be freed before t=5 when R is written at t>=0, so "new" at a short TMAX proves nothing about undo or the keep set
        st = {}
        pm.run(pm.F10, "new", 3, stats=st)
        self.assertEqual(st["gone"], 0)

    @unittest.skipUnless(DEEP, "set PENDING_MODEL_DEEP=1 (about a minute each)")
    def test_taking_either_rule_out_of_the_final_loses_where_it_can_fail(self):
        # R written before t=0 (r1), TMAX 4: Opus's numbers (round 14): SAFE with every rule; LOSS without the undo record, EARLY without the keep set
        for rule in ("undo-record", "keep-deleted"):
            with self.subTest(rule):
                _, found = pm.run(pm.F10 - {rule}, "r1", 4)
                self.assertTrue(lost(found), f"removing '{rule}' from the final configuration loses nothing at r1, TMAX 4")

    @unittest.skipUnless(DEEP, "set PENDING_MODEL_DEEP=1 (about a minute)")
    def test_g0_with_two_housekeepers_is_safe_once_tombstones_have_an_identity(self):
        # DeepSeek and Gemini (round 14) read a loss here as round 13 being wrong; GLM showed it was the model telling tombstones apart by second
        flags = (pm.F10 - {"split-read"}) | {"two-hk"}
        _, found = pm.run(flags, "old", 3, consts=(1, 0, 3))
        self.assertEqual(lost(found), set(), found)


class EachRuleIsAnAblationPair(unittest.TestCase):
    def test_with_the_rule_safe_and_without_it_loses(self):
        for name, (with_, without, scns, tmax) in pm.ABLATIONS.items():
            for scn in scns:
                if tmax >= 4 and not DEEP:
                    continue
                with self.subTest(name, scn=scn):
                    _, f1 = pm.run(with_, scn, tmax)
                    self.assertEqual(f1, {}, f"with the rule '{name}' the base config is not SAFE: {f1}")
                    _, f2 = pm.run(without, scn, tmax)
                    self.assertTrue(lost(f2), f"removing '{name}' loses nothing: the model cannot see the rule")

    def test_every_flag_a_pair_uses_is_documented(self):
        doc = pm.__doc__
        used = set().union(*[w | wo for w, wo, _, _ in pm.ABLATIONS.values()], pm.F10, *pm.SAFE_ALONE.values())
        self.assertEqual([f for f in sorted(used) if f"  {f} " not in doc and f"  {f}," not in doc and f", {f}" not in doc], [])


class NotRules(unittest.TestCase):
    def test_the_read_order_and_the_reread_are_each_enough_alone(self):
        # round 13 E5: the re-read cannot go red by itself; it matters only when the read is split and layers/ comes first, and then either
        # the order or the re-read is enough.  The pair ablation above is the check; these stay SAFE.
        for name, flags in pm.SAFE_ALONE.items():
            for scn in (("old", "new") if DEEP else ("old",)):
                with self.subTest(name, scn=scn):
                    _, found = pm.run(flags, scn, 3)
                    self.assertEqual(found, {}, found)

    def test_a_counted_layer_can_name_an_object_that_is_only_in_a_tombstone(self):
        # round 14 (GLM E2): the state exists whatever the rescue rule (a window between the tombstone and the re-read, as in 0.11); the rule
        # "rename back at once, whatever the age" shortens how long it lasts, which is a liveness property this model cannot measure.  The count
        # is information (like `hidden` in the view model); this test says the state is real, so that the rule is not mistaken for a safety rule.
        for flags in (pm.F10, pm.F10 - {"rescue-now"}):
            st = {}
            pm.run(flags, "old", 3, stats=st)
            self.assertGreater(st["unavailable"], 0)


if __name__ == "__main__":
    unittest.main()
