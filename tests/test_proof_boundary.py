"""R1: asking again after ``NotFresh`` is ``blob/proof.py``'s job.  A handler of ``NotFresh`` inside a loop anywhere else is a second retry shape; the list below may only shrink."""
from __future__ import annotations

import ast
import collections
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from git_remote_seafile.blob import freshness, proof  # noqa: E402

#: each one sorts folders inside one attempt or one sweep (keep the others, mark this one); none of them takes a new root to try the same thing again
ALLOWED = {("overlay_gc.py", "attempt"): 1, ("overlay_gc.py", "_collect_copies"): 1}


def retry_handlers(source: str) -> "list[str]":
    """The function of every ``except ... NotFresh`` that sits inside a loop."""
    found: "list[str]" = []

    def walk(node: ast.AST, function: str, looping: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function, looping = node.name, False
        elif isinstance(node, (ast.For, ast.While)):
            looping = True
        elif isinstance(node, ast.ExceptHandler) and looping and node.type is not None and "NotFresh" in ast.dump(node.type):
            found.append(function)
        for child in ast.iter_child_nodes(node):
            walk(child, function, looping)

    walk(ast.parse(source), "", False)
    return found


class Boundary(unittest.TestCase):
    def test_only_proof_loops_on_not_fresh(self):
        got: "collections.Counter[tuple[str, str]]" = collections.Counter()
        for path in sorted((ROOT / "git_remote_seafile" / "blob").glob("*.py")):
            if path.name != "proof.py":
                got.update((path.name, function) for function in retry_handlers(path.read_text(encoding="utf-8")))
        self.assertEqual(dict(got), ALLOWED)

    def test_the_scan_sees_a_new_loop(self):
        self.assertEqual(retry_handlers("def f():\n    for i in r:\n        try:\n            g()\n        except freshness.NotFresh:\n            pass\n"), ["f"])


def _fails(times: int) -> "tuple[list[int], object]":
    calls: "list[int]" = []

    def attempt() -> str:
        calls.append(1)
        if len(calls) <= times:
            raise freshness.NotFresh(f"try {len(calls)}")
        return "read"

    return calls, attempt


class Loops(unittest.TestCase):
    def test_again_returns_the_first_proof_and_runs_between_only_before_a_further_try(self):
        calls, attempt = _fails(2)
        between: "list[int]" = []
        self.assertEqual(proof.again(attempt, 3, lambda: between.append(1)), "read")          # type: ignore[arg-type]
        self.assertEqual((len(calls), len(between)), (3, 2))

    def test_again_lets_the_last_one_out(self):
        calls, attempt = _fails(9)
        between: "list[int]" = []
        with self.assertRaisesRegex(freshness.NotFresh, "try 3"):
            proof.again(attempt, 3, lambda: between.append(1))                               # type: ignore[arg-type]
        self.assertEqual(len(between), 2)

    def test_while_progressing_counts_only_tries_that_added_nothing(self):
        held = [0]
        calls: "list[int]" = []

        def attempt() -> None:
            calls.append(1)
            if len(calls) % 5 == 0:
                held[0] += 1
            if len(calls) < 30:
                raise freshness.NotFresh("busy")

        with mock.patch("time.sleep"):
            proof.while_progressing(attempt, lambda: held[0], lambda exc: exc)
        self.assertEqual(len(calls), 30)
        calls.clear()
        with mock.patch("time.sleep"), self.assertRaises(KeyError):
            proof.while_progressing(lambda: _raise(calls), lambda: 0, lambda exc: KeyError())
        self.assertEqual(len(calls), proof.STALL_TRIES)


def _raise(calls: "list[int]") -> None:
    calls.append(1)
    raise freshness.NotFresh("busy")


if __name__ == "__main__":
    unittest.main()
