"""The writer of one overlay put (git_remote_seafile/blob/overlay_put.py) on the stub: the order of the writes, the read-backs, the lost and cut writes, a copy, the renewal
rule, the proved presence, the claim from names, the late layer, the cleanup (DESIGN_REVIEW_TRIAGE_R17.md K1 to K12).  Run with ``unittest``, not pytest."""

from __future__ import annotations

import hashlib
import io
import pathlib
import sys
import threading
import unicodedata
import unittest
from unittest.mock import patch
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import cooldown  # noqa: E402
import e2e_harness  # noqa: E402
from _helpers import requires_non_ascii_names  # noqa: E402
from test_blob_store import StoreCase  # noqa: E402

from git_remote_seafile.blob import batch_put  # noqa: E402
from git_remote_seafile.blob import format_v1 as fmt  # noqa: E402
from git_remote_seafile.blob import freshness  # noqa: E402
from git_remote_seafile.blob import overlay as ov  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402
from git_remote_seafile.blob.store import StoreError  # noqa: E402
from git_remote_seafile.client import SeafileAPIError  # noqa: E402


def hold_second_object(stub):
    """A hold on the upload of the **second** object of a put (the first is stored and protected by the pending file): returns a ``Pause``."""
    from e2e_harness import Pause
    hold, seen = Pause(), {"n": 0}

    def hook() -> None:
        seen["n"] += 1
        if seen["n"] == 2:
            hold()

    stub.request_hooks.append(("UPLOAD", lambda path: "/blobs/" in path, hook))
    return hold


