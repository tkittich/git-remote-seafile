"""Two people at once: the fixed points of what ``two_writer_sweep.py`` (which runs a whole command between each two requests of another) has found."""

from __future__ import annotations

import contextlib
import copy
import io
import os
import pathlib
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch
from urllib.parse import unquote

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git  # noqa: E402

from git_remote_seafile import cli, doctor2, fence2, gc2, lists2, payload2, push2, remote2, repair2, repolog, upgrade2  # noqa: E402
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
        repolog.commit(self.client, self.rid, REPO, change, started_from=None)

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
        with self.inside(self.src), patch("sys.stdin", io.StringIO(said)), contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()) as err:
            RemoteHelper("origin", URL).run()
        self.err = err.getvalue()
        return out.getvalue().partition("\n\n")[2]


class APushThatCannotSettle(_Two):
    def test_a_repository_that_never_holds_still_is_an_error_for_every_ref(self):
        before = self.head().seq
        with patch.object(push2.repolog, "commit", side_effect=push2._Rebuild()) as asked:
            said = self.helper_push("refs/heads/mine:refs/heads/a", "refs/heads/mine:refs/heads/b")
        self.assertEqual(asked.call_count, push2.REBUILDS)
        for ref in ("refs/heads/a", "refs/heads/b"):
            self.assertIn(f"error {ref} ", said)
            self.assertNotIn(f"ok {ref}", said)
        self.assertEqual(said.count("the repository kept changing under this push"), 2, said)
        self.assertEqual(self.head().seq, before)

    def test_a_ref_this_clone_does_not_have_and_one_that_would_go_back_are_refused(self):
        self.someone_sets("refs/heads/t", self.shas["other"])
        said = self.helper_push("refs/heads/not-here:refs/heads/a", "refs/heads/main:refs/heads/t")
        self.assertIn("error refs/heads/a local ref does not exist", said)
        self.assertIn("error refs/heads/t non-fast-forward", said)
        self.assertEqual(self.head().state.refs["refs/heads/t"], self.shas["other"])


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

    def already_there(self, *, put_back: bool = False, cut: str = "", then: "str | None" = "other") -> str:
        """A push whose value landed after git listed the refs; with *put_back* the library goes back to before that, once the push has judged it."""
        self.setUp()
        before = dict(self.files)
        fired = self.at_request(*self.WINDOWS["after git listed"], lambda: self.someone_sets("refs/heads/t", self.shas["other"]))
        real = repolog.commit

        def commit(*args, **kw):
            try:
                return real(*args, **kw)
            except push2._NothingToWrite:
                if put_back:
                    self.files.clear()
                    self.files.update(before)
                if then != "other":
                    self.someone_sets("refs/heads/t", then and self.shas[then])
                if cut:
                    where = remote2 if cut == "read_log" else repolog
                    whole = getattr(where, cut)

                    def dropped(*args, **kw):
                        if kw.get("clone"):          # what the clone remembers is compared inside read_log: only the push's own question is cut
                            return whole(*args, **kw)
                        raise SeafileAPIError("connection dropped")

                    patcher = patch.object(where, cut, dropped)
                    patcher.start()
                    self.addCleanup(patcher.stop)
                raise

        with patch.object(repolog, "commit", commit):
            said = self.helper_push("+other:refs/heads/t")
        self.assertTrue(fired)
        return said

    def test_ok_for_a_ref_that_is_there_already_is_remembered_like_a_write(self):
        """A clone notices an earlier state of the library by the newest entry it remembers: one it answered ok from counts."""
        self.assertEqual(self.already_there(put_back=False), "ok refs/heads/t\n\n")
        head = self.head()
        self.assertEqual(remote2.load_seen(self.src / ".git", self.rid, "/two"), (head.seq, head.digest))

    def test_a_second_look_that_fails_does_not_undo_the_answer(self):
        """...and the entry the answer rests on is what the clone remembers: not a newer one that was never compared with it, which may be of another line."""
        for cut in "read_log", "check_not_rolled_back":
            judged: "list[tuple[int, str]]" = []
            real = push2._already_there

            def look(helper, head, *rest):
                judged.append((head.seq, head.digest))          # noqa: B023
                return real(helper, head, *rest)          # noqa: B023

            with self.subTest(cut), patch.object(push2, "_already_there", look):
                self.assertEqual(self.already_there(cut=cut, then="mine"), "ok refs/heads/t\n\n")
                self.assertIn("Warning: what is pushed was there already; it could not be checked again", self.err)
                self.assertEqual(remote2.load_seen(self.src / ".git", self.rid, "/two"), judged[0])
            patch.stopall()

    def test_a_ref_that_was_there_and_is_gone_with_a_restore_is_not_ok(self):
        said = self.already_there(put_back=True)
        self.assertTrue(said.startswith("error refs/heads/t "), said)
        self.assertIn("put back to an earlier state", said)
        self.assertEqual(said.count("refs/heads/t"), 1, "one answer for each ref")

    def test_what_somebody_else_does_to_it_next_is_no_error(self):
        """The value was there and was replaced by the next writer: "push again" would take that away."""
        for then in "mine", None:
            with self.subTest(then):
                self.assertEqual(self.already_there(then=then), "ok refs/heads/t\n\n")
                self.assertEqual(self.head().state.refs.get("refs/heads/t"), then and self.shas[then])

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
        self.refused(lambda: repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, x="[]"), started_from=None), "log entry 2 was not sent", "extension")
        self.refused(lambda: lists2.write_list(self.client, self.rid, REPO, "removed", 2, [1, 2]), "a name that is not text")          # type: ignore[list-item]
        self.refused(lambda: lists2.write_list(self.client, self.rid, REPO, "removed", 2, [], {"x": ["1"]}), "not in a format")
        self.refused(lambda: lists2.write_seen(self.client, self.rid, REPO, 2, {"refs/heads/a b": self.shas["main"]}), "not a commit and a ref")


