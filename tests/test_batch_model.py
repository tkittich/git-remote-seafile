"""The model of a batched put (``tools/batch_model.py``): the design is safe, and every rule it has is needed.  Run with ``unittest``."""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "tools"))

import batch_model  # noqa: E402


class TheBatchedPut(unittest.TestCase):
    def test_the_design_is_safe_and_each_hazard_shows_its_predicate(self):
        for name, kinds, flags, init, want in batch_model.CONFIGS:
            with self.subTest(name):
                states, found = batch_model.model(kinds, flags, init)
                self.assertGreater(states, 1000)                      # not vacuous
                if want:
                    self.assertLessEqual(want, set(found), sorted(found))
                else:
                    self.assertEqual(found, {})


if __name__ == "__main__":
    unittest.main()
