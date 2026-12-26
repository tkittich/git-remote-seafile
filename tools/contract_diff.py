"""What a change does to the callers of the functions it touches: ``python tools/contract_diff.py [base]`` (default: HEAD against the working tree).

Most defects that a fix made (W378 -> W490, W471 -> W491) had one shape: a shared function got a new way to answer, a new error or a new refusal, its own test was green, and a caller two or
three calls up did the wrong thing with it.  This prints, for each function of the package that can raise something it could not before (itself, or by a call it did not make), or can now
answer ``None``:

* every **broad handler** above it (``except Exception``, or a base class of the new error): what does it say or do when the new error arrives?
* the commands and entry points that reach it: run each once with the new answer, not only the function.

It reads names, not types: a method called ``read`` is every ``read``.  So it lists too much rather than too little, and it decides nothing: exit 0 always.  The person who made the change
writes in the commit message what each handler does.
"""

from __future__ import annotations

import ast
import builtins
import io
import pathlib
import subprocess
import sys
import tarfile
from typing import Iterator, NamedTuple

ROOT = pathlib.Path(__file__).resolve().parent.parent
PACKAGE = "git_remote_seafile"
#: a name that many unrelated classes and the standard library share says nothing about who calls whom
TOO_COMMON = {"get", "run", "read", "write", "close", "main", "check", "add", "name", "names", "update", "pop", "items", "say", "ok", "fail", "finish", "one", "change"}


class Handler(NamedTuple):
    line: int
    catches: "tuple[str, ...]"
    #: the names called inside the ``try`` body
    around: "frozenset[str]"


class Function(NamedTuple):
    where: str
    line: int
    raises: "frozenset[str]"
    answers_none: bool
    calls: "frozenset[str]"
    handlers: "tuple[Handler, ...]"


def _name(node: "ast.AST | None") -> str:
    if isinstance(node, ast.Call):
        node = node.func
    return node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else ""


def _own(function: ast.AST) -> "Iterator[ast.AST]":
    """The nodes of a function without those of the functions inside it, except that a nested one is taken as called where it stands."""
    for child in ast.iter_child_nodes(function):
        yield child
        yield from _own(child)


def functions(path: str, source: str) -> "dict[str, Function]":
    found: "dict[str, Function]" = {}
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = list(_own(node))
        handlers = []
        for tried in (n for n in body if isinstance(n, ast.Try)):
            around = frozenset(_name(n) for statement in tried.body for n in ast.walk(statement) if isinstance(n, ast.Call))
            for handler in tried.handlers:
                kinds = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
                handlers.append(Handler(handler.lineno, tuple(_name(k) or "BaseException" for k in kinds), around))
        found[f"{path}:{node.name}"] = Function(
            path, node.lineno, frozenset(_name(n.exc) for n in body if isinstance(n, ast.Raise) and n.exc is not None and _name(n.exc)[:1].isupper()),
            any(isinstance(n, ast.Return) and isinstance(n.value, ast.Constant) and n.value.value is None for n in body),
            frozenset(_name(n) for n in body if isinstance(n, ast.Call)) - {""}, tuple(handlers))
    return found


def bases(sources: "dict[str, str]") -> "dict[str, set[str]]":
    """Every exception class of the package, and the built-in ones, with all the classes above it."""
    direct: "dict[str, set[str]]" = {n: {b.__name__ for b in c.__mro__} for n, c in vars(builtins).items() if isinstance(c, type) and issubclass(c, BaseException)}
    for source in sources.values():
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ClassDef):
                direct.setdefault(node.name, set()).update({node.name, *(_name(b) for b in node.bases)})
    grew = True
    while grew:
        grew = False
        for above in direct.values():
            more = set().union(*(direct.get(b, set()) for b in above)) - above
            if more:
                above |= more
                grew = True
    return direct


def compare(old: "dict[str, str]", new: "dict[str, str]") -> "list[str]":
    """The report, as lines.  *old* and *new*: path -> source of every module of the package."""
    before = {k: f for path, text in old.items() for k, f in functions(path, text).items()}
    after = {k: f for path, text in new.items() for k, f in functions(path, text).items()}
    above = bases(new)
    callers: "dict[str, set[str]]" = {}
    for key, function in after.items():
        for called in function.calls:
            callers.setdefault(called, set()).add(key)
    raised_by: "dict[str, set[str]]" = {}
    for key, function in after.items():
        raised_by.setdefault(key.rpartition(":")[2], set()).update(function.raises)
    out: "list[str]" = []
    for key, function in sorted(after.items()):
        was = before.get(key)
        errors = function.raises - (was.raises if was else frozenset())
        if was is not None:          # a call it did not make before brings the errors of what it calls (W378: a listing changed for one that refuses)
            taken = {c for h in function.handlers for c in h.catches}
            errors |= {e for called in function.calls - was.calls - TOO_COMMON for e in raised_by.get(called, ()) if not above.get(e, {e}) & taken} - was.raises
        none = function.answers_none and was is not None and not was.answers_none
        if not errors and not none:
            continue
        name = key.rpartition(":")[2]
        what = [f"can raise {e}" for e in sorted(errors)] + (["can answer None"] if none else [])
        out.append(f"{function.where}:{function.line} {name}: now {', '.join(what)}")
        out += _up(name, errors, callers, after, above)
    return out


def _up(name: str, errors: "frozenset[str]", callers: "dict[str, set[str]]", after: "dict[str, Function]", above: "dict[str, set[str]]") -> "list[str]":
    """Each handler above *name* that an error of *errors* reaches, and the functions nothing in the package calls.  An error goes no further up than a handler that takes it."""
    handled: "set[str]" = set()
    tops: "set[str]" = set()
    seen: "set[tuple[str, str]]" = set()
    for error in sorted(errors) or [""]:
        todo = [name]
        while todo:
            called = todo.pop()
            for caller in callers.get(called, ()) if called not in TOO_COMMON else ():
                if (error, caller) in seen:
                    continue
                seen.add((error, caller))
                function, leaf = after[caller], caller.rpartition(":")[2]
                takes = [h for h in function.handlers if called in h.around and set(h.catches) & above.get(error, {error})]
                for handler in takes[:1]:
                    broad = "" if error in handler.catches else "  <-- broader than the new error"
                    handled.add(f"    handler {function.where}:{handler.line} in {leaf} (except {', '.join(handler.catches)}) takes {error} from {called}{broad}")
                if not takes:
                    todo.append(leaf)
                    if leaf not in callers:
                        tops.add(leaf)
    return sorted(handled) + ([f"    reaches: {', '.join(sorted(tops))}"] if tops else [])


def _at(base: str) -> "dict[str, str]":
    packed = subprocess.run(["git", "archive", "--format=tar", base, PACKAGE], cwd=ROOT, capture_output=True, check=True).stdout          # one process, not one a file
    with tarfile.open(fileobj=io.BytesIO(packed)) as tar:
        return {m.name: held.read().decode("utf-8") for m in tar if m.name.endswith(".py") and (held := tar.extractfile(m)) is not None}


def main(argv: "list[str]") -> int:
    base = argv[0] if argv else "HEAD"
    now = {p.relative_to(ROOT).as_posix(): p.read_text(encoding="utf-8") for p in (ROOT / PACKAGE).rglob("*.py")}
    report = compare(_at(base), now)
    print("\n".join(report) if report else f"no function of {PACKAGE} can raise, or answer None, where it could not at {base}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
