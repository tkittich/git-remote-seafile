"""The map of the package in ARCHITECTURE.md, made from the code.

    python tools/module_map.py            # say whether the index in ARCHITECTURE.md is what the code gives
    python tools/module_map.py --write    # write it
    python tools/module_map.py --users repolog.commit     # which modules use a function, class or method

The index has one line per module: the first sentence of its docstring, and the modules of the package it imports.  ``tests/test_architecture.py`` holds the page to the code
with the functions here.  Nothing is imported: the source is read and parsed.
"""

from __future__ import annotations

import ast
import functools
import pathlib
import re
import sys
from collections.abc import Iterator

ROOT = pathlib.Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "git_remote_seafile"
PAGE = ROOT / "ARCHITECTURE.md"
BEGIN, END = "<!-- module index: made by tools/module_map.py --write -->", "<!-- end of the module index -->"
PARTS = {"": "The helper, the log and the server (`git_remote_seafile/`)", "snapshot": "The snapshot tool (`git_remote_seafile/snapshot/`)",
         "blob": "The file store, `sfblob` (`git_remote_seafile/blob/`)"}


def modules() -> "dict[str, ast.Module]":
    """``{dotted name below the package: its parsed source}``; a package's own file is ``<package>.__init__``."""
    return {".".join(f.relative_to(PACKAGE).with_suffix("").parts): ast.parse(f.read_text(encoding="utf-8")) for f in sorted(PACKAGE.rglob("*.py"))}


def part_of(module: str) -> str:
    return module.rpartition(".")[0]


