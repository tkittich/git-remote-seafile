"""Tells a person at a terminal that a command which has printed nothing for a while still works, and what it waits for (W565).

A server that stops answering costs four tries of 30 seconds, and a slow one can take a minute over the requests of one push: without a word
either looks like a command that hangs.  Three shared places say what goes on: every request (``client._Session``), every child process whose
output is kept from the screen (``children.Child``) and every body that is read in pieces.  ``report.stderr_may_close``, which every command
runs in, starts the watch.  Nothing is said into a pipe or a log, at a prompt (nothing is under way there), or after ``git push -q``.
"""
from __future__ import annotations

import sys
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator, TextIO

#: Seconds without output after which a line is printed; after the last one, one line each ``THEN`` seconds.
AT = (5.0, 15.0, 30.0, 60.0)
THEN = 60.0
_LOOK = 0.5

_lock = threading.Lock()
_under_way: "dict[object, tuple[float, Callable[[float], str]]]" = {}
_answered = 0
_last_output = time.monotonic()
_hushed = False


def hush(quiet: bool) -> None:
    """git was asked to be quiet (``-q``), or not."""
    global _hushed
    _hushed = quiet


def spoke() -> None:
    """Something was printed on the person's screen."""
    global _last_output
    _last_output = time.monotonic()


@contextmanager
def doing(words: "Callable[[float], str]") -> "Iterator[None]":
    """While the block runs, *words* (given its seconds so far) says what the command waits for."""
    key = object()
    with _lock:
        _under_way[key] = (time.monotonic(), words)
    try:
        yield
    finally:
        with _lock:
            del _under_way[key]


@contextmanager
def request(body: Any = None) -> "Iterator[None]":
    """One request to the server, its answer included."""
    global _answered

    def words(seconds: float) -> str:
        total, sent = getattr(body, "total_len", 0), getattr(body, "_pos", 0)
        if 0 < sent < total:
            return f"sending to the server, {sent / 1048576:.1f} of {total / 1048576:.1f} MiB so far"
        if seconds < AT[0]:
            return f"{_answered} requests to the server so far"
        return f"the server has not answered for {seconds:.0f} s"

    with doing(words):
        yield
    with _lock:
        _answered += 1


def line() -> str:
    """What to say now; ``""`` when nothing is under way."""
    with _lock:
        if not _under_way:
            return ""
        started, words = min(_under_way.values(), key=lambda item: item[0])          # the one that has taken longest
    return f"Note: still working: {words(time.monotonic() - started)}.\n"


def _watch(stream: TextIO, ended: threading.Event) -> None:
    said, since = 0, _last_output
    while not ended.wait(_LOOK):
        if _last_output != since:
            said, since = 0, _last_output
        due = AT[said] if said < len(AT) else AT[-1] + THEN * (said - len(AT) + 1)
        if _hushed or time.monotonic() - since < due:
            continue
        text = line()
        if text:
            said += 1
            try:
                stream.write(text)
                stream.flush()
            except (OSError, ValueError):          # the terminal is gone: the command itself goes on
                return


class Seen:
    """A stream of the terminal that notes when something is printed on it."""

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)

    def write(self, text: str) -> int:
        spoke()
        return self._stream.write(text)


def _is_terminal(stream: "TextIO | None") -> bool:
    try:
        return stream is not None and stream.isatty()
    except (OSError, ValueError, AttributeError):
        return False


@contextmanager
def watching(stderr: "TextIO | None") -> "Iterator[TextIO | None]":
    """Watch the command that runs in this block; gives the stream to use as its stderr.  Nothing at all when *stderr* is no terminal."""
    if stderr is None or not _is_terminal(stderr):
        yield stderr
        return
    real_out = sys.stdout
    seen_out: Any = Seen(real_out)
    if _is_terminal(real_out):
        sys.stdout = seen_out
    spoke()
    hush(False)
    ended = threading.Event()
    watch = threading.Thread(target=_watch, args=(stderr, ended), name="grs-still-working", daemon=True)
    watch.start()
    seen: Any = Seen(stderr)
    try:
        yield seen
    finally:
        ended.set()
        watch.join(5.0)
        if sys.stdout is seen_out:
            sys.stdout = real_out
