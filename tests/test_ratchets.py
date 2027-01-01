"""Limits that only get stricter.  Over ``git_remote_seafile/blob``: how many long functions, uses of another module's private names and catch-all handlers there are.
Over the whole package and the tests: the counts of ``PACKAGE_LIMITS``.  A count above its
limit fails; a count below it fails too, and says which number to lower: so the gain is kept."""
from __future__ import annotations

import ast
import pathlib
import unittest

BLOB = pathlib.Path(__file__).resolve().parent.parent / "git_remote_seafile" / "blob"
LONG = 60       # lines of one function

LIMITS = {"long functions": 11, "private names of another module": 175, "catch-all handlers": 15}


def count(source: str) -> "dict[str, int]":
    tree = ast.parse(source)
    got = dict.fromkeys(LIMITS, 0)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level:
            got["private names of another module"] += sum(1 for a in node.names if a.name.startswith("_") and not a.name.startswith("__"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (node.end_lineno or 0) - node.lineno + 1 > LONG:
            got["long functions"] += 1
        elif isinstance(node, ast.Attribute) and node.attr.startswith("_") and not node.attr.startswith("__"):
            owner = node.value
            if not (isinstance(owner, ast.Name) and owner.id in ("self", "cls")):
                got["private names of another module"] += 1
        elif isinstance(node, ast.ExceptHandler):
            names = ast.dump(node.type) if node.type is not None else ""
            if node.type is None or "id='Exception'" in names or "id='BaseException'" in names:
                got["catch-all handlers"] += 1
    return got


class TreesAreRemovedInOnePlace(unittest.TestCase):
    """``rmtree`` told to ignore errors, over a folder holding git's read-only packs leaves them on Windows and says nothing.  ``git_util.remove_tree``
    deletes them and says what stays.  ``restore_run`` removes its own scratch with an error that is raised."""

    def test_no_other_module_removes_a_tree_itself(self):
        package = BLOB.parent
        found = sorted(
            path.relative_to(package).as_posix()
            for path in package.rglob("*.py")
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            if (isinstance(node, ast.Attribute) and node.attr == "rmtree") or (isinstance(node, ast.keyword) and node.arg == "ignore_errors"))
        self.assertEqual(sorted(set(found)), ["git_util.py", "snapshot/restore_run.py"])


class SizesAreReadInOnePlace(unittest.TestCase):
    """Seven copies of ``{name: size}`` disagreed: one took a missing size for a file that is gone, one counted folders (2026-12-26).  Every other read of ``"size"`` in the package is in a function
    listed here, each about one entry it has in hand.  ``blob/`` keeps its own listings, and in ``snapshot/`` a size is mostly a manifest's."""

    READERS = {
        "backup.py": {"tree"}, "helper.py": {"cmd_fetch", "download_missing"}, "lfs.py": {"_classify", "handle_upload", "handle_download"},
        "client.py": {"_landed_after_lost_answer", "_says_what_it_stored", "_wrong_stored_size", "_upload_chunked", "_chunk_verdict"},
        "listing.py": {"listed_size", "file_of", "judged"}, "object_repair.py": {"_holds_object", "repair_object"}, "refs.py": {"iter_refs"}, "repolog.py": {"_decode", "sizes"},
    }

    @staticmethod
    def readers(source: str) -> "set[str]":
        found = set()

        def walk(node: ast.AST, function: str) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                function = node.name
            key = node.args[0] if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args else \
                node.slice if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load) else None
            if isinstance(key, ast.Constant) and key.value == "size":
                found.add(function)
            for child in ast.iter_child_nodes(node):
                walk(child, function)

        walk(ast.parse(source), "")
        return found

    def test_no_other_function_reads_a_size_itself(self):
        package = pathlib.Path(__file__).resolve().parent.parent / "git_remote_seafile"
        found = {path.name: names for path in sorted(package.glob("*.py")) if (names := self.readers(path.read_text(encoding="utf-8")))}
        self.assertEqual(found, self.READERS, "use listing.file_sizes or listing.listed_size; a function that is gone or renamed leaves the list")

    def test_every_way_to_write_it_is_seen(self):
        for form in ('{e["name"]: e.get("size") for e in x}', 'int(e["size"])', 'e.get("size", 0)', 'dict((e["name"], e["size"]) for e in x)', '{e["name"]:\n e.get("size") or 0\n for e in x}'):
            self.assertEqual(self.readers(f"def f(x, e):\n return ({form})"), {"f"}, form)


class EveryExcludePatternIsTried(unittest.TestCase):
    """``any(exclude_matches(path, p) for p in excludes)`` stops at the first hit, so a pattern that did nothing cannot be told from one never tried.
    ``stage.is_left_out`` tries all and records which did something (W134)."""

    def test_no_module_asks_any_of_the_patterns(self):
        found = []
        for path in BLOB.parent.rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if not (isinstance(node, ast.Call) and getattr(node.func, "id", "") == "any" and node.args and isinstance(node.args[0], ast.GeneratorExp)):
                    continue
                looped = {getattr(loop.target, "id", "") for loop in node.args[0].generators}
                for call in ast.walk(node.args[0].elt):
                    name = getattr(getattr(call, "func", None), "attr", getattr(getattr(call, "func", None), "id", ""))
                    if name == "exclude_matches" and getattr(call.args[1], "id", "") in looped:          # the loop runs over the patterns
                        found.append(f"{path.name}:{node.lineno}")
        self.assertEqual(found, [], "call stage.is_left_out")


class Ratchets(unittest.TestCase):
    def test_no_count_rises_and_a_fallen_one_is_written_down(self):
        total = dict.fromkeys(LIMITS, 0)
        for path in sorted(BLOB.glob("*.py")):
            for name, n in count(path.read_text(encoding="utf-8")).items():
                total[name] += n
        self.assertEqual(total, LIMITS, "above a limit: do not add; below it: lower the number in tests/test_ratchets.py")

    def test_the_counter_counts(self):
        got = count("from .a import _x\ndef f():\n    store._list(1)\n    self._mine()\n    try:\n        pass\n    except Exception:\n        pass\n" + "def g():\n" + "    pass\n" * 61)
        self.assertEqual(got, {"long functions": 1, "private names of another module": 2, "catch-all handlers": 1})


ROOT = BLOB.parent.parent
#: the writes of the server client: a test double that defines or fakes one of these stands in for it
WRITES = {"upload_file", "mkdir_p", "delete_entry", "delete_file_checked", "batch_delete_files", "remove_leftover", "move_entries", "copy_entries", "rename_entry", "rename_dir"}
#: the whole package, and the tests' stand-ins for the client.  Only down.
PACKAGE_LIMITS = {"splitlines on text": 24, "one not-found read as an empty folder": 1, "catch-all handlers": 133, "client typed as Any": 0, "functions over 80 lines": 49, "hand-made fake writes in tests": 28, "MagicMock clients in tests": 210}


def count_package(source: str) -> "dict[str, int]":
    got = {"catch-all handlers": 0, "client typed as Any": 0, "functions over 80 lines": 0, "one not-found read as an empty folder": 0, "splitlines on text": 0}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ExceptHandler):
            names = ast.dump(node.type) if node.type is not None else ""
            if node.type is None or "id='Exception'" in names or "id='BaseException'" in names:
                got["catch-all handlers"] += 1
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "splitlines":
            got["splitlines on text"] += 1          # also breaks at U+2028, U+0085, \x0b, \x0c: git output with a path in it goes through git_util.lines
        elif isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or) and isinstance(node.values[0], ast.Call) and getattr(node.values[0].func, "attr", "") == "list_dir_checked":
            got["one not-found read as an empty folder"] += 1          # list_dir asks the parent before it believes "not there"
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if (node.end_lineno or 0) - node.lineno + 1 > 80:
                got["functions over 80 lines"] += 1
            for arg in [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]:
                if arg.arg == "client" or arg.arg.endswith("_client"):
                    if arg.annotation is not None and "Any" in ast.unparse(arg.annotation):
                        got["client typed as Any"] += 1
    return got


