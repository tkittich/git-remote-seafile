"""W565: a command at a terminal says that it still works, and what it waits for; into a pipe, at a prompt or after ``-q`` it says nothing."""
from __future__ import annotations

import io
import pathlib
import subprocess
import sys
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
        for name, value in (("AT", (0.2, 0.6)), ("THEN", 0.4), ("_LOOK", 0.02)):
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
            time.sleep(1.2)

    def test_a_server_that_does_not_answer_is_said_and_said_again(self) -> None:
        said = self.said(self.slow_request)
        self.assertGreaterEqual(said.count("Note: still working: the server has not answered for "), 2, said)

    def test_nothing_is_said_into_a_pipe_or_after_q(self) -> None:
        self.assertEqual(self.said(self.slow_request, io.StringIO()), "")

        def quiet() -> None:
            still.hush(True)
            self.slow_request()
        self.assertEqual(self.said(quiet), "")

    def test_nothing_is_said_at_a_prompt(self) -> None:
        self.assertEqual(self.said(lambda: time.sleep(0.6)), "")

    def test_output_starts_the_wait_again(self) -> None:
        def talks() -> None:
            with still.request():
                for _ in range(12):
                    sys.stderr.write("x\n")
                    time.sleep(0.05)
        self.assertEqual(self.said(talks), "x\n" * 12)

    def test_many_quick_requests_are_counted(self) -> None:
        def busy() -> None:
            end = time.monotonic() + 0.8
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
