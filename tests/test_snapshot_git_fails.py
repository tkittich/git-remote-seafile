"""A snapshot or a restore whose git fails: every git command of it in turn answers with an error, and the run may not end as if nothing had happened (W568).

Three commands of a restore were read as "nothing to report" when they failed: the list of names, the list of branches, and what an unfinished restore had written down as left out.
Run with ``unittest``, not pytest."""

from __future__ import annotations

import pathlib
import subprocess
import sys
import unittest
from unittest.mock import patch

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "tools"))
sys.path.insert(0, str(_ROOT / "tests"))

import seafile_snapshot as snap  # noqa: E402
from test_snapshot_payload import _git  # noqa: E402
from test_snapshot_restore_only import _OnlyFixture  # noqa: E402

gitrun = snap.gitrun
marks = snap.payload_restore

#: a command whose failure needs no word, and why
QUIET = {
    "config seafilesnapshot.restored true": "it only chooses the words of a later refusal; the tool's own folder in the commit gives the same answer",
    "rev-parse --verify --quiet refs/heads/snapshot": "a no is the ordinary answer: the branch is made then",
    "config --null --list": "each setting is then asked for by itself",
    "update-index -q --refresh": "exit 1 says that a file changed, which the next step finds by itself",
    "--git-dir config --local --get snapshot.secretsseen": "the files that look like secrets are named once more",
    "--git-dir config --local --get snapshot.payloadgcreport": "a line of the summary",
    "config --type=bool --get maintenance.auto": "git then decides by itself whether to tidy",
    "maintenance run --auto --quiet": "tidying: the next run does it",
    "config --unset seafilesnapshot.restoreleftout": "absent unless something was left out",
    "config --unset seafilesnapshot.restorenotondisk": "the same",
    "config --unset seafilesnapshot.restoreastext": "the same",
}


class EveryGitCommandFailingInTurn(_OnlyFixture):
    def fail_the(self, n: int, *argv: object) -> "tuple[str | None, int, str]":
        """Run the tool with its git command number *n* failing: the command (``None``: there are not so many), the exit code, what was said."""
        real, seen = gitrun._run, []

        def run(cmd, **k):
            seen.append(cmd)
            if len(seen) - 1 != n:
                return real(cmd, **k)
            text = bool(k.get("text"))
            return subprocess.CompletedProcess(cmd, 128, "" if text else b"", "fatal: injected" if text else b"fatal: injected")

        with patch.object(gitrun, "_run", run):
            rc, out, err = self.run_tool(*argv)
        if len(seen) <= n:
            return None, rc, out + err
        words = [str(x) for x in seen[n][1:]]
        return " ".join(x for x in words if x != "-C" and self.case.name not in x), rc, out + err

    def judge(self, command: str, rc: int, said: str) -> None:
        if rc == 0 and command not in QUIET:
            self.assertIn("Warning: ", said, "it failed, and the run ended as if it had not")

    def sweep(self, shape: str, *extra: str) -> int:
        n = 0
        while True:
            into = self.case / f"{shape}{n}"
            command, rc, said = self.fail_the(n, "restore", "--remote", self.remote, "--into", into, *extra)
            if command is None:
                self.assertEqual(rc, 0, said)
                return n
            with self.subTest(shape, n=n, command=command):
                self.judge(command, rc, said)
            n += 1

    def test_of_a_snapshot(self):
        n = 0
        real = snap.payload_cli.resolve_payload_value

        def _sized(value, vault, **kw):
            return real("1000" if value is None else value, vault, **kw)

        with patch.object(snap.payload_cli, "resolve_payload_value", _sized):
            while True:
                (self.src / "small.txt").write_bytes(b"edit %d\n" % n)
                command, rc, said = self.fail_the(n, self.src, "--vault", self.vault, "--remote", self.remote)
                if command is None:
                    self.assertEqual(rc, 0, said)
                    break
                with self.subTest(n=n, command=command):
                    self.judge(command, rc, said)
                n += 1
        self.assertGreater(n, 40)

    def test_of_a_whole_restore(self):
        self.assertGreater(self.sweep("whole", "--verify"), 25)

    def test_of_a_restore_of_some_files(self):
        self.assertGreater(self.sweep("only", "--only", "small.txt", "--only", "docs"), 25)

    def test_of_a_restore_that_is_continued(self):
        """The first run had left something out: no failure may turn that into "is complete"."""
        into = self.case / "again"
        rc, out, err = self.run_tool("restore", "--remote", self.remote, "--into", into)
        self.assertEqual(rc, 0, out + err)
        sha = _git(into, "rev-parse", "HEAD").strip()
        n = unread = 0
        while True:
            for name, value in ((marks._PENDING_MARK, sha), (marks._LEFT_OUT_MARK, "1 file(s) whose names this volume cannot hold"), (marks._NOT_ON_DISK_MARK, "true")):
                _git(into, "config", name, value)
            command, rc, said = self.fail_the(n, "restore", "--remote", self.remote, "--into", into)
            with self.subTest(n=n, command=command):
                self.assertNotEqual(rc, 0, said)
                self.assertNotIn("is complete", said)
                if "what the first run recorded" in said:
                    unread += 1
                    self.assertEqual(_git(into, "config", marks._PENDING_MARK).strip(), sha, "the same command must be able to ask again")
            if command is None:
                self.assertIn("could not restore everything: 1 file(s) whose names", said)
                break
            n += 1
        self.assertGreater(n, 10)
        self.assertEqual(unread, 3, "each of the three marks that cannot be read is said")


