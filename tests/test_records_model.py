"""Two delete records of one path, `undo PATH`, and the keep set over entries (tools/records_model.py; BLOB_FOR_A_PERSON.md draft 10, sections 3, 4(5), 7).

What these tests pin (round 14: Opus E3 and E8, Gemini E10 and E11, DeepSeek E3):

* with draft 9's undo rule ("cancel the unexpired records") a path whose older record has expired is not brought back although `undo` says done
  (HOLLOW), with either reading of the keep set;
* with draft 10's rule (a path's undo date is the earliest `free-after` among the records that hide it; `undo` cancels every record naming the
  path until then) nothing is lost, freed early or hollow, with either reading of the keep set;
* the keep set's "minus" is taken over entries, not objects: with one object under two names, "minus over objects" frees what the other name holds.
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest

_PATH = pathlib.Path(__file__).resolve().parent.parent / "tools" / "records_model.py"
_SPEC = importlib.util.spec_from_file_location("records_model", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
rm = importlib.util.module_from_spec(_SPEC)
sys.modules["records_model"] = rm
_SPEC.loader.exec_module(rm)


class TwoDeleteRecords(unittest.TestCase):
    def test_the_draft_9_undo_rule_is_hollow(self):
        for keep in ("lit", "all"):
            with self.subTest(keep):
                bad = rm.run(keep, "own")
                self.assertIn("HOLLOW", bad)
                self.assertGreater(bad["_nodes"], 1000, "the search is not exploring")

    def test_the_earliest_free_after_rule_is_safe(self):
        for keep in ("lit", "all"):
            with self.subTest(keep):
                bad = rm.run(keep, "min")
                bad.pop("_nodes")
                self.assertEqual(bad, {}, bad)


class TheKeepSetIsOverEntries(unittest.TestCase):
    def test_minus_over_objects_frees_what_the_other_name_holds(self):
        r = rm.dedup()
        self.assertEqual(r["minus over objects"], ["h"])
        self.assertEqual(r["minus over entries"], [])


if __name__ == "__main__":
    unittest.main()
