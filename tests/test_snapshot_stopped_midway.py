"""A snapshot or a restore that is stopped, or meets a file or a server that is not there for a moment (release review 1: W573 to W577, W586)."""
from __future__ import annotations

import contextlib
import errno
import hashlib
import io
import os
import pathlib
import sys
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import e2e_harness  # noqa: E402
from test_snapshot_payload import REPO_ID, _PayloadFixture, _sha, snap  # noqa: E402

from git_remote_seafile import payload2  # noqa: E402
from git_remote_seafile.client import SeafileAPIError, SeafileConnectionError  # noqa: E402
from git_remote_seafile.snapshot import gitrun, run_settings  # noqa: E402


class TheRememberedExcludes(_PayloadFixture):
    def remembered(self) -> "set[str]":
        return set(run_settings._read_local_config_map(self.vault).get("snapshot.exclude", []))

    def test_a_run_stopped_at_any_write_remembers_what_it_did_before(self):
        before = {"tmp", "secret.env", "a[1]*.(x)+b"}
        for stop_at in range(1, 6):
            self.assertEqual(self.snapshot(*[a for e in sorted(before) for a in ("--exclude", e)])[0], 0)
            self.assertEqual(self.remembered(), before)
            real, count = gitrun._run, [0]

            def run(cmd, *a, stop_at=stop_at, real=real, count=count, **k):
                if "config" in cmd and "snapshot.exclude" in cmd and ("--add" in cmd or "--unset-all" in cmd):
                    count[0] += 1
                    if count[0] == stop_at:
                        raise KeyboardInterrupt
                return real(cmd, *a, **k)
            now = {"tmp", "secret.env", "other", "more"}
            with unittest.mock.patch.object(gitrun, "_run", run):
                try:
                    self.snapshot(*[a for e in sorted(now) for a in ("--exclude", e)])
                    self.assertEqual(self.remembered(), now)
                except KeyboardInterrupt:
                    pass
            self.assertLessEqual({"tmp", "secret.env"}, self.remembered(), f"stopped at write {stop_at}")
        self.assertGreater(stop_at, count[0], "the last round ran to its end")


class ALargeFile(_PayloadFixture):
    def test_absent_only_while_it_was_to_be_read_stops_the_run(self):
        self.assertEqual(self.snapshot()[0], 0)
        target, new = self.src / "big1.bin", os.urandom(6000)
        target.write_bytes(new)
        real_sha, real_says = snap.payload_upload.hash_and_size, snap.prewrite.lstat_says

        def sha(path, *a, **k):
            if str(path).endswith("big1.bin") and target.exists():
                target.unlink()          # a program that saves by deleting first
            return real_sha(path, *a, **k)

        def says(path, *a, **k):
            answer = real_says(path, *a, **k)
            if str(path).endswith("big1.bin") and not target.exists():
                target.write_bytes(new)          # ... and writing again
            return answer
        with unittest.mock.patch.object(snap.payload_upload, "hash_and_size", sha), unittest.mock.patch.object(snap.prewrite, "lstat_says", says):
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 1)
        self.assertIn("1 large file(s) were being replaced", out + err)          # said before anything is uploaded, not by the later look (W679)
        self.assertEqual(self.snapshot()[0], 0)
        into = self.restore("r")[3]
        self.assertEqual((into / "big1.bin").read_bytes(), new)

    def test_really_deleted_while_the_run_read_the_tree_is_left_out_with_a_note(self):
        self.assertEqual(self.snapshot()[0], 0)
        target = self.src / "big1.bin"
        target.write_bytes(os.urandom(6000))
        real = snap.payload_upload.hash_and_size

        def sha(path, *a, **k):
            if str(path).endswith("big1.bin") and target.exists():
                target.unlink()
            return real(path, *a, **k)
        with unittest.mock.patch.object(snap.payload_upload, "hash_and_size", sha):
            rc, out, _err = self.snapshot()
        self.assertEqual(rc, 0)
        self.assertIn("was deleted while the run read the tree", out)

    def test_restored_by_a_run_that_was_stopped_gets_its_time_from_the_next(self):
        when = 1_600_000_000
        os.utime(self.src / "big1.bin", (when, when))
        self.assertEqual(self.snapshot()[0], 0)
        real = snap.payload_restore.blob_store.place_new

        def place(*a, **k):
            real(*a, **k)
            raise KeyboardInterrupt
        with unittest.mock.patch.object(snap.payload_restore.blob_store, "place_new", place), self.assertRaises(KeyboardInterrupt):
            self.restore("r")
        rc, out, err, into = self.restore("r")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(int((into / "big1.bin").stat().st_mtime), when)


