"""Two source-reading guards for the 0.12 overlay code (round 27, the architect's suggestions E2 and E3).  Run with ``unittest``.

* Nothing but ``overlay_ops`` reads ``server_floor`` to *decide* (round 27: four bugs were one cause, a floor frozen on a quiet store; ``overlay_ops.server_now`` is the one place for "now").
* Every command a message names in backticks exists: ``sfblob raw VERB FLAGS`` parses with 0.11's parser, and ``git-remote-seafile doctor ... --flag`` names a flag the doctor has
  (``TheHintsRun`` in ``test_overlay_cli_r24`` covers ``sfblob VERB``; it did not catch ``doctor --set-history``, which is another program).
"""

from __future__ import annotations

import pathlib
import re
import unittest

import git_remote_seafile
from git_remote_seafile.blob import cli as blob_cli

PKG = pathlib.Path(git_remote_seafile.__file__).parent
BLOB = PKG / "blob"


class TheOnePlaceForNow(unittest.TestCase):
    ALLOWED = {"overlay_ops.py": None, "overlay_cli.py": 1}              # overlay_cli: ``get --at 7d`` counts back from the floor on purpose (a date the person reads, not a decision)

    def test_only_overlay_ops_reads_the_server_floor(self):
        for path in sorted(BLOB.glob("*.py")):
            n = sum(1 for line in path.read_text(encoding="utf-8").splitlines() if "server_floor" in line and not line.lstrip().startswith("#"))
            allowed = self.ALLOWED.get(path.name, 0)
            if allowed is None:
                continue
            self.assertLessEqual(n, allowed, f"{path.name} reads server_floor {n} time(s): decide with overlay_ops.server_now, or a record's listed time")


class TheMessagesNameRealCommands(unittest.TestCase):
    BACKTICKED = re.compile(r"`((?:sfblob raw|git-remote-seafile doctor)[^`]*)`")

    def test_every_other_program_a_message_names_exists(self):
        parser = blob_cli._parser()
        doctor_source = (PKG / "cli.py").read_text(encoding="utf-8")
        seen = 0
        for path in sorted(BLOB.glob("*.py")):
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                for m in self.BACKTICKED.finditer(line):
                    text = m.group(1)
                    where = f"{path.name}:{lineno}: `{text}`"
                    if text.startswith("sfblob raw"):
                        words = text.split()[2:]
                        if not words or not re.match(r"^[a-z-]+$", words[0]):
                            continue                                    # "sfblob raw ..." or "sfblob raw {verb}": a pattern, not a command
                        words = [re.sub(r"\{[^}]*\}", "x", w) for w in words]
                        try:
                            parser.parse_args([w for w in words])
                        except SystemExit:
                            self.fail(f"{where} does not parse with 0.11's commands")
                    else:
                        for flag in re.findall(r"--[a-z][a-z-]*", text):
                            self.assertIn(f'"{flag}"', doctor_source, f"{where}: the doctor has no {flag}")
                    seen += 1
        self.assertGreater(seen, 2)


if __name__ == "__main__":
    unittest.main()
