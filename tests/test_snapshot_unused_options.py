"""A command refuses an option it never reads (exit 2); 0.10.x only warned (UPGRADING, v0.11.0).

``subcommands.ALLOWED`` is the one table; ``test_snapshot_flag_coverage`` checks it against what each command
accepts.  The options refused here were found by reading the code (review c305b0a: fable-S3-8, S4-13,
gemini-S3-6, S4-3).  The old mode flags (``--restore`` ...) still choose their command in 0.11 and say so.
"""

from __future__ import annotations

import contextlib
import io
import pathlib
import sys
import unittest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "tools"))

import seafile_snapshot as snap  # noqa: E402

DRILL = ["drill", "--remote", "r"]
RESTORE = ["restore", "--remote", "r", "--into", "d"]
GC = ["payload", "gc", "--remote", "r"]
VERIFY = ["payload", "verify", "all", "--remote", "r"]

#: (mode line, mode named in the message, the options refused there with a value that parses)
REFUSED = (
    (DRILL, "drill", [("--no-payload",), ("--payload-auto-ratio", "0.5"),
                                ("--payload-skip-changing",)]),
    (RESTORE, "restore", [("--payload-rehash",)]),
    (["status"], "status", [("--message", "hi"), ("--allow-low-disk",)]),
    (["maintain"], "maintain", [("--remote", "r"), ("--branch", "b"), ("--allow-low-disk",),
                                    ("--payload-rehash",)]),
    (GC, "payload gc", [("--source", "s"), ("--branch", "b"), ("--code-remote", "c"), ("--default-excludes",),
                          ("--message", "m"), ("--no-object-compression",),
                          ("--rebuild-index",)]),
    (VERIFY, "payload verify", [("--source", "s"), ("--branch", "b"), ("--code-remote", "c"),
                                  ("--default-excludes",), ("--message", "m"),
                                  ("--no-object-compression",), ("--rebuild-index",)]),
    (["--no-push"], "--no-push", [("--payload-auto-ratio", "0.5"),
                                  ("--payload-skip-changing",), ("--payload-rehash",)]),
)


def _main(*argv: str) -> tuple[int, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = snap.main(list(argv))
    return rc, out.getvalue() + err.getvalue()


class UnusedOptionTests(unittest.TestCase):
    def test_every_option_a_mode_never_reads_is_a_usage_error_that_names_it(self):
        for base, mode, options in REFUSED:
            for option in options:
                with self.subTest(mode=mode, option=option[0]):
                    rc, text = _main(*base, *option)
                    self.assertEqual(rc, snap.EXIT_USAGE)
                    self.assertIn(f"{option[0]} does not apply to {mode}", text)

    def test_the_old_warning_is_gone(self):
        self.assertFalse(hasattr(snap, "ignored_option_warnings"))
        rc, text = _main(*DRILL, "--no-payload")
        self.assertNotIn("will be refused from 0.11", text)

    def test_a_refused_option_names_the_commands_that_read_it(self):
        rc, text = _main(*RESTORE, "--payload-rehash")
        self.assertEqual(rc, snap.EXIT_USAGE)
        self.assertIn("--payload-rehash does not apply to restore (it is an option of: snapshot)", text)
        rc, text = _main("--ref", "x")
        self.assertIn("--ref does not apply to snapshot (it is an option of: restore, drill)", text)

    def test_a_value_after_a_refused_option_is_not_taken_for_a_source(self):
        rc, text = _main("status", "--message", "hi")
        self.assertIn("--message does not apply to status", text)
        self.assertNotIn("two different sources", text)
        self.assertNotIn("SOURCE", text)

    def test_options_a_mode_does_read_are_not_refused(self):
        for argv in (
            [*DRILL, "--branch", "b", "--ref", "x", "--allow-low-disk", "--allow-synced"],
            ["status", "--remote", "r", "--exclude", "x", "--payload-min-size", "1M"],
            ["maintain", "--full-repack", "--allow-synced"],
            [*GC, "--vault", "v", "--allow-low-disk", "--payload-keep", "2"],
            [*RESTORE, "--ref", "x", "--allow-low-disk"],
            ["--no-push"],
            ["--remote", "r", "--payload-rehash", "--message", "m"],
        ):
            with self.subTest(argv=argv):
                snap.validate_args(snap.parse_args(argv))


class RemovedOptionTests(unittest.TestCase):
    def test_an_option_that_was_taken_away_says_what_happens_now(self):
        for flag in snap.cli_args.REMOVED_OPTIONS:
            with self.subTest(flag=flag):
                err = io.StringIO()
                with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as caught:
                    snap.parse_args(["--no-push", flag])
                self.assertEqual(caught.exception.code, snap.EXIT_USAGE)
                self.assertIn(f"{flag} was removed in 0.12", err.getvalue())

class RetiredOptionTests(unittest.TestCase):
    """The options that only tuned a run are accepted by every command and said, so that a scheduled task that passes one goes on."""

    def test_every_command_takes_each_one_and_records_it(self):
        for mode_line in (["--no-push"], DRILL, RESTORE, ["status"], ["maintain"], GC, VERIFY):
            for flag, (takes_value, _now) in snap.cli_args.RETIRED_OPTIONS.items():
                for spelled in ([[flag, "3"], [f"{flag}=3"]] if takes_value else [[flag]]):
                    with self.subTest(mode=mode_line[0], option=spelled):
                        args = snap.parse_args(mode_line + spelled)
                        self.assertEqual(args.retired, [flag])
                        self.assertIsNone(args.source_positional, "its value was taken for a source")
                        snap.validate_args(args)

    def test_a_command_says_it_and_goes_on(self):
        for flag, (takes_value, now) in snap.cli_args.RETIRED_OPTIONS.items():
            with self.subTest(option=flag):
                rc, text = _main("restore", flag, *(["3"] if takes_value else []))          # restore without operands: its own error follows the note
                self.assertIn(f"Note: {flag} was removed in 0.12 and does nothing: {now}", text)
                self.assertIn("restore requires --remote", text)

    def test_help_does_not_list_them(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            snap.parse_args(["--help"])
        self.assertIn("--remote", out.getvalue())
        for flag in snap.cli_args.RETIRED_OPTIONS:
            self.assertNotIn(flag, out.getvalue())


if __name__ == "__main__":
    unittest.main()
