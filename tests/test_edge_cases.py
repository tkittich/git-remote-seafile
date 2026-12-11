"""The edge-case catalogue (EDGE_CASES.md) and the tests that pin its LIMIT rows.

Two kinds of test:

* ``CatalogueTests`` keep the page honest: every ``module::Class::test`` it names exists, and every bare
  module it names is a file in ``tests/``.  A row that points at a renamed or deleted test fails here,
  so the page cannot drift into a list of promises nobody checks.
* ``EdgeCaseTests`` pin what the tool does today in the cases that LIMITATIONS.md admits it cannot
  prevent.  They are *characterisation* tests: when a better design removes a limit, the matching test
  is turned around (and the row's class changed), not deleted.
"""

from __future__ import annotations

import ast
import pathlib
import re
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))



TESTS = pathlib.Path(__file__).resolve().parent
PAGE = TESTS.parent / "EDGE_CASES.md"
#: Names the page carries that this branch has no test for (0.10 tests not ported, features 0.12 removed).  May only shrink.
NOT_PORTED = TESTS / "edge_cases_not_ported.txt"


def _not_ported() -> set[str]:
    lines = NOT_PORTED.read_text(encoding="utf-8").splitlines()
    return {line.strip() for line in lines if line.strip() and not line.startswith("#")}


def _index() -> set[tuple[str, str, str]]:
    found = set()
    for path in TESTS.glob("test_*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ClassDef):
                for fn in node.body:
                    if isinstance(fn, ast.FunctionDef) and fn.name.startswith("test"):
                        found.add((path.stem, node.name, fn.name))
    return found


class CatalogueTests(unittest.TestCase):
    def test_every_test_the_page_names_exists(self):
        text = PAGE.read_text(encoding="utf-8")
        have = _index()
        missing, last, named = [], None, set()
        for ref in re.findall(r"(?:[a-z0-9_]+|\.\.\.)::(?:[A-Za-z0-9_]+::)?[A-Za-z0-9_]+", text):
            parts = ref.split("::")
            if parts[0] == "...":                      # "...::test_x" repeats the previous module and class
                if last is None:
                    missing.append(ref)
                    continue
                parts = [last[0], last[1], parts[-1]]
            if len(parts) != 3:
                continue
            last = (parts[0], parts[1])
            named.add("::".join(parts))
            if tuple(parts) not in have and "::".join(parts) not in _not_ported():
                missing.append(ref)
        self.assertEqual(missing, [], "EDGE_CASES.md names tests that do not exist")
        listed = {n for n in _not_ported() if "::" in n}
        self.assertEqual(sorted(n for n in listed if tuple(n.split("::")) in have), [],
                         "these exist now: delete them from tests/edge_cases_not_ported.txt")
        self.assertEqual(sorted(listed - named), [], "the page no longer names these: delete them from tests/edge_cases_not_ported.txt")

    def test_every_bare_module_the_page_names_is_a_test_file(self):
        text = PAGE.read_text(encoding="utf-8")
        files = {p.stem for p in TESTS.glob("test_*.py")}
        missing = []
        for token in re.findall(r"`(test_[a-z0-9_]+)`", text):
            if token not in files and f"module:{token}" not in _not_ported():
                missing.append(token)
        self.assertEqual(missing, [])
        for token in (n.removeprefix("module:") for n in _not_ported() if n.startswith("module:")):
            self.assertNotIn(token, files, f"{token} exists now: delete it from tests/edge_cases_not_ported.txt")

    def test_every_row_has_an_id_that_is_used_once(self):
        text = PAGE.read_text(encoding="utf-8")
        ids = re.findall(r"^\| ([A-Z]\d+) \|", text, re.M)
        self.assertGreater(len(ids), 60)
        self.assertEqual(sorted(i for i in set(ids) if ids.count(i) > 1), [])




if __name__ == "__main__":
    unittest.main()
