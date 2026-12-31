"""``sfblob upgrade`` (git_remote_seafile/blob/overlay_migrate.py, BLOB_FOR_A_PERSON.md section 11): a 0.11 store, made with 0.11's own ``Store.put`` and ``pins.write``, becomes readable by the
overlay commands; additive, nothing uploaded again, nothing freed."""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import pathlib
import sys
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

from git_remote_seafile.blob.overlay_put import OverlayWriter
from git_remote_seafile.blob import freshness, gcreport, hashcache, overlay, overlay_cli, overlay_migrate, overlay_put, pins, refs  # noqa: E402
from git_remote_seafile.blob import store as store_mod  # noqa: E402
from git_remote_seafile.client import SeafileAPIError, SeafileClient  # noqa: E402


class _Old(_Cli):
    """A store as 0.11 left it: objects under ``blobs/``, pins naming some of them."""

    def setUp(self) -> None:
        super().setUp()
        self.unlock()                                       # the store is 0.11's before this machine sets it up
        self.ok("init", ADDRESS)

    def unlock(self) -> None:
        """Take the lock out of the marker: stands for a first run that did not finish (after a finished one no 0.11 machine can add an object)."""
        marker = next(k for k in self.stub.files[self.rid] if k.endswith("/.seafile-store"))
        data = json.loads(self.stub.files[self.rid][marker])
        data.pop("ro_compat", None)
        self.stub.files[self.rid][marker] = json.dumps(data).encode("utf-8")
        self.store._marker_checked = False

    def old_put(self, name: str, data: bytes) -> str:
        path = self.write(name, data, base=self.elsewhere)
        return self.store.put(path).ref.hex

    def blob_names(self) -> "list[str]":
        return sorted(k for k in self.stub.files.get(self.rid, {}) if "/blobs/" in k and ".pre-0.12" not in k)


class OnlyAnUnreadableSpelling(_Old):
    """Scan of 2026-12-26: a numbered copy or an unfinished upload was counted as "the bytes are there" unread."""

    def rename(self, sha: str, suffix: str) -> None:
        files = self.stub.files[self.rid]
        key = next(k for k in self.blob_names() if k.endswith("/" + sha))
        files[key + suffix] = files.pop(key)
        self.stub.listing_cache.clear()

    def test_forget_pins_keeps_a_pin_whose_object_get_cannot_read(self):
        a = self.old_put("a.txt", b"alpha alpha alpha")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a)])
        self.ok("upgrade")
        for suffix in (".part-0a1b2c3d", " (1)"):
            with self.subTest(suffix):
                self.rename(a, suffix)
                code, _out, _err = self.sf("upgrade", "--forget-pins")
                self.assertEqual(code, 1)
                self.assertTrue([k for k in self.stub.files[self.rid] if "/pins/" in k and ".pre-0.12" not in k])
                files = self.stub.files[self.rid]
                if suffix == " (1)":          # ``get`` reads the numbered copy, and as it is the object, gives it the name (W512); then the pin may go
                    self.ok("get", "migrated/trip", "-o", str(self.work / "o"))
                else:
                    self.assertNotEqual(self.sf("get", "migrated/trip", "-o", str(self.work / "o"))[0], 0)
                    key = next(k for k in self.blob_names() if k.endswith(suffix))
                    files[key[:-len(suffix)]] = files.pop(key)
                self.assertTrue([k for k in self.blob_names() if k.endswith("/" + a)])
                self.stub.listing_cache.clear()

    def test_one_unreadable_object_does_not_stop_the_other_folders_and_the_dry_run_says_it(self):
        a = self.old_put("a.txt", b"alpha")
        pins.write(self.store, "aa", [refs.parse("sha256:" + a)])
        self.ok("upgrade")
        self.unlock()
        n, y = self.old_put("n.txt", b"new one"), self.old_put("y.txt", b"yankee")
        pins.write(self.store, "aa", [refs.parse("sha256:" + n)])
        pins.write(self.store, "zz", [refs.parse("sha256:" + y)])
        self.rename(a, " (1)")
        self.assertEqual(self.sf("upgrade", "--dry-run")[0], 1)
        self.assertEqual(self.sf("upgrade")[0], 1)
        self.assertIn("zz", self.ok("ls", "migrated"))


