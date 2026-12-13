"""Two source-reading guards for the 0.12 overlay code (round 27, the architect's suggestions E2 and E3).  Run with ``unittest``.

* Nothing but ``overlay_ops`` reads ``server_floor`` to *decide* (round 27: four bugs were one cause, a floor frozen on a quiet store; ``overlay_ops.server_now`` is the one place for "now").
* Every command a message names in backticks exists: ``sfblob VERB`` is a command, and ``git-remote-seafile doctor ... --flag`` names a flag the doctor has
  (``TheHintsRun`` in ``test_overlay_cli_r24`` covers ``sfblob VERB``; it did not catch ``doctor --set-history``, which is another program).
"""

from __future__ import annotations

import pathlib
import re
import unittest

import git_remote_seafile
from git_remote_seafile.blob import overlay_cli

PKG = pathlib.Path(git_remote_seafile.__file__).parent
BLOB = PKG / "blob"


class TheOnePlaceForNow(unittest.TestCase):
    ALLOWED = {"overlay_ops.py": None, "cli_common.py": 1}                # cli_common: ``get --at 7d`` counts back from the floor on purpose (a date the person reads, not a decision)

    def test_only_overlay_ops_reads_the_server_floor(self):
        for path in sorted(BLOB.glob("*.py")):
            n = sum(1 for line in path.read_text(encoding="utf-8").splitlines() if "server_floor" in line and not line.lstrip().startswith("#"))
            allowed = self.ALLOWED.get(path.name, 0)
            if allowed is None:
                continue
            self.assertLessEqual(n, allowed, f"{path.name} reads server_floor {n} time(s): decide with overlay_ops.server_now, or a record's listed time")


class TheMessagesNameRealCommands(unittest.TestCase):
    BACKTICKED = re.compile(r"`((?:sfblob|git-remote-seafile doctor)[^`]*)`")

    def test_every_other_program_a_message_names_exists(self):
        doctor_source = (PKG / "cli.py").read_text(encoding="utf-8")
        seen = 0
        for path in sorted(BLOB.glob("*.py")):
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                for m in self.BACKTICKED.finditer(line):
                    text = m.group(1)
                    where = f"{path.name}:{lineno}: `{text}`"
                    if text.startswith("sfblob"):
                        words = text.split()[1:]
                        if not words or not re.match(r"^[a-z-]+$", words[0]):
                            continue                                    # "sfblob ..." or "sfblob {verb}": a pattern, not a command
                        self.assertIn(words[0], overlay_cli.VERBS, where)
                    else:
                        for flag in re.findall(r"--[a-z][a-z-]*", text):
                            self.assertIn(f'"{flag}"', doctor_source, f"{where}: the doctor has no {flag}")
                    seen += 1
        self.assertGreater(seen, 2)


class TheProbesNameRealCommands(unittest.TestCase):
    """A probe runs only in the Docker drills, so a removed command in one is found late (the drills of 2026-12-13 found ``migrate``)."""

    def test_every_verb_a_probe_passes_to_sfblob_exists(self):
        import pathlib
        import re

        from git_remote_seafile.blob import overlay_cli
        tools = pathlib.Path(__file__).resolve().parent.parent / "tools"
        wrong = [f"{p.name}: {verb}" for p in sorted(tools.glob("probe_*.py")) for verb in re.findall(r"\bsf\(\s*\"([a-z-]+)\"", p.read_text(encoding="utf-8"))
                 if verb not in overlay_cli.VERBS]
        self.assertEqual(wrong, [])


if __name__ == "__main__":
    unittest.main()
