"""What the blob tool reuses from Seafile (round 24 follow-up; measured on CE and Pro 13.0.29: tools/probe_reuse.py, probe_reuse2.py): the library's own record of a restore, its trash, its quota.
Run with ``unittest``, not pytest."""

from __future__ import annotations

import pathlib
import hashlib
import io
import sys
import unittest
import unittest.mock
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402
from test_overlay_gc3a import _Auto  # noqa: E402

from git_remote_seafile.blob import overlay_hk as hk  # noqa: E402
from git_remote_seafile.blob import recover  # noqa: E402
from git_remote_seafile.client import SeafileConnectionError  # noqa: E402


class TheRestoreRecord(_Auto):
    def history(self, time_: object, description: str = "Reverted library to status at 2026-12-01 05:47:00.") -> None:
        real = self.store.client._json_or_none

        def answer(path: str, **_kw):
            if "/history/" in path:
                return {"data": [{"commit_id": "c" * 40, "description": description, "time": time_}, {"commit_id": "b" * 40, "description": 'Added "x".', "time": 1}], "more": False}
            return real(path)

        self.store.client._json_or_none = answer                                      # type: ignore[method-assign]

    def test_the_history_must_cover_the_wait_and_a_week_to_the_day(self):
        self.assertEqual([hk.history_allows(days, 14 * hk.DAY)[0] for days in (20, 21, -1, None, 0)], [False, True, True, False, False])

    def test_a_library_restore_inside_the_grace_blocks_freeing_with_the_reason(self):
        h = self.put_and_delete()
        self.due_time()
        newest = max(x.mtime for x in (*self.writer.read_store().layers, *self.writer.read_store().deletes))
        self.history(newest - 100)
        r = self.hk.free()
        self.assertTrue(r.blocked)
        self.assertTrue(any("the library was restored to an older state" in n for n in r.notes), r.notes)
        self.assertEqual(r.deleted, [], "nothing is deleted while a restore is recent")
        self.assertEqual(r.freed_bytes, 0)
        self.assertEqual(r.tombstoned, [], "and nothing is renamed either (round 26: a blocked run could not delete what it renamed, so the tombstone would only be a leftover)")
        self.assertEqual(r.due, [h], "it still says what is due")

    def test_an_old_restore_and_a_history_without_one_block_nothing(self):
        h = self.put_and_delete()
        self.due_time()
        newest = max(x.mtime for x in (*self.writer.read_store().layers, *self.writer.read_store().deletes))
        self.history(newest - hk.GRACE - 1000)
        r = self.hk.free()
        self.assertFalse(r.blocked, r.notes)
        self.assertEqual(r.tombstoned, [h])

    def test_a_commit_time_may_be_an_iso_string_and_a_bad_one_is_ignored(self):
        client = mock.Mock()
        client._json_or_none = lambda path, **_kw: {"data": [{"description": hk.REVERT_PREFIX + " x", "time": "2026-12-01T05:47:00+00:00"}, {"description": "other", "time": "garbage"}]}
        self.assertEqual(hk.last_revert(client, "r"), 1796104020)          # a commit that is not a restore and has no readable time says nothing
        client._json_or_none = lambda path, **_kw: {"data": [{"description": "x"}, {"description": hk.REVERT_PREFIX, "time": "2026-12-01T12:47:00+07:00"}]}
        self.assertEqual(hk.last_revert(client, "r"), 1796104020)          # a time with a zone is that time, not the later of two readings
        client._json_or_none = lambda path, **_kw: {"data": [{"description": hk.REVERT_PREFIX, "time": "garbage"}]}
        with self.assertRaises(hk.HistoryUnanswered):          # round 12, F9: a RESTORE whose time cannot be read was skipped, which read as "no restore" and let freeing go on
            hk.last_revert(client, "r")
        client._json_or_none = lambda path, **_kw: {"data": [{"description": hk.REVERT_PREFIX, "time": "2026-12-01T05:47:00"}]}
        self.assertGreaterEqual(hk.last_revert(client, "r"), 1796104020)          # no zone: the later of UTC and local, never earlier than UTC
        client._json_or_none = lambda path, **_kw: None
        with self.assertRaises(hk.HistoryUnanswered):
            hk.last_revert(client, "r")

    def test_a_restore_behind_the_first_page_is_found(self):
        client = mock.Mock()
        pages = {1: {"data": [{"description": "x", "time": 5000}] * 100, "more": True}, 2: {"data": [{"description": hk.REVERT_PREFIX, "time": 4000}], "more": False}}
        client._json_or_none = lambda path, **_kw: pages[int(path.split("page=")[1].split("&")[0])]
        self.assertEqual(hk.last_revert(client, "r"), 4000)

    def test_a_history_that_does_not_answer_blocks_freeing_with_the_reason(self):
        self.put_and_delete()
        self.due_time()
        real = self.store.client._json_or_none
        self.store.client._json_or_none = lambda path, **_kw: None if "/history/" in path else real(path)      # type: ignore[method-assign]
        r = self.hk.free()
        self.assertTrue(r.blocked)
        self.assertTrue(any("gave no answer" in n for n in r.notes), r.notes)
        self.assertEqual(r.deleted, [])


