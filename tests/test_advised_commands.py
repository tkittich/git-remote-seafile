"""Every command the package advises is a command that exists, with options it has (round 8, Opus item 6.3; class N).

A message that ends "run `git-remote-seafile repair <url>`" is a promise.  Three times a way out named a command that did not do what the message said (W156, W160, Opus F4), and a renamed option
leaves the old advice in every string that quoted it.  This reads every quoted advice in the package (``git-remote-seafile WORD ...`` or ``sfblob WORD ...`` inside backticks or single quotes)
and checks the word is a real subcommand and every ``--option`` in it is one of that subcommand's.  A command advised as a **cure** also names, in ``CURES``, the test that makes the damage and
runs it; every other advised command is in ``EVERYDAY``.  A new advice fails here until it is put in one of the two.
"""

from __future__ import annotations

import argparse
import ast
import re
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent / "git_remote_seafile"
ADVICE = re.compile(r"[`']((?:git-remote-seafile|sfblob) [^`'\n]*)[`']")
#: Every quotation of a command, double quotes included (round 12, P5-15: the ``sfblob`` hints are written in double quotes and nothing checked them).  This one only has the word and the
#: options judged; ``ADVICE`` alone decides which commands are cures, because usage lines and help texts quote commands too.
QUOTED = re.compile(r"(?:[`'\"]|[Nn]ext: |then: )((?:git-remote-seafile|sfblob) [^`'\"\n]*)")          # and an unquoted one after "Next:" or "then:" (round 12, P5-15)
#: words of prose that follow the program's name in a quotation that is not advice
NOT_ADVICE = {"<cmd>", "<command>", "<that", "is", "requires", "lists"}


#: command (with its options) -> the test that damages something and runs the command against it
CURES = {
    "sfblob status --verify --deep": "test_overlay_leftovers.ProvedCopyMoves.test_preserve_numbered_copy_beside_a_damaged_plain_file",
    "git-remote-seafile repair": "test_command_outcomes.Outcomes.test_repair_with_a_pack_gone_from_a_clone_that_has_it",
    "git-remote-seafile upgrade": "test_upgrade2.TakeInTests.test_what_an_old_client_wrote_after_the_upgrade_is_kept_under_a_side_name_and_pushing_goes_on",
    "git-remote-seafile doctor --accept-rollback": "test_helper_log.RefusalTests.test_accepting_the_rollback_lets_the_clone_go_on_and_says_what_it_accepted",
    "git-remote-seafile doctor --create-library": "test_doctor_library.TestCreateLibrary.test_create_library_makes_it_with_a_short_history_and_goes_on",
    "git-remote-seafile doctor --set-history": "test_doctor_library.TestHistory.test_set_history_changes_it_and_says_so",
    "sfblob status --repair": "test_overlay_cli_status.TheStatus.test_an_unreadable_file_is_named_and_repair_deletes_it_by_name_after_a_yes",
    "sfblob status --accept-revert": "test_overlay_cli_status.TheRevertGuard.test_a_reverted_library_is_refused_with_the_command_and_accepting_it_lets_the_put_go_on",
    "sfblob upgrade": "test_overlay_migrate.TheMigration.test_each_pin_and_what_no_pin_holds_become_names_and_nothing_is_uploaded_again",
    "sfblob upgrade --name-all": "test_overlay_migrate.TheMigration.test_a_naming_pass_after_the_lock_that_failed_is_said_and_name_all_finishes_it",
    "sfblob upgrade --forget-pins": "test_overlay_migrate.TheWayFrom011.test_the_pins_stay_unless_asked_and_go_once_their_files_have_names",
    "sfblob init --remove --store": "test_overlay_cli.TheStoresThisMachineKnows.test_a_mistyped_address_is_noticed_and_the_advised_command_forgets_it",
    "sfblob free": "test_overlay_cli_delete.AnUndoListedLate.test_it_still_keeps_the_bytes_when_free_runs",
    "sfblob undo": "test_overlay_lost_layer.LostLayer.test_deleting_a_damaged_undo_says_the_delete_applies_again",
}
#: looking, setting up, and ordinary work: nothing is damaged when they are advised
EVERYDAY = {"git-remote-seafile " + w for w in ("doctor", "gc", "gc --help", "lfs-setup", "login", "login --store")} | {
    "sfblob " + w for w in ("config", "delete", "get", "get --at", "init", "ls", "ls --at", "ls --deleted", "ls --history", "put", "root", "status", "status --paths", "status --verify")}


