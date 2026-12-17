"""A golden table holds nothing one platform wrote (W193).

The first CI run of the outcome tables failed on Linux and macOS, because the tables had been written on Windows and one
fixture's files differed in their change times there.  This keeps a table free of the marks of a host (drive letters,
backslash paths, WSL and home folders, a temporary folder's name); a difference of behaviour is found by running the tables
on Linux, which ``python tools/gates.py --linux`` does before a push to CI.
"""

from __future__ import annotations

import pathlib
import re
import unittest

_GOLDEN = pathlib.Path(__file__).resolve().parent / "golden"
_HOST = (
    (re.compile(r"\b[A-Za-z]:(?:\\\\|/)(?!/)"), "a Windows drive path, in either slash"),
    (re.compile(r"\\\\(Users|AppData|Temp)\\\\"), "a Windows folder"),
    (re.compile(r"/(mnt/[a-z]|home|Users|var/folders)/"), "a home or WSL folder"),
    (re.compile(r"/tmp/[A-Za-z0-9_.-]{6,}"), "a temporary folder's name"),
    (re.compile(r"grs-(payload|linux|lin)[.A-Za-z0-9_-]*"), "a test folder's name"),
    (re.compile(r"\bWSL\b|\bMSYS\b"), "a host's name"),
)


class TheTablesAreNeutral(unittest.TestCase):
    def test_no_golden_file_names_a_host(self):
        files = sorted(p for p in _GOLDEN.iterdir() if p.is_file())
        self.assertTrue(files)
        found = []
        for path in files:
            text = path.read_text(encoding="utf-8", errors="replace")
            for pattern, what in _HOST:
                for match in pattern.finditer(text):
                    found.append(f"{path.name}: {what}: {match.group(0)!r}")
        self.assertEqual(found, [], "mask it in the test that writes the table")


if __name__ == "__main__":
    unittest.main()
