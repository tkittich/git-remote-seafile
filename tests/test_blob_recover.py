"""``gc --recover``: finish what an interrupted gc left (STORE.md D6 rule 9; PROTOCOL.md section 5, "gc killed after step 1")."""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_blob_cli import CliCase  # noqa: E402
from test_blob_store import DATA, ROOT, SHA, StoreCase  # noqa: E402

from git_remote_seafile.blob import gcreport, pins, recover, refs  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

REF = refs.full(f"sha256:{SHA}")
FOLDER = f"{ROOT}/blobs/{SHA[:2]}"


class RecoverTests(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.store.put(self.source)                         # the object, and the marker
        self.stub.faults["listing_ids"] = 1                 # the oid header and the entries' file ids, as Seafile sends them

    def tombstone(self, run: str = "a1b2c3") -> str:
        name = f"{SHA}.gc-{run}"
        status, landing = self.client.rename_entry_result(self.rid, f"{FOLDER}/{SHA}", name)
        self.assertIn(status, (200, 201, 301))
        self.assertIn(f"{FOLDER}/{name}", self.stub.files[self.rid])
        return name

    def files(self) -> "set[str]":
        return {k for k in self.stub.files[self.rid] if k.startswith(FOLDER)}

    def test_a_rescue_that_does_not_land_never_deletes_the_numbered_tombstone_it_was_renaming(self):
        """Round 23 (Gemini 1.3.1): the clean-up of a ``<sha> (N)`` copy matched the tombstone itself when that was numbered, and deleted the only copy of the object."""
        name = f"{SHA} (1).gc-a1b2c3"
        self.stub.files[self.rid][f"{FOLDER}/{name}"] = self.stub.files[self.rid].pop(f"{FOLDER}/{SHA}")
        self.stub.birth[(self.rid, f"{FOLDER}/{name}")] = 1000
        self.stub.faults["rename_lost"] = SHA[:8]                    # the answer comes, the rename does not happen
        listing = self.store._listing(FOLDER, fresh=True)
        entry = next(e for e in listing.entries if e["name"] == name)
        rec = recover.Recovery()
        recover._rename_back(self.store, FOLDER, name, SHA, entry, rec)
        self.assertEqual(rec.failed, [name])
        self.assertEqual(self.files(), {f"{FOLDER}/{name}"}, "the bytes are still there, under the name they had")
        self.assertEqual(self.stub.files[self.rid][f"{FOLDER}/{name}"], DATA)

    def test_a_rescue_onto_a_damaged_object_keeps_the_numbered_copy_that_is_the_only_good_one(self):
        """Round 24 (Opus): ``<sha>`` is taken by a file with another id when the rename lands, so the good bytes sit under ``<sha> (1)``; they are not a duplicate and are never deleted."""
        tomb = f"{SHA}.gc-a1b2c3"
        self.stub.files[self.rid][f"{FOLDER}/{tomb}"] = self.stub.files[self.rid].pop(f"{FOLDER}/{SHA}")
        self.stub.birth[(self.rid, f"{FOLDER}/{tomb}")] = 1000
        entry = next(e for e in self.store._listing(FOLDER, fresh=True).entries if e["name"] == tomb)
        self.stub.files[self.rid][f"{FOLDER}/{SHA}"] = DATA[:-1] + bytes([DATA[-1] ^ 1])          # a damaged object appears under the hash name before the rename
        self.stub.birth[(self.rid, f"{FOLDER}/{SHA}")] = 1001
        rec = recover.Recovery()
        recover._rename_back(self.store, FOLDER, tomb, SHA, entry, rec)
        self.assertEqual(rec.failed, [tomb])
        self.assertTrue(any(v == DATA for k, v in self.stub.files[self.rid].items() if k.startswith(FOLDER)), "the only good copy of the object was deleted")

    def test_a_rename_that_lands_as_a_numbered_copy_beside_the_same_object_is_cleaned_up(self):
        """The case the clean-up is for: ``<sha>`` is listed with the tombstone's id, so the numbered copy is a duplicate."""
        tomb = f"{SHA}.gc-a1b2c3"
        good = self.stub.files[self.rid][f"{FOLDER}/{SHA}"]
        self.stub.files[self.rid][f"{FOLDER}/{tomb}"] = good
        self.stub.birth[(self.rid, f"{FOLDER}/{tomb}")] = 1000
        entry = next(e for e in self.store._listing(FOLDER, fresh=True).entries if e["name"] == tomb)
        rec = recover.Recovery()
        recover._rename_back(self.store, FOLDER, tomb, SHA, entry, rec)           # the object is back under its name already: the rename lands as ``<sha> (1)``
        left = sorted(k.rsplit("/", 1)[1] for k in self.stub.files[self.rid] if k.startswith(FOLDER))
        self.assertEqual((left, rec.renamed_back, rec.failed), ([SHA], [SHA], []), "the duplicate numbered copy is removed")

    def test_a_pinned_tombstone_whose_object_is_absent_is_renamed_back(self):
        pins.write(self.store, "keep", [REF])
        self.tombstone()
        report = recover.recover(self.store)
        self.assertEqual(report.renamed_back, [SHA])
        self.assertEqual(self.files(), {f"{FOLDER}/{SHA}"})
        self.assertEqual(self.stub.files[self.rid][f"{FOLDER}/{SHA}"], DATA)
        self.assertTrue(report.clean)

    def test_a_tombstone_the_server_numbered_is_still_a_tombstone(self):
        """A rename onto a taken tombstone name lands as ``<sha> (1).gc-<run>`` (the server numbers before the last dot: F2, F19): the parsers must know it (round 18, D49)."""
        pins.write(self.store, "keep", [REF])
        self.tombstone()
        numbered = f"{SHA} (1).gc-a1b2c3"
        self.client.upload_file(self.rid, FOLDER, numbered, b"other", replace=True)
        self.stub.files[self.rid].pop(f"{FOLDER}/{SHA}.gc-a1b2c3")
        report = recover.recover(self.store)
        self.assertEqual(report.unpinned, [])
        self.assertTrue(recover.TOMBSTONE.match(numbered) and gcreport._NEWER_TOMBSTONE.fullmatch(numbered))
        self.assertEqual(report.renamed_back + report.failed, [SHA] if report.renamed_back else [numbered])

    def test_two_tombstones_of_one_object_are_one_rename_and_one_duplicate_not_a_failure(self):
        """Round 19 (Gemini): ``by_name`` was built once, so the second tombstone was renamed onto a name the first had just taken and recorded as failed."""
        pins.write(self.store, "keep", [REF])
        name = self.tombstone("a1b2c3")
        numbered = f"{SHA} (1).gc-a1b2c3"
        self.stub.files[self.rid][f"{FOLDER}/{numbered}"] = self.stub.files[self.rid][f"{FOLDER}/{name}"]
        report = recover.recover(self.store)
        self.assertEqual(report.failed, [], report)
        self.assertEqual(report.renamed_back, [SHA])
        self.assertEqual(self.files(), {f"{FOLDER}/{SHA}"})

    def test_the_soak_reads_a_tombstones_object_with_the_one_parser(self):
        """Round 19 (DeepSeek): ``name.partition(".gc-")`` read ``<sha> (1).gc-<run>`` as the object ``<sha> (1)``, so the soak deleted a pinned object's numbered tombstone."""
        text = (pathlib.Path(__file__).resolve().parent.parent / "tools" / "soak_blob.py").read_text(encoding="utf-8")
        self.assertNotIn('.partition(".gc-")', text)
        self.assertIn("recover.TOMBSTONE", text)

    def test_an_unpinned_tombstone_is_left_to_the_quarantine(self):
        pins.write(self.store, "other", [refs.full("sha256:" + "ab" * 32)])
        name = self.tombstone()
        report = recover.recover(self.store)
        self.assertEqual(report.unpinned, [name])
        self.assertEqual(self.files(), {f"{FOLDER}/{name}"})

    def test_a_tombstone_beside_an_object_with_the_same_file_id_is_a_duplicate_and_is_deleted(self):
        pins.write(self.store, "keep", [REF])
        name = f"{SHA}.gc-a1b2c3"
        self.client.upload_file(self.rid, FOLDER, name, DATA, replace=True)         # the same bytes: the same file id (F8)
        report = recover.recover(self.store)
        self.assertEqual(report.duplicates_deleted, [name])
        self.assertEqual(self.files(), {f"{FOLDER}/{SHA}"})

    def test_a_tombstone_beside_an_object_with_another_file_id_is_reported_and_left(self):
        pins.write(self.store, "keep", [REF])
        name = f"{SHA}.gc-a1b2c3"
        self.client.upload_file(self.rid, FOLDER, name, DATA + b"damaged", replace=True)          # other bytes
        report = recover.recover(self.store)
        self.assertEqual(report.differs, [name])
        self.assertFalse(report.clean)
        self.assertEqual(self.files(), {f"{FOLDER}/{SHA}", f"{FOLDER}/{name}"})          # nothing was deleted

    def test_a_folder_named_like_a_tombstone_is_never_touched(self):
        pins.write(self.store, "keep", [REF])
        self.client.upload_file(self.rid, f"{FOLDER}/{SHA}.gc-a1b2c3", "inside", b"precious", replace=True)
        self.stub.files[self.rid].pop(f"{FOLDER}/{SHA}")                # the object is absent too
        report = recover.recover(self.store)
        self.assertEqual(report.renamed_back, [])
        self.assertIn(f"{FOLDER}/{SHA}.gc-a1b2c3/inside", self.stub.files[self.rid])

    def test_what_the_pins_say_is_proved_fresh_first_and_a_server_with_no_oid_header_stops_it(self):
        pins.write(self.store, "keep", [REF])
        self.tombstone()
        self.stub.faults["listing_ids"] = 0
        from git_remote_seafile.blob import freshness
        with self.assertRaises(freshness.NotFresh):
            recover.recover(self.store)
        self.assertIn(f"{FOLDER}/{SHA}.gc-a1b2c3", self.stub.files[self.rid])          # nothing was renamed on an unproved read

    def test_a_second_run_finds_nothing_to_do(self):
        pins.write(self.store, "keep", [REF])
        self.tombstone()
        recover.recover(self.store)
        again = recover.recover(self.store)
        self.assertEqual((again.renamed_back, again.duplicates_deleted, again.differs, again.failed), ([], [], [], []))


class RecoverCommandTests(CliCase):
    def _object(self) -> "tuple[str, str, str]":
        """Put and pin the source, then return (repository id, the object's folder, its hash)."""
        self.run_cli("put", str(self.source), "--pin", "keep")
        self.stub.faults["listing_ids"] = 1
        rid = next(iter(self.stub.files))
        key = next(k for k in self.stub.files[rid] if "/blobs/" in k and len(k.rsplit("/", 1)[1]) == 64)
        folder, _, sha = key.rpartition("/")
        return rid, folder, sha

    def test_gc_recover_renames_back_a_pinned_tombstone_and_says_so(self):
        rid, folder, sha = self._object()
        status, _ = SeafileClient(server_url=self.stub.base_url, token="t").rename_entry_result(rid, f"{folder}/{sha}", f"{sha}.gc-a1b2c3")
        self.assertIn(status, (200, 201, 301))
        code, text, err = self.run_cli("gc", "--recover")
        self.assertEqual(code, 0, err)
        self.assertIn("renamed back : 1", text)
        self.assertIn(f"{folder}/{sha}", self.stub.files[rid])
        self.assertNotIn(f"{folder}/{sha}.gc-a1b2c3", self.stub.files[rid])

    def test_gc_recover_json_names_what_it_did(self):
        import json
        rid, folder, sha = self._object()
        SeafileClient(server_url=self.stub.base_url, token="t").rename_entry_result(rid, f"{folder}/{sha}", f"{sha}.gc-a1b2c3")
        code, text, _ = self.run_cli("gc", "--recover", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(text)["renamed_back"], [f"sha256:{sha}"])


if __name__ == "__main__":
    unittest.main()


class TheTrashCursor(unittest.TestCase):
    """Round 28: the server pages its trash with ``scan_stat``; a ``page`` number is ignored, so the old loop read the first chunk again and again."""

    def test_a_restore_follows_scan_stat_to_an_object_past_the_first_chunk(self):
        from git_remote_seafile.blob import recover

        class Client:
            server_url = "http://x"
            timeout = 1
            calls: "list[str]" = []

            def _json_or_none(self, url):
                self.calls.append(url)
                if "scan_stat=NEXT" in url:
                    return {"data": [{"obj_name": f"{'a' * 64}.gc-0123456789abcdef", "is_dir": False, "commit_id": "c" * 40}], "more": False}
                return {"data": [{"obj_name": "unrelated", "is_dir": False, "commit_id": "d" * 40}], "more": True, "scan_stat": "NEXT"}

        class Store:
            repo_id = "rid"
            root = "/s"
            client = Client()

            def _listing(self, *a, **k):
                return None

        recover.restore_from_trash(Store(), "a" * 64)                    # the revert then fails (no session): only the reading of the trash is under test
        self.assertEqual(len(Store.client.calls), 2, Store.client.calls)
        self.assertIn("scan_stat=NEXT", Store.client.calls[1])
        self.assertNotIn("&page=", Store.client.calls[1])
