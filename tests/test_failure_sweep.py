"""A small part of the failure sweep (``tests/failure_sweep.py``, which runs every command and every way of failing in full).

Here: the sweep does find a command that ignores a failure, and a push of a new branch holds up when each of its requests in turn says "yes"
and does nothing -- the form that found a silent loss in 0.10.23.
"""

from __future__ import annotations

import pathlib
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import failure_sweep  # noqa: E402
from git_remote_seafile import lists2  # noqa: E402


def a_command_that_ignores_a_failure(world):
    client, rid = failure_sweep._client(world)

    def act() -> int:
        try:
            client.upload_file(rid, "/blind", "f", b"x", replace=False)          # a create is not sent again
        except Exception:
            pass
        return 0

    return act, lambda: str(sorted(name for name in world.stub.files.get(rid, {}) if name.startswith("/blind/")))


def a_command_that_ignores_a_failed_git(world):
    """Two git commands; the second one's answer is written down whatever it was."""
    code = ("import pathlib, subprocess; from git_remote_seafile import children; run = lambda *a: children.run(['git', *a], stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout; "
            "run('version'); pathlib.Path('answer').write_bytes(run('hash-object', '--stdin'))")
    answer = world.work / "answer"

    def act() -> int:
        return world.ran(subprocess.run([sys.executable, "-c", code], cwd=world.work, env=world.env, stdin=subprocess.DEVNULL, capture_output=True))

    return act, lambda: answer.read_text(encoding="ascii") if answer.exists() else "nothing"


def a_script(world, code: str):
    """A Python program of the person's that changes files in ``work``; the result is every file there."""
    folder = world.work / "f"
    folder.mkdir()
    (folder / "old").write_text("old", encoding="ascii")

    def act() -> int:
        return world.ran(subprocess.run([sys.executable, "-c", code], cwd=folder, env=world.env, stdin=subprocess.DEVNULL, capture_output=True))

    return act, lambda: str(sorted((path.name, path.read_text(encoding="ascii")) for path in folder.iterdir()))


def a_write_that_ignores_a_failure(world):
    return a_script(world, "import contextlib\nwith contextlib.suppress(OSError):\n    open('new', 'w').write('x' * 9)")


def a_replace_that_is_tried_again(world):
    """The file is written beside the old one and takes its place; a failure is told in words and leaves the old one."""
    return a_script(world, """import os, sys
try:
    with open('new', 'w') as file:
        file.write('x' * 9)
    for left in (2, 1, 0):
        try:
            os.replace('new', 'old')
            break
        except PermissionError:
            if not left:
                raise
except OSError as exc:
    if os.path.exists('new'):
        os.unlink('new')
    sys.exit(f'Error: {exc}')
""")


def a_change_in_place(world):
    return a_script(world, "import os\nos.rename('old', 'moved')\nopen('old', 'w').write('x' * 9)\nos.remove('moved')")


def a_create_that_is_sent_again(world):
    """A fixed-name file written by ``client._upload`` (what the ticket, the fence marker and the run files are)."""
    _client, rid = failure_sweep._client(world)          # a new client for each run: one that remembers its answers asks less, and the planned failure never comes
    return (lambda: _put(*failure_sweep._client(world))), lambda: str(sorted(name for name in world.stub.files.get(rid, {}) if name.startswith("/fixed/")))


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


#: verb -> the scenario that fails each of its requests, or why it has none.  A new verb is in neither, and the test below says so.
COVERED: "dict[str, str]" = {"gc": "gc", "repair": "repair", "upgrade": "upgrade", "set-head": "set_head", "snapshot": "snapshot",
                            "sfblob init": "sfblob_init", "sfblob put": "sfblob_put", "sfblob get": "sfblob_get", "sfblob delete": "sfblob_delete",
                            "sfblob undo": "sfblob_undo", "sfblob config": "sfblob_config", "sfblob free": "sfblob_free",
                            "snapshot restore": "restore", "snapshot payload gc": "payload_gc",
                            "snapshot drill": "drill", "snapshot maintain": "maintain", "login": "login", "lfs-setup": "lfs_setup", "lfs-transfer": "lfs_download", "sfblob root": "sfblob_root"}
EXEMPT = {
    "doctor": "reads only; the sweep runs it over the results of other scenarios",
    "desktop-url": "reads the desktop client's settings on this machine",
    "version": "prints a number",
    "sfblob upgrade": "needs a store made by 0.11: test_overlay_migrate interrupts it",
    "sfblob cat": "the same code as get",
    "sfblob ls": "reads only",
    "sfblob status": "reads only unless --repair, which test_overlay_recover covers",
    "snapshot status": "reads only",
    "snapshot payload verify": "reads only",
}


