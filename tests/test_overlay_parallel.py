"""Adaptive parallel fan-out listings, zip folders and large uploads (BACKLOG 11m).  Run with ``unittest``."""

from __future__ import annotations

import hashlib
import pathlib
import sys
import threading
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

from git_remote_seafile.blob import batch_put, store as store_mod  # noqa: E402
from git_remote_seafile.client import SeafileAPIError, SeafileClient  # noqa: E402


class _Large(_Cli):
    N = 6

    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        self.threads: "set[str]" = set()
        base = self.store

        def factory() -> store_mod.Store:
            client = SeafileClient(server_url=self.stub.base_url, token="t")
            return store_mod.Store(client, self.rid, base.root, base.cache, factory=factory)

        base._factory = factory
        self.bodies = [bytes([65 + i]) * (batch_put.SMALL + i) for i in range(self.N)]
        for i, body in enumerate(self.bodies):
            self.write(f"big/f{i}.bin", body)
        real = store_mod.Store.put

        def seen(this, *a, **k):
            self.threads.add(threading.current_thread().name)
            return real(this, *a, **k)

        patcher = unittest.mock.patch.object(store_mod.Store, "put", seen)
        patcher.start()
        self.addCleanup(patcher.stop)

    def stored(self) -> None:
        names = {k.rpartition("/")[2] for k in self.stub.files[self.rid] if "/blobs/" in k}
        self.assertEqual(names, {hashlib.sha256(b).hexdigest() for b in self.bodies})
        folders = {k.split("/blobs/")[1].split("/")[0] for k in self.stub.files[self.rid] if "/blobs/" in k}
        self.assertTrue(all("(" not in f for f in folders))


class TheLargeUploads(_Large):
    def test_large_files_are_uploaded_from_worker_threads_and_stored_exactly(self):
        self.ok("put", "big")
        self.stored()
        self.assertTrue(any(t != threading.current_thread().name for t in self.threads), self.threads)

    def test_a_failing_upload_fails_the_put_and_no_layer_is_written(self):
        real = store_mod.Store.put
        digest = hashlib.sha256(self.bodies[2]).hexdigest()

        def fail(this, path, *a, **k):
            if pathlib.Path(path).name == "f2.bin":
                raise store_mod.StoreError(f"injected for {digest[:8]}")
            return real(this, path, *a, **k)

        with unittest.mock.patch.object(store_mod.Store, "put", fail):
            code, out, err = self.sf("put", "big")
        self.assertNotEqual(code, 0, out)
        self.assertFalse([k for k in self.stub.files[self.rid] if "/layers/" in k])


class TheLargeUploadIsChecked(_Large):
    def test_a_file_that_was_stored_as_other_bytes_than_were_hashed_fails_the_put(self):
        real = store_mod.Store.put

        def other(this, path, *a, **k):
            done = real(this, path, *a, **k)
            if pathlib.Path(path).name == "f1.bin":
                from git_remote_seafile.blob import refs
                return store_mod.Put(refs.full("sha256:" + "0" * 64), done.size, uploaded=True)
            return done

        with unittest.mock.patch.object(store_mod.Store, "put", other):
            code, out, err = self.sf("put", "big")
        self.assertNotEqual(code, 0)
        self.assertIn("changed while it was being put", out + err)


class ADuplicateLargeFileIsCheckedToo(_Large):
    """One upload stands for every file of the same bytes: each of those files is still read again (promise 12)."""

    def test_either_of_two_equal_files_changing_after_its_hash_fails_the_put(self):
        from git_remote_seafile.blob import overlay_put as op
        real = op.OverlayWriter._ensure_objects
        self.write("big/same.bin", self.bodies[0])
        for name in ("f0.bin", "same.bin"):
            with self.subTest(changed=name):
                def change_then(writer, hashed, *a, name=name, **k):
                    for spec, _d, _n in hashed:
                        if spec.source is not None and spec.source.name == name:
                            spec.source.write_bytes(b"changed " * (len(self.bodies[0]) // 8 + 1))
                    return real(writer, hashed, *a, **k)

                layers = {k for k in self.stub.files[self.rid] if "/layers/" in k}
                with unittest.mock.patch.object(op.OverlayWriter, "_ensure_objects", change_then):
                    code, out, err = self.sf("put", "big")
                self.assertNotEqual(code, 0, out + err)
                self.assertIn("changed while it was being put", out + err)
                self.assertEqual({k for k in self.stub.files[self.rid] if "/layers/" in k}, layers)
                self.write(f"big/{name}", self.bodies[0])
                for key in [k for k in self.stub.files[self.rid] if "/blobs/" in k]:      # the next round uploads again
                    del self.stub.files[self.rid][key]
                    self.stub.touch(self.rid, key)


class TheLargeUploadStops(_Large):
    def test_a_failure_ends_the_others_at_their_next_block(self):
        """Through the real upload path: the client swallows every exception of a progress callback but ``TransferAborted``."""
        import time

        from git_remote_seafile import client as client_mod
        real_put, real_read = store_mod.Store.put, client_mod.StreamingMultipartFile.read

        def put(this, path, *a, **k):
            if pathlib.Path(path).name == "f5.bin":              # the largest: first in the queue
                time.sleep(0.3)
                raise store_mod.StoreError("injected")
            return real_put(this, path, *a, **k)

        def slow_read(this, size=-1):
            time.sleep(0.05)
            return real_read(this, size)

        with unittest.mock.patch.object(store_mod.Store, "put", put), unittest.mock.patch.object(client_mod.StreamingMultipartFile, "read", slow_read), \
                unittest.mock.patch.dict("os.environ", {"SFBLOB_WORKERS": "3"}):
            t = time.time()
            code, out, err = self.sf("put", "big")
        self.assertNotEqual(code, 0)
        self.assertEqual([p for p, d in self.stub.files[self.rid].items() if "/blobs/" in p and len(d) >= 1 << 20], [], "an upload in flight went on and committed")
        self.assertLess(time.time() - t, 8.0)          # a loaded machine (WSL, 12 workers) took 3.03 s; the line above is what proves the stop

    def test_a_throttled_upload_is_sent_again(self):
        real = store_mod.Store.put
        once = []

        def throttled(this, path, *a, **k):
            if pathlib.Path(path).name == "f1.bin" and not once:
                once.append(1)
                raise store_mod._failure("upload failed", SeafileAPIError("Too Many Requests", http_status=429))
            return real(this, path, *a, **k)

        with unittest.mock.patch.object(store_mod.Store, "put", throttled):
            self.ok("put", "big")
        self.assertEqual(once, [1])
        self.stored()


class TheFanOutListings(_Cli):
    def test_presence_of_many_folders_is_the_same_listed_a_few_at_a_time(self):
        self.ok("init", ADDRESS)
        for i in range(60):
            self.write(f"tree/f{i}.txt", f"listing {i}".encode())
        self.ok("put", "tree")
        digests = [hashlib.sha256(f"listing {i}".encode()).hexdigest() for i in range(60)]
        root = self.writer.unproved_root()
        sizes = self.writer.proved_presence(digests, root)
        self.assertEqual({d: sizes.get(d) for d in digests}, {d: len(f"listing {i}") for i, d in enumerate(digests)})


if __name__ == "__main__":
    unittest.main()
