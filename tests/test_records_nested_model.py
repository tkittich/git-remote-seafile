"""Delete and undo records with two machines and nested paths (tools/records_nested_model.py; BLOB_FOR_A_PERSON.md draft 11, sections 3 and 7; Opus, round 15).

What these tests pin:

* draft 10's rules ("a delete of a path an unexpired record already hides writes nothing"; an undo's pending file names what *becomes visible*) let a
  concurrent `undo` void a delete (VOID) and, with a delete of a folder and of a file under it, lose an object (LOSS) or refuse a good undo (BROKEN)
  under the strict reading;
* draft 11's rules (**every delete writes its record**; **entry-level undo records**: the undo protects and proves every object its records hide and
  cancels a record only for the paths it proved) have no VOID, no LOSS, no BROKEN;
* what is left is HOLLOW: `undo` says "back" while another record still hides the path (a delete written during the undo; a folder's delete above
  the path).  By design the message says so and `undo PATH` under a folder's delete refuses with the hint `sfblob undo d`.
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest

_PATH = pathlib.Path(__file__).resolve().parent.parent / "tools" / "records_nested_model.py"
_SPEC = importlib.util.spec_from_file_location("records_nested_model", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
rn = importlib.util.module_from_spec(_SPEC)
sys.modules["records_nested_model"] = rn
_SPEC.loader.exec_module(rn)

RACE, NESTED, UNDO_X = list(rn.SETS.values())


def kinds(nothing, objs, cmds):
    return set(rn.run(nothing, "exact", "anc", cmds, objs)[1])


class Draft10IsWrong(unittest.TestCase):
    def test_a_delete_that_writes_nothing_can_be_voided_by_a_concurrent_undo(self):
        for objs in ("delta", "entry"):
            with self.subTest(objs):
                self.assertIn("VOID", kinds("any", objs, RACE))

    def test_what_becomes_visible_loses_an_object_and_the_strict_reading_refuses_a_good_undo(self):
        self.assertIn("LOSS", kinds("never", "delta", UNDO_X))
        self.assertIn("BROKEN", kinds("never", "strict", NESTED))


class Draft11Holds(unittest.TestCase):
    def test_every_delete_writes_its_record_and_the_undo_is_entry_level(self):
        for name, cmds in rn.SETS.items():
            with self.subTest(name):
                found = kinds("never", "entry", cmds)
                self.assertFalse(found & {"LOSS", "EARLY", "BROKEN", "VOID"}, found)
                self.assertTrue(found <= {"HOLLOW-RACE", "HOLLOW-ANC"}, found)

    def test_the_search_is_exploring(self):
        n, _ = rn.run("never", "exact", "anc", NESTED, "entry")
        self.assertGreater(n, 5000)


if __name__ == "__main__":
    unittest.main()
