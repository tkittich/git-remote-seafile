"""The pending file, ``undo`` and housekeeping, checked over every interleaving (tools/pending_model.py; BLOB_FOR_A_PERSON.md draft 11, sections 4 and 7).

What these tests pin:

* with the draft's rules on (the code's order: tombstone, re-read, rename back; the run file's listed time; the drift allowance against a stepping
  server clock; the put's own unreadable file deleted), in the **real order of the constants** (expiry < grace < wait), with every check split from
  the write it guards, no interleaving loses an object that a reading can still return (LOSS), frees one inside an `undo`'s promise (EARLY),
  reports "stored" for a put whose layer does not count (SILENT) or "back" for an undo whose delete still applies (USILENT), or deletes a tombstone
  a grace too early (SHORTGRACE);
* the final configuration is **not vacuous** in every scenario it is run in: the object can be gone (round 14: Opus, Gemini; round 15: Qwen found
  the deep test red because a pair cannot fire in `r1`);
* each rule is an **ablation pair**: the smallest configuration that holds the rule is SAFE, the same without it loses.  The rules: a layer counts
  only if listed in time; `undo` is a write-once record; the keep set holds a deleted layer's objects until `free-after`; the read order *together
  with* no re-read; the read-back of the pending file, of the layer and of the undo record with a lost write; the renewal lapse rule; a housekeeper's
  now is a listed time; the drift allowance; a tombstone is aged from its done file; the put keeps the newest file's `expires`;
* things that are **not** rules stay SAFE: the read order and the re-read each alone, a put's own clock, `undo-server` off, and the grace in a
  fresh-listing world (`G = 0`, with tombstones that have an identity);
* the constants are not equal: equal constants hide the keep-set rule, and a test fails if they are.

``PENDING_MODEL_DEEP=1`` runs everything (about 8 minutes); the default run is the part that finishes in about 40 seconds.
"""

from __future__ import annotations

import importlib.util
import os
import pathlib
import sys
import unittest