class TheLock(_Old):
    """Round 34, Opus 1: after ``migrate`` every object 0.11 could refer to has a name, and 0.11 writes no more."""

    def old_client(self) -> "store_mod.Store":
        old = store_mod.Store(self.store.client, self.store.repo_id, self.store.root, self.store.cache)
        old.check_root(create=False)
        return old

    def test_an_object_a_dead_put_names_is_named_by_migrate_too(self):
        x = self.old_put("x.txt", b"referred to from git")
        writer = overlay_put.OverlayWriter(self.store, "m1")
        writer.write_pending(writer.read_store().next_seq(), [x], 100)       # a 0.12 put of the same bytes that died before its layer
        self.ok("upgrade")
        self.assertIn(f"sha256-{x[:12]}", self.ok("ls", "migrated/_unpinned"))

    def test_an_object_a_0_12_name_holds_is_named_by_migrate_too(self):
        y = self.old_put("y.txt", b"both old and new")
        self.write("mine.txt", b"both old and new")
        self.ok("put", "mine.txt")
        self.ok("upgrade")
        self.assertIn(f"sha256-{y[:12]}", self.ok("ls", "migrated/_unpinned"))

    def test_migrate_locks_and_a_dry_run_does_not(self):
        self.old_put("a.txt", b"alpha")
        self.assertIn("stop 0.11 machines", self.ok("upgrade", "--dry-run"))
        self.assertFalse(self.old_client().locked)
        self.ok("upgrade")
        old = self.old_client()
        self.assertTrue(old.locked)
        with self.assertRaises(store_mod.StoreError):
            old.put(self.write("late.txt", b"late", base=self.elsewhere))

    def test_a_migration_that_did_not_finish_does_not_lock(self):
        self.old_put("a.txt", b"alpha")
        failed = [(overlay_migrate.Layer("migrated/_unpinned", {}), overlay_put.PutResult("failed", why="no"))]
        with mock.patch.object(overlay_migrate, "write_plan", return_value=failed):
            code, out, err = self.sf("upgrade")
        self.assertEqual(code, 1)
        self.assertIn("migrated/_unpinned/ was not written: no", out + err)
        self.assertFalse(self.old_client().locked)

    def test_init_locks_a_store_it_makes(self):
        for key in [k for k in self.stub.files[self.rid] if k.endswith("/.seafile-store")]:
            del self.stub.files[self.rid][key]
        self.store._marker_checked = False
        self.cfg = self.work / "cfg2"
        self.machine = overlay_cli.Machine(home=str(self.home), config_dir=self.cfg, cwd=lambda: self.cwd, env={}, label="m2", open_store=lambda address: self.store, now=self.now)
        self.ok("init", ADDRESS)
        self.assertTrue(self.old_client().locked)

    def test_the_last_naming_pass_does_not_believe_a_listing_from_before_a_put(self):
        """W695: a 0.11 put ended just before the lock, and ``blobs/`` was then listed as it had been before it."""
        late = b"put by 0.11 just before the lock"
        for where in ("/blobs/", "/"):
            with self.subTest(lagging=where):
                self.setUp()
                self.old_put("a.txt", b"alpha")
                real = store_mod.Store.lock

                def lock(store, real=real, where=where, **kw):
                    before = self.stub.snapshot()
                    self.late = self.old_put("late.txt", late)
                    real(store, **kw)
                    self.stub.lagging_replica(before, lambda path, _actor: where in path + "/")

                with mock.patch.object(store_mod.Store, "lock", lock):
                    code, out, err = self.sf("upgrade")
                self.assertNotEqual(code, 0, out + err)
                if where == "/blobs/":          # a server that lags for everything already fails at the record just written
                    self.assertIn("nothing is decided from it", out + err)
                code, out, err = self.sf("upgrade")          # the server still lags: the plain rerun does not end it either
                self.assertNotEqual(code, 0, out + err)
                self.stub.lag.clear()
                self.assertTrue(self.old_client().names_owed)
                self.ok("upgrade")
                self.assertFalse(self.old_client().names_owed)
                self.assertIn(self.late[:12], self.ok("ls", "migrated/_unpinned"))

    def test_an_upgrade_that_died_after_the_lock_is_finished_by_the_next_and_frees_nothing_until_then(self):
        """W684: a 0.11 put that ended just before the lock.  The power went; the lock alone said "upgraded", the next run named nothing, and `free` took the object."""
        class PowerCut(BaseException):
            pass

        real, late = store_mod.Store.lock, b"put by 0.11 just before the lock"

        def lock(store, **kwargs):
            self.late = self.old_put("late.txt", late)
            real(store, **kwargs)
            raise PowerCut

        self.old_put("a.txt", b"alpha")
        with mock.patch.object(store_mod.Store, "lock", lock), self.assertRaises(PowerCut):
            self.sf("upgrade")
        self.store._marker_checked = False
        self.assertTrue(self.old_client().locked)
        self.write("mine.txt", late)          # the same bytes come and go here
        self.ok("put", "mine.txt")
        self.ok("delete", "mine.txt", "--yes")
        self.stub.clock += 40 * 86400
        code, out, err = self.sf("free")
        self.assertIn("run `sfblob upgrade` again", out + err)
        self.assertEqual(self.store.lacking({self.late: len(late)}), set())
        self.ok("upgrade")
        self.assertIn(f"sha256-{self.late[:12]}", self.ok("ls", "migrated/_unpinned"))
        self.assertFalse(self.old_client().names_owed)
        self.assertNotIn("interrupted", "".join(map(str, self.sf("free")[1:])))


    def test_a_name_all_that_stops_before_its_layer_makes_nothing_garbage(self):
        """W707: the objects were there before the run, so its pending file only keeps, whatever the marker says: `free` took them for what a dead put had left."""
        class PowerCut(BaseException):
            pass
        self.old_put("a.txt", b"alpha")
        self.assertFalse(self.store.locked)          # a 0.11 put that looked at the marker before the upgrade locked the store
        self.ok("upgrade")
        late = self.old_put("late.txt", b"stored by 0.11 after the lock")

        def left() -> "list[str]":
            return [name for name in self.stub.files[self.rid] if "/pending/" in name]
        before = set(left())
        real = type(self.store.client).upload_file

        def upload(client, repo_id, folder, name, *args, **kwargs):
            if "/layers" in folder:
                raise PowerCut
            return real(client, repo_id, folder, name, *args, **kwargs)
        with mock.patch.object(type(self.store.client), "upload_file", upload), self.assertRaises(PowerCut):
            self.sf("upgrade", "--name-all")
        self.assertTrue(set(left()) - before)
        self.assertFalse(self.old_client().names_owed)
        self.write("mine.txt", b"stored by 0.11 after the lock")          # the same bytes come and go: only the upgrade's record says that they were there before
        self.ok("put", "mine.txt")
        self.ok("delete", "mine.txt", "--yes")
        for _ in range(3):
            self.stub.clock += 40 * 86400
            code, out, err = self.sf("free")
            self.assertEqual(code, 0, out + err)
            self.assertIn("an upgrade was stopped before it had named what it found", out + err)
            self.assertTrue(any(name.endswith("/" + late) for name in self.blob_names()))
        self.write("other.txt", b"deleted by its owner")
        self.ok("put", "other.txt")
        self.ok("delete", "other.txt", "--yes")
        self.ok("upgrade")          # the plain one: it names what is owed, and nothing else
        self.assertEqual(self.ok("ls", "migrated/_unpinned").count("sha256-"), 2)
        self.assertIn(late[:12], self.ok("ls", "migrated/_unpinned"))
        self.stub.clock += 40 * 86400
        self.assertNotIn("an upgrade was stopped", "".join(map(str, self.sf("free")[1:])))
        self.assertFalse(set(left()) - before, "its record goes once the names are there")

    def test_a_name_that_a_person_deleted_is_not_owed_again(self):
        """The upgrade ended and its record stayed: `free` kept what was deleted for good, and told the person to run the command that brings it back."""
        gone = self.old_put("a.txt", b"alpha")
        with mock.patch.object(overlay_put.OverlayWriter, "delete_copies"):
            self.ok("upgrade")
        self.assertTrue([name for name in self.stub.files[self.rid] if "/pending/" in name])
        self.ok("delete", "migrated/_unpinned", "--yes")
        for _ in range(3):
            self.stub.clock += 40 * 86400
            self.assertNotIn("an upgrade was stopped", self.ok("free"))
        self.assertFalse(any(name.endswith("/" + gone) for name in self.blob_names()))

    def test_a_name_all_that_fails_keeps_its_record_as_one_that_was_cut_off_does(self):
        """W723: an error or Ctrl-C took the record out on the way, since an upgrade uploads nothing, and `free` took the object once its bytes had come and gone."""
        self.old_put("a.txt", b"alpha")
        self.ok("upgrade")
        self.stub.clock += 2 * 86400
        self.assertNotIn("never finished", self.ok("status"), "the empty record of an upgrade that ended well is no put")
        late = self.old_put("late.txt", b"stored by 0.11 after the lock")
        for stop in (SeafileAPIError("HTTP 500"), KeyboardInterrupt()):
            with mock.patch.object(overlay_put.OverlayWriter, "_ensure_objects", side_effect=stop):
                if isinstance(stop, KeyboardInterrupt):
                    with contextlib.suppress(KeyboardInterrupt):
                        self.sf("upgrade", "--name-all")
                else:
                    self.assertNotEqual(self.sf("upgrade", "--name-all")[0], 0)
        self.write("mine.txt", b"stored by 0.11 after the lock")
        self.ok("put", "mine.txt")
        self.ok("delete", "mine.txt", "--yes")
        self.stub.clock += 40 * 86400
        self.assertNotIn("never finished", self.ok("status"))
        self.assertIn("an upgrade was stopped before it had named what it found", "".join(map(str, self.sf("free")[1:])))
        self.assertTrue(any(name.endswith("/" + late) for name in self.blob_names()))

    def test_a_damaged_record_of_owed_names_is_not_repaired_away(self):
        """W729: `status --repair` deleted it without a word, and `free` then deleted the object that it alone said was to have a name."""
        self.old_put("a.txt", b"alpha")
        self.a_damaged_record_of_owed_names()

    def test_nor_in_a_store_that_had_nothing_to_name_at_its_upgrade(self):
        self.a_damaged_record_of_owed_names()

    def test_a_free_that_was_running_sees_the_note_of_a_repair_elsewhere(self):
        """W739: it judged by the marker it had read when it began."""
        self.a_damaged_record_of_owed_names(free_first=True)

    def a_free_that_was_stopped(self) -> str:
        """0.11 stored bytes after the lock that 0.12 had stored and deleted, and `free` was stopped after it had set them aside."""
        self.old_put("a.txt", b"alpha")
        self.ok("upgrade")
        late = self.old_put("late.txt", b"stored by 0.11 after the lock")
        self.write("mine.txt", b"stored by 0.11 after the lock")
        self.ok("put", "mine.txt")
        self.stub.clock += 10
        self.ok("delete", "mine.txt", "--yes")
        self.stub.clock += 40 * 86400
        real = SeafileClient.rename_entry_result

        def then_stopped(client, *args):
            real(client, *args)
            raise KeyboardInterrupt
        with mock.patch.object(SeafileClient, "rename_entry_result", then_stopped):
            self.sf("free")
        (aside,) = [n for n in self.stub.files[self.rid] if late in n]
        self.assertIn(".gc-", aside)
        return late

    def test_an_object_that_a_stopped_free_had_set_aside_is_named(self):
        """W744: `upgrade` did not see it, said nothing and ended with 0, and the next `free` deleted it."""
        late = self.a_free_that_was_stopped()
        self.assertIn("would be brought back", "".join(map(str, self.sf("upgrade", "--name-all", "--dry-run")[1:])))
        self.assertFalse(any(name.endswith("/" + late) for name in self.blob_names()))
        self.assertIn("were brought back", "".join(map(str, self.sf("upgrade", "--name-all")[1:])))
        self.assertIn(late[:12], self.ok("ls", "migrated/_unpinned"))
        self.stub.clock += 7200
        self.ok("free")
        self.assertTrue(any(name.endswith("/" + late) for name in self.blob_names()))

    def test_one_wrong_download_does_not_make_it_damaged(self):
        """W752: it was called damaged, nothing was owed any more, and the next `free` deleted the only copy."""
        real = SeafileClient.download_file_to
        for bodies, ends in ((b"?", 0), (b"?!", 1)):          # the second download is right; two that differ say nothing
            with self.subTest(bodies):
                files = self.stub.files[self.rid]
                before = dict(files)
                late, left = self.a_free_that_was_stopped(), list(bodies)

                def garbled(client, repo_id, path, dest, *a, late=late, left=left, **k):
                    if late in path and left:
                        k["hasher"].update(bytes([left.pop(0)]) * k["max_bytes"])
                        return True
                    return real(client, repo_id, path, dest, *a, **k)
                with mock.patch.object(SeafileClient, "download_file_to", garbled):
                    code, out, err = self.sf("upgrade", "--name-all")
                self.assertEqual(code, ends, (out, err))
                self.assertNotIn("damaged", err)
                self.stub.clock += 7200
                self.sf("free")
                self.assertTrue(any(late in name for name in self.blob_names()), "free deleted the only copy")
                files.clear()
                files.update(before)
                self.stub.listing_cache.clear()
                self.store.marker, self.store._marker_checked = {}, False

    def test_one_that_could_not_be_brought_back_is_kept_until_it_can(self):
        """The first form of W744 called it damaged and said to delete it, and the next `free` deleted it by itself."""
        for ends, wrong in ((1, SeafileAPIError("HTTP 500")), (130, KeyboardInterrupt())):
            with self.subTest(type(wrong).__name__):
                files = self.stub.files[self.rid]
                before = dict(files)
                late = self.a_free_that_was_stopped()
                with mock.patch.object(SeafileClient, "rename_entry_result", side_effect=wrong):
                    code, out, err = self.sf("upgrade", "--name-all")
                self.assertEqual(code, ends, (out, err))
                if ends == 1:
                    self.assertIn("could not be read or renamed", err)
                    self.assertIn("Do not delete these files", err)
                self.stub.clock += 7200
                self.sf("free")
                self.assertTrue(any(late in name for name in self.blob_names()), "free deleted the only copy")
                self.ok("upgrade", "--name-all")
                self.assertIn(late[:12], self.ok("ls", "migrated/_unpinned"))
                self.assertIn("nothing is due", self.ok("free"))
                files.clear()
                files.update(before)
                self.stub.listing_cache.clear()
                self.store.marker, self.store._marker_checked = {}, False

    def test_a_copy_that_could_not_be_read_ends_with_1_in_a_dry_run_too(self):
        self.a_free_that_was_stopped()
        with mock.patch("git_remote_seafile.blob.recover._holds", side_effect=SeafileAPIError("HTTP 500")):
            for more in (("--dry-run",), ()):
                code, out, err = self.sf("upgrade", "--name-all", *more)
                self.assertEqual(code, 1, (out, err))
                self.assertIn("could not be read or renamed", err)

    def test_a_named_one_that_could_not_be_brought_back_is_not_called_lost(self):
        """Two warnings about one file: "do not delete it", and "it has no stored object, delete the name"."""
        x = self.old_put("a.txt", b"alpha")
        self.ok("upgrade")
        files = self.stub.files[self.rid]
        whole = next(n for n in files if n.endswith("/" + x))
        files[f"{whole}.gc-{'1' * 18}"] = files.pop(whole)
        self.stub.listing_cache.clear()
        with mock.patch.object(SeafileClient, "rename_entry_result", side_effect=SeafileAPIError("HTTP 500")):
            code, out, err = self.sf("upgrade")
        self.assertEqual(code, 1, (out, err))
        self.assertIn("could not be read or renamed", err)
        self.assertNotIn("sfblob delete", err)
        self.assertNotIn("frees nothing", err)
        self.ok("upgrade")
        self.assertIn(whole, files)

    def test_a_damaged_copy_does_not_get_the_name(self):
        """Under it, the next `put` of the right bytes said that they were there already, and stored nothing."""
        late = self.a_free_that_was_stopped()
        files = self.stub.files[self.rid]
        aside = next(n for n in files if late in n)
        whole = files[aside]
        files[aside] = b"X" + whole[1:]
        self.stub.listing_cache.clear()
        self.assertIn("are damaged in every copy", "".join(map(str, self.sf("upgrade", "--name-all")[1:])))
        self.assertFalse(any(name.endswith("/" + late) for name in self.blob_names()))
        self.write("again.txt", whole)
        self.ok("put", "again.txt")
        self.assertEqual(files[next(n for n in files if n.endswith("/" + late))], whole)

    def test_the_scan_keeps_an_objects_own_copies_only(self):
        a, b = "ab" + "0" * 62, "ab" + "1" * 62
        names = [f"{a}.gc-{'1' * 18}", f"{a} (1)", b, f"{b}.gc-{'1' * 18}", "ab" + "2" * 62]
        listing = [{"name": n, "type": "file", "size": 1} for n in names]
        found = gcreport.scan(self.store, lambda fan: listing if fan else [{"name": "ab", "type": "dir"}])
        self.assertEqual({h: sorted(kept) for h, kept in found.aside.items()}, {a: sorted(names[:2])})

    def test_a_library_put_back_while_free_works_loses_nothing(self):
        """W743: a machine without a cache took the store from before the upgrade for an empty one, after it had set the objects aside."""
        kept = self.old_put("a.txt", b"alpha")
        files = self.stub.files[self.rid]
        before = dict(files)
        self.ok("upgrade")
        self.stub.clock += 100
        self.ok("delete", "migrated/_unpinned", "--yes")
        self.stub.clock += 40 * 86400
        real = SeafileClient.rename_entry_result
        for back in ("all of it", "the layers", "the marker"):          # each guard by itself too
            with self.subTest(back):
                now, done = dict(files), []

                def put_back(client, *args, now=now, done=done, back=back):
                    if not done:
                        done.append(1)
                        new = {"all of it": lambda n: "/gc/" in n, "the layers": lambda n: "/layers/" not in n, "the marker": lambda n: not n.endswith("/" + store_mod.MARKER)}[back]
                        files.clear()
                        files.update({**before, **{n: d for n, d in now.items() if new(n)}})
                        self.stub.listing_cache.clear()
                    return real(client, *args)
                self.store.marker, self.store._marker_checked = {}, False
                cold = dataclasses.replace(self.machine, cache_dir=self.work / f"cold-{back[-6:]}")
                with mock.patch.object(SeafileClient, "rename_entry_result", put_back):
                    said = self.sf("free", machine=cold)
                self.assertTrue(done, said)
                self.assertTrue(any(name.endswith("/" + kept) for name in self.blob_names()), (said, self.blob_names()))
                files.clear()
                files.update(now)
                self.stub.listing_cache.clear()

    def test_a_put_does_not_say_already_there_of_what_was_deleted_while_it_hashed(self):
        """W745: the store was read first, then hours of hashing, then the answer from the old read."""
        self.write("d/a.txt", b"alpha alpha")
        self.write("k.txt", b"keep")
        self.ok("put", "d", "k.txt")
        self.stub.clock += 100
        real = hashcache.hasher

        def hasher(*args, **kwargs):
            inner, done = real(*args, **kwargs), []

            def run(paths):
                found = inner(paths)
                if not done:
                    done.append(1)
                    self.ok("delete", "d", "--yes")
                return found
            return run
        with mock.patch.object(hashcache, "hasher", hasher):
            self.assertNotIn("already there", self.ok("put", "d", "--rehash"))
        self.assertIn("a.txt", self.ok("ls", "d"))

    def test_one_old_listing_does_not_make_a_put_say_already_there(self):
        """W765: a listing of ``deletes/0`` from before the delete of another machine, with its own id; ``free`` deleted the bytes later."""
        self.write("d/a.txt", b"alpha alpha")
        self.write("k.txt", b"keep")
        self.ok("put", "d", "k.txt")
        self.ok("delete", "k.txt", "--yes")
        self.stub.clock += 100
        real = OverlayWriter._listing
        folder = "deletes/0"
        old = real(OverlayWriter(self.store, "linux"), folder)
        self.assertIsNotNone(old)
        self.ok("delete", "d", "--yes")
        self.stub.clock += 100
        given = []

        def listing(writer, rel, *args, **kwargs):
            if rel == folder and not given:
                given.append(rel)
                return old
            return real(writer, rel, *args, **kwargs)
        with mock.patch.object(OverlayWriter, "_listing", listing):
            self.assertNotIn("already there", self.ok("put", "d"))
        self.assertEqual(given, [folder])
        self.assertIn("a.txt", self.ok("ls", "d"))
        self.assertIn("already there", self.ok("put", "d"))

    def test_an_old_root_that_agrees_with_the_old_read_is_not_believed(self):
        """W785: the listing of ``deletes`` and then the root's, both from before the delete of another machine: they agree, and "already there" was said of files in no view."""
        self.write("d/a.txt", b"alpha alpha")
        self.write("k.txt", b"keep")
        self.ok("put", "d", "k.txt")
        self.ok("delete", "k.txt", "--yes")
        self.stub.clock += 100
        before = {rel: OverlayWriter._listing(OverlayWriter(self.store, "linux"), rel) for rel in ("", "deletes", "deletes/0")}
        root = freshness._root(self.store)
        self.ok("delete", "d", "--yes")
        self.stub.clock += 100
        for roots in (1, 2):          # the root asked for again after a listing that did not fit is old as well
            with self.subTest(roots=roots):
                self._put_with_old_answers(before, root, roots)
                self.assertIn("a.txt", self.ok("ls", "d"))
                self.ok("delete", "d", "--yes")
                self.stub.clock += 100

    def _put_with_old_answers(self, before, root, roots):
        read, look, given = OverlayWriter._listing, freshness._root, []

        def listing(writer, rel, *args, **kwargs):
            if before.get(rel) is not None and rel not in given:
                given.append(rel)
                return before[rel]
            return read(writer, rel, *args, **kwargs)

        def old_root(store, *args, **kwargs):
            if given.count("root") < roots:
                given.append("root")
                return root
            return look(store, *args, **kwargs)
        with mock.patch.object(OverlayWriter, "_listing", listing), mock.patch.object(freshness, "_root", old_root):
            self.assertNotIn("already there", self.ok("put", "d"))
        self.assertEqual(given.count("root"), roots)
        self.assertIn("deletes/0", given)

    def test_already_there_leaves_no_record_behind(self):
        """The record written for the proof would make the next puts store again until it expired."""
        self.write("d/a.txt", b"alpha alpha")
        self.ok("put", "d")
        before = sorted(self.stub.files[self.rid])
        for _ in range(2):
            self.assertIn("already there", self.ok("put", "d"))
        self.assertEqual(sorted(self.stub.files[self.rid]), before)

    def test_a_put_with_nothing_to_store_needs_no_room_on_the_server(self):
        """Check of W785: the record for the proof could not be written, and a nightly put of unchanged files failed on a full library."""
        self.write("d/a.txt", b"alpha alpha")
        self.ok("put", "d")
        for status in (443, 403, 500):
            with self.subTest(status=status), mock.patch.object(SeafileClient, "upload_file", side_effect=SeafileAPIError("Out of quota", http_status=status)):
                rc, out, err = self.sf("put", "d")
                self.assertEqual(rc, 0, out + err)
                self.assertIn("already there", out)
                self.assertIn("rests on its listings alone", out + err)

    def test_two_puts_of_the_same_files_do_not_wait_for_each_other(self):
        """Check of W785: each took the other's record for a put under way, and both stored a layer more, every night."""
        self.write("d/a.txt", b"alpha alpha")
        self.ok("put", "d")
        before = sorted(self.stub.files[self.rid])
        real, others = OverlayWriter.witness, []

        def witness(writer, w, *args):
            if not others:
                others.append(writer.write_pending(9, [], 3600, kind="undo")[0])
                self.stub.listing_cache.clear()
            return real(writer, w, *args)
        with mock.patch.object(OverlayWriter, "witness", witness):
            self.assertIn("already there", self.ok("put", "d"))
        self.assertIn("already there", self.ok("put", "d"))          # the other's is still there, read at the start
        self.assertEqual([n for n in sorted(self.stub.files[self.rid]) if n not in before and "/layers/" in n], [])

    def test_a_renamed_record_is_not_called_a_file_to_delete(self):
        files = self.stub.files[self.rid]
        self.write("x.txt", b"x")
        self.ok("put", "x.txt")
        self.ok("delete", "x.txt", "--yes")
        name = next(n for n in files if "/deletes/" in n)
        files[name.replace(".", " (SFConflict a@example.com 2026-12-30).", 1) if "." in name.rsplit("/", 1)[1] else name + " (SFConflict a@example.com 2026-12-30)"] = files.pop(name)
        self.stub.listing_cache.clear()
        said = "".join(map(str, self.sf("status", "--repair", "--yes")[1:]))
        self.assertIn("looks like a renamed record of this store: do not delete it", said)
        self.assertNotIn("Only if no newer version", said)

    def test_a_store_this_version_made_owes_no_names(self):
        self.assertFalse(self.store.was_of_0_11)          # nor does a damaged file under pending/ there send anybody to `upgrade`

    def a_damaged_record_of_owed_names(self, *, free_first: bool = False) -> None:
        self.ok("upgrade")
        late = self.old_put("late.txt", b"stored by 0.11 after the lock")
        files = self.stub.files[self.rid]
        before = set(files)
        with mock.patch.object(overlay_put.OverlayWriter, "_ensure_objects", side_effect=SeafileAPIError("HTTP 500")):
            self.sf("upgrade", "--name-all")
        record = max((n for n in set(files) - before if "/pending/" in n), key=lambda n: len(files[n]))          # the other is empty
        self.write("mine.txt", b"stored by 0.11 after the lock")
        self.ok("put", "mine.txt")
        self.ok("delete", "mine.txt", "--yes")
        files[record] = files[record][:-3]
        self.stub.listing_cache.clear()
        self.stub.clock += 40 * 86400
        said: "list[str]" = []

        def repair() -> None:
            if not said:
                said.append("")
                before = self.store.marker
                said[0] = self.ok("status", "--repair", "--yes")
                self.store.marker = before          # the repair is another machine's: this one still has what it read
        real = overlay_put.OverlayWriter.read_store

        def after_a_repair(writer, *args, **kwargs):
            repair()
            return real(writer, *args, **kwargs)
        if not free_first:
            repair()
            self.store._marker_checked = False
        with mock.patch.object(overlay_put.OverlayWriter, "read_store", after_a_repair):
            self.assertIn("run `sfblob upgrade` again", "".join(map(str, self.sf("free")[1:])))
        self.assertIn("nothing is freed until `sfblob upgrade` has named them", said[0])
        self.assertNotIn(record, files)
        self.assertTrue(any(name.endswith("/" + late) for name in self.blob_names()))
        self.ok("upgrade")
        self.assertIn(late[:12], self.ok("ls", "migrated/_unpinned"))
        self.assertFalse(self.old_client().names_owed)

    def test_a_note_that_came_after_the_plan_is_left(self):
        """W723: the plan was made without it, nothing more was named, and the note was taken out as if everything had been: `free` was open again."""
        self.old_put("a.txt", b"alpha")
        self.ok("upgrade")
        late, real = self.old_put("late.txt", b"stored by 0.11 after the lock"), overlay_migrate.make_plan

        def planned(*args, **kwargs):
            plan = real(*args, **kwargs)
            (key,) = [n for n in self.stub.files[self.rid] if n.endswith("/.seafile-store") and self.store.root.strip("/") + "/.seafile-store" in n]
            self.stub.files[self.rid][key] = json.dumps({**json.loads(self.stub.files[self.rid][key]), "compat": ["names-owed"]}).encode()
            self.stub.listing_cache.clear()
            return plan
        with mock.patch.object(overlay_migrate, "make_plan", planned):
            self.ok("upgrade")
        self.assertTrue(self.old_client().names_owed)
        self.store._marker_checked = False
        self.ok("upgrade")
        self.assertIn(late[:12], self.ok("ls", "migrated/_unpinned"))
        self.assertFalse(self.old_client().names_owed)

    def test_the_end_of_an_upgrade_that_was_not_written_down_is_said(self):
        self.old_put("a.txt", b"alpha")
        real = store_mod.Store._replace_marker

        def lost(store, marker, what):
            if "upgrade ended" not in what:
                real(store, marker, what)
        with mock.patch.object(store_mod.Store, "_replace_marker", lost):
            code, out, err = self.sf("upgrade")
        self.assertEqual(code, 1, out + err)
        self.assertIn("still says that an upgrade is not finished: run the command again", err)
        self.ok("upgrade")
        self.assertFalse(self.old_client().names_owed)


