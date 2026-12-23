"""A verified object can be an older version when a layer was unreadable (W269)."""

import hashlib
import io
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli, overlay_cli  # noqa: E402


class IncompleteHistory(_Cli):
    def setUp(self):
        super().setUp()
        self.ok("init", ADDRESS)
        self.path = self.write("docs/a", b"old")
        self.ok("put", "docs")

    def cut(self, folder="layers", *, keep_copy=False):
        files = self.stub.files[self.rid]
        key = max(path for path in files if f"/{folder}/" in path)
        if keep_copy:
            files[key + " (1)"] = files[key]
            self.stub.touch(self.rid, key + " (1)")
        files[key] = files[key][:-1]
        self.stub.touch(self.rid, key)

    def lose_newest(self):
        self.path.write_bytes(b"latest")
        self.ok("put", "docs/a")
        self.cut()

    def partial(self, *args):
        code, out, err = self.sf(*args, "--json")
        doc = json.loads(out)
        self.assertEqual(code, 4, (args, out, err))
        self.assertFalse(doc["ok"])
        self.assertTrue(doc.get("view_incomplete"))
        self.assertIn("a newer file or a deletion", " ".join(doc["messages"]))
        self.assertFalse(err)
        return doc

    def test_put_does_not_say_already_there_from_an_incomplete_view(self):
        old = self.path.stat()
        self.lose_newest()
        self.path.write_bytes(b"old")
        os.utime(self.path, ns=(old.st_atime_ns, old.st_mtime_ns))
        code, out, err = self.sf("put", "docs/a")
        self.assertEqual(code, 0, (out, err))
        self.assertNotIn("already there", out)
        self.assertIn("the store view is incomplete", out + err)

    def test_a_bad_layer_does_not_prove_the_store_empty(self):
        self.cut()
        self.assertEqual(self.partial("ls", "/")["entries"], [])
        code, out, err = self.sf("ls")
        self.assertEqual(code, 4)
        self.assertNotIn("is empty", out)
        self.assertIn("sfblob status", err)
        code, status, _ = self.sf("status", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(len(json.loads(status)["stores"][0]["invalid"]), 1)

    def test_a_missing_match_is_not_evidence_of_absence(self):
        self.cut()
        for args in (("ls", "docs/a"), ("ls", "--history", "docs/a"), ("get", "docs/a")):
            with self.subTest(args=args):
                rc, out, err = self.sf(*args, "--json")
                self.assertEqual(rc, 1, err)
                doc = json.loads(out)
                self.assertEqual(doc["code"], "incomplete-view")
                self.assertIn("cannot confirm", doc["reason"])
                self.assertTrue(doc["view_incomplete"])

    def test_unreadable_delete_is_partial_in_every_listing(self):
        self.ok("delete", "docs/a", "--yes")
        self.cut("deletes")
        for args in (("docs",), ("docs/a", "--long"), ("ocs",), ("--deleted",), ("--history", "docs/a")):
            with self.subTest(args=args):
                self.partial("ls", *args)
        rc, out, _ = self.sf("ls", "--long", "docs/a")
        self.assertEqual(rc, 4)
        self.assertNotIn("deleting it frees", out)
        self.assertEqual(self.partial("get", "docs/a")["already_there"], 1)

    def test_older_bytes_are_recoverable_but_not_certified_current(self):
        self.lose_newest()
        self.path.unlink()
        self.partial("get", "docs/a", "--dry-run")
        self.assertFalse(self.path.exists())
        self.assertEqual(self.partial("get", "docs/a")["restored"], 1)
        self.assertEqual(self.path.read_bytes(), b"old")
        self.path.unlink()
        rc, out, err = self.sf("get", "docs/a")
        self.assertEqual(rc, 4)
        self.assertIn("from the readable history", out)
        self.assertIn("view is incomplete", err)

    def check_gap(self, *, cached=False, late=False):
        if cached:
            self.machine.cache_dir = self.work / "meta"
        self.path.write_bytes(b"latest")
        self.ok("put", "docs/a")
        self.ok("ls", "docs/a")
        files = self.stub.files[self.rid]
        newest = max(k for k in files if "/layers/" in k)
        if not cached:
            self.write("other", b"independent")
            self.ok("put", "other")
        if late:
            self.stub.birth[self.rid, newest] = 9_000_000
        else:
            del files[newest]
        code, out, err = self.sf("get", "docs/a", "--overwrite", "--json")
        self.assertEqual(self.path.read_bytes(), b"latest", (out, err))
        self.assertEqual(code, 1)
        self.assertTrue(json.loads(out)["view_incomplete"])
        self.partial("ls", "docs/a")
        self.partial("ls", "--history", "docs/a")

    def orphan(self):
        parent = max(k for k in self.stub.files[self.rid] if "/layers/" in k)
        self.write("other", b"separate")
        self.ok("put", "other")
        del self.stub.files[self.rid][parent]

    def test_status_reports_a_missing_parent(self):
        self.orphan()
        code, out, err = self.sf("status", "--json")
        self.assertEqual(code, 1, (out, err))
        self.assertEqual(json.loads(out)["stores"][0]["missing_layers"], 1)

    def test_a_missing_parent_stops_free(self):
        self.orphan()
        code, out, err = self.sf("free")
        self.assertEqual(code, 1, out + err)
        self.assertIn("missing parent", out + err)

    def test_a_missing_parent_stops_deletion(self):
        self.orphan()
        before = self.stub.files[self.rid].copy()
        code, out, err = self.sf("delete", "other", "--yes")
        self.assertEqual(code, 1, out + err)
        self.assertIn("incomplete", out + err)
        self.assertEqual(before, self.stub.files[self.rid])

    def test_a_previous_observation_proves_a_layer_missing(self):
        self.check_gap(cached=True)

    def test_a_previously_valid_layer_can_be_retimed(self):
        self.check_gap(cached=True, late=True)

    def test_a_missing_parent_is_evidence_even_without_a_cache(self):
        self.check_gap()

    def test_older_bytes_never_overwrite_local_work(self):
        self.lose_newest()
        code, out, _ = self.sf("get", "docs/a", "--overwrite", "--json")
        self.assertEqual(self.path.read_bytes(), b"latest")
        self.assertEqual(code, 1)
        doc = json.loads(out)
        self.assertTrue(doc["view_incomplete"])
        self.assertIn("refusing to overwrite", doc["reason"])
        result = self.partial("get", "docs/a")
        self.assertNotIn("--overwrite replaces it", " ".join(result["messages"]))
        self.assertEqual(self.path.read_bytes(), b"latest")
        outdir = self.elsewhere / "recovered"
        self.partial("get", "docs", "-o", str(outdir))
        self.assertTrue(any(p.read_bytes() == b"old" for p in outdir.rglob("*") if p.is_file()))

    def test_stdout_get_and_cat_contain_only_bytes(self):
        self.lose_newest()
        for args in (["cat", "docs/a"], ["get", "docs/a", "-o", "-"]):
            with self.subTest(args=args), io.TextIOWrapper(io.BytesIO()) as out:
                err = io.StringIO()
                code = overlay_cli.run(args, self.machine, out, err)
                self.assertEqual(out.buffer.getvalue(), b"old")
                self.assertEqual(code, 4)
                self.assertIn("view is incomplete", err.getvalue())

    def test_digest_only_reads_and_healthy_numbered_replicas_stay_clean(self):
        self.cut(keep_copy=True)
        self.assertEqual(json.loads(self.ok("ls", "docs", "--json"))["entries"], ["a"])
        self.assertFalse(self.writer.read_store().invalid.get("layers"))
        self.cut()
        self.assertTrue(self.writer.read_store().invalid.get("layers"))
        digest = "sha256:" + hashlib.sha256(b"old").hexdigest()
        doc = json.loads(self.ok("get", digest, "-o", str(self.elsewhere / "by-hash"), "--json"))
        self.assertNotIn("view_incomplete", doc)
        self.assertEqual((self.elsewhere / "by-hash").read_bytes(), b"old")

    def test_an_unreadable_pending_record_does_not_hide_names(self):
        key = f"{self.store.root}/pending/0000000001-{'a' * 64}"
        self.stub.files[self.rid][key] = b"cut"
        self.stub.touch(self.rid, key)
        self.assertTrue(self.writer.read_store().invalid.get("pending"))
        self.assertEqual(json.loads(self.ok("ls", "docs", "--json"))["entries"], ["a"])

    def test_later_format_makes_the_view_partial_too(self):
        data = b'{"kind":"delete","v":2}'
        key = f"{self.store.root}/deletes/0/{9:010d}-{hashlib.sha256(data).hexdigest()}"
        self.stub.files[self.rid][key] = data
        self.stub.touch(self.rid, key)
        rc, out, _ = self.sf("ls", "--json")
        self.assertEqual(rc, 4)
        doc = json.loads(out)
        self.assertIn("newer version", " ".join(doc["messages"]))
        self.assertTrue(doc["view_incomplete"])
