"""The soak (tools/soak.py, round 25, DeepSeek) capped for the suite: 16 simulated days of two machines through days with no freeing run, runs whose deletes the server refuses, and clean runs, every invariant checked after every step.  The full 32 days: ``python tools/soak.py``."""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest

_SPEC = importlib.util.spec_from_file_location("soak", pathlib.Path(__file__).resolve().parent.parent / "tools" / "soak.py")
soak = importlib.util.module_from_spec(_SPEC)
sys.modules["soak"] = soak
_SPEC.loader.exec_module(soak)
soak.DAYS = 16


class TheSoak(soak.Soak):
    pass


class TheCleanSoak(soak.Soak):
    """A freeing run every day and no refused delete: B1 means no tombstone is ever visible between two steps, and bytes are freed all the same."""

    def setUp(self) -> None:
        super().setUp()
        soak.CLEAN = True
        self.addCleanup(setattr, soak, "CLEAN", False)


class TheKillSoak(soak.Soak):
    """A freeing run every day, killed at a random request in three of five runs (round 26: the evidence the orphan sweep and the adoption of dead runs wait for): the
    invariants hold after every step, bytes are still freed, and six clean days leave no tombstone."""

    def setUp(self) -> None:
        soak.CLEAN, soak.KILL, soak.DAYS = True, True, 18
        self.addCleanup(lambda: (setattr(soak, "CLEAN", False), setattr(soak, "KILL", False), setattr(soak, "DAYS", 16)))
        super().setUp()


if __name__ == "__main__":
    unittest.main()