class CopiesOfOneObject(unittest.TestCase):
    """``_download_verified`` alone: what each stored copy sends, and what comes of it."""
    DATA = bytes(range(100))

    def fetch(self, copies: "dict[str, object]", listed: "tuple[str, ...]" = (), room: "int | None" = None, size: int = 100) -> "tuple[object, bytes | None]":
        """The answer, and what was restored; ``self.sent`` says how many bytes each copy sent.  A copy is its bytes, a number (that many good bytes a request, then the link drops), ``(number, bytes)`` (the same of other bytes) or ``None`` (not found)."""

        self.sent = dict.fromkeys(copies, 0)

        class Client:
            def download_file_to(_client, _rid, path, dest, max_bytes=None, resume_from=0):
                copy = copies[path]
                if copy is None:
                    return False
                step, data = (copy, self.DATA) if isinstance(copy, int) else copy if isinstance(copy, tuple) else (None, b"")
                sent = data[resume_from:resume_from + step] if step else copy[resume_from:]
                if room is not None and sum(p.stat().st_size for p in pathlib.Path(dest).parent.iterdir()) + len(sent) > room:
                    raise OSError(errno.ENOSPC, "No space left on device")
                with open(dest, "ab" if resume_from else "wb") as out:
                    out.write(sent)
                self.sent[path] += len(sent)
                if step and resume_from + step < len(data):
                    raise SeafileConnectionError("dropped")
                if resume_from + len(sent) > max_bytes:
                    raise SeafileAPIError("more than expected")
                return True

            def list_dir_checked(self, _rid, _folder, **_k):
                return [{"name": n, "type": "file", "size": size} for n in listed]
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.object(snap.payload_restore, "_DOWNLOAD_WAITS", (0, 0, 0, 0)):
            dest = pathlib.Path(tmp) / "out"
            why = snap.payload_restore._download_verified(Client(), "r", list(copies), dest, {"sha256": hashlib.sha256(self.DATA).hexdigest(), "size": 100}, pathlib.Path(tmp))
            got = dest.read_bytes() if dest.exists() else None
            self.assertEqual([p.name for p in pathlib.Path(tmp).iterdir()], ["out"] if got else [])
        return why, got

    def test_a_damaged_one_does_not_spoil_a_good_one(self):
        for first, second in ((40, b"z" * 100), (b"z" * 130, self.DATA), (b"z" * 100, 40), (40, None), (None, 40)):
            with self.subTest((first, second)):
                self.assertEqual(self.fetch({"/o/a": first, "/o/b": second}), (None, self.DATA))

    def test_one_is_damaged_only_when_two_downloads_agree(self):
        """W752: ``payload verify`` said to delete a good file, and a push recorded it as lost, after one garbled answer of the right size."""
        for bodies, ends in (((b"y" * 100,), "good"), ((b"y" * 100, b"y" * 100), "damaged"), ((b"y" * 100, b"z" * 100, b"y" * 100, b"z" * 100), "not known")):
            left, item = list(bodies), {"sha256": hashlib.sha256(self.DATA).hexdigest(), "size": 100}

            class Client:
                def download_file_to(_client, _rid, _path, dest, max_bytes=None, resume_from=0, _left=left):
                    pathlib.Path(dest).write_bytes(_left.pop(0) if _left else self.DATA)
                    return True

                def list_dir_checked(_client, _rid, _folder, **_k):
                    return [{"name": "a", "type": "file", "size": 100}]
            with self.subTest(ends), tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.object(snap.payload_restore, "_DOWNLOAD_WAITS", (0, 0, 0, 0)):
                wrong: "list[str]" = []
                why = snap.payload_restore._download_verified(Client(), "r", ["/o/a"], pathlib.Path(tmp) / "out", item, pathlib.Path(tmp), wrong)
                self.assertEqual("good" if why is None else "not known" if isinstance(why, snap.payload_restore.NotFetched) else "damaged", ends)
                self.assertEqual(wrong, ["/o/a"] if ends == "damaged" else [])

    def test_one_that_gave_other_bytes_and_is_then_not_there_is_not_called_gone(self):
        """W752: "not on the server" lets a push record the file as lost, and the server had just sent something under that name."""
        left = [b"y" * 100]

        class Client:
            def download_file_to(_client, _rid, _path, dest, max_bytes=None, resume_from=0):
                if left:
                    pathlib.Path(dest).write_bytes(left.pop())
                    return True
                return False

            def list_dir_checked(_client, _rid, _folder, **_k):
                return []
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.object(snap.payload_restore, "_DOWNLOAD_WAITS", (0, 0, 0, 0)):
            why = snap.payload_restore._download_verified(Client(), "r", ["/o/a"], pathlib.Path(tmp) / "out", {"sha256": hashlib.sha256(self.DATA).hexdigest(), "size": 100}, pathlib.Path(tmp))
        self.assertIsInstance(why, snap.payload_restore.NotFetched)

    def test_one_passed_over_is_asked_again_only_for_a_verify(self):
        for asked, bodies, named in ((True, [b"y" * 100, self.DATA, b"y" * 100], ["/o/a"]), (True, [b"y" * 100, self.DATA, self.DATA], []), (True, [b"y" * 100, self.DATA, None], []),
                                     (True, [b"y" * 100, self.DATA, SeafileAPIError("503")], []),
                                     (False, [b"y" * 100, self.DATA], None)):
            left: "list[bytes | Exception | None]" = list(bodies)
            sent: "list[str]" = []

            class Client:
                def download_file_to(_client, _rid, path, dest, max_bytes=None, resume_from=0, _left=left, _sent=sent):
                    _sent.append(path)
                    if not _left:
                        raise AssertionError(f"{path} was asked once more")
                    body = _left.pop(0)
                    if not isinstance(body, bytes):
                        raise body or OSError("dropped")
                    pathlib.Path(dest).write_bytes(body)
                    return True
            said = io.StringIO()
            with self.subTest(asked=asked, bodies=bodies), tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stderr(said):
                wrong: "list[str] | None" = [] if asked else None
                out = pathlib.Path(tmp) / "out"
                self.assertIsNone(snap.payload_restore._download_verified(Client(), "r", ["/o/a", "/o/b"], out, {"sha256": hashlib.sha256(self.DATA).hexdigest(), "size": 100}, pathlib.Path(tmp), wrong))
                self.assertEqual((out.read_bytes(), wrong, left, [p.name for p in pathlib.Path(tmp).iterdir()]), (self.DATA, named, [], ["out"]))
                self.assertEqual(sent, ["/o/a", "/o/b", "/o/a"][:len(bodies)])
                self.assertEqual("could not be read again" in said.getvalue(), not isinstance(bodies[-1], bytes))

    def test_the_only_copy_is_not_asked_again_once_it_proved_good(self):
        left, wrong = [b"y" * 100, self.DATA, b"y" * 100], []

        class Client:
            def download_file_to(_client, _rid, _path, dest, max_bytes=None, resume_from=0):
                pathlib.Path(dest).write_bytes(left.pop(0))
                return True
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(snap.payload_restore._download_verified(Client(), "r", ["/o/a"], pathlib.Path(tmp) / "out", {"sha256": hashlib.sha256(self.DATA).hexdigest(), "size": 100}, pathlib.Path(tmp), wrong))
        self.assertEqual((wrong, len(left)), ([], 1))

    def test_a_continued_download_that_comes_out_wrong_is_read_again_from_the_start(self):
        """The link drops three times and the last request ends a partial that is wrong: "damaged" was the answer, on which a file can be recorded as lost."""
        why, _got = self.fetch({"/o/a": (30, b"z" * 100)}, listed=("a",))
        self.assertIsInstance(why, snap.payload_restore.NotFetched)
        why, _got = self.fetch({"/o/a": (60, b"z" * 100)}, listed=("a",))          # every time it is read again it drops again: nothing is known of it
        self.assertIsInstance(why, snap.payload_restore.NotFetched)

    def test_a_full_disk_first_costs_the_other_copies_partials(self):
        self.assertEqual(self.fetch({"/o/a": 60, "/o/b": self.DATA}, room=150), (None, self.DATA))
        with self.assertRaisesRegex(snap.SnapshotError, "disk is full"):
            self.fetch({"/o/a": self.DATA}, room=50)

    def test_a_page_that_a_proxy_sends_in_its_place_does_not_make_it_damaged(self):
        """It comes with 200: a copy that was whole was called damaged, with the advice to delete it."""
        page = b"<html>Sign in</html>"
        why, _got = self.fetch({"/o/a": page}, listed=("a",))
        self.assertIsInstance(why, snap.payload_restore.NotFetched)
        self.assertIsInstance(self.fetch({"/o/a": page, "/o/b": b"z" * 100}, listed=("a", "b"))[0], snap.payload_restore.NotFetched)
        why, _got = self.fetch({"/o/a": page}, listed=("a",), size=len(page))          # the file itself is that short
        self.assertNotIsInstance(why, snap.payload_restore.NotFetched)
        self.assertNotEqual(why, snap.payload_restore._NOT_THERE)

    def test_one_that_failed_and_is_then_not_listed_was_there_a_moment_ago(self):
        why, _got = self.fetch({"/o/a": (20, b"z" * 200)})
        self.assertIsInstance(why, snap.payload_restore.NotFetched)

    def test_a_damaged_one_is_read_twice_at_most_while_another_is_tried_again(self):
        self.assertEqual(self.fetch({"/o/a": 30, "/o/b": b"z" * 100}, listed=("a", "b")), (None, self.DATA))
        self.assertEqual(self.sent["/o/b"], 200)
        self.assertEqual(self.fetch({"/o/a": 60, "/o/b": b"z" * 100}, listed=("a", "b"), room=150), (None, self.DATA))

    def test_one_listed_with_another_size_is_damaged_however_its_download_ends(self):
        why, _got = self.fetch({"/o/a": b"z" * 130}, listed=("a",), size=130)
        self.assertNotIsInstance(why, snap.payload_restore.NotFetched)
        self.assertIn("another size", why)
        self.assertIsInstance(self.fetch({"/o/a": b"z" * 130}, listed=("a",))[0], snap.payload_restore.NotFetched)

    def test_one_that_is_listed_and_not_read_keeps_the_object_from_being_called_damaged_or_gone(self):
        why, _got = self.fetch({"/o/a": None, "/o/b": b"z" * 100}, listed=("a", "b"))
        self.assertIsInstance(why, snap.payload_restore.NotFetched)
        why, _got = self.fetch({"/o/a": None, "/o/b": b"z" * 100}, listed=("b",))
        self.assertNotIsInstance(why, snap.payload_restore.NotFetched)
        self.assertEqual(self.fetch({"/o/a": None}), (snap.payload_restore._NOT_THERE, None))


