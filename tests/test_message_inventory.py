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


def _first_text(node: ast.AST) -> "str | None":
    """The text of a message's first argument: the leftmost literal of ``"a" + b + "c"`` is what the person reads first."""
    while isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        node = node.left
    return _text(node)


def _dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value)}.{node.attr}"
    return type(node).__name__.lower()


#: a call that writes: the stream it writes to, so that ``print(...)`` and ``report.warn(...)`` at one site read the same
_STREAMS = {"sys.stdout.write": "stdout", "sys.stderr.write": "stderr", "sys.stdout": "stdout", "sys.stderr": "stderr"}
#: the report's methods that say something with a level, and the level they say it with
_REPORT_LEVELS = {"warn": "Warning", "note": "Note", "error": "Error", "partial": "Note"}


def _sink(call: ast.Call) -> str:
    name = _dotted(call.func)
    if isinstance(call.func, ast.Attribute) and call.func.attr == "say" and _dotted(call.func.value).split(".")[-1] in ("report", "out"):
        return "stdout"          # a plain line on the report goes where print goes
    if name == "print":
        for keyword in call.keywords:
            if keyword.arg == "file":
                target = _dotted(keyword.value)
                return _STREAMS.get(target, f"print>{target}")
        return "stdout"
    return _STREAMS.get(name, name)


def _report_call(call: ast.Call) -> "tuple[str, str] | None":
    """``(level, stream)`` of ``report.warn(...)`` and its kin (a receiver named ``report`` or ``out``), else ``None``."""
    func = call.func
    if not (isinstance(func, ast.Attribute) and func.attr in _REPORT_LEVELS):
        return None
    receiver = _dotted(func.value)
    if receiver.split(".")[-1] not in ("report", "out"):
        return None
    from git_remote_seafile.report import DEFAULT_ROUTES
    stream = "stderr" if DEFAULT_ROUTES[func.attr] == "err" else "stdout"
    return _REPORT_LEVELS[func.attr], stream


