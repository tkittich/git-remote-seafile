"""0.13: fewer requests for ``get`` and a batched ``put``; the payload bridge keeps times and modes.  Run with ``unittest``."""

from __future__ import annotations

import pathlib
import sys
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402
from git_remote_seafile.blob import batch_put  # noqa: E402


class FewerRequests(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        for i in range(20):
            self.write(f"d/f{i:02}.txt", f"file {i}".encode() * 20)

    def test_the_batched_put_asks_for_one_upload_link_for_staging(self):
        mark = len(self.stub.log)
        with unittest.mock.patch.object(batch_put, "PARTS", 4):
            self.ok("put", "d")
        self.assertEqual(sum(1 for _method, path in self.stub.log[mark:] if "upload-link" in path and "staging" in path), 1)

    def test_get_of_a_file_the_layer_sizes_lists_no_folder_for_it(self):
        self.ok("put", "d")
        self.store.cache.clear()
        self.ok("get", "d/f01.txt", "-o", str(self.work / "warm") + "/")           # the first get pays what is paid once
        self.store.cache.clear()
        mark = len(self.stub.log)
        self.ok("get", "d/f02.txt", "-o", str(self.work / "out") + "/")
        self.assertEqual([e for e in self.stub.log[mark:] if "/dir/" in str(e) and "/blobs/" in str(e)], [], "a folder was listed to learn a size the layer gave")
        self.assertEqual(next((self.work / "out").rglob("f02.txt")).read_bytes(), b"file 2" * 20)


if __name__ == "__main__":
    unittest.main()