class AnyOrderOfFailures(unittest.TestCase):
    """The rule ``payload_upload._recover_retired`` relies on when it records a file as lost, over many orders of drops, refusals, pages and full disks."""
    CASES = 1500

    def test_never_gives_an_answer_while_a_whole_copy_is_there(self):
        import random
        good, waits = bytes(range(40)), unittest.mock.patch.object(snap.payload_restore, "_DOWNLOAD_WAITS", (0, 0, 0, 0))
        item = {"sha256": hashlib.sha256(good).hexdigest(), "size": 40}
        for seed in range(self.CASES):
            rng = random.Random(seed)
            stored = {f"/o/{n}": rng.choice((good, good, b"z" * 40, good[:25], good + b"x", None)) for n in "abc"[:rng.randint(1, 3)]}
            room = rng.choice((40, 60, 85, 10_000))
            settled = rng.random() < 0.8          # else the listing can fail as well

            class Client:
                def download_file_to(_client, _rid, path, dest, max_bytes=None, resume_from=0, _rng=rng, _stored=stored, _room=room):
                    kind, data = _rng.choice(("all", "drop", "drop", "404", "403", "503", "page")), _stored[path]
                    if kind == "404" or data is None:
                        return False
                    if kind in ("403", "503"):
                        raise SeafileAPIError(f"HTTP {kind}", http_status=int(kind))
                    sent = b"<html>sign in" if kind == "page" else data[resume_from:]
                    sent = sent[:_rng.randrange(len(sent) + 1)] if kind == "drop" else sent
                    start = 0 if kind == "page" else resume_from
                    if sum(p.stat().st_size for p in pathlib.Path(dest).parent.iterdir() if p != pathlib.Path(dest)) + start + len(sent) > _room:
                        raise OSError(errno.ENOSPC, "No space left on device")
                    with open(dest, "ab" if start else "wb") as out:
                        out.write(sent)
                    if kind == "drop":
                        raise SeafileConnectionError("dropped")
                    if start + len(sent) > max_bytes:
                        raise SeafileAPIError("more than expected")
                    return True

                def list_dir_checked(_client, _rid, _folder, _rng=rng, _stored=stored, _settled=settled, **_k):
                    if not _settled and _rng.random() < 0.5:
                        raise SeafileConnectionError("listing")
                    return [{"name": p[3:], "type": "file", "size": len(d)} for p, d in _stored.items() if d is not None]
            with self.subTest(seed=seed), tempfile.TemporaryDirectory() as tmp, waits:
                dest, wrong = pathlib.Path(tmp) / "out", []
                try:
                    why = snap.payload_restore._download_verified(Client(), "r", list(stored), dest, item, pathlib.Path(tmp), wrong)
                except snap.SnapshotError as exc:
                    self.assertIn("disk is full", str(exc))
                    why = snap.payload_restore.NotFetched("")
                self.assertEqual([p.name for p in pathlib.Path(tmp).iterdir()], ["out"] if why is None else [])
                if why is None:
                    self.assertEqual(dest.read_bytes(), good)
                elif not isinstance(why, snap.payload_restore.NotFetched):
                    self.assertNotIn(good, stored.values())
                    self.assertEqual(sorted(wrong), sorted(p for p, d in stored.items() if d is not None))
                self.assertEqual(len(wrong), len(set(wrong)))
                self.assertNotIn(good, [stored[p] for p in wrong])


