"""Limits that only get stricter, over ``git_remote_seafile/blob``: how many long functions, uses of another module's private names and catch-all handlers there are.  A count above its
limit fails; a count below it fails too, and says which number to lower: so the gain is kept."""
from __future__ import annotations

import ast
import pathlib
import unittest

BLOB = pathlib.Path(__file__).resolve().parent.parent / "git_remote_seafile" / "blob"
LONG = 60       # lines of one function

LIMITS = {"long functions": 20, "private names of another module": 223, "catch-all handlers": 24}


def count(source: str) -> "dict[str, int]":
    tree = ast.parse(source)
    got = dict.fromkeys(LIMITS, 0)
    modules: "set[str]" = set()                 # names bound to another module of this package
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level:
            if node.module is None or node.module == "":
                modules.update(a.asname or a.name for a in node.names)
            got["private names of another module"] += sum(1 for a in node.names if a.name.startswith("_") and not a.name.startswith("__"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (node.end_lineno or 0) - node.lineno + 1 > LONG:
            got["long functions"] += 1
        elif isinstance(node, ast.Attribute) and node.attr.startswith("_") and not node.attr.startswith("__"):
            owner = node.value
            if not (isinstance(owner, ast.Name) and owner.id in ("self", "cls")):
                got["private names of another module"] += 1
        elif isinstance(node, ast.ExceptHandler):
            names = ast.dump(node.type) if node.type is not None else ""
            if node.type is None or "id='Exception'" in names or "id='BaseException'" in names:
                got["catch-all handlers"] += 1
    return got


class Ratchets(unittest.TestCase):
    def test_no_count_rises_and_a_fallen_one_is_written_down(self):
        total = dict.fromkeys(LIMITS, 0)
        for path in sorted(BLOB.glob("*.py")):
            for name, n in count(path.read_text(encoding="utf-8")).items():
                total[name] += n
        self.assertEqual(total, LIMITS, "above a limit: do not add; below it: lower the number in tests/test_ratchets.py")

    def test_the_counter_counts(self):
        got = count("from .a import _x\ndef f():\n    store._list(1)\n    self._mine()\n    try:\n        pass\n    except Exception:\n        pass\n" + "def g():\n" + "    pass\n" * 61)
        self.assertEqual(got, {"long functions": 1, "private names of another module": 2, "catch-all handlers": 1})


if __name__ == "__main__":
    unittest.main()
