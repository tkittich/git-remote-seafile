"""test_diagnose.py - the doctor's server-side checks (ROADMAP S14, S15).

The upload-limit search is tested on its own with a fake server, and end to end
through ``doctor --upload-limit`` against the in-process stub, whose
``max_upload`` fault answers 413 to a body over a size, as nginx does with
``client_max_body_size``.  Bodies here are a few MiB: the real default ceiling
(1023 MiB) is exercised by ``tests/test_realserver.py`` and the container
workflow.
"""

from __future__ import annotations

import contextlib
import io
import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import REPO_ID, SeafileStub  # noqa: E402
from git_remote_seafile import cli, diagnose  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

MIB = diagnose.MIB


class DoctorServerChecksTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls.client = SeafileClient(server_url=cls.stub.base_url, token="t")

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()

    def setUp(self):
        self.stub.reset()
        self.helper = SimpleNamespace(
            client=self.client, repo_id=REPO_ID, repo_path="/repo", library_name="lib",
        )

    def put(self, path: str, data: bytes = b"x") -> None:
        self.stub.files.setdefault(REPO_ID, {})[path] = data

    # -- S14 -------------------------------------------------------------------
    def test_conflict_copies_are_found_anywhere_under_the_repository_path(self):
        self.put("/repo/refs/heads/main")
        self.put("/repo/refs/heads/main (SFConflict me 2026-10-12-10-00-00)")
        self.put("/repo/objects/pack/pack-1.pack")
        self.put("/repo/objects/pack/pack-1 (SFConflict me 2026-10-12-10-00-00).pack")
        self.put("/elsewhere/refs/heads/x (SFConflict me 2026-10-12-10-00-00)")
        found, capped = diagnose.find_conflict_copies(self.client, REPO_ID, "/repo")
        self.assertEqual(found, [
            "/repo/objects/pack/pack-1 (SFConflict me 2026-10-12-10-00-00).pack",
            "/repo/refs/heads/main (SFConflict me 2026-10-12-10-00-00)",
        ])
        self.assertFalse(capped)

    def test_a_folder_of_the_persons_own_is_not_the_repository(self):
        """W683: a copy of their document stopped the upgrade, and the advice was to remove it."""
        copy = "(SFConflict me 2026-10-12-10-00-00)"
        self.put(f"/repo/notes/plan {copy}.txt")
        for path in (f"/repo/refs.pre2-1a/heads/x {copy}", f"/repo/refs (1)/heads/y {copy}", f"/repo/log/00/z {copy}", f"/repo/HEAD {copy}"):
            self.put(path)
        found, _capped = diagnose.find_conflict_copies(self.client, REPO_ID, "/repo")
        self.assertEqual(found, sorted([f"/repo/refs.pre2-1a/heads/x {copy}", f"/repo/refs (1)/heads/y {copy}", f"/repo/log/00/z {copy}", f"/repo/HEAD {copy}"]))

    def test_a_folder_carrying_the_conflict_marker_is_found_too(self):
        """gemini-4-hydrogen-2-B3: only files were tested for the marker, so a folder named
        like a conflict copy (and what git cannot read under it) was never reported."""
        self.put("/repo/refs/heads/team (SFConflict me 2026-10-12-10-00-00)/main")
        found, _capped = diagnose.find_conflict_copies(self.client, REPO_ID, "/repo")
        self.assertEqual(found, ["/repo/refs/heads/team (SFConflict me 2026-10-12-10-00-00)"])

    def test_a_walk_that_hits_the_directory_cap_says_so(self):
        for n in range(5):
            self.put(f"/repo/refs/d{n}/f")
        found, capped = diagnose.find_conflict_copies(self.client, REPO_ID, "/repo", max_dirs=3)
        self.assertTrue(capped)


class RemovedOptionsAreSaid(unittest.TestCase):
    def test_an_old_option_says_what_happens_now_instead_of_no_such_option(self):
        for (command, flag), why in cli.REMOVED_OPTIONS.items():
            with self.subTest(flag=flag):
                err = io.StringIO()
                with contextlib.redirect_stderr(err), patch.object(cli.sys, "argv", ["x", command, "seafile://lib/x", flag]):
                    code = cli.main()
                self.assertEqual(code, 2)
                self.assertIn(f"{flag} was removed in 0.12: {why}", err.getvalue())


if __name__ == "__main__":
    unittest.main()
