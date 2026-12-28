"""ARCHITECTURE.md is held to the code, and the connections it describes only become fewer.

A map written by hand is out of date in a week and is believed all the same.  So the index is made from the code, every function the page names must exist, and the
modules that rely on a shared rule are counted here: a new one fails until somebody has read the rule and added the module.
"""

from __future__ import annotations

import ast
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import module_map  # noqa: E402

#: imports from the lower part into the two tools, and between the two.  Only fewer: what two parts need belongs in the lowest part
CROSSINGS = {
    ("blob.cli_common", "snapshot.payload_guards"),
    ("blob.cli_put", "snapshot.prewrite"),
    ("blob.cli_put", "snapshot.stage"),
    ("blob.cli_read", "snapshot.payload_restore"),
    ("blob.cli_status", "snapshot.payload_guards"),
    ("blob.hashcache", "snapshot.payload_guards"),
    ("blob.hashcache", "snapshot.payload_manifest"),
    ("blob.hashcache", "snapshot.payload_restore"),
    ("blob.hashcache", "snapshot.payload_upload"),
    ("blob.names", "snapshot.payload_restore"),
    ("blob.opening", "snapshot.payload_guards"),
    ("blob.overlay_put", "snapshot.climb"),
    ("blob.store", "snapshot.common"),
    ("blob.store", "snapshot.payload_repair"),
    ("blob.store", "snapshot.payload_upload"),
    ("cli", "snapshot.cli"),
    ("client", "snapshot.climb"),
    ("doctor2", "blob.store"),
    ("remote2", "blob.cache"),
    ("remote2", "snapshot.gitrun"),
    ("snapshot.lock", "blob.cache"),
    ("snapshot.payload_restore", "blob.store"),
    ("upgrade2", "snapshot.payload_guards"),
}
#: how many modules each group holds in which every module reaches every other through its imports.  Only smaller
GROUPS = [35, 5, 4, 2]

_NAME = re.compile(r"`([A-Za-z_][\w.]*)`")
_RULE = re.compile(r"^### (3\.\d+ .+)\n\n(.+)\n\n- \*\*Asked through:\*\* (.+)\n- \*\*Used by:\*\* (.+)\n- \*\*Held by:\*\* (.+)$", re.M)


