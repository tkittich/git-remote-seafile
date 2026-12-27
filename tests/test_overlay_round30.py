"""Round 30 (Opus, Gemini, DeepSeek): the defects of batched transfer, each as a test that was red on 6fa3176.  Run with ``unittest``."""

from __future__ import annotations

import hashlib
import io
import json
import pathlib
import sys
import unittest
from git_remote_seafile.blob.overlay_put import OverlayWriter
import unittest.mock
import zipfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402
from test_overlay_hk import _WithAStore  # noqa: E402
import test_transfer  # noqa: E402

from git_remote_seafile.blob import batch_put, transfer  # noqa: E402
from git_remote_seafile.blob import format_v1 as fmt  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402
from git_remote_seafile.blob.metacache import MetaCache  # noqa: E402
from git_remote_seafile.client import SeafileAPIError  # noqa: E402

FOLDER = test_transfer.FOLDER

Y = b"the object a housekeeper tombstoned a moment ago " * 5


def content(i: int) -> bytes:
    return f"batched object {i} ".encode() * 7


class TheBatchedPutIsProved(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        for i in range(12):
            self.write(f"tree/f{i}.txt", content(i))

    def objects(self) -> "dict[str, bytes]":
        return {k.rpartition("/")[2]: v for k, v in self.stub.files[self.rid].items() if "/blobs/" in k}

    def test_a_replica_from_before_the_quarantine_cannot_confirm_an_object(self):
        """Opus: Y's POST fails, a lagging replica answers the confirm from before Y was quarantined; the put must not name Y while it is absent."""
        self.write("other.txt", b"something else")
        self.ok("put", "other.txt")
        y = hashlib.sha256(Y).hexdigest()
        key = f"{self.store.root}/blobs/{y[:2]}/{y}"
        self.stub.files[self.rid][key] = Y
        self.stub.touch(self.rid, key)
        snap = self.stub.snapshot()
        self.stub.files[self.rid][f"{key}.gc-0a1b2c3d"] = self.stub.files[self.rid].pop(key)
        self.stub.touch(self.rid, key, f"{key}.gc-0a1b2c3d")
        self.write("tree/y.txt", Y)
        real_parts, real_upload = self.store.client.upload_parts, batch_put.upload

        reached: "list[str]" = []

        def without_y(repo, parent, parts):
            reached.append("post")
            real_parts(repo, parent, [(n, d) for n, d in parts if n != y])
            return False

        def upload_then_lag(writer, wanted, pending_id):
            moved = real_upload(writer, wanted, pending_id)
            self.stub.lagging_replica(snap, lambda path, actor: path.startswith(f"{self.store.root}/blobs"))          # of the objects only: a replica without pending/ stops the put before the confirm counts
            return moved

        real_confirm = OverlayWriter.presence_by_folder

        def caught_up(writer, objects, root=None, listed=None):
            seen = real_confirm(writer, objects, root, listed)
            reached.append("confirm")
            self.stub.lag.clear()                                       # the replica catches up right after the confirm
            return seen

        with unittest.mock.patch.object(self.store.client, "upload_parts", without_y), unittest.mock.patch.object(batch_put, "upload", upload_then_lag), unittest.mock.patch.object(OverlayWriter, "presence_by_folder", caught_up):
            code, out, err = self.sf("put", "tree")
        self.stub.lag.clear()
        named = any(y in json.dumps(fmt.decode(k.split(self.store.root + "/", 1)[1], v)) for k, v in self.stub.files[self.rid].items() if "/layers/" in k)
        self.assertLessEqual({"post", "confirm"}, set(reached), "the fault this is about was not reached")
        self.assertEqual((code, named), (1, False), out + err)          # today the listing's own proof stops it: the folder it answers is not the one the store's root names
        self.assertIn("nothing was stored", err)

    def test_a_later_post_that_raises_keeps_what_was_staged_before(self):
        real = self.store.client.upload_parts
        calls = []

        def second_raises(repo, parent, parts):
            calls.append(len(parts))
            if len(calls) == 2:
                raise SeafileAPIError("connection reset")
            return real(repo, parent, parts)

        real_move = self.store.client.move_entries
        moved: "list[str]" = []

        def counting(repo, src, names, dst):
            moved.extend(names)
            return real_move(repo, src, names, dst)

        with unittest.mock.patch.object(batch_put, "PARTS", 5), unittest.mock.patch.object(self.store.client, "upload_parts", second_raises), \
                unittest.mock.patch.object(self.store.client, "move_entries", counting):
            self.ok("put", "tree")
        self.assertEqual(len(moved), 5)
        self.assertEqual(len(self.objects()), 12)

    def test_moves_that_keep_failing_are_given_up(self):
        calls = []

        def refused(repo, src, names, dst):
            calls.append(dst)
            raise SeafileAPIError("the server refused to move")

        with unittest.mock.patch.object(self.store.client, "move_entries", refused):
            self.ok("put", "tree")
        self.assertIn(len(calls), (1, 2, 3))
        self.assertEqual(len(self.objects()), 12)

    def test_a_part_that_landed_short_is_never_moved(self):
        short = hashlib.sha256(content(4)).hexdigest()
        real = self.store.client.upload_parts

        def cut(repo, parent, parts):
            return real(repo, parent, [(n, d[:-3] if n == short else d) for n, d in parts])

        moved: "list[str]" = []
        real_move = self.store.client.move_entries

        def counting(repo, src, names, dst):
            moved.extend(names)
            return real_move(repo, src, names, dst)

        with unittest.mock.patch.object(self.store.client, "upload_parts", cut), unittest.mock.patch.object(self.store.client, "move_entries", counting):
            self.ok("put", "tree")
        self.assertNotIn(short, moved)
        self.assertEqual(self.objects()[short], content(4))

    def test_a_numbered_file_with_other_bytes_is_not_deleted(self):
        digest = hashlib.sha256(content(2)).hexdigest()
        twin = f"{self.store.root}/blobs/{digest[:2]}/{digest} (1)"
        self.stub.files[self.rid][twin] = b"somebody else's bytes"
        self.stub.touch(self.rid, twin)
        self.ok("put", "tree")
        self.assertIn(twin, self.stub.files[self.rid])


class TheCacheStaysHonest(_WithAStore):
    def setUp(self) -> None:
        super().setUp()
        self.cache = MetaCache(":memory:", "s1")
        self.addCleanup(self.cache.close)
        for i in range(9):
            src = self.work / f"f{i}.txt"
            src.write_bytes(f"content {i}".encode())
            op.OverlayWriter(self.store, "m1", ttl=100, now=self.now).put([op.FileSpec(f"d/f{i}.txt", src, 1)])
        self.layers = [k for k in self.stub.files[self.rid] if "/layers/" in k]

    def reader(self) -> "op.OverlayWriter":
        return op.OverlayWriter(self.store, "m2", ttl=100, now=self.now, cache=self.cache)

    def test_a_file_corrupted_between_two_reads_of_one_writer_is_seen(self):
        w = self.reader()
        w.cache = None
        self.assertEqual(w.read_store().invalid.get("layers", 0), 0)
        key = self.layers[0]
        self.stub.files[self.rid][key] = bytes(len(self.stub.files[self.rid][key]))
        self.stub.touch(self.rid, key)
        self.assertEqual(w.read_store().invalid.get("layers", 0), 1)

    def test_a_corrupt_member_of_a_zip_is_read_again_by_itself(self):
        real = transfer.Zip.fetch

        def one_bad(zip_self, repo, folder, wanted):
            got = real(zip_self, repo, folder, wanted)
            if got:
                first = sorted(got)[0]
                got[first] = bytes(len(got[first]))
            return got

        with unittest.mock.patch.object(op, "ZIP_MIN", 2), unittest.mock.patch.object(transfer.Zip, "fetch", one_bad):
            st = self.reader().read_store()
        self.assertEqual(st.invalid.get("layers", 0), 0)

    def test_our_own_record_is_not_cached_under_the_id_of_an_older_copy(self):
        obj = {"v": 1, "kind": "delete", "nonce": "7" * 16, "seq": 3, "wait": 600, "machine": "m", "path": "d/f0.txt", "layer": None}
        path, data, _ = fmt.encode("delete", obj)
        full = f"{self.store.root}/{path}"
        bad = bytes(len(data))
        self.stub.files[self.rid][full] = bad
        self.stub.touch(self.rid, full)
        try:
            self.reader().write_record("delete", obj)
        except Exception:                                          # noqa: BLE001 - whether the write succeeds is not the point
            pass
        self.assertIsNone(self.cache.body(self.stub.file_id(bad), len(data)))


class TheZipSurvives(unittest.TestCase):
    setUpClass = classmethod(test_transfer.TheZipRead.setUpClass.__func__)          # type: ignore[attr-defined]
    tearDownClass = classmethod(test_transfer.TheZipRead.tearDownClass.__func__)    # type: ignore[attr-defined]
    setUp = test_transfer.TheZipRead.setUp
    fetch = test_transfer.TheZipRead.fetch

    def test_many_long_names_of_incompressible_bytes_are_one_task(self):
        import os as _os
        wanted = []
        for i in range(48):
            name = f"{i:012d}-{'a' * 58}"
            body = _os.urandom(150)
            self.stub.files[self.rid][f"{FOLDER}/{name}"] = body
            wanted.append((name, len(body)))
        self.assertEqual(len(self.fetch(wanted)), 48)
        self.assertEqual((self.zip.stats.tasks, self.zip.stats.splits), (1, 0))

    def test_an_archive_that_cannot_be_inflated_splits_and_never_raises(self):
        blob = io.BytesIO()
        with zipfile.ZipFile(blob, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("ab/r000.layer", b"x" * 100)
        raw = bytearray(blob.getvalue())
        start = 30 + len("ab/r000.layer")
        raw[start:start + 4] = b"\xff\xff\xff\xff"
        path = pathlib.Path(self.id().replace(".", "_") + ".zip")
        path.write_bytes(bytes(raw))
        self.addCleanup(path.unlink)
        self.assertEqual(transfer.Zip._members(str(path), FOLDER, [("r000.layer", 100)]), "split")

    def test_a_progress_that_never_says_anything_stops_zipping(self):
        self.client.zip_progress = lambda token: {}                   # type: ignore[method-assign]
        with unittest.mock.patch.object(transfer, "POLL_TIMEOUT", 0.0):
            self.fetch()
        self.assertFalse(self.zip.usable)
        self.assertEqual(self.zip.stats.splits, 0)

    def test_a_download_that_is_always_gone_stops_after_a_few_tries(self):
        self.client.zip_download = lambda *a: "gone"                   # type: ignore[method-assign]
        self.fetch()
        self.assertFalse(self.zip.usable)
        self.assertLessEqual(self.zip.stats.tasks, 4)

    def test_the_switch_turns_every_zip_off(self):
        with unittest.mock.patch.object(transfer, "ENABLED", False):
            self.assertEqual(self.fetch(), {})
        self.assertEqual(self.zip.stats.tasks, 0)


if __name__ == "__main__":
    unittest.main()
