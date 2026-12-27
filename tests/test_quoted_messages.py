"""What the runbook and the error table of the user guide quote is what the tools print: a person looks for the words on the screen.

Four quotes of the runbook were of messages that had been reworded or were gone (2026-12-27)."""
from __future__ import annotations

import ast
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
#: words of git, of the server or of a file name, not of this tool
NOT_OURS = ("fatal: bad object", "fatal: unable to create", "fatal: remote helper", "clone succeeded, but checkout failed", "sfconflict user date", "refs/heads/upgraded do not delete")
PLACEHOLDER = re.compile(r"\.\.\.|…|<[^>]*>|\b[NMKX]\b|\d+[\d.,]*|'[^']*'|\"[^\"]*\"|\(s\)|\(ies\)|https?://|n director")


def printed() -> str:
    """Every text in the package, the holes of an f-string left as holes."""
    texts = []
    for path in (ROOT / "git_remote_seafile").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        notes = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}          # docstrings: nobody sees them on a screen
        for node in ast.walk(tree):
            if id(node) in notes:
                continue
            if isinstance(node, ast.JoinedStr):
                texts.append("".join(str(v.value) if isinstance(v, ast.Constant) else "\0" for v in node.values))
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                texts.append(node.value)
    return re.sub(r"\s+", " ", " ".join(texts)).lower()


def quoted(text: str) -> "list[str]":
    """The messages among the quoted words of *text*: four words or more that are no command."""
    lines = re.sub(r"(?ms)^```.*?^```", "", text).splitlines()          # a span ends on its line: one odd backtick must not turn the rest round
    return [q for line in lines for q in re.findall(r"`([^`]+)`", line) if q.count(" ") >= 3 and not re.match(r"(git|git-remote-seafile|sfblob|sfsnap|pip|python|refs?\.)\s|--|[A-Z_]+=", q)]


def missing(quote: str, source: str) -> "list[str]":
    quote = re.sub(r"^(Error|Warning|Notice|Note|Hint): ", "", quote)          # the level is often added elsewhere
    parts = (part.strip(" .,:;()").lower() for part in PLACEHOLDER.split(quote))
    return [part for part in parts if len(part) >= 12 and part not in source and not part.startswith(NOT_OURS)]


class QuotedMessages(unittest.TestCase):
    def test_what_the_guides_quote_is_printed(self) -> None:
        source = printed()
        guide = (ROOT / "USER_GUIDE.md").read_text(encoding="utf-8")
        table = "\n".join(line.split(" | ")[0] for line in guide.split("### Common Issues", 1)[1].splitlines() if line.startswith("| "))
        gone = [f"{name}: {part!r}" for name, text in (("RUNBOOK.md", (ROOT / "RUNBOOK.md").read_text(encoding="utf-8")), ("USER_GUIDE.md", table))
                for quote in quoted(text) for part in missing(quote, source)]
        self.assertEqual(gone, [], "a guide quotes words that no tool prints: quote what is printed now")

    def test_a_reworded_message_is_seen(self) -> None:
        self.assertEqual(missing("another client wrote entry N first", printed()), ["another client wrote entry"])


if __name__ == "__main__":
    unittest.main()