def count_fakes(source: str) -> "dict[str, int]":
    got = {"hand-made fake writes in tests": 0, "MagicMock clients in tests": 0}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ClassDef):
            got["hand-made fake writes in tests"] += sum(isinstance(item, ast.FunctionDef) and item.name in WRITES for item in node.body)
        elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) and getattr(node.value.func, "id", getattr(node.value.func, "attr", "")) in ("MagicMock", "Mock"):
            got["MagicMock clients in tests"] += sum("client" in ast.unparse(target).lower() for target in node.targets)
    return got


class PackageRatchets(unittest.TestCase):
    """A catch-all handler hides a mistake, ``Any`` hides it from the type checker, and a hand-made client answers what its author expected
    (a refused delete passed for a done one that way, 2026-12-14): drive the real client against ``e2e_harness.SeafileStub`` instead."""

    def total(self) -> "dict[str, int]":
        total = dict.fromkeys(PACKAGE_LIMITS, 0)
        for path in sorted((ROOT / "git_remote_seafile").rglob("*.py")):
            for name, n in count_package(path.read_text(encoding="utf-8")).items():
                total[name] += n
        for path in sorted((ROOT / "tests").glob("*.py")):
            for name, n in count_fakes(path.read_text(encoding="utf-8")).items():
                total[name] += n
        return total

    def test_no_count_rises_and_a_fallen_one_is_written_down(self):
        self.assertEqual(self.total(), PACKAGE_LIMITS, "above a limit: do not add; below it: lower the number in tests/test_ratchets.py")

    def test_the_counters_count(self):
        got = count_package("def f(client: Any):\n    try:\n        pass\n    except Exception:\n        pass\n" + "def g():\n" + "    pass\n" * 81)
        self.assertEqual(got, {"catch-all handlers": 1, "client typed as Any": 1, "functions over 80 lines": 1, "one not-found read as an empty folder": 0, "splitlines on text": 0})
        self.assertEqual(count_package("x = client.list_dir_checked(r, p) or []\ny = client.list_dir_checked(r, p)\nz = client.list_dir(r, p) or []\n")["one not-found read as an empty folder"], 1)
        got = count_fakes("class F:\n    def delete_entry(self):\n        return True\nclient = MagicMock()\n")
        self.assertEqual(got, {"hand-made fake writes in tests": 1, "MagicMock clients in tests": 1})


