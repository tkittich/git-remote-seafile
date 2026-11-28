"""The pending file and ``undo``, checked over every interleaving (tools/pending_model.py; BLOB_FOR_A_PERSON.md draft 8, sections 4 and 7).

What these tests pin:

* with the draft's rules on, no interleaving of a put (with a renewal, an expiry, an unreadable pending file), the person's delete and
  undo, and the housekeepers loses an object that the view still names;
* each rule that matters has an ablation that *does* lose (a deadline judged by the client's own clock, a renewal trusted after the
  old pending file expired, an undo that checks and then stalls, an undo judged by a slow clock);
* one thing the model does NOT yet show is stated: rule 6's re-read of ``pending/`` and the delete records stays SAFE when removed, so
  the model cannot tell whether the re-read is needed (round 12, Opus).  When a model that finds it is built, that test flips and must be
  changed to demand LOSS.  The two halves of the draft (one housekeeper with undo as a put; two housekeepers with plain undo) are
  checked apart because together they pass the 4M-state cap at the sizes tried (UNFINISHED is not SAFE).

``PENDING_MODEL_DEEP=1`` runs the larger searches (TMAX 5; a few minutes).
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


def run(flags, scn, tmax):
    old, pm.TMAX = pm.TMAX, tmax
    try:
        return pm.search(frozenset(flags), scn)
    finally:
        pm.TMAX = old


class TheDraftsRules(unittest.TestCase):
    def test_one_housekeeper_and_undo_as_a_put_loses_nothing(self):
        for scn in ("old", "new"):
            with self.subTest(scn):
                states, trail = run({"undo-pend"}, scn, 5 if DEEP else 4)
                self.assertIsNone(trail, trail)
                self.assertGreater(states, 10000, "the search is not exploring")

    def test_two_housekeepers_and_plain_undo_lose_nothing(self):
        for scn in ("old", "new"):
            with self.subTest(scn):
                states, trail = run({"two-hk"}, scn, 4 if DEEP else 3)
                self.assertIsNone(trail, trail)
                self.assertGreater(states, 1000, "the search is not exploring")


class EachRuleHasAnAblationThatLoses(unittest.TestCase):
    def test_every_ablation_loses_in_some_scenario(self):
        for name, flags in pm.ABLATIONS.items():
            with self.subTest(name):
                results = [run(flags, scn, 4) for scn in ("old", "new")]
                lost = [trail for _, trail in results if trail is not None and not trail[0].startswith("UNFINISHED")]
                self.assertTrue(lost, f"removing '{name}' loses nothing: the model cannot see the rule")


class WhatTheModelDoesNotShowYet(unittest.TestCase):
    def test_rule_6s_reread_is_not_yet_shown_to_be_needed(self):
        # Known gap (round 12, Opus): with the re-read left out the model is still SAFE.  The draft keeps the rule (0.11's tombstone,
        # re-read, delete shape; DESIGN 3.3) and Gemini's model reads pending/ before layers/; a model that finds the loss replaces this.
        for scn in ("old", "new"):
            with self.subTest(scn):
                _, trail = run({"undo-pend", "no-reread"}, scn, 4)
                self.assertIsNone(trail, "the model now shows the re-read is needed: demand LOSS here and keep the rule")


if __name__ == "__main__":
    unittest.main()