class ALibraryPutBackDuringTheUpgrade(_Old):
    def test_the_folders_named_before_must_still_be_there(self):
        """This machine keeps no memory here (as with a locked cache): what this very command wrote is still known."""
        before = dict(self.stub.files[self.rid])          # the empty store
        a = self.old_put("a.txt", b"alpha")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a)])
        real = self.store.lock

        def put_back_then_lock(**kwargs):
            files = self.stub.files[self.rid]
            files.clear()
            files.update(before)
            self.stub.listing_cache.clear()
            put_back.append(1)
            real(**kwargs)

        put_back: "list[int]" = []
        self.assertIsNone(self.machine.cache_dir)
        with mock.patch.object(self.store, "lock", put_back_then_lock):
            code, out, err = self.sf("upgrade")
        self.assertEqual(code, 1, out + err)
        self.assertNotIn("migrated 1 folder", out)
        self.assertEqual(put_back, [1])
        self.assertIn("the store history is incomplete", err)

    def test_an_object_lost_after_its_folder_was_named_is_not_called_unwritten(self):
        a = self.old_put("a.txt", b"alpha")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a)])
        real = overlay_put.OverlayWriter._require_stored

        def lost(writer, *args):
            files = self.stub.files[self.rid]
            for key in [k for k in self.blob_names() if k.endswith("/" + a)]:
                files.pop(key)
            self.stub.listing_cache.clear()
            writer._seen_folders = {}
            real(writer, *args)

        with mock.patch.object(overlay_put.OverlayWriter, "_require_stored", lost):
            code, _out, err = self.sf("upgrade")
        self.assertEqual(code, 1)
        self.assertIn("migrated/trip/ was written, and stored objects it names are gone", err)
        self.assertNotIn("run the put again", err)
        self.assertIn("has no stored object", self.sf("upgrade")[2])          # what the note advises says which


