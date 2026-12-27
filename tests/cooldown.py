"""The wait after a 429 is shared by the whole process, so one test's can still be pending in the next."""

from __future__ import annotations

import sys
import time
import unittest
from contextlib import contextmanager
from typing import Callable, Iterator
from unittest.mock import patch

from git_remote_seafile import client as client_module


def no_wait_left_over(test: unittest.TestCase) -> None:
    """For a test that fakes ``time.sleep``: with an earlier test's wait pending, the client asks the clock again and again and a count of sleeps is any number."""
    patcher = patch.object(client_module, "_COOLDOWN_UNTIL", 0.0)
    patcher.start()
    test.addCleanup(patcher.stop)


@contextmanager
def faked_sleep(then: "Callable[[float], None] | None" = None) -> "Iterator[list[float]]":
    """No sleep of ours takes time; gives the list of what was asked for (*then* is called with each).

    ``time.sleep`` is one function for the whole process, and on Linux and macOS ``subprocess`` waits for a child with a time limit by calling it in a loop.  Faked for that too,
    the loop spins, and a test that counts sleeps counts git's as well (CI: 171 for 2, 187 for 2; never on Windows): that one sleeps for real and is not in the list."""
    real, slept = time.sleep, []          # type: ignore[var-annotated]

    def fake(seconds: float) -> None:
        if sys._getframe(1).f_globals.get("__name__") == "subprocess":
            real(seconds)
            return
        slept.append(seconds)
        if then is not None:
            then(seconds)

    with patch("time.sleep", fake):
        yield slept
