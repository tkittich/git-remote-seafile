"""Every command of ``git-remote-seafile`` that can change a repository says how it protects it (ROOT_CLASSES.md classes B, G, N).

The audit of 2026-12-12 found no guard that every writing command checks the format (and so the fence of an older version) before it
writes.  A new command in ``_HANDLERS`` fails this test until somebody classifies it; a command listed as format-2-only must reach
``_in_format_2`` (which refuses an old-format repository with the upgrade hint and reads the log head), and one listed as a repair
path says so.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

_CLI = Path(__file__).resolve().parent.parent / "git_remote_seafile" / "cli.py"

FORMAT_2 = "reads the log head first (`_in_format_2`): an old-format repository is refused with the upgrade hint, and an upgraded one is fenced"
OWN = "does its own work against the log or the server and is classified by reason below"
READ_ONLY = "changes no repository"

# command -> (kind, reason)
REVIEWED = {
    "gc": (FORMAT_2, "forget, sweep and merge go through entries; deletes follow an entry (test_delete_inventory)"),
    "repair": (FORMAT_2, "only adds: damaged names move to a retired list, nothing is deleted (test_repair2)"),
    "set-head": (FORMAT_2, "writes one log entry, read back by the log itself (test_cli_format2)"),
    "upgrade": (OWN, "is the one command that moves a repository to format 2: it takes the ticket, waits for older versions and writes entry 0 last (test_upgrade2)"),
    "doctor": (OWN, "reads; its writes are a probe file it removes, and --accept-rollback, which records a decision in the clone and writes one log entry that restarts the month of the retired lists (test_helper_log)"),
    "lfs-transfer": (OWN, "uploads Git LFS objects by name used once; every upload is listed back at its size (test_lfs)"),
    "lfs-setup": (READ_ONLY, "writes git config in the clone and refuses to overwrite a path set by hand (test_lfs_setup)"),
    "login": (READ_ONLY, "writes the token to git's credential store or a file; no repository"),
    "desktop-url": (READ_ONLY, "prints a URL and writes nothing"),
    "snapshot": (OWN, "runs the snapshot tool, whose writes are classified in test_write_sites and whose push goes through the same helper"),
    "version": (READ_ONLY, "prints the version and writes nothing"),
}


def _handlers() -> dict[str, str]:
    tree = ast.parse(_CLI.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "_HANDLERS" for t in node.targets):
            return {k.value: v.id for k, v in zip(node.value.keys, node.value.values, strict=True)}
    raise AssertionError("_HANDLERS not found in cli.py")


def _calls(function: str) -> set[str]:
    tree = ast.parse(_CLI.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == function:
            return {n.func.id for n in ast.walk(node) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    raise AssertionError(f"{function} not found")


class EveryCommandSaysHowItWrites(unittest.TestCase):
    def test_no_command_is_unclassified(self):
        self.assertEqual(sorted(set(_handlers()) - set(REVIEWED)), [],
                         "a new command: classify it in REVIEWED (how it protects the repository), and give it a test")

    def test_no_classified_command_is_gone(self):
        self.assertEqual(sorted(set(REVIEWED) - set(_handlers())), [], "a command left: delete its row")

    def test_a_command_listed_as_format_2_reaches_the_format_check(self):
        for command, (kind, _why) in REVIEWED.items():
            if kind != FORMAT_2:
                continue
            with self.subTest(command):
                self.assertIn("_in_format_2", _calls(_handlers()[command]),
                              f"{command} writes a repository and must check its format first")

    def test_every_row_has_a_reason(self):
        for command, (_kind, why) in REVIEWED.items():
            with self.subTest(command):
                self.assertGreater(len(why), 20)


if __name__ == "__main__":
    unittest.main()