class AnUpgradeThatStopsHalfWay(_Old):
    def setUp(self) -> None:
        super().setUp()
        for name in ("one", "two"):
            pins.write(self.store, name, [refs.parse("sha256:" + self.old_put(name + ".txt", name.encode()))])

    def test_the_folders_it_wrote_are_said(self):
        real, puts = overlay_put.OverlayWriter.put, []

        def put(writer, *args, **kwargs):
            puts.append(1)
            if len(puts) == 2:
                raise store_mod.StoreError("HTTP 500 (injected)")
            return real(writer, *args, **kwargs)

        with mock.patch.object(overlay_put.OverlayWriter, "put", put):
            code, out, err = self.sf("upgrade")
        self.assertEqual(code, 1, out + err)
        self.assertIn("migrated/one/: 1 file", out)

    def test_the_folders_it_wrote_are_in_the_json_document_too(self):
        real, puts = overlay_put.OverlayWriter.put, []

        def put(writer, *args, **kwargs):
            puts.append(1)
            if len(puts) == 2:
                raise store_mod.StoreError("HTTP 500 (injected)")
            return real(writer, *args, **kwargs)

        with mock.patch.object(overlay_put.OverlayWriter, "put", put):
            _code, out, _err = self.sf("upgrade", "--json")
        self.assertIn("migrated/one/: 1 file", json.loads(out).get("lines", []))

    def test_a_folder_that_landed_unseen_is_not_called_unwritten(self):
        real = overlay_put.OverlayWriter.write_record

        def write(writer, kind, obj):
            real(writer, kind, obj)
            raise store_mod.StoreError("HTTP 500 (injected)")          # it landed, and the listing that looks for it failed

        def once(writer, kind, obj):
            return (write if kind == "layer" else real)(writer, kind, obj)

        with mock.patch.object(overlay_put.OverlayWriter, "write_record", once):
            code, out, err = self.sf("upgrade")
        self.assertEqual(code, 1, out + err)
        self.assertNotIn("was not written", err)
        self.assertIn("whether migrated/one/ was stored completely is not known:", err)
        self.assertIn("2 folders already there", self.ok("upgrade"))

    def marker_upload(self, lands: bool):
        real = type(self.store.client).upload_file

        def upload(client, repo, folder, name, data, **kwargs):
            if name != store_mod.MARKER:
                return real(client, repo, folder, name, data, **kwargs)
            if lands:
                real(client, repo, folder, name, data, **kwargs)
            raise store_mod.SeafileAPIError("HTTP 500 (injected)")

        return mock.patch.object(type(self.store.client), "upload_file", upload)

    def test_a_lock_that_landed_unanswered_is_a_lock(self):
        """The run ended there, and the next one, over a locked store, did not name what a 0.11 machine had added meanwhile."""
        with self.marker_upload(lands=True):
            out = self.ok("upgrade")
        self.assertIn("can no longer write to it", out)

    def test_a_lock_that_was_refused_says_so(self):
        with self.marker_upload(lands=False):
            code, out, err = self.sf("upgrade")
        self.assertEqual(code, 1, out + err)
        self.assertIn("could not lock the store", err)
        self.assertIn("run `sfblob upgrade --name-all`", err)
        self.assertNotIn("is now stopped", err)

    def test_a_store_that_is_locked_and_not_named_again_is_said(self):
        real = overlay_migrate.make_plan

        def make_plan(store, *args, **kwargs):
            if store.locked:
                raise store_mod.StoreError("HTTP 500 (injected)")
            return real(store, *args, **kwargs)

        with mock.patch.object(overlay_migrate, "make_plan", make_plan):
            code, out, err = self.sf("upgrade")
        self.assertEqual(code, 1, out + err)
        self.assertIn("run `sfblob upgrade --name-all`", err)
        self.ok("upgrade", "--name-all")


