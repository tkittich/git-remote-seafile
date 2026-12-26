"""The wait after a 429 is shared by the whole process, so one test's can still be pending in the next."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from git_remote_seafile import client as client_module


def no_wait_left_over(test: unittest.TestCase) -> None:
    """For a test that fakes ``time.sleep``: with an earlier test's wait pending, the client asks the clock again and again and a count of sleeps is any number (CI, 2026-12-26: 171 for 2)."""
    patcher = patch.object(client_module, "_COOLDOWN_UNTIL", 0.0)
    patcher.start()
    test.addCleanup(patcher.stop)
