"""Every command the package advises is a command that exists, with options it has (round 8, Opus item 6.3; class N).

A message that ends "run `git-remote-seafile repair <url>`" is a promise.  Three times a way out named a command that did not do what the message said (W156, W160, Opus F4), and a renamed option
leaves the old advice in every string that quoted it.  This reads every quoted advice in the package (``git-remote-seafile WORD ...`` or ``sfblob WORD ...`` inside backticks or single quotes)
and checks the word is a real subcommand and every ``--option`` in it is one of that subcommand's.  What the advised command *does* about the damage it is advised for is the job of the test of
each message (a fixture per advice is a later step); this is the part a machine can check for all of them at once.
"""

from __future__ import annotations

import argparse
import re
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent / "git_remote_seafile"
ADVICE = re.compile(r"[`']((?:git-remote-seafile|sfblob) [^`'\n]*)[`']")
#: words of prose that follow the program's name in a quotation that is not advice
NOT_ADVICE = {"<cmd>", "<command>", "<that"}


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


def advice() -> "list[tuple[str, str]]":
    out = []
    for path in sorted(PACKAGE.rglob("*.py")):
        for match in ADVICE.finditer(path.read_text(encoding="utf-8")):
            out.append((path.relative_to(PACKAGE).as_posix(), match.group(1)))
    return out


class EveryAdvisedCommandExists(unittest.TestCase):
    def test_the_word_and_the_options_are_real(self):
        sfblob, helper = _sfblob(), _helper()
        problems = []
        for where, text in advice():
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


if __name__ == "__main__":
    unittest.main()