class TheWayBackOfAStore(_Old):
    def test_the_store_is_copied_before_old_versions_are_locked_out(self):
        root = self.store.root
        here = self.stub.files[self.rid]
        before = {p[len(root):]: v for p, v in here.items() if p.startswith(root + "/")}
        out = self.ok("upgrade", "--dry-run")
        self.assertIn("a backup copy", out)
        self.assertFalse([p for p in here if ".pre-0.12" in p])
        out = self.ok("upgrade")
        self.assertIn("To go back", out)
        copy = f"{root}.pre-0.12"
        self.assertEqual({p[len(copy):]: v for p, v in self.stub.files[self.rid].items() if p.startswith(copy + "/") and not p.endswith("UPGRADE-BACKUP.txt")}, before)

    def test_a_copy_that_would_not_fit_in_the_quota_is_not_started_and_nothing_is_locked(self):
        before = dict(self.stub.files[self.rid])
        self.stub.faults["quota"] = (990, 1000)          # 10 bytes free
        for args in (("upgrade",), ("upgrade", "--dry-run")):
            code, out, err = self.sf(*args)
            self.assertNotEqual(code, 0, args)
            self.assertIn("the quota has 10 free", out + err, args)
            self.assertEqual(self.stub.files[self.rid], before, args)

    def test_no_backup_makes_none_and_says_so(self):
        code, out, err = self.sf("upgrade", "--no-backup")
        self.assertEqual(code, 0, out + err)
        self.assertIn("Warning: no copy is made (--no-backup):", out + err)
        self.assertFalse([p for p in self.stub.files[self.rid] if ".pre-0.12" in p])


