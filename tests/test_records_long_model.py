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
    return set(rl.run("never", "exact", "anc", cmds, "entry", window, relist)[1]) - {"UNHID-INFO"}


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


TWO_UNDOS = ("dA:d", "uA:d", "uB:d", "put1:x", "put2:x")


def split(cmds, relist):
    """Housekeeping a move of its own, the re-list and the record two steps in one instant (round 18, GLM G2 and Gemini M1)."""
    return set(rl.run("never", "exact", "anc", cmds, "entry", "entry", relist, True, True)[1]) & {"LOSS", "EARLY", "NOWINDOW"}


class TheUndosDeadline(unittest.TestCase):
    """Round 20 (Opus, Part A, reproduced here): the undo record counts only if listed at or before its pending file's ``expires``.  With time passing between the re-list and the
    record (``STALL``), the re-list alone does not close the hole; a deadline **below** ``WAIT`` does, even with no re-list at all.  The real rule: ``ttl = min(pending-expiry,
    wait - drift)`` and ``wait`` at least twice the drift (``config wait`` refuses less)."""

    def lost(self, udl, relist, cmds=LONG_PUT):
        _, found = rl.run("never", "exact", "anc", cmds, "entry", "entry", RELIST=relist, SPLIT=True, LAZY=True, UDL=udl, STALL=True)
        return {k for k in found if k in ("LOSS", "EARLY", "NOWINDOW")}

    def test_a_deadline_below_the_wait_is_safe_with_no_relist_at_all(self):
        for cmds in (LONG_PUT, UNDER_FOLDER, NESTED):
            for relist in (False, "freed", "strict"):
                with self.subTest(cmds=cmds, relist=relist):
                    self.assertEqual(self.lost(rl.WAIT - 1, relist, cmds), set())

    def test_a_deadline_at_the_wait_loses_even_with_the_strict_relist(self):
        self.assertTrue(self.lost(rl.WAIT, "strict"))
        self.assertTrue(self.lost(None, "strict"))                   # no deadline at all: what the shipped model assumed it did not need


class TheDeleteHasAWitness(unittest.TestCase):
    """Round 20 (D82, Opus): a ``delete`` whose listing missed a landed layer writes a record that is not newer than it, and prints a date for a file it hid nothing of."""
    LANDED = ("put1:x", "put2:x", "dA:x")

    def kinds(self, cmds, **kw):
        return set(rl.run("never", "exact", "anc", cmds, "entry", "entry", **kw)[1]) - {"UNHID-INFO"}

    def test_a_stale_listing_gives_a_delete_that_hides_nothing(self):
        for cmds in (self.LANDED, UNDER_FOLDER):
            with self.subTest(cmds):
                self.assertEqual(self.kinds(cmds), set())
                self.assertIn("VOID", self.kinds(cmds, DSTALE=True))

    def test_listing_layers_again_through_a_proved_root_after_the_record_removes_it(self):
        for cmds in (self.LANDED, UNDER_FOLDER, LONG_PUT):
            with self.subTest(cmds):
                self.assertNotIn("VOID", self.kinds(cmds, DSTALE=True, DWIT=True))


class AnUndoBelowAFolderDelete(unittest.TestCase):
    """Round 20 (D82, Opus): the format lets ``undo d/x`` cancel a record that names ``d`` for the files under ``d/x``; the text refused it.  With the clamped deadline it loses nothing."""
    SETS = (("dA:d", "uA:x"), ("dA:d", "uA:x", "uB:d"), ("put1:x", "dB:d", "put2:x", "uA:x"), ("dA:d", "dA:x", "uA:x", "uB:d"))

    def found(self, cmds, under, relist=False, udl=rl.WAIT - 1):
        return rl.run("never", "exact", "anc", cmds, "entry", "entry", RELIST=relist, SPLIT=True, LAZY=True, UDL=udl, STALL=True, UNDER=under)[1]

    def test_it_loses_no_object_and_gives_no_early_free(self):
        for cmds in self.SETS:
            with self.subTest(cmds):
                self.assertFalse({"LOSS", "EARLY", "NOWINDOW", "VOID"} & set(self.found(cmds, True)))

    def test_the_folder_delete_no_longer_hollows_an_undo_of_one_file(self):
        both = ("dA:d", "dA:x", "uA:x", "uB:d")
        self.assertIn("HOLLOW-ANC", self.found(both, False))
        self.assertNotIn("HOLLOW-ANC", self.found(both, True))


