"""Two machines claiming ``seq`` at once, and "already there" with a put in flight (tools/claims_model.py; BLOB_FOR_A_PERSON.md draft 9, section 5).

What these tests pin (round 13: Opus E3 and E6, Gemini E4; the one-machine view model could not express either):

* draft 8's rule (no re-claim) breaks ``--at ID``: two long puts whose claims overlap change what an id means after the fact;
* draft 9's rule (the witness shows the put every file at or above its own ``seq`` that it did not see, and it claims again) does not;
* decision D7's alternative, parent links like git, does not either (the maintainer decides between them);
* "already there" without a guard shows the wrong content when a put is in flight; the guard (no pending file listed) fixes it.
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest

_PATH = pathlib.Path(__file__).resolve().parent.parent / "tools" / "claims_model.py"
_SPEC = importlib.util.spec_from_file_location("claims_model", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
cm = importlib.util.module_from_spec(_SPEC)
sys.modules["claims_model"] = cm
_SPEC.loader.exec_module(cm)


class TwoMachines(unittest.TestCase):
    def test_draft8_breaks_at_id(self):
        bad, pairs = cm.claims("draft8")
        self.assertIn("atid", bad)
        self.assertGreater(pairs, 1000, "the search is not exploring")

    def test_reclaiming_the_first_seq_keeps_at_id_fixed(self):
        bad, pairs = cm.claims("reclaim")
        self.assertEqual(bad, {})
        self.assertGreater(pairs, 10000)

    def test_parent_links_keep_at_id_fixed_too(self):
        bad, _ = cm.claims("parents")
        self.assertEqual(bad, {})


class AlreadyThere(unittest.TestCase):
    def test_without_a_guard_a_put_in_flight_wins(self):
        wrong = cm.already_there("rule6", 5)
        self.assertTrue(wrong)
        trail, got, want = min(wrong, key=lambda b: len(b[0]))
        self.assertEqual((got, want), ("B", "A"))      # the person's last put was A, the view shows B

    def test_the_guard_and_always_writing_are_both_right(self):
        self.assertEqual(cm.already_there("guarded", 5), [])
        self.assertEqual(cm.already_there("write", 5), [])


if __name__ == "__main__":
    unittest.main()
