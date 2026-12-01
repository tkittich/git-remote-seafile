"""The split housekeeper model (tools/hk_model.py, round 25, Opus): two housekeepers, run files, tombstones, grace.  The shipped rules are SAFE; two hazards are caught."""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest

_SPEC = importlib.util.spec_from_file_location("hk_model", pathlib.Path(__file__).resolve().parent.parent / "tools" / "hk_model.py")
hk = importlib.util.module_from_spec(_SPEC)
sys.modules["hk_model"] = hk
_SPEC.loader.exec_module(hk)


class TheHousekeeperModel(unittest.TestCase):
    def test_one_housekeeper_with_no_grace_is_safe(self):
        _, found, _ = hk.model(set(), 0, 6, 1, 1)
        self.assertEqual(found, {})

    def test_two_housekeepers_with_a_grace_of_one_are_safe(self):
        _, found, _ = hk.model(set(), 1, 6, 1, 2)
        self.assertEqual(found, {})

    def test_a_delete_that_ignores_the_grace_is_caught(self):
        _, found, _ = hk.model({"delete-unproved"}, 2, 6, 1, 2)
        self.assertEqual(sorted(found), ["SHORTGRACE"])

    def test_a_reader_that_takes_a_tombstone_for_presence_loses_the_object(self):
        _, found, _ = hk.model({"tomb-is-presence"}, 2, 6, 1, 2)
        self.assertEqual(sorted(found), ["LOSS"])


if __name__ == "__main__":
    unittest.main()