class TwoNamesOfOneObject(_PayloadFixture):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.snapshot()[0], 0)
        self.sha = _sha(self.big1)
        self.stored = self.stub.files[REPO_ID]
        self.first = next(k for k in self.stored if self.sha in k)
        waits = unittest.mock.patch.object(snap.payload_restore, "_DOWNLOAD_WAITS", (0, 0))
        waits.start()
        self.addCleanup(waits.stop)

    def verify(self) -> "tuple[int, str]":
        payload2.reset()
        rc, out, err = self.run_tool("payload", "verify", "all", "--remote", self.remote)
        return rc, out + err

    def answering(self, status: int):
        real, leaf = e2e_harness._Handler.do_GET, self.first.rsplit("/", 1)[-1]

        def get(h):
            return h._send(status, b"injected") if leaf in h.path and "/file/" in h.path else real(h)
        return unittest.mock.patch.object(e2e_harness._Handler, "do_GET", get)

    def test_the_second_is_read_whatever_the_first_answers(self):
        whole = self.stored[self.first]
        self.stored[self.first] = whole[:-1]
        self.assertEqual(self.snapshot()[0], 0)
        self.assertEqual(len([k for k in self.stored if self.sha in k]), 2)
        for status in (403, 404, 500, 503):
            with self.subTest(status), self.answering(status):
                payload2.reset()
                rc, out, err, into = self.restore(f"r{status}")
                self.assertEqual(rc, 0, out + err)
                self.assertEqual((into / "big1.bin").read_bytes(), whole)

    def test_verify_says_what_it_knows_and_names_the_file_to_delete(self):
        with self.answering(503):
            rc, said = self.verify()
        self.assertEqual(rc, 1)
        self.assertIn("could not be read, which says nothing", said)
        self.assertNotIn("delete", said)
        with self.answering(404):          # listed, and "not found" for its bytes: not absence
            rc, said = self.verify()
        self.assertIn("could not be read, which says nothing", said)
        whole = self.stored[self.first]
        self.stored[self.first] = bytes([whole[0] ^ 1]) + whole[1:]
        rc, said = self.verify()
        self.assertEqual(rc, 1)
        self.assertIn("are damaged", said)
        self.assertIn(self.first.strip("/"), said)
        self.stored[self.first] = whole + b"x"          # the server kept one byte too many: certain by the listed size, and never downloaded
        rc, said = self.verify()
        self.assertIn("are damaged", said)
        self.assertIn(self.first.strip("/"), said)
        del self.stored[self.first]
        rc, said = self.verify()
        self.assertIn("are not on the server", said)
        self.assertNotIn("are damaged", said)


del _PayloadFixture

if __name__ == "__main__":
    unittest.main()
