"""The stub answers as the real server does, where that was measured (PLAN_0.12 C1; PROTOCOL.md F2 to F9, F14).

Each fault is a switch on ``SeafileStub.faults``: the stub's default stays lenient, so older tests are unchanged, and a test of
the 0.12 protocol turns on the answers it must not assume away.  The last two classes are C1's own acceptance: a request held
between two steps while another writer runs (``SeafileStub.pause``), on code that exists today.
"""

from __future__ import annotations

import email.utils
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest

import requests

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import SeafileStub  # noqa: E402

from git_remote_seafile.blob import cache as cache_mod  # noqa: E402
from git_remote_seafile.blob import pins, refs, store  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

ROOT = "/fidelity"


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.stub = SeafileStub().start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.stub.stop()

    def setUp(self) -> None:
        self.stub.reset()
        self.http = requests.Session()
        self.http.trust_env = False          # no proxy for the loopback stub
        self.client = SeafileClient(server_url=self.stub.base_url, token="t")
        self.rid = self.client.get_repo_id("testlib")
        self.files = self.stub.files.setdefault(self.rid, {})

    def url(self, kind: str, path: str, extra: str = "") -> str:
        return f"{self.stub.base_url}/api2/repos/{self.rid}/{kind}/?p={path}{extra}"


class DeleteAndRenameTests(Base):
    def test_delete_of_a_missing_name_is_200_by_default_as_measured_and_404_with_the_fault(self):
        """Round 20 (GLM): F5 measured 200; the lenient 404 is the fault now (a delete of a renamed-away tombstone must be harmless by answer)."""
        self.assertEqual(self.http.delete(self.url("file", "/nope")).status_code, 200)
        self.stub.faults["delete_missing_404"] = 1
        self.assertEqual(self.http.delete(self.url("file", "/nope")).status_code, 404)

    def test_delete_of_a_folder_through_the_file_endpoint_removes_the_tree_by_default_as_measured(self):
        """F5, measured on CE 13.0.29: a ``DELETE`` through ``/file/`` of a folder removes the tree and answers 200 (round 20: the default, as the real server does)."""
        self.files["/d/a.txt"] = b"a"
        self.files["/d/sub/b.txt"] = b"b"
        self.assertEqual(self.http.delete(self.url("file", "/d")).status_code, 200)
        self.assertEqual(self.files, {})
        self.files["/d/a.txt"] = b"a"
        self.stub.faults["delete_dir_404"] = 1
        self.assertEqual(self.http.delete(self.url("file", "/d")).status_code, 200)
        self.assertEqual(sorted(self.files), ["/d/a.txt"], "the lenient stub leaves the folder alone")

    def test_a_rename_of_a_missing_source_is_520_by_default_as_measured(self):
        form = {"operation": "rename", "newname": "b"}
        self.assertEqual(self.http.post(self.url("file", "/a"), data=form).status_code, 520)
        self.stub.faults["rename_missing_404"] = 1
        self.assertEqual(self.http.post(self.url("file", "/a"), data=form).status_code, 404)

    def test_rename_lost_answers_success_and_moves_nothing(self):
        self.files["/a.txt"] = b"x"
        self.stub.faults["rename_lost"] = "a.txt"
        response = self.http.post(self.url("file", "/a.txt"), data={"operation": "rename", "newname": "b.txt"}, allow_redirects=False)
        self.assertEqual(response.status_code, 301)
        self.assertEqual(sorted(self.files), ["/a.txt"])

    def test_rename_answer_lost_moves_and_answers_an_error(self):
        self.files["/a.txt"] = b"x"
        self.stub.faults["rename_answer_lost"] = "a.txt"
        self.assertEqual(self.http.post(self.url("file", "/a.txt"), data={"operation": "rename", "newname": "b.txt"}, allow_redirects=False).status_code, 500)
        self.assertEqual(sorted(self.files), ["/b.txt"])

    def test_rename_lands_copy_answers_the_asked_name_and_stores_a_numbered_one(self):
        self.files["/a.txt"] = b"x"
        self.stub.faults["rename_lands_copy"] = "a.txt"
        response = self.http.post(self.url("file", "/a.txt"), data={"operation": "rename", "newname": "b.txt"}, allow_redirects=False)
        self.assertIn("b.txt", response.headers["Location"])
        self.assertEqual(sorted(self.files), ["/b (1).txt"])

    def test_a_folders_id_changes_on_every_write_even_one_that_is_undone(self):
        """Round 20 (GLM run F, F7): the content-only id came back to its old value after a rename and its reverse."""
        self.stub.faults["listing_ids"] = 1
        self.client.upload_file(self.rid, "/d", "a.txt", b"x")
        before = self.stub.dir_id(self.rid, "/d")
        self.client.rename_entry_result(self.rid, "/d/a.txt", "b.txt")
        self.client.rename_entry_result(self.rid, "/d/b.txt", "a.txt")
        self.assertNotEqual(self.stub.dir_id(self.rid, "/d"), before)
        self.assertEqual(self.stub.dir_id(self.rid, "/d"), self.stub.dir_id(self.rid, "/d"))

    def test_a_folder_with_one_subfolder_does_not_share_its_childs_id(self):
        """Round 20 (Gemini): ``layers/`` holding only ``0/`` hashed to the same id as ``layers/0/``."""
        self.client.upload_file(self.rid, "/d/0", "a.txt", b"x")
        self.assertNotEqual(self.stub.dir_id(self.rid, "/d"), self.stub.dir_id(self.rid, "/d/0"))

    def test_oid_drop_nth_answers_one_listing_without_its_header(self):
        self.stub.faults["listing_ids"] = 1
        self.client.upload_file(self.rid, "/d", "a.txt", b"x")
        self.stub.faults["oid_drop_nth"] = self.stub.dir_calls + 1
        listing = self.client.list_dir_checked(self.rid, "/d", fresh=True)
        self.assertIsNotNone(listing)

    def test_a_rename_is_by_default_a_301_with_the_landing_in_location_and_the_client_reads_it(self):
        self.files["/a.txt"] = b"x"
        self.assertEqual(self.client.rename_entry_result(self.rid, "/a.txt", "b.txt"), (200, "b.txt"))
        self.assertEqual(sorted(self.files), ["/b.txt"])
        response = self.http.post(self.url("file", "/b.txt"), data={"operation": "rename", "newname": "c.txt"},
                                  allow_redirects=False)
        self.assertEqual(response.status_code, 301)
        self.assertIn("p=//c.txt", response.headers["Location"])          # seahub's form at the root

    def test_the_old_200_with_a_download_url_is_still_understood_behind_a_fault(self):
        self.files["/a.txt"] = b"x"
        self.stub.faults["rename_200_url"] = 1
        self.assertEqual(self.client.rename_entry_result(self.rid, "/a.txt", "b.txt"), (200, "b.txt"))

    def test_two_renames_of_one_source_both_win_with_the_fault(self):
        self.files["/o"] = b"object"
        form = {"operation": "rename"}
        self.stub.faults["rename_both_win"] = 1
        first = self.http.post(self.url("file", "/o"), data={**form, "newname": "o.gc-aaaa"})
        second = self.http.post(self.url("file", "/o"), data={**form, "newname": "o.gc-bbbb"})
        self.assertEqual((first.status_code, second.status_code), (200, 200))
        self.assertEqual(sorted(self.files), ["/o.gc-aaaa", "/o.gc-bbbb"])

    def test_by_default_the_second_rename_finds_nothing(self):
        self.files["/o"] = b"object"
        form = {"operation": "rename"}
        self.assertEqual(self.http.post(self.url("file", "/o"), data={**form, "newname": "x"}).status_code, 200)
        self.assertEqual(self.http.post(self.url("file", "/o"), data={**form, "newname": "y"}).status_code, 520)


