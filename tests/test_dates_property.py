"""The date rows against the keep set over generated stores (``tools/dates_property.py``; round 21, GLM-5.4, D100)."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import pathlib
import sys
import unittest

_SPEC = importlib.util.spec_from_file_location("dates_property", pathlib.Path(__file__).resolve().parent.parent / "tools" / "dates_property.py")
dp = importlib.util.module_from_spec(_SPEC)
sys.modules["dates_property"] = dp
_SPEC.loader.exec_module(dp)


def run(n: int) -> "set[str]":
    with contextlib.redirect_stdout(io.StringIO()):
        tally = dp.main(n)
    return {k for k in tally if k.startswith(("keep_set", "ROW", "CAND"))}


class TheRowsAreHonest(unittest.TestCase):
    def test_every_row_is_freed_at_its_dates_and_counted_once(self):
        self.assertEqual(run(120), set())

    def test_the_check_can_fail(self):
        real = dp.hk.Housekeeper._dates

        def a_day_late(st, sizes_of, now=0, **kw):
            return [{**r, "space_back": (r["bytes_may_go"] + 86400) if r["bytes_may_go"] is not None else None} for r in real(st, sizes_of, now, **kw)]

        dp.hk.Housekeeper._dates = staticmethod(a_day_late)
        try:
            self.assertIn("ROW3: the row's dates disagree with one another", run(60))
        finally:
            dp.hk.Housekeeper._dates = staticmethod(real)


if __name__ == "__main__":
    unittest.main()
