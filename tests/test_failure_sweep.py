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


def an_undo_told_after_the_commit(world):
    """A command that fails on its last look and tells the person to take the finished change apart."""
    client, rid = failure_sweep._client(world)

    def act() -> int:
        try:
            client.upload_file(rid, "/sweep/log/0", "0000000000", b"x", replace=True)
            client.list_dir(rid, "/sweep", fresh=True)
        except Exception as exc:
            world.said = f"progress: delete nothing\nError: {exc}; restore the branches, then delete the ticket"
            return 1
        return 0

    return act, lambda: str(sorted(world.stub.files.get(rid, {})))


class TheSweep(unittest.TestCase):
    def test_it_finds_advice_to_undo_what_was_committed(self):
        """Upgrade review 2026-12-25, 1: every state the sweep looked at was right, and the words told the person to break it."""
        with patch.dict(failure_sweep.SCENARIOS, {"undo": an_undo_told_after_the_commit}):
            found = failure_sweep.sweep("undo", modes=("stuck",))
        self.assertTrue(any("MISLEADING" in line and "restore the branches" in line for line in found), found)

    def test_what_counts_as_such_advice(self):
        for said, wanted in (("Error: x. To undo, delete /a/b", "delete /a/b"), ("Error: x: do not restore, move or delete anything, and run doctor", ""),
                             ("Error: the server did not move refs/ aside as asked (the server refused to rename the folder /a); run the upgrade again", ""),
                             ("Delete the copy when you are satisfied\nError: HTTP 503", ""), ("Error: x. Do not delete the ticket; restore the refs", "restore the refs")):
            with self.subTest(said=said):
                self.assertEqual(failure_sweep.undo_advice(said), wanted)

    def test_an_upgrade_whose_last_requests_fail_undoes_nothing(self):
        self.assertEqual(failure_sweep.sweep("upgrade", modes=("stuck",), last=12, every=3), [])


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
