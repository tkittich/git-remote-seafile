"""Slice 2b: ``get`` of many small objects by zip task.  Run with ``unittest``."""

from __future__ import annotations

import pathlib
import sys
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402


class TheZipGet(_Cli):
    N = 120

    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        for i in range(self.N):
            self.write(f"tree/f{i}.txt", f"small object {i} ".encode() * 5)
        self.ok("put", "tree")
        from git_remote_seafile.blob import store as store_mod
        patcher = unittest.mock.patch.object(store_mod, "PREFETCH_MIN", 2)         # 24 objects over 256 folders: about one a folder
        patcher.start()
        self.addCleanup(patcher.stop)

    def counted(self, *argv: str) -> "dict[str, int]":
        n = {"file": 0, "zip": 0}
        self.stub.get_hooks = [(lambda path: n.__setitem__("file", n["file"] + ("/file/" in path and "blobs" in path)) or False, lambda: None),
                               (lambda path: n.__setitem__("zip", n["zip"] + ("/zip-task/" in path)) or False, lambda: None)]
        self.ok(*argv)
        self.stub.get_hooks = []
        return n

    def clear_cache(self) -> None:
        self.store.cache.clear()

    def test_the_files_come_back_exact_with_far_fewer_object_requests(self):
        out = self.work / "out1"
        self.clear_cache()
        n = self.counted("get", "tree", "-o", str(out) + "/")
        for i in range(self.N):
            self.assertEqual((out / "tree" / f"f{i}.txt").read_bytes(), f"small object {i} ".encode() * 5)
        self.assertGreater(n["zip"], 0)
        self.assertLess(n["file"], self.N * 3 // 4)                            # about a third of the folders hold two or more of the objects

    def test_a_server_that_refuses_zip_gets_the_same_files_one_by_one(self):
        self.stub.faults["zip_task"] = 403
        self.clear_cache()
        out = self.work / "out2"
        n = self.counted("get", "tree", "-o", str(out) + "/")
        self.assertGreaterEqual(n["file"], self.N)
        self.assertEqual((out / "tree" / "f3.txt").read_bytes(), b"small object 3 " * 5)

    def test_a_member_that_does_not_hash_to_its_name_is_never_admitted(self):
        from git_remote_seafile.blob import refs, transfer
        self.clear_cache()
        real = transfer.Zip.fetch

        def lying(zip_self, repo, folder, wanted):
            got = real(zip_self, repo, folder, wanted)
            return {name: bytes(len(data)) for name, data in got.items()}          # right length, wrong bytes

        with unittest.mock.patch.object(transfer.Zip, "fetch", lying):
            admitted = self.store.prefetch_zip([(h, size) for h, size in self.objects()], minimum=2)
        self.assertEqual(admitted, 0)
        for h, size in self.objects():
            self.assertIsNone(self.store.cache.lookup(refs.full(f"sha256:{h}"), size))

    def test_lzma_error_in_zip_member_splits_instead_of_crashing(self):
        import lzma
        import tempfile
        import zipfile
        from pathlib import Path
        from git_remote_seafile.blob import transfer
        with tempfile.TemporaryDirectory() as d:
            zp = Path(d) / "test.zip"
            with zipfile.ZipFile(zp, "w") as zf:
                zf.writestr("a.txt", b"hello")
            with unittest.mock.patch.object(zipfile.ZipFile, "open", side_effect=lzma.LZMAError("bad lzma")):
                got = transfer.Zip._members(str(zp), "/blobs/00", [("a.txt", 5)])
        self.assertEqual(got, "split")

    def objects(self) -> "list[tuple[str, int]]":
        return [(k.rpartition("/")[2], len(v)) for k, v in self.stub.files[self.rid].items() if "/blobs/" in k and len(k.rpartition("/")[2]) == 64]


if __name__ == "__main__":
    unittest.main()
