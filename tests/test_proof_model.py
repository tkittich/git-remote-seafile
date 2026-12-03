"""test_proof_model.py - tools/proof_model.py: what housekeeping may prove folder by folder (specs HOUSEKEEPING_PROOF.md)."""
from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest

_spec = importlib.util.spec_from_file_location("proof_model", pathlib.Path(__file__).resolve().parent.parent / "tools" / "proof_model.py")
assert _spec is not None and _spec.loader is not None
model = importlib.util.module_from_spec(_spec)
sys.modules["proof_model"] = model
_spec.loader.exec_module(model)


class WhatMayBeProvedSeparately(unittest.TestCase):
    def test_one_root_after_the_witness_never_loses(self):
        self.assertEqual(model.losses(model.RULES["one root after the settle witness"]), [])

    def test_the_two_shortcuts_lose_so_the_model_is_not_vacuous(self):
        for name in ("record folders from separate roots after the witness", "one root that shows a tombstone, no witness"):
            self.assertTrue(model.losses(model.RULES[name]), name)


if __name__ == "__main__":
    unittest.main()
