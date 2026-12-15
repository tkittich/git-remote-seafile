"""The client's writes ``rename_entry``, ``rename_dir``, ``copy_entries``, ``move_entries`` and ``set_history_limit`` return nothing and raise when the server refuses (round 8, Opus F6).

A caller that still reads a yes or a no from one is reading ``None``: the package, and every script in ``tools/`` that measures the server with these calls (a stale probe reports a failure that is
not one).  This scans both for a call whose result is used."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WRITES = {"rename_entry", "rename_dir", "copy_entries", "move_entries", "set_history_limit"}


class TheResultOfAWriteIsNotRead(unittest.TestCase):
    def test_no_caller_uses_what_these_writes_return(self):
        used = []
        for folder in ("git_remote_seafile", "tools"):
            for path in sorted((ROOT / folder).rglob("*.py")):
                tree = ast.parse(path.read_text(encoding="utf-8"))
                statements = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr)}
                for node in ast.walk(tree):
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in WRITES and id(node) not in statements:
                        if path.name == "client_files.py":
                            continue          # the definitions call themselves in a batch
                        used.append(f"{path.relative_to(ROOT)}:{node.lineno} {node.func.attr}")
        self.assertEqual(used, [], "a write that raises is called as a statement; its result is nothing")


if __name__ == "__main__":
    unittest.main()