class TheMigration(_Old):
    def test_each_pin_and_what_no_pin_holds_become_names_and_nothing_is_uploaded_again(self):
        a, b, c = self.old_put("a.txt", b"alpha"), self.old_put("b.txt", b"bravo"), self.old_put("c.txt", b"loose")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a), refs.parse("sha256:" + b)])
        before = self.blob_names()
        out = self.ok("upgrade")
        self.assertIn("migrated 2 folders", out)
        self.assertEqual(self.blob_names(), before, "no object was uploaded, renamed or freed")
        listing = self.ok("ls", "migrated")
        self.assertIn("trip", listing)
        self.assertIn("_unpinned", listing)
        for h in (a, b):
            self.assertIn(f"sha256-{h[:12]}", self.ok("ls", "migrated/trip"))
        dest = self.work / "out"
        self.ok("get", "migrated/trip", "-o", str(dest))
        self.assertEqual(sorted(p.read_bytes() for p in dest.rglob("sha256-*")), [b"alpha", b"bravo"])
        self.assertTrue(any(c[:12] in line for line in self.ok("ls", "migrated/_unpinned").splitlines()))

    def test_a_blobs_folder_that_cannot_be_listed_stops_the_upgrade_before_it_locks_the_store(self):
        """W382: read as empty, nothing was named and the store was then locked."""
        self.old_put("a.txt", b"alpha")
        from git_remote_seafile.blob.store import Store
        real = Store._list_or_none
        with mock.patch.object(Store, "_list_or_none", lambda s, path, **kw: None if path.endswith("/blobs") else real(s, path, **kw)):
            code, out, err = self.sf("upgrade")
        self.assertNotEqual(code, 0, out)
        self.assertIn("nothing is decided", out + err)
        self.assertNotIn("migrated", self.ok("ls"))

    def test_the_pins_are_not_touched_so_a_0_11_client_still_works(self):
        a = self.old_put("a.txt", b"alpha")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a)])
        self.ok("upgrade")
        self.assertEqual(sorted(pins.read_all(self.store)), ["trip"])

    def test_a_record_file_names_the_files(self):
        a = self.old_put("a.txt", b"alpha")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a)])
        record = self.work / "trip.record"
        record.write_text(f"photos/day1/a.txt\t5\tsha256:{a}\n", encoding="utf-8")
        out = self.ok("upgrade", "--record", str(record))
        self.assertIn("1 named from a record", out)
        self.assertIn("a.txt", self.ok("ls", "migrated/trip/photos/day1"))

    def test_a_naming_pass_after_the_lock_that_failed_is_said_and_name_all_finishes_it(self):
        """Round 8 (W167 row 1): the store was stopped for 0.11, the last naming pass failed, and a plain rerun (the store being locked) named nothing more."""
        from unittest import mock
        from git_remote_seafile.blob import overlay_migrate
        a, c = self.old_put("a.txt", b"alpha"), self.old_put("c.txt", b"loose")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a)])
        real = overlay_migrate.write_plan
        calls = []

        def fail_the_second(writer, plan):
            calls.append(1)
            if len(calls) == 2:
                return [(layer, mock.Mock(outcome="refused", why="no")) for layer in plan.layers]
            return real(writer, plan)
        with mock.patch.object(overlay_migrate, "write_plan", side_effect=fail_the_second):
            code, out, err = self.sf("upgrade")
        self.assertIn("the last naming pass did not finish: run `sfblob upgrade --name-all`", out + err)
        self.assertNotEqual(code, 0)
        again = self.ok("upgrade", "--name-all")
        self.assertTrue(any(c[:12] in line for line in self.ok("ls", "migrated/_unpinned").splitlines()), again)

    def test_a_put_log_that_cannot_be_read_is_said_not_taken_for_no_names(self):
        """Round 8 (W167 row 6)."""
        from unittest import mock
        from git_remote_seafile.blob import overlay_migrate
        a = self.old_put("a.txt", b"alpha")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a)])
        notes: "list[str]" = []
        with mock.patch("pathlib.Path.read_text", side_effect=PermissionError("denied")), mock.patch("pathlib.Path.is_file", return_value=True):
            overlay_migrate._names_from([], self.store, notes)
        self.assertTrue(any("put log" in n and "could not be read" in n for n in notes), notes)

    def test_a_second_run_writes_nothing(self):
        a = self.old_put("a.txt", b"alpha")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a)])
        self.ok("upgrade")
        layers = len(self.writer.read_store().layers)
        out = self.ok("upgrade")
        self.assertIn("migrated 0 folders", out)
        self.assertIn("1 folder already there", out)
        self.assertEqual(len(self.writer.read_store().layers), layers)

    def test_a_later_loose_object_is_added_and_the_earlier_ones_stay(self):
        a, c = self.old_put("a.txt", b"alpha"), self.old_put("c.txt", b"loose")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a)])
        self.ok("upgrade")
        self.unlock()
        d = self.old_put("d.txt", b"another loose one")             # a bare 0.11 put from another machine, between two runs
        self.ok("upgrade")
        listing = self.ok("ls", "migrated/_unpinned")
        for h in (c, d):
            self.assertIn(f"sha256-{h[:12]}", listing)

    def test_a_pin_that_names_a_missing_object_is_a_hole_and_the_rest_is_migrated(self):
        a = self.old_put("a.txt", b"alpha")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a), refs.parse("sha256:" + "ab" * 32)])
        code, out, err = self.sf("upgrade")
        self.assertEqual(code, 0, (out, err))
        self.assertIn("trip (1 object)", err)
        self.assertIn("1 file in all", out)

    def test_an_empty_pin_is_said_and_nothing_is_written_for_it(self):
        real = pins.read_all
        pins.read_all = lambda store, strict=False: {"nothing": []}                          # type: ignore[assignment]  # a pin folder with no pin file in it (0.11 never writes one; a person may; the stub does not list empty folders)
        try:
            code, out, err = self.sf("upgrade")
        finally:
            pins.read_all = real                                                            # type: ignore[assignment]
        self.assertEqual(code, 0, (out, err))
        self.assertIn("Note: empty pins, nothing to name: nothing", err)

    def test_a_dry_run_writes_nothing(self):
        a = self.old_put("a.txt", b"alpha")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a)])
        layers = len(self.writer.read_store().layers)
        out = self.ok("upgrade", "--dry-run")
        self.assertIn("would migrate 1 folder", out)
        self.assertEqual(len(self.writer.read_store().layers), layers)

    def test_an_object_an_overlay_put_stored_is_named_under_unpinned_too(self):
        self.write("n.txt", b"overlay bytes")
        self.ok("put", "n.txt")
        a = self.old_put("a.txt", b"alpha")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a)])
        code, out, err = self.sf("upgrade", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["folders"], 2, "0.11 may refer to those bytes from outside the store: naming too much costs nothing (round 34)")

    def test_init_says_a_store_with_pins_is_a_0_11_store(self):
        a = self.old_put("a.txt", b"alpha")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a)])
        out = self.ok("init", "seafile://lib/other")
        self.assertIn("this is a 0.11 store (1 pin)", out)
        self.assertIn("sfblob upgrade", out)

    def test_a_read_only_share_refuses_before_writing(self):
        a = self.old_put("a.txt", b"alpha")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a)])
        def answer(path: str, **_kw):
            if path.startswith("/api2/server-info"):
                return {"features": []}
            if path.startswith("/api/v2.1/repos/"):
                return {"owner_email": "ci@grs.invalid", "permission": "r"}
            if path.startswith("/api2/repos/"):
                return {"owner": "share", "permission": "r"}
            return None

        self.store.client._json_or_none = answer                                    # type: ignore[method-assign]
        layers = len(self.writer.read_store().layers)
        for argv in (("upgrade",), ("upgrade", "--dry-run")):
            code, _out, err = self.sf(*argv)
            self.assertEqual(code, 1, argv)
            self.assertIn("read-only", err)
        self.assertEqual(len(self.writer.read_store().layers), layers)



