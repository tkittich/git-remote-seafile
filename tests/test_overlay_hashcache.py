"""``put`` skips reading a file that cannot have changed (BACKLOG 11n).  Run with ``unittest``."""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import sys
import time
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

from git_remote_seafile.snapshot import payload_upload  # noqa: E402


class TheHashCache(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.machine.cache_dir = self.work / "meta"
        self.ok("init", ADDRESS)
        old = time.time() - 3 * 3600                              # older than any racy window, also the one for coarse clocks
        for i in range(5):
            path = self.write(f"tree/f{i}.txt", f"first content {i}".encode())
            os.utime(path, (old, old))
        self.reads: "list[str]" = []
        real = payload_upload.hash_and_size

        def counting(path, *a, **k):
            self.reads.append(pathlib.Path(path).name)
            return real(path, *a, **k)

        patcher = unittest.mock.patch.object(payload_upload, "hash_and_size", counting)
        patcher.start()
        self.addCleanup(patcher.stop)
        time.sleep(0.05)

    def test_an_unchanged_tree_is_not_read_again(self):
        self.ok("put", "tree")
        self.assertEqual(len(self.reads), 5)
        self.reads.clear()
        time.sleep(2.5)                                            # the entry must be older than the racy window of its own hashing
        self.assertIn("already there", self.ok("put", "tree"))
        self.assertEqual(self.reads, [])

    def test_a_hash_that_was_wrong_is_not_believed_again(self):
        """W818: a program that writes through a memory map leaves size and time as they were (Windows): every later ``put`` of the folder ended with "changed ... run again"."""
        from git_remote_seafile.blob import hashcache
        for big in (0, 1):                                      # small files go in one request, a large one alone
            with self.subTest(big=big):
                files = [self.home / "tree" / name for name in ("f1.txt", "f2.txt")]
                old = time.time() - 3 * 3600
                for n, path in enumerate(files):
                    path.write_bytes(b"%d" % n * (1 + big * 2_000_000))
                    os.utime(path, (old, old))
                self.ok("put", "tree")
                time.sleep(2.5)
                cache = self.work / "meta" / hashcache.CACHE_NAME
                data = json.loads(cache.read_text(encoding="utf-8"))
                key = next(k for k in data["entries"] if k.endswith("/f1.txt"))
                data["entries"][key]["sha256"] = "ab" * 32          # what such a write amounts to: the entry stands, the bytes are others
                cache.write_text(json.dumps(data), encoding="utf-8")
                files[1].write_bytes(b"new %d" % big)
                code, out, err = self.sf("put", "tree")
                self.assertNotEqual(code, 0)
                self.assertIn("run again", out + err)
                self.ok("put", "tree")
                self.assertTrue(any(k.endswith(hashlib.sha256(files[1].read_bytes()).hexdigest()) for k in self.stub.files[self.rid]))

    def test_a_changed_file_is_read_and_stored(self):
        self.ok("put", "tree")
        self.reads.clear()
        (self.home / "tree" / "f2.txt").write_bytes(b"other content now")
        self.ok("put", "tree")
        self.assertIn("f2.txt", self.reads)
        sha = hashlib.sha256(b"other content now").hexdigest()
        self.assertTrue(any(k.endswith(sha) for k in self.stub.files[self.rid]))

    def test_same_size_with_the_old_modification_time_put_back_is_still_seen(self):
        self.ok("put", "tree")
        path = self.home / "tree" / "f3.txt"
        before = path.stat()
        path.write_bytes(b"FIRST content 3")
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.reads.clear()
        self.ok("put", "tree")
        self.assertIn("f3.txt", self.reads)                        # the change time moved (a FAT volume would wait out its window instead)

    def test_a_network_share_and_another_machines_cache_are_never_trusted(self):
        from git_remote_seafile.snapshot import payload_manifest
        self.ok("put", "tree")
        time.sleep(2.5)
        for name, value in (("_is_network_fs", lambda _p: True), ("_machine_id", lambda: "another/0x1")):
            with unittest.mock.patch.object(payload_manifest, name, value):
                from git_remote_seafile.blob import hashcache
                seen: "list[str]" = []

                def plain(path, seen=seen):
                    seen.append(path.name)
                    return "0" * 64, 1

                self.reads.clear()
                hashcache.hasher(self.work / "meta" / hashcache.CACHE_NAME, False, plain)([self.home / "tree" / "f0.txt"])
                self.assertTrue(seen or self.reads, name)

    def test_rehash_reads_everything(self):
        self.ok("put", "tree")
        time.sleep(2.5)
        self.reads.clear()
        self.ok("put", "tree", "--rehash")
        self.assertEqual(len(self.reads), 5)

    def test_non_dict_cache_json_falls_back_to_empty(self):
        from git_remote_seafile.blob import hashcache, names as names_mod
        cache_path = self.work / "meta" / hashcache.CACHE_NAME
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        for raw in ("[]", "null", "123"):
            cache_path.write_text(raw, encoding="utf-8")
            self.assertEqual(hashcache._load(cache_path), {})
        with self.assertRaises(names_mod.NamesError):
            names_mod.check_root_name("work\n")


if __name__ == "__main__":
    unittest.main()