def _statements(node: ast.AST, inside: bool = False) -> "Iterator[tuple[ast.ImportFrom, bool]]":
    """Every ``from ... import`` that runs, and whether it is inside a function; what only a type checker reads is left out."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.If) and "TYPE_CHECKING" in ast.dump(child.test):
            continue
        if isinstance(child, ast.ImportFrom):
            yield child, inside
        yield from _statements(child, inside or isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)))


def _imported(module: str, node: ast.ImportFrom, known: "dict[str, ast.Module]") -> "Iterator[tuple[str, str, str]]":
    """``(local name, module, name in it)`` for each name; the name is ``""`` when it is the module itself."""
    said = node.module.split(".") if node.module else []
    if node.level:
        above = module.split(".")[:-1]
        base = above[:len(above) - (node.level - 1)] + said
    elif said[:1] == [PACKAGE.name]:
        base = said[1:]
    else:
        return
    for alias in node.names:
        local = alias.asname or alias.name
        whole = ".".join([*base, alias.name])
        if whole in known or f"{whole}.__init__" in known:
            yield local, whole if whole in known else f"{whole}.__init__", ""
        else:
            yield local, ".".join(base) if ".".join(base) in known else ".".join([*base, "__init__"]), alias.name


def imports(known: "dict[str, ast.Module]", at_import: bool = False) -> "dict[str, set[str]]":
    """``{module: the modules of the package it imports}``; with *at_import* only what runs when it is imported."""
    return {module: {target for node, inside in _statements(tree) if not (at_import and inside) for _local, target, _name in _imported(module, node, known)} - {module}
            for module, tree in known.items()}


def cycles(graph: "dict[str, set[str]]") -> "list[list[str]]":
    """The groups of modules that all reach each other, the largest first."""
    reach: "dict[str, set[str]]" = {}
    for start in graph:
        seen, todo = set(), [start]
        while todo:
            for nxt in graph.get(todo.pop(), ()):
                if nxt not in seen:
                    seen.add(nxt)
                    todo.append(nxt)
        reach[start] = seen
    groups = {tuple(sorted(b for b in reach[a] if a in reach.get(b, ()))) for a in graph if a in reach[a]}
    return sorted((list(g) for g in groups), key=lambda g: (-len(g), g))


def defines(known: "dict[str, ast.Module]", name: str) -> bool:
    """Whether *name* (``module.function``, ``module.CONSTANT`` or ``module.Class.method``) is defined there."""
    module, rest = split(known, name)
    body: "list[ast.stmt]" = known[module].body if module else []
    for word in rest:
        found = next((n for n in body if getattr(n, "name", None) == word or word in _assigned(n)), None)
        if found is None:
            return False
        body = getattr(found, "body", [])
    return bool(rest)


def _assigned(node: ast.stmt) -> "list[str]":
    targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
    return [t.id for t in targets if isinstance(t, ast.Name)]


def split(known: "dict[str, ast.Module]", name: str) -> "tuple[str, list[str]]":
    """*name* as ``(module, the rest)``; ``("", ...)`` when no module is called that."""
    words = name.split(".")
    for n in range(len(words) - 1, 0, -1):
        if ".".join(words[:n]) in known:
            return ".".join(words[:n]), words[n:]
    return "", words


@functools.lru_cache(maxsize=None)
def _attributes(tree: ast.Module) -> "tuple[ast.Attribute, ...]":
    return tuple(n for n in ast.walk(tree) if isinstance(n, ast.Attribute))


@functools.lru_cache(maxsize=None)
def _all_statements(tree: ast.Module) -> "tuple[tuple[ast.ImportFrom, bool], ...]":
    return tuple(_statements(tree))


def users(known: "dict[str, ast.Module]", name: str) -> "set[str]":
    """The modules, besides its own, that use *name*.  A method is found by its name alone, on whatever object it is called."""
    owner, rest = split(known, name)
    found = set()
    for module, tree in known.items():
        if module == owner:
            continue
        if len(rest) > 1:
            if any(n.attr == rest[-1] for n in _attributes(tree)):
                found.add(module)
            continue
        local = {here: what for node, _inside in _all_statements(tree) for here, target, what in _imported(module, node, known) if target == owner}
        if rest[0] in local.values() or any(n.attr == rest[0] and isinstance(n.value, ast.Name) and local.get(n.value.id) == "" for n in _attributes(tree)):
            found.add(module)
    return found


def says(module: str, tree: ast.Module) -> str:
    """The first sentence of the module's docstring, as one cell of a table; ``""`` when it has none."""
    text = " ".join((ast.get_docstring(tree) or "").split("\n\n")[0].split())
    text = re.sub(r"^" + re.escape(module.rpartition(".")[2]) + r"\.py - ", "", text)
    text = re.sub(r" \([^()]*\b(?:[A-Z_0-9.]+\.md|BACKLOG|ISSUES_0|R1_DESIGN|W\d+)\b[^()]*\)", "", text).replace("**", "")          # where the design is written: not for this table
    first = re.match(r"(.+?\.)(?= [A-Z`(]|$)", text)
    return (first[1] if first else text).replace("``", "`").replace("|", "\\|").rstrip(".:")


def index(known: "dict[str, ast.Module]") -> str:
    graph = imports(known)
    out = [BEGIN]
    for part, title in PARTS.items():
        out += ["", f"### {title}", "", "| Module | What it does | Uses |", "| :--- | :--- | :--- |"]
        for module, tree in known.items():
            if part_of(module) == part:
                short = [m[len(part) + 1:] if part and part_of(m) == part else m for m in sorted(graph[module])]
                out.append(f"| `{module}` | {says(module, tree)} | {', '.join(short) or '-'} |")
    return "\n".join([*out, "", END])


def written(page: str) -> str:
    """The index as *page* has it."""
    return page[page.index(BEGIN):page.index(END) + len(END)]


def main(argv: "list[str]") -> int:
    known = modules()
    if argv[:1] == ["--users"] and len(argv) == 2:
        if not defines(known, argv[1]):
            print(f"nothing in the package is called {argv[1]}", file=sys.stderr)
            return 1
        print("\n".join(sorted(users(known, argv[1]))) or "no other module")
        return 0
    page = PAGE.read_text(encoding="utf-8")
    now, new = written(page), index(known)
    if argv == ["--write"]:
        PAGE.write_text(page.replace(now, new), encoding="utf-8", newline="\n")
        return 0
    if argv:
        print(__doc__, file=sys.stderr)
        return 2
    print("the module index is up to date" if now == new else "the module index is out of date: run python tools/module_map.py --write")
    return 0 if now == new else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