class AMigratedNameWhoseObjectIsGoneIsNotAlreadyThere(_Old):
    def test_a_second_upgrade_says_so_and_fails(self):
        """Opus review 2026-12-26: "already there", exit 0, over a missing object."""
        self.old_put("a.txt", b"alpha")
        self.ok("upgrade", "--no-backup")
        for name in self.blob_names():
            del self.stub.files[self.rid][name]
            self.stub.touch(self.rid, name)
        code, out, err = self.sf("upgrade", "--no-backup", "--forget-pins")
        self.assertEqual(code, 1, out + err)
        self.assertIn("no stored object", err)


class BytesAreAskedForBeforeAnythingIsGivenUp(_Old):
    """Opus review 2026-12-26, second pass: a pin went first and its bytes were asked for afterwards; one hollow layer stopped the rest; the dry run promised what the run refuses."""

    def drop(self, data: bytes) -> None:
        digest = hashlib.sha256(data).hexdigest()
        for name in [n for n in self.blob_names() if n.endswith("/" + digest)]:
            del self.stub.files[self.rid][name]
            self.stub.touch(self.rid, name)

    def test_a_pin_whose_named_object_has_no_bytes_is_kept(self):
        x = self.old_put("x.txt", b"pinned bytes")
        pins.write(self.store, "keep", [refs.full(f"sha256:{x}")])
        self.write("mine.txt", b"pinned bytes")
        self.ok("put", "mine.txt")
        self.drop(b"pinned bytes")
        code, out, err = self.sf("upgrade", "--dry-run", "--forget-pins")
        self.assertEqual(code, 1, out + err)
        self.assertIn("--forget-pins would keep keep", err)
        code, out, err = self.sf("upgrade", "--no-backup", "--forget-pins")
        self.assertEqual(code, 1, out + err)
        self.assertIn("has a name and no stored bytes", out + err)
        self.assertIn("keep", pins.read_all(self.store))

    def test_one_migrated_file_without_bytes_does_not_stop_the_other_pins(self):
        a, b, c = (self.old_put(f"{n}.txt", n.encode() * 9) for n in "abc")
        pins.write(self.store, "keep", [refs.full(f"sha256:{a}")])
        self.ok("upgrade", "--no-backup")
        self.drop(b"a" * 9)
        pins.write(self.store, "keep", [refs.full(f"sha256:{a}"), refs.full(f"sha256:{b}")])
        pins.write(self.store, "zed", [refs.full(f"sha256:{c}")])
        _code, out, err = self.sf("upgrade", "--dry-run")
        self.assertIn("would migrate 1 folder", out, out + err)
        code, out, err = self.sf("upgrade", "--no-backup")
        self.assertEqual(code, 1, out + err)
        self.assertIn("migrated/zed/", out)
        self.assertIn("sfblob delete", err)

    def test_the_dry_run_of_an_upgrade_that_would_fail_fails(self):
        self.old_put("a.txt", b"alpha")
        self.ok("upgrade", "--no-backup")
        self.drop(b"alpha")
        code, out, err = self.sf("upgrade", "--dry-run")
        self.assertEqual(code, 1, out + err)
        self.assertNotIn("and then stop", out)

    def test_an_object_lost_between_the_two_naming_passes_is_named(self):
        self.old_put("a.txt", b"alpha")
        lock = store_mod.Store.lock

        def lose_then_lock(store, **kwargs):
            self.drop(b"alpha")
            return lock(store, **kwargs)

        with mock.patch.object(store_mod.Store, "lock", lose_then_lock):
            code, out, err = self.sf("upgrade", "--no-backup")
        self.assertEqual(code, 1, out + err)
        self.assertIn("no stored object", err)

    def test_a_migrated_object_that_was_cut_short_is_missing(self):
        self.old_put("a.txt", b"alpha")
        self.ok("upgrade", "--no-backup")
        (name,) = [n for n in self.blob_names()]
        self.stub.files[self.rid][name] = self.stub.files[self.rid][name][:2]
        self.stub.touch(self.rid, name)
        code, out, err = self.sf("upgrade", "--no-backup")
        self.assertEqual(code, 1, out + err)
        self.assertIn("no stored object", err)