class ACleanupBesideAnotherCommand(_Two):
    """A cleanup on another machine drops a name from the log and then deletes the file.  What a command finds missing is damage only if the log, read again, still names it."""

    DAY = 86400

    def setUp(self):
        super().setUp()
        self.base = self.head()
        self.orphan = f"objects/pack2/pack-{'ab' * 20}-1-deadbeef.pack"
        self.files[f"{REPO}/{self.orphan}"] = b"out of use"
        self.files[f"{REPO}/payload2/ab/{'ab' * 32}-1-deadbeef"] = b"a large file"          # what an index is rebuilt from
        self.lists = {
            "retired": lists2.retired(lists2.write_lists(self.client, self.rid, REPO, "removed", self.base.top + 1, [self.orphan]), "removed", self.base.top + 1)[0],
            "indexes": payload2.write_index(self.client, self.rid, REPO, self.base.top + 1, []),
            "seen": lists2.write_seen(self.client, self.rid, REPO, self.base.top + 1, {"refs/heads/main": self.shas["main"]}),
        }
        self.listed = repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, retired=(self.lists["retired"],), indexes=(self.lists["indexes"],), seen=self.lists["seen"]), started_from=None)

    def path(self, what: str) -> str:
        return f"{REPO}/lists2/{self.lists[what].name}"

    def cleanup(self, what: str) -> None:
        """What another machine's cleanup does to one list: the entry first, then the file."""
        repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, **{what: None if what == "seen" else ()}), started_from=None)
        self.files.pop(self.path(what), None)

    def replace_a_pack(self) -> None:
        old = self.head().state.packs[0]
        new = replace(old, name=f"{old.name[:-13]}cafecafe.pack")
        for ending in (".pack", ".idx"):
            self.files[f"{REPO}/objects/pack2/{new.name[:-5]}{ending}"] = self.files[f"{REPO}/objects/pack2/{old.name[:-5]}{ending}"]
        repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, packs=(new, *s.packs[1:])), started_from=None)
        for ending in (".pack", ".idx"):
            del self.files[f"{REPO}/objects/pack2/{old.name[:-5]}{ending}"]

    def repair(self, **options) -> repair2.Told:
        with self.inside(self.src):
            return repair2.repair(self.client, self.rid, REPO, **options)

    def nothing_was_damaged(self) -> None:
        self.assertEqual([r for r in self.head().state.retired if r.kind == "damaged"], [])

    def test_repair_calls_nothing_damaged_that_a_cleanup_took(self):
        cases = {what: (f"/file/?p={self.path(what)}", lambda what=what: self.cleanup(what)) for what in self.lists}
        cases["a pack"] = (f"/dir/?p={REPO}/objects/pack2", self.replace_a_pack)
        for name in cases:
            for dry_run in False, True:
                with self.subTest(name, dry_run=dry_run):
                    self.setUp()
                    # made again: a list has another name each time
                    request, act = {**{what: (f"/file/?p={self.path(what)}", lambda what=what: self.cleanup(what)) for what in self.lists}, "a pack": cases["a pack"]}[name]
                    fired = self.at_request(request, 2 if name == "a pack" else 1, act)
                    told = self.repair(dry_run=dry_run)
                    self.assertTrue(fired)
                    self.assertEqual((told.outcome, told), (repair2.CLEAN, told))
                    self.nothing_was_damaged()

    def test_repair_records_no_damage_for_a_list_dropped_just_before_its_entry(self):
        for what in self.lists:
            with self.subTest(what):
                self.setUp()
                del self.files[self.path(what)]          # really gone, and named until just before the entry
                fired = self.at_request(f"/upload-link/?p={REPO}/log/", 1, lambda what=what: self.cleanup(what))
                self.assertEqual(self.repair().outcome, repair2.CLEAN)
                self.assertTrue(fired)
                self.nothing_was_damaged()

    def test_a_gc_goes_on_when_another_forgot_a_list(self):
        for step in gc2.forget, gc2.sweep:
            with self.subTest(step.__name__):
                self.setUp()
                fired = self.at_request(f"/file/?p={self.path('retired')}", 1, lambda: self.cleanup("retired"))
                report = gc2.Report()
                step(self.client, self.rid, REPO, report)
                self.assertTrue(fired)
                self.assertEqual(report.notes or [], [])

    def test_doctor_fails_nothing_a_cleanup_took(self):
        for name in "retired", "indexes", "seen", "a pack":
            with self.subTest(name):
                self.setUp()
                act = self.replace_a_pack if name == "a pack" else lambda name=name: self.cleanup(name)
                fired = self.at_request(f"/dir/?p={REPO}/objects/pack2" if name == "a pack" else f"/file/?p={self.path(name)}", 1, act)
                found = doctor2.check(self.client, self.rid, REPO) or []
                self.assertTrue(fired)
                self.assertEqual([text for level, text in found if level != "ok"], [])

    def test_doctor_still_fails_what_the_log_names_and_is_not_there(self):
        for what, said in ("a list", "cannot be read and hash-checked"), ("a pack", "missing or the wrong size"):
            with self.subTest(what):
                self.setUp()
                del self.files[self.path("retired") if what == "a list" else f"{REPO}/objects/pack2/{self.listed.state.packs[0].name}"]
                failed = [text for level, text in doctor2.check(self.client, self.rid, REPO) or [] if level == "FAIL"]
                self.assertEqual(len(failed), 1, failed)
                self.assertIn(said, failed[0])

    def test_a_log_that_changes_at_every_look_is_said(self):
        head = self.listed
        wrong = {self.lists["retired"].name}

        def judge(state):          # every look finds one file wrong, and the entry after it names another one instead
            nonlocal wrong
            wrong = {r.name for r in state.retired}
            repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, retired=(replace(self.lists["retired"], name=f"removed-{self.head().top + 1}-{'0' * 8}"),)), started_from=None)
            return wrong

        with self.assertRaisesRegex(repolog.LogError, "run the command again"):
            repolog.settled(self.client, self.rid, REPO, head, judge)

    def test_a_restored_library_is_not_a_cleanup(self):
        """The head read after the judgment must follow the one that was judged."""
        kept = dict(self.files)
        self.someone_sets("refs/heads/t", self.shas["main"])
        head = self.head()

        def judge(state):
            self.files.clear()
            self.files.update(kept)
            return {"a file"}

        with self.assertRaises(repolog.LogRolledBack):
            repolog.settled(self.client, self.rid, REPO, head, judge)

    def test_a_snapshot_run_does_not_call_a_forgotten_list_damaged(self):
        for forgotten in True, False:
            with self.subTest(forgotten=forgotten):
                self.setUp()
                session = payload2.Session(self.client, self.rid, REPO)
                self.cleanup("retired") if forgotten else self.files.pop(self.path("retired"))
                with contextlib.redirect_stderr(io.StringIO()) as said:
                    self.assertEqual(session.retired_names_for("ab" * 32), [])
                self.assertEqual("a retired list is damaged" in said.getvalue(), not forgotten, said.getvalue())
                self.assertEqual(session.unread, {})

    def test_what_another_machine_took_in_is_not_waiting(self):
        folder = "refs.pre2-20260101"
        self.files[f"{REPO}/{folder}/heads/x"] = b"x"
        self.assertEqual(fence2.strays(self.client, self.rid, REPO), [folder])
        repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, taken_in=(folder,)), started_from=None)
        self.assertEqual(fence2.strays(self.client, self.rid, REPO, self.listed.state.taken_in), [])

    # -- a restore accepted on another machine while a gc runs ---------------------------------------

    def accept(self) -> None:
        """What ``doctor --accept-rollback`` writes: the wait of every retired list starts again."""
        repolog.commit(self.client, self.rid, REPO, lambda s, seq: replace(s, retired=tuple(replace(r, since=seq, kind="removed") for r in s.retired)), started_from=None)

    def forget(self) -> gc2.Report:
        report = gc2.Report()
        gc2.forget(self.client, self.rid, REPO, report, now=time.time() + 100 * self.DAY)
        return report

    def test_a_gc_deletes_what_is_old_enough(self):
        self.forget()
        self.assertNotIn(f"{REPO}/{self.orphan}", self.files)

    def test_a_gc_that_marked_its_lists_stops_when_a_restore_is_accepted(self):
        fired = self.at_request(f"/dir/?p={REPO}/objects/pack2", 1, self.accept)          # the listing just before the delete
        with self.assertRaisesRegex(repolog.LogError, "was started again while this ran"):
            self.forget()
        self.assertTrue(fired)
        self.assertIn(f"{REPO}/{self.orphan}", self.files)

    def test_a_gc_marks_no_list_whose_wait_was_started_again(self):
        fired = self.at_request(f"/upload-link/?p={REPO}/log/", 1, self.accept)          # just before the entry that marks the lists
        self.forget()
        self.assertTrue(fired)
        self.assertIn(f"{REPO}/{self.orphan}", self.files)
        self.assertEqual([r.kind for r in self.head().state.retired], ["removed"])

    def test_a_list_made_meanwhile_keeps_what_it_holds(self):
        """A list that was not there at the first look is read too: a name it holds is not deleted by the older list, and one that cannot be read stops the deletes."""
        def another(readable: bool) -> None:
            seq = self.head().top + 1
            made = lists2.retired(lists2.write_lists(self.client, self.rid, REPO, "removed", seq, [self.orphan]), "removed", seq)
            repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, retired=s.retired + made), started_from=None)
            if not readable:
                del self.files[f"{REPO}/lists2/{made[0].name}"]

        for readable in True, False:
            with self.subTest(readable=readable):
                self.setUp()
                fired = self.at_request(f"/upload-link/?p={REPO}/log/", 1, lambda readable=readable: another(readable))
                report = self.forget()
                self.assertTrue(fired)
                self.assertIn(f"{REPO}/{self.orphan}", self.files)
                self.assertEqual("a retired list made meanwhile could not be read" in " ".join(report.notes or []), not readable, report.notes)


