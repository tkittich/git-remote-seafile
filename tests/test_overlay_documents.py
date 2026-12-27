"""What each ``sfblob`` command answers a script: one JSON document that says what was done, for the dry run too.  The commands' words are read elsewhere; a document nobody read could go missing unseen."""

from __future__ import annotations

import json
import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

from git_remote_seafile.blob import cli_read  # noqa: E402
from git_remote_seafile.blob.names import NamesError  # noqa: E402
from git_remote_seafile.blob.store import StoreTransportError  # noqa: E402


class EveryCommandAnswersADocument(_Cli):
    def doc(self, *argv: str) -> "dict":
        code, out, err = self.sf(*argv, "--json")
        self.assertEqual((code, err), (0, ""), (argv, out))
        said = json.loads(out)          # one document and nothing beside it
        self.assertIs(said["ok"], True, argv)
        return said

    def test_each_says_what_was_done_and_a_dry_run_that_nothing_was(self):
        a = self.write("d/a.txt", b"alpha")
        mtime = a.stat().st_mtime_ns
        folder = str(pathlib.Path(self.machine.realpath(str(self.work / "elsewhere"))))
        steps: "list[tuple[tuple[str, ...], dict]]" = [
            (("init", ADDRESS), {"store": "lib"}),
            (("put", "d", "--dry-run"), {"store": "lib", "files": 1, "dry_run": True}),
            (("put", "d"), {"store": "lib", "files": 1, "bytes": 5}),
            (("put", "d"), {"store": "lib", "files": 1, "bytes": 5, "already_there": True, "layer": None}),
            (("ls",), {"store": "lib", "entries": ["d"]}),
            (("ls", "d/a.txt", "--long"), {"entries": ["d/a.txt"]}),
            (("get", "d", "--dry-run", "-o", folder), {"restored": 0, "failed": 0}),
            (("get", "d", "-o", folder), {"restored": 1, "already_there": 0, "failed": 0, "bytes": 5}),
            (("get", "d", "-o", folder), {"restored": 0, "already_there": 1, "failed": 0}),
            (("config", "wait"), {"store": "lib", "name": "wait", "set": False}),
            (("config", "wait", "2w", "--dry-run"), {"name": "wait", "value": 14 * 86400, "dry_run": True}),
            (("config", "wait"), {"name": "wait", "set": False}),
            (("config", "wait", "2w"), {"store": "lib", "name": "wait", "value": 14 * 86400}),
            (("config", "wait"), {"name": "wait", "value": 14 * 86400, "set": True}),
            (("root", "work", folder, "--dry-run"), {"root": "work", "folder": folder, "dry_run": True}),
            (("root", "work", folder), {"root": "work", "folder": folder, "dry_run": False}),
            (("root", "work", "--remove", "--dry-run"), {"root": "work", "removed": False, "dry_run": True}),
            (("root", "work", "--remove"), {"root": "work", "removed": True}),
            (("delete", "d", "--dry-run"), {"store": "lib", "paths": ["d"], "dry_run": True}),
            (("ls",), {"entries": ["d"]}),
            (("delete", "d", "--yes"), {"store": "lib"}),
            (("ls",), {"entries": []}),
            (("undo", "d", "--dry-run"), {"store": "lib", "dry_run": True}),
            (("ls",), {"entries": []}),
            (("undo", "d"), {"store": "lib"}),
            (("ls",), {"entries": ["d"]}),
            (("free",), {"store": "lib", "objects": 0, "bytes": 0, "stopped": "nothing is due"}),
            (("init", "--remove", "--store", "lib", "--dry-run"), {"store": "lib", "removed": False, "dry_run": True}),
            (("init", "--remove", "--store", "lib"), {"store": "lib", "address": ADDRESS, "removed": True}),
            (("status",), {"stores": [], "roots": {}}),
        ]
        for argv, want in steps:
            with self.subTest(argv):
                said = self.doc(*argv)
                self.assertEqual({k: said.get(k, "nothing said") for k in want}, want)
        self.assertEqual((pathlib.Path(folder) / "d" / "a.txt").stat().st_mtime_ns // 1000, mtime // 1000)

    def test_a_get_lists_every_file_it_counts_as_not_restored(self):
        """W567: a folder in the way, a name this system cannot hold, and the file the connection broke on were counted and not listed."""
        self.write("d/a.txt", b"alpha")
        self.write("d/b.txt", b"beta")
        self.write("d/c.txt", b"gamma")
        (self.home / "d" / "empty").mkdir()
        self.doc("init", ADDRESS)
        self.doc("put", "d")
        real_place, real_fetch = cli_read._destination, cli_read._fetch

        def place(m, entry, tgt, args, stored, *rest):
            if stored in ("d/b.txt", "d/empty"):
                raise NamesError(f"{stored} cannot be a name here")
            return real_place(m, entry, tgt, args, stored, *rest)

        def fetch(store, p, stored, *rest, **k):
            if stored == "d/c.txt":
                raise StoreTransportError("the connection dropped")
            return real_fetch(store, p, stored, *rest, **k)

        for broken in (False, True):
            with self.subTest(broken=broken):
                out = self.work / f"out-{broken}"
                (out / "d" / "a.txt").mkdir(parents=True)          # a folder where the file goes
                with patch.object(cli_read, "_destination", place), patch.object(cli_read, "_fetch", fetch if broken else real_fetch):
                    code, said, _err = self.sf("get", "d", "-o", str(out), "--overwrite", "--json")
                doc = json.loads(said)
                status = {f["path"]: f["status"] for f in doc["files"]}
                want = {"d/a.txt": "failed", "d/b.txt": "failed", "d/c.txt": "failed"} if broken else {"d/a.txt": "failed", "d/b.txt": "failed", "d/c.txt": "restored", "d/empty/": "failed"}
                self.assertEqual((code, doc["ok"], status), (3 if broken else 4, False, want))
                self.assertEqual(doc["failed"], sum(s != "restored" for s in status.values()))

    def test_the_lists_a_script_reads_hold_what_is_there(self):
        self.write("d/a.txt", b"alpha")
        self.doc("init", ADDRESS)
        self.doc("put", "d")
        every = self.doc("config")["settings"]
        self.assertEqual(set(every["wait"]), {"value", "set"})
        self.assertEqual(self.doc("ls", "/")["entries"], ["d"])
        self.assertEqual(self.doc("ls", "a.tx")["matched"], ["d/a.txt"])
        [gone] = self.doc("delete", "d", "--yes")["deleted"]
        self.assertEqual((gone["target"], gone["hidden"], gone["proved"]), ("d", True, True))
        [row] = self.doc("ls", "--deleted")["deleted"]
        self.assertEqual((row["target"], row["id"]), ("d", gone["record"]))
        self.assertGreater(row["undo_until"], row["deleted"])
        self.assertEqual(self.doc("undo", "d", "--dry-run")["records"], [gone["record"]])
        [back] = self.doc("undo", "d")["undone"]
        self.assertEqual((back["target"], back["back"], back["late"]), ("d", ["d/a.txt"], False))
        self.assertEqual(set(self.doc("status", "--paths")["paths"]), {"config", "cache", "objects", "credentials"})
        self.machine.libraries = lambda: ["one", "two"]
        self.assertEqual(self.doc("init")["libraries"], ["one", "two"])


if __name__ == "__main__":
    unittest.main()
