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


def a_create_that_is_sent_again(world):
    """A fixed-name file written by ``client._upload`` (what the ticket, the fence marker and the run files are)."""
    client, rid = failure_sweep._client(world)
    return (lambda: _put(client, rid)), lambda: str(sorted(name for name in world.stub.files.get(rid, {}) if name.startswith("/fixed/")))


def _put(client, rid) -> int:
    try:
        client.upload_file(rid, "/fixed", "MARKER", b"x", replace=False)
    except Exception:
        return 1
    return 0


class TheSweep(unittest.TestCase):
    def test_a_create_whose_answer_is_lost_is_not_written_twice(self):
        """Round 11, Opus O1: the write reached the server and the answer did not; a blind resend left ``MARKER (1)``."""
        with patch.dict(failure_sweep.SCENARIOS, {"fixed": a_create_that_is_sent_again}):
            self.assertEqual(failure_sweep.sweep("fixed", modes=("late",)), [])

    def test_it_finds_a_command_that_ignores_a_failure(self):
        with patch.dict(failure_sweep.SCENARIOS, {"blind": a_command_that_ignores_a_failure}):
            found = failure_sweep.sweep("blind", modes=("lie",))
        self.assertTrue(any("SILENT" in line for line in found), found)

    def test_a_new_branch_survives_every_request_that_does_nothing(self):
        self.assertEqual(failure_sweep.sweep("new_branch", modes=("lie",)), [])

    def test_a_file_store_delete_survives_every_request_that_does_nothing(self):
        self.assertEqual(failure_sweep.sweep("sfblob_delete", modes=("lie",)), [])


if __name__ == "__main__":
    unittest.main()