class UploadAndListingTests(Base):
    def _upload(self, parent: str):
        return self.http.post(f"{self.stub.base_url}/upload/{self.rid}/tok", data={"parent_dir": parent},
                              files={"file": ("a.bin", b"payload")})

    def test_an_upload_into_a_missing_parent_is_400_with_the_fault(self):
        self.assertEqual(self._upload("/missing/dir").status_code, 200)
        self.files.clear()
        self.stub.faults["strict_parent"] = 1
        self.assertEqual(self._upload("/missing/dir").status_code, 400)
        self.files["/there/x"] = b"x"
        self.assertEqual(self._upload("/there").status_code, 200)

    def test_a_recursive_listing_of_files_names_each_files_folder(self):
        self.files["/a/b/c.txt"] = b"c"
        self.files["/a/d.txt"] = b"dd"
        listed = self.http.get(self.url("dir", "/a", "&recursive=1&t=f")).json()
        self.assertEqual(sorted((e["parent_dir"], e["name"], e["size"]) for e in listed),
                         [("/a/", "d.txt", 2), ("/a/b/", "c.txt", 1)])

    def test_a_directory_id_changes_only_when_something_under_it_changes(self):
        self.stub.faults["listing_ids"] = 1
        self.files["/s/pins/p/1.refs"] = b"one"
        self.files["/s/blobs/aa/x"] = b"object"

        def pins_id() -> str:
            entries = self.http.get(self.url("dir", "/s")).json()
            return next(e["id"] for e in entries if e["name"] == "pins")

        before = pins_id()
        self.files["/s/blobs/aa/y"] = b"another object"          # elsewhere: the pins id stays
        self.assertEqual(pins_id(), before)
        self.files["/s/pins/p/2.refs"] = b"two"
        changed = pins_id()
        self.assertNotEqual(changed, before)
        del self.files["/s/pins/p/2.refs"]
        self.assertEqual(pins_id(), before)          # content addressed: back to the same value

    def test_oid_answers_uptodate_when_the_id_is_current(self):
        self.stub.faults["listing_ids"] = 1
        self.files["/s/pins/p/1.refs"] = b"one"
        current = self.stub.dir_id(self.rid, "/s/pins")
        response = self.http.get(self.url("dir", "/s/pins", f"&oid={current}"))
        self.assertEqual(response.json(), "uptodate")
        self.assertEqual(response.headers["oid"], current)
        self.assertIsInstance(self.http.get(self.url("dir", "/s/pins", "&oid=stale")).json(), list)

    def test_equal_bytes_have_equal_file_ids_and_other_bytes_do_not(self):
        self.stub.faults["listing_ids"] = 1
        self.files["/a/x"] = b"same"
        self.files["/b/y"] = b"same"
        self.files["/c/z"] = b"samf"
        ids = {p: self.http.get(self.url("dir", p)).json()[0]["id"] for p in ("/a", "/b", "/c")}
        self.assertEqual(ids["/a"], ids["/b"])
        self.assertNotEqual(ids["/a"], ids["/c"])

    def test_the_date_header_can_be_moved(self):
        self.stub.faults["date_skew"] = 7200
        stamp = email.utils.parsedate_to_datetime(self.http.get(self.url("dir", "/")).headers["Date"]).timestamp()
        self.assertGreater(stamp - time.time(), 7000)