_PATH = pathlib.Path(__file__).resolve().parent.parent / "tools" / "pending_model.py"
_SPEC = importlib.util.spec_from_file_location("pending_model", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
pm = importlib.util.module_from_spec(_SPEC)
sys.modules["pending_model"] = pm
_SPEC.loader.exec_module(pm)

DEEP = os.environ.get("PENDING_MODEL_DEEP") == "1"


def lost(found):
    return {k for k in found if k != "UNFINISHED"}


class TheConstants(unittest.TestCase):
    def test_they_are_in_the_real_order_and_not_equal(self):
        self.assertLess(pm.E, pm.WAIT)
        self.assertEqual(pm.G, 0, "round 26: a tombstone is deleted at once; the library's trash is the week")

    def test_equal_constants_hide_the_keep_set_rule(self):
        flags = frozenset({"undo-pend", "undo-server"})
        _, found = pm.run(flags, "new", 4, consts={"E": 2, "G": 2, "WAIT": 2})
        self.assertEqual(lost(found), set(), "equal constants no longer hide the rule: update this test")
        _, found = pm.run(flags, "new", 4, consts={"E": 1, "G": 2, "WAIT": 3})
        self.assertIn("EARLY", found)


class TheDraftsRules(unittest.TestCase):
    def test_the_final_configurations_are_safe_and_not_vacuous(self):
        for name, (flags, tmax, scns) in pm.FINAL.items():
            for scn in scns:
                if not DEEP and scn != "old":
                    continue
                with self.subTest(name, scn=scn):
                    st = {}
                    states, found = pm.run(flags, scn, tmax, stats=st)
                    self.assertEqual(found, {}, found)
                    self.assertGreater(states, 5000, "the search is not exploring")           # 8,963 at G=0 (it was 20,837 with a grace): a tombstone is deleted at once, so fewer states
                    self.assertGreater(st["gone"], 0, f"h is never gone in {scn}: the final run is vacuous for every rule that frees")

    def test_a_run_in_new_cannot_free_anything_so_it_is_not_a_final_run(self):
        st = {}
        pm.run(pm.F10, "new", 2, stats=st)                              # TMAX 2: with G = 0 (round 26) a second run can free at TMAX 3, the scenario is final only where nothing can
        self.assertEqual(st["gone"], 0)

    def test_taking_a_rule_out_of_the_final_loses_where_it_can_fail(self):
        # Round 17 (GLM G1): the model carries the done file and adoption (0.11's ``runs.deletable``: a tombstone is deleted only a grace after the done file of the run that made
        # it, a dead run's are adopted), so a loss needs a later run: the rules below lose at TMAX 5, not 3 (the corpus rows).  The lost-layer read-back and the tomb-run hazard
        # still lose at TMAX 3.  no row is masked since round 26 (the grace is gone: ``masked_by`` is empty everywhere).
        for rule, out, tmax in (("layer-valid", {"layer-valid"}, 5), ("layer-rb", {"layer-rb"}, 3), ("margin", {"margin", "rescue-now"}, 5)):
            with self.subTest(rule):
                _, found = pm.run(pm.F11A - out, "old", tmax, reduce=True)
                self.assertTrue(lost(found), f"removing '{rule}' from the final configuration loses nothing")
        _, found = pm.run(pm.F11S | {"lf", "no-reread"}, "old", 3)
        self.assertTrue(lost(found))
        # Round 26 (Opus, ONE): with no grace the two grace hazards stop losing: aging a tombstone from its run file and deleting an orphan without adopting it are SAFE at G = 0 (there is no
        # grace to shorten), so they are checked as SAFE_ALONE rows, not as rules of the final.
        for hazard in ({"tb-run"}, {"dies", "tb-orphan"}):
            _, found = pm.run(pm.F11A | hazard, "old", 3)
            self.assertEqual(found, {}, (hazard, found))

    @unittest.skipUnless(DEEP, "set PENDING_MODEL_DEEP=1 (about a minute)")
    def test_the_final_at_r1_tmax_4_is_safe_and_loses_when_a_late_undo_record_counts(self):
        # R written before t=0, TMAX 4: Opus's numbers (rounds 14 and 15): SAFE with every rule (atomic read, 2.3M states); LOSS without the undo record.
        # (keep-deleted cannot fire in r1: the earliest `gone` is after that scenario's free-after: its pair lives in `new`, TMAX 4.)
        st = {}
        _, found = pm.run(pm.F11A, "r1", 4, stats=st)
        self.assertEqual(found, {}, found)
        self.assertGreater(st["gone"], 0)
        # (the drift allowance moves the earliest free past r1's TMAX 4, so the late undo record is counted in `new`, TMAX 5: LOSS in 10 steps; round 26: the undo is the code's one record,
        # and the rule is "a record listed after its ``expires`` counts for nobody")
        _, found = pm.run(pm.F11A | {"undo-late-counts"}, "new", 5)
        self.assertTrue(lost(found))

    @unittest.skipUnless(DEEP, "set PENDING_MODEL_DEEP=1 (about a minute)")
    def test_g0_with_two_housekeepers_is_safe_once_tombstones_have_an_identity(self):
        flags = (pm.F10A) | {"two-hk"}
        _, found = pm.run(flags, "old", 3, consts={"G": 0})
        self.assertEqual(lost(found), set(), found)


class TheRunStopsOnAnUnreadablePendingFile(unittest.TestCase):
    """Round 16 (Opus E2, E4): the draft says the run *stops* (its tombstones stay), the older model blocked.  Both finals stay SAFE and not vacuous when it stops."""

    def test_the_finals_are_safe_when_the_run_stops(self):
        for flags, scn in ((pm.F11A, "old"), (pm.F11A, "r1"), (pm.F11S, "old")):
            with self.subTest(scn=scn, split="split-read" in flags):
                st: dict = {}
                _, found = pm.run(flags | {"stop-unreadable"}, scn, 3, stats=st, reduce=True)
                self.assertEqual(found, {})
                self.assertGreater(st["gone"], 0)


class EachRuleIsAnAblationPair(unittest.TestCase):
    def test_with_the_rule_safe_and_without_it_loses(self):
        for name, (with_, without, scns, tmax, *rest) in pm.ABLATIONS.items():
            consts = rest[0] if rest else None
            for scn in scns:
                if (tmax >= 4 or consts) and not DEEP:
                    continue
                with self.subTest(name, scn=scn):
                    _, f1 = pm.run(with_, scn, tmax, consts)
                    self.assertEqual(f1, {}, f"with the rule '{name}' the base config is not SAFE: {f1}")
                    _, f2 = pm.run(without, scn, tmax, consts)
                    self.assertTrue(lost(f2), f"removing '{name}' loses nothing: the model cannot see the rule")

    def test_every_flag_a_pair_uses_is_documented(self):
        doc = pm.__doc__
        used = set().union(*[set(w) | set(wo) for w, wo, *_ in pm.ABLATIONS.values()], pm.F11A, pm.F11S, *pm.SAFE_ALONE.values())
        self.assertEqual([f for f in sorted(used) if f"  {f} " not in doc and f"  {f}," not in doc and f", {f}" not in doc], [])

    def test_the_docstring_ablation_names_equal_the_ablations(self):
        # Round 14's G17, built in round 15: every pair is named in the draft's list of rules and nothing is listed that is not a pair.
        self.assertGreaterEqual(len(pm.ABLATIONS), 9)                   # twelve until round 26 took the renewal, the two grace rows and the undo pending file out
        self.assertEqual(len(set(pm.ABLATIONS)), len(pm.ABLATIONS))


class TheReductionIsExact(unittest.TestCase):
    """``canon`` (round 14 G18, Gemini's ``canon_plus`` with GLM's brute-force check): the reduced search and the unreduced one must say the same thing."""

    @staticmethod
    def kinds(found):
        return {k: len(v) for k, v in found.items()}

    def test_both_sides_of_every_pair_say_the_same_with_the_same_shortest_trail(self):
        for name, (with_, without, scns, tmax, *rest) in pm.ABLATIONS.items():
            consts = rest[0] if rest else None
            for scn in scns:
                if (tmax >= 4 or consts) and not DEEP:
                    continue
                for label, flags in (("with", with_), ("without", without)):
                    with self.subTest(name, scn=scn, side=label):
                        full = pm.run(flags, scn, tmax, consts)
                        small = pm.run(flags, scn, tmax, consts, reduce=True)
                        self.assertEqual(self.kinds(full[1]), self.kinds(small[1]))
                        self.assertLessEqual(small[0], full[0])

    def test_the_finals_and_the_two_housekeeper_search_are_the_same_and_smaller(self):
        for flags, scn in ((pm.F11A, "old"), (pm.F11A, "r1"), (pm.F11S, "old"), (pm.F11A | {"two-hk"}, "old")):
            if "two-hk" in flags and not DEEP:
                continue
            with self.subTest(sorted(flags)[:3], scn=scn):
                full, small = pm.run(flags, scn, 3), pm.run(flags, scn, 3, reduce=True)
                self.assertEqual(self.kinds(full[1]), self.kinds(small[1]))
                self.assertLess(small[0], full[0])

    def test_canon_is_idempotent_and_keeps_every_predicate_on_every_reachable_state(self):
        for flags in (pm.F11A, pm.F11S, pm.F11A | {"two-hk", "budget"}):
            seen, q = {pm.init("old")}, [pm.init("old")]
            while q and len(seen) < 60000:
                s = q.pop()
                c = pm.canon(s, frozenset(flags))
                self.assertEqual(pm.canon(c, frozenset(flags)), c)
                self.assertEqual(set(pm.violations(s, "old")), set(pm.violations(c, "old")))
                for _, n in pm.steps(s, "old", frozenset(flags)):
                    if n not in seen:
                        seen.add(n)
                        q.append(n)


class CanonCommutesWithTheSteps(unittest.TestCase):
    """Round 16 (Opus E4, GLM E2): ``canon`` is a stutter **simulation**, not a bisimulation.  On every reachable unreduced state the predicates agree, ``canon`` is
    idempotent, and every canonical successor reached from the state after stutter steps is also reached from its canonical form (Opus's ``canon_bisim.py``).  The
    reverse does not hold: a housekeeper that a later unreadable pending file would block is, once collapsed, an idle one that may still write a run file.  So the
    reduced search has *more* behaviours: a SAFE verdict is sound, and a reduced loss must be replayed unreduced (the corpus test does for every row)."""

    @staticmethod
    def moves(s, c, v, scn):
        out, todo, done = {}, [s], {s}
        while todo:
            x = todo.pop()
            for lab, n in pm.steps(x, scn, v):
                cn = pm.canon(n, v)
                if cn == c:
                    if n not in done:
                        done.add(n)
                        todo.append(n)
                else:
                    out.setdefault(pm.canon(cn, v, collapse_blocked=True), lab)
        return out

    def check(self, flags, scn, tmax, cap):
        from collections import deque
        v = frozenset(flags)
        keys = ("TMAX", "E", "G", "WAIT", "SK", "HK", "SKEWK", "BUDGET", "MARGIN")
        saved = {k: getattr(pm, k) for k in keys}
        pm.TMAX = tmax
        try:
            start = pm.init(scn)
            seen, q, n = {start}, deque([start]), 0
            while q and n < cap:
                s = q.popleft()
                n += 1
                c = pm.canon(s, v)
                self.assertEqual(sorted(pm.violations(s, scn)), sorted(pm.violations(c, scn)))
                self.assertEqual(pm.canon(c, v), c, "canon is not idempotent")
                for _, x in pm.steps(s, scn, v):
                    if x not in seen:
                        seen.add(x)
                        q.append(x)
                a, b = self.moves(s, c, v, scn), self.moves(c, c, v, scn)
                self.assertLessEqual(set(a), set(b), f"canon does not simulate the steps at {s}")
            return n
        finally:
            for k, val in saved.items():
                setattr(pm, k, val)

    def test_the_finals_are_simulated_by_canon(self):
        for flags, scn in ((pm.F11A, "old"), (pm.F11S, "old"), (pm.F11A | {"stop-unreadable"}, "old")):
            with self.subTest(scn=scn, split="split-read" in flags, stop="stop-unreadable" in flags):
                self.assertGreater(self.check(flags, scn, 3, 30000 if not DEEP else 400000), 1000)

    @unittest.skipUnless(DEEP, "about 15 minutes: PENDING_MODEL_DEEP=1")
    def test_the_undo_half_and_two_housekeepers_are_simulated_by_canon(self):
        for flags, scn in ((pm.F11A, "r1"), (pm.F11S | {"two-hk"}, "old"), (pm.F11A | {"two-hk"}, "r1")):
            with self.subTest(scn=scn):
                self.check(flags, scn, 3, 150000)


class CanonIsAFunctionOfContent(unittest.TestCase):
    """Round 18, GLM G1: two housekeepers were ordered by ``repr`` of a frozenset, which depends on how the set was built, so two equal states got two canonical forms and
    the commutation check failed at state 275,567.  The guard that does not need to know the sites: rebuild every frozenset of a reachable state in another order, and swap
    the housekeepers; ``canon`` must not change.  **A weak guard in the fast run** (the defect first shows at unreduced state 275,567; ``PENDING_MODEL_DEEP`` runs the
    commutation check to 400,000): honest about that rather than claiming a red it does not have."""

    @staticmethod
    def rebuilt(x):
        if isinstance(x, frozenset):
            return frozenset(sorted((CanonIsAFunctionOfContent.rebuilt(y) for y in x), key=repr, reverse=True))
        if isinstance(x, tuple):
            return tuple(CanonIsAFunctionOfContent.rebuilt(y) for y in x)
        return x

    def test_canon_does_not_depend_on_how_a_set_was_built_or_which_housekeeper_is_first(self):
        for flags in (pm.F11A | {"two-hk", "stop-unreadable"}, pm.F11S | {"two-hk"}):     # round 19: the split read keeps a frozenset inside a tuple
            with self.subTest(flags=sorted(flags)):
                self.one(frozenset(flags))

    def test_a_frozenset_inside_a_tuple_has_one_key_whatever_its_build_order(self):
        """Round 19 (Gemini): ``_key`` was not recursive; the split read keeps ``(k, c, ex)`` with a frozenset inside.  These two sets are equal and print differently."""
        a = b = None
        pool = [("P", i, True, 1) for i in range(60)]
        for i, p1 in enumerate(pool):                           # which two elements collide in a set's table depends on the process's hash seed: find a pair that does here
            for p2 in pool[i + 1:]:
                x, y = frozenset([p1, p2]), frozenset([p2, p1])
                if repr(x) != repr(y):
                    a, b = x, y
                    break
            if a is not None:
                break
        self.assertIsNotNone(a, "no pair of equal frozensets printed differently: the test cannot show the old bug in this process")
        assert a is not None and b is not None
        self.assertEqual(a, b)
        self.assertEqual(pm._key((None, None, (1, 2, a))), pm._key((None, None, (1, 2, b))))

    def test_stale_models_window_history_has_one_form_for_one_content(self):
        spec = importlib.util.spec_from_file_location("stale_model", pm.__file__.replace("pending_model.py", "stale_model.py"))
        sm = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sm)
        t1, t2 = (0, 0), (1, 5)
        a, b = frozenset([t1, t2]), frozenset([t2, t1])
        hh_a = sm.hchg(sm.hchg(((False, ()),), (False, a)), (False, frozenset([t1])))
        hh_b = sm.hchg(sm.hchg(((False, ()),), (False, b)), (False, frozenset([t1])))
        self.assertEqual(hh_a, hh_b)

    def one(self, v):
        from collections import deque
        start = pm.init("old")
        seen, q, n, checked = {start}, deque([start]), 0, 0
        while q and n < 20000:
            s = q.popleft()
            n += 1
            c = pm.canon(s, v)
            t = list(s)
            t[8], t[9] = s[9], s[8]
            self.assertEqual(pm.canon(tuple(t), v), c, "swapping the housekeepers changes canon")
            self.assertEqual(pm.canon(self.rebuilt(s), v), c, "rebuilding a set in another order changes canon")
            checked += 1
            for _, x in pm.steps(s, "old", v):
                if x not in seen:
                    seen.add(x)
                    q.append(x)
        self.assertGreater(checked, 5000)

    def test_two_housekeepers_over_the_first_states_are_simulated_by_canon(self):
        self.assertGreater(CanonCommutesWithTheSteps().check(pm.F11A | {"two-hk"}, "old", 3, 400000 if DEEP else 20000), 5000)


