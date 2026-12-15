"""``climb.run_ramped``: a few server writes at a time, the count found at run time (BACKLOG 11l).  Run with ``unittest``."""

from __future__ import annotations

import threading
import time
import unittest

from git_remote_seafile.snapshot import climb


class _Gauge:
    def __init__(self, seconds: float = 0.02) -> None:
        self.seconds, self.now, self.most, self.lock = seconds, 0, 0, threading.Lock()
        self.seen: "list[int]" = []

    def work(self, item: int) -> int:
        with self.lock:
            self.now += 1
            self.most = max(self.most, self.now)
            self.seen.append(self.now)
        time.sleep(self.seconds)
        with self.lock:
            self.now -= 1
        return item * 10


class TheRamp(unittest.TestCase):
    def test_results_come_back_in_item_order_and_never_more_than_the_ceiling_run(self):
        g = _Gauge()
        self.assertEqual(climb.run_ramped(list(range(40)), g.work, ceiling=4), [i * 10 for i in range(40)])
        self.assertLessEqual(g.most, 4)
        self.assertGreater(g.most, 1)                              # work that only waits gains from more at once
        self.assertEqual(g.seen[0], 1)                             # it starts with one

    def test_a_server_that_does_one_thing_at_a_time_is_left_at_a_low_count(self):
        """The rule, fed a server whose completions come 50 ms apart however many are in flight.  (Threads and a real or a fake clock ended at 4 on a loaded macOS
        runner and 1 time in 20 here: what the ramp measures is the order its completions are seen in, which the test cannot fix.)"""
        ramp = climb._Ramp(4, False, 0.0)
        now = 0.0
        for _ in range(60):
            now += 0.05
            ramp.finished(now - 0.05 * ramp.level, 1, now)
        self.assertTrue(ramp.settled)
        self.assertEqual(ramp.level, 1, ramp.rates)

    def test_a_few_items_or_a_ceiling_of_one_run_on_the_callers_thread(self):
        me = threading.current_thread()
        for items, ceiling in (([1, 2, 3], 4), (list(range(30)), 1)):
            threads = climb.run_ramped(items, lambda _i: threading.current_thread(), ceiling=ceiling)
            self.assertEqual(set(threads), {me})

    def test_a_push_back_halves_the_count(self):
        pushed = {"n": 0}
        g = _Gauge()

        def work(item: int) -> int:
            if item == 30:
                pushed["n"] += 1
            return g.work(item)

        levels: "list[int]" = []
        climb.run_ramped(list(range(60)), work, ceiling=4, pushback=lambda: pushed["n"], levels=levels)
        self.assertLessEqual(levels[-1], 2, levels)

    def test_a_push_back_at_one_keeps_it_at_one(self):
        pushed = {"n": 0}

        def work(item: int) -> int:
            if item < 3:
                pushed["n"] += 1
            time.sleep(0.01)
            return item

        levels: "list[int]" = []
        climb.run_ramped(list(range(30)), work, ceiling=4, pushback=lambda: pushed["n"], levels=levels)
        self.assertEqual(max(levels), 1, levels)

    def test_an_error_stops_the_run_and_is_raised(self):
        done: "list[int]" = []

        def work(item: int) -> int:
            if item == 5:
                raise ValueError("boom")
            done.append(item)
            time.sleep(0.01)
            return item

        with self.assertRaises(ValueError):
            climb.run_ramped(list(range(200)), work, ceiling=4)
        self.assertLess(len(done), 50)


if __name__ == "__main__":
    unittest.main()
