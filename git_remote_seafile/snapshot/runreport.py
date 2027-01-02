"""The report of a run: its counted warnings, its exit code and its ``--json`` document."""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any, Callable

from ..report import CommandReport
from ..url import with_url
from . import payload_guards


# -- Run report: exit-code classes and --json (SNAPSHOT.md, "Exit codes and --json") ----

#: The exit codes a script can rely on.  1 and 2 are what the tool always did; 3 is
#: new and opt-in (``--exit-warnings``), because a run that exited 0 with a warning
#: must not start failing a scheduled job that was working.
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_WARNINGS = 3

#: Facts a run records for the ``--json`` document, next to ``END_OF_RUN_NOTES``:
#: the code that knows them says them, and nothing reads them unless asked.
RUN_FACTS: dict[str, Any] = {}




class _LineTap:
    """A text stream that passes everything through and shows its lines to the report, which counts them by their prefix.

    ``Warning:`` and ``Error:`` are printed from dozens of places in the tool, some from a child process's captured output; reading
    them where they leave the process finds all of them without a second path to keep in step (the classifier is the report's).
    """

    def __init__(self, stream: Any, report: CommandReport, source: str = "out") -> None:
        self._stream = stream
        self._report = report
        self._source = source          # each stream wraps its own warnings: the other's lines are not its continuation
        self._partial = ""

    def write(self, text: str) -> int:
        self._partial += text
        *lines, self._partial = self._partial.split("\n")
        for line in lines:
            self._report.observe(line, source=self._source)
        return int(self._stream.write(text))

    def flush(self) -> None:
        self._stream.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def run_mode(args: argparse.Namespace) -> str:
    for flag, mode in (
        ("restore_drill", "restore-drill"), ("restore", "restore"), ("maintain", "maintain"),
        ("payload_verify", "payload-verify"),
        ("payload_gc", "payload-gc"), ("status", "status"),
    ):
        if getattr(args, flag, None) not in (None, False):
            return mode
    return "snapshot"


def run_reported(
    args: argparse.Namespace, body: Callable[[argparse.Namespace], int]
) -> int:
    """Run *body*; apply ``--exit-warnings`` and write the ``--json`` document.

    With neither flag this is ``body(args)`` and nothing else, so the default
    behaviour (streams, exit codes) is exactly what it was.  With ``--json`` the
    human text moves to stderr and stdout carries one line: the document.
    """
    if not (args.json or args.exit_warnings):
        return body(args)
    RUN_FACTS.clear()
    report = CommandReport(exit_warnings=args.exit_warnings)
    warnings, errors = report.warnings, report.errors
    real_out, real_err = sys.stdout, sys.stderr
    sys.stdout = _LineTap(real_err if args.json else real_out, report)
    sys.stderr = _LineTap(real_err, report, "err")
    started = time.monotonic()
    rc: int | None = None
    try:
        rc = body(args)
    except KeyboardInterrupt:
        # A scheduler's SIGINT is a run outcome, not a reason to die with a
        # traceback and no document at all: the contract says stdout is then
        # exactly one JSON line, and it is precisely the interrupted runs a
        # scheduler most needs to classify (REVIEW.iq3_s D7/E5, reproduced:
        # rc=-2, empty stdout).
        sys.stderr.write("Error: interrupted by a signal\n")
        sys.stderr.flush()
        rc = EXIT_FAILED
    except SystemExit as exc:
        if exc.code in (None, 0):          # leaving cleanly is no error, and the document says what the process exits with
            rc = EXIT_OK
            if warnings and args.exit_warnings:          # the process exits with what the document says
                raise SystemExit(EXIT_WARNINGS) from None
            raise
        sys.stderr.write(f"Error: {type(exc).__name__}: {with_url(str(exc), getattr(args, 'remote', None) or '')}\n")
        sys.stderr.flush()
        # SIGTERM unwinds as a SystemExit with 128 + the signal number: the document must not say 1 while the process exits 143.
        rc = exc.code if isinstance(exc.code, int) else EXIT_FAILED
        raise
    except BaseException as exc:
        # run_command catches SnapshotError; anything else (an OSError from a raw file operation, a GitError that escaped a wrapper)
        # would leave the same document-less traceback.  Reported, then re-raised: an unexpected exception is a bug, and hiding it
        # behind status "failed" would hide the traceback from the person who can fix it.
        sys.stderr.write(f"Error: {type(exc).__name__}: {with_url(str(exc), getattr(args, 'remote', None) or '')}\n")
        sys.stderr.flush()
        rc = EXIT_FAILED
        raise
    finally:
        sys.stdout, sys.stderr = real_out, real_err
        if rc == EXIT_OK and warnings and args.exit_warnings:
            rc = EXIT_WARNINGS
        if args.json:
            status = (
                "failed" if rc not in (EXIT_OK, EXIT_WARNINGS)          # any other code (1, 2, a signal's 128 + n) is a failure
                else "warnings" if warnings or rc == EXIT_WARNINGS else "ok"
            )
            document = {
                "schema": 1,
                "tool": "git-seafile-snapshot",
                "version": payload_guards.tool_version(),
                "mode": run_mode(args),
                "status": status,
                "exit_code": rc,
                "seconds": round(time.monotonic() - started, 1),
                "warnings": warnings,
                "error": errors[-1].removeprefix("Error:").strip() if errors else None,
                "result": dict(RUN_FACTS),
            }
            real_out.write(json.dumps(document, sort_keys=True) + "\n")
            real_out.flush()
    return rc
