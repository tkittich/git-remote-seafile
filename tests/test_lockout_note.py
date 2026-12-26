"""What a refusal says about lifting the lock-out depends on how far the run got (review of rc11, F1 and F2)."""

from __future__ import annotations

import functools
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import failure_sweep  # noqa: E402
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
        self.assertEqual(text.count("locked out"), 1, "said once")

    def test_a_ticket_nobody_here_put_is_lifted_only_if_no_other_machine_is_upgrading(self):
        self.files[f"{test_upgrade2.REPO}/{TICKET}"] = b"{}"
        self.files[f"{test_upgrade2.REPO}/HEAD"] = b"ref: refs/heads/main\n"
        text = upgrade2._lockout_note(self.client, self.rid, test_upgrade2.REPO, own=False, refs_moved=False, backup=False)
        self.assertIn("no other machine is upgrading", text)
        self.assertIn("leave the file", text)

    def test_the_refusal_and_the_note_are_two_sentences(self):
        with patch.object(backup, "copy", side_effect=SeafileAPIError("HTTP 500 boom")), self.assertRaises(upgrade2.UpgradeError) as seen:
            self.run_upgrade()
        self.assertRegex(str(seen.exception), r"[a-z)]\. Older versions stay locked out")

    def test_after_the_rename_the_note_says_to_restore_the_branches(self):
        with patch.object(upgrade2, "_copy_packs", side_effect=upgrade2.UpgradeError("the server refused to copy the packs")), self.assertRaises(upgrade2.UpgradeError) as seen:
            self.run_upgrade()
        text = str(seen.exception)
        self.assertIn("restore the branches", text)
        self.assertIn(TICKET, text)

    def test_a_log_error_of_the_first_entry_says_to_look_and_never_to_unlock(self):
        """Round 10 review, F1: after the rename the repository may be in format 2 by another hand: restoring and deleting the ticket would undo it."""
        with patch.object(upgrade2.repolog, "commit", side_effect=upgrade2.repolog.NewerFormat("log entry 0 needs a newer git-remote-seafile")), \
                self.assertRaises(upgrade2.UpgradeError) as seen:
            self.run_upgrade()
        text = str(seen.exception)
        self.assertIn("doctor", text)
        self.assertNotRegex(text, r"delete |restore the branches")

    def test_a_ticket_this_run_put_is_called_its_own_even_when_the_wait_refuses(self):
        """Round 10 review, F4: the fact is kept as it happens, not returned after the step."""
        with patch.object(upgrade2, "_wait_for_old_clients", side_effect=upgrade2.UpgradeError("an older version has held the repository")), \
                self.assertRaises(upgrade2.UpgradeError) as seen:
            self.run_upgrade()
        text = str(seen.exception)
        self.assertIn("Older versions stay locked out of this repository until the upgrade is run again", text)
        self.assertNotIn("If an earlier upgrade stopped", text)

    def test_a_rerun_after_the_rename_knows_the_backup_copy_is_there(self):
        """Round 10 review, F3: a refusal before the copy step said there was no backup beside the repository when the stopped run had made one."""
        with patch.object(upgrade2, "_copy_packs", side_effect=upgrade2.UpgradeError("the server refused to copy the packs")), self.assertRaises(upgrade2.UpgradeError):
            self.run_upgrade()
        with patch.object(upgrade2, "_wait_for_old_clients", side_effect=upgrade2.UpgradeError("an older version has held the repository")), \
                self.assertRaises(upgrade2.UpgradeError) as seen:
            self.run_upgrade()
        text = str(seen.exception)
        self.assertNotIn("no complete backup copy", text)
        self.assertIn("restore the branches", text)


