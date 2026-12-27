"""Slice 3: many small objects uploaded in batches through a staging folder, and every way a batch can go wrong.  Run with ``unittest``."""

from __future__ import annotations

import hashlib
import pathlib
import sys
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

from git_remote_seafile.blob import batch_put  # noqa: E402

N = 20


def content(i: int) -> bytes:
    return f"batched object {i} ".encode() * 7


class TheBatchedPut(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        for i in range(N):
            self.write(f"tree/f{i}.txt", content(i))
        self.stub.batch_posts = 0

    def objects(self) -> "dict[str, bytes]":
        return {k.rpartition("/blobs/")[2]: v for k, v in self.stub.files[self.rid].items() if "/blobs/" in k}

    def staging(self) -> "list[str]":
        return [k for k in self.stub.files[self.rid] if "/staging/" in k]

    def stored_exactly(self) -> None:
        want = {f"{hashlib.sha256(content(i)).hexdigest()[:2]}/{hashlib.sha256(content(i)).hexdigest()}": content(i) for i in range(N)}
        self.assertEqual(self.objects(), want)                     # no wrong bytes, no ``<sha> (N)`` copy, nothing missing
        self.assertEqual(self.staging(), [])
        out = self.work / "back"
        self.store.cache.clear()
        self.ok("get", "tree", "-o", str(out) + "/")
        for i in range(N):
            self.assertEqual((out / "tree" / f"f{i}.txt").read_bytes(), content(i))

    def test_a_put_of_many_small_files_goes_in_one_post(self):
        self.ok("put", "tree")
        self.assertEqual(self.stub.batch_posts, 1)
        self.stored_exactly()

    def test_the_requests_of_a_batched_put_stay_in_budget_per_fan_out_folder(self):
        """A mkdir, a move and a confirm listing for each fan-out folder, and a fixed part (about 75, and a parent listing for a folder that is not there yet).  It was 8 a folder (round 30)."""
        count = {"n": 0}
        self.stub.get_hooks = [(lambda path: count.__setitem__("n", count["n"] + 1) or False, lambda: None)]
        before = len(self.stub.log)
        self.ok("put", "tree")
        self.stub.get_hooks = []
        folders = len({hashlib.sha256(content(i)).hexdigest()[:2] for i in range(N)})
        total = len(self.stub.log) - before
        self.assertLessEqual(total, 3 * folders + 91, f"{total} requests for {folders} folders")

    def test_few_files_are_not_batched(self):
        with unittest.mock.patch.object(batch_put, "MIN_OBJECTS", N + 1):
            self.ok("put", "tree")
        self.assertEqual(self.stub.batch_posts, 0)
        self.stored_exactly()

    def test_a_refused_post_falls_back_to_single_uploads(self):
        self.stub.faults["batch_upload"] = 500
        self.ok("put", "tree")
        self.stored_exactly()

    def test_a_post_that_dies_part_way_keeps_what_landed_and_uploads_the_rest(self):
        self.stub.faults["batch_upload_after"] = 7
        self.ok("put", "tree")
        self.stored_exactly()

    def test_a_move_that_answers_200_and_moves_nothing_is_not_believed(self):
        self.stub.faults["batch_move_lost"] = 1
        self.ok("put", "tree")
        self.stored_exactly()

    def test_a_move_that_landed_and_whose_answer_was_lost_is_not_uploaded_a_second_time(self):
        """Round 12, F4: only the objects the upload said it moved were read again, so a landed move was repeated and left ``<sha> (1)``."""
        self.stub.sweep_mode = "late"                                # the request is applied, and its answer is lost
        self.stub.on_request("POST", "sync-batch-move", lambda: setattr(self.stub, "sweep_at", self.stub.requests + 1))
        self.ok("put", "tree")
        self.stored_exactly()

    def test_a_refused_move_falls_back(self):
        self.stub.faults["batch_move"] = 500
        self.ok("put", "tree")
        self.stored_exactly()

    def test_wrong_bytes_in_staging_over_http_are_not_moved(self):
        name = hashlib.sha256(content(3)).hexdigest()
        self.stub.faults["batch_upload_corrupt"] = name
        self.store.verify_by_download = True                     # as over plain http (STORE.md D8)
        self.ok("put", "tree")
        self.stored_exactly()

    def test_a_source_changed_after_it_was_hashed_stores_nothing_under_its_name(self):
        target = self.home / "tree" / "f5.txt"
        real = batch_put._batches

        def edit_then_batch(items, limit=0):
            target.write_bytes(bytes(len(content(5))))           # same size, other bytes
            return real(items, limit)

        with unittest.mock.patch.object(batch_put, "_batches", edit_then_batch):
            code, out, err = self.sf("put", "tree")
        self.assertNotEqual(code, 0, out)
        self.assertIn("changed while it was being put", out + err)
        for key, data in self.objects().items():
            self.assertEqual(key.rpartition("/")[2], hashlib.sha256(data).hexdigest())

    def test_a_destination_taken_meanwhile_leaves_no_copy(self):
        digest = hashlib.sha256(content(2)).hexdigest()
        real = self.store.client.move_entries

        def other_put_first(repo, src, names, dst):
            if digest in names:
                self.stub.files[self.rid][f"{dst}/{digest}"] = content(2)
            return real(repo, src, names, dst)

        with unittest.mock.patch.object(self.store.client, "move_entries", other_put_first):
            self.ok("put", "tree")
        self.ok("free")                                                    # a copy the server numbered is left by the put and decided by `free` (ISSUES_0.12 A10)
        self.stored_exactly()


class EveryWriteFailingInTurn(_Cli):
    """The n-th write of a batched put is answered with a 500, for every n: whatever the put said, a second put stores exactly the files, and no object ever holds other bytes."""

    def setUp(self) -> None:
        _Cli.setUp(self)
        self.ok("init", ADDRESS)
        for i in range(N):
            self.write(f"tree/f{i}.txt", content(i))

    objects = TheBatchedPut.objects

    def test_every_write(self):
        n = 0
        hit = True
        while hit:
            n += 1
            with self.subTest(write=n):
                if n > 1:
                    self.doCleanups()
                    self.setUp()
                self.stub.write_calls = 0
                self.stub.faults["fail_write_n"] = n
                code, said, err = self.sf("put", "tree")
                hit = self.stub.write_calls >= n
                for key, data in self.objects().items():
                    self.assertEqual(key.rpartition("/")[2].split(" ")[0], hashlib.sha256(data).hexdigest())
                self.stub.faults.pop("fail_write_n")
                if code == 0:          # it said stored: the files come back before a second put can mend anything
                    first = self.work / f"first{n}"
                    self.store.cache.clear()
                    self.ok("get", "tree", "-o", str(first) + "/")
                    self.assertEqual([(first / "tree" / f"f{i}.txt").read_bytes() for i in range(N)], [content(i) for i in range(N)], said + err)
                self.ok("put", "tree")
                out = self.work / f"sweep{n}"
                self.store.cache.clear()
                self.ok("get", "tree", "-o", str(out) + "/")
                for i in range(N):
                    self.assertEqual((out / "tree" / f"f{i}.txt").read_bytes(), content(i))
            self.assertLess(n, 200)


class TheRefusedBodyLength(_Cli):
    """The server answers 400 to a body 2 past a multiple of 4096 (the stub does too): a batch is never framed to such a length."""

    def test_no_framed_length_is_one_the_server_refuses(self):
        from git_remote_seafile.client import _multipart_parts
        for n in range(4200):                                            # every length in more than one whole 4096 window
            _type, body = _multipart_parts({"parent_dir": "/a", "replace": "0"}, [("p", b"x" * n), ("q", b"y")])
            self.assertNotEqual(len(body) % 4096, 2, n)

    def test_a_batch_at_the_refused_length_lands(self):
        from git_remote_seafile import client as client_mod
        self.ok("init", ADDRESS)
        client, repo = self.store.client, self.rid
        folder = f"{self.store.root}/staging/abc"
        client.mkdir_p(repo, folder)
        fields = {"parent_dir": "/" + folder.strip("/"), "replace": "0"}
        with unittest.mock.patch.object(client_mod, "REFUSED_BODY_RESIDUE", -1):          # unpadded: find the size the server refuses
            base = len(client_mod._multipart_parts(fields, [("p", b""), ("q", b"y")])[1])
        bad = (2 - base) % 4096
        self.assertEqual(client.upload_parts(repo, folder, [("p", b"x" * bad), ("q", b"y")]), 200)


class TheLeftStagingFolder(_Cli):
    """What a killed put leaves in staging is removed by a housekeeper run, and a live put's folder is not."""

    def test_only_a_folder_without_a_pending_file_is_removed(self):
        from git_remote_seafile.blob import overlay_gc as gc
        from git_remote_seafile.blob import overlay_hk as hk
        self.ok("init", ADDRESS)
        self.write("a.txt", b"alpha")
        self.ok("put", "a.txt")
        pending, _ = self.writer.write_pending(5, ["0" * 64], 3600, written=[])
        root = self.store.root
        dead = "dead0000" * 8
        for owner in (pending.id, dead, f"{dead} (2)", f"{pending.id} (1)"):
            self.stub.files[self.rid][f"{root}/staging/{owner}/part"] = b"x"
            self.stub.touch(self.rid, f"{root}/staging/{owner}/part")
        gc._sweep_staging(hk.Housekeeper(self.store, "m1", local_now=self.now), gc.Outcome(), lambda: False)
        left = sorted(k.split("/staging/")[1] for k in self.stub.files[self.rid] if "/staging/" in k)
        self.assertEqual(left, [f"{pending.id}/part"])


if __name__ == "__main__":
    unittest.main()
