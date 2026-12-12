"""Every writer of the log says which entry it started from (class S of ROOT_CLASSES.md).

``repolog.commit(..., started_from=...)`` refuses to write on a log that no longer holds the entry the writer built its work on (a library restore under a
running command, design 3.6.8).  Round 1 of the release reviews found that only the push passed it; this keeps every caller honest.  A caller that
cannot know a starting entry (none yet) is listed with the reason."""
from __future__ import annotations

import ast
import pathlib
import unittest

PACKAGE = pathlib.Path(__file__).resolve().parent.parent / "git_remote_seafile"
#: (file, function) -> why no starting entry is passed
EXEMPT: "dict[tuple[str, str], str]" = {}


def callers() -> "list[tuple[str, str, bool]]":
    found: "list[tuple[str, str, bool]]" = []
    for path in sorted(PACKAGE.rglob("*.py")):
        rel = path.relative_to(PACKAGE).as_posix()

        def walk(node: ast.AST, function: str, rel: str = rel) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                function = node.name
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "commit" \
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "repolog":
                found.append((rel, function, any(k.arg == "started_from" for k in node.keywords)))
            for child in ast.iter_child_nodes(node):
                walk(child, function)

        walk(ast.parse(path.read_text(encoding="utf-8")), "<module>")
    return found


class EveryCommitSaysWhereItStarted(unittest.TestCase):
    def test_every_caller_passes_started_from_or_is_listed(self):
        missing = sorted((rel, fn) for rel, fn, ok in callers() if not ok and (rel, fn) not in EXEMPT)
        self.assertEqual(missing, [], "a writer of the log must pass started_from=repolog.start_of(head) (or be listed here with why it cannot)")

    def test_there_are_callers_at_all(self):
        self.assertGreater(len(callers()), 8)


if __name__ == "__main__":
    unittest.main()