class EveryCombinationOfWhatIsTrue(test_upgrade2.UpgradeCase):
    """The note is said from four facts, and every combination of them is asked (round 10, R10-3: four paths of W194 were wrong because only some were)."""

    def test_the_note_is_true_for_each_combination(self):
        import itertools
        self.files[f"{test_upgrade2.REPO}/{TICKET}"] = b"{}"
        base = test_upgrade2.REPO
        branches = {n: self.files[n] for n in self.files if n.startswith(f"{base}/refs/")}
        for moved, own, held in itertools.product((False, True), repeat=3):
            for name, sha in branches.items():
                self.files.pop(name, None)
                self.files[name.replace("/refs/", "/refs.pre2-deadbeef/") if moved else name] = sha
            with self.subTest(own=own, refs_moved=moved, backup=held):
                text = upgrade2._lockout_note(self.client, self.rid, base, own=own, refs_moved=moved, backup=held)
                self.assertEqual(text.count("locked out"), 1, text)
                deletes = f"delete {base}/{TICKET}" in text and "Do not delete" not in text
                if moved and not held:
                    self.assertFalse(deletes, "the branch files are moved and nothing holds them but the folder: the ticket stays")
                    self.assertIn("Do not delete", text)
                    self.assertIn("refs.pre2-", text)
                else:
                    self.assertTrue(deletes, text)
                if moved and held:
                    self.assertLess(text.index("restore the branches"), text.index("delete"))
                if not moved:
                    self.assertNotIn("restore the branches", text)
                    self.assertNotIn("backup copy", text)
                if not own:
                    self.assertIn("no other machine is upgrading", text)
                    if not moved:
                        self.assertIn("leave the file", text)
                else:
                    self.assertNotIn("leave the file", text)

    def test_nothing_is_said_when_there_is_no_ticket(self):
        self.assertEqual(upgrade2._lockout_note(self.client, self.rid, test_upgrade2.REPO, own=True, refs_moved=True, backup=True), "")


class FollowingTheAdvice(test_upgrade2.UpgradeCase):
    """Upgrade review 2026-12-25, 4: the advice is done word for word, and then the repository is the old one again."""

    BASE = test_upgrade2.REPO

    def run_upgrade(self, said=None):
        return upgrade2.upgrade(self.client, self.rid, self.BASE, say=(said if said is not None else []).append, sleep=lambda s: None, confirm=lambda q: True)

    def stop(self) -> str:
        with patch.object(upgrade2, "_copy_packs", side_effect=SeafileAPIError("HTTP 503 busy")), self.assertRaises(upgrade2.UpgradeError) as seen:
            self.run_upgrade()
        return str(seen.exception)

    def follow(self, text: str) -> None:
        """Only what the words say, in their order."""
        steps = re.search(r"in this order: delete the folder (\S+) \(.*?\), rename (\S+) to refs, then delete (\S+) and (\S+)$", text)
        assert steps is not None, text
        gone, renamed, *locks = steps.groups()
        self.client.delete_entry(self.rid, gone)
        self.client.rename_dir(self.rid, renamed, "refs")
        for path in locks:
            self.client.delete_file_checked(self.rid, path)

    def theirs(self) -> "dict[str, bytes]":
        return {n: d for n, d in self.files.items() if n.startswith(f"{self.BASE}/") and fence2.PLACEHOLDER_STEM not in n}

    def test_the_repository_is_as_it_was(self):
        before = self.theirs()
        self.follow(self.stop())
        self.assertEqual(self.theirs(), before)
        self.assertFalse([e["name"] for e in self.client.list_dir(self.rid, self.BASE, fresh=True) if e["name"].startswith("refs.pre2-")])

    def test_the_next_upgrade_makes_a_copy_of_what_is_there_then(self):
        self.follow(self.stop())
        self.files[f"{self.BASE}/refs/heads/after"] = self.sha("side").encode() + b"\n"
        said: "list[str]" = []
        self.assertIn("Upgraded", self.run_upgrade(said))
        self.assertIn(f"{self.BASE}.pre-0.12-2/refs/heads/after", self.files)
        self.assertIn("is now also at 'old.pre-0.12-2'", " ".join(said))

    def test_an_empty_folder_left_by_hand_is_not_a_stopped_run(self):
        """The branches were moved back one by one: what is there is the repository, and its copy is made now."""
        self.stop()
        for name in [n for n in self.files if n.startswith(f"{self.BASE}/refs.pre2-")]:
            self.files[f"{self.BASE}/refs/" + name.split("/", 3)[3]] = self.files.pop(name)
            self.stub.dirs.setdefault(self.rid, set()).add(name.rsplit("/", 1)[0])
        self.files[f"{self.BASE}/refs/heads/after"] = self.sha("side").encode() + b"\n"
        said: "list[str]" = []
        self.assertIn("Upgraded", self.run_upgrade(said))
        self.assertIn(f"{self.BASE}.pre-0.12-2/refs/heads/after", self.files)
        self.assertEqual(fence2.strays(self.client, self.rid, self.BASE, self.head().state.taken_in), [])

    def test_a_copy_that_lacks_what_is_here_now_is_not_offered_as_the_way_back(self):
        self.stop()
        pre2 = next(n for n in self.files if "/refs.pre2-" in n).split("/heads/")[0]
        self.files[f"{pre2}/heads/after"] = self.sha("side").encode() + b"\n"
        said: "list[str]" = []
        with patch.object(upgrade2, "_copy_packs", side_effect=SeafileAPIError("HTTP 503 busy")), self.assertRaises(upgrade2.UpgradeError) as seen:
            self.run_upgrade(said)
        self.assertIn("does not hold what is here now (a branch or packfile differs)", " ".join(said))
        self.assertNotIn("To go back", " ".join(said))
        self.assertIn("no complete backup copy of the repository as it is now is beside it", str(seen.exception))
        self.assertEqual(failure_sweep.undo_advice(f"Error: {seen.exception}"), "")

    def test_branches_in_two_places_are_not_put_back_by_hand(self):
        self.stop()
        self.files[f"{self.BASE}/refs/heads/late"] = self.sha("side").encode() + b"\n"
        text = upgrade2._lockout_note(self.client, self.rid, self.BASE, own=True, refs_moved=True, backup=True)
        self.assertIn("they cannot be put back by one rename", text)
        self.assertIn("Do not delete", text)


