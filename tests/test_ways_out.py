"""From every damaged state, following the printed advice leads back to ordinary work (AGENTS.md: a guard must have a way out).

The states are ``tests/scenarios.py``.  A case that has no way out yet is listed in ``KNOWN`` with its row in EDGE_CASES.md.
The list only shrinks: a case that starts working fails here until its entry is removed, and a new case is not added to it
to get past the check.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import scenarios  # noqa: E402

#: case -> the EDGE_CASES row that records why there is no way out
KNOWN = {
    "layers_cut_oldest": "W303",
    "layers_lost_oldest": "W303",
    "layers_stranger_oldest": "W303",
    "deletes_stranger_oldest": "W303",
}


class EveryDamagedStoreHasAWayOut(unittest.TestCase):
    def check(self, case: "tuple[str, str, int]") -> None:
        name = scenarios.case_name(*case)
        steps = scenarios.play_store(*case)
        if steps is None:
            self.skipTest(f"the store holds no record to damage for {name}")
        after = dict(steps[-3:])          # put, ls, delete
        works = all(code == 0 for code in after.values())
        if name in KNOWN:
            self.assertFalse(works, f"{name} has a way out now: remove it from KNOWN and close its part of {KNOWN[name]}")
        else:
            self.assertTrue(works, f"{name}: the advice was followed and ordinary work still fails: {steps}")

    def test_every_listed_case_exists(self):
        self.assertLessEqual(set(KNOWN), {scenarios.case_name(*c) for c in scenarios.store_cases()})


def _one(case: "tuple[str, str, int]"):
    def test(self: EveryDamagedStoreHasAWayOut) -> None:
        self.check(case)
    return test


for _case in scenarios.store_cases():
    setattr(EveryDamagedStoreHasAWayOut, f"test_{scenarios.case_name(*_case)}", _one(_case))


if __name__ == "__main__":
    unittest.main()