class _Scan(ast.NodeVisitor):
    def __init__(self, module: str) -> None:
        self.module = module
        self.scope: "list[str]" = []
        self.parents: "list[ast.AST]" = []
        self.rows: "list[str]" = []
        self.docstrings: "set[int]" = set()
        self.routes: "dict[str, dict[str, str]]" = {}          # function -> the ``routes={...}`` its ``CommandReport(...)`` was made with
        self.module_routes: "dict[str, str]" = {}          # a function that is handed the report (a parameter) uses the routes its module made it with

    def visit(self, node: ast.AST) -> None:
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                self.docstrings.add(id(body[0].value))
        named = isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        if named:
            self.scope.append(node.name)  # type: ignore[attr-defined]
        if isinstance(node, ast.Call):
            self.call(node)
        text = _text(node) if isinstance(node, (ast.Constant, ast.JoinedStr)) else None
        if text is not None and id(node) not in self.docstrings and not any(isinstance(p, ast.JoinedStr) for p in self.parents):
            self.note(text)
        self.parents.append(node)
        self.generic_visit(node)
        self.parents.pop()
        if named:
            self.scope.pop()

    def call(self, node: ast.Call) -> None:
        """A call that says something with a level without a literal prefix: ``report.warn(...)``, ``report.verdict(..., ok=...)``,
        ``report.usage(Usage(...))``, and ``_error(...)`` / ``report.error(prefix=False)``."""
        where = ".".join(self.scope) or "<module>"
        func = node.func
        if _dotted(func) == "CommandReport":
            for keyword in node.keywords:
                if keyword.arg == "routes" and isinstance(keyword.value, ast.Dict):
                    self.routes[where] = {k.value: v.value for k, v in zip(keyword.value.keys, keyword.value.values, strict=True)  # type: ignore[union-attr]
                                          if isinstance(k, ast.Constant) and isinstance(v, ast.Constant)}

        on_report = isinstance(func, ast.Attribute) and _dotted(func.value).split(".")[-1] in ("report", "out")
        if on_report and func.attr == "usage" and node.args and isinstance(node.args[0], ast.Call) and node.args[0].args:  # type: ignore[union-attr]
            text = _first_text(node.args[0].args[0])
            if text == "":
                return          # a usage line only: not a message with a level
            text = text or "{}"
            self.rows.append(f"{self.module}:{where} | Error | stderr | {' '.join(re.sub(chr(92) + 's+', ' ', text).split()[:5])}")
            return
        if on_report and func.attr == "verdict" and node.args:  # type: ignore[union-attr]
            ok = next((k.value for k in node.keywords if k.arg == "ok"), node.args[1] if len(node.args) > 1 else None)
            if isinstance(ok, ast.Constant) and isinstance(ok.value, bool):
                text = _first_text(node.args[0]) or "{}"
                words = " ".join(re.sub(r"\s+", " ", text).split()[:5])
                self.rows.append(f"{self.module}:{where} | {'[ok]' if ok.value else '[FAIL]'} | stdout | {words}")
            return
        said = any(k.arg == "said" and isinstance(k.value, ast.Constant) and k.value.value is True for k in node.keywords)
        bare = any(k.arg == "prefix" and isinstance(k.value, ast.Constant) and k.value.value is False for k in node.keywords)
        first = (_first_text(node.args[0]) or "{}") if node.args else None
        if first is None or said:
            return
        words = " ".join(re.sub(r"\s+", " ", first).split()[:5])
        if _dotted(node.func) == "_refuse":
            self.rows.append(f"{self.module}:{where} | Error | stderr | {words}")          # a command line that is wrong: said as an Error:, exit 2
            return
        if _dotted(node.func) == "_error" or (bare and isinstance(node.func, ast.Attribute) and node.func.attr == "error"):
            self.rows.append(f"{self.module}:{where} | Error(bare) | stderr | {words}")
            return
        made = _report_call(node)
        if made is not None:
            routed = self.routes.get(where, self.module_routes).get(node.func.attr)  # type: ignore[union-attr]
            stream = ("stderr" if routed == "err" else "stdout") if routed else made[1]
            self.rows.append(f"{self.module}:{where} | {made[0]} | {stream} | {words}")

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
        if sink.endswith(".startswith"):
            return          # reading a line's level (the report's classifier), not saying one
        where = ".".join(self.scope) or "<module>"
        if level:
            rest = text.split(":", 1)[1]
        else:
            rest = text[_VERDICT.match(text).end():]  # type: ignore[union-attr]
        words = " ".join(re.sub(r"\s+", " ", rest).split()[:5])
        self.rows.append(f"{self.module}:{where} | {shown} | {sink} | {words}")


def inventory() -> "list[str]":
    counted: "collections.Counter[str]" = collections.Counter()
    for path in sorted((_ROOT / "git_remote_seafile").rglob("*.py")):
        scan = _Scan(path.relative_to(_ROOT / "git_remote_seafile").as_posix())
        tree = ast.parse(path.read_text(encoding="utf-8"))
        made: "list[dict[str, str] | None]" = []          # the routes of every report the module makes (None: the defaults)
        for call in ast.walk(tree):
            if isinstance(call, ast.Call) and _dotted(call.func) == "CommandReport":
                found = None
                for keyword in call.keywords:
                    if keyword.arg == "routes" and isinstance(keyword.value, ast.Dict):
                        found = {k.value: v.value for k, v in zip(keyword.value.keys, keyword.value.values, strict=True)  # type: ignore[union-attr]
                                 if isinstance(k, ast.Constant) and isinstance(v, ast.Constant)}
                made.append(found)
        if made and made[0] is not None and all(m == made[0] for m in made):
            scan.module_routes = made[0]          # a function that is only handed the report has the routes its module gave every report it made
        scan.visit(tree)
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
        self.assertTrue(any("| Warning | stdout |" in r for r in rows), "a Warning on stdout")
        self.assertTrue(any("| Warning | stderr |" in r for r in rows), "a Warning on stderr")
        self.assertTrue(any("| [FAIL] |" in r for r in rows), "a [FAIL] verdict")
        self.assertGreater(len(rows), 200)


if __name__ == "__main__":
    unittest.main()
