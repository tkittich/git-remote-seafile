"""Round 6, part 2 (Gemini, DeepSeek, Qwen): one test for each guard the reviewers showed could be deleted unseen.

Every test here fails when the fix or guard it names is removed (checked by hand, see IMPL_REVIEW_TRIAGE_R6.md part 2).
"""

from __future__ import annotations

import contextlib
import io
import os
import time
import pathlib
import shutil
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_blob_store import DATA, ROOT, SHA, StoreCase  # noqa: E402

from git_remote_seafile import gitcred  # noqa: E402
from git_remote_seafile.blob import cache as cache_mod  # noqa: E402
from git_remote_seafile.blob import gcreport, opening, pins, record, store  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402
from git_remote_seafile.snapshot import restore_only  # noqa: E402

POSIX = sys.platform != "win32"


class ReadBackProofTests(StoreCase):
    """D8: over http a put is proved by reading it back; a failed proof leaves nothing under the hash name."""

    def _lying_download(self, client: SeafileClient):
        def fake(repo_id, path, destination, **kwargs):
            kwargs["hasher"].update(bytes(reversed(DATA)))          # the right size, other bytes (the stream is what is hashed)
            return True
        return patch.object(client, "download_file_to", fake)

    def _short_download(self, client: SeafileClient):
        def fake(repo_id, path, destination, **kwargs):
            kwargs["hasher"].update(DATA[:-3])          # a body that ended early, with no error
            return True
        return patch.object(client, "download_file_to", fake)

    def _object_files(self) -> "list[str]":
        return [name for name in self.files() if f"/{SHA}" in name]

    def test_a_dropped_connection_during_the_read_back_is_a_transport_failure_that_stores_nothing(self):
        # Round 9 (DeepSeek P4, Gemini P4): it was exit 1, "a fact about the store, do not retry"; it is exit 3, "run it again"
        from git_remote_seafile.client import SeafileConnectionError
        self.store.verify_by_download = True
        with patch.object(self.store.client, "download_file_to", side_effect=SeafileConnectionError("reset by peer")):
            with self.assertRaises(store.StoreTransportError):
                self.store.put(self.source)
        self.assertEqual(self._object_files(), [], "an unproved upload never gets the name")

    def test_a_body_that_ended_early_proves_nothing_and_stores_nothing(self):
        # Round 9 (Opus P5): a short read-back is a failed read, not a proven mismatch.
        self.store.verify_by_download = True
        with self._short_download(self.store.client):
            with self.assertRaises(store.StoreError) as caught:
                self.store.put(self.source)
        self.assertNotIsInstance(caught.exception, store.ReadBackMismatch)
        self.assertIn("came back", str(caught.exception))
        self.assertEqual(self._object_files(), [])

    def test_a_failed_read_back_raises_and_nothing_gets_the_name(self):
        self.store.verify_by_download = True
        with self._lying_download(self.store.client):
            with self.assertRaises(store.ReadBackMismatch) as caught:
                self.store.put(self.source)
        self.assertIn("did not read back", str(caught.exception))
        self.assertEqual(self._object_files(), [])          # the next put must not skip it

    def test_a_failed_read_back_leaves_the_object_another_writer_published_meanwhile(self):
        # Review of the 0.12 port, 2026-12-11: put read the *named* object back and deleted it on a mismatch,
        # which could take a copy another writer had just put there.
        self.store.verify_by_download = True
        key = f"{ROOT}/blobs/{SHA[:2]}/{SHA}"

        def lying(repo_id, path, destination, **kwargs):
            self.stub.files[repo_id][key] = DATA
            kwargs["hasher"].update(bytes(reversed(DATA)))
            return True

        with patch.object(self.store.client, "download_file_to", lying):
            with self.assertRaises(store.ReadBackMismatch):
                self.store.put(self.source)
        self.assertEqual(self.files()[key], DATA)

    def test_a_repair_that_does_not_read_back_is_reported_and_deletes_nothing(self):
        self.store.put(self.source)
        key = f"{ROOT}/blobs/{SHA[:2]}/{SHA}"
        self.stub.files[self.rid][key] = DATA[:100]
        self.store.verify_by_download = True
        with self._lying_download(self.store.client):
            with self.assertRaises(store.ReadBackMismatch) as caught:
                self.store.put(self.source)
        self.assertIn("by hand", str(caught.exception))
        self.assertIn(key, self.files())

    def test_a_repair_with_no_room_for_its_private_copy_is_an_error_with_a_reason(self):
        from git_remote_seafile.snapshot import common
        self.store.put(self.source)
        self.stub.files[self.rid][f"{ROOT}/blobs/{SHA[:2]}/{SHA}"] = DATA[:100]
        with patch("git_remote_seafile.snapshot.payload_repair.repair_object",
                   side_effect=common.SnapshotError("not enough free space")):
            with self.assertRaises(store.StoreError) as caught:
                self.store.put(self.source)
        self.assertIn("was not repaired: not enough free space", str(caught.exception))

    def test_a_damaged_object_that_was_not_repaired_is_never_counted_as_stored(self):
        self.store.put(self.source)
        self.stub.files[self.rid][f"{ROOT}/blobs/{SHA[:2]}/{SHA}"] = DATA[:100]
        for outcome, says in (("changed", "changed while it was being read; nothing was replaced"), ("failed:the server said no", "was not repaired: the server said no")):
            with self.subTest(outcome), patch("git_remote_seafile.snapshot.payload_repair.repair_object", return_value=outcome), self.assertRaises(store.StoreError) as caught:
                self.store.put(self.source)
            self.assertIn(says, str(caught.exception))

    def test_a_repair_another_writer_made_first_is_not_reported_as_an_upload(self):
        self.store.put(self.source)
        self.stub.files[self.rid][f"{ROOT}/blobs/{SHA[:2]}/{SHA}"] = DATA[:100]
        with patch("git_remote_seafile.snapshot.payload_repair.repair_object", return_value="present"):
            self.assertFalse(self.store.put(self.source).uploaded)

    def test_a_proved_upload_over_http_is_stored_under_its_name(self):
        self.store.verify_by_download = True
        self.assertTrue(self.store.put(self.source).uploaded)
        self.assertEqual(self._object_files(), [f"{ROOT}/blobs/{SHA[:2]}/{SHA}"])

    def test_without_the_flag_the_same_download_is_never_looked_at(self):
        self.store.verify_by_download = False
        with self._lying_download(self.store.client):
            self.assertTrue(self.store.put(self.source).uploaded)

    def test_a_short_url_over_http_turns_the_proof_on(self):
        env = {"SEAFILE_TOKEN": "t", "SEAFILE_SERVER": self.stub.base_url}
        with patch.dict(os.environ, env):
            opened = opening.open_store("seafile://testlib/short-form", str(self.work / "c2"))
        self.assertTrue(self.stub.base_url.startswith("http://"))
        self.assertTrue(opened.verify_by_download)