class ARestoredFolderGitCannotReadOrWrite(unittest.TestCase):
    def setUp(self):
        import tempfile
        holder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(holder.cleanup)
        self.into = pathlib.Path(holder.name) / "into"
        self.into.mkdir()
        _git(self.into, "init", "-q")

    def test_the_record_of_what_was_left_out_goes_only_after_the_pending_mark(self):
        """Review of W568: the other way round, a run that was stopped between them made the next one say "complete"."""
        for name in (marks._PENDING_MARK, marks._LEFT_OUT_MARK, marks._NOT_ON_DISK_MARK):
            _git(self.into, "config", name, "x")
        lock = self.into / ".git" / "config.lock"
        real, first = gitrun._run, []

        def run(cmd, **k):
            first.append(cmd)
            if len(first) == 1:          # only the first write is refused
                lock.write_bytes(b"")
            done = real(cmd, **k)
            lock.unlink(missing_ok=True)
            return done

        with patch.object(gitrun, "_run", run), patch("builtins.print") as said:
            marks.clear_restore_pending(self.into)
        self.assertIn("could not clear", " ".join(str(c.args[0]) for c in said.call_args_list))
        for name in (marks._PENDING_MARK, marks._LEFT_OUT_MARK, marks._NOT_ON_DISK_MARK):
            self.assertIn(name.partition(".")[2], (self.into / ".git" / "config").read_text(encoding="utf-8"))
        with patch("builtins.print") as said:
            marks.clear_restore_pending(self.into)
            marks.clear_restore_pending(self.into)          # nothing there is nothing to say
        said.assert_not_called()
        self.assertNotIn("seafilesnapshot", (self.into / ".git" / "config").read_text(encoding="utf-8"))

    def test_a_pending_mark_that_cannot_be_read_is_not_no_mark(self):
        (self.into / ".git" / "config").write_text("[broken\n", encoding="utf-8")
        with self.assertRaisesRegex(snap.common.SnapshotError, "could not be read"):
            marks.pending_restore(self.into)

    def test_nobody_is_told_to_delete_a_restore_that_may_be_continued(self):
        new = self.into.parent / "new"

        def restore(*args, **_k):
            _git(self.into.parent, "init", "-q", str(new))
            (new / "file").write_bytes(b"x")
            (new / ".git" / "config").write_text(f"[broken\n{args[-1].mark}\n", encoding="utf-8")          # its own clone made it
            raise snap.common.SnapshotError("the first cause")

        with patch.object(snap.restore_run, "_restore", restore), self.assertRaises(snap.common.SnapshotError) as said:
            snap.restore_run.restore("seafile://a/b", new, "snapshot", None)
        self.assertRegex(str(said.exception), "(?s)^the first cause.*Whether it can be continued is not known.*run the same command again")
        self.assertTrue((new / "file").exists())

    def test_a_setting_of_the_vault_that_cannot_be_read_is_not_unset(self):
        self.assertEqual(snap.vault_store._config(self.into, "snapshot.payload"), "")
        self.assertEqual(snap.vault_store._config(self.into.parent / "absent", "snapshot.payload"), "")
        (self.into / ".git" / "config").write_text("[broken\n", encoding="utf-8")
        gitrun._CONFIG_READS.clear()
        with self.assertRaisesRegex(snap.common.SnapshotError, "snapshot.payload"):
            snap.vault_store._config(self.into, "snapshot.payload")

    def test_a_folder_that_cannot_be_listed_is_said(self):
        with patch.object(snap.restore_names, "names_on_disk", return_value=None), patch("builtins.print") as said:
            self.assertEqual(snap.restore_names.report_names_not_restored_as_named(self.into, "HEAD", set(), ["a"]), ["a"])
        self.assertIn("could not be listed", said.call_args.args[0])

    def test_a_comparison_that_fails_gives_the_cause_and_a_way_out(self):
        _git(self.into, "config", marks._PENDING_MARK, "a" * 40)
        with patch("builtins.print") as said:
            self.assertTrue(marks._end_continued_restore(self.into, "a" * 40, 0, lambda *_asked: []))
        text = " ".join(str(c.args[0]) for c in said.call_args_list)
        self.assertRegex(text, "(?s)git diff failed: .+restore into an empty folder.*is not complete")


class TheMarksOfTheFirstRun(unittest.TestCase):
    def test_a_restore_is_not_resumable_without_the_record_of_what_it_left_out(self):
        import tempfile
        for refused in (marks._LEFT_OUT_MARK, marks._AS_TEXT_MARK, marks._NOT_ON_DISK_MARK, marks._PENDING_MARK, None):
            with self.subTest(refused=refused), tempfile.TemporaryDirectory() as td:
                into = pathlib.Path(td)
                (into / marks.payload_upload.PAYLOAD_MANIFEST).parent.mkdir(parents=True)
                (into / marks.payload_upload.PAYLOAD_MANIFEST).write_bytes(b"{}")
                kept: "dict[str, str]" = {}

                def git(_into, *args, refused=refused, kept=kept):
                    if args[0] == "rev-parse":
                        return "a" * 40
                    if args[1] == refused:
                        return None
                    kept[args[1]] = args[2]
                    return ""

                with patch.object(marks, "in_restored", git), patch("builtins.print") as said:
                    marks.mark_restore_pending(into, "HEAD", 1, 2, True)
                text = " ".join(str(c.args[0]) for c in said.call_args_list)
                self.assertEqual(marks._PENDING_MARK in kept, refused is None)
                self.assertEqual("could not mark this restore as resumable" in text, refused is not None)


if __name__ == "__main__":
    unittest.main()
