"""A child process, and what it started: the time limit, Ctrl-C and a pipe that stays open (W499)."""

import os
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

from git_remote_seafile import children, git_util
from git_remote_seafile.snapshot import common, gitrun

#: a child that starts one of its own, which holds the pipes and writes its file when it is not stopped in time
_LEAVES_ONE = ("import subprocess, sys\n"
               "code = 'import sys, time; time.sleep(float(sys.argv[2])); open(sys.argv[1], \"w\").close()'\n"
               "p = subprocess.Popen([sys.executable, '-c', code, sys.argv[1], sys.argv[2]])\n"
               "print('said', flush=True)\n"
               "if sys.argv[3] == 'wait': p.wait()\n")


class AChildAndWhatItStarted(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.mark = Path(folder.name) / "still-there"

    def command(self, seconds, how, mark=None):
        return [sys.executable, "-c", _LEAVES_ONE, str(mark or self.mark), str(seconds), how]

    def assertStopped(self, started, seconds):
        self.assertLess(time.monotonic() - started, seconds, "it waited for what the child had started")
        time.sleep(max(0.0, seconds + 1.5 - (time.monotonic() - started)))
        self.assertFalse(self.mark.exists(), "what the child had started went on")

    def test_a_time_limit_ends_both(self):
        for run in (lambda c: children.run(c, timeout=2, capture_output=True), lambda c: git_util._communicate(c, None, 2)):
            started = time.monotonic()
            with unittest.mock.patch.object(children, "GRACE", 1.0), self.assertRaises(subprocess.TimeoutExpired):
                run(self.command(7, "wait"))
            self.assertStopped(started, 7)

    def test_the_snapshot_tool_s_time_limit_ends_both(self):
        started = time.monotonic()
        with unittest.mock.patch.object(gitrun, "git_timeout", lambda: 2.0), unittest.mock.patch.object(children, "GRACE", 1.0), \
                self.assertRaisesRegex(common.SnapshotError, "did not finish within 2s"):
            gitrun._run(self.command(7, "wait"), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertStopped(started, 7)

    def interrupted(self, times, run, grace=1.0):
        """Run it with that many Ctrl-Cs, each during a wait."""
        real, pressed = children.Child._join, []

        def join(child, until):
            if len(pressed) < times and time.monotonic() - started > 1.0:          # the child has started its own by now
                pressed.append(True)
                raise KeyboardInterrupt
            return real(child, min(until, time.monotonic() + 0.2))

        started = time.monotonic()
        with unittest.mock.patch.object(children, "GRACE", grace), unittest.mock.patch.object(children.Child, "_join", join), self.assertRaises(KeyboardInterrupt):
            run()
        self.assertEqual(len(pressed), times)
        return started

    def ctrl_c_ends_both(self, **how):
        started = self.interrupted(1, lambda: gitrun._run(self.command(9, "wait"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, **how), grace=2.0)
        self.assertStopped(started, 9)

    def test_ctrl_c_ends_both(self):
        self.ctrl_c_ends_both()

    def test_ctrl_c_ends_both_with_a_status_line(self):
        self.ctrl_c_ends_both(status="working")

    def test_ctrl_c_ends_both_with_live_output(self):
        self.ctrl_c_ends_both(live_stderr=True)

    @unittest.skipIf(os.name == "nt", "on Windows nothing is killed once the child itself has ended")
    def test_what_the_child_started_has_time_to_tidy_up(self):
        """It was killed as soon as git itself had ended: its lock stayed, and an entry of the log above a gap would have."""
        helper = ("import os, signal, sys, time\n"
                  "def tidy(*_):\n    raise SystemExit(1)\n"
                  "if sys.argv[2] == 'asked': signal.signal(signal.SIGTERM, tidy)\n"
                  "open(sys.argv[1], 'w').close()\n"
                  "try:\n    sys.stdin.read() if sys.argv[2] == 'eof' else time.sleep(60)\nfinally:\n    time.sleep(1.5); os.unlink(sys.argv[1])\n")
        starts = "import subprocess, sys\np = subprocess.Popen([sys.executable, '-c', *sys.argv[1:]], stdin=subprocess.PIPE)\np.wait()\n"
        for how in ("eof", "asked"):
            with self.subTest(how=how):
                mark = self.mark.with_name(how)
                with unittest.mock.patch.object(children, "GRACE", 3.0), self.assertRaises(subprocess.TimeoutExpired):
                    children.run([sys.executable, "-c", starts, helper, str(mark), how], timeout=2, capture_output=True)
                self.assertFalse(mark.exists())

    def test_a_second_ctrl_c_ends_both_at_once(self):
        """It skipped the kill, and the child went on alone."""
        started = self.interrupted(2, lambda: children.run(self.command(8, "wait"), capture_output=True), grace=30.0)
        self.assertStopped(started, 8)

    def test_a_child_that_has_ended_is_not_waited_for_because_another_process_holds_the_pipe(self):
        """The live answer was empty with exit 0; the others waited, and a limit then called a finished git stalled."""
        for how in ({}, {"status": "working", "stall_limit": 6}, {"live_stderr": True}):
            with self.subTest(how=how):
                started = time.monotonic()
                with unittest.mock.patch.object(gitrun, "STATUS_INTERVAL", 1):
                    done = gitrun._run(self.command(20, "leave"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, **how)
                self.assertEqual((done.returncode, done.stdout.split()), (0, [b"said"]))
                self.assertLess(time.monotonic() - started, 12)

    @unittest.skipIf(os.name == "nt", "Windows has no way to ask a child to end")
    def test_a_stopped_child_can_tidy_up_and_say_so(self):
        """Its lock file stayed: it was never asked to end, or blocked on the pipe nobody read any more."""
        code = ("import signal, sys, time, os\n"
                "def tidy(*_):\n    sys.stdout.write('x' * 1000000); sys.stdout.flush(); os.unlink(sys.argv[1]); sys.exit(1)\n"
                "signal.signal(signal.SIGTERM, tidy); open(sys.argv[1], 'w').close()\nwhile True: time.sleep(0.1)\n")
        with self.assertRaises(subprocess.TimeoutExpired):
            children.run([sys.executable, "-c", code, str(self.mark)], timeout=2, capture_output=True)
        self.assertFalse(self.mark.exists())

    def test_each_line_is_echoed_once_and_whole(self):
        said = []
        code = "import sys, time\nfor part in (b'on', b'e\\r\\ntw', b'o\\n', b'end'):\n    sys.stderr.buffer.write(part); sys.stderr.flush(); time.sleep(0.2)\n"
        with children.Child([sys.executable, "-c", code], each_error_line=said.append, stderr=subprocess.PIPE) as child:
            self.assertTrue(child.wait(30))
        self.assertEqual((child.result().stderr, said), (b"one\r\ntwo\nend", [b"one\r\n", b"two\n", b"end"]))

    def test_it_answers_as_subprocess_does(self):
        done = children.run([sys.executable, "-c", "import sys; print(sys.stdin.read().upper()); sys.exit(3)"], input="abc", text=True, capture_output=True)
        self.assertEqual((done.returncode, done.stdout.strip(), done.stderr), (3, "ABC", ""))
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            children.run([sys.executable, "-c", "import sys; print('why', file=sys.stderr); sys.exit(2)"], check=True, capture_output=True)
        self.assertEqual(caught.exception.stderr.split(), [b"why"])


if __name__ == "__main__":
    unittest.main()
