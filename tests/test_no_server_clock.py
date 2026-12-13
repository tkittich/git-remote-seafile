"""A server that sends no ``Date`` header: this machine's clock alone decides no delete (M2 of the 0.10 commit check)."""

from __future__ import annotations

import time
import unittest

from git_remote_seafile import gc2


class Unmeasured:
    server_time_measured = False

    def get_server_time(self) -> float:
        return time.time() + 40 * 86400          # this machine's clock, forty days ahead


class NoDateHeader(unittest.TestCase):
    def test_nothing_is_old_enough_to_delete_and_it_is_said(self):
        report = gc2.Report()
        clocks = gc2._Clocks.read(Unmeasured(), None)
        self.assertFalse(gc2._old_enough(None, "repo", "/r", report, clocks, 1, time.time() - 400 * 86400, 30 * 86400, "a list"))
        self.assertIn("no Date header", " ".join(report.waiting or []))


if __name__ == "__main__":
    unittest.main()