class TheRealPaths(test_upgrade2.UpgradeCase):
    def run_upgrade(self, **kwargs):
        return upgrade2.upgrade(self.client, self.rid, test_upgrade2.REPO, say=lambda t: None, sleep=lambda s: None, confirm=lambda q: True, **kwargs)

    def stopped_after_the_rename(self) -> None:
        ticket = f"{test_upgrade2.REPO}/{TICKET}"
        self.files[ticket] = fence2.ticket_body()
        for name in [n for n in self.files if n.startswith(f"{test_upgrade2.REPO}/refs/")]:
            self.files[name.replace(f"{test_upgrade2.REPO}/refs/", f"{test_upgrade2.REPO}/refs.pre2-deadbeef/")] = self.files.pop(name)

    def test_a_rerun_of_a_stopped_upgrade_never_says_to_delete_the_ticket_alone(self):
        self.stopped_after_the_rename()
        with patch.object(upgrade2, "_wait_for_old_clients", side_effect=upgrade2.UpgradeError("old client held lock")), self.assertRaises(upgrade2.UpgradeError) as seen:
            self.run_upgrade()
        self.assertIn("Do not delete", str(seen.exception))
        self.assertNotRegex(str(seen.exception), r"(?<!not )delete ")

    def test_a_machine_that_finds_the_ticket_there_tells_its_person_to_leave_it_while_another_upgrades(self):
        self.files[f"{test_upgrade2.REPO}/{TICKET}"] = fence2.ticket_body()
        with patch.object(backup, "copy", side_effect=SeafileAPIError("HTTP 503 busy")), self.assertRaises(upgrade2.UpgradeError) as seen:
            self.run_upgrade()
        text = str(seen.exception)
        self.assertIn("leave the file", text)
        self.assertEqual(text.count("locked out"), 1, text)

    def test_an_entry_that_may_have_been_written_is_never_followed_by_advice_to_unlock(self):
        with patch.object(upgrade2.repolog, "commit", side_effect=upgrade2.repolog.OutcomeUnknown("entry 0 was sent and could not be read back")), \
                self.assertRaises(upgrade2.UpgradeError) as seen:
            self.run_upgrade(no_backup=True)
        text = str(seen.exception)
        self.assertNotRegex(text, r"delete ")
        self.assertNotIn("backup copy beside", text)
        self.assertIn("doctor", text)

    def undoes_nothing(self, text: str) -> None:
        self.assertIn("doctor", text)
        self.assertEqual(failure_sweep.undo_advice("Error: " + text), "", text)

    def test_after_the_commit_the_upgrade_asks_the_server_nothing(self):
        """Upgrade review 2026-12-25, 1: a listing that failed after entry 0 was written was told as a stopped upgrade, with advice that split the history.  No request, no such failure."""
        for what in ("the upgrade", "the take-in"):
            with self.subTest(what=what):
                def commit(*args, asked, real, **kwargs):
                    won = real(*args, **kwargs)
                    asked.append(self.stub.requests)
                    return won
                asked: "list[int]" = []
                with patch.object(upgrade2.repolog, "commit", functools.partial(commit, asked=asked, real=upgrade2.repolog.commit)):
                    self.run_upgrade()
                self.assertEqual(asked, [self.stub.requests], "a request after the commit point")
                self.files[f"{test_upgrade2.REPO}/refs/heads/late"] = self.sha("side").encode() + b"\n"

    def test_a_failure_in_a_repository_another_machine_has_finished_undoes_nothing(self):
        def finished_elsewhere(client, rid, base, packs, idx, folder="objects/pack"):
            upgrade2.repolog.commit(client, rid, base, lambda state: upgrade2.repolog.State(refs={}), started_from=None)
            raise SeafileAPIError("HTTP 503 busy")
        with patch.object(upgrade2, "_copy_packs", finished_elsewhere), self.assertRaises(upgrade2.UpgradeError) as seen:
            self.run_upgrade()
        self.undoes_nothing(str(seen.exception))

    def test_a_lost_race_whose_second_look_fails_undoes_nothing(self):
        """The commit itself: another machine took entry 0, and the read that would have said so failed."""
        real = upgrade2.repolog.append

        def lost(client, rid, base, parent, state):
            real(client, rid, base, parent, upgrade2.repolog.State(refs={}))
            patcher.start()
            return None
        patcher = patch.object(upgrade2.repolog, "read_head", side_effect=SeafileAPIError("HTTP 503 busy"))
        self.addCleanup(patcher.stop)
        with patch.object(upgrade2.repolog, "append", lost), self.assertRaises(upgrade2.UpgradeError) as seen:
            self.run_upgrade()
        self.undoes_nothing(str(seen.exception))

    def test_a_log_that_cannot_be_looked_at_undoes_nothing(self):
        with patch.object(upgrade2, "_copy_packs", side_effect=SeafileAPIError("HTTP 503 busy")), \
                patch.object(upgrade2.repolog, "has_entries", side_effect=SeafileAPIError("HTTP 503 busy")), self.assertRaises(upgrade2.UpgradeError) as seen:
            self.run_upgrade()
        self.undoes_nothing(str(seen.exception))

    def test_a_take_in_into_a_repository_in_format_2_never_says_to_restore_or_delete(self):
        self.upgrade()
        self.files[f"{test_upgrade2.REPO}/refs/heads/late"] = self.sha("side").encode() + b"\n"
        with patch.object(upgrade2.repolog, "commit", side_effect=upgrade2.repolog.FloorPassed("the floor rose")), self.assertRaises(upgrade2.UpgradeError) as seen:
            self.run_upgrade()
        text = str(seen.exception)
        self.assertNotRegex(text, r"delete ")
        self.assertNotIn("restore", text)


if __name__ == "__main__":
    unittest.main()
