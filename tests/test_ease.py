"""The rule for every decision: the fewest commands and options that do the job.

These limits are today's counts.  Taking something away means lowering a number here; adding means raising one,
which is the moment to ask whether a default right for nearly everyone would do instead.
"""

from __future__ import annotations

import argparse
import pathlib
import re
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from git_remote_seafile import cli, snapshot as snap  # noqa: E402
from git_remote_seafile.blob import overlay_cli  # noqa: E402

#: git-remote-seafile: commands, and options over all of them.
HELPER_COMMANDS, HELPER_OPTIONS = 11, 11
#: sfblob: commands, and each command's own options (--store, --json and --dry-run, which all have, not counted).
STORE_COMMANDS = 12
STORE_OPTIONS = {"cat": 1, "config": 0, "delete": 2, "free": 0, "get": 3, "init": 1, "ls": 3, "put": 2,
                 "root": 1, "status": 6, "undo": 1, "upgrade": 5}
#: git seafile-snapshot: what each command reads.
SNAPSHOT_OPTIONS = {"drill": 7, "gc": 10, "maintain": 5, "restore": 10, "snapshot": 16, "status": 9, "verify": 6}
#: The options in the first group of the snapshot tool's help: what a new user reads first.
EVERYDAY = 8


def _store_parsers() -> "dict[str, argparse.ArgumentParser]":
    for action in overlay_cli._parser()._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    raise AssertionError("sfblob has no subcommands")


def counts() -> "dict[str, object]":
    common = {"--help", "--store", "--json", "--dry-run"}
    store = {name: sum(1 for a in p._actions if a.option_strings and not common & set(a.option_strings))
             for name, p in _store_parsers().items()}
    every = frozenset(snap.cli_args.option_table().values()) - frozenset(snap.cli_args.DEPRECATED_OPTIONS)
    reads = {c.mode: len([f for f in snap.subcommands.allowed(c.mode, every) - frozenset(snap.cli_args.DEPRECATED_OPTIONS) if f.startswith("--")])
             for c in snap.subcommands.COMMANDS}
    text = snap.cli_args.build_parser("snapshot").format_help()
    first = text[text.index("everyday options:"):text.index("for scheduled runs:")]
    return {
        "helper commands": len(cli._COMMANDS),
        "helper options": sum(len(options) for *_rest, options in cli._COMMANDS),
        "store commands": len(store),
        "store options": store,
        "snapshot options": reads,
        "everyday": len(re.findall(r"^  (?:-\w, )?--[\w-]+", first, re.M)),
    }


class FewCommandsAndOptions(unittest.TestCase):
    maxDiff = None

    def test_no_count_changes_without_being_written_down_here(self):
        self.assertEqual(counts(), {
            "helper commands": HELPER_COMMANDS,
            "helper options": HELPER_OPTIONS,
            "store commands": STORE_COMMANDS,
            "store options": STORE_OPTIONS,
            "snapshot options": SNAPSHOT_OPTIONS,
            "everyday": EVERYDAY,
        })

    def test_the_first_group_of_the_help_stays_short(self):
        self.assertLessEqual(counts()["everyday"], 9)

    def test_every_option_of_the_store_that_needs_explaining_is_explained_or_is_a_plain_word(self):
        """A flag with a value must say what the value is."""
        for name, parser in _store_parsers().items():
            for action in parser._actions:
                if action.option_strings and action.nargs != 0 and "--help" not in action.option_strings:
                    with self.subTest(command=name, option=action.option_strings):
                        self.assertTrue(action.metavar or action.help or action.option_strings == ["--store"])


if __name__ == "__main__":
    unittest.main()