class TheUndoNeedsNoPendingFile(unittest.TestCase):
    """Round 21 (D102, Opus; reproduced here): an undo record counts only if listed by its delete record's own free-after less the drift.  The keep set already keeps every object the
    record hides until then, so an undo in time has nothing to protect: no pending file, no presence pass, no re-list, no lease.  Without the drift margin it loses."""
    SETS = {"long put": LONG_PUT, "under a folder delete": UNDER_FOLDER, "nested": NESTED, "two undos": ("dA:d", "uA:d", "uB:d", "put1:x", "put2:x"),
            "landed": ("put1:x", "put2:x", "dA:x", "uA:x"), "under d/x": ("dA:d", "uA:x", "uB:d"), "d and d/x": ("dA:d", "dA:x", "uA:x", "uB:d")}

    def found(self, cmds, margin, under=False):
        return rl.run("never", "exact", "anc", cmds, "entry", "entry", LAZY=True, STALL=True, UNDER=under, NOPEND=True, NPMARGIN=margin)[1]

    def test_with_the_drift_margin_it_is_safe_in_every_set(self):
        for label, cmds in self.SETS.items():
            for under in (False, True):
                with self.subTest(label, under=under):
                    self.assertFalse({"LOSS", "EARLY", "NOWINDOW", "VOID"} & set(self.found(cmds, 1, under)))

    def test_without_the_margin_it_loses(self):
        for label, cmds in self.SETS.items():
            with self.subTest(label):
                self.assertIn("LOSS", self.found(cmds, 0, under=True))

    def test_the_row_is_not_vacuous_an_undo_record_does_bring_things_back(self):
        for label, cmds in self.SETS.items():
            with self.subTest(label):
                self.assertIn("UNHID-INFO", self.found(cmds, 1, under=True))


class TheDeleteClaimsAgain(unittest.TestCase):
    """Round 21 (D109): a delete whose witness shows a landed layer at or above its record's ``seq`` writes a second record (once) instead of saying it hid nothing."""

    def test_a_retry_leaves_no_void_and_prints_a_date(self):
        for cmds in (("put1:x", "put2:x", "dA:x"), UNDER_FOLDER, LONG_PUT):
            with self.subTest(cmds):
                _, found = rl.run("never", "exact", "anc", cmds, "entry", "entry", DSTALE=True)
                self.assertIn("VOID", found)
                _, found = rl.run("never", "exact", "anc", cmds, "entry", "entry", DSTALE=True, DRETRY=True)
                self.assertNotIn("VOID", found)


class TheRelistIsTwoRequests(unittest.TestCase):
    """D29's re-list is sound only while it is atomic with the undo record.  As two requests the shipped rule loses in every set; ``strict`` (a file whose hidden layer was
    not in the undo's step-1 listing is named and not brought back, decided by identity) does not.  Both reviewers found it by different routes."""

    def test_the_shipped_relist_loses_when_housekeeping_runs_between_the_relist_and_the_record(self):
        for cmds in (LONG_PUT, UNDER_FOLDER, NESTED, TWO_UNDOS):
            with self.subTest(cmds):
                self.assertIn("LOSS", split(cmds, "freed"))
                self.assertIn("LOSS", split(cmds, False))

    def test_strict_is_safe_in_every_set(self):
        for cmds in (LONG_PUT, UNDER_FOLDER, NESTED, TWO_UNDOS):
            with self.subTest(cmds):
                self.assertEqual(split(cmds, "strict"), set())

    def test_a_second_undo_of_a_path_the_first_brought_back_is_not_broken(self):
        self.assertNotIn("BROKEN", rl.run("never", "exact", "anc", TWO_UNDOS, "entry", "entry", "strict", True, True)[1])


if __name__ == "__main__":
    unittest.main()
