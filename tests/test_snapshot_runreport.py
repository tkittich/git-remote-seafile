"""Scripting the snapshot tool: exit-code classes, ``--json``, resumed runs, progress, the drill.

These drive the real tool (``snap.main``) against the in-process Seafile stub,
with the fixture the payload tests use.  The drill and the resume tests exist
because the answers they give -- "would a restore work today", "does an
interrupted run lose its hashing" -- were guesses until something ran them.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
import unittest.mock

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "tools"))
sys.path.insert(0, str(_ROOT / "tests"))

import seafile_snapshot as snap  # noqa: E402
from git_remote_seafile.report import CommandReport  # noqa: E402
from e2e_harness import REPO_ID  # noqa: E402
from test_snapshot_payload import OLD_NS, _PayloadFixture  # noqa: E402


class _ReportFixture(_PayloadFixture):
    """A tree whose snapshot prints one ``Warning:`` (a credentials-looking file)."""

    def with_secret(self) -> None:
        (self.src / ".env").write_bytes(b"TOKEN=abc\n")

    def old_payload_files(self) -> None:
        for path in (self.src / "big1.bin", self.src / "sub" / "big2.bin"):
            os.utime(path, ns=(OLD_NS, OLD_NS))


class _NullSink:
    def write(self, s):
        return len(s)

    def flush(self):
        pass


class ExitCodeTests(_ReportFixture):
    def test_a_warning_still_exits_zero_by_default(self):
        self.with_secret()
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("look like credentials", out)

    def test_exit_warnings_turns_a_completed_run_with_a_warning_into_three(self):
        self.with_secret()
        rc, out, err = self.snapshot("--exit-warnings")
        self.assertEqual(rc, snap.EXIT_WARNINGS, out + err)
        self.assertIn("look like credentials", out)

    def test_exit_warnings_leaves_a_clean_run_at_zero(self):
        rc, out, err = self.snapshot("--exit-warnings")
        self.assertEqual(rc, 0, out + err)

    def test_exit_warnings_does_not_hide_a_failure(self):
        into = self.case / "occupied"
        into.mkdir()
        (into / "x").write_bytes(b"x")
        rc, out, err = self.run_tool(
            "restore", "--remote", self.remote, "--into", into, "--exit-warnings"
        )
        self.assertEqual(rc, 1, out + err)
        self.assertIn("is not empty", err)


class JsonTests(_ReportFixture):
    def document(self, out: str) -> dict:
        self.assertEqual(len(out.strip().splitlines()), 1, out)
        return json.loads(out)

    def test_a_clean_snapshot_is_one_json_line_and_the_text_moves_to_stderr(self):
        rc, out, err = self.snapshot("--json")
        self.assertEqual(rc, 0, out + err)
        doc = self.document(out)
        self.assertEqual((doc["schema"], doc["status"], doc["exit_code"]), (1, "ok", 0))
        self.assertEqual(doc["mode"], "snapshot")
        self.assertEqual(doc["warnings"], [])
        self.assertIsNone(doc["error"])
        self.assertEqual(doc["result"]["files"], 5)
        self.assertTrue(doc["result"]["pushed"])
        self.assertEqual(doc["result"]["payload_objects_to_upload"], 2)
        self.assertIn("files  :", err)

    def test_warnings_are_listed_and_the_status_says_so(self):
        self.with_secret()
        rc, out, err = self.snapshot("--json")
        self.assertEqual(rc, 0, out + err)
        doc = self.document(out)
        self.assertEqual(doc["status"], "warnings")
        self.assertEqual(len(doc["warnings"]), 1)
        self.assertTrue(doc["warnings"][0].startswith("Warning:"))
        # The warning is wrapped over lines and lists the paths: all of it is kept.
        self.assertIn("only you can read", doc["warnings"][0])
        self.assertIn(".env", doc["warnings"][0])

    def test_a_failed_run_carries_the_error_and_the_exit_code(self):
        into = self.case / "occupied"
        into.mkdir()
        (into / "x").write_bytes(b"x")
        rc, out, err = self.run_tool("restore", "--remote", self.remote, "--into", into, "--json")
        self.assertEqual(rc, 1)
        doc = self.document(out)
        self.assertEqual((doc["status"], doc["exit_code"], doc["mode"]), ("failed", 1, "restore"))
        self.assertIn("is not empty", doc["error"])

    def test_payload_verify_reports_what_it_checked(self):
        self.assertEqual(self.snapshot()[0], 0)
        rc, out, err = self.run_tool("payload", "verify", "all", "--remote", self.remote, "--json")
        self.assertEqual(rc, 0, out + err)
        doc = self.document(out)
        self.assertEqual(doc["mode"], "payload-verify")
        self.assertEqual((doc["result"]["checked"], doc["result"]["damaged"]), (2, 0))

    def test_an_interrupted_json_run_still_writes_the_document(self):
        """SIGINT used to mean a traceback and no document at all.

        The contract says stdout is exactly one JSON line; an interrupt is
        precisely the outcome a scheduler must classify (REVIEW.iq3_s D7,
        reproduced: rc=-2, empty stdout).
        """
        buf_out, buf_err = [], []

        class _Tee:
            def write(self, s):
                buf_out.append(s)
                return len(s)

            def flush(self):
                pass

        def body(_args):
            raise KeyboardInterrupt

        import argparse

        args = argparse.Namespace(
            json=True, exit_warnings=True,
            restore=None, maintain=False, payload_verify=None,
            payload_gc=False, restore_drill=None,
        )
        real_stdout, real_stderr = sys.stdout, sys.stderr

        class _ErrTap:
            def write(self, s):
                buf_err.append(s)
                return len(s)

            def flush(self):
                pass

        sys.stdout, sys.stderr = _Tee(), _ErrTap()
        try:
            rc = snap.run_reported(args, body)
        finally:
            sys.stdout, sys.stderr = real_stdout, real_stderr
        self.assertEqual(rc, snap.EXIT_FAILED)
        document = json.loads("".join(buf_out).strip())
        self.assertEqual(document["status"], "failed")
        self.assertIn("interrupted by a signal", document["error"])

    def test_a_wrapped_error_keeps_its_paths_in_the_document(self):
        """`.error` carried only the headline; the named files were lost."""
        report = CommandReport()
        errors = report.errors
        tap = snap._LineTap(_NullSink(), report)
        tap.write("Error: 2 of 3 payload file(s) were not restored (1 was, and verified):\n")
        tap.write("  a.bin: SHA-256 does not match the manifest\n")
        tap.write("  b.bin: object not found on the server\n")
        tap.write("\n")
        self.assertEqual(len(errors), 1)
        self.assertIn("a.bin", errors[0])
        self.assertIn("b.bin", errors[0])

    def test_an_error_straight_after_a_warning_is_an_error_not_part_of_the_warning(self):
        """Review c305b0a fable-S4-5: the error was glued to the open warning and `error` was null."""
        report = CommandReport()
        warnings, errors = report.warnings, report.errors
        tap = snap._LineTap(_NullSink(), report)
        tap.write("Warning: --allow-synced overrides the guard for this path.\n")
        tap.write("Error: clone failed (rc=128)\n")
        tap.write("\n")
        self.assertEqual(warnings, ["Warning: --allow-synced overrides the guard for this path."])
        self.assertEqual(errors, ["Error: clone failed (rc=128)"])

    def test_the_push_step_warns_through_the_run_report(self):
        """A helper warning on the push must reach --exit-warnings (sonnet D9).

        The push child's stderr used to be an inherited fd, so the helper's own
        "Warning:" lines bypassed the tap and a run exited 0 with
        status "ok" over an unverified ref write.
        """
        import subprocess as _sp
        import threading as _th

        emitted = []
        lock = _th.Lock()

        class _Sink:
            def write(self, s):
                with lock:
                    emitted.append(s)
                return len(s)

            def flush(self):
                pass

        sink = _Sink()
        real = sys.stderr
        sys.stderr = sink
        try:
            proc = snap._run(
                [sys.executable, "-c",
                 "import sys; sys.stderr.write('Warning: child writes a warning line' + chr(10))"],
                text=True,
                stdout=_sp.PIPE,
                live_stderr=True,
            )
        finally:
            sys.stderr = real
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with lock:
            text = "".join(emitted)
        self.assertIn("Warning: child writes a warning line", text)
        self.assertIn("Warning: child writes a warning line", proc.stderr or "")

    def test_a_bad_command_line_under_json_is_still_one_document_and_exit_2(self):
        """gemini-4-hydrogen-E5 (review 134c8af): argparse exited before the document was written."""
        with self.assertRaises(SystemExit) as caught:
            self.run_tool("--json", "--no-such-flag")
        self.assertEqual(caught.exception.code, 2)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            snap.main(["--json", "--no-such-flag"])
        doc = self.document(out.getvalue())
        self.assertEqual((doc["status"], doc["exit_code"]), ("failed", snap.EXIT_USAGE))
        self.assertIsNotNone(doc["error"])

    def test_an_abbreviated_json_flag_still_gets_its_document_on_a_usage_error(self):
        # fable-S4-12: argparse accepts --js for --json; the document test did not.
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            snap.main(["--js", "--no-such-flag"])
        self.assertEqual(self.document(out.getvalue())["exit_code"], snap.EXIT_USAGE)

    def test_flags_that_cannot_be_combined_are_a_usage_error_not_a_failed_run(self):
        rc, out, err = self.snapshot("--json", "--no-push", "--remote", self.remote)
        self.assertEqual(rc, snap.EXIT_USAGE, out + err)
        doc = self.document(out)
        self.assertEqual((doc["status"], doc["exit_code"]), ("failed", snap.EXIT_USAGE))
        self.assertIn("--no-push", doc["error"])

    def test_a_check_behind_the_push_that_fails_names_an_error_and_prints_its_note_once(self):
        from unittest.mock import patch
        with patch.object(snap.payload_upload, "verify_payload_after_push", side_effect=snap.SnapshotError("object gone")):
            rc, out, err = self.snapshot("--json")
        doc = self.document(out)
        self.assertEqual(rc, 1, out + err)
        self.assertEqual((doc["status"], doc["exit_code"]), ("failed", 1))
        self.assertIsNotNone(doc["error"])
        self.assertEqual(err.count("could not be re-verified afterwards"), 1)
        self.assertNotIn("could not be re-verified", doc["warnings"][0])

    def test_json_and_exit_warnings_together(self):
        self.with_secret()
        rc, out, err = self.snapshot("--json", "--exit-warnings")
        self.assertEqual(rc, snap.EXIT_WARNINGS)
        self.assertEqual(self.document(out)["exit_code"], snap.EXIT_WARNINGS)


class TheDocumentSaysWhatTheProcessExitsWith(unittest.TestCase):
    """Round 8 (Opus review of the report design, rc9): a SIGTERM unwinds as ``SystemExit(143)``; the document said 1 while the process exited 143."""

    def run_with(self, body):
        import argparse
        from git_remote_seafile.snapshot import runreport
        out, err = io.StringIO(), io.StringIO()
        args = argparse.Namespace(json=True, exit_warnings=False)
        code = None
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                runreport.run_reported(args, body)
            except SystemExit as stop:
                code = stop.code
        return code, json.loads(out.getvalue().strip().splitlines()[-1])

    def test_a_terminated_run_writes_the_code_the_process_exits_with(self):
        def body(_args):
            raise SystemExit(143)
        code, doc = self.run_with(body)
        self.assertEqual((code, doc["exit_code"], doc["status"]), (143, 143, "failed"))

    def test_the_document_always_says_what_the_process_exits_with(self):
        """Every way a body can end: the returned code, a ``SystemExit``, an interrupt, an exception (the process dies with 1)."""
        def raises(exc):
            def body(_args):
                raise exc
            return body

        cases = [
            ("returns 0", lambda _a: 0, 0, 0), ("returns 1", lambda _a: 1, 1, 1), ("returns 2", lambda _a: 2, 2, 2), ("returns 3", lambda _a: 3, 3, 3),
            ("SystemExit 143", raises(SystemExit(143)), 143, 143), ("SystemExit 2", raises(SystemExit(2)), 2, 2),
            ("interrupt", raises(KeyboardInterrupt()), None, 1),
        ]
        for label, body, process, document in cases:
            with self.subTest(label):
                code, doc = self.run_with(body)
                self.assertEqual(doc["exit_code"], document)
                if process is not None:
                    self.assertEqual(code if code is not None else doc["exit_code"], process)
        with self.subTest("an unexpected exception"):
            with self.assertRaises(RuntimeError):
                self.run_with(raises(RuntimeError("boom")))

    def test_the_two_streams_do_not_continue_each_others_headlines(self):
        def body(_args):
            sys.stdout.write("Warning: on stdout\n")
            sys.stderr.write("Error: on stderr\n")
            sys.stdout.write("source : /x\n\n")
            sys.stderr.write("Uploading packfile\n\n")
            return 0
        _code, doc = self.run_with(body)
        self.assertEqual(doc["warnings"], ["Warning: on stdout source : /x"])
        self.assertEqual(doc["error"], "on stderr Uploading packfile")

    def test_leaving_cleanly_is_not_a_failure(self):
        for code in (0, None):
            def body(_args, code=code):
                raise SystemExit(code)
            got, doc = self.run_with(body)
            self.assertEqual((got, doc["exit_code"], doc["status"], doc["error"]), (code, 0, "ok", None))

    def test_an_exit_with_no_number_is_a_failure(self):
        def body(_args):
            raise SystemExit("stopped")
        code, doc = self.run_with(body)
        self.assertEqual((code, doc["exit_code"]), ("stopped", 1))


class ResumeAndProgressTests(_ReportFixture):
    def test_a_run_after_a_failed_upload_hashes_nothing_again_and_uploads_the_rest(self):
        self.old_payload_files()
        self.stub.faults["upload"] = 500
        rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0)
        self.assertIn("hashing [", out)
        del self.stub.faults["upload"]
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("hashing [", out)
        self.assertEqual(self.object_count(), 2)

    def test_a_killed_hashing_pass_keeps_what_it_hashed(self):
        self.old_payload_files()
        calls = []
        real = snap.hash_and_size

        def second_one_dies(path, *rest):
            calls.append(path)
            if len(calls) == 2:
                raise KeyboardInterrupt
            return real(path, *rest)

        with unittest.mock.patch.object(snap.payload_upload, "_CHECKPOINT_SECONDS", 0.0), \
                unittest.mock.patch.object(snap.payload_upload, "hash_and_size", second_one_dies):
            with self.assertRaises(KeyboardInterrupt):
                self.snapshot()
        # Read through the loader: the on-disk file is machine-stamped now,
        # and what the assertion is about is what the next run will see.
        cache = snap.load_hash_cache(self.vault / ".git")
        self.assertEqual(list(cache), ["big1.bin"])

    def test_hashing_prints_how_much_is_left(self):
        with unittest.mock.patch.object(snap.payload_upload, "_PULSE_SECONDS", 0.0):
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertRegex(out, r"progress: [\d.]+ \w+ of [\d.]+ \w+ hashed \(\d+%\), \d+ MiB/s")

    def test_a_payload_restore_prints_how_much_is_left(self):
        self.assertEqual(self.snapshot()[0], 0)
        with unittest.mock.patch.object(snap.payload_upload, "_PULSE_SECONDS", 0.0):
            rc, out, err, _into = self.restore("progress")
        self.assertEqual(rc, 0, out + err)
        self.assertRegex(out, r"progress: [\d.]+ \w+ of [\d.]+ \w+ downloaded \(\d+%\)")

    def test_a_payload_verify_prints_how_much_is_left(self):
        self.assertEqual(self.snapshot()[0], 0)
        with unittest.mock.patch.object(snap.payload_upload, "_PULSE_SECONDS", 0.0):
            rc, out, err = self.run_tool("payload", "verify", "all", "--remote", self.remote)
        self.assertEqual(rc, 0, out + err)
        self.assertRegex(out, r"progress: [\d.]+ \w+ of [\d.]+ \w+ checked \(\d+%\)")


class RestoreDrillTests(_ReportFixture):
    def drill(self, *extra: object) -> tuple[int, str, str]:
        scratch = self.case / "tmp"
        scratch.mkdir(exist_ok=True)
        with unittest.mock.patch.object(tempfile, "tempdir", str(scratch)):
            return self.run_tool("drill", *extra, "--remote", self.remote)

    def leftovers(self) -> list[pathlib.Path]:
        return list((self.case / "tmp").glob("grs-drill-*"))

    def test_a_good_snapshot_passes_and_the_directory_is_removed(self):
        self.assertEqual(self.snapshot()[0], 0)
        rc, out, err = self.drill("1")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("restore drill passed", out)
        self.assertIn("restoring 1 of 2 payload file(s)", out)
        self.assertIn("git fsck: object store intact", out)
        self.assertEqual(self.leftovers(), [])

    def test_the_default_sample_covers_a_small_payload_and_all_is_accepted(self):
        self.assertEqual(self.snapshot()[0], 0)
        rc, out, err = self.drill()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("restoring 2 payload file(s)", out)
        rc, out, err = self.drill("all")
        self.assertEqual(rc, 0, out + err)

    def test_the_next_drill_takes_the_folder_of_a_failed_one(self):
        """W644: a drill every night, over one damaged file, left the whole restored tree every night."""
        self.assertEqual(self.snapshot()[0], 0)
        left = self.case / "tmp" / f"grs-drill-{2**32 - 1}-ab12cd_9"
        (left / "restore").mkdir(parents=True)
        self.assertEqual(self.drill("1")[0], 0)
        self.assertEqual(self.leftovers(), [left], "of today: still the evidence")
        os.utime(left / "restore", (1, 1))
        os.utime(left, (1, 1))
        rc, out, err = self.drill("1")
        self.assertEqual((rc, self.leftovers()), (0, []), out + err)
        self.assertIn("removing the folder of an earlier drill", out)

    def test_a_damaged_object_fails_the_drill_and_keeps_the_directory(self):
        self.assertEqual(self.snapshot()[0], 0)
        key = self.object_key(self.big1)
        files = self.stub.files[REPO_ID]
        files[key] = b"x" * len(self.big1)
        rc, out, err = self.drill("all")
        self.assertEqual(rc, 1, out + err)
        self.assertIn("were not restored", err)
        self.assertIn("left in", err)
        self.assertEqual(len(self.leftovers()), 1)

    def test_the_drill_is_json_too(self):
        self.assertEqual(self.snapshot()[0], 0)
        rc, out, err = self.drill("1", "--json")
        self.assertEqual(rc, 0, out + err)
        doc = json.loads(out)
        self.assertEqual((doc["mode"], doc["status"], doc["result"]["sample"]), ("restore-drill", "ok", 1))

    def test_the_drill_refuses_what_does_not_apply_to_it(self):
        rc, out, err = self.run_tool(
            "drill", "--remote", self.remote, "--into", self.case / "x", "--dry-run"
        )
        self.assertEqual(rc, snap.EXIT_USAGE)
        self.assertIn("--into does not apply to drill", err)
        self.assertIn("--dry-run does not apply to drill", err)

    def test_the_drill_refuses_the_flags_of_a_snapshot_run(self):
        """gemini-4-hydrogen-2-E3: each of these was accepted and ignored."""
        rc, out, err = self.run_tool(
            "drill", "--remote", self.remote, "--payload-min-size", "64M", "--record-mtimes")
        self.assertEqual(rc, snap.EXIT_USAGE, out + err)
        for flag in ("--payload-min-size", "--record-mtimes"):
            self.assertIn(f"{flag} does not apply to drill", err)

    def test_the_drill_refuses_the_rest_of_the_snapshot_flags_too(self):
        """fable-S4-14: deleting any of these rows left the test above green."""
        rc, out, err = self.run_tool(
            "drill", "--remote", self.remote, "--payload-rehash", "--no-object-compression", "--no-record-mtimes")
        self.assertEqual(rc, snap.EXIT_USAGE, out + err)
        for flag in ("--payload-rehash", "--no-object-compression", "--no-record-mtimes"):
            self.assertIn(f"{flag} does not apply to drill", err)

    def test_status_refuses_the_flags_of_a_snapshot_run(self):
        rc, out, err = self.run_tool(
            "status", "--message", "m", "--payload-rehash")
        self.assertEqual(rc, snap.EXIT_USAGE, out + err)
        for flag in ("--message", "--payload-rehash"):
            self.assertIn(f"{flag} does not apply to status", err)

    def test_the_drill_needs_a_remote_and_a_sane_count(self):
        with unittest.mock.patch.object(snap.run_settings, "remote_of_the_vault_here", return_value=None):          # whatever lies beside the folder the tests run in
            rc, out, err = self.run_tool("drill")
        self.assertEqual(rc, snap.EXIT_USAGE)      # a missing operand is a wrong command line (fable-E3)
        self.assertIn("drill requires --remote", err)
        rc, out, err = self.run_tool("drill", "0", "--remote", self.remote)
        self.assertEqual(rc, snap.EXIT_USAGE)
        self.assertIn("takes a positive number", err)


if __name__ == "__main__":
    unittest.main()
