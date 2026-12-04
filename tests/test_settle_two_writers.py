"""Two uploaders repair one damaged object at once, listings fresh: an object must end under its name, whatever the order of their requests (LFS and payload settle).."""
from __future__ import annotations

import pathlib
import sys
import threading
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tests"))

import seafile_snapshot as snap  # noqa: E402
from test_settle_parity import DIR, NAME, SIZE, _Server  # noqa: E402

from git_remote_seafile.lfs import LFSTransferAgent  # noqa: E402


class _Turn:
    """The requests of two threads, in a fixed order; after the order ends, as they come."""

    def __init__(self, order: str) -> None:
        self.order, self.at, self.cv = order, 0, threading.Condition()
        self.done: "set[str]" = set()

    def go(self, me: str, request):
        with self.cv:
            while self.at < len(self.order) and self.order[self.at] != me and self.order[self.at] not in self.done:
                self.cv.wait(5)
            result = request()
            self.at += 1
            self.cv.notify_all()
            return result


class _View:
    def __init__(self, server: _Server, me: str, turn: _Turn) -> None:
        self.server, self.me, self.turn = server, me, turn

    def list_dir(self, repo, path):
        return self.turn.go(self.me, lambda: self.server.list_dir(repo, path))

    def delete_entry(self, repo, path):
        return self.turn.go(self.me, lambda: self.server.delete_entry(repo, path))

    def rename_entry(self, repo, path, new):
        return self.turn.go(self.me, lambda: self.server.rename_entry(repo, path, new))


class TwoWritersOfOneDamagedObject(unittest.TestCase):
    def run_order(self, order: str) -> "dict[str, int]":
        server = _Server({NAME: 9, f"{NAME} (1)": SIZE, f"{NAME} (2)": SIZE})
        turn = _Turn(order)

        def writer(me: str, ours: str) -> None:
            agent = LFSTransferAgent(_View(server, me, turn), "rid", "/r")
            try:
                agent._settle_object_name(DIR, NAME, SIZE, ours)
            finally:
                agent._temp_dir.cleanup()
                with turn.cv:
                    turn.done.add(me)
                    turn.cv.notify_all()

        threads = [threading.Thread(target=writer, args=("A", f"{NAME} (1)")), threading.Thread(target=writer, args=("B", f"{NAME} (2)"))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        return server.files

    def test_the_order_that_lost_it(self):
        self.assertEqual(self.run_order("ABABAAABB").get(NAME), SIZE)

    def test_every_order_of_the_first_eight_requests(self):
        for n in range(256):
            order = "".join("AB"[(n >> i) & 1] for i in range(8))
            with self.subTest(order=order):
                self.assertEqual(self.run_order(order).get(NAME), SIZE)


class _Landing(_Server):
    """Says where a rename landed, as the real client does."""

    def rename_entry_result(self, repo, path, new):
        before = set(self.files)
        if not self.rename_entry(repo, path, new):
            return 404, None
        return 200, next(iter(set(self.files) - before))


class _LandingView(_View):
    def rename_entry_result(self, repo, path, new):
        return self.turn.go(self.me, lambda: self.server.rename_entry_result(repo, path, new))


class TwoWritersOfOneDamagedPayloadObject(unittest.TestCase):
    def test_every_order_of_the_first_ten_requests(self):
        for n in range(1024):
            order = "".join("AB"[(n >> i) & 1] for i in range(10))
            server, turn = _Landing({NAME: 9, "tA": SIZE, "tB": SIZE}), _Turn(order)

            def writer(me: str, server: "_Landing" = server, turn: _Turn = turn) -> None:
                try:
                    snap._commit_object(_LandingView(server, me, turn), "rid", DIR, "t" + me, NAME, SIZE)
                finally:
                    with turn.cv:
                        turn.done.add(me)
                        turn.cv.notify_all()

            threads = [threading.Thread(target=writer, args=(me,)) for me in "AB"]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
            with self.subTest(order=order):
                self.assertEqual(server.files.get(NAME), SIZE)


class ASuccessThatNamesNoLanding(unittest.TestCase):
    def test_the_payload_reports_it_and_deletes_nothing(self):
        server = _Landing({NAME: 9, f"{NAME} (1)": SIZE, "t": SIZE})
        server.rename_entry_result = lambda repo, path, new: (200, None)          # type: ignore[method-assign]
        self.assertFalse(snap._commit_object(server, "rid", DIR, "t", NAME, SIZE))
        self.assertEqual(server.deleted, [])


if __name__ == "__main__":
    unittest.main()
