"""Every message that opens with a level, with the function that holds it and the stream or call that carries it.

``tests/golden/message_inventory.txt`` is one row per message site: ``module:function | level | sink | first five words``.
It is the net under the one-report-object refactor (``DESIGN_COMMAND_REPORT.md``, step 0): a golden table of outcomes can only
see the sites a scenario reaches, and a level or a stream swapped at a site no scenario reaches would pass it.  This table sees
all of them.  While a command moves onto the report, the table must stay what it was except for rows of ``CHANGES``.

A new message, a moved one, or one whose level or stream changed fails here: read the diff, and rewrite the table with
``GRS_GOLDEN_WRITE=1`` only when the change is meant.
"""

from __future__ import annotations

import ast
import collections
import os
import pathlib
import re
import unittest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
GOLDEN = pathlib.Path(__file__).resolve().parent / "golden" / "message_inventory.txt"

#: row text -> why the refactor changed it on purpose (the old row goes, the new row is added to the table in the same commit)
CHANGES: "dict[str, str]" = {}

_LEVEL = re.compile(r"^\s*(Warning|Note|Notice|Hint|Error):(\s|$)")
_VERDICT = re.compile(r"^\s*\[(FAIL|\s?ok\s?|warn|skip)\]")


def _text(node: ast.AST) -> "str | None":
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else "{}" for v in node.values)
    return None


def _dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value)}.{node.attr}"
    return type(node).__name__.lower()


def _sink(call: ast.Call) -> str:
    name = _dotted(call.func)
    if name == "print":
        for keyword in call.keywords:
            if keyword.arg == "file":
                return f"print>{_dotted(keyword.value)}"
        return "print"
    return name


class _Scan(ast.NodeVisitor):
    def __init__(self, module: str) -> None:
        self.module = module
        self.scope: "list[str]" = []
        self.parents: "list[ast.AST]" = []
        self.rows: "list[str]" = []
        self.docstrings: "set[int]" = set()

    def visit(self, node: ast.AST) -> None:
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                self.docstrings.add(id(body[0].value))
        named = isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        if named:
            self.scope.append(node.name)  # type: ignore[attr-defined]
        text = _text(node) if isinstance(node, (ast.Constant, ast.JoinedStr)) else None
        if text is not None and id(node) not in self.docstrings and not any(isinstance(p, ast.JoinedStr) for p in self.parents):
            self.note(text)
        self.parents.append(node)
        self.generic_visit(node)
        self.parents.pop()
        if named:
            self.scope.pop()

    def note(self, text: str) -> None:
        level = _LEVEL.match(text)
        shown = level.group(1) if level else None
        if shown is None:
            verdict = _VERDICT.match(text)
            shown = f"[{verdict.group(1).strip()}]" if verdict else None
        if shown is None:
            return
        sink = "value"
        for parent in reversed(self.parents):
            if isinstance(parent, ast.Call):
                sink = _sink(parent)
                break
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                break
        where = ".".join(self.scope) or "<module>"
        words = " ".join(re.sub(r"\s+", " ", text.split(":", 1)[1] if level else text).split()[:5])
        self.rows.append(f"{self.module}:{where} | {shown} | {sink} | {words}")


def inventory() -> "list[str]":
    counted: "collections.Counter[str]" = collections.Counter()
    for path in sorted((_ROOT / "git_remote_seafile").rglob("*.py")):
        scan = _Scan(path.relative_to(_ROOT / "git_remote_seafile").as_posix())
        scan.visit(ast.parse(path.read_text(encoding="utf-8")))
        counted.update(scan.rows)
    return [row if n == 1 else f"{row} | x{n}" for row, n in sorted(counted.items())]


class TheMessageInventory(unittest.TestCase):
    def test_every_message_site_is_what_the_table_says(self):
        rows = inventory()
        if os.environ.get("GRS_GOLDEN_WRITE") == "1":
            GOLDEN.parent.mkdir(exist_ok=True)
            GOLDEN.write_text("\n".join(rows) + "\n", encoding="utf-8", newline="\n")
            return
        want = [line for line in GOLDEN.read_text(encoding="utf-8").splitlines() if line]
        gone = sorted(set(want) - set(rows))
        new = sorted(set(rows) - set(want))
        self.assertEqual(
            (gone, new), ([], []),
            "a message site was added, moved, or changed its level or stream: read the rows, then rewrite the table with GRS_GOLDEN_WRITE=1 if it is meant",
        )

    def test_the_scan_sees_the_sites_it_exists_for(self):
        rows = inventory()
        self.assertTrue(any("| Warning | print |" in r for r in rows), "a Warning printed to stdout")
        self.assertTrue(any("| Warning | print>sys.stderr |" in r or "| Warning | sys.stderr.write |" in r for r in rows), "a Warning on stderr")
        self.assertTrue(any("| [FAIL] |" in r for r in rows), "a [FAIL] verdict")
        self.assertGreater(len(rows), 200)


if __name__ == "__main__":
    unittest.main()
