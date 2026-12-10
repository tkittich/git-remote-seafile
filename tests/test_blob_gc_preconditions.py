"""What ``gc`` needs from the code before it may delete anything (PROTOCOL.md sections 9 and 10, STORE.md D6; round 9).

Each test fails when the thing it names is removed: ``unpin`` by exact file name (Opus P3), a pin folder that vanished is not an empty
pin (Opus P4), and a fresh listing carries a nonce and the ``put --pin`` presence check asks for one (the rule ``put_fresh``).
"""

from __future__ import annotations

import pathlib
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_blob_store import SHA, ROOT, StoreCase  # noqa: E402

from git_remote_seafile.blob import pins, refs, store  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402


class _InitialisedStore(StoreCase):
    """A store with its marker (the first ``put`` creates it), so that pins can be written."""

    def setUp(self) -> None:
        super().setUp()
        self.store.put(self.source)


class UnpinTests(_InitialisedStore):
    def test_a_pin_written_after_unpins_listing_survives_and_keeps_the_folder(self):
        ref = refs.full(f"sha256:{SHA}")
        pins.write(self.store, "keep", [ref])
        late: "list[str]" = []
        real_list = self.store._list
        calls = {"n": 0}

        def list_then_a_pin_is_written(path: str, **kwargs):
            entries = real_list(path, **kwargs)
            calls["n"] += 1
            if calls["n"] == 2 and not late:          # the listing of the pin's own folder, before unpin deletes its files
                late.append(pins.write(self.store, "keep", [refs.full("sha256:" + "ab" * 32)]))
            return entries

        with patch.object(self.store, "_list", list_then_a_pin_is_written):
            self.assertTrue(pins.remove(self.store, "keep"))
        left = pins.read_all(self.store)
        self.assertEqual({r.hex for r in left["keep"]}, {"ab" * 32})          # the late pin is still there

    def test_unpin_of_a_pin_with_nothing_racing_removes_the_folder_too(self):
        pins.write(self.store, "keep", [refs.full(f"sha256:{SHA}")])
        self.assertTrue(pins.remove(self.store, "keep"))
        self.assertNotIn("keep", pins.read_all(self.store))
        self.assertFalse(pins.remove(self.store, "keep"))


class VanishedPinFolderTests(_InitialisedStore):
    def test_strict_reading_stops_for_a_pin_folder_that_was_listed_and_is_gone(self):
        pins.write(self.store, "keep", [refs.full(f"sha256:{SHA}")])
        with patch.object(self.store, "_list_or_none", return_value=None):
            with self.assertRaises(store.StoreError) as caught:
                pins.read_all(self.store, strict=True)
        self.assertIn("is gone", str(caught.exception))

    def test_plain_reading_shows_the_pins_that_remain(self):
        pins.write(self.store, "keep", [refs.full(f"sha256:{SHA}")])
        with patch.object(self.store, "_list_or_none", return_value=None):
            self.assertEqual(pins.read_all(self.store), {"keep": []})          # `pin ls` need not stop for a race

    def test_the_client_tells_a_missing_folder_from_an_empty_one(self):
        pins.write(self.store, "present", [refs.full(f"sha256:{SHA}")])
        self.assertIsInstance(self.client.list_dir_checked(self.rid, f"{ROOT}/pins/present"), list)
        self.assertIsNone(self.client.list_dir_checked(self.rid, f"{ROOT}/pins/absent"))
        self.assertEqual(self.client.list_dir(self.rid, f"{ROOT}/pins/absent"), [])          # the old answer, for callers that want it

    def test_gc_reads_the_pins_strictly(self):
        from git_remote_seafile.blob import gcreport
        seen = {}
        real = pins.read_all

        def spy(st, **kwargs):
            seen.update(kwargs)
            return real(st, **kwargs)

        self.store.put(self.source)
        with patch.object(pins, "read_all", spy):
            gcreport.scan(self.store)
        self.assertEqual(seen, {"strict": True})


