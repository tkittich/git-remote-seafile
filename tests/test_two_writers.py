"""Two people at once: the fixed points of what ``two_writer_sweep.py`` (which runs a whole command between each two requests of another) has found."""

from __future__ import annotations

import contextlib
import copy
import io
import os
import pathlib
import sys
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch
from urllib.parse import unquote

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git  # noqa: E402

from git_remote_seafile import lists2, remote2, repolog  # noqa: E402
from git_remote_seafile.client import SeafileAPIError, SeafileClient  # noqa: E402
from git_remote_seafile.helper import RemoteHelper  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
REPO, URL = "/two", "seafile://testlib/two"
_READ_HEAD = repolog.read_head


class _Two(unittest.TestCase):
    """One repository with branches ``main`` and ``other`` (one commit more), made once and put back before each test."""

    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls.addClassCleanup(cls.stub.stop)
        tmp = tempfile.TemporaryDirectory(prefix="grs-two-")
        cls.addClassCleanup(tmp.cleanup)
        cls.work = pathlib.Path(tmp.name)
        cls.env = make_helper_env(cls.work / "bin", cls.stub.base_url, REPO_ROOT)
        cls.client = SeafileClient(server_url=cls.stub.base_url, token="e2e-token")
        cls.rid = cls.client.get_repo_id("testlib")
        cls.src = init_repo(cls.work / "src", cls.env)
        commit_file(cls.src, "a.txt", "one\n", "first", cls.env)
        cls.git("remote", "add", "origin", URL)
        cls.git("push", "-q", "origin", "main")
        cls.git("checkout", "-q", "-b", "other")
        commit_file(cls.src, "b.txt", "two\n", "second", cls.env)
        cls.git("push", "-q", "origin", "other")
        cls.git("checkout", "-q", "-b", "mine", "main")
        commit_file(cls.src, "c.txt", "mine\n", "mine", cls.env)
        cls.shas = {name: cls.git("rev-parse", name).stdout.strip() for name in ("main", "other", "mine")}
        cls.kept = cls.stub.snapshot()

    def setUp(self):
        self.stub.reset()
        for name in ("files", "dirs", "mtimes", "birth"):
            held = getattr(self.stub, name)
            held.update(copy.deepcopy(self.kept[name]))
        self.files = self.stub.files[self.rid]
        (self.src / ".git" / remote2._SEEN_FILE).unlink(missing_ok=True)          # the clone would refuse a repository that went back

    @classmethod
    def git(cls, *args, check=True):
        return run_git(list(args), cls.src, cls.env, check=check)

    def head(self) -> repolog.Head:
        found = repolog.read_head(self.client, self.rid, REPO)
        assert found is not None
        return found

    def someone_sets(self, ref: str, to: "str | None") -> None:
        """Another person's push of a commit the repository holds, or their delete."""
        def change(state):
            refs = {n: v for n, v in state.refs.items() if n != ref}
            return replace(state, refs={**refs, ref: to} if to else refs)
        repolog.commit(self.client, self.rid, REPO, change)

    def at_request(self, contains: str, nth: int, what) -> "list[int]":
        """Run *what* before the *nth* read whose path contains *contains*; the list is empty until it has run."""
        seen: "list[int]" = []
        fired: "list[int]" = []

        def reached(path: str) -> bool:
            if contains in unquote(path) and not fired:
                seen.append(1)
            return len(seen) == nth and not fired

        def fire() -> None:
            fired.append(1)
            what()

        self.stub.get_hooks.append((reached, fire))
        return fired

    @contextlib.contextmanager
    def inside(self, folder: pathlib.Path):
        """This process, in *folder* and with the environment a command would have."""
        was = os.getcwd()
        os.chdir(folder)
        try:
            with patch.dict(os.environ, self.env):
                yield
        finally:
            os.chdir(was)

    def helper_push(self, *specs: str, leases: "tuple[str, ...]" = (), atomic: bool = False) -> str:
        """What git would read from the helper for this push: its lines for the listing and the pushes, in this process (git itself takes a second or two each time)."""
        said = "".join(f"option cas {lease}\n" for lease in leases) + ("option atomic true\n" if atomic else "") + "list for-push\n" + "".join(f"push {spec}\n" for spec in specs) + "\n"
        out = io.StringIO()
        with self.inside(self.src), patch("sys.stdin", io.StringIO(said)), contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            RemoteHelper("origin", URL).run()
        return out.getvalue().partition("\n\n")[2]


