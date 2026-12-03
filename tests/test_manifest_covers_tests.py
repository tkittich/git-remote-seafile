"""The source distribution carries every file of ``tools/`` that a test imports or reads: without it the suite fails in an unpacked sdist."""
from __future__ import annotations

import ast
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def tool_files_used(source: str) -> "set[str]":
    tools = {p.stem for p in (ROOT / "tools").glob("*.py")}
    used = {f"{n}.py" for n in re.findall(r"""["']tools["']\s*/\s*["']([a-z0-9_]+)\.py["']""", source)}
    used |= set(re.findall(r"""["']tools["']\s*/\s*["']([a-z0-9_]+\.(?:json|c|yml|conf))["']""", source))
    for node in ast.walk(ast.parse(source)):
        names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""] if isinstance(node, ast.ImportFrom) and not node.level else []
        used |= {f"{n.removeprefix('tools.')}.py" for n in names if n.removeprefix("tools.") in tools}
    return {n for n in used if (ROOT / "tools" / n).is_file()}


class TheManifest(unittest.TestCase):
    def test_every_tool_a_test_uses_is_in_the_manifest(self):
        listed = set(re.findall(r"^include tools/(\S+)", (ROOT / "MANIFEST.in").read_text(encoding="utf-8"), re.M))
        used: "set[str]" = set()
        for path in (ROOT / "tests").glob("*.py"):
            used |= tool_files_used(path.read_text(encoding="utf-8"))
        self.assertGreater(len(used), 8)
        self.assertEqual(sorted(used - listed), [])


if __name__ == "__main__":
    unittest.main()
