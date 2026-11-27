"""The delete protocol, checked over every interleaving (tools/protocol_model.py; PROTOCOL.md section 9).

What these tests pin is what the model *found*, because each of those results is a design decision of ``gc --apply``:

* with every rule on, no environment the protocol claims to handle has a loss;
* a model that cannot find the bug a rule prevents proves nothing about the rule, so each rule that matters has an
  ablation that *does* lose data;
* the one environment with no safe rule set (a cache that can be older than the grace, and a witness that proves only
  the root listing) is stated, because ``gc`` must then not rely on the witness alone: it reads ``pins/`` by directory id.
"""

from __future__ import annotations

import importlib.util
import pathlib
import unittest

_PATH = pathlib.Path(__file__).resolve().parent.parent / "tools" / "protocol_model.py"
_SPEC = importlib.util.spec_from_file_location("protocol_model", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
model = importlib.util.module_from_spec(_SPEC)
import sys  # noqa: E402

sys.modules["protocol_model"] = model            # dataclasses resolve their own module by name
_SPEC.loader.exec_module(model)

ALL = frozenset(model.RULES)
GRACE_PINS = model.Env("grace", True)
GRACE_ROOT = model.Env("grace", False)
LONG_PINS = model.Env("unbounded", True)
LONG_ROOT = model.Env("unbounded", False)


class WithEveryRule(unittest.TestCase):
    def test_no_environment_the_design_claims_to_handle_loses_an_object(self):
        for name, env in (("grace, pins", GRACE_PINS), ("grace, root", GRACE_ROOT), ("long, pins", LONG_PINS)):
            with self.subTest(name):
                states, found = model.explore(ALL, env)
                self.assertIsNone(found, found)
                self.assertGreater(states, 500, "the search is not exploring")

    def test_the_environment_with_no_safe_rule_set_is_named_not_hidden(self):
        # a cache older than the grace and a witness that proves only the root: every rule on still loses an object
        _, found = model.explore(ALL, LONG_ROOT)
        self.assertIsNotNone(found)
        self.assertEqual(model.safe_sets(LONG_ROOT), [])


class EachRuleIsSeen(unittest.TestCase):
    """The model must find the loss that a rule prevents, or it says nothing about that rule."""

    def test_pin_before_listing_and_read_your_writes_are_each_needed_everywhere(self):
        for rule in ("pin_first", "own_writes_visible"):
            for env in (GRACE_PINS, GRACE_ROOT, LONG_PINS):
                with self.subTest(rule=rule, env=env):
                    self.assertIsNotNone(model.explore(ALL - {rule}, env)[1])

    def test_the_witness_is_needed_exactly_when_a_listing_can_be_older_than_the_grace(self):
        self.assertIsNone(model.explore(ALL - {"witness"}, GRACE_PINS)[1])
        self.assertIsNotNone(model.explore(ALL - {"witness"}, LONG_PINS)[1])

    def test_the_quarantine_is_needed_when_the_witness_proves_only_the_root(self):
        self.assertIsNotNone(model.explore(ALL - {"quarantine"}, GRACE_ROOT)[1])
        self.assertIsNone(model.explore(ALL - {"quarantine"}, GRACE_PINS)[1])

    def test_the_second_read_is_never_needed_for_safety_in_this_model(self):
        # Its other job, shortening the time a pinned object is only a tombstone, is about duration: the model has no clock
        # to measure it with, so nothing here supports or contradicts it.
        for env in (GRACE_PINS, GRACE_ROOT, LONG_PINS):
            with self.subTest(env=env):
                self.assertIsNone(model.explore(ALL - {"reread"}, env)[1])


class TheModelItself(unittest.TestCase):
    def test_a_tombstone_is_unavailable_not_lost(self):
        world = model.World(hist=((0, 1, 1),), pinner=model.Actor(done=1), gc1=model.Actor(pc="end"), gc2=model.Actor(pc="end"))
        self.assertIsNone(model.violation(world))
        self.assertTrue(model.unavailable(world))
        gone = model.World(hist=((0, 0, 1),), pinner=model.Actor(done=1), gc1=model.Actor(pc="end"), gc2=model.Actor(pc="end"))
        self.assertIsNotNone(model.violation(gone))

    def test_the_minimal_sets_are_minimal(self):
        sets = model.safe_sets(GRACE_PINS)
        for chosen in model.minimal(sets):
            self.assertFalse(any(other < chosen for other in sets))

    def test_it_runs_as_a_command(self):
        # exit 1 is the report of the unsafe environment: the command's job is to say so, so it is the expected answer.
        # The whole report takes minutes; the two environments named here are the cheapest of each kind.
        self.assertEqual(model.main(only=["lag under the grace, witness proves pins"]), 0)
        self.assertEqual(model.main(only=["lag unbounded, witness proves only the root"]), 1)


class TwoRunsAtOnce(unittest.TestCase):
    """Two ``gc`` runs with their own tombstone suffixes (I4), and F4: two renames of one source can both win."""

    def test_two_concurrent_runs_lose_nothing_and_the_double_rename_adds_nothing(self):
        for env in (model.Env("grace", True, two_runs=True), model.Env("grace", True, True, True)):
            with self.subTest(env=env):
                states, found = model.explore(ALL, env)
                self.assertIsNone(found, found)
                self.assertGreater(states, 20000, "the second run is not being explored")

    def test_a_batch_move_that_answers_success_and_moves_nothing_loses_nothing(self):
        # F9: no run decides from a status (PROTOCOL.md section 4), so a "tombstoned" object that never moved changes no decision
        env = model.Env("grace", False, True, True, True)
        states, found = model.explore(ALL, env)
        self.assertIsNone(found, found)
        self.assertGreater(states, 250000)

    def test_with_the_witness_proving_only_the_root_the_quarantine_is_still_what_saves_two_runs(self):
        env = model.Env("grace", False, True, True)
        self.assertIsNotNone(model.explore(ALL - {"quarantine"}, env)[1])


if __name__ == "__main__":
    unittest.main()
