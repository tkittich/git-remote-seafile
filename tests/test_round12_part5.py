"""The mutations part 5 of the round 12 review found alive (P5-14): a test for each, so the fix is held by something."""

from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from git_remote_seafile import repolog  # noqa: E402
from git_remote_seafile.client import SeafileAPIError  # noqa: E402
from git_remote_seafile.snapshot import common  # noqa: E402
from git_remote_seafile.snapshot.lock import VaultLock  # noqa: E402


def _client(root: "list[str]", **folders: "list[str]") -> MagicMock:
    fake = MagicMock()          # named so: ``test_ratchets`` counts the hand-made clients of tests

    def listing(_repo, path, fresh=False):
        if path in ("/", "/r"):
            return [{"name": n, "type": "dir"} for n in root]
        for folder, names in folders.items():
            if path.endswith("/" + folder.replace("__", "/")):
                return [{"name": n, "type": "file"} for n in names]
        return []

    fake.list_dir_checked.side_effect = listing
    return fake


class TheSignsOfALog(unittest.TestCase):
    """``repolog.signs_of_a_log``: only what a first push that stopped cannot leave proves a log (round 12, P1-3, P5-1)."""

    def test_a_list_file_with_a_start_above_nothing_is_a_sign_and_a_start_of_nothing_is_not(self):
        two = _client(["lists2"], lists2=["retired-1-deadbeef"])
        self.assertIsNotNone(repolog.signs_of_a_log(two, "r", "/r")[0], "start 1: entry 0 existed when it was uploaded")
        zero = _client(["lists2"], lists2=["retired-0-deadbeef"])
        self.assertIsNone(repolog.signs_of_a_log(zero, "r", "/r")[0], "start 0: a first push leaves it before entry 0")

    def test_a_pack_with_a_start_above_nothing_is_a_sign(self):
        pack = "pack-" + "ab" * 20 + "-2-deadbeef.pack"
        client = _client(["objects"], objects__pack2=[pack])
        self.assertIn("packfiles", repolog.signs_of_a_log(client, "r", "/r")[0] or "")

    def test_a_folder_an_upgrade_set_aside_is_the_other_sign(self):
        self.assertEqual(repolog.signs_of_a_log(_client(["refs.pre2-aaaaaaaa"]), "r", "/r"), (None, True))
        self.assertEqual(repolog.signs_of_a_log(_client([]), "r", "/r"), (None, False))


class AnUnparseableLockThatIsYoungWhenItIsMovedAside(unittest.TestCase):
    """Round 12, P3-9 (G1 survived): the age is judged again on the file moved aside, so a run that just wrote its lock is not removed."""

    def test_it_is_linked_back_and_not_reclaimed(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = VaultLock(pathlib.Path(tmp))
            lock.path.write_text("", encoding="utf-8")          # unparseable, and as young as a lock that was just made
            self.assertFalse(lock._remove_if_still(None), "the file is not old enough: it is a live run's")
            self.assertTrue(lock.path.exists(), "linked back")
            old = time.time() - common._UNPARSEABLE_LOCK_GRACE_SECONDS - 5
            os.utime(lock.path, (old, old))
            self.assertTrue(lock._remove_if_still(None))
            self.assertFalse(lock.path.exists())


class AThrottledLogEntryIsNotARefusal(unittest.TestCase):
    """Round 12, P1-5 (C4 survived): only a 4xx other than 429 with nothing stored says "refused"; the wording of a refusal must not be given to a throttle."""

    def test_a_429_is_an_unknown_outcome_and_a_403_a_refusal(self):
        for status, expect in ((429, repolog.OutcomeUnknown), (403, SeafileAPIError)):
            with self.subTest(status=status):
                fake = MagicMock()
                error = SeafileAPIError(f"HTTP {status}")
                error.http_status = status
                fake.upload_file.side_effect = error
                fake.get_file_bytes.return_value = None
                fake.list_dir_checked.return_value = []
                fake.list_dir.return_value = []
                head = None
                with patch.object(repolog, "_refuse_a_folder_at", lambda *a, **k: None):
                    try:
                        repolog.append(fake, "r", "/r", head, repolog.State() if hasattr(repolog, "State") else None)
                    except Exception as exc:          # noqa: BLE001 - the class is what is asserted
                        self.assertIsInstance(exc, expect, repr(exc))
                        self.assertEqual("nothing was written" in str(exc), status == 403, str(exc))
                    else:
                        self.fail("append went through a failing upload")


class AFolderThisAccountMayNotEnter(unittest.TestCase):
    """Found by the Linux gates: the advice after a run asked ``.git`` of a ``chmod 0`` folder and died on ``PermissionError``, after the run had been told to leave that folder out."""

    def test_the_search_for_embedded_repositories_goes_past_it(self):
        from git_remote_seafile.snapshot import embedded, gitrun, payload_restore

        class Locked:
            def exists(self) -> bool:
                raise PermissionError(13, "Permission denied")

        with patch.object(gitrun, "ask_repository", return_value="locked/\0"), patch.object(payload_restore, "extended_path", return_value=Locked()):
            self.assertEqual(embedded.embedded_tracked_paths(pathlib.Path("/nowhere")), [])


if __name__ == "__main__":
    unittest.main()
