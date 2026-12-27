"""Round 33 (batch A2): the token scope; ``free --dry-run``; the collector deletes nothing; ``delete`` looks at every layer; ``status --repair`` keeps what it did not repair.  Run with ``unittest``."""

from __future__ import annotations

import hashlib
import json
import pathlib
import sys
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import test_overlay_leftovers as leftovers  # noqa: E402
from test_overlay_cli import ADDRESS, _Cli  # noqa: E402
from git_remote_seafile import client as client_mod  # noqa: E402
from git_remote_seafile.blob import overlay_ops, transfer  # noqa: E402


class TheTokenScope(unittest.TestCase):
    def test_a_semicolon_in_the_last_segment_is_outside(self):
        scope = "https://h.example.com/seafile"
        for url in (scope + ";foo=bar", scope + "/api/;..%2f..%2fadmin", scope + "/x;y"):
            self.assertFalse(client_mod._inside_scope(url, scope), url)


class FreeDryRun(_Cli):
    def test_it_is_refused_and_nothing_goes(self):
        self.ok("init", ADDRESS)
        self.write("a.txt", b"alpha")
        self.ok("put", "a.txt")
        before = set(self.stub.files[self.rid])
        code, _out, err = self.sf("free", "--dry-run")
        self.assertNotEqual(code, 0)
        self.assertIn("nothing was done", err)
        self.assertEqual(set(self.stub.files[self.rid]), before)


class TheCollectorDeletesNothing(leftovers._Left):
    collect = leftovers.TheNumberedCopies.collect

    def test_a_replica_from_after_the_run_file_cannot_make_it_delete_the_only_copy(self):
        sha = hashlib.sha256(b"alpha").hexdigest()
        self.seed(self.key(sha), b"alpha")
        self.seed(self.key(sha) + " (1)", b"alpha")
        self.collect({sha})
        self.assertEqual(self.stub.files[self.rid][self.key(sha)], b"alpha")                    # the original, proved by listing or by hash, is the one thing that stays
        self.assertEqual([p for p in self.stub.files[self.rid] if ".dup-" in p], [])


class DeleteLooksAtEveryLayer(unittest.TestCase):
    def test_a_later_layer_of_another_path_does_not_hide_a_stale_one(self):
        class Layer:
            def __init__(self, ident, mtime, files):
                self.id, self.mtime, self.files, self.key = ident, mtime, files, (9, ident)

        class Store:
            def _undos_by_record(self):
                return {}

            def gone_layers(self):
                return {}

            def valid_layers(self):
                return [Layer("later", 20, {"docs/b": "h"}), Layer("stale", 5, {"docs/a": "h"})]

            def hiding(self, layer, path):
                return []

        class Record:
            id, listed, key = "r", 10, (1, "d")

        d = type("D", (), {"layer": False, "target": "docs", "record": Record()})()
        with unittest.mock.patch.object(overlay_ops, "_own_record", lambda st, x: Record()), unittest.mock.patch.object(overlay_ops.ov, "files_of", lambda layer: layer.files):
            self.assertEqual(overlay_ops._state(Store(), d), "stale")


class RepairKeepsWhatItDidNotRepair(_Cli):
    def test_a_missing_object_still_fails_the_run(self):
        self.ok("init", ADDRESS)
        self.write("a.txt", b"alpha")
        self.ok("put", "a.txt")
        sha = hashlib.sha256(b"alpha").hexdigest()
        del self.stub.files[self.rid][f"{self.store.root}/blobs/{sha[:2]}/{sha}"]
        self.stub.touch(self.rid, f"{self.store.root}/blobs/{sha[:2]}/{sha}")
        bad = [f"{self.store.root}/layers/0/0000000099-{'a' * 64}", f"{self.store.root}/layers/0/not-ours.txt"]     # one --repair may delete, one it may not
        for path, body in zip(bad, (b"corrupt", b"foreign"), strict=True):
            self.stub.files[self.rid][path] = body
        self.stub.touch(self.rid, *bad)
        code, out, err = self.sf("status", "--verify", "--repair", "--yes", "--json")
        self.assertNotEqual(code, 0, out + err)
        self.assertFalse(json.loads(out)["ok"])

    def test_a_missing_object_fails_the_run_that_repaired_everything_else(self):
        """Every unreadable file is gone afterwards, which used to be all that kept the run above from ending in success."""
        self.ok("init", ADDRESS)
        self.write("a.txt", b"alpha")
        self.ok("put", "a.txt")
        sha = hashlib.sha256(b"alpha").hexdigest()
        lost = f"{self.store.root}/blobs/{sha[:2]}/{sha}"
        damaged = f"{self.store.root}/layers/0/0000000099-{'a' * 64}"
        self.stub.files[self.rid][damaged] = b"corrupt"
        kept = self.stub.files[self.rid].pop(lost)
        self.stub.touch(self.rid, lost, damaged)
        code, out, err = self.sf("status", "--verify", "--repair", "--yes", "--json")
        self.assertEqual(code, 1, out + err)
        said = json.loads(out)
        self.assertFalse(said["ok"])
        self.assertEqual(said["stores"][0]["repaired"], 1)
        self.assertIn("a.txt", " ".join(said["stores"][0]["problems"]))
        self.assertNotIn(damaged, self.stub.files[self.rid])
        self.stub.files[self.rid].update({lost: kept, damaged: b"corrupt"})          # and with the object there, the same repair is a success
        self.stub.touch(self.rid, lost, damaged)
        self.ok("status", "--verify", "--repair", "--yes")


class ATimeTheSystemCannotSet(_Cli):
    def test_get_restores_the_file_and_says_so(self):
        self.ok("init", ADDRESS)
        self.write("a.txt", b"alpha")
        self.ok("put", "a.txt")
        import os
        real = os.utime

        def refuse_a_stored_time(path, *args, **kwargs):
            if "ns" in kwargs and os.path.basename(path).startswith(".sfblob-part-"):
                raise OverflowError
            return real(path, *args, **kwargs)

        with unittest.mock.patch("os.utime", refuse_a_stored_time):
            code, out, err = self.sf("get", "a.txt", "-o", str(self.work / "out") + "/")
        self.assertEqual(code, 0, out + err)
        self.assertIn("is not one this system can set", err)


class ThePendingFileMustShow(_Cli):
    def test_a_listing_without_the_pending_file_decides_nothing(self):
        from git_remote_seafile.blob import freshness
        from git_remote_seafile.blob.overlay_put import OverlayWriter
        self.ok("init", ADDRESS)
        writer = OverlayWriter(self.store, machine="m")
        written, _ = writer.write_pending(1, ["0" * 64], 3600)
        writer.write_pending(2, ["1" * 64], 3600)                             # pending/ still exists once the first file is gone
        gone = [k for k in self.stub.files[self.rid] if any(k.endswith(c.rpartition("/")[2]) for c in written.copies)]
        self.assertTrue(gone)
        for key in gone:
            del self.stub.files[self.rid][key]
            self.stub.touch(self.rid, key)
        with self.assertRaises(freshness.NotFresh):
            writer.witness(written)


class OffIsOff(unittest.TestCase):
    def test_off_does_not_switch_a_feature_off(self):
        with unittest.mock.patch.dict("os.environ", {"SFBLOB_NO_ZIP": "off"}):
            self.assertFalse(transfer.switched_off("SFBLOB_NO_ZIP"))


if __name__ == "__main__":
    unittest.main()
