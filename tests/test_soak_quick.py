"""A short soak for ``gates --quick`` (round 27 backlog 1): a freeing run every day, 14 simulated days, a burst of 30 files put on day 8 and deleted on day 9 so that one run has 30
objects due at once, and the invariants checked after every step (including A8: a finished run leaves no tombstone).  The longer variants are in ``test_soak`` and ``tools/soak.py``."""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest

_SPEC = importlib.util.spec_from_file_location("soak", pathlib.Path(__file__).resolve().parent.parent / "tools" / "soak.py")
soak = importlib.util.module_from_spec(_SPEC)
sys.modules["soak"] = soak
_SPEC.loader.exec_module(soak)


class TheQuickSoak(soak.Soak):
    def setUp(self) -> None:
        saved = (soak.CLEAN, soak.BURST, soak.DAYS)
        soak.CLEAN, soak.BURST, soak.DAYS = True, 30, 14
        self.addCleanup(lambda: (setattr(soak, "CLEAN", saved[0]), setattr(soak, "BURST", saved[1]), setattr(soak, "DAYS", saved[2])))
        super().setUp()


if __name__ == "__main__":
    unittest.main()
