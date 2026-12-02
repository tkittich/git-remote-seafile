"""A progress line on standard error for a long transfer (round 5: all four reviewers asked for it).

The tool exists for objects of tens of gigabytes; a command that prints nothing for an hour looks hung and gets
killed, and a killed upload starts again.  The line is drawn only when standard error is a terminal (a pipe, a log
and an agent's capture stay clean) and never with ``--quiet``; standard output is never touched.  The words are the
snapshot tool's own (``payload_upload._progress_line``), so every long phase of every command reads the same.
"""

from __future__ import annotations

import sys
import threading
import time
from typing import IO, Callable


class Progress:
    """Called as ``progress(done, total)`` by the transfer; redraws at most a few times a second."""

    def __init__(self, verb: str, stream: "IO[str] | None" = None, *, enabled: "bool | None" = None,
                 interval: float = 0.25, clock=time.monotonic) -> None:
        self.verb = verb                    # "uploaded", "downloaded"
        self.stream = stream if stream is not None else sys.stderr
        isatty = getattr(self.stream, "isatty", lambda: False)
        self.enabled = bool(isatty()) if enabled is None else enabled
        self.interval = interval
        self._clock = clock
        self._start = clock()
        self._last = -interval
        self._drawn = False

    def __call__(self, done: int, total: int) -> None:
        if not self.enabled:
            return
        now = self._clock()
        if done < total and now - self._last < self.interval:
            return
        self._last = now
        self._drawn = True
        self.stream.write("\r" + self.line(done, total, now - self._start))
        self.stream.flush()

    def line(self, done: int, total: int, elapsed: float) -> str:
        from ..snapshot.payload_upload import _progress_line
        return _progress_line(done, total, elapsed, self.verb) + "   "

    def finish(self) -> None:
        """Wipe the line, so the answer that follows starts clean."""
        if self.enabled and self._drawn:
            self.stream.write("\r" + " " * 79 + "\r")
            self.stream.flush()
        self._drawn = False


FIRST = 3.0          # seconds before a put's first line
EVERY = 5.0          # and between lines


class Heartbeat:
    """What a long ``put`` of the store is doing (round 32: minutes of an empty terminal).  ``set(text)`` names the step; while the block runs, a thread passes the newest text to *emit* with the
    seconds since the start.  A command that ends within ``FIRST`` seconds prints nothing."""

    def __init__(self, emit: "Callable[[str], None]") -> None:
        self._emit = emit
        self._text = ""
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._run, name="grs-progress", daemon=True)
        self._started = 0.0

    def set(self, text: str) -> None:
        self._text = text                       # one reference store: safe from any thread

    def __enter__(self) -> "Heartbeat":
        self._started = time.monotonic()
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._done.set()
        self._thread.join()

    def _run(self) -> None:
        wait = FIRST
        while not self._done.wait(wait):
            wait = EVERY
            if self._text:
                self._emit(f"put: {self._text} ({int(time.monotonic() - self._started)} s)")