class TheTrash(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        self.write("a.txt", b"precious")
        self.ok("put", "a.txt")
        self.sha = next(iter(self.writer.read_store().view_entries().values()))[0]
        self.folder = f"{self.store.root}/blobs/{self.sha[:2]}"
        self.blob = f"{self.folder}/{self.sha}"
        self.bytes = self.stub.files[self.rid].pop(self.blob)                         # the object is gone: no tombstone holds it either

    TOMB = "gc-abc123"

    def serve_trash(self, restore: bool = True, name: "str | None" = None, payload: "bytes | None" = None, status: int = 200) -> "list[tuple[str, dict]]":
        name = name or f"{self.sha}.{self.TOMB}"
        calls: "list[tuple[str, dict]]" = []
        real = self.store.client._json_or_none

        def answer(path: str, **_kw):
            if "/trash/" in path:
                return {"data": [{"obj_name": name, "is_dir": False, "commit_id": "d" * 40, "size": len(self.bytes)}], "more": False}
            return real(path)

        class Resp:
            status_code = status

        def put(url, params=None, data=None, timeout=None):
            calls.append((url, dict(data or {})))
            if restore:
                target = f"{self.folder}/{name}"
                self.stub.files[self.rid][target] = payload if payload is not None else self.bytes
                self.stub.birth[(self.rid, target)] = 1000
            return Resp()

        self.store.client._json_or_none = answer                                      # type: ignore[method-assign]
        self.store.client.session.put = put                                           # type: ignore[method-assign]
        return calls

    def test_an_object_only_the_servers_trash_holds_is_restored_by_get(self):
        calls = self.serve_trash()
        (self.home / "a.txt").unlink()
        code, out, err = self.sf("get", "a.txt")
        self.assertEqual(code, 0, err)
        self.assertEqual((self.home / "a.txt").read_bytes(), b"precious")
        self.assertEqual(calls[0][1]["commit_id"], "d" * 40)
        self.assertIn("file/revert", calls[0][0])

    def test_a_trash_that_does_not_give_it_back_is_a_failed_file_not_a_crash(self):
        self.serve_trash(restore=False)
        (self.home / "a.txt").unlink()
        with unittest.mock.patch("sys.stderr", io.StringIO()) as notes:
            code, _o, err = self.sf("get", "a.txt")
        self.assertEqual(code, 4)
        self.assertIn("not in the store", err)
        self.assertIn("answered that it restored", notes.getvalue())

    def test_a_server_that_refuses_the_restore_is_quoted(self):
        """W569: only a request that raised was said; a refusal left "not in the store", which reads as "lost"."""
        for status in (403, 500):
            with self.subTest(status=status):
                self.serve_trash(restore=False, status=status)
                (self.home / "a.txt").unlink(missing_ok=True)
                with unittest.mock.patch("sys.stderr", io.StringIO()) as notes:
                    code, _o, _err = self.sf("get", "a.txt")
                self.assertEqual(code, 4)
                self.assertIn(f"refused to restore {self.sha}.{self.TOMB} from the library's trash (HTTP {status}); it may still be there", notes.getvalue())

    def test_a_deep_verify_after_a_rescue_reads_the_object_it_brought_back(self):
        self.serve_trash()
        code, out, err = self.sf("status", "--verify", "--deep")
        self.assertIn("1 brought back", out, err)
        self.assertNotIn("does not read back", out + err)

    def test_verify_restores_it_too(self):
        self.serve_trash()
        code, out, _e = self.sf("status", "--verify")
        self.assertIn("1 brought back from quarantine", out)

    def test_a_trash_item_under_the_objects_own_name_is_never_brought_back(self):
        calls = self.serve_trash(name=self.sha)                                       # an object a put deleted because it was damaged
        with unittest.mock.patch("sys.stderr", io.StringIO()) as err:
            self.assertFalse(recover.restore_from_trash(self.store, self.sha))
        self.assertEqual(calls, [])
        self.assertIn("that was deleted by hand or because it was damaged", err.getvalue())          # W400: "not in the store" alone, with the bytes in the trash

    def test_a_reverted_file_that_does_not_hash_to_the_name_is_removed_again(self):
        self.serve_trash(payload=b"wrong!!!")
        self.assertFalse(recover.restore_from_trash(self.store, self.sha))
        names = {k.rsplit("/", 1)[1] for k in self.stub.files[self.rid] if k.startswith(self.folder)}
        self.assertNotIn(self.sha, names)
        self.assertNotIn(f"{self.sha}.{self.TOMB}", names)

    def test_a_reverted_file_that_does_not_arrive_is_left_where_it_is(self):
        """It was taken for a wrong one and thrown away again: a file that was not read is not judged (W509)."""
        self.serve_trash()
        with unittest.mock.patch.object(self.store.client, "download_file_to", return_value=False), unittest.mock.patch("sys.stderr", io.StringIO()) as err:
            self.assertFalse(recover.restore_from_trash(self.store, self.sha))
        self.assertIn("could not be read back to be checked", err.getvalue())
        self.assertIn(f"{self.folder}/{self.sha}.{self.TOMB}".replace("//", "/"), self.stub.files[self.rid])

    def test_a_whole_copy_in_the_trash_takes_the_place_of_a_damaged_object(self):
        self.serve_trash()
        plain = f"{self.folder}/{self.sha}".replace("//", "/")
        self.stub.files[self.rid][plain] = b"damaged"
        self.assertFalse(recover.rescue(self.store, self.sha), "nobody has read what is under the name")
        self.assertTrue(recover.rescue(self.store, self.sha, damaged=True))
        self.assertEqual(hashlib.sha256(self.stub.files[self.rid][plain]).hexdigest(), self.sha)
        self.assertIn(b"damaged", self.stub.files[self.rid].values(), "nothing is deleted")

    def test_a_trash_that_does_not_answer_is_false(self):
        self.store.client._json_or_none = lambda path, **_kw: None                          # type: ignore[method-assign]
        self.assertFalse(recover.restore_from_trash(self.store, self.sha))

    def test_no_trash_answer_means_false(self):
        self.assertFalse(recover.restore_from_trash(self.store, self.sha))


class TheQuota(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)

    def test_a_put_that_would_not_fit_the_quota_warns_before_it_uploads(self):
        self.write("a.txt", b"x" * 5000)
        with mock.patch("git_remote_seafile.snapshot.payload_guards._account_quota", return_value=(9000, 10000)):
            code, _o, err = self.sf("put", "a.txt")
        self.assertEqual(code, 0, err)
        self.assertIn("these files are up to", err)
        self.assertIn("of quota left", err)

    def test_an_upload_the_server_cut_on_a_full_quota_is_a_quota_refusal_not_a_network_fault(self):
        self.write("a.txt", b"x" * 100)

        def cut(*a, **k):
            raise SeafileConnectionError("Connection aborted.")

        with mock.patch("git_remote_seafile.snapshot.payload_guards._account_quota", return_value=(990, 1000)), mock.patch("git_remote_seafile.blob.overlay_put.OverlayWriter.put", cut):
            code, _o, err = self.sf("put", "a.txt")
        self.assertEqual(code, 1)
        self.assertIn("the library's quota looks full (990 bytes of 1000 bytes used)", err)
        self.assertIn("free space (sfblob delete PATH, then after its wait: sfblob free) or ask for more quota", err)

    def test_the_same_cut_with_room_left_stays_a_connection_failure_exit_3(self):
        self.write("a.txt", b"x" * 100)

        def cut(*a, **k):
            raise SeafileConnectionError("Connection aborted.")

        with mock.patch("git_remote_seafile.snapshot.payload_guards._account_quota", return_value=(10, 1000)), mock.patch("git_remote_seafile.blob.overlay_put.OverlayWriter.put", cut):
            code, _o, err = self.sf("put", "a.txt")
        self.assertEqual(code, 3)
        self.assertIn("check your network connection", err)

    def test_status_shows_the_quota_of_the_owner(self):
        with mock.patch("git_remote_seafile.snapshot.payload_guards._account_quota", return_value=(3 * 1024 ** 3, 10 * 1024 ** 3)):
            out = self.ok("status")
        self.assertIn("quota: 3.0 GiB of 10.0 GiB used", out)

    def test_status_says_when_the_library_was_restored_recently(self):
        self.write("a.txt")
        self.ok("put", "a.txt")
        floor = max(x.mtime for x in self.writer.read_store().layers)
        with mock.patch("git_remote_seafile.blob.overlay_hk.last_revert", return_value=floor - 60):
            code, out, err = self.sf("status")
        self.assertIn("the library was restored to an older state on", err)


if __name__ == "__main__":
    unittest.main()
