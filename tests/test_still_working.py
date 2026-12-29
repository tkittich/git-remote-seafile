"""W565: a command at a terminal says that it still works, and what it waits for; into a pipe, at a prompt or after ``-q`` it says nothing."""
from __future__ import annotations

import io
import pathlib
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
from git_remote_seafile import children, still  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402
from git_remote_seafile.report import stderr_may_close  # noqa: E402
from e2e_harness import SeafileStub  # noqa: E402


class Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


class StillWorking(unittest.TestCase):
    def setUp(self) -> None:
        for name, value in (("AT", (0.4, 0.8)), ("THEN", 0.4), ("_LOOK", 0.02), ("LATELY", 0.5), ("_last_work", 0.0), ("_answered", 0)):
            change = patch.object(still, name, value)
            change.start()
            self.addCleanup(change.stop)
        self.addCleanup(still.hush, False)

    def said(self, act, screen: "io.StringIO | None" = None) -> str:
        screen = screen or Terminal()
        with patch.object(sys, "stderr", screen), stderr_may_close():
            act()
        return screen.getvalue()

    def slow_request(self) -> None:
        with still.request():
            time.sleep(1.5)

    def test_a_server_that_does_not_answer_is_said_and_said_again(self) -> None:
        said = self.said(self.slow_request)
        self.assertGreaterEqual(said.count("Note: still working: one request to the server has taken "), 2, said)

    def test_nothing_is_said_into_a_pipe_or_after_q(self) -> None:
        self.assertEqual(self.said(self.slow_request, io.StringIO()), "")

        def quiet() -> None:
            still.hush(True)
            self.slow_request()
        self.assertEqual(self.said(quiet), "")

    def test_nothing_is_said_at_a_prompt(self) -> None:
        self.assertEqual(self.said(lambda: time.sleep(1.0)), "")

    def test_a_long_pause_is_not_made_up_for(self) -> None:
        """A person who thought for minutes got every missed line at once with the next request."""
        def thinks_then_asks() -> None:
            time.sleep(5)
            with still.request():
                time.sleep(0.1)
        with patch.object(still, "AT", (2.0, 4.0)):          # far from both: a busy Mac slept for 0.4 s instead of 0.25
            self.assertEqual(self.said(thinks_then_asks), "")

    def test_short_requests_between_work_of_its_own_are_said(self) -> None:
        """A look seldom lands in a request of a few milliseconds: such a command was taken for one at a prompt."""
        def alternates() -> None:
            with patch.object(still, "_LOOK", 0.1):
                end = time.monotonic() + 1.5
                while time.monotonic() < end:
                    with still.request():
                        pass
                    time.sleep(0.25)
        self.assertRegex(self.said(alternates), r"still working: \d+ requests to the server so far")

    def test_a_question_starts_the_wait_again(self) -> None:
        """``input`` prints past ``sys.stdout`` and flushes it first."""
        with patch.object(sys, "stdout", Terminal()), patch.object(still, "AT", (3.0, 6.0)), patch.object(still, "LATELY", 4.0):
            def asks() -> None:
                with still.request():
                    time.sleep(1.8)
                sys.stdout.flush()
                time.sleep(1.8)
            self.assertEqual(self.said(asks), "")

    def test_many_files_and_what_one_waits_for(self) -> None:
        def uploads() -> None:
            with still.many(lambda: "3 of 40 file(s)"):
                still.pause(0.6, still.SLOW_DOWN)
        self.assertIn(f"still working: 3 of 40 file(s); {still.SLOW_DOWN}.", self.said(uploads))

    def test_a_file_on_the_screen_is_not_broken_up(self) -> None:
        shown = io.BytesIO()

        def shows() -> None:
            with still.request():
                still.OnTheScreen(shown).write(b"text")
                time.sleep(0.6)
        self.assertEqual((self.said(shows), shown.getvalue()), ("", b"text"))

    def test_lines_that_were_missed_are_one_line(self) -> None:
        def blocked() -> None:
            with still.request(), patch.object(still, "_hushed", True):
                time.sleep(1.25)
                after.append(time.monotonic())
                still.hush(False)
                time.sleep(0.15)
                after.append(time.monotonic())
        after: "list[float]" = []
        said = self.said(blocked).count("still working")
        self.assertGreaterEqual(said, 1)
        self.assertLessEqual(said, 1 + int((after[1] - after[0]) / 0.2), "several lines were missed")          # a busy Mac slept much longer than 0.15 s

    def test_a_command_inside_another_is_watched_once(self) -> None:
        """``git-remote-seafile snapshot`` runs the snapshot tool's own entry point: each watch took the other's lines for output."""
        watches: "list[int]" = []

        def nested() -> None:
            with stderr_may_close():
                watches.append(sum(thread.name == "grs-still-working" for thread in threading.enumerate()))
                self.slow_request()
        self.assertGreaterEqual(self.said(nested).count("still working"), 2)
        self.assertEqual(watches, [1])

    def test_a_wait_between_requests_is_said(self) -> None:
        self.assertIn(still.SLOW_DOWN, self.said(lambda: still.pause(0.7, still.SLOW_DOWN)))

    def test_no_wait_of_the_client_is_silent(self) -> None:
        """A pause between two requests goes through ``still.pause``; the short ones named here end before the first line is due."""
        short = {"client.py": 2, "client_files.py": 0, "client_dirs.py": 0}          # the cooldown inside a request, which is told; 0.3 s after a dropped connection
        for name, allowed in short.items():
            source = (ROOT / "git_remote_seafile" / name).read_text(encoding="utf-8")
            self.assertEqual(source.count("time.sleep("), allowed, name)

    def test_output_starts_the_wait_again(self) -> None:
        def talks() -> None:
            with still.request():
                for _ in range(12):
                    sys.stderr.write("x\n")
                    time.sleep(0.05)
        self.assertEqual(self.said(talks), "x\n" * 12)

    def test_many_quick_requests_are_counted(self) -> None:
        def busy() -> None:
            end = time.monotonic() + 1.0
            while time.monotonic() < end:
                with still.request():
                    time.sleep(0.01)
        self.assertRegex(self.said(busy), r"Note: still working: \d+ requests to the server so far\.")

    def test_a_child_that_cannot_speak_is_spoken_for(self) -> None:
        sleeps = [sys.executable, "-c", "import time; time.sleep(1)"]
        self.assertIn("has been running for", self.said(lambda: children.run(sleeps, capture_output=True)))
        self.assertEqual(self.said(lambda: children.run(sleeps, stdout=subprocess.PIPE)), "")          # its stderr is the screen: it speaks for itself

    def test_every_request_of_the_client_is_watched(self) -> None:
        """Both sessions, through a real one: a request that the watch does not see is a silent wait."""
        stub = SeafileStub()
        stub.start()
        self.addCleanup(stub.stop)
        client = SeafileClient(server_url=stub.base_url, token="t")
        for session in (client.session, client._file_session):
            with patch.object(still, "request", wraps=still.request) as seen:
                session.get(f"{stub.base_url}/api2/ping/", timeout=10)
            seen.assert_called_once()

    def test_the_helper_is_quiet_when_git_is(self) -> None:
        for asked, quiet in (("true", False), ("false", True)):
            still.hush(not quiet)
            from git_remote_seafile.helper import RemoteHelper
            helper = RemoteHelper.__new__(RemoteHelper)
            with patch.object(sys, "stdin", io.StringIO(f"option progress {asked}\n\n")), patch.object(sys, "stdout", io.StringIO()):
                helper.run()
            self.assertEqual(still._hushed, quiet)


if __name__ == "__main__":
    unittest.main()
