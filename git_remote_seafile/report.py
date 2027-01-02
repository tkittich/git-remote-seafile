"""One report object per command: what was said, and how the command ended.

A command used to say ``Warning:`` by printing a string that starts with the word, and to choose its exit code somewhere else; nothing
tied the two, and a message and its exit code drifted apart again and again (EDGE_CASES W134 to W136, W144, W148, W166, W181).  Here
the two are made together: ``warn()`` prints the prefix *and* counts the warning, ``error()`` prints it *and* makes the run fail,
and :meth:`CommandReport.finish` is the one place that turns what happened into an exit code.  Design: ``DESIGN_COMMAND_REPORT.md``.

Two things are kept apart (the first draft of the design had them as one):

* a **level** says how a line reads: plain (``say``), ``Note:``, ``Warning:``, ``Error:`` or a verdict line (``[ ok ]``, ``[FAIL]``);
* an **outcome** says how the command ended: :class:`Outcome`, ordered, never lowered by a later line.

Lines are written and flushed at once (a long ``gc`` stays live); only the counts and the warnings are kept.  Libraries get
:class:`Out` (say, note, warn, partial; no error, no outcome, no exit code) and keep raising for a refusal.
"""

from __future__ import annotations

import enum
import errno
import io
import os
import re
import sys
import threading
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Protocol, TextIO, cast

from . import still
from .url import with_url

#: how much of a warning (with its continuation lines) the ``--json`` document keeps
WARNING_LIMIT = 500

_LEVELS = ("Warning:", "Error:")


class Outcome(enum.IntEnum):
    """How a command ended; the worst thing that happened wins, and nothing lowers it."""

    OK = 0
    WARNED = 1      # finished, with something to read (exit 0; 3 for a caller that asked for ``--exit-warnings``)
    LEFT_OUT = 2    # finished, but left something out: exit 3 whatever the options (the snapshot tool's restore and drill); a failure outranks it (round 10, R10-8)
    NO = 3          # the answer is "no" or the work is partial: exit 1, with no error to show (a failed check, a partial repair, gc's notes)
    FAILED = 4      # exit 1, with an Error: line
    USAGE = 5       # exit 2
    SIGNAL = 6      # stopped by a signal: the code is 128 + the signal number


class Usage(Exception):
    """The command line is wrong: the message is said as an ``Error:`` (none when it is empty), then the usage line if there is one; the exit code is 2."""

    def __init__(self, message: str, usage_line: str = "") -> None:
        super().__init__(message)
        self.usage_line = usage_line


class Out(Protocol):
    """What a library may say.  No error, no outcome, no exit code: those belong to the command."""

    def say(self, text: str) -> None: ...
    def note(self, text: str, *, repeat: bool = False) -> None: ...
    def warn(self, text: str, *, repeat: bool = False) -> None: ...
    def partial(self, text: str, *, said: bool = False) -> None: ...


#: Where each level goes unless the command says otherwise: today's choice of ``gc``, ``repair``, ``upgrade``.
DEFAULT_ROUTES = {"say": "out", "note": "out", "warn": "out", "error": "err", "verdict": "out", "partial": "out"}


