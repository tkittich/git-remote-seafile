"""The report object: levels and outcomes kept apart, one place for the exit code (step 1 of ``DESIGN_COMMAND_REPORT.md``)."""

from __future__ import annotations

import errno
import io
import pathlib
import subprocess
import sys
import threading
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from git_remote_seafile.report import CommandReport, Outcome, Usage, shown  # noqa: E402


class _Counting(io.StringIO):
    """A stream that counts its flushes, to see that a line is not held back."""

    def __init__(self) -> None:
        super().__init__()
        self.flushes = 0

    def flush(self) -> None:
        self.flushes += 1
        super().flush()


def make(**options):
    out, err = _Counting(), _Counting()
    return CommandReport(out, err, **options), out, err


class TheExitCode(unittest.TestCase):
    def test_nothing_said_is_ok(self):
        report, _o, _e = make()
        self.assertEqual((report.outcome, report.finish()), (Outcome.OK, 0))

    def test_plain_lines_and_notes_never_change_the_code(self):
        report, _o, _e = make(exit_warnings=True)
        report.say("a")
        report.note("b")
        self.assertEqual(report.finish(), 0)

    def test_a_warning_is_counted_only_when_asked(self):
        for asked, code in ((False, 0), (True, 3)):
            report, _o, _e = make(exit_warnings=asked)
            report.warn("careful")
            self.assertEqual((report.outcome, report.finish()), (Outcome.WARNED, code))

    def test_an_error_fails_with_or_without_the_option(self):
        for asked in (False, True):
            report, _o, err = make(exit_warnings=asked)
            report.error("broke")
            self.assertEqual((report.finish(), err.getvalue()), (1, "Error: broke\n"))

    def test_a_verdict_that_is_not_ok_makes_the_answer_no(self):
        report, out, _e = make()
        report.verdict("fine", ok=True)
        self.assertEqual(report.finish(), 0)
        report.verdict("not fine", ok=False)
        self.assertEqual((report.outcome, report.finish(), out.getvalue()), (Outcome.NO, 1, "[ ok ] fine\n[FAIL] not fine\n"))

    def test_a_partial_failure_is_a_note_that_makes_the_answer_no(self):
        report, out, _e = make()
        report.partial("1 file could not be deleted")
        self.assertEqual((report.finish(), out.getvalue()), (1, "Note: 1 file could not be deleted\n"))

    def test_a_partial_failure_already_said_in_a_summary_is_not_said_twice(self):
        report, out, _e = make()
        report.partial("said in the summary", said=True)
        self.assertEqual((report.finish(), out.getvalue()), (1, ""))

    def test_usage_is_two_and_says_the_line(self):
        report, _o, err = make()
        self.assertEqual(report.usage(Usage("needs a URL", "tool gc <url>")), 2)
        self.assertEqual(err.getvalue(), "Error: needs a URL\nUsage: tool gc <url>\n")

    def test_left_out_is_three_whatever_the_option(self):
        report, _o, _e = make(exit_warnings=False)
        report.left_out()
        self.assertEqual(report.finish(), 3)

    def test_a_signal_carries_its_code(self):
        report, _o, _e = make()
        report.stopped_by_signal(143)
        self.assertEqual((report.outcome, report.finish()), (Outcome.SIGNAL, 143))

    def test_the_worst_outcome_wins_and_nothing_lowers_it(self):
        report, _o, _e = make()
        report.error("broke")
        report.warn("later")
        report.say("later still")
        self.assertEqual(report.outcome, Outcome.FAILED)
        report.verdict("ok", ok=True)
        self.assertEqual(report.outcome, Outcome.FAILED)


class AFailureOutranksALeftOutRun(unittest.TestCase):
    """``left_out`` must never turn an error or a usage mistake into the partial-run code (round 10, R10-8)."""

    def test_in_either_order(self):
        def fail(report, kind):
            report.error("broke") if kind == "error" else report.usage(Usage("wrong"))

        for first in ("fail", "left"):
            for kind, code in (("error", 1), ("usage", 2)):
                with self.subTest(first=first, kind=kind):
                    report, _o, _e = make()
                    order = (lambda r, kind=kind: fail(r, kind), lambda r: r.left_out())
                    for step in (order if first == "fail" else order[::-1]):
                        step(report)
                    self.assertEqual(report.finish(), code)

    def test_a_left_out_run_alone_still_exits_three_and_outranks_a_warning(self):
        report, _o, _e = make()
        report.warn("careful")
        report.left_out()
        self.assertEqual(report.finish(), 3)

    def test_a_headline_from_a_child_is_capped_like_a_warning(self):
        report, _o, _e = make()
        report.observe("Warning: " + "x" * 2000, source="child")
        report.observe("Error: " + "y" * 2000, source="other")
        self.assertTrue(all(len(w) <= 500 for w in report.warnings + report.errors))