class PutGuardTests(StoreCase):
    def test_the_listing_after_the_upload_must_show_the_size(self):
        real = store.Store._listed_size
        calls = []

        def lying(self_, ref, *, fresh=False):
            calls.append(fresh)
            return len(DATA) + 1 if fresh and len(calls) > 1 else real(self_, ref, fresh=fresh)

        with patch.object(store.Store, "_listed_size", lying):
            with self.assertRaises(store.StoreError) as caught:
                self.store.put(self.source)
        self.assertIn("another size", str(caught.exception))

    def test_a_pinned_put_asks_the_server_not_a_listing_it_remembers(self):
        self.store.put(self.source)
        other = self.make()
        with other.presence_cached():
            self.assertEqual(other._listed_size(self.ref()), len(DATA))
            del self.stub.files[self.rid][f"{ROOT}/blobs/{SHA[:2]}/{SHA}"]          # gone behind the cached listing
            self.assertTrue(other.put(self.source, pin="keep").uploaded)

    def test_a_pin_name_is_checked_before_the_marker_is_written(self):
        with self.assertRaises(store.StoreError):
            self.store.put(self.source, pin="ls")
        self.assertEqual(self.files(), {})

    def test_a_vault_is_not_adopted_as_a_store(self):
        self.stub.files.setdefault(self.rid, {})[f"{ROOT}/refs/heads/main"] = b"x"
        with self.assertRaises(store.StoreError):
            self.store.check_root(create=True)

    def test_a_short_reference_does_not_match_a_folder_named_like_an_object(self):
        self.store.put(self.source)
        key = f"{ROOT}/blobs/{SHA[:2]}/{SHA}"
        del self.stub.files[self.rid][key]
        self.stub.files[self.rid][f"{key}/inside"] = b"x"
        with self.assertRaises(store.StoreError):
            self.store.resolve(refs_short(SHA[:10]))

    def test_a_marker_that_is_not_a_marker_when_read_back_is_refused(self):
        def other(repo_id, path, *args, **kwargs):          # of the size that is listed: another size is a garbled answer, not a marker
            return b"{}".ljust(len(self.stub.files[repo_id][path]))

        with patch.object(self.store.client, "get_file_bytes", side_effect=other):
            with self.assertRaises(store.StoreError) as caught:
                self.store.put(self.source)
        self.assertIn("another format", str(caught.exception))

    def test_two_first_puts_both_succeed_and_the_winners_marker_stays(self):
        """D18 row 6: the loser's marker lands as a copy and the name holds the winner's (review R7 Gemini P3, DeepSeek P1)."""
        import json
        real = self.store.client.upload_file
        winner = json.dumps({"format": 1, "id": "w" * 32}).encode()
        state = {"first": True}

        def racing(repo_id, parent, name, data, **kwargs):
            if state["first"] and name == ".seafile-store":
                state["first"] = False
                real(repo_id, parent, name, winner, replace=False)          # the other writer got there first
            return real(repo_id, parent, name, data, **kwargs)

        self.stub.faults["replace_copies"] = True
        with patch.object(self.store.client, "upload_file", racing):
            self.assertTrue(self.store.put(self.source).uploaded)
        self.assertIn(f"{ROOT}/ (1).seafile-store", self.files())          # the loser's marker, as a copy
        self.assertEqual(json.loads(self.files()[f"{ROOT}/.seafile-store"])["id"], "w" * 32)