class CommandReport:
    """What a command says and how it ended.  Thread safe: a reader thread may say a line while the main thread says another."""

    def __init__(self, out: "TextIO | None" = None, err: "TextIO | None" = None, *, exit_warnings: bool = False,
                 routes: "dict[str, str] | None" = None, signal_code: int = 130) -> None:
        self._streams = {"out": out, "err": err}
        self._routes = {**DEFAULT_ROUTES, **(routes or {})}
        self.exit_warnings = exit_warnings
        self.url = ""          # the one repository the command was given: filled in where a message advises a command (``url.with_url``)
        self.signal_code = signal_code
        self.outcome = Outcome.OK
        self.warnings: "list[str]" = []
        self.errors: "list[str]" = []
        self.facts: "dict[str, Any]" = {}
        self._said: "set[str]" = set()
        self._open: "set[str]" = set()          # the streams whose last headline was a warning still taking lines, and likewise for errors
        self._open_error: "set[str]" = set()
        self._warning_of: "dict[str, int]" = {}
        self._error_of: "dict[str, int]" = {}
        self._gone: "list[TextIO]" = []          # streams whose reader has gone away (a closed pipe): nothing more is written there
        self._lock = threading.RLock()

    # -- writing --------------------------------------------------------------------------

    def _stream(self, level: str) -> TextIO:
        which = self._routes[level]
        stream = self._streams[which]
        if stream is None:
            stream = sys.stdout if which == "out" else sys.stderr          # read at call time: a caller that captures a stream sees this too
        return stream

    def _write(self, level: str, text: str, *, own: bool = True) -> None:
        stream = self._stream(level)
        text = with_url(text, self.url)
        if own:
            self._close_headlines(self._routes[level])          # a line of the command's own ends what a child's headline was taking
        if any(stream is gone for gone in self._gone):
            return
        try:
            stream.write(text + "\n")
            stream.flush()
        except OSError as exc:
            # ``gc | head -1``: the reader left.  The command goes on to its end and its own exit code (it was 0 when print buffered
            # the lines); a traceback, or a cleanup stopped half way, is no answer to a reader that stopped reading.  Windows says EINVAL.
            if not _reader_left(exc):
                raise
            self._gone.append(stream)
            _discard(stream)

    def _close_headlines(self, source: str) -> None:
        self._open.discard(source)
        self._open_error.discard(source)

    def _raise(self, outcome: Outcome) -> None:
        if outcome > self.outcome:
            self.outcome = outcome

    def _once(self, line: str, repeat: bool) -> bool:
        if repeat:
            return True
        if line in self._said:
            return False
        self._said.add(line)
        return True

    def say(self, text: str) -> None:
        """A plain line.  Never deduplicated."""
        with self._lock:
            self._write("say", text)

    def note(self, text: str, *, repeat: bool = False) -> None:
        """``Note: text``: never counted.  A sentence is said once per command unless *repeat*."""
        with self._lock:
            if self._once(f"Note: {text}", repeat):
                self._write("note", f"Note: {text}")

    def warn(self, text: str, *, repeat: bool = False) -> None:
        """``Warning: text``: counted (``--exit-warnings``) and kept for the ``--json`` document."""
        with self._lock:
            line = f"Warning: {text}"
            if self._once(line, repeat):
                self._write("warn", line)
                self.warnings.append(line[:WARNING_LIMIT])
            self._raise(Outcome.WARNED)

    def error(self, text: str, *, prefix: bool = True) -> None:
        """``Error: text``, and the command failed.

        Every message opens with a level word and the level is the instruction (AUTOMATION.md): 22 sites passed ``prefix=False`` and printed no word at all, which 0.10.24 had said
        (round 11, regression audit F4).  *prefix* is kept for the callers that name it and no longer drops the word; a text that already opens with one is left as it is."""
        with self._lock:
            line = text if text.startswith(("Error:", "Warning:", "Note:", "Notice:", "Hint:")) else f"Error: {text}"
            self._write("error", line)
            self.errors.append(line)
            self._raise(Outcome.FAILED)

    def verdict(self, text: str, ok: bool) -> None:
        """A line of the answer (``[ ok ] ...`` or ``[FAIL] ...``); a verdict that is not ok makes the answer "no"."""
        with self._lock:
            self._write("verdict", f"{'[ ok ]' if ok else '[FAIL]'} {text}")
            if not ok:
                self._raise(Outcome.NO)

    def partial(self, text: str, *, said: bool = False) -> None:
        """Something was left undone: said as a Note (unless *said*: the text is already in a summary line), and the answer is "no"."""
        with self._lock:
            if not said and self._once(f"Note: {text}", False):
                self._write("partial", f"Note: {text}")
            self._raise(Outcome.NO)

    def no(self) -> None:
        """The answer is "no" and everything about it is already said (a declined question, work left undone that a summary line names)."""
        with self._lock:
            self._raise(Outcome.NO)

    def left_out(self) -> None:
        with self._lock:
            self._raise(Outcome.LEFT_OUT)

    def stopped_by_signal(self, code: int) -> None:
        with self._lock:
            self.signal_code = code
            self._raise(Outcome.SIGNAL)

    def fact(self, key: str, value: Any) -> None:
        with self._lock:
            self.facts[key] = value

    def routed(self, text: str, *, plain: str = "say") -> None:
        """A line from a module that prints for itself (``upgrade``'s progress), put where its words say: ``Warning:`` and ``Error:`` are counted and go to the
        stream of their level, ``Note:`` to the notes, and any other line to *plain* (``say`` is the answer on stdout; ``note`` keeps progress on stderr).  Round 10, R10-9."""
        with self._lock:
            head = text.lstrip()
            level = "warn" if head.startswith("Warning:") else "error" if head.startswith("Error:") else "note" if head.startswith("Note:") else plain
            source = self._routes[level]
            if level not in ("warn", "error"):
                self._close_headlines(source)          # a progress line is not the rest of the warning before it (round 10 review, F7)
            self.observe(text, source=source)
            self._write(level, text, own=False)

    def child_line(self, line: str) -> None:
        """A line that arrives from a child process or a module that prints for itself: passed through as it is, and counted by its prefix."""
        with self._lock:
            self.observe(line, source=self._routes["say"])
            self._write("say", line, own=False)          # the child's line may continue its own headline

    def observe(self, line: str, *, source: str = "out") -> None:
        """Count a line that is already on its way out on stream *source*, by its prefix; nothing is written.

        ``Warning:`` and ``Error:`` are printed from many places, some after a blank line and some wrapped over several lines that
        list paths: a headline absorbs the following lines **of the same stream** until a blank one (capped), and a new headline ends
        the one before it, blank line or not (git's own stderr is not read, so an ``Error:`` could be glued to a ``Warning:``; review
        c305b0a, fable-S4-5).  A warning said twice is kept once.
        """
        with self._lock:
            stripped = line.strip()
            if stripped.startswith(_LEVELS):
                self._close_headlines(source)
            if source in self._open:
                if stripped and len(self.warnings[self._warning_of[source]]) < WARNING_LIMIT:
                    self.warnings[self._warning_of[source]] += " " + stripped
                    return
                self._open.discard(source)
            if source in self._open_error:
                # An error is wrapped the same way, and ``error`` carrying only its headline loses exactly the part a scheduler would act on (REVIEW.iq3_s E4).
                if stripped and len(self.errors[self._error_of[source]]) < WARNING_LIMIT:
                    self.errors[self._error_of[source]] += " " + stripped
                    return
                self._open_error.discard(source)
            if stripped.startswith("Warning:"):
                if stripped not in self._said:
                    self._said.add(stripped)
                    self.warnings.append(stripped[:WARNING_LIMIT])          # a headline is capped as ``warn`` caps it (round 10, R10-8)
                    self._warning_of[source] = len(self.warnings) - 1
                    self._open.add(source)
                self._raise(Outcome.WARNED)
            elif stripped.startswith("Error:"):
                self.errors.append(stripped[:WARNING_LIMIT])
                self._error_of[source] = len(self.errors) - 1
                self._open_error.add(source)
                self._raise(Outcome.FAILED)

    # -- the end --------------------------------------------------------------------------

    def exit_code(self) -> int:
        """The one place an outcome becomes an exit code."""
        outcome = self.outcome
        if outcome is Outcome.OK:
            return 0
        if outcome is Outcome.WARNED:
            return 3 if self.exit_warnings else 0
        if outcome in (Outcome.NO, Outcome.FAILED):
            return 1
        if outcome is Outcome.USAGE:
            return 2
        if outcome is Outcome.LEFT_OUT:
            return 3
        return self.signal_code

    def finish(self) -> int:
        return self.exit_code()

    def usage(self, problem: Usage) -> int:
        """Say a usage problem and end: the message as an ``Error:`` (the usage line after it, if there is one), exit code 2."""
        with self._lock:
            if str(problem):
                self._write("error", f"Error: {problem}")
            if problem.usage_line:
                self._write("error", f"Usage: {problem.usage_line}")
            self._raise(Outcome.USAGE)
        return self.exit_code()