def commands() -> "set[str]":
    """Each advised command as ``program word --options``."""
    found = set()
    for _where, text in advice():
        words = text.split()
        if len(words) > 1 and words[1] not in NOT_ADVICE and not words[1].startswith(("{", "<", "-")):
            found.add(" ".join([words[0], words[1], *re.findall(r"(?<![\w-])--[a-z][a-z-]*", text)]))
    return found


def _sfblob() -> "dict[str, set[str]]":
    from git_remote_seafile.blob import overlay_cli
    parser = overlay_cli._parser()
    found: "dict[str, set[str]]" = {}
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                found[name] = {opt for a in sub._actions for opt in a.option_strings}
    return found


def _helper() -> "dict[str, str]":
    from git_remote_seafile import cli
    return {name: usage for name, usage, _summary, _options in cli._COMMANDS}


def advice(pattern: "re.Pattern[str]" = ADVICE) -> "list[tuple[str, str]]":
    out = []
    for path in sorted(PACKAGE.rglob("*.py")):
        for match in pattern.finditer(path.read_text(encoding="utf-8")):
            out.append((path.relative_to(PACKAGE).as_posix(), match.group(1)))
    return out


class EveryAdvisedCommandExists(unittest.TestCase):
    def test_the_word_and_the_options_are_real(self):
        sfblob, helper = _sfblob(), _helper()
        problems = []
        for where, text in advice(QUOTED):
            program, _, rest = text.partition(" ")
            words = rest.split()
            if not words or words[0] in NOT_ADVICE or words[0].startswith(("{", "<", "-")):
                continue
            word = words[0]
            options = re.findall(r"(?<![\w-])--[a-z][a-z-]*", rest)
            if program == "sfblob":
                if word not in sfblob:
                    problems.append(f"{where}: `{text}`: sfblob has no command {word!r}")
                    continue
                problems += [f"{where}: `{text}`: sfblob {word} has no option {o}" for o in options if o not in sfblob[word] and o != "--help"]
            else:
                if word not in helper:
                    problems.append(f"{where}: `{text}`: git-remote-seafile has no command {word!r}")
                    continue
                problems += [f"{where}: `{text}`: git-remote-seafile {word} does not list {o}" for o in options if o not in helper[word] and o != "--help"]
        self.assertEqual(problems, [])

    def test_there_is_advice_to_check(self):
        self.assertGreater(len(advice()), 30)
        self.assertGreater(len(advice(QUOTED)), len(advice()) + 20, "the double-quoted quotations are read too")


class EveryAdvisedCureHasATest(unittest.TestCase):
    def test_every_advised_command_is_a_cure_with_a_test_or_an_everyday_one(self):
        self.assertEqual(sorted(commands() - set(CURES) - EVERYDAY), [], "a new advice: add it to CURES with the test that runs it against the damage, or to EVERYDAY")
        self.assertEqual(sorted((set(CURES) | EVERYDAY) - commands()), [], "no longer advised: take the row out")

    def test_the_named_tests_exist_and_run_the_command(self):
        for command, name in CURES.items():
            with self.subTest(command=command):
                module, cls, method = name.split(".")
                source = (Path(__file__).parent / f"{module}.py").read_text(encoding="utf-8")
                found = {f"{c.name}.{m.name}": ast.get_source_segment(source, m) for c in ast.parse(source).body if isinstance(c, ast.ClassDef) for m in c.body if isinstance(m, ast.FunctionDef)}
                self.assertIn(f"{cls}.{method}", found)
                for word in command.split()[1:]:
                    self.assertIn(word, found[f"{cls}.{method}"], f"{name} does not run {word}")


if __name__ == "__main__":
    unittest.main()
