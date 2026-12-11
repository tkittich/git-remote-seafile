"""A git vault's payload objects read through the blob commands, read-only (PLAN_0.12 D1a, D1b)."""

from __future__ import annotations

import hashlib
import io
import os
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_blob_store import StoreCase  # noqa: E402

from git_remote_seafile.blob import payload_view, refs, store  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

BIG = os.urandom(6000)
SMALL = b"a small payload file"
VAULT = "/vault"


def obj(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class PayloadFixture(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.url = f"seafile://{self.stub.base_url}/testlib/vault"
        self.rid = SeafileClient(server_url=self.stub.base_url, token="t").get_repo_id("testlib")
        files = self.stub.files.setdefault(self.rid, {})
        for data in (BIG, SMALL):
            files[f"{VAULT}/payload/objects/{obj(data)[:2]}/{obj(data)}"] = data
        files[f"{VAULT}/refs/heads/snapshot"] = b"x" * 41
        self.before = dict(files)

    def view(self, root: str = VAULT) -> payload_view.PayloadView:
        client = SeafileClient(server_url=self.stub.base_url, token="t")
        return payload_view.PayloadView(client, self.rid, root, store.cache_mod.Cache(self.work / "vcache"))


class PayloadViewTests(PayloadFixture):
    def test_the_read_verbs_work_on_a_vaults_payload_objects(self):
        view = self.view()
        ref = refs.full(f"sha256:{obj(BIG)}")
        self.assertEqual(view.stat(ref), len(BIG))
        self.assertTrue(view.exists(refs.full(f"sha256:{obj(SMALL)}")))
        self.assertFalse(view.exists(refs.full("sha256:" + "00" * 32)))
        path, cached = view.get(ref)
        self.assertEqual((path.read_bytes(), cached), (BIG, False))
        out = io.BytesIO()
        view.cat(refs.full(f"sha256:{obj(SMALL)}"), out)
        self.assertEqual(out.getvalue(), SMALL)
        self.assertEqual(sorted(size for _, size in view.objects()), sorted([len(BIG), len(SMALL)]))
        self.assertEqual(view.resolve(refs.parse(f"sha256:{obj(BIG)[:10]}")), ref)

    def test_nothing_can_be_written_and_nothing_was(self):
        view = self.view()
        source = self.work / "x.bin"
        source.write_bytes(b"new bytes")
        for call in (lambda: view.put(source), lambda: view.put(source, pin="p"), lambda: view.would_put(source),
                     lambda: view.require_writable()):
            with self.assertRaises(store.StoreError) as caught:
                call()
            self.assertIn("read-only", str(caught.exception))
        self.assertEqual(self.stub.files[self.rid], self.before)

    def test_a_folder_with_no_payload_is_not_a_vault(self):
        self.stub.files[self.rid]["/plain/a.txt"] = b"x"
        with self.assertRaises(store.StoreError) as caught:
            self.view("/plain").stat(refs.full("sha256:" + "00" * 32))
        self.assertIn("no payload folder", str(caught.exception))

    def test_the_client_is_never_told_it_is_a_stores_layout(self):
        view = self.view()
        self.assertFalse(getattr(view.client, "store_layout", False))
        self.assertIsNone(getattr(view.client, "layout_root", None))


if __name__ == "__main__":
    unittest.main()