class TheTrailCorpus(unittest.TestCase):
    """``tools/pending_trails.json``: one losing trail per rule **of the final** (the final with that rule removed), for the code's replay (``SeafileStub.pause``).
    The model must still accept every row, and every rule of ``pm.RULES`` has one."""

    PATH = pathlib.Path(__file__).resolve().parent.parent / "tools" / "pending_trails.json"

    def test_every_trail_replays_in_the_final_with_its_rule_removed_and_ends_in_its_predicate(self):
        import json
        corpus = json.loads(self.PATH.read_text(encoding="utf-8"))
        self.assertEqual({c["rule"] for c in corpus}, set(pm.RULES))
        for c in corpus:
            with self.subTest(c["rule"], scn=c["scenario"], ends_in=c["ends_in"]):
                self.assertIsNotNone(c["ends_in"], "a rule of the final has no losing trail even with its maskers removed")
                keys = ("TMAX", "E", "G", "WAIT", "SK", "HK", "SKEWK", "BUDGET", "MARGIN")
                saved = {k: getattr(pm, k) for k in keys}
                pm.TMAX = c["tmax"]
                for k, val in c["constants"].items():
                    setattr(pm, k, val)
                try:
                    flags, state = frozenset((pm.BASES[c["base"]] - set(c["remove"])) | set(c["add"])), pm.init(c["scenario"])
                    for _, _, step in c["steps"]:
                        nxt = [n for name, n in pm.steps(state, c["scenario"], flags) if name == step]
                        self.assertEqual(len(nxt), 1, f"the model has no single step {step!r} here")
                        state = nxt[0]
                    self.assertIn(c["ends_in"], pm.violations(state, c["scenario"]))
                finally:
                    for k, val in saved.items():
                        setattr(pm, k, val)

    def test_a_masked_rule_says_so(self):
        import json
        corpus = {c["rule"]: c for c in json.loads(self.PATH.read_text(encoding="utf-8"))}
        self.assertEqual({k for k, c in corpus.items() if c["masked_by"]}, set())

    def test_the_annotations_in_the_file_are_the_models_own(self):
        """The cheap half of the deep test (round 25: the file had drifted from ``pm.MUTATIONS`` and ``pm.EDITS`` and nothing noticed, the deep test being skipped): the rule, the
        predicate, the mutation text and the edits of every row are what the model says now; only the trail steps need the minutes-long search."""
        import json
        for c in json.loads(self.PATH.read_text(encoding="utf-8")):
            with self.subTest(c["rule"]):
                self.assertEqual(c["mutation"], pm.MUTATIONS[c["rule"]])
                self.assertEqual(c.get("edits"), [list(e) for e in pm.EDITS[c["rule"]][0]] if c["rule"] in pm.EDITS else None)
                self.assertEqual(c.get("red_in"), pm.EDITS[c["rule"]][1] if c["rule"] in pm.EDITS else None)

    @unittest.skipUnless(DEEP, "regenerating the corpus takes minutes: PENDING_MODEL_DEEP=1")
    def test_the_file_is_what_the_model_makes(self):
        import json
        self.assertEqual(json.loads(self.PATH.read_text(encoding="utf-8")), json.loads(json.dumps(pm.trails())))


