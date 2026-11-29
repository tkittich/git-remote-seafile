"""The long put and the per-entry window in the records model (tools/records_long_model.py: GLM-5.4's two-step put, round 17; the undo's re-list is Gemini's loss, D29)."""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest

_SPEC = importlib.util.spec_from_file_location("records_long_model", pathlib.Path(__file__).resolve().parent.parent / "tools" / "records_long_model.py")
rl = importlib.util.module_from_spec(_SPEC)
sys.modules["records_long_model"] = rl
_SPEC.loader.exec_module(rl)

LONG_PUT = ("put1:x", "dA:x", "uA:x", "put2:x")
UNDER_FOLDER = ("put1:x", "dB:d", "put2:x", "uA:d")
NESTED = ("dA:d", "dA:x", "uB:d", "put1:x", "put2:x")


def kinds(cmds, window, relist):
    return set(rl.run("never", "exact", "anc", cmds, "entry", window, relist)[1])


class TheWindowIsTheEntrys(unittest.TestCase):
    def test_counting_from_the_record_alone_gives_a_put_that_lands_hidden_no_undo_window(self):
        for cmds in (LONG_PUT, UNDER_FOLDER):
            with self.subTest(cmds):
                self.assertTrue({"LOSS", "NOWINDOW"} <= kinds(cmds, "record", False))
                self.assertIn("NOWINDOW", kinds(cmds, "record", True))        # the re-list removes the loss, not the missing window

    def test_counting_from_the_later_of_the_record_and_the_entry_is_safe(self):
        for cmds in (LONG_PUT, UNDER_FOLDER):
            with self.subTest(cmds):
                self.assertEqual(kinds(cmds, "entry", False), set())
                self.assertEqual(kinds(cmds, "entry", True), set())


class TheUndoListsAgain(unittest.TestCase):
    """Gemini's loss (K19): an undo that started before a put landed hidden names only the objects it saw; without a re-list it un-hides a layer whose object was freed."""

    def test_without_the_relist_the_undo_in_flight_loses_and_with_it_it_does_not(self):
        self.assertIn("LOSS", kinds(NESTED, "entry", False))
        self.assertNotIn("LOSS", kinds(NESTED, "entry", True))
        self.assertTrue(kinds(NESTED, "entry", True) <= {"HOLLOW-RACE", "HOLLOW-ANC"})


if __name__ == "__main__":
    unittest.main()
