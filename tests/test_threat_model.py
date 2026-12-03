"""THREAT_MODEL.md names the tests that hold it: each must exist.  And its row 3: no control character reaches a terminal."""
from __future__ import annotations

import io
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from git_remote_seafile.blob.cli_common import Printer  # noqa: E402


class TheThreatModel(unittest.TestCase):
    def test_every_named_test_exists(self):
        named = set(re.findall(r"`(test_[a-z0-9_]+)`", (ROOT / "THREAT_MODEL.md").read_text(encoding="utf-8")))
        defined = {m for p in (ROOT / "tests").glob("test_*.py") for m in re.findall(r"def (test_[a-z0-9_]+)\(", p.read_text(encoding="utf-8"))}
        self.assertGreater(len(named), 10)
        self.assertEqual(sorted(named - defined), [])

    def test_control_characters_never_reach_the_terminal(self):
        out, err = io.StringIO(), io.StringIO()
        p = Printer(False, out, err)
        p.line("a\x1b[2Jb\x9b31mc\x7f\td\ne é")
        p.note("n\x9d0;title\x07")
        self.assertEqual(out.getvalue(), r"a\x1b[2Jb\x9b31mc\x7f" + "\td\ne é\n")
        self.assertEqual(err.getvalue(), r"n\x9d0;title\x07" + "\n")


if __name__ == "__main__":
    unittest.main()