class ARepairBesideAPush(_Two):
    """A push leans on every ref not recorded as broken.  One that lands while ``repair`` finds such a ref broken rests on what is missing, and must be looked at before the entry is written."""

    def setUp(self):
        super().setUp()
        self.elsewhere = self.work / "elsewhere"
        if not self.elsewhere.exists():
            init_repo(self.elsewhere, self.env)          # a clone that has none of the objects
        del self.files[f"{REPO}/objects/pack2/{self.head().state.packs[0].name}"]

    def repair(self) -> repair2.Told:
        with self.inside(self.elsewhere):
            return repair2.repair(self.client, self.rid, REPO)

    def test_a_branch_pushed_meanwhile_is_recorded_as_broken_too(self):
        fired = self.at_request(f"/upload-link/?p={REPO}/log/", 1, lambda: self.someone_sets("refs/heads/new", self.shas["mine"]))
        told = self.repair()
        self.assertTrue(fired)
        self.assertEqual(self.head().state.broken, ("refs/heads/main", "refs/heads/new", "refs/heads/other"), told)

    def test_a_ref_recorded_as_broken_before_holds_nothing_up(self):
        repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, broken=tuple(sorted(s.refs))), started_from=None)
        fired = self.at_request(f"/upload-link/?p={REPO}/log/", 1, lambda: self.someone_sets("refs/heads/new", self.shas["mine"]))
        seen: "list[str]" = []
        with self.inside(self.elsewhere):
            repair2.repair(self.client, self.rid, REPO, say=seen.append)
        self.assertTrue(fired)
        self.assertEqual([s for s in seen if "looked at again" in s], [])

    def test_pushes_at_every_look_are_said_and_nothing_is_recorded(self):
        busy, count = [False], [0]

        def push() -> None:
            busy[0], count[0] = True, count[0] + 1
            self.someone_sets(f"refs/heads/new{count[0]}", self.shas["mine"])
            busy[0] = False

        self.stub.get_hooks.append((lambda path: f"/upload-link/?p={REPO}/log/" in unquote(path) and not busy[0], push))
        with self.assertRaisesRegex(upgrade2.UpgradeError, "run repair again when they are done"):
            self.repair()
        self.assertEqual((count[0], self.head().state.broken), (repolog.SETTLE_TRIES, ()))


