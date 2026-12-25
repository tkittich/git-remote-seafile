"""Every writer of the repository log, and the rules each one keeps (round 8, Opus item 6.5; class S).

``repolog.commit`` writes an entry on the newest state.  Whoever calls it carries rules that ``commit`` cannot check for it: it must not build on a log that a library restore has put back
(``started_from``), a writer that changes the packs must list them again before it writes (the packs on the server are the truth, not the ones it read earlier), and one that moves refs must
have judged reachability.  A new writer is a decision about each, so the set of callers is a table, and the one rule that can be read from the code (``started_from``) is read.

Rules, per row: ``started_from`` (the call passes the head it built its work on), ``lists_again`` (it lists the pack folder again just before the entry), ``own_entry_only`` (it changes
nothing that depends on the packs or refs, so the rule does not apply).  ``OPEN`` would be a known gap with its ledger row; none is open now.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent / "git_remote_seafile"

# (file, function) -> (number of commit calls, started_from at every call, how packs are listed again)
WRITERS: "dict[tuple[str, str], tuple[int, bool, str]]" = {
    ("cli.py", "_cmd_set_head"): (1, True, "own_entry_only: moves `head` only"),
    ("gc2.py", "forget"): (2, True, "own_entry_only: drops retired lists and records marks, packs are not named"),
    ("gc2.py", "sweep"): (1, True, "own_entry_only: raises the floor"),
    ("gc2.py", "merge_small"): (1, True, "lists_again: `repolog.commit` lists the pack folder for every pack an entry adds (W180)"),
    ("gc2.py", "full"): (1, True, "lists_again: `repolog.commit` (W180)"),
    ("payload2.py", "list_replacements"): (1, True, "own_entry_only: names large-file lists"),
    ("push2.py", "push"): (1, True, "lists_again: `_packs_hold` and `repolog.commit`"),
    ("remote2.py", "accept_rollback"): (1, True, "own_entry_only: restarts the log at the state it accepts"),
    ("repair2.py", "_rebuild_indexes"): (1, True, "own_entry_only: lists of large files"),
    ("repair2.py", "_set_aside_seen"): (1, True, "own_entry_only: lists of large files"),
    ("repair2.py", "_set_aside_retired"): (1, True, "own_entry_only: lists of retired files"),
    ("repair2.py", "_look_and_repair"): (2, True, "lists_again: `repolog.commit` (W180)"),
    ("snapshot/payload_gc_run.py", "payload_gc"): (1, True, "own_entry_only: large-file lists"),
    ("upgrade2.py", "upgrade"): (1, False, "own_entry_only: the first entry, there is no earlier head to build on; the packs it names were copied and listed in the same run"),
    ("upgrade2.py", "_take_in"): (1, True, "lists_again: `repolog.commit`"),
}


def _calls() -> "dict[tuple[str, str], list[bool]]":
    found: "dict[tuple[str, str], list[bool]]" = {}
    for path in sorted(PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for function in ast.walk(tree):
            if not isinstance(function, ast.FunctionDef):
                continue
            for node in ast.walk(function):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "commit" \
                        and isinstance(node.func.value, ast.Name) and node.func.value.id == "repolog":
                    given = {k.arg: k.value for k in node.keywords}
                    value = given.get("started_from")
                    passes = value is not None and not (isinstance(value, ast.Constant) and value.value is None)
                    found.setdefault((path.relative_to(PACKAGE).as_posix(), function.name), []).append(passes)
    return found


class EveryWriterOfTheLogIsInTheTable(unittest.TestCase):
    def test_the_callers_are_the_rows_and_started_from_is_what_the_row_says(self):
        found = _calls()
        self.assertEqual(sorted(set(found) - set(WRITERS)), [], "a new writer of the log: add a row, saying how it keeps each rule")
        self.assertEqual(sorted(set(WRITERS) - set(found)), [], "a row for a writer that is gone or renamed")
        for key, (count, from_head, _how) in WRITERS.items():
            with self.subTest(writer=key):
                self.assertEqual(len(found[key]), count)
                self.assertEqual(all(found[key]), from_head, "started_from: the call and the row disagree")


class NoWriterGoesAroundTheTable(unittest.TestCase):
    """Round 12, P5-15: the table above sees only ``repolog.commit`` spelled so.  A ``from .repolog import commit``, an alias of the module, or a call of ``append`` (the one write of an entry, which
    ``commit`` wraps in its checks) outside ``repolog.py`` would write the log with none of the rules and be invisible to it."""

    def test_the_log_is_written_only_through_repolog_commit_spelled_so(self):
        around = []
        for path in sorted(PACKAGE.rglob("*.py")):
            if path.name == "repolog.py":
                continue
            where = path.relative_to(PACKAGE).as_posix()
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[-1] == "repolog":
                    around += [f"{where}:{node.lineno} imports {a.name} from repolog" for a in node.names if a.name in ("commit", "append")]
                elif isinstance(node, (ast.ImportFrom, ast.Import)):
                    around += [f"{where}:{node.lineno} aliases {a.name}" for a in node.names if a.name.split(".")[-1] == "repolog" and a.asname not in (None, "repolog")]
                elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "append" and isinstance(node.func.value, ast.Name) and node.func.value.id == "repolog":
                    around.append(f"{where}:{node.lineno} calls repolog.append")
        self.assertEqual(around, [], "write the log through repolog.commit, and put the writer in WRITERS")


if __name__ == "__main__":
    unittest.main()
