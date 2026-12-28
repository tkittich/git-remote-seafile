"""A delete touches nothing another machine does while it runs, and does not say "deleted" of what still shows (W592)."""
from __future__ import annotations

import hashlib
import pathlib
import random
import sys
import unittest
from collections.abc import Callable
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_hk import _WithAStore  # noqa: E402

from git_remote_seafile.blob import overlay_ops as ops  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402

REAL = op.OverlayWriter.write_record


class ADelete(_WithAStore):
    def setUp(self) -> None:
        super().setUp()
        self.other = op.OverlayWriter(self.store, "m2")

    def put(self, writer: op.OverlayWriter, name: str, data: bytes) -> None:
        f = self.work / f"src-{name.replace('/', '_')}"
        f.write_bytes(data)
        stored = writer.put([op.FileSpec(name, f, 1)])
        self.assertTrue(stored.stored, stored)

    def outranking(self, name: str) -> None:
        """Two puts of *name* by the other machine: the second outranks a record whose ``seq`` was taken before both, whatever the ids are."""
        for n in range(2):
            self.put(self.other, name, b"%s, version %d" % (name.encode(), n))

    def undo(self, name: str) -> "set[str]":
        targets = ops.targets_for(self.other.read_store(), name=name)
        return {p for one in ops.undo(self.other, targets, machine="m2") for p in one.back}

    def delete(self, before: "Callable[[], object]", after: "Callable[[], object]", *paths: str) -> "list[ops.Deleted]":
        """``delete`` by the first machine; the other machine does *before* right before the first record is written, and *after* right after the last, five seconds apart."""
        left = [len(paths)]

        def write(writer: op.OverlayWriter, kind: str, obj: "dict[str, object]") -> op.Written:
            if writer is not self.writer or kind != "delete":
                return REAL(writer, kind, obj)
            self.stub.clock += 5
            if left[0] == len(paths):
                before()
                self.stub.clock += 5
            left[0] -= 1
            done = REAL(writer, kind, obj)
            if left[0] == 0:
                self.stub.clock += 5
                after()
                self.stub.clock += 5
            return done
        with mock.patch.object(op.OverlayWriter, "write_record", write):
            return ops.delete(self.writer, paths=list(paths), layers=[], machine="m1")

    def view(self, top: str = "d") -> "set[str]":
        return {p for p in self.writer.read_store().view_entries() if p == top or p.startswith(top + "/")}

    def test_that_missed_a_newer_file_says_so_and_a_second_one_hides_it(self) -> None:
        self.put(self.writer, "d/a.txt", b"old")
        self.put(self.writer, "d/b.txt", b"b")
        d, = self.delete(lambda: self.outranking("d/a.txt"), lambda: None, "d")
        self.assertFalse(d.hidden or d.tied or d.undone)
        self.assertEqual((d.part, d.still, d.also), (1, ["d/a.txt"], []))
        self.assertEqual(self.view(), {"d/a.txt"})
        self.assertEqual(len(self.writer.read_store().deletes), 1, "nothing is hidden that the person was not asked about")
        d, = self.delete(lambda: None, lambda: None, "d")
        self.assertTrue(d.hidden)
        self.assertEqual(self.view(), set())
        self.undo("d")
        self.assertEqual(self.view(), {"d/a.txt", "d/b.txt"})

    def test_names_what_it_hides_that_was_stored_meanwhile(self) -> None:
        """One put by the other machine has the record's own ``seq``, and the ids decide: hidden, it was called deleted and nobody was told."""
        ends: "set[bool]" = set()
        for n in range(40):
            top = f"t{n}"
            self.put(self.writer, f"{top}/a.txt", b"old %d" % n)
            self.put(self.writer, f"{top}/b.txt", b"b %d" % n)
            d, = self.delete(lambda n=n, top=top: self.put(self.other, f"{top}/a.txt", b"new %d" % n), lambda: None, top)
            shows = self.view(top) == {f"{top}/a.txt"}
            ends.add(shows)
            self.assertEqual((d.hidden, d.also), (False, []) if shows else (True, [f"{top}/a.txt"]))
            if not shows:
                self.assertEqual(self.undo(f"{top}/a.txt"), {f"{top}/a.txt"})
                self.assertEqual(self.writer.read_store().view()[f"{top}/a.txt"], hashlib.sha256(b"new %d" % n).hexdigest())
        self.assertEqual(ends, {True, False}, "setup: both orders of the ids were seen")

    def test_names_what_it_hides_that_was_brought_back_meanwhile(self) -> None:
        self.put(self.writer, "d/a.txt", b"a")
        self.put(self.writer, "d/x.txt", b"x")
        ops.delete(self.writer, paths=["d/x.txt"], layers=[], machine="m1")
        self.stub.clock += 5
        d, = self.delete(lambda: self.assertEqual(self.undo("d/x.txt"), {"d/x.txt"}), lambda: None, "d")
        self.assertEqual((d.hidden, d.also, self.view()), (True, ["d/x.txt"], set()))
        self.undo("d/x.txt")
        self.assertEqual(self.view(), {"d/x.txt"})

    def test_does_not_name_what_the_other_machine_deleted_itself(self) -> None:
        for by_layer in (False, True):
            for n in range(12):          # a layer's delete outranks ours or not by its id
                top = f"o{n}{by_layer}"
                with self.subTest(top):
                    self.put(self.writer, f"{top}/a.txt", b"old")

                    def before(top: str = top, by_layer: bool = by_layer) -> None:
                        self.put(self.other, f"{top}/x.txt", b"x")
                        layer = max(self.other.read_store().valid_layers(), key=lambda x: x.key).id
                        ops.delete(self.other, paths=[] if by_layer else [f"{top}/x.txt"], layers=[layer] if by_layer else [], machine="m2")
                    d, = self.delete(before, lambda: None, top)
                    self.assertEqual((d.hidden, d.also), (True, []))

    def test_that_hid_all_there_was_says_so_whatever_was_stored_after_it(self) -> None:
        self.put(self.writer, "d/a.txt", b"old")
        d, = self.delete(lambda: self.outranking("d/a.txt"), lambda: self.outranking("d/a.txt"), "d")
        self.assertTrue(d.hidden)
        self.assertEqual(self.view(), {"d/a.txt"})

    def test_leaves_what_was_brought_back_from_an_older_delete_meanwhile(self) -> None:
        self.put(self.writer, "d/a.txt", b"old")

        def before() -> None:
            self.outranking("d/a.txt")
            self.put(self.other, "d/x.txt", b"precious")
            ops.delete(self.other, paths=["d/x.txt"], layers=[], machine="m2")
        self.delete(before, lambda: self.assertEqual(self.undo("d/x.txt"), {"d/x.txt"}), "d")
        self.assertIn("d/x.txt", self.view())

    def test_leaves_what_was_brought_back_one_by_one(self) -> None:
        for name in ("d/a.txt", "d/b.txt"):
            self.put(self.writer, name, name.encode())
        self.delete(lambda: self.outranking("d/a.txt"), lambda: [self.undo("d/b.txt"), self.undo("d/a.txt")], "d")
        self.assertEqual(self.view(), {"d/a.txt", "d/b.txt"})

    def test_of_a_folder_and_one_in_it_leaves_what_was_put_after_them(self) -> None:
        self.put(self.writer, "d/s/a.txt", b"old")
        self.delete(lambda: self.outranking("d/s/a.txt"), lambda: self.outranking("d/s/later.txt"), "d", "d/s")
        self.assertIn("d/s/later.txt", self.view())

    def test_in_any_order_of_what_two_machines_do(self) -> None:
        """What the other machine is told is stored or back after the record is written stays visible, unless it deletes it again; and "deleted" is said only when all that was there before is hidden."""
        said: "set[bool]" = set()
        for seed in range(60):
            rng, top = random.Random(seed), f"s{seed}"
            names = [f"{top}/{x}" for x in "abc"]
            for name in names:
                self.put(self.writer, name, b"old " + name.encode())
            told: "tuple[set[str], set[str]]" = (set(), set())

            def act(at: int, rng: random.Random = rng, names: "list[str]" = names, top: str = top, told: "tuple[set[str], set[str]]" = told, seed: int = seed) -> None:
                for _ in range(rng.randrange(4)):
                    what, name = rng.choice(("put", "put", "undo", "delete")), rng.choice([*names, f"{top}/new", top])
                    if what == "undo":
                        try:
                            told[at].update(self.undo(name))
                        except ops.OpsRefusal:          # nothing to bring back
                            pass
                    elif what == "delete":
                        if name in {top, *self.view(top)}:
                            ops.delete(self.other, paths=[name], layers=[], machine="m2")
                            told[at].difference_update({p for p in told[at] if name in (p, top)})
                    elif name != top:
                        for n in range(2):
                            self.put(self.other, name, b"%d %d %d %d" % (seed, at, n, rng.randrange(10**9)))
                        told[at].add(name)
                    self.stub.clock += 2
            with self.subTest(seed):
                d, = self.delete(lambda: act(0), lambda: act(1), top)
                self.assertLessEqual(told[1], self.view(top), d)
                said.add(d.hidden)
                if d.hidden:
                    self.assertLessEqual(self.view(top), told[1], d)
        self.assertEqual(said, {True, False}, "setup: both answers were seen")


if __name__ == "__main__":
    unittest.main()
