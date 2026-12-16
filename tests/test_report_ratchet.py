"""A command on the report ends through it: no literal exit code, no ``print``, no ``sys.std*.write`` (step 6 of the report refactor).

Every function of the migrated modules that holds a ``report`` (a parameter, or one it makes) is checked, so a command moved
onto the report later is covered without being listed; the ones listed below are checked whether or not they still name it, so a
command cannot slip off the report either.
"""

from __future__ import annotations

import ast
import pathlib
import unittest

_PACKAGE = pathlib.Path(__file__).resolve().parent.parent / "git_remote_seafile"
_MODULES = ("cli.py", "lfs_setup.py", "login.py")

#: on the report for good: moving one of these off it is a change to make on purpose
_REQUIRED = {
    "cli.py": {"_cmd_doctor", "_doctor", "_accept_rollback", "_cmd_upgrade", "_upgrade_all", "_verify_upgrade", "_cmd_gc", "_gc_format_2", "_cmd_repair",
               "_repair_format_2", "_cmd_set_head", "_cmd_desktop_url", "_cmd_version", "_usage", "_error", "_refuse"},
    "lfs_setup.py": {"run_lfs_setup"},
    "login.py": {"run_login", "_store_in_git"},
}
#: (module, function) -> the one write that is not a message: a blank line on stderr before an error after a prompt
_ALLOWED_WRITES = {("login.py", "run_login"): 'sys.stderr.write("\\n")'}


def _holds_a_report(node: "ast.FunctionDef") -> bool:
    if any(a.arg == "report" for a in (*node.args.args, *node.args.kwonlyargs)):
        return True
    return any(isinstance(n, ast.Name) and n.id == "CommandReport" for n in ast.walk(node))


def _functions(module: str) -> "dict[str, ast.FunctionDef]":
    tree = ast.parse((_PACKAGE / module).read_text(encoding="utf-8"))
    return {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}


def violations(module: str, name: str, node: "ast.FunctionDef") -> "list[str]":
    found = []
    for inner in ast.walk(node):
        if isinstance(inner, ast.Return) and isinstance(inner.value, ast.Constant) and type(inner.value.value) is int:
            found.append(f"{module}:{name}:{inner.lineno} returns the literal exit code {inner.value.value}")
        elif isinstance(inner, ast.Call):
            text = ast.unparse(inner)
            if isinstance(inner.func, ast.Name) and inner.func.id == "print":
                found.append(f"{module}:{name}:{inner.lineno} prints: {text[:60]}")
            elif text.startswith(("sys.stdout.write", "sys.stderr.write")) and _ALLOWED_WRITES.get((module, name)) != text.replace("'", '"'):
                found.append(f"{module}:{name}:{inner.lineno} writes for itself: {text[:60]}")
    return found


class MigratedCommandsEndThroughTheReport(unittest.TestCase):
    def test_no_literal_exit_code_no_print_no_write(self):
        found: "list[str]" = []
        for module in _MODULES:
            for name, node in _functions(module).items():
                if name in _REQUIRED[module] or _holds_a_report(node):
                    found += violations(module, name, node)
        self.assertEqual(found, [], "a command on the report ends with report.finish()/usage() and says through report.say/note/warn/error")

    def test_the_listed_commands_are_there_and_hold_a_report(self):
        for module, names in _REQUIRED.items():
            functions = _functions(module)
            for name in names:
                with self.subTest(module=module, name=name):
                    self.assertIn(name, functions)
                    self.assertTrue(_holds_a_report(functions[name]) or name in ("_usage", "_error", "_refuse"), "no report any more")


if __name__ == "__main__":
    unittest.main()