class WhatIsWritten(unittest.TestCase):
    def test_the_report_adds_the_prefix_a_caller_cannot_forget(self):
        report, out, err = make()
        report.note("n")
        report.warn("w")
        report.error("e")
        self.assertEqual((out.getvalue(), err.getvalue()), ("Note: n\nWarning: w\n", "Error: e\n"))

    def test_an_error_always_opens_with_the_word_whatever_prefix_says(self):
        """AUTOMATION.md: every message opens with a level word.  22 sites passed ``prefix=False`` and printed none (regression audit F4)."""
        report, _o, err = make()
        report.error("gc failed: boom", prefix=False)
        self.assertEqual((err.getvalue(), report.finish()), ("Error: gc failed: boom\n", 1))
        report, _o, err = make()
        report.error("Error: said already", prefix=False)
        self.assertEqual(err.getvalue(), "Error: said already\n")

    def test_a_command_can_route_a_level_to_the_other_stream(self):
        report, out, err = make(routes={"warn": "err"})
        report.warn("w")
        self.assertEqual((out.getvalue(), err.getvalue()), ("", "Warning: w\n"))

    def test_a_sentence_is_said_once_unless_the_caller_says_it_repeats(self):
        report, out, _e = make()
        report.note("same")
        report.note("same")
        report.warn("same")
        report.warn("same")
        report.warn("again", repeat=True)
        report.warn("again", repeat=True)
        self.assertEqual(out.getvalue(), "Note: same\nWarning: same\nWarning: again\nWarning: again\n")
        self.assertEqual(report.warnings, ["Warning: same", "Warning: again", "Warning: again"])

    def test_a_warning_said_twice_still_counts(self):
        report, _o, _e = make(exit_warnings=True)
        report.warn("same")
        report.warn("same")
        self.assertEqual(report.finish(), 3)

    def test_plain_lines_are_never_deduplicated(self):
        report, out, _e = make()
        report.say("x")
        report.say("x")
        self.assertEqual(out.getvalue(), "x\nx\n")

    def test_every_line_is_flushed_at_once(self):
        report, out, err = make()
        report.say("a")
        report.note("b")
        report.warn("c")
        report.error("d")
        self.assertEqual((out.flushes, err.flushes), (3, 1))

    def test_a_stream_captured_after_the_report_was_made_is_the_one_written_to(self):
        report = CommandReport()
        captured = io.StringIO()
        old = sys.stdout
        sys.stdout = captured
        try:
            report.say("hello")
        finally:
            sys.stdout = old
        self.assertEqual(captured.getvalue(), "hello\n")

    def test_control_characters_of_a_stored_name_can_be_escaped(self):
        self.assertEqual(shown("a\x1b[31mb\x00"), "a\\x1b[31mb\\x00")


class ChildLines(unittest.TestCase):
    """Text from a child process or a module that prints for itself is passed through and counted by its prefix."""

    def test_a_child_warning_is_counted_and_passed_through(self):
        report, out, _e = make(exit_warnings=True)
        report.child_line("Warning: from the helper")
        self.assertEqual((report.finish(), out.getvalue(), report.warnings), (3, "Warning: from the helper\n", ["Warning: from the helper"]))

    def test_a_wrapped_warning_is_one_entry_that_ends_at_the_blank_line(self):
        report, _o, _e = make()
        for line in ("Warning: first", "  path/a", "plain line glued", "", "not part of it"):
            report.child_line(line)
        self.assertEqual(report.warnings, ["Warning: first path/a plain line glued"])

    def test_a_child_error_fails_the_command(self):
        report, _o, _e = make()
        report.child_line("Error: it broke")
        self.assertEqual((report.finish(), report.errors), (1, ["Error: it broke"]))

    def test_an_error_straight_after_a_warning_is_not_part_of_the_warning(self):
        report, _o, _e = make()
        report.child_line("Warning: w")
        report.child_line("Error: e")
        self.assertEqual(report.warnings, ["Warning: w"])

    def test_a_note_or_plain_line_changes_nothing(self):
        report, _o, _e = make(exit_warnings=True)
        report.child_line("Note: fyi")
        report.child_line("progress 3/4")
        self.assertEqual(report.finish(), 0)

    def test_a_long_warning_is_capped(self):
        report, _o, _e = make()
        report.child_line("Warning: x")
        for _ in range(100):
            report.child_line("y" * 40)
        self.assertLess(len(report.warnings[0]), 500 + 41)          # it stops taking lines once it is at the cap, so one line may take it over


