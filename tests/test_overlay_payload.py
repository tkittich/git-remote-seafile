"""``sfblob migrate --from-payload-vault`` (PLAN_0.12 D1, round 27): the stub holds a vault's payload objects in the store's own library; the manifest is given by a stand-in for the git read.  Run with ``unittest``."""

from __future__ import annotations

import hashlib
import json
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

from git_remote_seafile.blob import cli as blob_cli  # noqa: E402
from git_remote_seafile.blob import payload_view  # noqa: E402

VAULT = "/vault"
URL = "seafile://lib/vault"


class _Vault(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.machine.open_vault = lambda url: payload_view.PayloadView(self.client, self.rid, VAULT, self.cache)
        self.manifest: "dict[str, object]" = {"files": []}
        real = blob_cli._manifest_of_vault
        blob_cli._manifest_of_vault = lambda url, rev: (self.manifest, 2)          # type: ignore[assignment]
        self.addCleanup(setattr, blob_cli, "_manifest_of_vault", real)
        self.stub.files.setdefault(self.rid, {})[f"{VAULT}/payload/.keep"] = b""
        self.stub.files[self.rid][f"{VAULT}/payload/objects/.keep"] = b""

    def vault_file(self, path: str, data: bytes, *, hold: bool = True, size: "int | None" = None) -> str:
        sha = hashlib.sha256(data).hexdigest()
        if hold:
            self.stub.files[self.rid][f"{VAULT}/payload/objects/{sha[:2]}/{sha}"] = data
        self.manifest["files"].append({"path": path, "size": len(data) if size is None else size, "sha256": sha})     # type: ignore[attr-defined]
        return sha

    def blobs(self) -> "set[str]":
        prefix = f"{self.store.root}/blobs/"
        return {k[len(prefix):] for k in self.stub.files[self.rid] if k.startswith(prefix) and "/" in k[len(prefix):]}


class TheBridge(_Vault):
    def test_a_snapshot_is_copied_inside_the_library_and_named_under_payload(self):
        self.ok("init", ADDRESS)
        a = self.vault_file("photos/a.jpg", b"alpha " * 50)
        b = self.vault_file("docs/b.txt", b"beta " * 70)
        out = self.ok("migrate", "--from-payload-vault", URL, "--yes")
        self.assertIn("named 2 files under payload/vault/", out)
        self.assertIn("the vault is unchanged", out)
        view = self.writer.read_store().view()
        self.assertEqual({k: v for k, v in view.items()}, {"payload/vault/photos/a.jpg": a, "payload/vault/docs/b.txt": b})
        self.assertEqual({f"{a[:2]}/{a}", f"{b[:2]}/{b}"}, self.blobs())
        self.assertIn(f"{VAULT}/payload/objects/{a[:2]}/{a}", self.stub.files[self.rid], "the vault keeps its object")
        got = self.work / "back"
        self.ok("get", "payload/vault/photos/a.jpg", "-o", str(got) + "/")
        self.assertEqual(next(got.rglob("a.jpg")).read_bytes(), b"alpha " * 50)

    def test_the_manifests_times_and_modes_are_kept_and_an_import_without_them_is_named_again(self):
        self.ok("init", ADDRESS)
        self.vault_file("run.sh", b"echo " * 40)
        self.ok("migrate", "--from-payload-vault", URL, "--yes")                       # a manifest with no times: the migration's own
        self.manifest["files"][0].update(mtime_ns=1_600_000_000_000_000_000, mode="100755")     # type: ignore[index]
        out = self.ok("migrate", "--from-payload-vault", URL, "--yes")
        self.assertNotIn("already there", out)
        entry = self.writer.read_store().view_entries()["payload/vault/run.sh"]
        self.assertEqual((entry[2], entry[3]), (1_600_000_000_000_000_000, True))
        self.assertIn("already there", self.ok("migrate", "--from-payload-vault", URL, "--yes"))

    def test_a_second_run_copies_nothing_and_says_already_there(self):
        self.ok("init", ADDRESS)
        self.vault_file("a.txt", b"one " * 30)
        self.ok("migrate", "--from-payload-vault", URL, "--yes")
        out = self.ok("migrate", "--from-payload-vault", URL, "--yes")
        self.assertIn("already there", out)
        self.assertIn("copied 0 objects", out)

    def test_the_dry_run_says_the_quota_cost_and_writes_nothing(self):
        self.ok("init", ADDRESS)
        self.vault_file("a.txt", b"one " * 30)
        out = self.ok("migrate", "--from-payload-vault", URL, "--dry-run")
        self.assertIn("would name 1 file under payload/vault/", out)
        self.assertIn("1 object to copy", out)
        self.assertIn("against the account's quota in full", out)
        self.assertEqual(self.blobs(), set())
        self.assertEqual(self.writer.read_store().view(), {})

    def test_an_object_the_vault_lost_is_said_and_not_named(self):
        self.ok("init", ADDRESS)
        self.vault_file("kept.txt", b"kept " * 30)
        self.vault_file("pruned.txt", b"pruned " * 30, hold=False)                 # payload gc pruned it
        code, out, err = self.sf("migrate", "--from-payload-vault", URL, "--yes")
        self.assertEqual(code, 0, out + err)
        self.assertIn("pruned.txt", err)
        self.assertIn("1 file gone from the vault", err)
        self.assertEqual(list(self.writer.read_store().view()), ["payload/vault/kept.txt"])

    def test_a_manifest_size_that_disagrees_with_the_vault_is_not_named(self):
        self.ok("init", ADDRESS)
        self.vault_file("liar.txt", b"liar " * 30, size=7)
        code, out, err = self.sf("migrate", "--from-payload-vault", URL, "--yes")
        self.assertIn("is not the size the manifest says", err)
        self.assertEqual(self.writer.read_store().view(), {})

    def test_a_vault_in_another_library_is_refused_with_the_way_round(self):
        self.ok("init", ADDRESS)
        other = "other-library-id"
        self.stub.files.setdefault(other, {})[f"{VAULT}/payload/objects/.keep"] = b""
        self.machine.open_vault = lambda url: payload_view.PayloadView(self.client, other, VAULT, self.cache)
        code, out, err = self.sf("migrate", "--from-payload-vault", URL, "--yes")
        self.assertEqual(code, 1)
        self.assertIn("different libraries", out + err)

    def test_snapshot_and_name_need_the_vault_flag_and_the_name_picks_the_folder(self):
        self.ok("init", ADDRESS)
        code, out, err = self.sf("migrate", "--snapshot", "abc")
        self.assertEqual(code, 1)
        self.assertIn("--from-payload-vault", out + err)
        self.vault_file("a.txt", b"x" * 40)
        self.ok("migrate", "--from-payload-vault", URL, "--name", "backup", "--yes")
        self.assertEqual(list(self.writer.read_store().view()), ["payload/backup/a.txt"])

    def test_the_json_document_counts_the_copy(self):
        self.ok("init", ADDRESS)
        self.vault_file("a.txt", b"x" * 40)
        code, out, err = self.sf("migrate", "--from-payload-vault", URL, "--yes", "--json")
        doc = json.loads(out)
        self.assertEqual((doc["ok"], doc["copied"], doc["files"]), (True, 1, 1))


class TheBridgeRound28(_Vault):
    def test_a_copy_that_does_not_finish_names_nothing_exits_1_and_keeps_the_earlier_snapshot(self):
        """Round 28 (Gemini 3.1, DeepSeek R28-7): it printed `copied N`, wrote an empty complete layer over the earlier snapshot and exited 0."""
        self.ok("init", ADDRESS)
        self.vault_file("keep.txt", b"keep " * 30)
        self.ok("migrate", "--from-payload-vault", URL, "--yes")
        self.assertEqual(list(self.writer.read_store().view()), ["payload/vault/keep.txt"])
        self.vault_file("new.txt", b"new " * 30)
        real = self.store.client.copy_entries
        self.store.client.copy_entries = lambda *a, **k: False           # type: ignore[method-assign]
        self.addCleanup(setattr, self.store.client, "copy_entries", real)
        code, out, err = self.sf("migrate", "--from-payload-vault", URL, "--yes")
        self.assertEqual(code, 1, out + err)
        self.assertIn("did not arrive", out)
        self.assertEqual(list(self.writer.read_store().view()), ["payload/vault/keep.txt"], "the earlier names stand")

    def test_a_bad_name_is_refused_before_a_byte_is_copied(self):
        """Round 28 (Gemini 3.2): the copy is quota, and the layer refused the name afterwards."""
        self.ok("init", ADDRESS)
        self.vault_file("ok.txt", b"ok " * 30)
        self.vault_file("dir/a\b.txt", b"backslash " * 30)
        code, out, err = self.sf("migrate", "--from-payload-vault", URL, "--yes")
        self.assertEqual(code, 1)
        self.assertIn("nothing was copied", out + err)
        self.assertEqual(self.blobs(), set())
        code, out, err = self.sf("migrate", "--from-payload-vault", URL, "--name", "../escape", "--dry-run")
        self.assertEqual(code, 1)
        self.assertIn("--name", out + err)

    def test_an_nfd_manifest_path_is_stored_in_nfc_and_a_second_run_is_already_there(self):
        import unicodedata
        self.ok("init", ADDRESS)
        self.vault_file(unicodedata.normalize("NFD", "café.txt"), b"coffee " * 20)
        self.ok("migrate", "--from-payload-vault", URL, "--yes")
        out = self.ok("migrate", "--from-payload-vault", URL, "--yes")
        self.assertIn("already there", out)
        self.assertEqual(len(self.writer.read_store().layers), 1)

    def test_two_manifest_paths_that_are_one_name_in_the_store_are_refused_before_a_byte_is_copied(self):
        """Round 34 (Gemini D12): the second silently replaced the first, and the snapshot was named without one of its files."""
        for label, first, second in (("one name in NFC and NFD", "caf\u00e9.txt", "cafe\u0301.txt"), ("a file and a folder", "foo", "foo/bar")):
            with self.subTest(label):
                self.manifest["files"] = []
                self.vault_file(first, b"first " * 20)
                self.vault_file(second, b"second " * 20)
                if not self.writer.read_store().layers and not self.blobs():
                    self.sf("init", ADDRESS)
                code, out, err = self.sf("migrate", "--from-payload-vault", URL, "--yes")
                self.assertEqual(code, 1, out + err)
                self.assertIn("nothing was copied", out + err)
                self.assertEqual(self.blobs(), set())
                self.assertEqual(self.writer.read_store().layers, [])

    def test_record_is_refused_and_a_snapshot_with_nothing_to_name_is_refused_not_already_there(self):
        self.ok("init", ADDRESS)
        code, out, err = self.sf("migrate", "--from-payload-vault", URL, "--record", "x.txt")
        self.assertEqual(code, 1)
        self.vault_file("liar.txt", b"liar " * 30, size=7)
        code, out, err = self.sf("migrate", "--from-payload-vault", URL, "--yes")
        self.assertEqual(code, 1, out + err)
        self.assertIn("nothing to name", out + err)
        self.assertNotIn("already there", out + err)

    def test_a_dry_run_lists_only_the_folders_the_snapshot_uses(self):
        self.ok("init", ADDRESS)
        for i in range(5):
            (self.home / f"f{i}.txt").write_bytes(f"stored {i}".encode() * 10)
        self.ok("put", ".")
        self.vault_file("one.txt", b"one " * 30)
        before = len(self.stub.log)
        self.ok("migrate", "--from-payload-vault", URL, "--dry-run")
        listings = [e for e in self.stub.log[before:] if e[0] == "GET" and "/dir/" in e[1]]
        self.assertLess(len(listings), 12, "not a scan of all 256 folders of the store")


if __name__ == "__main__":
    unittest.main()
