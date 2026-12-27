"""A snapshot or a restore that is stopped, or meets a file or a server that is not there for a moment (release review 1: W573 to W577, W586)."""
from __future__ import annotations

import errno
import hashlib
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
        real_sha, real_says = snap.payload_upload._sha256_file, snap.prewrite.lstat_says

        def sha(path, *a, **k):
            if str(path).endswith("big1.bin") and target.exists():
                target.unlink()          # a program that saves by deleting first
            return real_sha(path, *a, **k)

        def says(path, *a, **k):
            answer = real_says(path, *a, **k)
            if str(path).endswith("big1.bin") and not target.exists():
                target.write_bytes(new)          # ... and writing again
            return answer
        with unittest.mock.patch.object(snap.payload_upload, "_sha256_file", sha), unittest.mock.patch.object(snap.prewrite, "lstat_says", says):
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 1)
        self.assertIn("being replaced", out + err)
        self.assertEqual(self.snapshot()[0], 0)
        into = self.restore("r")[3]
        self.assertEqual((into / "big1.bin").read_bytes(), new)

    def test_really_deleted_while_the_run_read_the_tree_is_left_out_with_a_note(self):
        self.assertEqual(self.snapshot()[0], 0)
        target = self.src / "big1.bin"
        target.write_bytes(os.urandom(6000))
        real = snap.payload_upload._sha256_file

        def sha(path, *a, **k):
            if str(path).endswith("big1.bin") and target.exists():
                target.unlink()
            return real(path, *a, **k)
        with unittest.mock.patch.object(snap.payload_upload, "_sha256_file", sha):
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
        """A copy is its bytes, a number (that many good bytes a request, then the link drops), ``(number, bytes)`` (the same of other bytes) or ``None`` (not found)."""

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