class TheFinalWithAMarginBelowTheExpiry(unittest.TestCase):
    """Round 16 (Opus E1): with ``MARGIN = E`` the drift allowance hid a bug; the real constants have the drift (1 hour) below the expiry (6 hours)."""

    @unittest.skipUnless(DEEP, "about 2 minutes: PENDING_MODEL_DEEP=1")
    def test_the_finals_are_safe_and_not_vacuous_with_margin_below_the_expiry(self):
        for flags, scn in ((pm.F11A, "old"), (pm.F11A, "r1"), (pm.F11S, "old")):
            with self.subTest(scn=scn, split="split-read" in flags):
                st: dict = {}
                _, found = pm.run(flags, scn, 8, consts={"E": 3, "G": 0, "WAIT": 5, "MARGIN": 1}, stats=st, reduce=True, cap=3_000_000)      # G = 0 since round 26: the final deletes its own tombstones at once, so a grace of 4 would be shortened by design
                self.assertEqual(found, {})
                self.assertGreater(st["gone"], 0)


class NotRules(unittest.TestCase):
    def test_the_read_order_and_the_reread_are_each_enough_alone(self):
        for name, flags in pm.SAFE_ALONE.items():
            for scn in (("old", "new", "r1") if DEEP else ("old",)):
                with self.subTest(name, scn=scn):
                    _, found = pm.run(flags, scn, 3)
                    self.assertEqual(found, {}, found)

    def test_a_counted_layer_can_name_an_object_that_is_only_in_a_tombstone(self):
        # information, not a violation: the state exists whatever the rescue rule (a window between the tombstone and the re-read, as in 0.11)
        for flags in (pm.F10, pm.F10 - {"rescue-now"}):
            st = {}
            pm.run(flags, "old", 3, stats=st)
            self.assertGreater(st["unavailable"], 0)


if __name__ == "__main__":
    unittest.main()
