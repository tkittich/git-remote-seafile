"""The snapshot tool's commands (0.11): the words, the old mode flags that still choose them, and the help."""

from __future__ import annotations

import contextlib
import io
import pathlib
import sys
import unittest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "tools"))

import seafile_snapshot as snap  # noqa: E402


def _parse(*argv: str):
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        return snap.parse_args(list(argv)), err.getvalue()


def _main(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = snap.main(list(argv))
        except SystemExit as exc:
            rc = int(exc.code or 0)
    return rc, out.getvalue(), err.getvalue()


class CommandWordTests(unittest.TestCase):
    def test_each_command_word_chooses_its_mode(self):
        for argv, mode in (
            (["restore", "--remote", "r", "--into", "d"], "restore"), (["drill", "--remote", "r"], "drill"),
            (["status"], "status"), (["maintain"], "maintain"), (["snapshot", "--no-push"], "snapshot"),
            (["--no-push"], "snapshot"), ([], "snapshot"),
            (["payload", "gc", "--remote", "r"], "gc"), (["payload", "verify", "--remote", "r"], "verify"),
        ):
            with self.subTest(argv=argv):
                args, err = _parse(*argv)
                self.assertEqual(args.mode, mode)
                self.assertEqual(err, "")

    def test_a_command_reads_its_operand(self):
        self.assertEqual(_parse("drill", "3", "--remote", "r")[0].restore_drill, "3")
        self.assertEqual(_parse("drill", "--remote", "r")[0].restore_drill, "10")
        self.assertEqual(_parse("payload", "verify", "all", "--remote", "r")[0].payload_verify, "all")
        self.assertEqual(_parse("payload", "verify", "--remote", "r")[0].payload_verify, "20")
        self.assertIsNone(_parse("status")[0].restore_drill)
        self.assertFalse(_parse("status")[0].restore)

    def test_payload_view_says_what_to_use_instead(self):
        with self.assertRaises(snap.subcommands.UsageError) as caught:
            snap.subcommands.split_command(["payload", "view", "--remote", "r"])
        self.assertIn("payload view was removed in 0.12", str(caught.exception))

    def test_payload_needs_gc_or_verify(self):
        for argv in (["payload"], ["payload", "delete"]):
            rc, out, err = _main(*argv)
            self.assertEqual(rc, snap.EXIT_USAGE)
            self.assertIn("payload needs one of: gc, verify", err)

    def test_the_options_typed_are_recorded(self):
        args, _ = _parse("restore", "--remote", "r", "--into", "d", "--payload-grace-days", "7")
        self.assertEqual(sorted(args.given), ["into", "payload_grace_days", "remote"])


class OldModeFlagTests(unittest.TestCase):
    def test_an_old_mode_flag_is_refused_and_names_the_command(self):
        for flag, command in snap.subcommands.OLD_FLAGS.items():
            for argv in ([flag], ["--remote", "r", f"{flag}=all"]):
                with self.subTest(argv=argv):
                    rc, out, err = _main(*argv)
                    self.assertEqual(rc, snap.EXIT_USAGE, out + err)
                    self.assertIn(f"{flag} was removed in 0.12: it is the command `git seafile-snapshot {command}`", err)


class OldModeFlagAfterACommandTests(unittest.TestCase):
    def test_it_names_the_command_there_too(self):
        rc, out, err = _main("snapshot", "--status")
        self.assertEqual(rc, snap.EXIT_USAGE, out + err)
        self.assertIn("--status was removed in 0.12: it is the command `git seafile-snapshot status`", err)


class HelpTests(unittest.TestCase):
    def test_a_command_help_lists_only_the_options_it_reads(self):
        rc, out, err = _main("restore", "--help")
        self.assertEqual(rc, 0)
        for shown in ("--remote", "--into", "--ref", "--verify"):
            self.assertIn(shown, out)
        for hidden in ("--payload-jobs", "--exclude", "--rebuild-index", "--message", "--payload-delete", "payload mode", "payload tools"):
            self.assertNotIn(hidden, out)

    def test_the_plain_help_lists_the_commands(self):
        rc, out, err = _main("--help")
        flat = " ".join(out.split())
        for word in ("restore", "drill", "status", "maintain", "payload gc", "payload verify"):
            self.assertIn(word, flat)
        self.assertIn("a bare run is 'snapshot'", flat)


if __name__ == "__main__":
    unittest.main()
