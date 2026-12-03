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

    def test_a_witness_must_follow_what_was_seen_not_what_was_sent(self):
        self.assertTrue(model.late_losses(model.LATE_RULES[0]))
        self.assertEqual(model.late_losses(model.LATE_RULES[1]), [])

    def test_a_vanished_pending_file_must_stop_the_read(self):
        self.assertTrue(model.vanished_losses(model.VANISHED[0]))
        self.assertEqual(model.vanished_losses(model.VANISHED[1]), [])

    def test_a_reused_quarantine_name_loses_and_a_repeated_request_is_what_is_left(self):
        self.assertTrue(model.reuse_losses(model.REUSE[0]))
        self.assertEqual(model.reuse_losses(model.REUSE[1]), [])
        self.assertTrue(model.reuse_losses(model.REUSE[2]))          # no server request is conditional: recorded in specs PROMISES.md, not fixed


if __name__ == "__main__":
    unittest.main()
