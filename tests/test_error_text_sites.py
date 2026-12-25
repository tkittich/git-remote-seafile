"""No decision is made from the words of an error (class D): the error carries what the server answered (``http_status``) or is a type of its own.

The words quote the server, the address, a path and a library's name, so ``"404" in str(exc)`` is also true of a library id that holds 404, and a message somebody rewords silently ends a branch
(two were found dead that way).  This module reads the package's syntax trees and follows an error's text: ``str(exc)``, an f-string with it, a name either was put in, and a function either was
handed to.  A test of such text (``in``, ``==``, ``startswith``, a regular expression) is a **site**, and every site is a row of ``SITES`` with its reason:

* ``git``: git (or another program) said it, and its words are all there is;
* ``reply``: the server gives two meanings one status, and only the body tells them apart;
* ``level``: whether the text already opens with ``Error:`` or the like, so that a second one is not put before it: how it is printed, not what happened.

Anything else is not a row: give the error a type or read its ``http_status``.  What this cannot see: text kept on an object (``report.refused``) and read back elsewhere, and what
``run_git`` hands back as bytes.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent / "git_remote_seafile"
REASONS = ("git", "reply", "level")

SITES: "dict[tuple[str, str], tuple[int, str]]" = {
    ("client.py", "_upload_chunked"): (1, "reply"),          # 400: the offset is not where the partial ends, or the framing of the body was refused
    ("client_dirs.py", "mkdir_p"): (1, "reply"),             # 400: the folder is there already, or the name is not allowed
    ("report.py", "error"): (1, "level"),
    ("snapshot/gitrun.py", "git"): (8, "git"),
    ("snapshot/prewrite.py", "add_retrying"): (2, "git"),
    ("snapshot/stage.py", "build_snapshot"): (2, "git"),
}

#: the errors of a server request; the message of one that quotes a status must be given the status too
SERVER_ERRORS = {"SeafileAPIError", "SeafilePermanentError", "SeafileConnectionError", "RefusedWrite", "UploadCorruptedError", "refused"}
EXCEPTION_NAMES = {"exc", "ex"}
TEXT_TESTS = {"startswith", "endswith", "find", "index", "count"}
ERROR = frozenset({"error"})
ALL = frozenset({"error", "git", "reply"})
REGEX = {"search", "match", "fullmatch", "findall", "finditer"}


class _Function:
    def __init__(self, module: str, name: str, node: ast.AST) -> None:
        self.module, self.name, self.node = module, name, node
        args = getattr(node, "args", None)
        self.params: "list[str]" = [a.arg for a in [*args.posonlyargs, *args.args]] if args else []
        self.errors = {a.arg for a in args.args if a.arg in EXCEPTION_NAMES or (a.annotation is not None and "Exception" in ast.unparse(a.annotation))} if args else set()
        self.texts: "set[str]" = set()          # names that hold an error's words
        self.said: "set[str]" = set()           # names that hold git's stderr (not followed into another function)


def _own(node: ast.AST):
    """The nodes of a function without those of the functions inside it."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        yield child
        yield from _own(child)


