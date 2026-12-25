"""What a long ``put`` says while it runs: a command that prints nothing for an hour looks hung and gets killed, and a killed upload starts again."""

from __future__ import annotations

import threading
import time
from typing import Callable


FIRST = 3.0          # seconds before a put's first line
EVERY = 5.0          # and between lines


class Heartbeat:
    """What a long ``put`` of the store is doing.  ``set(text)`` names the step; while the block runs, a thread passes the newest text to *emit* with the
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