class TheRound27Findings(_Old):
    def record_for(self, name: str, ref: str, size: int = 5) -> pathlib.Path:
        path = self.work / f"{name.replace('/', '_')}-{ref[:6]}.record"
        path.write_text(f"{name}\t{size}\tsha256:{ref}\n", encoding="utf-8")
        return path

    def test_a_second_run_keeps_an_earlier_loose_file_that_lives_in_a_folder(self):
        """Gemini 4.2.1: the taken names were the last component only, so a second ``sub/a.txt`` replaced the first in the view."""
        one = self.old_put("one.txt", b"first")
        self.ok("upgrade", "--record", str(self.record_for("sub/a.txt", one)))
        self.unlock()
        two = self.old_put("two.txt", b"second")
        self.ok("upgrade", "--record", str(self.record_for("sub/a.txt", two, 6)))
        self.assertIn("a.txt  5 bytes", self.ok("ls", "migrated/_unpinned/sub"), "the first file keeps the name it has (it was replaced by the second before)")
        self.assertIn(f"sha256-{two[:12]}", self.ok("ls", "migrated/_unpinned"), "the second took its hash name")

    def test_a_second_run_without_the_record_keeps_the_names(self):
        """W350: the pin's folder was rebuilt from the pin alone, and every name a record gave became ``sha256-``."""
        a, b = self.old_put("a.txt", b"alpha"), self.old_put("b.txt", b"bravo")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a)])
        self.ok("upgrade", "--record", str(self.record_for("photos/a.txt", a)))
        self.unlock()
        pins.write(self.store, "trip", [refs.parse("sha256:" + a), refs.parse("sha256:" + b)])          # 0.11 added to the pin since
        self.ok("upgrade")
        self.assertIn("a.txt", self.ok("ls", "migrated/trip/photos"))
        listing = self.ok("ls", "migrated/trip")
        self.assertIn(f"sha256-{b[:12]}", listing)
        self.assertNotIn(f"sha256-{a[:12]}", listing)

    def test_a_record_given_later_still_names_the_files(self):
        a = self.old_put("a.txt", b"alpha")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a)])
        self.ok("upgrade")
        self.ok("upgrade", "--record", str(self.record_for("photos/a.txt", a)))
        self.assertIn("a.txt", self.ok("ls", "migrated/trip/photos"))
        self.assertNotIn(f"sha256-{a[:12]}", self.ok("ls", "migrated/trip"))

    def test_a_file_put_into_a_migrated_folder_stays_through_a_second_run(self):
        a = self.old_put("a.txt", b"alpha")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a)])
        self.ok("upgrade")
        self.write("migrated/trip/mine.txt", b"mine")
        self.ok("put", "migrated/trip/mine.txt")
        self.ok("upgrade")
        self.assertIn("mine.txt", self.ok("ls", "migrated/trip"))

    def test_a_record_with_a_file_and_a_folder_of_one_name_does_not_abort_the_migration(self):
        a, b = self.old_put("a.txt", b"alpha"), self.old_put("b.txt", b"bravo")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a), refs.parse("sha256:" + b)])
        record = self.work / "clash.record"
        record.write_text(f"foo\t5\tsha256:{a}\nfoo/bar\t5\tsha256:{b}\n", encoding="utf-8")
        code, out, err = self.sf("upgrade", "--record", str(record))
        self.assertEqual(code, 0, (out, err))
        self.assertIn("1 named from a record", out)

    def test_a_record_file_that_is_not_there_is_refused_and_nothing_is_written(self):
        a = self.old_put("a.txt", b"alpha")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a)])
        layers = len(self.writer.read_store().layers)
        code, _o, err = self.sf("upgrade", "--record", str(self.work / "typo.txt"))
        self.assertEqual(code, 1)
        self.assertIn("is not a record file", err)
        self.assertEqual(len(self.writer.read_store().layers), layers)

    def test_init_says_a_store_with_loose_objects_and_no_pins_is_a_0_11_store(self):
        self.old_put("a.txt", b"alpha")
        out = self.ok("init", "seafile://lib/other")
        self.assertIn("this is a 0.11 store (objects and no pins)", out)

    def test_the_first_put_into_such_a_store_says_what_it_is_doing(self):
        self.old_put("a.txt", b"alpha")
        self.write("n.txt", b"new")
        code, _o, err = self.sf("put", "n.txt")
        self.assertEqual(code, 0, err)
        self.assertIn("this store was made by 0.11", err)


class TheWayFrom011(_Old):
    """0.11's own commands are gone: ``upgrade`` is the way over, and a ``sha256:`` reference still fetches its bytes."""

    def pin_files(self) -> "list[str]":
        return [k for k in self.stub.files.get(self.rid, {}) if "/pins/" in k and ".pre-0.12" not in k]

    def test_a_reference_from_011_fetches_the_bytes_after_the_upgrade(self):
        x = self.old_put("x.txt", b"kept in a script")
        self.ok("upgrade")
        self.ok("get", f"sha256:{x[:12]}", "-o", "back.bin")
        self.assertEqual((self.home / "back.bin").read_bytes(), b"kept in a script")
        (self.home / "out").mkdir()
        self.ok("get", f"sha256:{x}", "-o", "out")
        self.assertEqual((self.home / "out" / f"sha256-{x[:12]}").read_bytes(), b"kept in a script")

    def test_a_reference_needs_somewhere_to_go_and_overwrites_nothing(self):
        x = self.old_put("x.txt", b"bytes")
        self.ok("upgrade")
        code, _out, err = self.sf("get", f"sha256:{x}")
        self.assertEqual(code, 1)
        self.assertIn("needs -o", err)
        self.write("mine.bin", b"mine")
        code, _out, err = self.sf("get", f"sha256:{x}", "-o", "mine.bin")
        self.assertNotEqual(code, 0)
        self.assertEqual((self.home / "mine.bin").read_bytes(), b"mine")

    def test_the_pins_stay_unless_asked_and_go_once_their_files_have_names(self):
        x = self.old_put("x.txt", b"pinned bytes")
        pins.write(self.store, "keep", [refs.full(f"sha256:{x}")])
        self.ok("upgrade")
        self.assertEqual(len(self.pin_files()), 1)
        out = self.ok("upgrade", "--forget-pins")
        self.assertIn("forgot the 0.11 pin keep", out)
        self.assertEqual(self.pin_files(), [])
        self.assertIn("x.txt" if "x.txt" in self.ok("ls", "migrated/keep") else f"sha256-{x[:12]}", self.ok("ls", "migrated/keep"))

    def test_a_pin_is_kept_when_the_listing_did_not_show_what_it_names(self):
        x = self.old_put("x.txt", b"pinned bytes")
        pins.write(self.store, "keep", [refs.full(f"sha256:{x}")])
        self.ok("upgrade")
        unnamed = overlay.Store()
        with mock.patch("git_remote_seafile.blob.gcreport.scan", return_value=gcreport.Report()), \
                mock.patch("git_remote_seafile.blob.overlay_ops.proved_read", return_value=unnamed):
            _code, out, err = self.sf("upgrade", "--forget-pins")
        self.assertIn("the pin keep is kept: the store's listing did not show all it names", out + err)
        self.assertEqual(len(self.pin_files()), 1)

    def test_a_pin_of_an_object_that_is_really_gone_is_forgotten_and_said_so(self):
        x = self.old_put("x.txt", b"pinned bytes")
        pins.write(self.store, "keep", [refs.full(f"sha256:{x}"), refs.full("sha256:" + "0" * 64)])
        self.ok("upgrade")
        out = self.ok("upgrade", "--forget-pins")
        self.assertIn("forgot the 0.11 pin keep: 1 object it named are not in the store", out)
        self.assertEqual(self.pin_files(), [])

    def test_an_object_held_as_a_numbered_copy_is_not_really_gone(self):
        """Round 8 (W167 row 2): a copy the server numbered is still the object; its pin must not be forgotten on the exact name alone."""
        from git_remote_seafile.blob import overlay_migrate
        ref = refs.full("sha256:" + "ab" * 32)
        class _Client:
            names: "list[str]" = []

            def list_dir_checked(self, repo_id, folder, fresh=False):
                return [{"name": n, "type": "file"} for n in self.names]

        class _Store:
            client, repo_id = _Client(), "r"
            lacking = store_mod.Store.lacking

            @staticmethod
            def blob_dir(hex_):
                return "/s/blobs/ab"

        _Client.names = [ref.hex + " (1)"]
        self.assertFalse(overlay_migrate.really_gone(_Store(), ref))
        _Client.names = ["other"]
        self.assertTrue(overlay_migrate.really_gone(_Store(), ref))

    def test_a_pin_with_an_object_no_name_holds_is_kept(self):
        x = self.old_put("x.txt", b"pinned bytes")
        pins.write(self.store, "keep", [refs.full(f"sha256:{x}")])
        empty = overlay.Store()
        with mock.patch("git_remote_seafile.blob.overlay_ops.proved_read", return_value=empty):
            code, out, err = self.sf("upgrade", "--forget-pins")
        self.assertIn("the pin keep is kept, because it holds 1 object with no name yet", out + err)
        self.assertEqual(len(self.pin_files()), 1)

    def test_a_pin_file_written_while_it_runs_stays(self):
        x = self.old_put("x.txt", b"pinned bytes")
        pins.write(self.store, "keep", [refs.full(f"sha256:{x}")])
        real = pins.files_of

        def read_then_another_pins(store, name):
            found = real(store, name)
            folder = pins.pin_folder(store, name)
            self.stub.files[self.rid][f"{folder}/added-meanwhile.refs"] = f"sha256:{x}\n".encode()
            return found

        with mock.patch.object(pins, "files_of", read_then_another_pins):
            out = self.ok("upgrade", "--forget-pins")
        self.assertNotIn("forgot the 0.11 pin", out)
        self.assertIn("other pin files remain", out)
        self.assertEqual([k.rsplit("/", 1)[1] for k in self.pin_files()], ["added-meanwhile.refs"])
