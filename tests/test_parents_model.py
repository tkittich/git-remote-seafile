"""The parents model (tools/parents_model.py; BLOB_FOR_A_PERSON.md draft 11, section 5 rule 1; Gemini, round 15).

What these tests pin: with ``parents`` as the minimal DAG tips of the valid landed layers (ignoring delete records), ``--at ID`` is the closure of the
layer's parents, walked **through** deleted layers, and stays fixed with deletes and undos, folder completeness, a re-pend and three concurrent long
puts; a renewal that refreshes its parents (a parent with a larger ``seq`` than the layer) is red.
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest

_PATH = pathlib.Path(__file__).resolve().parent.parent / "tools" / "parents_model.py"
_SPEC = importlib.util.spec_from_file_location("parents_model", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
pmod = importlib.util.module_from_spec(_SPEC)
sys.modules["parents_model"] = pmod
_SPEC.loader.exec_module(pmod)


class ParentsAreTips(unittest.TestCase):
    def test_at_id_is_stable_in_every_configuration(self):
        for label, kw in (("completeness and rule 4", dict(mode="tips")), ("deletes and undos", dict(mode="tips", with_delete=True)),
                          ("a re-pend", dict(mode="tips", with_repend=True)), ("three long puts", dict(mode="tips", three_long=True))):
            with self.subTest(label):
                bad, st, _ = pmod.run_extended_claims(**kw)
                self.assertEqual(bad, {}, bad)
                self.assertGreater(st["pairs"], 2000, "the search is not exploring")

    def test_refreshing_parents_on_a_renewal_is_red(self):
        bad, _, _ = pmod.run_extended_claims(mode="tips", refresh_on_renew=True)
        self.assertIn("parent_seq_inversion", bad)
        self.assertIn("self_shadowed_by_parent", bad)

    def test_at_date_and_at_id_differ_for_concurrent_puts(self):
        # why `ls --history` notes it: --at ID excludes concurrent puts that --at DATE includes
        _, st, diff = pmod.run_extended_claims(mode="tips")
        self.assertGreater(st["date_vs_id_diff"], 0)
        self.assertTrue(diff)


if __name__ == "__main__":
    unittest.main()