_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _discard(stream: TextIO) -> None:
    """Point a stream whose reader is gone at the null device, so that what is still buffered for it is not an error at exit."""
    try:
        null = os.open(os.devnull, os.O_WRONLY)
        os.dup2(null, stream.fileno())
        os.close(null)
    except (OSError, ValueError, AttributeError):
        pass          # a stream with no file behind it (a test's buffer): nothing is left to flush


class _ReaderMayLeave:
    """``sys.stderr`` for a command: a reader that closed the pipe (``2>&1 | head -1``) does not end the command at the next progress line,
    whichever module writes it (W189 covered only the report's own lines)."""

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)

    def write(self, text: str) -> int:
        return int(self._quietly(lambda: self._stream.write(text), len(text)))

    def flush(self) -> None:
        self._quietly(self._stream.flush, None)

    def _quietly(self, act: "Callable[[], Any]", otherwise: Any) -> Any:
        try:
            return act()
        except OSError as exc:
            if not _reader_left(exc):
                raise
            _discard(self._stream)
            return otherwise


def _reader_left(exc: OSError) -> bool:
    return isinstance(exc, BrokenPipeError) or exc.errno in (errno.EPIPE, errno.EINVAL, errno.EBADF)          # Windows says EINVAL; a closed descriptor (2>&-) says EBADF (round 10, R10-10)