class ALogMadeMeanwhile(_Two):
    """Another machine makes the repository, or finishes its upgrade, between the look for the log and the look for what else is there."""

    def setUp(self):
        super().setUp()
        self.whole = dict(self.files)
        for path in [p for p in self.files if p.startswith(f"{REPO}/log/")]:
            del self.files[path]
        self.stub.dirs[self.rid] = {d for d in self.stub.dirs.get(self.rid, set()) if not d.startswith(f"{REPO}/log")}

    def old_layout(self) -> None:
        """What an upgrade shows until its first entry: the old packs, and the branches moved out of the way."""
        for path in [p for p in self.files if p.startswith((f"{REPO}/objects/pack2/", f"{REPO}/lists2/"))]:
            del self.files[path]
        self.files[f"{REPO}/objects/pack/pack-{'ab' * 20}.pack"] = b"PACK"

    def finish(self) -> None:
        self.files.update(self.whole)

    def later_sign(self) -> None:
        self.files[f"{REPO}/objects/pack2/pack-{'cd' * 20}-3-deadbeef.pack"] = b"x"

    def listing(self) -> str:
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()), self.inside(self.src):
            RemoteHelper("origin", URL).cmd_list()
        return out.getvalue()

    def test_a_log_that_is_there_at_the_second_look_is_not_gone(self):
        asks = {"clone": lambda: self.assertIn("refs/heads/main", self.listing()),
                "doctor": lambda: self.assertNotIn("FAIL", [level for level, _t in doctor2.check(self.client, self.rid, REPO) or [("FAIL", "")]]),
                "upgrade": lambda: self.assertEqual(upgrade2.describe(self.client, self.rid, REPO)[0], "upgraded")}
        for name, ask in asks.items():
            with self.subTest(name):
                self.setUp()
                self.later_sign()
                fired = self.at_request(f"/dir/?p={REPO}/objects/pack2", 1, self.finish)
                ask()
                self.assertTrue(fired)

    def test_when_there_is_no_log_to_restore_the_other_way_out_works(self):
        """A library put back to before the first push while a later one uploaded its pack: there is nothing in the trash (W513)."""
        self.later_sign()
        with self.assertRaisesRegex(repolog.LogDamaged, "move its folders objects and lists2 to another folder.*push again"):
            self.listing()
        for name in [n for n in self.stub.files[self.rid] if n.startswith((f"{REPO}/objects/", f"{REPO}/lists2/"))]:
            self.stub.files[self.rid][name.replace(REPO, "/kept", 1)] = self.stub.files[self.rid].pop(name)
        self.stub.listing_cache.clear()
        self.git("push", "-q", "origin", "main")
        self.assertIn("refs/heads/main", self.listing())

    def test_a_log_that_is_gone_is_still_said(self):
        self.later_sign()
        with self.assertRaisesRegex(repolog.LogDamaged, "a log was here and is gone"):
            self.listing()

    def test_an_upgrade_that_finishes_during_the_listing_is_listed(self):
        self.old_layout()
        fired = self.at_request(f"/dir/?p={REPO}/objects/pack&", 1, self.finish)
        self.assertIn("refs/heads/main", self.listing())
        self.assertTrue(fired)

    def test_packs_without_refs_are_still_refused(self):
        self.old_layout()
        with self.assertRaisesRegex(SeafileAPIError, "contains packfiles but no refs"):
            self.listing()

    def test_a_push_after_the_upgrade_goes_to_the_log(self):
        self.old_layout()
        with self.inside(self.src):
            helper = RemoteHelper("origin", URL)
            helper._log_read = True          # as git's listing left it: no log
            self.assertFalse(helper._push_in_format_2())
            self.finish()
            self.files[f"{REPO}/objects/pack/pack-{'ab' * 20}.pack"] = b"PACK"          # an upgrade leaves them for a month
            self.assertTrue(helper._push_in_format_2())

    def test_a_command_beside_the_upgrade_finds_the_format(self):
        self.old_layout()
        for finished in False, True:
            with self.subTest(finished=finished), self.inside(self.src), contextlib.redirect_stderr(io.StringIO()) as said:
                report = cli.CommandReport()
                with patch.object(repolog, "read_head", side_effect=[None]) if finished else contextlib.nullcontext():
                    if finished:
                        self.finish()
                        repolog.read_head.side_effect = lambda *a, real=_READ_HEAD, first=[None]: first.pop() if first else real(*a)
                    helper = cli._in_format_2(URL, "gc", report)
                self.assertEqual(helper is not None, finished, said.getvalue())


if __name__ == "__main__":
    unittest.main()