def _functions(source: str, module: str) -> "list[_Function]":
    tree = ast.parse(source)
    found = [_Function(module, "<module>", tree)]
    found += [_Function(module, n.name, n) for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    return found


def _is_text(node: "ast.AST | None", f: _Function, kinds: "frozenset[str]" = ALL) -> bool:
    """Whether *node* is (or holds) the words of an error, of git's stderr or of a server's reply.  *kinds*: which of the three count (a reply is mostly data, a link or a listing, so it is
    not followed into a name)."""
    if node is None:
        return False
    if isinstance(node, ast.Name):
        return node.id in f.texts or ("git" in kinds and node.id in f.said)
    if isinstance(node, ast.JoinedStr):
        return any(isinstance(v, ast.FormattedValue) and (_is_text(v.value, f, kinds) or _is_error(v.value, f)) for v in node.values)
    if isinstance(node, ast.Attribute):
        if node.attr == "args":
            return _is_error(node.value, f)
        return ("git" in kinds and node.attr == "stderr") or ("reply" in kinds and node.attr == "text" and "resp" in ast.unparse(node.value))
    if isinstance(node, ast.Call):
        name = getattr(node.func, "id", "")
        if name in ("str", "repr"):
            return any(_is_error(a, f) or _is_text(a, f, kinds) for a in node.args)
        if isinstance(node.func, ast.Attribute) and node.func.attr not in TEXT_TESTS | {"get"}:
            return _is_text(node.func.value, f, kinds) or (node.func.attr == "join" and any(_is_text(a, f, kinds) for a in node.args))
        return False
    if isinstance(node, ast.BinOp):
        return _is_text(node.left, f, kinds) or _is_text(node.right, f, kinds)
    if isinstance(node, ast.BoolOp):
        return any(_is_text(v, f, kinds) for v in node.values)
    if isinstance(node, ast.IfExp):
        return _is_text(node.body, f, kinds) or _is_text(node.orelse, f, kinds)
    if isinstance(node, ast.Subscript):
        return _is_text(node.value, f, kinds)
    return False


def _is_error(node: ast.AST, f: _Function) -> bool:
    return isinstance(node, ast.Name) and node.id in f.errors


def _learn(functions: "list[_Function]") -> None:
    """Which names hold an error or its text, in every function, until nothing new is learnt (a text handed to a function is text there too)."""
    by_name: "dict[str, list[_Function]]" = {}
    for f in functions:
        by_name.setdefault(f.name, []).append(f)
        f.errors |= {n.name for n in _own(f.node) if isinstance(n, ast.ExceptHandler) and n.name}
    changed = True
    while changed:
        changed = False
        for f in functions:
            before = len(f.texts) + len(f.said)
            for node in _own(f.node):
                if isinstance(node, (ast.Assign, ast.AnnAssign)):
                    names = {t.id for t in (node.targets if isinstance(node, ast.Assign) else [node.target]) if isinstance(t, ast.Name)}
                    if _is_text(node.value, f, ERROR):
                        f.texts |= names
                    elif _is_text(node.value, f, ERROR | {"git"}):
                        f.said |= names
                elif isinstance(node, ast.Call):
                    callee = getattr(node.func, "id", getattr(node.func, "attr", ""))
                    for g in by_name.get(callee, []) if len(by_name.get(callee, [])) == 1 and callee not in REGEX else []:          # a name two functions have says nothing of which is meant
                        params = g.params[1:] if g.params[:1] in (["self"], ["cls"]) else g.params
                        given = [*zip(params, node.args, strict=False), *((k.arg, k.value) for k in node.keywords if k.arg in params)]
                        new = {str(p) for p, value in given if _is_text(value, f, ERROR)} - g.texts
                        if new:
                            g.texts |= new
                            changed = True
            changed = changed or len(f.texts) + len(f.said) != before


def _decides(node: ast.AST, f: _Function) -> bool:
    if isinstance(node, ast.Compare):
        sides = [node.left, *node.comparators]
        for op, left, right in zip(node.ops, sides, sides[1:], strict=False):
            if isinstance(op, (ast.In, ast.NotIn)) and _is_text(right, f):
                return True
            if isinstance(op, (ast.Eq, ast.NotEq)) and (_is_text(left, f) and getattr(right, "value", None) or _is_text(right, f) and getattr(left, "value", None)):
                return True          # against "" is "is there any text", which is no reading of it
        return False
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr in TEXT_TESTS and _is_text(node.func.value, f):
            return True
        return node.func.attr in REGEX and any(_is_text(a, f) for a in node.args)
    return False


def _sites(sources: "dict[str, str]") -> "dict[tuple[str, str], int]":
    functions = [f for module, source in sources.items() for f in _functions(source, module)]
    _learn(functions)
    found: "dict[tuple[str, str], int]" = {}
    for f in functions:
        n = sum(_decides(node, f) for node in _own(f.node))
        if n:
            found[(f.module, f.name)] = found.get((f.module, f.name), 0) + n
    return found


def _package() -> "dict[str, str]":
    return {p.relative_to(PACKAGE).as_posix(): p.read_text(encoding="utf-8") for p in sorted(PACKAGE.rglob("*.py"))}


def _without_status(source: str) -> "list[int]":
    """The lines that make a server error whose message quotes a response's status and do not give it the status."""
    return [node.lineno for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") in SERVER_ERRORS
            and any("status_code" in ast.unparse(a) for a in node.args) and "http_status" not in {k.arg for k in node.keywords}]


class NoDecisionReadsTheWordsOfAnError(unittest.TestCase):
    maxDiff = None

    def test_the_sites_are_the_rows(self):
        found = _sites(_package())
        self.assertEqual({key: count for key, count in found.items() if SITES.get(key, (0, ""))[0] != count}, {},
                         "a decision made from an error's words: read its http_status, or give it a type (a row only for git's words, or a reply whose status has two meanings)")
        self.assertEqual(sorted(set(SITES) - set(found)), [], "a row for a site that is gone or moved")
        self.assertEqual({reason for _count, reason in SITES.values()} - set(REASONS), set())

    def test_an_error_that_quotes_a_status_carries_it(self):
        self.assertEqual({module: lines for module, source in _package().items() if (lines := _without_status(source))}, {}, "add http_status=<response>.status_code")

    def test_the_finder_finds(self):
        """Each shape that was in the package, and the ones next to it."""
        for body in ('"404" in str(e)', '"x" not in str(e).lower()', 'str(e).startswith("no")', 're.search("HTTP 5", str(e))', 'PATTERN.search(f"{e}")', 'str(e) == "gone"', '"x" in e.args[0]', '"x" in repr(e)'):
            with self.subTest(body):
                self.assertEqual(_sites({"m.py": f"def f():\n    try:\n        g()\n    except ValueError as e:\n        return {body}\n"}), {("m.py", "f"): 1})
        named = 'def f():\n    try:\n        g()\n    except ValueError as e:\n        last = f"it failed: {e}"\n    if "HTTP 503" in last:\n        pass\n'
        self.assertEqual(_sites({"m.py": named}), {("m.py", "f"): 1})
        handed = 'def f():\n    try:\n        g()\n    except ValueError as e:\n        return busy(str(e))\n'
        self.assertEqual(_sites({"m.py": handed, "n.py": "def busy(what):\n    return P.search(what)\n"}), {("n.py", "busy"): 1})
        self.assertEqual(_sites({"m.py": 'def f(exc: BaseException):\n    text = str(exc)\n    return "413" in text\n'}), {("m.py", "f"): 1})

    def test_the_finder_leaves_alone(self):
        for body in ("e.http_status == 404", "isinstance(e, KeyError)", 'print(f"failed: {e}")', "str(e).splitlines()[0]", 'str(e) != ""'):
            with self.subTest(body):
                self.assertEqual(_sites({"m.py": f"def f():\n    try:\n        g()\n    except ValueError as e:\n        return {body}\n"}), {})

    def test_the_status_check_checks(self):
        self.assertEqual(_without_status('raise SeafileAPIError(f"no: HTTP {resp.status_code}")'), [1])
        self.assertEqual(_without_status('raise SeafileAPIError(f"no: HTTP {resp.status_code}", http_status=resp.status_code)'), [])


if __name__ == "__main__":
    unittest.main()
