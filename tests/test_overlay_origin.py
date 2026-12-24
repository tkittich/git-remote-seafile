"""The copied-store guard of round 40: a late parent, the ``origin`` record, and the late layers a put replaced itself."""
from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

from git_remote_seafile.blob import format_v1 as fmt  # noqa: E402
from git_remote_seafile.blob import overlay as ov  # noqa: E402

DAY = 86400


def layer(seq: int, parents: "list[str]", expires: int, **more: object) -> "tuple[str, bytes, str]":
    obj = {"v": 1, "kind": "layer", "seq": seq, "parents": sorted(parents), "expires": expires, "machine": "m", "complete": [],
           "links": {"skipped": [], "followed": []}, "tree": {"": {"mtime_ns": 0, "entries": [[f"f{seq}", "f", 1, 0, 0, "a" * 64]]}}, **more}
    return fmt.encode("layer", obj)


def origin(seq: int = 1) -> "tuple[str, bytes, str]":
    return fmt.encode("setting", {"v": 1, "kind": "setting", "seq": seq, "nonce": "0" * 16, "name": "origin", "value": "x", "machine": "m"})


def verdict(*rows: "tuple[tuple[str, bytes, str], int]") -> str:
    return ov.load([(made[0], at, made[1]) for made, at in rows]).verdict(None)[0]


class TheGuard(unittest.TestCase):
    def test_a_late_layer_that_is_a_parent_was_listed_again(self):
        a = layer(1, [], 100)
        b = layer(2, [a[2]], 10_000)
        self.assertEqual(verdict((a, 500), (b, 600)), "refuse")
        self.assertIn("listed after its expires", ov.load([(made[0], at, made[1]) for made, at in ((a, 500), (b, 600))]).verdict(None)[1])

    def test_a_born_late_layer_is_nobodys_parent_and_refuses_nothing(self):
        late = layer(1, [], 100)
        good = layer(2, [], 10_000)
        self.assertEqual(verdict((late, 500), (good, 600)), "free")

    def test_an_origin_listed_after_a_deadline_refuses_though_one_layer_is_late_and_many_are_not(self):
        old = layer(2, [], 100)
        new = [(layer(10 + n, [], 100_000), 900 + n) for n in range(30)]
        self.assertEqual(verdict((old, 500), *new), "free")                         # the count alone is diluted
        self.assertEqual(verdict((origin(), 500), (old, 500), *new), "refuse")

    def test_an_origin_listed_before_every_deadline_says_nothing(self):
        late = layer(2, [], 100)
        self.assertEqual(verdict((origin(), 50), (late, 500), (layer(3, [], 10_000), 600)), "free")

    def test_late_layers_a_restart_replaced_are_not_counted(self):
        late = [layer(n, [], 100) for n in range(1, 8)]
        plain = layer(20, [], 10_000)
        replacing = layer(20, [], 10_000, supersedes=sorted(x[2] for x in late))
        self.assertEqual(verdict(*((x, 500) for x in late), (plain, 600)), "refuse")
        self.assertEqual(verdict(*((x, 500) for x in late), (replacing, 600)), "free")

    def test_a_bad_supersedes_is_not_a_record(self):
        with self.assertRaises(fmt.FormatError):
            layer(1, [], 100, supersedes=["nope"])


class FoldersHideNothing(unittest.TestCase):
    def test_a_newer_empty_folder_at_the_name_of_a_file_does_not_hide_the_file(self):
        """A layer that is not complete there (a place's put) records a folder where an older layer has a file: the file view must be what it was without folders."""
        def made(seq: int, tree: "dict[str, object]") -> "tuple[str, bytes, str]":
            return fmt.encode("layer", {"v": 1, "kind": "layer", "seq": seq, "parents": [], "expires": 10_000, "machine": "m", "complete": [], "links": {"skipped": [], "followed": []}, "tree": tree})

        old = made(1, {"": {"mtime_ns": 0, "entries": [["p", "f", 1, 0, 0, "a" * 64]]}})
        new = made(2, {"": {"mtime_ns": 0, "entries": [["p", "d"]]}, "p": {"mtime_ns": 7, "entries": []}})
        files, folders = ov.load([(old[0], 500, old[1]), (new[0], 600, new[1])]).reading()
        self.assertEqual(list(files), ["p"])
        self.assertNotIn("p", folders)


class ANewStore(_Cli):
    def settings(self) -> "list[object]":
        return [x for x in self.writer.read_store().settings if x.obj["name"] == "origin"]

    def test_the_first_put_writes_the_origin_once_and_before_its_layer(self):
        self.ok("init", ADDRESS)
        self.write("a.txt", b"alpha")
        self.ok("put", "a.txt")
        self.write("b.txt", b"bravo")
        self.ok("put", "b.txt")
        st = self.writer.read_store()
        self.assertEqual(len(self.settings()), 1)
        self.assertLess(self.settings()[0].obj["seq"], min(x.obj["seq"] for x in st.layers))

    def test_a_store_that_already_has_layers_gets_none(self):
        self.ok("init", ADDRESS)
        self.write("a.txt", b"alpha")
        self.ok("put", "a.txt")
        for key in [k for k in self.stub.files[self.rid] if "/settings/" in k]:
            del self.stub.files[self.rid][key]
        self.write("b.txt", b"bravo")
        self.ok("put", "b.txt")
        self.assertEqual(self.settings(), [])


if __name__ == "__main__":
    unittest.main()
