"""The overlay view, checked over every command sequence (tools/view_model.py; BLOB_FOR_A_PERSON.md draft 11, sections 2, 5, 7).

What these tests pin:

* with every rule of draft 11 on, the view equals the replay of what the person did, at every listed second, never has a path under a
  file, and ``--at ID`` does not change when a long put lands late, for every sequence of up to 4 commands and every order of the ids;
* each rule that matters has an *ablation* that goes red: a rule with no ablation that loses is a rule nothing checks.  The ablation
  that needs five commands (two of them: a put whose pending file expired keeps its old ``seq``, or takes a new one without re-hashing)
  runs only when ``VIEW_MODEL_DEEP=1`` is set (``tools/view_model.py 5`` runs it too; the short puts ``t`` and ``T`` are left out there).
"""

from __future__ import annotations

import importlib.util
import os
import pathlib
import sys
import unittest

_PATH = pathlib.Path(__file__).resolve().parent.parent / "tools" / "view_model.py"
_SPEC = importlib.util.spec_from_file_location("view_model", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
vm = importlib.util.module_from_spec(_SPEC)
sys.modules["view_model"] = vm                    # dataclasses resolve their own module by name
_SPEC.loader.exec_module(vm)

DEEP = os.environ.get("VIEW_MODEL_DEEP") == "1"


class WithEveryRule(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.res4, cls.pairs4 = vm.search(4)            # once: about 15 seconds

    def test_no_sequence_of_four_commands_breaks_the_view(self):
        res, pairs = self.res4, self.pairs4
        violations = {k: v[:4] for k, v in res.items() if k != "hidden"}
        self.assertEqual(violations, {}, violations)
        self.assertGreater(pairs, 10000, "the search is not exploring")

    def test_a_put_that_lands_hidden_by_a_delete_made_during_it_exists(self):
        # the put must say so (draft 8 section 3, put): the model finds the case, so the warning has something to warn about
        self.assertIn("hidden", self.res4)

    @unittest.skipUnless(DEEP, "set VIEW_MODEL_DEEP=1 (about 2 minutes)")
    def test_no_sequence_of_five_commands_breaks_the_view(self):
        res, _ = vm.search(5)
        violations = {k: v[:4] for k, v in res.items() if k != "hidden"}
        self.assertEqual(violations, {}, violations)


class EachRuleHasAnAblationThatLoses(unittest.TestCase):
    def test_every_ablation_goes_red_at_its_depth(self):
        for name, (cfg, kind, depth) in vm.ABLATIONS.items():
            if depth > 3 and not DEEP:
                continue
            with self.subTest(name):
                res, _ = vm.search(depth, cfg)
                self.assertIn(kind, res, f"removing '{name}' no longer breaks '{kind}': the model cannot see the rule")

    def test_the_fast_ablations_are_most_of_them(self):
        fast = [n for n, (_, _, d) in vm.ABLATIONS.items() if d <= 3]
        self.assertGreaterEqual(len(fast), 9)


if __name__ == "__main__":
    unittest.main()
