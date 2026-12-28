"""R1: asking again after ``NotFresh`` is ``blob/proof.py``'s job.  A handler of ``NotFresh`` inside a loop anywhere else is a second retry shape; the list below may only shrink."""
from __future__ import annotations

import ast
import collections
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import cooldown  # noqa: E402
from git_remote_seafile.blob import freshness, proof  # noqa: E402

#: each one sorts folders inside one attempt or one sweep (keep the others, mark this one); none of them takes a new root to try the same thing again.  ``_entries_after`` asks one folder a second time after its own write; it decides nothing from a miss
ALLOWED = {("overlay_gc.py", "attempt"): 1, ("overlay_put.py", "_entries_after"): 1}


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


def calls_of(source: str, names: "set[str]") -> "list[tuple[str, str]]":
    """(function, name) of every call of one of *names*."""
    found: "list[tuple[str, str]]" = []

    def walk(node: ast.AST, function: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        elif isinstance(node, ast.Call):
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if name in names:
                found.append((function, name))
        for child in ast.iter_child_nodes(node):
            walk(child, function)

    walk(ast.parse(source), "")
    return found


class Makers(unittest.TestCase):
    """``NewType`` is a label anyone can apply (round 37, F2): so who applies it is listed."""

    def test_only_the_proofs_make_what_a_delete_is_decided_from(self):
        got = sorted((path.name, *call) for path in (ROOT / "git_remote_seafile" / "blob").glob("*.py")
                     for call in calls_of(path.read_text(encoding="utf-8"), {"Settled", "Reread", "_reread_keep"}))
        self.assertEqual(got, [("overlay_gc.py", "_reread_keep", "Reread"), ("overlay_gc.py", "_run", "Settled"), ("overlay_gc.py", "_run", "_reread_keep"), ("overlay_gc.py", "_settle", "Settled")])

    def test_not_fresh_has_no_other_name(self):
        for path in (ROOT / "git_remote_seafile").rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.ImportFrom):
                    self.assertEqual([a.asname for a in node.names if a.name == "NotFresh" and a.asname], [], path)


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

    def test_again_waits_longer_each_time_and_as_often_as_the_other_loop(self):
        """W630: three tries without a pause fell into one commit of another writer, and two of 400 puts beside a housekeeper refused."""
        calls, attempt = _fails(proof.STALL_TRIES - 1)
        with cooldown.faked_sleep() as waits:
            self.assertEqual(proof.again(attempt), "read")          # type: ignore[arg-type]
        self.assertEqual((len(waits), waits), (proof.STALL_TRIES - 1, sorted(waits)))
        self.assertGreater(sum(waits), 5)

    def test_while_progressing_counts_only_tries_that_added_nothing(self):
        held = [0]
        calls: "list[int]" = []

        def attempt() -> None:
            calls.append(1)
            if len(calls) % 5 == 0:
                held[0] += 1
            if len(calls) < 30:
                raise freshness.NotFresh("busy")

        with cooldown.faked_sleep():
            proof.while_progressing(attempt, lambda: held[0], lambda exc: exc)
        self.assertEqual(len(calls), 30)
        calls.clear()
        with cooldown.faked_sleep(), self.assertRaises(KeyError):
            proof.while_progressing(lambda: _raise(calls), lambda: 0, lambda exc: KeyError())
        self.assertEqual(len(calls), proof.STALL_TRIES)


def _raise(calls: "list[int]") -> None:
    calls.append(1)
    raise freshness.NotFresh("busy")


if __name__ == "__main__":
    unittest.main()