class Page(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.known = module_map.modules()
        cls.graph = module_map.imports(cls.known)
        cls.page = (ROOT / "ARCHITECTURE.md").read_text(encoding="utf-8")

    def section(self, number: int) -> str:
        return self.page.split(f"\n## {number}. ", 1)[1].split("\n## ", 1)[0]


class TheMapIsTrue(Page):
    def test_every_module_says_what_it_does(self) -> None:
        self.assertEqual([m for m, tree in self.known.items() if not module_map.says(m, tree)], [], "give the module a docstring: its first sentence is its line in ARCHITECTURE.md")

    def test_the_index_is_what_the_code_gives(self) -> None:
        self.assertEqual(module_map.written(self.page), module_map.index(self.known), "run python tools/module_map.py --write")

    def test_every_function_to_look_for_first_exists(self) -> None:
        cells = [row.split("|")[2] for row in self.section(2).splitlines() if row.startswith("| ") and not row.startswith(("| :", "| The job"))]
        self.assertGreater(len(cells), 20)
        for cell in cells:
            names = _NAME.findall(cell)
            self.assertTrue(names, cell)
            for name in names:
                with self.subTest(name):
                    self.assertTrue(module_map.defines(self.known, name), f"{name} is gone or was renamed")


class TheSharedRules(Page):
    def rules(self) -> "list[tuple[str, ...]]":
        found = _RULE.findall(self.page)
        self.assertEqual(len(found), len(re.findall(r"^### 3\.", self.page, re.M)), "a rule is not written as the others are")
        self.assertGreater(len(found), 10)
        return found

    def test_each_names_every_module_that_uses_it(self) -> None:
        for title, _text, asked, used, _held in self.rules():
            with self.subTest(title):
                names = _NAME.findall(asked)
                self.assertTrue(names)
                for name in names:
                    self.assertTrue(module_map.defines(self.known, name), f"{name} is gone or was renamed")
                users = set().union(*(module_map.users(self.known, name) for name in names))
                self.assertEqual(sorted(_NAME.findall(used)), sorted(users), f"read rule {title} in ARCHITECTURE.md, then bring its 'Used by' up to date")

    def test_each_names_tests_that_exist(self) -> None:
        for title, _text, _asked, _used, held in self.rules():
            files = re.findall(r"`(tests/\w+\.py)`", held)
            self.assertTrue(files, title)
            self.assertEqual([f for f in files if not (ROOT / f).is_file()], [], title)


class TheConnectionsOnlyBecomeFewer(Page):
    def test_between_the_parts(self) -> None:
        now = {(a, b) for a, uses in self.graph.items() for b in uses if module_map.part_of(b) and module_map.part_of(a) != module_map.part_of(b)}
        self.assertEqual(sorted(now - CROSSINGS), [], "a new import from one part into another: put what both need into the lowest part")
        self.assertEqual(sorted(CROSSINGS - now), [], "gone: take it out of CROSSINGS")

    def test_in_the_groups_that_all_reach_each_other(self) -> None:
        groups = module_map.cycles(self.graph)
        self.assertEqual([len(g) for g in groups], GROUPS, f"larger or one more: an import closed a circle; smaller: lower GROUPS. Now: {groups}")

    def test_and_there_is_none_while_modules_are_loaded(self) -> None:
        self.assertEqual(module_map.cycles(module_map.imports(self.known, at_import=True)), [])


class TheReaderOfTheCode(unittest.TestCase):
    """The checks above are worth what this finds."""

    SOURCES = {"low": "def f(): pass\nLIMIT: int = 1\nclass C:\n    def m(self): pass\n",
               "a": "from .low import f as g\nfrom . import low as l\ndef x():\n    from .part import b\n    b.y()\n",
               "part.__init__": "", "part.b": "from .. import low\nfrom ..a import x\ndef y(o):\n    low.f()\n    o.m()\n",
               "typed": "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from . import low\n", "words": "'''low.f'''\ndef f(low): low.f()\n"}

    def setUp(self) -> None:
        self.known = {name: ast.parse(text) for name, text in self.SOURCES.items()}

    def test_finds_imports_wherever_they_stand(self) -> None:
        self.assertEqual(module_map.imports(self.known), {"low": set(), "a": {"low", "part.b"}, "part.__init__": set(), "part.b": {"low", "a"}, "typed": set(), "words": set()})
        self.assertEqual(module_map.imports(self.known, at_import=True)["a"], {"low"})

    def test_finds_circles(self) -> None:
        self.assertEqual(module_map.cycles(module_map.imports(self.known)), [["a", "part.b"]])
        self.assertEqual(module_map.cycles(module_map.imports(self.known, at_import=True)), [])

    def test_finds_who_uses_a_name(self) -> None:
        self.assertEqual(module_map.users(self.known, "low.f"), {"a", "part.b"})
        self.assertEqual(module_map.users(self.known, "low.C.m"), {"part.b"})
        self.assertEqual([module_map.defines(self.known, n) for n in ("low.f", "low.LIMIT", "low.C.m", "low.g", "low.C.n", "gone.f", "low")], [True, True, True, False, False, False, False])

    def test_takes_the_first_sentence_and_no_reference_to_a_design(self) -> None:
        self.assertEqual(module_map.says("p.x", ast.parse('"""x.py - Reads ``a|b`` (STORE.md D3): the **one** place. More.\n\nLast."""')), "Reads `a\\|b`: the one place")
        self.assertEqual(module_map.says("x", ast.parse("y = 1")), "")


if __name__ == "__main__":
    unittest.main()
