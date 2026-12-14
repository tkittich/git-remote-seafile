"""A small part of the failure sweep (``tests/failure_sweep.py``, which runs every command and every way of failing in full).

Here: the sweep does find a command that ignores a failure, and a push of a new branch holds up when each of its requests in turn says "yes"
and does nothing -- the form that found a silent loss in 0.10.23.
"""

from __future__ import annotations

import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import failure_sweep  # noqa: E402


def a_command_that_ignores_a_failure(world):
    client, rid = failure_sweep._client(world)

    def act() -> int:
        try:
            client.upload_file(rid, "/blind", "f", b"x", replace=False)          # a create is not sent again
        except Exception:
            pass
        return 0

    return act, lambda: str(sorted(name for name in world.stub.files.get(rid, {}) if name.startswith("/blind/")))


class TheSweep(unittest.TestCase):
    def test_it_finds_a_command_that_ignores_a_failure(self):
        with patch.dict(failure_sweep.SCENARIOS, {"blind": a_command_that_ignores_a_failure}):
            found = failure_sweep.sweep("blind", modes=("lie",))
        self.assertTrue(any("SILENT" in line for line in found), found)

    def test_a_new_branch_survives_every_request_that_does_nothing(self):
        self.assertEqual(failure_sweep.sweep("new_branch", modes=("lie",)), [])


if __name__ == "__main__":
    unittest.main()