class FreshListingTests(_InitialisedStore):
    def _urls(self, call):
        client = self.store.client
        seen: "list[tuple[str, dict]]" = []
        real = client.session.get

        def spy(url, **kwargs):
            seen.append((url, kwargs))
            return real(url, **kwargs)

        with patch.object(client.session, "get", spy):
            call()
        return seen

    def test_a_fresh_listing_carries_a_nonce_and_asks_for_no_cache_and_each_one_differs(self):
        seen = self._urls(lambda: [self.store.client.list_dir(self.store.repo_id, "/", fresh=True) for _ in range(2)])
        urls = [u for u, _ in seen if "/dir/?p=" in u]
        self.assertEqual(len(urls), 2)
        self.assertTrue(all("&_=" in u for u in urls))
        self.assertNotEqual(urls[0], urls[1])
        self.assertTrue(all(kw.get("headers", {}).get("Cache-Control") == "no-cache" for u, kw in seen if "/dir/?p=" in u))

    def test_an_ordinary_listing_is_asked_afresh_too(self):
        # From the 0.10 line: the git helper decides from every listing (who holds the lock, what a ref
        # says), so none may be answered from a cache.
        seen = self._urls(lambda: self.store.client.list_dir(self.store.repo_id, "/"))
        urls = [u for u, _ in seen if "/dir/?p=" in u]
        self.assertTrue(urls and all("&_=" in u for u in urls))

    def test_put_with_a_pin_decides_presence_from_a_fresh_listing(self):
        # Rule ``put_fresh`` (PROTOCOL.md section 9): F1 is read-your-writes within one folder, so the write of the pin in pins/
        # does not freshen the listing of blobs/<xx>/; behind a caching proxy that listing can still show the old state (section 10, M2).
        seen = self._urls(lambda: self.store.put(self.source, pin="keep"))
        blob_listings = [u for u, _ in seen if "/dir/?p=" in u and f"/blobs/{SHA[:2]}" in u]
        self.assertTrue(blob_listings)
        # the presence decision (the first listing, after the pin was written) and the proof after an upload (the last) ask for a
        # fresh one; the listings in between belong to the commit rule, which follows its own writes in the same folder (F1)
        self.assertIn("&_=", blob_listings[0], blob_listings)
        self.assertIn("&_=", blob_listings[-1], blob_listings)

    def test_put_without_a_pin_also_asks_afresh(self):
        seen = self._urls(lambda: self.store.put(self.source))
        first = [u for u, _ in seen if "/dir/?p=" in u and f"/blobs/{SHA[:2]}" in u][0]
        self.assertIn("&_=", first)


class TypedDeleteTests(_InitialisedStore):
    """C2a: a delete that must never take a folder (PROTOCOL.md F5: ``DELETE`` through ``/file/`` removes a folder's whole tree)."""

    def test_a_file_is_deleted_and_a_missing_name_says_so(self):
        folder = f"{ROOT}/blobs/ab"
        self.client.upload_file(self.rid, folder, "x.gc-run1", b"bytes", replace=True)
        self.assertTrue(self.client.delete_file_checked(self.rid, f"{folder}/x.gc-run1"))
        self.assertFalse(self.client.delete_file_checked(self.rid, f"{folder}/x.gc-run1"))

    def test_a_folder_that_holds_the_name_is_never_deleted(self):
        from git_remote_seafile.client import NotAFileError
        folder = f"{ROOT}/blobs/ab"
        self.client.upload_file(self.rid, f"{folder}/x.gc-run1", "inside", b"precious", replace=True)
        with self.assertRaises(NotAFileError):
            self.client.delete_file_checked(self.rid, f"{folder}/x.gc-run1")
        self.assertIn(f"{folder}/x.gc-run1/inside", self.stub.files[self.rid])          # the tree is intact

    def test_the_untyped_delete_does_take_the_folder_which_is_why_there_is_a_typed_one(self):
        folder = f"{ROOT}/blobs/ab"
        self.client.upload_file(self.rid, f"{folder}/x.gc-run1", "inside", b"precious", replace=True)
        self.client.delete_entry(self.rid, f"{folder}/x.gc-run1")
        self.assertNotIn(f"{folder}/x.gc-run1/inside", self.stub.files[self.rid])


class ClientIsUnchangedForPlainCallers(unittest.TestCase):
    def test_list_dir_asks_for_a_listing_no_cache_can_answer(self):
        client = SeafileClient(server_url="https://seafile.example.com", token="t")
        client.session.get = MagicMock(return_value=MagicMock(status_code=200, json=lambda: [], text="[]", headers={}))  # type: ignore[method-assign]
        client.list_dir("repo1", "/x")
        client.session.get.assert_called_once()
        (url,), kwargs = client.session.get.call_args
        self.assertTrue(url.startswith("https://seafile.example.com/api2/repos/repo1/dir/?p=/x&_="), url)
        self.assertEqual(kwargs, {"timeout": client.timeout, "headers": {"Cache-Control": "no-cache"}})


if __name__ == "__main__":
    unittest.main()