class StampsAndCopiesTests(Base):
    """Round 18 (Opus S1 to S5, Gemini S1 to S8): each stub feature the overlay tests lean on has a test of its own, against what PROTOCOL F15, F19, F20, F25, F28 measured."""

    def upload(self, name: str, data: bytes, replace: int = 0) -> None:
        self.client.upload_file(self.rid, "/d", name, data, replace=bool(replace))

    def listing(self) -> "dict[str, dict]":
        return {e["name"]: e for e in self.client.list_dir_checked(self.rid, "/d", fresh=True) or []}

    def test_a_third_replace_0_upload_is_numbered_again_and_every_copy_is_kept(self):
        self.stub.clock = 1000
        self.stub.faults["replace_copies"] = 1
        for i, t in enumerate((1000, 1010, 1020)):
            self.stub.clock = t
            self.upload("x.undo", f"v{i}".encode())
        names = self.listing()
        self.assertEqual(sorted(names), ["x (1).undo", "x (2).undo", "x.undo"])
        self.assertEqual([names[n]["mtime"] for n in ("x.undo", "x (1).undo", "x (2).undo")], [1000, 1010, 1020])          # the second copy is not restamped (F19, F28)

    def test_replace_0_onto_a_taken_name_keeps_both_with_no_fault_armed(self):
        """Round 19 (Opus): the numbering was behind the ``replace_copies`` fault, so the default stub overwrote, the opposite of F19."""
        self.stub.clock = 1000
        self.upload("y.undo", b"one")
        self.upload("y.undo", b"two")
        names = self.listing()
        self.assertEqual(sorted(names), ["y (1).undo", "y.undo"])

    def test_a_stored_time_of_zero_is_a_time(self):
        self.stub.clock = 1000
        self.upload("z.txt", b"z")
        self.stub.mtimes[(self.rid, "/d/z.txt")] = 0
        self.assertEqual(self.listing()["z.txt"]["mtime"], 0)

    def test_listing_a_seeded_file_does_not_change_its_folders_id(self):
        """Round 19 (Opus O6): with a clock set, the id covers the files' birth times, and a seeded file had none until it was first listed."""
        self.stub.clock = 1000
        self.stub.faults["listing_ids"] = 1
        self.stub.files[self.rid]["/d/seed.txt"] = b"seed"
        before = self.stub.dir_id(self.rid, "/d")
        self.listing()
        self.assertEqual(self.stub.dir_id(self.rid, "/d"), before)

    def test_a_lagged_listing_does_not_hide_another_threads_write(self):
        """Round 19 (Opus O5, Gemini): the replica's view was a swap of the shared tables, so a write made while a lagged listing was served vanished after it."""
        import threading
        self.stub.clock = 1000
        self.upload("a.txt", b"a")
        snap = self.stub.snapshot()
        self.stub.lagging_replica(snap, lambda p, a: p == "/d")
        seen = {}
        gate, resumed = threading.Event(), threading.Event()
        real = self.stub.list_dir

        def slow(repo_id, path):
            out = real(repo_id, path)
            if path == "/d" and not gate.is_set():
                gate.set()
                resumed.wait(5)                                   # hold the lagged listing open while another thread writes
            return out

        self.stub.list_dir = slow                                 # type: ignore[method-assign]
        t = threading.Thread(target=lambda: seen.update(names=sorted(self.listing())))
        t.start()
        gate.wait(5)
        self.client.upload_file(self.rid, "/d", "b.txt", b"b", replace=False)
        resumed.set()
        t.join(10)
        self.stub.list_dir = real                                 # type: ignore[method-assign]
        self.stub.lag.clear()
        self.assertEqual(seen["names"], ["a.txt"])
        self.assertEqual(sorted(self.listing()), ["a.txt", "b.txt"], "the write made during the lagged listing is gone")

    def test_a_fault_armed_on_a_name_still_matches_when_the_server_stored_a_numbered_copy(self):
        self.stub.clock = 1000
        self.stub.faults["replace_copies"] = 1
        self.upload("a.undo", b"first")
        self.stub.faults["drop_upload"] = "a.undo"
        self.upload("a.undo", b"second")
        self.assertEqual(sorted(self.listing()), ["a.undo"])
        self.assertNotIn("drop_upload", self.stub.faults)

    def test_the_date_header_follows_the_servers_clock_not_this_machines(self):
        self.stub.clock = 1000
        r = self.http.get(self.url("dir", "/"))
        got = email.utils.parsedate_to_datetime(r.headers["Date"]).timestamp()
        self.assertAlmostEqual(got, 1000, delta=1)

    def test_a_rename_and_a_copy_keep_the_listed_time(self):
        self.stub.clock = 1000
        self.upload("f", b"bytes")
        self.stub.clock = 5000
        self.client.rename_entry_result(self.rid, "/d/f", "g")
        self.assertEqual(self.listing()["g"]["mtime"], 1000)

    def test_a_persistent_stamp_skew_applies_to_every_upload_whose_path_matches_and_to_no_other(self):
        self.stub.clock = 1000
        self.stub.faults["stamp_skew"] = ("late", 500)
        self.upload("late.bin", b"1")
        self.upload("late2.bin", b"2")
        self.upload("on-time.bin", b"3")
        names = self.listing()
        self.assertEqual([names["late.bin"]["mtime"], names["late2.bin"]["mtime"], names["on-time.bin"]["mtime"]], [1500, 1500, 1000])

    def test_a_deleted_name_keeps_no_listed_time(self):
        self.stub.clock = 1000
        self.upload("f", b"old")
        self.client.delete_file_checked(self.rid, "/d/f")
        self.stub.clock = 2000
        self.upload("f", b"new")
        self.assertEqual(self.listing()["f"]["mtime"], 2000)

    def test_a_directory_id_changes_when_a_listed_time_does(self):
        self.stub.clock = 1000
        self.upload("f", b"same")
        before = self.stub.dir_id(self.rid, "/d")
        self.stub.clock = 2000
        self.stub.birth[(self.rid, "/d/f")] = 2000                      # the same bytes, stamped again
        self.assertNotEqual(self.stub.dir_id(self.rid, "/d"), before)

    def test_the_library_history_length_is_answered_and_defaults_to_full_history(self):
        self.assertEqual(self.client.get_history_limit(self.rid), -1)
        self.stub.faults["keep_days"] = 30
        self.assertEqual(self.client.get_history_limit(self.rid), 30)

    def test_a_delete_that_keeps_a_copy_answers_200_and_deletes_nothing_once(self):
        self.upload("f", b"x")
        self.stub.faults["delete_keeps_copy"] = "/d/f"
        self.client.delete_file_checked(self.rid, "/d/f")
        self.assertIn("f", self.listing())

    def test_a_lagging_replica_answers_a_consistent_old_listing_whose_ids_pass_the_chain(self):
        self.stub.clock = 1000
        self.upload("f", b"old")
        snap = self.stub.snapshot()
        self.stub.faults["listing_ids"] = 1
        old_id = self.stub.dir_id(self.rid, "/d")
        self.upload("g", b"new")
        self.stub.lagging_replica(snap, lambda path, actor: path == "/d")
        r = self.http.get(self.url("dir", "/d"))
        self.assertEqual(sorted(e["name"] for e in r.json()), ["f"])
        self.assertEqual(r.headers.get("oid"), old_id)                  # its id is the snapshot's own: the chain passes, only the witness in the same root catches it
        self.stub.lag.clear()
        self.assertEqual(sorted(e["name"] for e in self.http.get(self.url("dir", "/d")).json()), ["f", "g"])


