"""What a refusal says about lifting the lock-out depends on how far the run got (review of rc11, F1 and F2)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_upgrade2  # noqa: E402
from git_remote_seafile import backup, fence2, upgrade2  # noqa: E402
from git_remote_seafile.client import SeafileAPIError  # noqa: E402

TICKET = f"{fence2.TICKET_FOLDER}/{fence2.TICKET_NONCE}.json"


class TheNoteFollowsTheRun(test_upgrade2.UpgradeCase):
    def run_upgrade(self):
        return upgrade2.upgrade(self.client, self.rid, test_upgrade2.REPO, say=lambda t: None, sleep=lambda s: None, confirm=lambda q: True)

    def test_another_machines_ticket_is_not_ours_to_lift(self):
        real_wait = upgrade2._wait_for_old_clients

        def wait(client, rid, base, say, sleep):
            real_wait(client, rid, base, say, sleep)
            self.files[f"{base}/refs.pre2-other/heads/x"] = b"0" * 40 + b"\n"          # the other machine renamed refs/ meanwhile
        with patch.object(upgrade2, "_wait_for_old_clients", wait), self.assertRaises(upgrade2.UpgradeError) as seen:
            self.run_upgrade()
        text = str(seen.exception)
        self.assertIn("another machine is upgrading this repository now", text)
        self.assertNotIn(TICKET, text)
        self.assertNotIn("delete", text)

    def test_a_copy_that_failed_before_anything_moved_has_no_branches_to_restore(self):
        with patch.object(backup, "copy", side_effect=SeafileAPIError("HTTP 500 boom")), self.assertRaises(upgrade2.UpgradeError) as seen:
            self.run_upgrade()
        text = str(seen.exception)
        self.assertIn("nothing of the repository was changed", text)
        self.assertIn(TICKET, text)
        self.assertNotIn("restore the branches", text)
        self.assertNotIn("An earlier upgrade", text)

    def test_a_ticket_nobody_here_put_is_lifted_only_if_no_other_machine_is_upgrading(self):
        self.files[f"{test_upgrade2.REPO}/{TICKET}"] = b"{}"
        self.files[f"{test_upgrade2.REPO}/HEAD"] = b"ref: refs/heads/main\n"
        text = upgrade2._lockout_note(self.client, self.rid, test_upgrade2.REPO, stage=0)
        self.assertIn("no other machine is upgrading", text)
        self.assertIn("leave the file", text)

    def test_the_refusal_and_the_note_are_two_sentences(self):
        with patch.object(backup, "copy", side_effect=SeafileAPIError("HTTP 500 boom")), self.assertRaises(upgrade2.UpgradeError) as seen:
            self.run_upgrade()
        self.assertRegex(str(seen.exception), r"[a-z)]\. Older versions stay locked out")

    def test_after_the_rename_the_note_says_to_restore_the_branches(self):
        with patch.object(upgrade2.repolog, "commit", side_effect=upgrade2.repolog.LogError("a newer writer")), self.assertRaises(upgrade2.UpgradeError) as seen:
            self.run_upgrade()
        text = str(seen.exception)
        self.assertIn("restore the branches", text)
        self.assertIn(TICKET, text)


if __name__ == "__main__":
    unittest.main()
