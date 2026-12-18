"""A date typed or sent with a trailing ``Z`` is read on every Python the package supports (round 11b, Opus B7: ``fromisoformat`` took no ``Z`` before 3.11)."""

from __future__ import annotations

import pathlib
import re
import unittest

from git_remote_seafile.units import parse_iso_time

PACKAGE = pathlib.Path(__file__).resolve().parent.parent / "git_remote_seafile"


class ParseIsoTime(unittest.TestCase):
    def test_z_is_utc_and_offsets_and_plain_forms_still_read(self):
        self.assertEqual(parse_iso_time("2026-11-01T10:30Z").timestamp(), 1793529000.0)
        self.assertEqual(parse_iso_time("2026-11-01T10:30:00z"), parse_iso_time("2026-11-01T10:30:00+00:00"))
        self.assertEqual(parse_iso_time("2026-11-01T10:30+02:00").timestamp(), 1793521800.0)
        self.assertEqual(parse_iso_time("2026-11-01").year, 2026)
        with self.assertRaises(ValueError):
            parse_iso_time("not a date")

    def test_nothing_else_calls_fromisoformat_directly(self):
        bad = [f"{p.relative_to(PACKAGE.parent).as_posix()}:{n}" for p in PACKAGE.rglob("*.py") if p.name != "units.py"
               for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1) if re.search(r"\.fromisoformat\(", line)]
        self.assertEqual(bad, [], "use units.parse_iso_time")


if __name__ == "__main__":
    unittest.main()