class OptionsOnlyBecomeFewer(unittest.TestCase):
    """Ease of use is goal 3 of PRINCIPLES.md: few options, and a default that is right for nearly everyone.

    A new option is the maintainer's decision.  Look first for a default, or for something the tool can find out itself."""
    LIMITS = {"the main command": 11, "sfblob": 29, "git seafile-snapshot": 25}

    @staticmethod
    def declared(source: str) -> int:
        """The ``add_argument`` calls that declare an option (a positional argument is none)."""
        return sum(isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "add_argument"
                   and any(isinstance(a, ast.Constant) and str(a.value).startswith("-") for a in node.args) for node in ast.walk(ast.parse(source)))

    def test_no_count_rises_and_a_fallen_one_is_written_down(self):
        from git_remote_seafile import cli
        package = ROOT / "git_remote_seafile"
        got = {"the main command": sum(row[0].startswith("--") for *_, rows in cli._COMMANDS for row in rows)}
        for name, folder in (("sfblob", "blob"), ("git seafile-snapshot", "snapshot")):
            got[name] = sum(self.declared(path.read_text(encoding="utf-8")) for path in sorted((package / folder).rglob("*.py")))
        self.assertEqual(got, self.LIMITS, "above a limit: find a default instead of a new option; below it: lower the number in tests/test_ratchets.py")
        others = [p.name for p in package.glob("*.py") if self.declared(p.read_text(encoding="utf-8"))]
        self.assertEqual(others, [], "options declared outside the three commands are not counted: count them here")

    def test_the_counter_counts(self):
        self.assertEqual(self.declared('p.add_argument("-n", "--dry-run")\np.add_argument("file")\np.add_argument("--yes")\n'), 2)


if __name__ == "__main__":
    unittest.main()