class InterleavingTests(Base):
    """C1's acceptance: a request held between two steps of code that exists today, while another writer runs."""

    def setUp(self) -> None:
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.work = pathlib.Path(self._tmp.name)
        self.cache = cache_mod.Cache(self.work / "cache")
        self.data = os.urandom(3000)
        self.source = self.work / "data.bin"
        self.source.write_bytes(self.data)

    def store(self) -> store.Store:
        return store.Store(SeafileClient(server_url=self.stub.base_url, token="t"), self.rid, ROOT, self.cache)

    def test_two_puts_of_one_object_with_one_held_between_its_listing_and_its_upload(self):
        first, second = self.store(), self.store()
        first.check_root(create=True)          # the marker's own upload must not be the one that is held
        hold = self.stub.pause("POST", "/upload/")
        outcome: dict[str, object] = {}

        def run() -> None:
            try:
                outcome["put"] = first.put(self.source)
            except Exception as exc:          # reported by the assertion below
                outcome["error"] = exc

        worker = threading.Thread(target=run)
        worker.start()
        self.assertTrue(hold.reached.wait(10), "the first put never reached its upload")
        done = second.put(self.source)          # a whole put while the first waits
        self.assertTrue(done.uploaded)
        hold.release()
        worker.join(20)
        self.assertNotIn("error", outcome)
        ref = refs.full(f"sha256:{done.ref.hex}")
        names = sorted(n for n in self.files if "/blobs/" in n)
        self.assertEqual(names, [f"{ROOT}/blobs/{ref.hex[:2]}/{ref.hex}"])          # one object, no temporary, no copy
        self.assertEqual(self.files[names[0]], self.data)

    def test_a_pin_held_between_its_write_and_its_listing_while_the_pin_is_removed(self):
        base = self.store()
        base.put(self.source)
        ref = refs.full(f"sha256:{__import__('hashlib').sha256(self.data).hexdigest()}")
        hold = self.stub.pause("GET", "/blobs/")          # the listing `pin` does after it wrote
        outcome: dict[str, object] = {}

        def run() -> None:
            try:
                pins.write(base, "keep", [ref])
                outcome["exists"] = base.exists(ref)
            except Exception as exc:
                outcome["error"] = exc

        worker = threading.Thread(target=run)
        worker.start()
        self.assertTrue(hold.reached.wait(10), "the pin never reached its listing")
        self.assertTrue(pins.remove(self.store(), "keep"))          # `unpin` while it waits
        hold.release()
        worker.join(20)
        self.assertNotIn("error", outcome)
        self.assertTrue(outcome["exists"])
        self.assertEqual(pins.read_all(self.store()), {})          # the later one won: no pin


if __name__ == "__main__":
    unittest.main()