class AForcedPushReplacesWhatGitListed(_Two):
    """``--force`` answers "this is not a fast-forward"; it does not say "whatever has landed since I looked".  Plain git refuses each of these ("cannot lock ref")."""

    #: name -> (the ref, its value when git lists it, its value just after, what is pushed, the lease)
    CASES: "dict[str, tuple[str, str | None, str | None, str, str | None]]" = {
        "a forced update": ("refs/heads/t", "main", "other", "+mine", None),
        "a forced update of a branch deleted since": ("refs/heads/t", "main", None, "+mine", None),
        "a forced new branch somebody else made": ("refs/heads/t", None, "other", "+mine", None),
        "a forced tag": ("refs/tags/t", "main", "other", "+mine", None),
        "a forced new tag somebody else made": ("refs/tags/t", None, "other", "+mine", None),
        "a forced delete": ("refs/heads/t", "main", "other", "+", None),
        "a delete": ("refs/heads/t", "main", "other", "", None),
        "a delete of a tag": ("refs/tags/t", "main", "other", "", None),
        "a leased update": ("refs/heads/t", "main", "other", "+mine", "main"),
        "a leased delete": ("refs/heads/t", "main", "other", "+", "main"),
        "a leased new branch": ("refs/heads/t", None, "other", "+mine", ""),
        "an update of a branch deleted since": ("refs/heads/t", "main", None, "mine", None),
    }
    #: the second look at the log is the push's own (the first is git's listing); when the entry goes up, the push has judged the refs and read the log once more
    WINDOWS = {"after git listed": ("/dir/?p=/two/log&", 2), "before the entry is written": ("/upload-link/?p=/two/log/", 1)}

    def _push(self, ref, before, after, what, lease, window) -> str:
        self.setUp()
        if before:
            self.someone_sets(ref, self.shas[before])
        path, nth = self.WINDOWS[window]
        fired = self.at_request(path, nth, lambda: self.someone_sets(ref, after and self.shas[after]))
        said = self.helper_push(f"{what}:{ref}", leases=() if lease is None else (f"{ref}:{lease and self.shas[lease]}",))
        self.assertTrue(fired, "nothing happened in between")
        return said

    def test_what_landed_since_the_listing_is_kept(self):
        for window in self.WINDOWS:
            for name, (ref, before, after, what, lease) in self.CASES.items():
                with self.subTest(name, window=window):
                    said = self._push(ref, before, after, what, lease, window)
                    self.assertEqual(self.head().state.refs.get(ref), after and self.shas[after], said)
                    self.assertTrue(said.startswith(f"error {ref} "), said)
                    if lease is not None:
                        self.assertIn("stale info", said)
                    elif what != "mine":          # said as what it is, with the right word for the ref
                        self.assertIn(f"the {'tag' if 'tags' in ref else 'branch'} {'moved' if after else 'was deleted'} since it was listed", said)

    def test_a_ref_that_already_holds_what_is_pushed_is_ok(self):
        for window in self.WINDOWS:
            with self.subTest(window=window):
                self.assertEqual(self._push("refs/heads/t", "main", "other", "+other", None, window), "ok refs/heads/t\n\n")

    def test_the_other_branches_of_a_forced_push_still_land_and_with_atomic_none_does(self):
        for atomic, landed in (False, "mine"), (True, "main"):
            with self.subTest(atomic=atomic):
                self.setUp()
                for ref in ("refs/heads/t", "refs/heads/u"):
                    self.someone_sets(ref, self.shas["main"])
                self.at_request("/dir/?p=/two/log&", 2, lambda: self.someone_sets("refs/heads/t", self.shas["other"]))
                self.helper_push("+mine:refs/heads/t", "+mine:refs/heads/u", atomic=atomic)
                self.assertEqual(self.head().state.refs["refs/heads/t"], self.shas["other"])
                self.assertEqual(self.head().state.refs["refs/heads/u"], self.shas[landed])


class AWriterReadsBackWhatItWrites(_Two):
    """An entry cannot be taken back, so one no reader accepts ends the repository for every machine: the reader is asked before it is sent."""

    def refused(self, act, *said: str) -> None:
        before = dict(self.files)
        with self.assertRaises((repolog.LogError, SeafileAPIError)) as caught:
            act()
        for words in said:
            self.assertIn(words, str(caught.exception))
        self.assertEqual(self.files, before, "nothing was sent")

    def test_a_clock_before_1970_writes_no_entry(self):
        with patch.object(repolog, "time", Mock(time=lambda: -22000 * 86400.0)):          # that module alone: the server is in this process
            self.refused(lambda: self.someone_sets("refs/heads/t", self.shas["main"]), "this machine's clock is set before 1970", "Nothing was written")
        self.assertNotIn("refs/heads/t", self.head().state.refs)

    def test_whatever_else_a_reader_refuses_writes_no_entry_and_no_list(self):
        self.refused(lambda: repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, x="[]")), "log entry 2 was not sent", "extension")
        self.refused(lambda: lists2.write_list(self.client, self.rid, REPO, "removed", 2, [1, 2]), "a name that is not text")          # type: ignore[list-item]
        self.refused(lambda: lists2.write_list(self.client, self.rid, REPO, "removed", 2, [], {"x": ["1"]}), "not in a format")
        self.refused(lambda: lists2.write_seen(self.client, self.rid, REPO, 2, {"refs/heads/a b": self.shas["main"]}), "not a commit and a ref")


if __name__ == "__main__":
    unittest.main()
