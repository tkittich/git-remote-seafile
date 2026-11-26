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
    def test_delete_of_a_missing_name_is_404_by_default_and_200_with_the_fault(self):
        self.assertEqual(self.http.delete(self.url("file", "/nope")).status_code, 404)
        self.stub.faults["delete_missing_ok"] = 1
        self.assertEqual(self.http.delete(self.url("file", "/nope")).status_code, 200)

    def test_delete_of_a_folder_through_the_file_endpoint_removes_the_tree_with_the_fault(self):
        self.files["/d/a.txt"] = b"a"
        self.files["/d/sub/b.txt"] = b"b"
        self.assertEqual(self.http.delete(self.url("file", "/d")).status_code, 404)
        self.stub.faults["delete_dir_via_file"] = 1
        self.assertEqual(self.http.delete(self.url("file", "/d")).status_code, 200)
        self.assertEqual(self.files, {})

    def test_a_rename_of_a_missing_source_is_520_with_the_fault(self):
        form = {"operation": "rename", "newname": "b"}
        self.assertEqual(self.http.post(self.url("file", "/a"), data=form).status_code, 404)
        self.stub.faults["rename_missing_520"] = 1
        self.assertEqual(self.http.post(self.url("file", "/a"), data=form).status_code, 520)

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
        self.assertEqual(self.http.post(self.url("file", "/o"), data={**form, "newname": "y"}).status_code, 404)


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