class TheReaderThatLeft(unittest.TestCase):
    """Opus review of the report (finding 1): ``gc | head -1`` ended with a traceback and exit 120 because every line is flushed."""

    def test_a_closed_pipe_does_not_stop_the_command(self):
        for failure in (BrokenPipeError(errno.EPIPE, "gone"), OSError(errno.EINVAL, "windows says this"), OSError(errno.EBADF, "2>&- closed it")):
            with self.subTest(failure):
                class Gone(io.StringIO):
                    def flush(self, failure=failure):
                        raise failure
                report = CommandReport(Gone(), io.StringIO())
                report.say("one")
                report.say("two")
                report.warn("three")
                self.assertEqual((report.finish(), report.warnings), (0, ["Warning: three"]))

    def test_another_failure_to_write_is_not_swallowed(self):
        class Full(io.StringIO):
            def flush(self):
                raise OSError(errno.ENOSPC, "disk full")
        with self.assertRaises(OSError):
            CommandReport(Full(), io.StringIO()).say("x")

    def test_a_real_pipe_closed_after_the_first_line_ends_cleanly(self):
        code = ("import sys; sys.path.insert(0, {root!r}); from git_remote_seafile.report import CommandReport\n"
                "r = CommandReport()\n"
                "r.say('first')\n"
                "for i in range(20000): r.say('line %d ' % i + 'x' * 60)\n"
                "sys.exit(r.finish())\n").format(root=str(pathlib.Path(__file__).resolve().parent.parent))
        child = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        assert child.stdout is not None and child.stderr is not None
        self.assertEqual(child.stdout.readline().strip(), b"first")
        child.stdout.close()
        errors = child.stderr.read()
        child.stderr.close()
        self.assertEqual((child.wait(timeout=60), errors), (0, b""))


class ALineFromAModuleThatPrintsForItself(unittest.TestCase):
    """``routed`` puts a line where its words say and counts it (round 10, R10-9: ``upgrade --all`` said its errors and warnings on stdout, outside the count)."""

    def test_each_prefix_goes_to_its_stream_and_is_counted(self):
        report, out, err = make(exit_warnings=True, routes={"warn": "err", "note": "err"})
        report.routed("Note: fyi")
        report.routed("  Warning: careful")
        report.routed("Error: it broke")
        report.routed("plain line")
        self.assertEqual(out.getvalue(), "plain line\n")
        self.assertEqual(err.getvalue(), "Note: fyi\n  Warning: careful\nError: it broke\n")
        self.assertEqual((report.warnings, report.errors, report.finish()), (["Warning: careful"], ["Error: it broke"], 1))

    def test_a_progress_line_after_a_warning_is_not_part_of_it(self):
        report, _o, _e = make(routes={"warn": "err", "note": "err"})
        report.routed("Warning: careful")
        report.routed("Locking out older versions...", plain="note")
        self.assertEqual(report.warnings, ["Warning: careful"])

    def test_plain_lines_can_be_kept_on_the_notes_stream(self):
        report, out, err = make(routes={"note": "err"})
        report.routed("Locking out older versions...", plain="note")
        self.assertEqual((out.getvalue(), err.getvalue(), report.finish()), ("", "Locking out older versions...\n", 0))


class NoStderrAtAll(unittest.TestCase):
    """A scheduler that gives a program no standard error (``pythonw``, a service): the words go nowhere and the run goes on (round 10, R10-10)."""

    def test_a_none_stderr_does_not_crash_the_wrapper(self):
        from git_remote_seafile.report import stderr_may_close
        real = sys.stderr
        sys.stderr = None  # type: ignore[assignment]
        try:
            with stderr_may_close():
                sys.stderr.write("Warning: nobody reads this\n")
                sys.stderr.flush()
        finally:
            sys.stderr = real
        self.assertIs(sys.stderr, real)


class EachStreamItsOwnHeadline(unittest.TestCase):
    """Opus review (findings 3 and 4): one continuation state for both streams glued lines of one into a warning of the other."""

    def test_a_warning_of_one_stream_takes_no_lines_of_the_other(self):
        report, _o, _e = make()
        report.observe("Warning: on stdout", source="out")
        report.observe("Error: on stderr", source="err")
        report.observe("source : /x", source="out")
        report.observe("Uploading packfile", source="err")
        self.assertEqual(report.warnings, ["Warning: on stdout source : /x"])
        self.assertEqual(report.errors, ["Error: on stderr Uploading packfile"])

    def test_the_command_saying_a_line_ends_what_a_child_started(self):
        for say in (lambda r: r.warn("B"), lambda r: r.say("B"), lambda r: r.note("B")):
            report, _o, _e = make()
            report.observe("Warning: A")
            say(report)
            report.observe("  not A's")
            self.assertEqual(report.warnings[0], "Warning: A")


class Threads(unittest.TestCase):
    def test_many_threads_saying_at_once_lose_nothing_and_keep_lines_whole(self):
        report, out, _e = make(exit_warnings=True)

        def work(n):
            for i in range(200):
                report.say(f"line {n}-{i}")
                report.warn(f"warn {n}-{i}")

        threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 8 * 200 * 2)
        self.assertTrue(all(line.startswith(("line ", "Warning: warn ")) for line in lines))
        self.assertEqual((len(report.warnings), report.finish()), (1600, 3))


if __name__ == "__main__":
    unittest.main()
