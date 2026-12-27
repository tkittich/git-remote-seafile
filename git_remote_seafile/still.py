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
#: How long after the last request or child process the command still counts as at work: it does a little of its own between two.
LATELY = 2.0
SLOW_DOWN = "the server asked this client to slow down, and it waits"

_lock = threading.Lock()
_under_way: "dict[object, tuple[float, Callable[[float], str]]]" = {}
_of_all: "list[Callable[[], str]]" = []          # what a run of many files at once says of the whole
_last_work = 0.0
_answered = 0
_last_output = time.monotonic()
_hushed = False
_watched = False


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
    global _last_work
    key = object()
    with _lock:
        _last_work = time.monotonic()
        _under_way[key] = (_last_work, words)
    try:
        yield
    finally:
        with _lock:
            _last_work = time.monotonic()
            del _under_way[key]


@contextmanager
def many(words: "Callable[[], str]") -> "Iterator[None]":
    """While the block runs, *words* says how far a run of many files is; what one of them waits for is said after it."""
    with _lock:
        _of_all.append(words)
    try:
        yield
    finally:
        with _lock:
            _of_all.remove(words)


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
        return f"one request to the server has taken {seconds:.0f} s so far"          # an upload, a slow answer or none: which one is not known here

    with doing(words):
        yield
    with _lock:
        _answered += 1


def pause(seconds: float, why: str) -> None:
    """Sleep between two requests; a person is told *why* when it adds up."""
    with doing(lambda _so_far: why):
        time.sleep(seconds)


def line() -> str:
    """What to say now; ``""`` when nothing is under way and nothing was lately."""
    now = time.monotonic()
    with _lock:
        said = [words() for words in _of_all]
        if _under_way:
            started, one = min(_under_way.values(), key=lambda item: item[0])          # the one that has taken longest
            said.append(one(now - started))
        elif not said and _answered and now - _last_work < LATELY:
            said.append(f"{_answered} requests to the server so far")
    return f"Note: still working: {'; '.join(said)}.\n" if said else ""


def _due(said: int) -> float:
    return AT[said] if said < len(AT) else AT[-1] + THEN * (said - len(AT) + 1)


def _watch(stream: TextIO, ended: threading.Event) -> None:
    said, since, last = 0, _last_output, _last_output
    while not ended.wait(_LOOK):
        now = time.monotonic()
        if _last_output != last:
            said, since, last = 0, _last_output, _last_output
        text = line()
        if not text and now - _last_work >= AT[0]:          # a person thinks at a prompt: that is no silence of the command
            said, since = 0, now
        if text and not _hushed and now - since >= _due(said):
            while _due(said) <= now - since:          # one line, whatever was missed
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

    def flush(self) -> None:
        spoke()          # ``input`` writes its question past this object, and flushes this one first
        self._stream.flush()


class OnTheScreen:
    """Where a file is shown on a terminal: from its first byte on, no line of ours is printed into it."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream

    def write(self, data: bytes) -> int:
        hush(True)
        return int(self._stream.write(data))


def _is_terminal(stream: "TextIO | None") -> bool:
    try:
        return stream is not None and stream.isatty()
    except (OSError, ValueError, AttributeError):
        return False


@contextmanager
def watching(stderr: "TextIO | None") -> "Iterator[TextIO | None]":
    """Watch the command that runs in this block; gives the stream to use as its stderr.  Nothing at all when *stderr* is no terminal, or when
    a command runs inside another one's watch (the snapshot tool, run through the helper's own): the two took each other's lines for output."""
    global _watched
    if stderr is None or _watched or not _is_terminal(stderr):
        yield stderr
        return
    _watched = True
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
        _watched = False
        ended.set()
        watch.join(5.0)
        if sys.stdout is seen_out:
            sys.stdout = real_out
