"""No definition in the package without a caller.

Three checks had lost theirs without anyone noticing (a ref width probe, a Pro non-owner guard, a virtualenv finder
that a better judge had replaced): the tests still called them, so they looked alive.  A name counts as used when the
package or ``tools/`` refers to it; a test referring to it does not count.
"""

from __future__ import annotations

import ast
import collections
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent

#: Only tests call these, on purpose; say why when adding one.
TESTS_ONLY = {
    "set_limit": "the cache bound, made small",
    "one_record": "the format corpus reads conflict copies through it",
    "write_witness": "the freshness tests' second writer",
    "own_place": "the naming rule's inverse, checked against name_of",
    "VERBS": "the message tests check advised verbs against it",
    "render": "writes the records the reader tests read",
    "presence_cached": "the one-folder-run listing cache of 0.11 stores",
    "_is_our_landing": "the upload name rule, table-tested",
    "update_file": "the server contract's compare-and-swap probe",
    "read_listed_bytes": "the bytes form of read_listed_text",
    "refuse_folder": "the server contract's replace-onto-a-folder probe",
    "evict_known_dir": "a test of the folder cache",
    "stopped_by_signal": "the report's signal outcome",
    "load_hash_cache": "tests read the vault's hash cache",
    "ReadOnlyClient": "protocol enforced by the client contract tests; wired into new read-only helpers next",
    "human_bytes": "snapshot compatibility alias kept equal to units.format_bytes by test_message_style",
    "create_packfile": "single-pack helper kept for test_git_util; package callers use create_packfiles",
}


def used_names(paths: "list[pathlib.Path]") -> "collections.Counter[str]":
    used: "collections.Counter[str]" = collections.Counter()
    for path in paths:
        text = path.read_text(encoding="utf-8")
        if path.suffix != ".py":
            used.update(re.findall(r"\w+", text))
            continue
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Store):
                used[node.id] += 1
            elif isinstance(node, ast.Attribute) and not isinstance(node.ctx, ast.Store):
                used[node.attr] += 1
            elif isinstance(node, ast.alias):
                used[node.name.split(".")[-1]] += 1
            elif isinstance(node, ast.keyword) and node.arg:
                used[node.arg] += 1
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and re.fullmatch(r"[\w.:]+", node.value):
                used.update(re.findall(r"\w+", node.value))          # getattr, __all__, entry points
    return used


def defined(tree: ast.Module) -> "list[str]":
    names = []
    for top in tree.body:
        for node in [top, *(top.body if isinstance(top, ast.ClassDef) else [])]:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.append(node.name)
            elif isinstance(node, ast.Assign):
                names += [t.id for t in node.targets if isinstance(t, ast.Name)]
            elif isinstance(node, ast.AnnAssign) and node is top and isinstance(node.target, ast.Name):
                names.append(node.target.id)
    return [n for n in names if not n.startswith("__")]


class EveryDefinitionHasACaller(unittest.TestCase):
    def test_what_only_tests_call_is_listed_and_nothing_else_is_unused(self):
        package = sorted((ROOT / "git_remote_seafile").rglob("*.py"))
        used = used_names(package + sorted((ROOT / "tools").rglob("*.py")) + [ROOT / "pyproject.toml"])
        unused = {name for path in package for name in defined(ast.parse(path.read_text(encoding="utf-8"))) if not used[name]}
        self.assertEqual(sorted(unused - set(TESTS_ONLY)), [], "defined and never used: delete it, or wire it up")
        self.assertEqual(sorted(set(TESTS_ONLY) - unused), [], "these are used now, or gone: delete them from the list")


if __name__ == "__main__":
    unittest.main()
