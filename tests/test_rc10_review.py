"""The Opus review of rc10 (W191).  Run with ``unittest``."""

from __future__ import annotations

import argparse
import contextlib
import errno
import io
import json
import pathlib
import sys
import time
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import test_upgrade2  # noqa: E402

from git_remote_seafile import gc2, numbering, report, repolog, upgrade2  # noqa: E402
from git_remote_seafile.blob import cli_put  # noqa: E402
from git_remote_seafile.snapshot import runreport  # noqa: E402


class _Gone(io.StringIO):
    def __init__(self, code: int = errno.EPIPE) -> None:
        super().__init__()
        self.code = code

    def write(self, text: str) -> int:
        raise OSError(self.code, "closed")

    def flush(self) -> None:
        raise OSError(self.code, "closed")


class AClosedStderr(unittest.TestCase):
    def test_a_progress_line_goes_to_stderr(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            upgrade2.main_say("Copying the packfiles...")
        self.assertEqual(err.getvalue(), "Copying the packfiles...\n")

    def test_a_progress_line_to_a_closed_pipe_does_not_end_the_command(self):
        for code in (errno.EPIPE, errno.EINVAL):
            with contextlib.redirect_stderr(_Gone(code)):
                with report.stderr_may_close():
                    upgrade2.main_say("Copying the packfiles...")

    def test_another_write_error_is_still_an_error(self):
        with contextlib.redirect_stderr(_Gone(errno.ENOSPC)):
            with report.stderr_may_close(), self.assertRaises(OSError):
                upgrade2.main_say("x")

    def test_the_stream_is_put_back(self):
        before = sys.stderr
        with report.stderr_may_close():
            self.assertIsNot(sys.stderr, before)
        self.assertIs(sys.stderr, before)


class WhatAPutLeftOutIsFoundQuickly(unittest.TestCase):
    def test_twenty_thousand_excluded_files(self):
        names = [f"d/f{i}.o" for i in range(20_000)]
        view = {n: ("a" * 64, 1, 0, False) for n in names}
        plan = cli_put._Plan(complete=["d"], excluded=list(names))
        start = time.perf_counter()
        said = cli_put._left_out_hidden(view, plan, fold=False)
        self.assertLess(time.perf_counter() - start, 5.0)          # it was 18 s
        self.assertIn("and 19995 more", said[0])


class ACleanExitWithExitWarnings(unittest.TestCase):
    def test_the_process_exits_with_what_the_document_says(self):
        def body(_args):
            sys.stderr.write("Warning: something\n")
            raise SystemExit(0)

        out, err = io.StringIO(), io.StringIO()
        code = None
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                runreport.run_reported(argparse.Namespace(json=True, exit_warnings=True), body)
            except SystemExit as stop:
                code = stop.code
        self.assertEqual(code, json.loads(out.getvalue().strip().splitlines()[-1])["exit_code"])
        self.assertEqual(code, 3)


class TheUpgrade(test_upgrade2.UpgradeCase):
    def run_upgrade(self):
        return upgrade2.upgrade(self.client, self.rid, test_upgrade2.REPO, say=lambda t: None, sleep=lambda s: None, confirm=lambda q: True)

    def test_a_refusal_after_the_ticket_says_how_the_lock_out_is_lifted(self):
        from unittest.mock import patch

        with patch.object(upgrade2, "_copy_packs", side_effect=upgrade2.UpgradeError("stopped here")), self.assertRaises(upgrade2.UpgradeError) as caught:
            self.run_upgrade()
        self.assertIn("stopped here", str(caught.exception))
        self.assertIn("stay locked out", str(caught.exception))

    def test_a_first_entry_written_as_number_one_stamps_its_retired_records(self):
        from unittest.mock import patch

        real = repolog.commit
        built: "list[repolog.State]" = []

        def as_number_one(client, repo_id, base, change, **kwargs):          # what the commit loop asks after entry 0 was stored damaged
            built.append(change(None, 1))
            return real(client, repo_id, base, change, **kwargs)

        with patch.object(repolog, "commit", as_number_one):
            self.run_upgrade()
        self.assertTrue(built[0].retired)
        self.assertEqual({r.since for r in built[0].retired}, {1})


class ANumberedTemporary(unittest.TestCase):
    def test_the_name_pattern_is_asked_of_the_name_it_was_numbered_from(self):
        self.assertIsNotNone(gc2._TEMPORARY.fullmatch(numbering.original_of("12-ab12cd34 (1)") or ""))


class EveryEntryPointSurvivesAClosedStderr(unittest.TestCase):
    """The helper's, the snapshot tool's and the file store's ``main`` each run inside ``stderr_may_close`` (review of rc11, F5)."""

    def test_each_main_is_wrapped(self):
        import ast
        root = pathlib.Path(__file__).resolve().parent.parent / "git_remote_seafile"
        for relative in ("cli.py", "snapshot/cli.py", "blob/overlay_cli.py"):
            with self.subTest(file=relative):
                tree = ast.parse((root / relative).read_text(encoding="utf-8"))
                main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
                wrapped = any(isinstance(d, ast.Call) and getattr(d.func, "id", "") == "stderr_may_close" for d in main.decorator_list) or any(
                    isinstance(w, ast.With) and any(isinstance(i.context_expr, ast.Call) and getattr(i.context_expr.func, "id", "") == "stderr_may_close" for i in w.items)
                    for w in ast.walk(main))
                self.assertTrue(wrapped, f"{relative}: main does not run inside stderr_may_close()")


if __name__ == "__main__":
    unittest.main()
