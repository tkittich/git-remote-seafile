"""The rows of ``tools/guard_mutations.py`` are read, not run, here: each pattern still matches exactly once in its file and each names a test that exists.  A row that rots is a guard
nobody checks any more (round 4 found 34 of them).  Running the rows is ``python tools/guard_mutations.py``; this is the part that is cheap enough for every commit."""

from __future__ import annotations

import ast
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _rows() -> "list[tuple]":
    tree = ast.parse((ROOT / "tools" / "guard_mutations.py").read_text(encoding="utf-8"))
    env = {"T": "tests.test_blob_round6b.", "B": "git_remote_seafile/blob/"}
    for node in tree.body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "M":
            return list(eval(compile(ast.Expression(node.value), "M", "eval"), env))  # noqa: S307 - our own table of literals
    raise AssertionError("no table M in tools/guard_mutations.py")


def _resolves(name: str) -> bool:
    """Whether unittest finds *name*.  Asked of the loader, not of the text: a method that moved to another class of the same module is still in the file,
    and its row then "fails" whatever the guard does, which an ``error_ok`` row hides."""
    if not name.startswith("tests."):          # the tool runs ``python -m unittest <name>`` from the root: without it the import fails and the row proves nothing
        return False
    queue = [unittest.TestLoader().loadTestsFromName(name)]
    found = 0
    while queue:
        item = queue.pop()
        if isinstance(item, unittest.TestSuite):
            queue += list(item)
        elif type(item).__name__ == "_FailedTest":
            return False
        else:
            found += 1
    return found > 0


class TheRowsStillMatch(unittest.TestCase):
    def test_importing_the_tool_changes_no_file(self):
        """W367: it ran its rows on import, and a run stopped partway left a source file mutated."""
        tree = ast.parse((ROOT / "tools" / "guard_mutations.py").read_text(encoding="utf-8"))
        runs = [type(node).__name__ for node in tree.body
                if isinstance(node, (ast.For, ast.While, ast.Try, ast.With, ast.Expr)) and not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant))]
        self.assertEqual(runs, [], "move it into main()")

    def test_every_pattern_matches_once_and_every_test_exists(self):
        problems: "list[str]" = []
        for n, (path, old, _new, test, *_flags) in enumerate(_rows()):
            full = ROOT / path
            candidates = [full]
            if full.name == "client.py":                                  # split into client_*.py: the guard is followed there
                candidates += sorted(full.parent.glob("client_*.py"))
            found = sum(c.read_text(encoding="utf-8").replace("\r\n", "\n").count(old) for c in candidates if c.exists())
            if found != 1:
                problems.append(f"row {n}: the pattern matches {found} times in {path}")
            if not _resolves(test):
                problems.append(f"row {n}: there is no test {test}")
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
