"""An unanswerable prune guard and a broken times record are not success (ported with 0.10.24)."""

from __future__ import annotations

import contextlib
import io
import pathlib
import tempfile
import unittest
from unittest.mock import patch

from git_remote_seafile import git_util  # noqa: E402
from git_remote_seafile import snapshot as snap  # noqa: E402


class APruneGuardThatCannotAnswerDoesNotAnswerNo(unittest.TestCase):
    def test_git_that_cannot_list_tracking_branches_raises(self):
        with patch.object(git_util, "_repo_git", side_effect=lambda *args: (b"", b"", 0) if args[0] == "rev-parse" else (b"", b"fatal: broken", 128)), patch.object(git_util, "_fetch_destinations", return_value=["refs/remotes/o/"]):
            with self.assertRaisesRegex(git_util.GitError, "could not list this clone's tracking branches"):
                git_util.remote_tracking_refs("o")

    def test_a_record_that_cannot_be_read_raises_and_one_that_is_not_there_does_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            record = pathlib.Path(tmp) / "o"
            with patch.object(git_util, "advertised_record_path", return_value=record):
                self.assertEqual(git_util.read_advertised_refs("o", "seafile://x"), [])
                record.write_bytes(b"\xff\xfe not text")
                with self.assertRaisesRegex(git_util.GitError, "cannot be read"):
                    git_util.read_advertised_refs("o", "seafile://x")

    def test_a_record_that_cannot_be_written_is_said(self):
        with tempfile.TemporaryDirectory() as tmp:
            blocker = pathlib.Path(tmp) / "file"
            blocker.write_bytes(b"")
            err = io.StringIO()
            with patch.object(git_util, "advertised_record_path", return_value=blocker / "o"), contextlib.redirect_stderr(err):
                git_util.write_advertised_refs("o", "seafile://x", ["refs/heads/main"])
            self.assertIn("could not be recorded", err.getvalue())


class ABrokenRecordOfFileTimesIsSaid(unittest.TestCase):
    def test_it_warns_and_a_missing_one_does_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            into = pathlib.Path(tmp)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(snap.mtimes.apply_recorded_mtimes(into), (0, 0))
            self.assertEqual(err.getvalue(), "")
            (into / ".seafile-payload").mkdir()
            (into / ".seafile-payload" / "mtimes.json").write_text("not json", encoding="utf-8")
            with contextlib.redirect_stderr(err):
                snap.mtimes.apply_recorded_mtimes(into)
            self.assertIn("the record of file times cannot be read", err.getvalue())


if __name__ == "__main__":
    unittest.main()