class EveryCommandIsSwept(unittest.TestCase):
    def test_each_verb_has_a_scenario_or_a_reason(self):
        from git_remote_seafile import cli
        from git_remote_seafile.blob import overlay_cli
        from git_remote_seafile.snapshot import subcommands

        verbs = set(cli._HANDLERS) | {f"sfblob {verb}" for verb in overlay_cli.VERBS}
        verbs |= {"snapshot " + " ".join(command.words) for command in subcommands.COMMANDS if command.words != ("snapshot",)}
        self.assertEqual(sorted(verbs - set(COVERED) - set(EXEMPT)), [], "add a scenario to failure_sweep.py, or say here why it needs none")
        self.assertEqual(sorted((set(COVERED) | set(EXEMPT)) - verbs), [], "a verb that no longer exists")
        self.assertEqual(sorted(set(COVERED.values()) - set(failure_sweep.SCENARIOS)), [])


class TheSweep(unittest.TestCase):
    def test_it_finds_advice_to_undo_what_was_committed(self):
        """Upgrade review 2026-12-25, 1: every state the sweep looked at was right, and the words told the person to break it."""
        with patch.dict(failure_sweep.SCENARIOS, {"undo": an_undo_told_after_the_commit}):
            found = failure_sweep.sweep("undo", modes=("stuck",))
        self.assertTrue(any("MISLEADING" in line and "restore the branches" in line for line in found), found)

    def test_the_shares_of_several_runners_are_every_job_once(self):
        jobs = list(range(481))
        got = [job for n in range(1, 13) for job in jobs[slice(failure_sweep.share(f"{n}/12")[0], None, failure_sweep.share(f"{n}/12")[1])]]
        self.assertEqual(sorted(got), jobs)

    def test_what_counts_as_such_advice(self):
        for said, wanted in (("Error: x. To undo, delete /a/b", "delete /a/b"), ("Error: x: do not restore, move or delete anything, and run doctor", ""),
                             ("Error: the server did not move refs/ aside as asked (the server refused to rename the folder /a); run the upgrade again", ""),
                             ("Delete the copy when you are satisfied\nError: HTTP 503", ""), ("Error: x. Do not delete the ticket; restore the refs", "restore the refs"),
                             (f"Error: a pack could not be downloaded whole; run repair again. {lists2.EVERY_TIME}", ""),
                             ("Error: big.bin: object not found. If they are not found again, a cleanup took them: restore into a new folder to get the snapshot the library has now.", ""),
                             ("Error: x. Restore the library to an earlier state, then restore into a new folder", "Restore the library to an earlier state, then "),
                             ("Error: x\nThe partial restore was left in C:\\a for inspection; delete it before running the restore again.", ""),
                             ("Error: x. Move that file to another folder", "Move that file to another folder")):
            with self.subTest(said=said):
                self.assertEqual(failure_sweep.undo_advice(said), wanted)

    def test_an_upgrade_whose_last_requests_fail_undoes_nothing(self):
        self.assertEqual(failure_sweep.sweep("upgrade", modes=("stuck",), last=12, every=3), [])


    def test_a_create_whose_answer_is_lost_is_not_written_twice(self):
        """Round 11, Opus O1: the write reached the server and the answer did not; a blind resend left ``MARKER (1)``."""
        with patch.dict(failure_sweep.SCENARIOS, {"fixed": a_create_that_is_sent_again}):
            self.assertEqual(failure_sweep.sweep("fixed", modes=("late",)), [])

    def test_it_finds_a_command_that_ignores_a_failed_git(self):
        with patch.dict(failure_sweep.SCENARIOS, {"deaf": a_command_that_ignores_a_failed_git}):
            [found] = failure_sweep.sweep("deaf", modes=("git",))
        self.assertIn("deaf [git #2 'hash-object --stdin']: SILENT", found)

    def disk(self, scenario, *modes):
        with patch.dict(failure_sweep.SCENARIOS, {"files": scenario}):
            return failure_sweep.sweep("files", modes=modes)

    def test_it_finds_a_program_that_ignores_a_failure_of_the_local_disk(self):
        [found] = self.disk(a_write_that_ignores_a_failure, "held")
        self.assertIn("files [held #1 'open new']: SILENT", found)

    def test_every_change_of_the_local_disk_is_refused_in_turn_and_for_good(self):
        """Three tries do not get past a file that is held; and what is told in words and leaves the old state is no violation."""
        self.assertEqual(self.disk(a_replace_that_is_tried_again, "held"), [])
        found = "\n".join(self.disk(a_change_in_place, "held"))
        self.assertRegex(found, r"held #2 'open old'\]: BROKEN")          # the old file is gone and the new one not there
        self.assertRegex(found, r"held #3 'os.remove moved'\]: BROKEN")
        self.assertRegex(found, r"held #1 'os.rename old'\]: RAW")          # a traceback

    @unittest.skipIf(sys.platform == "win32", "the limit on what a process may write is a POSIX one")
    def test_a_disk_that_is_full_fails_the_write_and_not_the_opening(self):
        self.assertEqual(self.disk(a_replace_that_is_tried_again, "full"), [])
        [found] = self.disk(a_write_that_ignores_a_failure, "full")
        self.assertIn("files [full #1 'open new']: SILENT", found)

    def test_a_repair_whose_git_fails_does_not_call_itself_done(self):
        self.assertEqual(failure_sweep.sweep("repair", modes=("git",), every=6), [])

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