def refs_short(text: str):
    from git_remote_seafile.blob import refs
    return refs.parse(f"sha256:{text}")


class RootRefusalTests(StoreCase):
    def test_a_root_named_payload_is_refused(self):
        with self.assertRaises(store.StoreError) as caught:
            self.make("/vault/payload").put(self.source)
        self.assertIn("payload", str(caught.exception))

    def test_a_root_under_the_view_folder_of_a_vault_is_refused(self):
        self.stub.files.setdefault(self.rid, {})["/vault/refs/heads/main"] = b"x"
        with self.assertRaises(store.StoreError) as caught:
            self.make("/vault-view/store").put(self.source)
        self.assertIn("view", str(caught.exception))
        self.assertEqual([n for n in self.files() if "/store/" in n], [])

    def test_a_view_folder_beside_nothing_is_an_ordinary_folder(self):
        self.assertTrue(self.make("/photos-view/store").put(self.source).uploaded)

    def test_a_store_beside_a_vault_at_the_library_root_is_refused(self):
        self.stub.files.setdefault(self.rid, {})["/refs/heads/main"] = b"x"
        with self.assertRaises(store.StoreError):
            self.make("/store").put(self.source)


class FetchTests(StoreCase):
    def test_a_failed_get_to_leaves_no_half_file_and_the_rerun_works(self):
        out = self.work / "out.bin"

        self.store.put(self.source)
        with patch.object(store, "place_new", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(store.StoreError):
                self.store.get_to(self.ref(), out)
        self.assertFalse(out.exists())
        self.store.get_to(self.ref(), out)
        self.assertEqual(out.read_bytes(), DATA)

    def _flip_a_byte_in_the_cache(self) -> None:
        """One byte of the cached object changed in place, size and time as they were (bit rot, a restored cache folder)."""
        self.store.put(self.source)
        self.store.get(self.ref())
        cached = self.store.cache.lookup(self.ref())
        self.assertIsNotNone(cached)
        before = os.stat(cached)
        raw = bytearray(pathlib.Path(cached).read_bytes())
        raw[len(raw) // 2] ^= 0xFF
        os.chmod(cached, 0o644)
        pathlib.Path(cached).write_bytes(bytes(raw))
        os.utime(cached, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.chmod(cached, before.st_mode)          # sealed again, as the cache keeps it: Windows refuses to unlink a read-only file (round 12, P5-10)

    def test_get_does_not_hand_over_a_damaged_cached_copy(self):
        """Round 12, F3: the cache believes size and sealed time; ``get`` printed "proved" over wrong bytes."""
        self._flip_a_byte_in_the_cache()
        out = self.work / "restored.bin"
        self.store.get_to(self.ref(), out)
        self.assertEqual(out.read_bytes(), DATA, "the damaged copy was dropped and the object fetched again")

    def test_get_writes_nothing_when_what_was_just_fetched_is_not_the_object(self):
        self.store.put(self.source)
        wrong = self.work / "wrong.bin"
        wrong.write_bytes(DATA[::-1])
        out = self.work / "restored.bin"
        with patch.object(self.store, "get", return_value=(wrong, False)) as get, self.assertRaises(store.StoreError) as caught:
            self.store.get_to(self.ref(), out)
        self.assertIn("is not the object", str(caught.exception))
        self.assertEqual((get.call_count, out.exists()), (1, False))
        self.assertTrue(wrong.exists(), "it is no cached copy: not this function's to delete")

    def test_cat_keeps_a_whole_cached_copy(self):
        import io
        self.store.put(self.source)
        self.store.get(self.ref())
        self.store.cat(self.ref(), io.BytesIO())
        self.assertIsNotNone(self.store.cache.lookup(self.ref()))

    def test_cat_does_not_write_a_damaged_cached_copy(self):
        self._flip_a_byte_in_the_cache()
        import io
        sink = io.BytesIO()
        self.store.cat(self.ref(), sink)
        self.assertEqual(sink.getvalue(), DATA)

    def test_a_kept_partial_survives_three_dropped_transfers(self):
        self.store.put(self.source)
        fresh = self.make()
        fresh.cache = cache_mod.Cache(self.work / "other-cache")

        def drops(repo_id, path, destination, **kwargs):
            with open(destination, "ab") as handle:
                handle.write(DATA[:100])
            raise ConnectionError("dropped")

        with patch.object(fresh.client, "download_file_to", drops):
            with self.assertRaises(store.StoreError):
                fresh.get(self.ref())
        self.assertTrue((fresh.cache.partial_dir() / f"{SHA}.part").exists())

    def test_cat_stages_outside_the_cache_and_cleans_up_on_ctrl_c(self):
        self.store.put(self.source)
        fresh = self.make()
        fresh.cache = cache_mod.Cache(self.work / "other-cache")
        seen = []

        def interrupted(repo_id, path, destination, **kwargs):
            seen.append(pathlib.Path(destination))
            pathlib.Path(destination).write_bytes(b"half")
            raise KeyboardInterrupt

        with patch.object(fresh.client, "download_file_to", interrupted):
            with self.assertRaises(KeyboardInterrupt):
                fresh.cat(self.ref(), io.BytesIO())
        self.assertEqual(len(seen), 1)
        self.assertNotEqual(seen[0].parent, fresh.cache.partial_dir())
        self.assertFalse(seen[0].exists())

    def test_the_staging_name_does_not_depend_on_the_file_name(self):
        out = self.work / ("n" * 180 + ".bin")          # a staging name built from it would pass the 255 limit
        self.store.put(self.source)
        staged: "list[str]" = []
        real = store.place_new

        def seen(temp, target):
            staged.append(temp.name)
            return real(temp, target)

        with patch.object(store, "place_new", seen):
            self.store.get_to(self.ref(), out)
        self.assertNotIn("n" * 20, staged[0])

    def test_get_to_that_loses_a_race_for_the_name_keeps_the_other_file(self):
        out = self.work / "raced.bin"
        self.store.put(self.source)
        real = store.place_new

        def somebody_else_first(temp, target):
            pathlib.Path(target).write_bytes(b"theirs")
            return real(temp, target)

        with patch.object(store, "place_new", somebody_else_first), self.assertRaises(store.DestinationExists):
            self.store.get_to(self.ref(), out)
        self.assertEqual(out.read_bytes(), b"theirs")

    @unittest.skipIf(os.name == "nt", "without hard links Windows renames, which refuses a taken name by itself")
    def test_without_hard_links_a_name_taken_in_the_window_is_not_replaced(self):
        temp, target = self.work / "temp.bin", self.work / "taken.bin"
        temp.write_bytes(b"ours")
        target.write_bytes(b"theirs")
        from git_remote_seafile import fileplace
        with patch.object(fileplace.os, "link", side_effect=OSError(1, "no hard links")), \
                patch.object(fileplace, "_rename_new", return_value=None):          # so the O_EXCL claim, the guard here, is reached
            self.assertFalse(store.place_new(temp, target))
        self.assertEqual(target.read_bytes(), b"theirs")


class PlaceWithoutHardLinks(StoreCase):
    """W307, W316: FAT, exFAT and some shares have no hard links; a rename that refuses a taken name places the file there."""

    def files(self):
        temp, target = self.work / "temp.bin", self.work / "placed.bin"
        temp.write_bytes(b"ours")
        return temp, target

    @unittest.skipUnless(sys.platform.startswith("linux") or sys.platform == "darwin", "the POSIX no-replace rename")
    def test_without_hard_links_the_file_is_placed_in_one_act(self):
        temp, target = self.files()
        with patch.object(store.os, "link", side_effect=OSError(1, "no hard links")):
            self.assertTrue(store.place_new(temp, target, atomic_only=True))
        self.assertEqual(target.read_bytes(), b"ours")
        self.assertFalse(temp.exists())

    @unittest.skipUnless(sys.platform.startswith("linux") or sys.platform == "darwin", "the POSIX no-replace rename")
    def test_a_folder_whose_files_cannot_be_deleted_gets_the_file_and_no_second_name(self):
        """W627: with a link first, the scratch name stayed beside the person's file, and `get` said nothing."""
        temp, target = self.files()
        with patch.object(pathlib.Path, "unlink", side_effect=PermissionError(13, "held")):
            self.assertTrue(store.place_new(temp, target, atomic_only=True))
        self.assertEqual((target.read_bytes(), temp.exists()), (b"ours", False))

    def without_links(self, renamed):
        from git_remote_seafile import fileplace
        return (patch.object(fileplace, "_windows", lambda: False), patch.object(fileplace, "_rename_new", renamed),
                patch.object(store.os, "link", side_effect=OSError(1, "no hard links")))

    def test_a_volume_with_neither_method_is_refused_and_nothing_takes_the_name(self):
        temp, target = self.files()
        a, b, c = self.without_links(lambda _temp, _target: None)
        with a, b, c, self.assertRaises(OSError) as caught:
            store.place_new(temp, target, atomic_only=True)
        self.assertIn("another folder", str(caught.exception))
        self.assertFalse(target.exists())

    def test_the_rename_says_when_the_name_is_taken(self):
        temp, target = self.files()
        a, b, c = self.without_links(lambda _temp, _target: False)
        with a, b, c:
            self.assertFalse(store.place_new(temp, target, atomic_only=True))
        self.assertTrue(temp.exists())

    def test_a_scratch_name_that_cannot_be_removed_after_the_link_is_still_a_success(self):
        temp, target = self.files()
        from git_remote_seafile import fileplace
        with patch.object(fileplace, "_windows", lambda: False), patch.object(fileplace, "_rename_new", return_value=None), patch.object(fileplace.os, "link", shutil.copyfile), \
                patch.object(pathlib.Path, "unlink", side_effect=PermissionError(13, "held")):
            self.assertTrue(store.place_new(temp, target, atomic_only=True))
        self.assertEqual(target.read_bytes(), b"ours")


class CacheTests(StoreCase):
    def test_an_explicit_size_evicts_what_was_just_handed_out(self):
        self.store.put(self.source)
        self.store.get(self.ref())
        self.assertEqual(self.cache.evict(1), [])          # the grace period protects a file just used
        self.assertEqual(len(self.cache.evict(1, grace=0)), 1)

    def test_a_grace_of_none_evicts_a_file_stamped_a_moment_ahead_of_the_clock(self):
        self.store.put(self.source)
        self.store.get(self.ref())
        ahead = time.time() + 5
        for path, _size, _atime in self.cache.objects():
            os.utime(path, (ahead, ahead))
        self.assertEqual(len(self.cache.evict(1, grace=0)), 1)          # Windows rounds a stamp up: it was seen as "used in the future" and kept

    @unittest.skipUnless(POSIX, "the file a lock names is checked on POSIX only")
    def test_a_lock_file_that_is_no_longer_the_one_opened_is_not_unlinked(self):
        folder = self.cache.partial_dir()
        folder.mkdir(parents=True)
        lock = folder / f"{SHA}.lock"
        lock.write_bytes(b"")
        with patch.object(cache_mod, "_names_the_open_file", return_value=False):
            self.assertEqual(self.cache._reap_lock(lock), 0)
        self.assertTrue(lock.exists())
        self.assertEqual(self.cache._reap_lock(lock), 1)

    @unittest.skipUnless(POSIX, "needs POSIX descriptors")
    def test_names_the_open_file_tells_a_replaced_file_from_the_same_one(self):
        path = self.work / "f"
        path.write_bytes(b"a")
        fd = os.open(path, os.O_RDWR)
        try:
            self.assertTrue(cache_mod._names_the_open_file(fd, path))
            path.unlink()
            path.write_bytes(b"b")
            self.assertFalse(cache_mod._names_the_open_file(fd, path))
        finally:
            os.close(fd)

    def test_admit_never_chmods_what_a_link_at_the_name_points_to(self):
        victim = self.work / "victim.txt"
        victim.write_bytes(b"mine")
        os.chmod(victim, stat.S_IREAD)
        self.store.put(self.source)
        final = self.cache.path_of(self.ref())
        final.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.symlink(victim, final)
        except (OSError, NotImplementedError):
            self.skipTest("cannot make a symlink here")
        before = os.stat(victim).st_mode
        self.store.get(self.ref())
        self.assertEqual(os.stat(victim).st_mode, before)

    @unittest.skipUnless(os.name == "nt", "Windows replaces a read-only file only after a chmod")
    def test_a_failed_replace_seals_the_old_file_again(self):
        self.store.put(self.source)
        self.store.get(self.ref())
        final = self.cache.path_of(self.ref())
        part = self.work / "next.part"
        part.write_bytes(DATA)
        with patch.object(cache_mod.os, "replace", side_effect=PermissionError), patch.object(cache_mod.time, "sleep"):
            with self.assertRaises(PermissionError):
                self.cache.admit(self.ref(), part)
        self.assertFalse(os.stat(final).st_mode & stat.S_IWRITE)


class PinTests(StoreCase):
    def test_an_empty_pin_file_is_an_error_not_a_pin_of_nothing(self):
        self.store.put(self.source, pin="keep")
        for name in [n for n in self.files() if n.endswith(".refs")]:
            self.stub.files[self.rid][name] = b""
        with self.assertRaises(store.StoreError) as caught:
            pins.read_all(self.store)
        self.assertIn("empty", str(caught.exception))

    def test_a_pin_file_that_cannot_be_read_stops_the_read(self):
        self.store.put(self.source, pin="keep")
        with patch.object(self.store.client, "get_file_bytes", return_value=None):
            with self.assertRaises(store.StoreError) as caught:
                pins.read_all(self.store)
        self.assertIn("cannot be read", str(caught.exception))

    def test_a_pin_must_read_back_as_written(self):
        self.store.check_root(create=True)
        with patch.object(self.store.client, "get_file_bytes", return_value=b"sha256:" + b"00" * 32 + b"\n"):
            with self.assertRaises(store.StoreError) as caught:
                pins.write(self.store, "keep", [self.ref()])
        self.assertIn("read back", str(caught.exception))

    def test_ls_is_not_a_pin_name(self):
        with self.assertRaises(store.StoreError):
            pins.check_name("ls")


class GcReportTests(StoreCase):
    def test_the_report_names_what_is_not_the_stores(self):
        self.store.put(self.source, pin="keep")
        files = self.stub.files[self.rid]
        files[f"{ROOT}/stray.txt"] = b"x"                                       # in the store's root
        files[f"{ROOT}/pins/loose.txt"] = b"x"                                  # a file where a pin folder belongs
        files[f"{ROOT}/pins/keep/inner/x"] = b"x"                               # a folder inside a pin
        # An object name in the wrong fan-out folder.  The test data is random, so its hash can itself start with ``ab`` (one run in
        # 256: CI, ubuntu 3.13, v0.11.2), and then ``"ab" + SHA[2:]`` was the real object: pick a prefix that is not its own.
        misplaced = ("ab" if SHA[:2] != "ab" else "ac") + SHA[2:]
        files[f"{ROOT}/blobs/cd/{misplaced}"] = b"x"
        report = gcreport.scan(self.store)
        self.assertIn("stray.txt", report.foreign)
        self.assertIn("pins/loose.txt", report.foreign)
        self.assertIn("pins/keep/inner", report.foreign)
        self.assertIn(f"blobs/cd/{misplaced}", report.foreign)
        self.assertNotIn(misplaced, report.objects)

    def test_a_reference_named_twice_is_one_object_of_the_pin(self):
        self.store.put(self.source, pin="keep")
        folder = f"{ROOT}/pins/keep/"
        name = next(n for n in self.files() if n.startswith(folder))
        self.stub.files[self.rid][name] = self.files()[name] * 2
        self.assertEqual(gcreport.scan(self.store).pins["keep"], 1)


class SmallFixTests(unittest.TestCase):
    def test_a_token_with_a_line_feed_is_never_handed_to_git(self):
        with patch.object(gitcred, "_run", side_effect=AssertionError("must not run")):
            self.assertFalse(gitcred.approve("https://seafile.example.org", "seafile-token", "tok\nhost=evil.example"))

    def test_a_drive_letter_behind_dot_slash_is_refused(self):
        values, problems = restore_only.parse(["./C:/evil"])
        self.assertEqual(values, [])
        self.assertEqual(len(problems), 1)

    def test_the_snapshot_tool_answers_version(self):
        from git_remote_seafile.snapshot import cli as snapshot_cli
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(snapshot_cli.main(["--version"]), 0)
        self.assertIn("git-remote-seafile", out.getvalue())

    def test_the_three_entry_points_say_the_version_the_same_way(self):
        """Round 11b, Opus B9: ``git-remote-seafile v0.12.0rc12``, ``git-remote-seafile 0.12.0rc12`` and ``sfblob 0.12.0rc12`` for one package; now all are ``<name> <version>``."""
        from git_remote_seafile import __version__
        from git_remote_seafile.blob import overlay_cli
        from git_remote_seafile.snapshot import cli as snapshot_cli
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            snapshot_cli.main(["--version"])
        self.assertEqual(said.getvalue().strip(), f"git-remote-seafile {__version__}")
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            overlay_cli.main(["--version"])
        self.assertEqual(said.getvalue().strip(), f"sfblob {__version__}")

    def test_the_hidden_history_warning_says_what_the_caller_calls_it(self):
        client = SeafileClient(server_url="http://127.0.0.1:1", token="t")
        with patch.object(client, "_json_or_none", return_value=None):
            default = client.hidden_history_risk("rid")
            named = client.hidden_history_risk("rid", noun="pins")
        self.assertIn("refs", default or "")
        self.assertIn("pins", named or "")
        self.assertNotIn("refs", named or "")

    def test_git_is_asked_for_a_credential_once_when_the_config_asks_for_it(self):
        client = SeafileClient(server_url="http://127.0.0.1:1", token="t")
        asked = []

        def from_config(path, require):
            client._config_wants_git = True
            return False, None, None

        def from_git(require):
            asked.append(1)
            return False

        with patch.object(client, "_credentials_from_env", return_value=False), \
                patch.object(client, "_credentials_from_config_file", side_effect=from_config), \
                patch.object(client, "_credentials_from_accounts_db", return_value=False), \
                patch.object(client, "_credentials_from_git", side_effect=from_git):
            with contextlib.suppress(Exception):
                client._load_credentials(require_token=False)
        self.assertEqual(len(asked), 1)


class RoundSevenTests(StoreCase):
    """Round 7 (Opus): the read-back that failed, the marker's feature lists, one folder's case, a BOM, a truncated pin."""

    def test_a_read_that_failed_proves_nothing_and_deletes_nothing(self):
        from git_remote_seafile.client import SeafileAPIError
        self.store.verify_by_download = True
        with patch.object(self.store.client, "download_file_to", side_effect=SeafileAPIError("timed out")):
            with self.assertRaises(store.StoreError) as caught:
                self.store.put(self.source)
        self.assertIn("nothing was stored, run again", str(caught.exception))
        self.assertEqual([n for n in self.files() if f"/{SHA}" in n], [])          # an unproved upload never gets the name

    def _marker(self, **extra):
        import json
        self.store.put(self.source)
        key = f"{ROOT}/.seafile-store"
        data = json.loads(self.files()[key])
        data.update(extra)
        self.stub.files[self.rid][key] = json.dumps(data).encode()
        return self.make()

    def test_an_unknown_ro_compat_feature_lets_a_store_be_read_but_not_written(self):
        other = self._marker(ro_compat=["tombstones"])
        self.assertTrue(other.exists(self.ref()))
        with self.assertRaises(store.StoreError):
            other.put(self.source)          # even an object already there: a put is a write
        with self.assertRaises(store.StoreError) as caught:
            other.put(self.source, pin="keep")
        self.assertIn("not write", str(caught.exception))
        with self.assertRaises(store.StoreError):
            pins.remove(other, "keep")
        self.assertEqual(self.files().get(f"{ROOT}/pins"), None)

    def test_an_unknown_incompat_feature_refuses_everything(self):
        other = self._marker(incompat=["newlayout"])
        with self.assertRaises(store.StoreError) as caught:
            other.exists(self.ref())
        self.assertIn("newer sfblob", str(caught.exception))

    def test_a_feature_value_that_is_not_a_list_of_names_refuses_the_store(self):
        for bad in ("packs", {"packs": 1}, 5, [1, 2], None):
            other = self._marker(incompat=bad)
            with self.assertRaises(store.StoreError, msg=repr(bad)) as caught:
                other.exists(self.ref())
            self.assertIn("cannot read", str(caught.exception))

    def test_a_read_only_store_takes_no_write(self):
        other = self._marker(ro_compat=["tombstones"])
        with self.assertRaises(store.StoreError):
            other.check_root(create=False)
            other.require_writable()

    def test_an_unknown_compat_feature_is_ignored(self):
        other = self._marker(compat=["hint"])
        self.assertTrue(other.put(self.source).ref.hex == SHA)

    def test_the_pins_api_on_a_fresh_store_object_still_honours_the_marker(self):
        """``pins.write`` and ``pins.remove`` read the marker themselves (review R8 Gemini P5): no earlier call primes them."""
        self._marker(ro_compat=["tombstones"])
        for call in (lambda s: pins.write(s, "bypass", [self.ref()]), lambda s: pins.remove(s, "bypass")):
            with self.assertRaises(store.StoreError):
                call(self.make())
        self._marker(incompat=["newlayout"])
        with self.assertRaises(store.StoreError):
            pins.write(self.make(), "bypass", [self.ref()])

    def test_a_marker_that_cannot_be_read_says_how_to_get_it_back(self):
        self.store.put(self.source)
        self.stub.files[self.rid][f"{ROOT}/.seafile-store"] = b"not json at all"
        with self.assertRaises(store.StoreError) as caught:
            self.make().exists(self.ref())
        self.assertIn("restore an earlier version", str(caught.exception))

    def test_a_pin_body_shorter_than_the_listing_says_is_refused(self):
        self.store.put(self.source, pin="keep")
        real = self.store.client.get_file_bytes
        with patch.object(self.store.client, "get_file_bytes", lambda *a, **k: (real(*a, **k) or b"")[:-1]):
            with self.assertRaises(store.StoreError) as caught:
                pins.read_all(self.store)
        self.assertIn("listing says", str(caught.exception))

    def test_the_report_keeps_a_newer_versions_entries_apart_from_foreign_ones(self):
        self.store.put(self.source)
        files = self.stub.files[self.rid]
        files[f"{ROOT}/gc-pending.json"] = b"{}"
        files[f"{ROOT}/gc/run1/x"] = b"x"
        files[f"{ROOT}/blobs/{SHA[:2]}/{SHA}.gc-ab12"] = b"x"
        report = gcreport.scan(self.store)
        self.assertEqual(sorted(report.newer), sorted(["gc-pending.json", "gc", f"blobs/{SHA[:2]}/{SHA}.gc-ab12"]))
        self.assertEqual(report.foreign, [])


class RecordRoundSevenTests(unittest.TestCase):
    def test_a_path_cannot_start_with_a_byte_order_mark(self):
        with self.assertRaises(record.RecordError):
            record.normalise_path("\ufeffdata.bin")

    def test_a_line_with_more_fields_says_a_newer_version_may_have_written_it(self):
        with self.assertRaises(record.RecordError) as caught:
            record.parse("a.bin\t5\tsha256:" + "ab" * 32 + "\textra\n")
        self.assertIn("newer sfblob", str(caught.exception))


class UnfitRootTests(StoreCase):
    """A folder that may not become a store (Gemini, DeepSeek and Qwen found three holes in the first fix)."""

    def test_under_a_vault_two_levels_up(self):
        self.stub.files.setdefault(self.rid, {})["/vault/refs/heads/main"] = b"x"
        with self.assertRaises(store.StoreError):
            self.make("/vault/store").check_root(create=True)

    def test_under_the_view_folder_of_a_vault(self):
        self.stub.files.setdefault(self.rid, {})["/vault/refs/heads/main"] = b"x"
        with self.assertRaises(store.StoreError):
            self.make("/vault-view/store").check_root(create=True)

    def test_in_a_folder_that_is_not_empty_and_not_a_store(self):
        self.stub.files.setdefault(self.rid, {})[f"{ROOT}/somebody-elses.txt"] = b"x"
        with self.assertRaises(store.StoreError):
            self.store.check_root(create=True)

    def test_inside_another_store(self):
        self.store.put(self.source)
        with self.assertRaises(store.StoreError):
            self.make(f"{ROOT}/inner").check_root(create=True)


class ReportAndPinRoundSevenTests(StoreCase):
    def test_the_markers_copy_a_pin_comment_and_a_wrong_fanout_name(self):
        self.store.put(self.source, pin="keep")
        files = self.stub.files[self.rid]
        files[f"{ROOT}/ (1).seafile-store"] = b"{}"                         # the copy's name as the server makes it
        files[f"{ROOT}/blobs/zz/note.txt"] = b"x"                          # a folder that is not a fan-out name
        wrong = "ab" + SHA[2:]
        files[f"{ROOT}/blobs/cd/{wrong}.part-deadbeef"] = b"x"             # a temporary in the wrong fan-out folder
        report = gcreport.scan(self.store)
        self.assertNotIn(" (1).seafile-store", report.foreign)
        self.assertIn("blobs/zz", report.foreign)
        self.assertIn(f"blobs/cd/{wrong}.part-deadbeef", report.foreign)
        self.assertEqual(report.temporaries, [])

    def test_a_pin_file_may_carry_comment_lines_and_u2028_is_not_a_line_break(self):
        ref = "sha256:" + "ab" * 32
        text = "# pinned by a later version\n" + ref + chr(0x2028) + ref + "\n"
        with self.assertRaises(store.StoreError):          # U+2028 stays in the line, so these are not two references
            pins.parse(text, "where")
        self.assertEqual([str(r) for r in pins.parse("# a comment\n" + ref + "\n", "where")], [ref])

    def test_gc_lists_the_unused_objects_and_a_missing_pin_target_is_exit_1(self):
        # exercised through the command line in test_blob_cli; here the report's own lists
        self.store.put(self.source)
        report = gcreport.scan(self.store)
        self.assertEqual(report.unused, [SHA])


class LandingNameTests(unittest.TestCase):
    """The name a 301's Location gives is what callers delete by: it must be a plain name (review R8 DeepSeek P2, Gemini P10)."""

    def _answer(self, location: str):
        class Resp:
            status_code = 301
            headers = {"Location": location}
            text = '"success"'

        client = SeafileClient(server_url="http://127.0.0.1:1", token="t")
        client._send_waiting_out_a_throttle = lambda call: Resp()          # type: ignore[method-assign]
        return client.rename_entry_result("r", "/d/a", "b")

    def test_a_plus_in_a_name_stays_a_plus(self):
        self.assertEqual(self._answer("http://h/api2/repos/r/file/?p=/d/a+b.txt"), (200, "a+b.txt"))
        self.assertEqual(self._answer("http://h/api2/repos/r/file/?p=/d/a%2Bb%20c.txt"), (200, "a+b c.txt"))

    def test_a_landing_that_is_not_a_plain_name_is_refused(self):
        for bad in ("/blobs/ab/..", "/blobs/ab/.", "/", "", "/d/a%2Fb"):
            self.assertEqual(self._answer(f"http://h/api2/repos/r/file/?p={bad}"), (200, None), bad)          # renamed, landing unknown


class RenameRedirectTests(unittest.TestCase):
    def _client(self, response):
        client = SeafileClient(server_url="http://127.0.0.1:1", token="t")
        client._send_waiting_out_a_throttle = lambda call: response          # type: ignore[method-assign]
        return client

    def test_a_301_names_the_landing_in_its_location_and_is_not_followed(self):
        seen = {}

        class Resp:
            status_code = 301
            headers = {"Location": "http://host/api2/repos/r/file/?p=/dir/name%20(1).bin"}
            text = '"success"'

        client = SeafileClient(server_url="http://127.0.0.1:1", token="t")

        def fake_send(call):
            class Session:
                def post(self_, url, **kwargs):
                    seen.update(kwargs)
                    return Resp()
            client.session = Session()          # type: ignore[assignment]
            return call()

        client._send_waiting_out_a_throttle = fake_send          # type: ignore[method-assign]
        self.assertEqual(client.rename_entry_result("r", "/dir/tmp.bin", "name.bin"), (200, "name (1).bin"))
        self.assertIs(seen.get("allow_redirects"), False)

    def test_a_301_with_no_usable_location_renamed_and_names_nothing(self):
        class Resp:
            status_code = 301
            headers: "dict[str, str]" = {}
            text = ""

        self.assertEqual(self._client(Resp()).rename_entry_result("r", "/d/a", "b"), (200, None))


class GatesMappingTests(unittest.TestCase):
    def test_an_edit_of_a_blob_module_reaches_the_blob_tests(self):
        sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "tools"))
        try:
            import gates
        finally:
            sys.path.pop(0)
        for changed in ("git_remote_seafile/blob/opening.py", "git_remote_seafile/blob/refs.py", "git_remote_seafile/units.py",
                        "git_remote_seafile/url.py", "git_remote_seafile/snapshot/payload_upload.py"):
            reached = gates.suite_for_changes([changed])
            self.assertTrue(reached is None or {"test_blob_store", "test_blob_pieces"} <= set(reached), changed)


if __name__ == "__main__":
    tempfile.gettempdir()
    unittest.main()