class _WithAWriter(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.store.check_root(create=True)
        self.stub.faults["listing_ids"] = 1
        self.stub.faults["replace_copies"] = 1                 # the real server keeps both names (F19, F28)
        self.stub.clock = 1000
        self.writer = op.OverlayWriter(self.store, "m1", ttl=100, now=lambda: float(self.stub.clock or 0))
        self.src = self.work / "a.txt"
        self.src.write_bytes(b"alpha")
        self.spec = op.FileSpec("docs/a.txt", self.src, 1700000000000000000)

    def second(self, name: str = "b.txt", data: bytes = b"beta") -> op.FileSpec:
        path = self.work / name
        path.write_bytes(data)
        return op.FileSpec(f"docs/{name}", path, 1)

    def files(self) -> "dict[str, bytes]":
        return dict(self.stub.files.get(self.rid, {}))

    def under(self, folder: str) -> "list[str]":
        return sorted(k for k in self.files() if f"/{folder}/" in k)

    def in_background(self, fn):
        out: dict = {}
        t = threading.Thread(target=lambda: out.update(r=fn()))
        t.start()
        return t, out


class AFullAccount(_WithAWriter):
    def test_the_refusal_says_what_helps(self):
        """W637: "HTTP 443" and nothing else; and the cleanups need a little space themselves."""
        real = e2e_harness._Handler.do_POST

        def full(handler: "e2e_harness._Handler") -> None:
            if "upload" not in handler.path:
                return real(handler)
            handler._drain()
            handler.send_response(443)
            handler.send_header("Content-Length", "26")
            handler.end_headers()
            handler.wfile.write(b'{"error": "Out of quota."}')
            return None
        with patch.object(e2e_harness._Handler, "do_POST", full), self.assertRaisesRegex(SeafileAPIError, "ask the server's administrator for more"):
            self.store.client.upload_file(self.rid, "/x", "a.txt", b"alpha", replace=False)


class APendingFileThatIsGone(_WithAWriter):
    """W634: somebody clears ``pending/``, or the library is put back.  The tries for a slow server were made inside the tries for a busy one: two minutes for what ten seconds say."""

    def _clear_pending_when(self, name: str) -> None:
        real, done = getattr(self.writer, name), []

        def first(*args, **kwargs):
            if not done:
                done.append(1)
                for path in [p for p in self.stub.files[self.rid] if "/pending/" in p]:
                    del self.stub.files[self.rid][path]
                    self.stub.touch(self.rid, path)
                path = f"/{self.store.root.strip('/')}/blobs/zz"
                self.stub.files[self.rid][path] = b"x"
                self.stub.touch(self.rid, path)
            return real(*args, **kwargs)
        setattr(self.writer, name, first)

    def test_it_is_waited_for_once(self):
        self.assertTrue(self.writer.put([self.second("first.txt", b"first")]).stored)
        self._clear_pending_when("proved_presence")
        with cooldown.faked_sleep() as slept, self.assertRaises(op.StoreError) as stopped:
            self.writer.put([self.spec])
        self.assertLess(sum(slept), 25)
        self.assertNotIn("another machine", str(stopped.exception))

    def test_nor_by_a_read_under_a_root_that_must_show_it(self):
        self.writer.last_pending = self._a_pending_file()
        self._clear_pending_when("unproved_root")

        def moved(_root: freshness.Listing) -> None:
            raise freshness.NotFresh("moved")
        with cooldown.faked_sleep() as slept, self.assertRaises(freshness.NotFresh):
            self.writer.descend(moved, freshness._root(self.store))
        self.assertLess(sum(slept), 25)

    def _a_pending_file(self) -> op.Written:
        return self.writer.write_pending(1, {"a" * 64: 1}, 100, written=[])[0]


class ThePutHappyPath(_WithAWriter):
    def test_a_put_stores_the_object_a_layer_and_leaves_no_pending_file(self):
        r = self.writer.put([self.spec], complete=("docs",))
        self.assertTrue(r.stored, r.why)
        self.assertEqual((r.attempts, r.restarts), (1, []))
        st = self.writer.read_store()
        self.assertEqual(len(st.valid_layers()), 1)
        self.assertEqual(st.pending, [])
        self.assertEqual(st.view(), {"docs/a.txt": r.objects[0]})
        self.assertTrue(any(k.endswith(r.objects[0]) for k in self.files()))
        self.assertEqual(st.invalid, {})
        self.assertEqual(r.as_json()["outcome"], "stored")

    def test_the_second_put_records_the_first_as_its_parent_and_a_higher_seq(self):
        first = self.writer.put([self.spec])
        self.src.write_bytes(b"beta")
        self.stub.clock = 1001
        second = self.writer.put([op.FileSpec("docs/a.txt", self.src, 1)])
        st = self.writer.read_store()
        layer2 = next(x for x in st.layers if x.id == second.layer.id)
        self.assertEqual(layer2.obj["parents"], [first.layer.id])
        self.assertGreater(second.seq, first.seq)
        self.assertEqual(st.view(), {"docs/a.txt": second.objects[0]})

    def test_the_pending_file_names_the_objects_before_the_object_is_uploaded(self):
        hold = self.stub.pause("UPLOAD", "/blobs/")
        t, seen = self.in_background(lambda: self.writer.put([self.spec]))
        self.assertTrue(hold.reached.wait(10))
        st = self.writer.read_store()                                   # the put is parked at its first object upload
        self.assertEqual(len(st.pending), 1)
        self.assertEqual(st.pending[0].obj["objects"], [op.sha256_file(self.src)[0]])
        self.assertEqual(st.layers, [])
        hold.release()
        t.join(20)
        self.assertTrue(seen["r"].stored)

    def test_the_requests_come_in_the_order_the_draft_gives(self):
        """The trace of one put (round 17, Opus 3.1): pending written, listed and read back; the witness; the proved presence listing of the object's folder **before**
        its upload; the layer written and listed; the pending file deleted last."""
        self.stub.log.clear()
        r = self.writer.put([self.spec])
        self.assertTrue(r.stored)
        log = [f"{m} {p}" for m, p in self.stub.log]

        def first(pred, after=0):
            return next(i for i, line in enumerate(log) if i >= after and pred(line))

        up_pending = first(lambda x: x.startswith("UPLOAD") and "/pending/" in x)
        list_pending = first(lambda x: x.startswith("GET") and "/dir/" in x and "pending" in x and "layers" not in x, up_pending)
        read_back = first(lambda x: x.startswith("GET") and "/file/" in x and "pending" in x, list_pending)
        proved_blobs = first(lambda x: x.startswith("GET") and "/dir/" in x and "/blobs/" in x.replace("%2F", "/") and "/blobs/" in x.split("p=")[-1] + "/", read_back)
        up_object = first(lambda x: x.startswith("UPLOAD") and "/blobs/" in x, read_back)
        up_layer = first(lambda x: x.startswith("UPLOAD") and "/layers/" in x, up_object)
        list_layer = first(lambda x: x.startswith("GET") and "/dir/" in x and "layers" in x, up_layer)
        delete_pending = first(lambda x: x.startswith("DELETE") and "pending" in x, list_layer)
        self.assertLess(up_pending, list_pending)
        self.assertLess(list_pending, read_back)
        self.assertLess(read_back, proved_blobs)
        self.assertLess(proved_blobs, up_object)                         # the presence is proved before the object is uploaded
        self.assertLess(up_object, up_layer)
        self.assertLess(up_layer, list_layer)
        self.assertLess(list_layer, delete_pending)


class TheObjectsUnderTheLayer(_WithAWriter):
    def test_a_put_whose_objects_went_before_its_layer_is_not_called_stored(self):
        """Opus review 2026-12-26: a library put back between the upload and the layer left a layer naming nothing, and the put said stored."""
        real = self.writer.write_record

        def write_record(kind, obj):
            if kind == "layer":
                for name in [n for n in self.stub.files[self.rid] if "/blobs/" in n]:
                    del self.stub.files[self.rid][name]
                self.stub.listing_cache.clear()
            return real(kind, obj)

        with patch.object(self.writer, "write_record", write_record):
            r = self.writer.put([self.spec])
        self.assertFalse(r.stored)
        self.assertIn("NOT stored", r.why)
        again = self.writer.put([self.spec])
        self.assertTrue(again.stored, again.why)
        self.assertEqual(1, len([n for n in self.stub.files[self.rid] if "/blobs/" in n]))

    def test_an_object_that_was_already_there_and_went_during_the_upload_is_noticed(self):
        """Opus review 2026-12-26: the last listing covered only the folders the upload touched, and its ``blobs/`` id stood for every folder."""
        other = self.work / "other.txt"
        other.write_bytes(b"older " * 100)
        first = self.writer.put([op.FileSpec("docs/older.txt", other, other.stat().st_mtime_ns)])
        self.assertTrue(first.stored, first.why)
        older = [n for n in self.stub.files[self.rid] if "/blobs/" in n]
        real = batch_put.upload

        def upload(*args):
            moved = real(*args)
            for name in older:
                del self.stub.files[self.rid][name]
            self.stub.listing_cache.clear()
            return moved

        new = [self.second(f"n{i}.txt", b"new %d" % i) for i in range(batch_put.MIN_OBJECTS + 2)]          # enough to go as a batch
        with patch.object(batch_put, "upload", upload):
            r = self.writer.put([op.FileSpec("docs/older.txt", other, other.stat().st_mtime_ns), *new])
        self.assertTrue(self.writer.batch_attempted, "setup: the files went as a batch")
        self.assertFalse(r.stored, r.why)

    def test_a_library_put_back_to_before_the_upload_is_noticed(self):
        """A restore to before the upload, the object's folder staying: it was caught already, and must stay so."""
        self.assertTrue(self.writer.put([self.second("older.txt", b"older")]).stored)          # ``blobs/`` is there before the put under test
        real, before = self.writer.write_record, {}
        ensure = self.writer._ensure_objects

        def ensure_objects(*args, **kwargs):
            if not before:
                before.update(self.stub.files[self.rid])
            return ensure(*args, **kwargs)

        def write_record(kind, obj):
            if kind == "layer":          # the objects' folder as it was, folder ids included, as a library restore leaves it
                new = [n for n in self.stub.files[self.rid] if "/blobs/" in n and n not in before]
                for name in new:
                    del self.stub.files[self.rid][name]
                self.stub.touch(self.rid, *new)
            return real(kind, obj)

        with patch.object(self.writer, "_ensure_objects", ensure_objects), patch.object(self.writer, "write_record", write_record):
            r = self.writer.put([self.second("new.txt", b'new 205')])          # the same fan-out folder as ``older``, so the folder stays, with its old id
        self.assertFalse(r.stored, r.why)


class OneNotFoundIsNotAnEmptyStore(_WithAWriter):
    def test_one_false_not_found_on_a_folder_listing_stops_the_read(self):
        """Opus review 2026-12-26: "checked 0 objects", exit 0, over a store with a file in it."""
        self.assertTrue(self.writer.put([self.spec]).stored)
        real = self.writer.client.list_dir_listing
        for folder in (self.store.root, f"{self.store.root}/layers"):
            with self.subTest(folder):
                said: "list[str]" = []

                def once(repo, path, *a, folder=folder, said=said, **k):
                    if path.rstrip("/") == folder and not said:
                        said.append(path)
                        return None
                    return real(repo, path, *a, **k)

                with patch.object(self.writer.client, "list_dir_listing", once), self.assertRaises(freshness.NotFresh):
                    self.writer.read_store(dirs=False) if folder.endswith("layers") else self.writer._listing("")
                self.assertTrue(said, "setup: nothing was answered not found")

    def test_a_folder_that_goes_between_the_root_and_its_listing_stops_the_whole_read(self):
        """The full read (``status --verify``) too: without the parent check it checked 0 objects and exited 0."""
        self.assertTrue(self.writer.put([self.spec]).stored)
        real = self.writer._folder_entries

        def folder_entries(rel, *args, **kwargs):
            if rel == "layers":
                for name in [n for n in self.stub.files[self.rid] if "/layers/" in n]:
                    del self.stub.files[self.rid][name]
                    self.stub.touch(self.rid, name)
            return real(rel, *args, **kwargs)

        with patch.object(self.writer, "_folder_entries", folder_entries), self.assertRaises(freshness.NotFresh):
            self.writer.read_store()


class TheLastLookOfAPut(_WithAWriter):
    def test_one_neighbour_write_during_it_does_not_make_the_put_unknown(self):
        """Opus review 2026-12-26: the one listing outside the retry turned a neighbour's upload into exit 3."""
        self.assertTrue(self.writer.put([self.second("older.txt", b"older")]).stored)
        real_record, real_blobs, moved = self.writer.write_record, self.writer._blobs_folder, []

        def write_record(kind, obj):
            written = real_record(kind, obj)
            if kind == "layer":
                self.writer._seen_blobs = freshness.Listing("stale", self.writer._seen_blobs.entries)          # ``blobs/`` moved on since the presence proof
                moved.append("due")
            return written

        def blobs_folder(root):
            if moved == ["due"]:
                moved.append("raised")
                raise freshness.NotFresh("another writer")
            return real_blobs(root)

        with patch.object(self.writer, "write_record", write_record), patch.object(self.writer, "_blobs_folder", blobs_folder):
            r = self.writer.put([self.spec])
        self.assertEqual(moved, ["due", "raised"], "setup")
        self.assertTrue(r.stored, r.why)

    def test_a_lost_object_beside_an_uploaded_one_is_noticed(self):
        """The folder's id is recorded again by the upload's own listing: the size seen there is what says the older object is gone."""
        older = self.second("older.txt", b"older")
        shard = op.sha256_file(older.source)[0][:2]
        data = next(b"new %d" % i for i in range(100_000) if hashlib.sha256(b"new %d" % i).hexdigest()[:2] == shard)
        self.assertTrue(self.writer.put([older]).stored)
        kept = [n for n in self.stub.files[self.rid] if "/blobs/" in n]
        real = batch_put.upload

        def upload(*args):
            moved = real(*args)          # the older object goes after the presence proof, before the listing that shows what was uploaded
            for name in kept:
                del self.stub.files[self.rid][name]
                self.stub.touch(self.rid, name)
            return moved

        new = [self.second(f"n{i}.txt", b"new %d" % i) for i in range(batch_put.MIN_OBJECTS + 2)]
        with patch.object(batch_put, "upload", upload):
            r = self.writer.put([older, self.second("newer.txt", data), *new])
        self.assertTrue(self.writer.batch_attempted, "setup: the files went as a batch")
        self.assertFalse(r.stored, r.why)

    def test_an_object_a_cleanup_set_aside_under_the_layer_is_there(self):
        real = self.writer.write_record

        def write_record(kind, obj):
            written = real(kind, obj)
            if kind == "layer":
                for name in [n for n in self.stub.files[self.rid] if "/blobs/" in n]:
                    self.stub.files[self.rid][name + ".gc-0000000000000000"] = self.stub.files[self.rid].pop(name)
                    self.stub.touch(self.rid, name)
            return written

        with patch.object(self.writer, "write_record", write_record):
            r = self.writer.put([self.spec])
        self.assertTrue(r.stored, r.why)


class APutWhoseLayerWasTakenBackIsNotStored(_WithAWriter):
    def test_a_library_put_back_after_the_layer_was_written(self):
        """Opus review 2026-12-26: "stored", with a note that something could not be checked, over a layer that was gone."""
        for spec in (self.spec, self.second()):
            before = dict(self.stub.files.get(self.rid, {}))
            if spec is self.spec:
                self.assertTrue(self.writer.put([spec]).stored)
                continue
            real = self.writer.delete_copies

            def delete_copies(*args, before=before, real=real, **kwargs):
                real(*args, **kwargs)
                new = [n for n in self.stub.files[self.rid] if "/layers/" in n and n not in before]
                for name in new:
                    del self.stub.files[self.rid][name]
                self.stub.touch(self.rid, *new)

            with patch.object(self.writer, "delete_copies", delete_copies):
                r = self.writer.put([spec])
            self.assertFalse(r.stored, r.why)
            self.assertEqual(r.outcome, "unknown", r.why)


class TheLostAndCutWrites(_WithAWriter):
    def test_a_pending_write_reported_ok_and_not_stored_is_written_again(self):
        self.stub.faults["drop_upload"] = "/pending/"
        r = self.writer.put([self.spec])
        self.assertTrue(r.stored)
        self.assertEqual(self.writer.read_store().view(), {"docs/a.txt": r.objects[0]})

    def test_a_pending_file_cut_after_the_servers_reply_is_not_trusted_and_the_writers_size_guard_is_what_sees_it(self):
        self.stub.faults["corrupt_upload"] = "/pending/"
        r = self.writer.put([self.spec])
        self.assertTrue(r.stored)
        self.assertEqual(self.writer.read_store().invalid, {})            # the cut copy was deleted by exact name
        # the guard is tested: with the size filter taken out the cut file counts as a copy and the read-back refuses it

        class SizeBlind(op.OverlayWriter):
            def write_record(self, kind, obj):
                path, data, rid = fmt.encode(kind, obj)
                folder, _, name = path.rpartition("/")
                self.client.mkdir_p(self.repo, self._folder(folder))
                self.client.upload_file(self.repo, self._folder(folder), name, data, replace=False)
                return op.Written(path, rid, min(int(e["mtime"]) for e in self._entries(folder)), (path,), len(data))

        self.stub.reset()
        self.setUp()
        self.stub.faults["corrupt_upload"] = "/pending/"
        blind = SizeBlind(self.store, "m1", ttl=100, now=lambda: float(self.stub.clock or 0))
        # the read-back of the blind writer still catches the cut body (a second line of defence), so the put goes on with a new pending file
        self.assertTrue(blind.put([self.spec]).stored)
        self.assertEqual([n for n in self.stub.files[self.rid] if "/pending/" in n], [], "the cut file is not a lease, and nobody else deletes it")

    def test_a_layer_reported_ok_and_not_stored_is_written_again(self):
        self.stub.faults["drop_upload"] = "/layers/"
        r = self.writer.put([self.spec])
        self.assertTrue(r.stored)
        self.assertEqual(len(self.writer.read_store().valid_layers()), 1)

    def test_a_layer_cut_after_the_servers_reply_is_deleted_and_written_again(self):
        self.stub.faults["corrupt_upload"] = "/layers/"
        r = self.writer.put([self.spec])
        self.assertTrue(r.stored)
        st = self.writer.read_store()
        self.assertEqual((len(st.valid_layers()), st.invalid), (1, {}))

    def test_a_layer_damaged_on_its_way_over_http_is_not_stored(self):
        """At the right size, which is all the listing tells: "stored" was said, and the good body was cached under the id of the damaged file."""
        self.writer.store.verify_by_download = True
        upload, damaged = self.writer.client.upload_file, []

        def one_byte(repo, folder, name, data, **kwargs):
            if "/layers/" in folder and not damaged:
                damaged.append(name)
                data = data[:-1] + bytes([data[-1] ^ 1])
            return upload(repo, folder, name, data, **kwargs)

        with mock.patch.object(self.writer.client, "upload_file", one_byte):
            r = self.writer.put([self.spec])
        self.assertEqual((r.outcome, len(damaged)), ("unknown", 1))
        self.assertIn("cannot be read back as the record written: run it again", r.why)
        r = self.writer.put([self.spec])
        self.assertTrue(r.stored)
        self.assertEqual(self.writer.read_store().view(), {"docs/a.txt": r.objects[0]})

    def test_a_layer_listed_after_its_expires_does_not_count_the_put_starts_again_and_the_late_layer_is_removed(self):
        hold = self.stub.pause("UPLOAD", "/layers/")
        t, out = self.in_background(lambda: self.writer.put([self.spec]))
        self.assertTrue(hold.reached.wait(10))
        self.stub.clock = 5000                                            # the layer lands long after the pending file's deadline (1000 + 100)
        hold.release()
        t.join(30)
        self.assertTrue(out["r"].stored)
        self.assertEqual(out["r"].attempts, 2)
        self.assertIn("late", out["r"].restarts)
        st = self.writer.read_store()
        self.assertEqual((len(st.valid_layers()), len(st.late_layers()), len(st.layers)), (1, 0, 1))      # the late one is gone
        self.assertEqual(st.view(), {"docs/a.txt": out["r"].objects[0]})
        self.assertEqual(st.pending, [])

    def test_a_late_put_does_not_land_on_top_of_what_others_did_meanwhile(self):
        """W381: the retry took a new number and hid the newer file."""
        hold = self.stub.pause("UPLOAD", "/layers/", once=True)

        def late_put():
            try:
                return self.writer.put([self.spec])
            except StoreError as exc:
                return str(exc)

        t, out = self.in_background(late_put)
        self.assertTrue(hold.reached.wait(10))
        person = op.OverlayWriter(self.store, "person", ttl=100, now=lambda: float(self.stub.clock or 0))
        newer = self.work / "newer.txt"
        newer.write_bytes(b"newer")
        theirs = person.put([op.FileSpec("docs/a.txt", newer, 2)])
        self.stub.clock = 5000
        hold.release()
        t.join(30)
        self.assertIn("cover their newer work", str(out["r"]))
        self.assertEqual(self.writer.read_store().view(), {"docs/a.txt": theirs.objects[0]})

    def late_folder(self, meanwhile, late=True, before=None):
        """A put of the folder ``docs`` whose layer upload is held while *meanwhile* runs; with *late* it lands after its lease.  Its answer, and the view after it."""
        person = op.OverlayWriter(self.store, "person", ttl=10**5, now=lambda: float(self.stub.clock or 0))
        if before:
            before(person)
        hold = self.stub.pause("UPLOAD", "/layers/", once=True)

        def folder():
            try:
                return self.writer.put([self.spec], complete=("docs",), folders={"docs": 1})
            except StoreError as exc:
                return str(exc)

        t, out = self.in_background(folder)
        self.assertTrue(hold.reached.wait(10))
        meanwhile(person)
        if late:
            self.stub.clock = 5000
        hold.release()
        t.join(30)
        return out["r"], set(self.writer.read_store().view())

    def test_a_late_put_of_a_folder_hides_nothing_that_was_stored_in_it_meanwhile(self):
        """W665: only the paths the put itself holds were looked at."""
        new = lambda person: person.put([self.second("new.txt", b"newer")])          # noqa: E731
        answer, view = self.late_folder(new)
        self.assertIn("cover their newer work", str(answer))
        self.assertIn("docs/new.txt", view)

    def test_a_put_of_a_folder_in_time_shows_both(self):
        answer, view = self.late_folder(lambda person: person.put([self.second("new.txt", b"newer")]), late=False)
        self.assertTrue(answer.stored)
        self.assertEqual(view, {"docs/a.txt", "docs/new.txt"})

    def test_a_late_put_of_a_folder_does_not_hide_what_was_brought_back_meanwhile(self):
        from git_remote_seafile.blob import overlay_ops

        def before(person):
            person.put([self.second("old.txt", b"old")])
            overlay_ops.delete(person, paths=["docs/old.txt"], layers=[], wait=10**6, machine="person")

        def meanwhile(person):
            st = person.read_store()
            overlay_ops.undo(person, overlay_ops.targets_for(st, name="docs/old.txt"), machine="person")

        answer, view = self.late_folder(meanwhile, before=before)
        self.assertIn("cover their newer work", str(answer))
        self.assertEqual(view, {"docs/old.txt"})

    def test_a_late_put_where_nothing_happened_meanwhile_is_stored(self):
        answer, view = self.late_folder(lambda person: None, before=lambda person: person.put([self.second("old.txt", b"old")]))
        self.assertEqual((answer.stored, answer.restarts, view), (True, ["late"], {"docs/a.txt"}))

    def test_a_layer_that_landed_with_its_answer_lost_is_stored_not_failed(self):
        self.stub.faults["upload_lost_answer"] = "/layers/"
        r = self.writer.put([self.spec])
        self.assertTrue(r.stored, (r.outcome, r.why))
        self.assertEqual(len(self.writer.read_store().valid_layers()), 1)




class TheProvedPresence(_WithAWriter):
    def test_a_consistently_stale_chain_fails_the_witness_and_no_second_layer_is_written(self):
        first = self.writer.put([self.spec])
        self.assertTrue(first.stored)
        digest = first.objects[0]
        self.stub.faults["listing_cache"] = 2                              # a proxy that ignores the nonce: every folder is the first listing it saw
        freshness._root(self.store)                                        # the root is listed once and cached
        self.writer.proved_presence([digest], self.writer.unproved_root())    # and so is the object's folder
        for key in [k for k in self.files() if k.endswith(digest)]:
            self.stub.files[self.rid].pop(key)                             # the object was freed; the cached listing of its folder still shows it
        with self.assertRaises(StoreError):
            self.writer.put([self.spec])
        self.stub.faults.pop("listing_cache")
        self.stub.listing_cache.clear()
        st = self.writer.read_store()
        self.assertEqual(len(st.valid_layers()), 1)                       # nothing was decided from the stale listing
        self.assertFalse(any(k.endswith(digest) for k in self.files()), "the put did not skip an upload it believed done")


class TheClaim(_WithAWriter):
    def test_the_claim_counts_the_seq_in_the_name_of_an_unreadable_pending_file_and_notes_it(self):
        self.writer.put([self.spec])
        name = f"{self.store.root}/pending/0000009999-{'a' * 64}"
        self.stub.files.setdefault(self.rid, {})[name] = b"junk"
        self.stub.birth[(self.rid, name)] = 1000
        self.src.write_bytes(b"beta")
        r = self.writer.put([self.spec])
        self.assertTrue(r.stored)
        self.assertGreater(r.seq, 9999)
        self.assertTrue(any("pending/" in n for n in r.notes))

    def test_a_put_beside_an_unreadable_layer_goes_on_with_a_note_and_freeing_stays_closed(self):
        """D37 (round 18, Opus): a file that does not decode counts for no reader and orders nothing anyone can read; the put notes it and goes on, ``verdict`` is the gate."""
        self.writer.put([self.spec])
        name = f"{self.store.root}/layers/0/0000000001-{'b' * 64}"
        self.stub.files[self.rid][name] = b"junk"
        r = self.writer.put([self.second()])
        self.assertTrue(r.stored, r.why)
        self.assertTrue(any("layers/" in n and "status --repair" in n for n in r.notes), r.notes)
        self.assertGreater(r.seq, 1)                                       # the claim counted the bad name too
        self.assertEqual(self.writer.read_store().verdict(None)[0], "refuse")

    def test_a_stale_read_of_deletes_makes_the_put_start_again_with_a_higher_claim(self):
        first = self.writer.put([self.spec])
        person = op.OverlayWriter(self.store, "person", ttl=100, now=lambda: float(self.stub.clock or 0))
        delete = {"v": 1, "kind": "delete", "nonce": "d" * 16, "seq": first.seq + 1, "wait": 100, "machine": "person", "path": "docs/a.txt", "layer": None}
        person.write_record("delete", delete)
        real = self.writer.read_store
        calls = []

        def stale():
            st = real()
            if not calls:                                                  # the first read misses the delete record (a lagging listing)
                st.deletes = []
                st.name_seq = 0
                st.folder_ids = {}                                         # a lagging listing carries the ids of before the write too: nothing it listed is "unchanged"
            calls.append(1)
            return st

        self.writer.read_store = stale                                     # type: ignore[method-assign]
        self.stub.clock = 1001
        self.src.write_bytes(b"beta")
        r = self.writer.put([self.spec])
        self.assertTrue(r.stored)
        self.assertIn("stale", r.restarts)
        self.assertGreater(r.seq, first.seq + 1)
        self.assertEqual(self.writer.read_store().view(), {"docs/a.txt": r.objects[0]})


class TheCleanupAndThePlan(_WithAWriter):
    def test_a_put_of_nothing_writes_nothing(self):
        with self.assertRaises((StoreError, fmt.FormatError, ValueError)):
            self.writer.put([])
        self.assertEqual(self.under("pending"), [])

    def test_a_file_and_a_folder_of_one_name_is_refused_before_anything_is_written(self):
        folder_file = self.second("p", b"x")
        inner = op.FileSpec("docs/p/q", self.src, 1)
        before = len(self.files())
        with self.assertRaises(StoreError):
            self.writer.put([folder_file, inner])
        self.assertEqual(len(self.files()), before)

    def test_a_path_named_twice_is_refused(self):
        with self.assertRaises(StoreError):
            self.writer.put([self.spec, self.spec])

    def test_a_layer_over_the_cap_stops_before_uploading_and_names_the_folders(self):
        old = fmt.MAX_COMPRESSED
        fmt.MAX_COMPRESSED = 50
        try:
            before = len(self.files())
            with self.assertRaises(StoreError) as caught:
                self.writer.put([self.spec])
            self.assertIn("docs", str(caught.exception))
            self.assertEqual(len(self.files()), before)
        finally:
            fmt.MAX_COMPRESSED = old

    @requires_non_ascii_names
    def test_a_name_is_written_in_nfc(self):
        nfd = self.second("café.txt", b"coffee")
        r = self.writer.put([nfd])
        self.assertTrue(r.stored)
        view = self.writer.read_store().view()
        self.assertEqual(list(view), [unicodedata.normalize("NFC", "docs/café.txt")])

    def test_a_not_fresh_listing_removes_the_pending_file_the_put_wrote(self):
        real = self.writer.witness

        def refuse(w):
            raise freshness.NotFresh("test")

        self.writer.witness = refuse                                       # type: ignore[method-assign]
        with self.assertRaises(freshness.NotFresh):
            self.writer.put([self.spec])
        self.writer.witness = real                                         # type: ignore[method-assign]
        self.assertEqual(self.under("pending"), [])

    def test_a_pending_expiry_setting_an_older_version_wrote_is_ignored(self):
        """Round 21, D111: the lease is fixed at six hours; a record ``pending-expiry`` is not read."""
        st_writer = op.OverlayWriter(self.store, "m1", now=lambda: float(self.stub.clock or 0))
        st_writer.write_record("setting", {"v": 1, "kind": "setting", "seq": 1, "nonce": "e" * 16, "name": "pending-expiry", "value": 777, "machine": "m1"})
        r = st_writer.put([self.spec])
        self.assertTrue(r.stored)
        layer = ov.load([(p.split(self.store.root + "/", 1)[1], 1, d) for p, d in self.files().items() if "/layers/" in p]).layers[0]
        self.assertEqual(layer.obj["expires"], 1000 + 24 * 3600)


class TheLongPut(_WithAWriter):
    """Round 22 (D111 reopened, GLM L1 to L3): there is no renewal.  A put whose upload outlasts its lease lists its layer late, starts again, and finds every object it uploaded present."""

    def test_an_upload_that_outlasts_the_lease_restarts_once_and_stores_without_uploading_again(self):
        w = op.OverlayWriter(self.store, "m1", ttl=100, now=lambda: float(self.stub.clock or 0))
        real = self.store.put
        slow = {"n": 0}

        def wrapped(path, progress=None, pin=None, presence=None):
            out = real(path, progress=progress, pin=pin, presence=presence)
            if not slow["n"]:
                slow["n"] = 1
                self.stub.clock = (self.stub.clock or 0) + 150            # the first upload took longer than the lease
            return out

        self.store.put = wrapped                                         # type: ignore[method-assign]
        self.stub.log.clear()
        r = w.put([self.spec])
        self.assertTrue(r.stored, r.why)
        self.assertEqual(r.restarts, ["late"])
        uploads = [p for m, p in self.stub.log if m == "UPLOAD" and "/blobs/" in p]
        self.assertEqual(len(uploads), 1, uploads)                       # the object was uploaded once and found present by the second attempt


class TheLandedHiddenMessage(_WithAWriter):
    def test_a_put_that_lands_under_a_delete_made_during_it_says_so(self):
        self.writer.put([self.spec])
        hold = self.stub.pause("UPLOAD", "/layers/", once=True)
        self.src.write_bytes(b"beta")
        self.stub.clock = 1001
        t, out = self.in_background(lambda: self.writer.put([self.spec]))
        self.assertTrue(hold.reached.wait(10))
        person = op.OverlayWriter(self.store, "person", ttl=100, now=lambda: float(self.stub.clock or 0))
        seq = person.read_store().next_seq()
        person.write_record("delete", {"v": 1, "kind": "delete", "nonce": "f" * 16, "seq": seq, "wait": 100, "machine": "person", "path": "docs", "layer": None})
        hold.release()
        t.join(30)
        self.assertTrue(out["r"].stored)
        self.assertEqual(len(out["r"].hidden_by), 1)


class TheRetriedUpload(_WithAWriter):
    def test_a_copy_of_the_same_record_is_one_record_and_the_put_deletes_every_copy(self):
        rec = {"v": 1, "kind": "pending", "nonce": "a" * 16, "seq": 1, "ttl": 100, "for": "put", "machine": "m1", "objects": []}
        w = self.writer.write_record("pending", rec)
        path, data, _ = fmt.encode("pending", rec)
        self.stub.clock = 1005
        self.writer.client.upload_file(self.writer.repo, self.writer._folder("pending"), path.rpartition("/")[2], data, replace=False)
        w2 = self.writer.write_record("pending", rec)
        self.assertEqual(len(w2.copies), 3)                             # the original, ` (1)` and ` (2)`: the server numbers again and keeps every copy (F19, F28)
        self.assertEqual(w2.listed, w.listed)                           # the earliest copy's time (a rename keeps it too: the stub no longer re-stamps)
        self.assertEqual(len(ov.load([(c, 1, data) for c in w2.copies]).pending), 1)
        self.writer.delete_copies(w2)
        self.assertEqual(self.writer.read_store().pending, [])


class AStoreThatIsNoLongerThere(_WithAWriter):
    def test_put_does_not_start_a_new_store_where_this_machine_had_one(self):
        """W383: the folder was renamed in the web interface, and the next ``put`` made a nearly empty store under the old name."""
        cache = mock.Mock()
        cache.seen_layers.return_value = (3, {"a", "b", "c"})
        cache.dir.return_value = cache.body.return_value = None          # it remembers the layers and holds no bytes: the read goes to the server
        writer = op.OverlayWriter(self.store, "m1", ttl=100, now=lambda: 1000.0)
        writer.cache = cache
        for name in list(self.files()):
            del self.stub.files[self.rid][name]
        self.store._marker_checked = False
        with self.assertRaisesRegex(StoreError, "holds no store now"):
            writer.put([self.spec])
        self.assertEqual(self.files(), {})


class AnOvertakenPut(_WithAWriter):
    def test_a_put_overtaken_by_a_quicker_one_of_the_same_folder_says_so(self):
        """W386: "stored", exit 0, and its files were not in the view."""
        hold = self.stub.pause("UPLOAD", "/layers/", once=True)
        t, out = self.in_background(lambda: self.writer.put([self.spec], complete=("docs",)))
        self.assertTrue(hold.reached.wait(10))
        person = op.OverlayWriter(self.store, "person", ttl=100, now=lambda: float(self.stub.clock or 0))
        person.put([self.second()], complete=("docs",))
        person.put([self.second()], complete=("docs",))          # numbered above the held put
        hold.release()
        t.join(30)
        self.assertTrue(out["r"].stored)
        self.assertTrue(any("a put made at the same time shows instead" in n for n in out["r"].notes), out["r"].notes)

    def test_a_put_nobody_overtook_says_nothing(self):
        self.writer.put([self.spec], complete=("docs",))
        r = self.writer.put([self.second()], complete=("docs",))
        self.assertEqual([n for n in r.notes if "shows instead" in n], [])


class ARecordTheReadMissed(_WithAWriter):
    def test_only_what_this_version_can_judge_is_let_pass(self):
        """``_too_new``: writing beside a record of a later format is writing blind."""
        from git_remote_seafile.listing import Absent, Present, Unknown
        w = op.OverlayWriter(self.store, "m1", ttl=100, now=lambda: float(self.stub.clock or 0))
        layer, pending = "layers/00000001-x", "pending/x"
        for name, answer, decoded, want in ((layer, None, None, True), (pending, None, None, False), (layer, SeafileAPIError("503"), None, True), (pending, SeafileAPIError("503"), None, True),
                                            (layer, b"x", fmt.TooNew("later"), True), (pending, b"x", fmt.TooNew("later"), True), (layer, b"x", fmt.FormatError("torn"), False), (layer, b"x", None, False)):
            probed = Absent() if answer is None else (Unknown(str(answer), error=answer) if isinstance(answer, Exception) else Present(answer))
            with self.subTest(name=name, answer=answer, decoded=decoded), mock.patch.object(op, "probe_file", side_effect=[probed]), mock.patch.object(fmt, "decode", side_effect=[decoded]), \
                    mock.patch.object(w, "_read", side_effect=[answer if not isinstance(answer, bytes) else (0, 0, answer)]):
                self.assertEqual(w._too_new(name), want)
        with mock.patch.object(w, "_read", return_value=None):
            self.assertEqual((w._too_new(layer, {}), w._too_new(pending, {})), (True, False))

    def test_a_file_named_by_its_hash_must_be_in_the_store(self):
        w = self.writer
        with self.assertRaisesRegex(StoreError, "a.bin: the object .* is not in the store .*: nothing was stored"):
            w.put([op.FileSpec("a.bin", None, 0, digest="a" * 64, size=5)])
        self.assertEqual([n for n in self.stub.files[self.rid] if "/layers/" in n], [])


class AStoreWhoseLayersAreGone(_WithAWriter):
    def test_a_machine_new_to_the_store_is_warned_not_told_it_is_empty(self):
        """W398."""
        self.writer.put([self.spec])
        for name in [n for n in self.files() if "/layers/" in n]:
            del self.stub.files[self.rid][name]
        other = op.OverlayWriter(self.store, "m2", ttl=100, now=lambda: float(self.stub.clock or 0))
        with mock.patch("sys.stderr", io.StringIO()) as err:
            other.read_store()
            other.read_store()
        self.assertEqual(err.getvalue().count("lists no layer, so it reads as empty"), 1)

    def test_a_store_that_never_had_a_layer_draws_no_warning(self):
        """Without stored objects nothing went; and a layer file that is there and cannot be read is said as that."""
        self.writer.put([self.spec])
        held = self.stub.files[self.rid]
        [layer] = [n for n in held if "/layers/" in n]
        for state in ("no objects", "a layer that cannot be read"):
            with self.subTest(state):
                before = dict(held)
                if state == "no objects":
                    for name in [n for n in held if "/blobs/" in n or n == layer]:
                        del held[name]
                else:
                    held[layer] = b"torn"
                with mock.patch("sys.stderr", io.StringIO()) as err:
                    op.OverlayWriter(self.store, "m2", ttl=100, now=lambda: float(self.stub.clock or 0)).read_store()
                self.assertNotIn("lists no layer", err.getvalue())
                held.clear()
                held.update(before)

    def test_a_new_store_is_not_warned_about(self):
        with mock.patch("sys.stderr", io.StringIO()) as err:
            self.writer.put([self.spec])
            self.writer.read_store()
        self.assertEqual(err.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