@contextmanager
def stderr_may_close() -> "Iterator[None]":
    """For a command's entry point: every write to stderr inside survives a closed pipe, and a missing stdout (``>&-``, pythonw, a service: Python starts with ``None``) is a place the words go
    nowhere and the run goes on (round 12, P2-10 for ``git-remote-seafile``, P5-8 for ``sfblob`` and ``git seafile-snapshot``: one place for every entry point)."""
    real = sys.stderr
    real_out = sys.stdout
    if real_out is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115 - closed below
    try:
        with still.watching(real) as screen:
            sys.stderr = cast(TextIO, _ReaderMayLeave(screen if screen is not None else io.StringIO()))          # no stderr at all (pythonw, a service): the words go nowhere, the run goes on
            yield
    finally:
        if real_out is None:
            sys.stdout.close()
            sys.stdout = real_out
        sys.stderr = real


def local_failure(exc: OSError) -> str:
    """What to tell a person about an ``OSError`` nobody turned into words: the disk is full, a file is held, or (requests' errors are of this kind too) the connection failed.

    A full disk ended `upgrade`, `repair` and `restore` in a Python traceback (W624).  Every entry point asks here, so that a file operation added tomorrow is told too."""
    import requests          # not at the top: every command would pay for it

    from .git_util import GitNotFound

    if isinstance(exc, GitNotFound):          # it says all of it
        return str(exc)
    again = "then run the same command again"
    if exc.filename is None and _reader_left(exc) and not isinstance(exc, requests.RequestException):          # our output (`| head`) or a git that ended, not the network
        return f"the program that reads this command's output, or one that it started, ended too soon, or a drive refused a write: {shown(str(exc))}. Let it run to its end, {again}"
    if isinstance(exc, (requests.RequestException, ConnectionError, TimeoutError)):
        return f"the connection failed: {shown(str(exc))}. Check your network connection, {again}"
    if exc.errno in (errno.ENOSPC, errno.EFBIG, getattr(errno, "EDQUOT", None)):
        return f"this computer's disk is full, or a file is too large for it: {shown(str(exc))}. Free some space (temporary files are made where TMPDIR says, TEMP on Windows), {again}"
    return f"a file or folder on this computer could not be used: {shown(str(exc))}. Close the program that holds it, or check that you may write there, {again}"


def shown(text: str) -> str:
    """*text* with control characters escaped (a stored name or a server's words may carry them)."""
    return _CONTROLS.sub(lambda m: f"\\x{ord(m.group()):02x}", text)


__all__ = ["CommandReport", "Out", "Outcome", "Usage", "local_failure", "shown", "DEFAULT_ROUTES", "WARNING_LIMIT"]
