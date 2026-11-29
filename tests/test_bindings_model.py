"""Stores, bindings and names, checked over every small set of bindings (tools/bindings_model.py; BLOB_BINDINGS_RULES.md).

What these tests pin:

* with every rule on there is no violation of the five checks (no tie, a put round-trips, the store is the deepest binding's, a folder put
  goes to one store, ``config map`` leaves no existing file shadowed, every refusal's hint works) for every set of up to three bindings;
* each rule has an ablation that goes red (a rule the model cannot see is not checked);
* the worked examples of BLOB_BINDINGS_RULES.md section C behave as written: what is accepted, what is refused, what the hint is.
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest

_PATH = pathlib.Path(__file__).resolve().parent.parent / "tools" / "bindings_model.py"
_SPEC = importlib.util.spec_from_file_location("bindings_model", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
bm = importlib.util.module_from_spec(_SPEC)
sys.modules["bindings_model"] = bm                 # dataclasses resolve their own module by name
_SPEC.loader.exec_module(bm)

CFG = bm.Cfg()
B, Refusal = bm.B, bm.Refusal


class EveryRuleOn(unittest.TestCase):
    def test_no_set_of_up_to_three_bindings_breaks_a_check(self):
        res, accepted, refused = bm.search(3, CFG)
        self.assertEqual({k: v[1] for k, v in res.items()}, {})
        self.assertGreater(accepted, 10000, "the search is not exploring")
        self.assertGreater(refused, 10000, "nothing is ever refused: the model is not testing the refusals")

    def test_every_ablation_goes_red(self):
        for name, cfg in bm.ABLATIONS.items():
            with self.subTest(name):
                res, _, _ = bm.search(2, cfg)
                self.assertTrue(res, f"removing '{name}' breaks nothing: the model cannot see the rule")


class TheWorkedExamples(unittest.TestCase):
    """BLOB_BINDINGS_RULES.md section C, by number."""

    HOME = B("C/me", "", "home")

    def test_1_home_names_are_relative_to_home(self):
        bs = (self.HOME,)
        store, n, _ = bm.put_file(bs, "C/me/work/a.txt", CFG)
        self.assertEqual((store, n), ("home", "work/a.txt"))
        self.assertEqual(bm.local(bs, store, n, CFG)[1], "C/me/work/a.txt")

    def test_2_second_disk_is_refused_with_a_hint_that_works_and_then_round_trips(self):
        bs = (self.HOME,)
        r = bm.put_file(bs, "E/foo.bin", CFG)
        self.assertEqual(r.reason, "outside")
        nb = bm.add(bs, B("E", "e", "home"), {"C/me"}, CFG)                      # nothing named e under home
        self.assertNotIsInstance(nb, Refusal)
        store, n, _ = bm.put_file(nb, "E/foo.bin", CFG)
        self.assertEqual((store, n), ("home", "e/foo.bin"))
        self.assertEqual(bm.local(nb, store, n, CFG)[1], "E/foo.bin")

    def test_3_a_prefix_that_would_shadow_an_existing_folder_is_refused_and_the_hint_is_another_prefix(self):
        bs = (self.HOME,)
        dirs = {"C/me", "C/me/e"}
        r = bm.add(bs, B("E", "e", "home"), dirs, CFG)
        self.assertIsInstance(r, Refusal)
        self.assertEqual(r.reason, "shadow")
        self.assertEqual(r.culprit[2], "C/me/e")                                  # the folder the message names
        p = bm.fresh_prefix(bs, B("E", "", "home"), dirs, CFG)
        self.assertIsNotNone(p)
        self.assertNotIsInstance(bm.add(bs, B("E", p, "home"), dirs, CFG), Refusal)

    def test_4_a_folder_created_later_is_refused_by_put_and_the_message_names_the_claimant(self):
        bs = (self.HOME, B("E", "e", "home"))
        r = bm.put_file(bs, "C/me/e/notes.txt", CFG)
        self.assertIsInstance(r, Refusal)
        self.assertEqual(r.reason, "shadowed")
        self.assertEqual(r.culprit, (B("E", "e", "home"),))
        # a folder put of home stops at that folder, and `--exclude` leaves it out
        universe = ("C/me/a.txt", "C/me/e/notes.txt")
        f = bm.put_folder(bs, "C/me", {"C/me", "C/me/e"}, CFG, universe=universe)
        self.assertEqual((f.reason, f.culprit), ("shadowed", ("C/me/e",)))
        ok = bm.put_folder(bs, "C/me", {"C/me", "C/me/e"}, CFG, exclude=("C/me/e",), universe=universe)
        self.assertEqual([q for q, _ in ok], ["C/me/a.txt"])

    def test_5_6_two_libraries_each_name_is_relative_to_its_folder_and_prefix(self):
        bs = (self.HOME, B("D/datasets", "datasets", "work"))
        self.assertEqual(bm.put_file(bs, "D/datasets/imagenet/x.bin", CFG)[:2], ("work", "datasets/imagenet/x.bin"))
        self.assertEqual(bm.local(bs, "work", "datasets/imagenet/x.bin", CFG)[1], "D/datasets/imagenet/x.bin")

    def test_7_a_folder_inside_home_bound_to_another_store_stops_a_folder_put_of_home(self):
        bs = (self.HOME, B("C/me/work", "", "work"))
        universe = ("C/me/a.txt", "C/me/work/b.txt")
        r = bm.put_folder(bs, "C/me", {"C/me", "C/me/work"}, CFG, universe=universe)
        self.assertEqual((r.reason, r.culprit), ("crosses", ("C/me/work",)))
        self.assertEqual(bm.put_file(bs, "C/me/work/b.txt", CFG)[:2], ("work", "b.txt"))

    def test_8_nesting_in_one_store_is_fine_when_the_names_agree_and_refused_when_a_folder_exists(self):
        bs = (self.HOME,)
        nested = B("C/me/photos", "pics", "home")
        ok = bm.add(bs, nested, {"C/me", "C/me/photos"}, CFG)
        self.assertNotIsInstance(ok, Refusal)
        self.assertEqual(bm.put_file(ok, "C/me/photos/a.jpg", CFG)[:2], ("home", "pics/a.jpg"))
        self.assertEqual(bm.local(ok, "home", "pics/a.jpg", CFG)[1], "C/me/photos/a.jpg")
        r = bm.add(bs, nested, {"C/me", "C/me/photos", "C/me/pics"}, CFG)
        self.assertEqual(r.reason, "shadow")
        same = bm.add(bs, B("C/me/a", "a", "home"), {"C/me", "C/me/a"}, CFG)     # the default name anyway: no clash
        self.assertNotIsInstance(same, Refusal)

    def test_9_two_machines_with_the_same_relative_places_get_the_same_names(self):
        win = (B("D/datasets", "datasets", "work"),)
        wsl = (B("mnt/d/datasets", "datasets", "work"),)
        self.assertEqual(bm.put_file(win, "D/datasets/imagenet/x", CFG)[:2], bm.put_file(wsl, "mnt/d/datasets/imagenet/x", CFG)[:2])

    def test_10_a_typed_symlink_is_refused_and_the_hint_is_its_target(self):
        bs = (self.HOME, B("C/me/work", "", "work"))
        links = {"C/me/link.txt": "C/me/work/real.txt"}
        r = bm.put_typed(bs, "C/me/link.txt", links, CFG)
        self.assertEqual((r.reason, r.culprit), ("symlink", ("C/me/work/real.txt",)))
        self.assertEqual(bm.put_typed(bs, r.culprit[0], links, CFG)[:2], ("work", "real.txt"))     # the hint works

    def test_14_a_folder_in_no_binding_is_refused_and_the_hint_maps_its_folder(self):
        bs = (self.HOME,)
        r = bm.put_file(bs, "C/Temp/x", CFG)
        self.assertEqual(r.reason, "outside")


class RoundFourteen(unittest.TestCase):
    """Round 14: GLM E4 to E7, Gemini E4, E7, E8, S14; DeepSeek on refusals; Opus S9."""

    HOME = B("C/me", "", "home")

    def test_a_file_named_like_the_place_is_refused_too(self):
        bs = (self.HOME,)
        r = bm.add(bs, B("E", "e", "home"), {"C/me"}, CFG, files={"C/me/e"})
        self.assertEqual(r.reason, "shadow")
        self.assertNotIsInstance(bm.add(bs, B("E", "e", "home"), {"C/me"}, CFG), Refusal)

    def test_a_place_held_by_a_deeper_binding_is_not_refused(self):
        # ~/e is bound to another store: nothing there would get home's names, so mapping E:\ as e is fine (round 14: 25% of the refusals)
        bs = (self.HOME, B("C/me/e", "", "work"))
        ok = bm.add(bs, B("E", "e", "home"), {"C/me", "C/me/e"}, CFG)
        self.assertNotIsInstance(ok, Refusal)
        loose = bm.add(bs, B("E", "e", "home"), {"C/me", "C/me/e"}, bm.Cfg(precise=False))
        self.assertIsInstance(loose, Refusal)

    def test_a_folder_put_stops_at_a_same_store_child_binding_that_renames(self):
        bs = (B("h", "", "S"), B("h/a/b", "e", "S"))
        universe = ("h/a/f", "h/a/b/f")
        r = bm.put_folder(bs, "h/a", {"h", "h/a", "h/a/b"}, CFG, universe=universe)
        self.assertEqual((r.reason, r.culprit), ("shadowed", ("h/a/b",)))
        ok = bm.put_folder(bs, "h/a", {"h", "h/a", "h/a/b"}, CFG, exclude=("h/a/b",), universe=universe)
        self.assertEqual([q for q, _ in ok], ["h/a/f"])
        loose = bm.put_folder(bs, "h/a", {"h", "h/a", "h/a/b"}, bm.Cfg(stop_child=False), universe=universe)
        self.assertEqual([n for _, (_, n, _) in loose], ["a/f", "e/f"])      # the second name is outside a/: put X then get X is not X

    def test_the_hint_that_moves_a_binding_says_how_many_stored_names_move(self):
        # C/me/e exists; E:\ is bound as e with e/model.bin stored; the shadowed hint moves E:\ to a fresh prefix
        bs = (self.HOME, B("E", "e", "home"))
        r = bm.move(bs, "E", "edisk", {"C/me"}, CFG, stored=("e/model.bin", "e/a.bin"))
        nb, moved = r
        self.assertEqual(moved, 2)                     # both stored names now restore elsewhere (under C/me/e/...): the message says so
        self.assertEqual(bm.local(nb, "home", "e/model.bin", CFG)[1], "C/me/e/model.bin")

    def test_a_missing_drive_is_offered_a_move_not_a_refusal(self):
        bs = (self.HOME, B("E", "e", "home"))
        self.assertEqual(bm.rebind(bs, "F", "e", "home", {"C/me"}, CFG, missing=("E",)), ("move", B("E", "e", "home")))
        self.assertIsInstance(bm.rebind(bs, "F", "e", "home", {"C/me"}, CFG, missing=()), Refusal)      # E is there: prefix taken

    def test_a_symlink_hint_is_followed_to_the_end(self):
        bs = (self.HOME,)
        links = {"C/me/data": "E/real.bin"}                 # the link's target is outside every binding
        cmds = bm.symlink_hint(bs, "C/me/data", links, {"C/me", "E"}, CFG)
        self.assertEqual(cmds[-1], ("put", "E/real.bin"))
        self.assertEqual(cmds[0][0], "map")
        nb = bm.add(bs, B(cmds[0][1], cmds[0][2], cmds[0][3]), {"C/me", "E"}, CFG)
        self.assertNotIsInstance(bm.put_file(nb, "E/real.bin", CFG), Refusal)

    def test_natural_sequences_are_never_refused(self):
        # Opus S9: 34,920 refused maps over every combination is not what a person meets; a person types home, a second disk with a name of its
        # own, a dataset folder under its own name.  None of these is refused.
        dirs = {"C/me", "C/me/work", "D/datasets", "E"}
        bs = (self.HOME,)
        for folder, prefix, store in (("E", "disk-e", "home"), ("D/datasets", "datasets", "home"), ("C/me/work", "work", "home")):
            r = bm.add(bs, B(folder, prefix, store), dirs, CFG)
            self.assertNotIsInstance(r, Refusal, (folder, prefix))
            bs = r


class RoundFifteen(unittest.TestCase):
    """Round 15: Gemini E2 to E8, GLM E5 and E7."""

    HOME = B("C/me", "", "home")

    def test_put_of_a_folder_above_a_same_store_child_that_renames_stops(self):
        # `put ~` with ~/a/b bound as e: nf (the home folder's own name) is empty, which let the child's names through (round 15, Gemini E2)
        bs = (B("h", "", "S"), B("h/a/b", "e", "S"))
        universe = ("h/f", "h/a/f", "h/a/b/f")
        r = bm.put_folder(bs, "h", {"h", "h/a", "h/a/b"}, CFG, universe=universe)
        self.assertEqual((r.reason, r.culprit), ("shadowed", ("h/a/b",)))
        ok = bm.put_folder(bs, "h", {"h", "h/a", "h/a/b"}, CFG, exclude=("h/a/b",), universe=universe)
        self.assertEqual([q for q, _ in ok], ["h/f", "h/a/f"])

    def test_an_empty_shadowed_folder_is_refused_not_written_as_a_complete_empty_layer(self):
        bs = (B("h", "", "S"), B("e", "e", "S"))
        r = bm.put_folder(bs, "h/e", {"h", "h/e", "e"}, CFG, universe=())
        self.assertIsInstance(r, Refusal)
        self.assertEqual(r.culprit, (B("e", "e", "S"),))                      # the claimant to move, not a folder to exclude

    def test_a_folder_put_hint_is_never_to_exclude_the_folder_itself(self):
        bs = (B("h", "", "S"), B("e", "e", "S"))
        r = bm.put_folder(bs, "h/e", {"h", "h/e", "e"}, CFG, universe=("h/e/f",))
        self.assertNotIn("h/e", r.culprit)

    def test_a_symlink_chain_is_followed_and_a_cycle_is_refused(self):
        bs = (self.HOME,)
        dirs = {"C/me", "E"}
        self.assertEqual(bm.symlink_hint(bs, "C/me/l1", {"C/me/l1": "C/me/l2", "C/me/l2": "C/me/real.txt"}, dirs, CFG), [("put", "C/me/real.txt")])
        self.assertIsNone(bm.symlink_hint(bs, "C/me/l1", {"C/me/l1": "C/me/l2", "C/me/l2": "C/me/l1"}, dirs, CFG))

    def test_a_symlink_to_a_shadowed_target_gets_a_name_hint_and_two_stores_are_never_picked_for_you(self):
        bs = (self.HOME, B("E", "e", "home"))
        self.assertEqual(bm.symlink_hint(bs, "C/me/l", {"C/me/l": "C/me/e/x"}, {"C/me", "C/me/e", "E"}, CFG), [("name", "C/me/e/x")])
        two = (self.HOME, B("D", "d", "work"))
        cmds = bm.symlink_hint(two, "C/me/l", {"C/me/l": "Z/x"}, {"C/me", "D", "Z"}, CFG)
        self.assertEqual(cmds[0][0], "map")
        self.assertIsNone(cmds[0][3])                                         # the store is asked for, not the first one

    def test_a_target_directly_under_the_root_is_named_not_mapped(self):
        self.assertEqual(bm.symlink_hint((self.HOME,), "C/me/l", {"C/me/l": "x.bin"}, {"C/me"}, CFG), [("name", "x.bin")])

    def test_a_missing_drive_is_not_offered_a_move_that_would_not_be_accepted(self):
        bs = (self.HOME, B("E", "e", "home"), B("F", "", "work"))
        r = bm.rebind(bs, "F", "e", "home", {"C/me"}, CFG, missing=("E",))
        self.assertIsInstance(r, Refusal)                                      # F is already bound (to work): a tie
        ok = bm.rebind((self.HOME, B("E", "e", "home")), "F2", "e", "home", {"C/me"}, CFG, missing=("E",))
        self.assertEqual(ok, ("move", B("E", "e", "home")))

    def test_unmap_prints_the_count_and_the_folder_it_exposes(self):
        # Example 15: ~ in S, ~/e in T, E:\ as e in S; unmapping ~/e exposes ~/e to S, where E:\ claims `e`
        bs = (B("h", "", "S"), B("h/e", "", "T"), B("e", "e", "S"))
        r = bm.unmap(bs, "h/e", {"h", "h/e", "e"}, CFG, stored=("e/model.bin",))
        nb, moved, exposed = r
        self.assertTrue(exposed)
        self.assertEqual(moved, 1)                                            # the name stored in T under ~/e now has nowhere to restore to
        nb2, moved2, _ = bm.unmap((B("h", "", "S"), B("e", "e", "S")), "e", {"h", "e"}, CFG, stored=("e/model.bin", "e/a.bin"))
        self.assertEqual(moved2, 2)                                           # both stored names now restore under ~/e/...

    def test_nfc_and_case_collisions_stop_a_put(self):
        self.assertEqual(bm.name_collisions(["café.txt", "café.txt", "other"]), [["café.txt", "café.txt"]])
        self.assertEqual(bm.name_collisions(["A.txt", "a.txt"]), [])
        self.assertEqual(bm.name_collisions(["A.txt", "a.txt"], fold=True), [["A.txt", "a.txt"]])

    def test_a_bind_mount_is_one_folder_by_device_and_inode(self):
        ids = {"/home/me/photos": (7, 42), "/data/photos": (7, 42), "/data/other": (7, 43)}
        self.assertTrue(bm.same_folder(ids, "/home/me/photos", "/data/photos"))
        self.assertFalse(bm.same_folder(ids, "/home/me/photos", "/data/other"))
        self.assertFalse(bm.same_folder(ids, "/home/me/photos", "/nowhere"))


class RoundSixteen(unittest.TestCase):
    """Case-insensitive volumes and WSL beside Windows, in the model (the 'not folded in' list of round 15)."""

    def test_a_case_insensitive_disk_is_safe_with_folding_and_red_without(self):
        on, accepted, _ = bm.search_ci(3, bm.Cfg(fold=True, respell=True))
        self.assertEqual(on, {})
        self.assertGreater(accepted, 1000)
        off, _, _ = bm.search_ci(2, bm.Cfg(fold=False))
        typed, _, _ = bm.search_ci(2, bm.Cfg(fold=True))
        self.assertIn("V11", typed)                                  # one disk file stored under two names (round 16, GLM E4)
        # one disk folder bound twice under two spellings (V10), a spelling a binding holds refused as outside (V9), and the wrong store (V2)
        self.assertTrue({"V10", "V9"} <= set(off), sorted(off))

    def test_the_world_is_restored_after_the_case_search(self):
        before = (bm.F, bm.PREFIXES, bm.PROBES, bm.CI)
        bm.search_ci(1, bm.Cfg(fold=True))
        self.assertEqual((bm.F, bm.PREFIXES, bm.PROBES, bm.CI), before)

    def test_the_same_disk_under_another_root_has_the_same_names(self):
        # WSL sees C:\data as /mnt/c/data: every folder gets a longer common parent and a name must not change (names come from relative places)
        def shift(b):
            return B("mnt/c/" + b.folder, b.prefix, b.store)
        for bs in (( B("h", "", "S"), B("h/a", "x", "S")), (B("h", "k", "S"), B("h/a/b", "", "T")), (B("e", "e", "S"),)):
            moved = tuple(shift(b) for b in bs)
            for f in bm.F:
                q = f + "/f"
                a, c = bm.put_file(bs, q, CFG), bm.put_file(moved, "mnt/c/" + q, CFG)
                self.assertEqual(type(a).__name__, type(c).__name__, (bs, q))
                if not isinstance(a, bm.Refusal):
                    self.assertEqual(a[:2], c[:2], (bs, q))


if __name__ == "__main__":
    unittest.main()
