"""Round 32 (batch A): what a put says, reads and asks again; the batch behind a body limit; the hash cache's edges.  Run with ``unittest``."""

from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import time
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402
from git_remote_seafile.blob import batch_put, hashcache, progress, transfer  # noqa: E402
from git_remote_seafile.blob import cli_read, overlay_put  # noqa: E402
from git_remote_seafile.snapshot import payload_manifest  # noqa: E402


class _Many(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        for i in range(30):
            self.write(f"d/f{i:02}.txt", f"file {i}".encode() * (50 if i else 1))


class TheBodyLimit(_Many):
    def test_a_413_halves_the_request_and_the_batch_goes_on(self):
        self.stub.faults["batch_post_max_bytes"] = 4000
        with unittest.mock.patch.object(batch_put, "POST_FLOOR", 500):
            code, out, err = self.sf("put", "d")
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("could not be sent in batches", out + err)

    def test_a_batch_that_does_not_work_is_said(self):
        self.stub.faults["batch_upload"] = 500
        code, out, err = self.sf("put", "d")
        self.assertEqual(code, 0, out + err)
        self.assertIn("could not be sent in batches", err)

    def test_a_move_the_server_refuses_is_said_with_its_reason(self):
        from git_remote_seafile.client import SeafileAPIError, SeafileClient

        def refused(*args, **kwargs):
            raise SeafileAPIError("HTTP 500 the move was refused")

        with unittest.mock.patch.object(SeafileClient, "move_entries", refused):
            code, out, err = self.sf("put", "d")
        self.assertIn("could not be sent in batches (HTTP 500 the move was refused)", err)


class TheRepeatPut(_Many):
    def test_one_changed_file_does_not_read_the_others_twice_or_ask_much(self):
        self.ok("put", "d")
        self.write("d/f01.txt", b"changed")
        mark, seen = len(self.stub.log), []
        real = cli_read._sha256
        with unittest.mock.patch.object(cli_read, "_sha256", lambda p: seen.append(p) or real(p)):
            self.ok("put", "d")
        self.assertEqual(seen, [], "the command read a file it already had the hash of")
        self.assertLess(len(self.stub.log) - mark, 90)          # 30 files: one listing a fan-out folder is the most of it (round 32, both reviewers)


class WhatIsSaid(_Many):
    def test_a_repeat_put_says_how_much_was_new(self):
        self.ok("put", "d")
        self.write("d/f01.txt", b"changed")
        self.assertIn("(7 bytes new)", self.ok("put", "d"))


class TheUndoReadsThroughAWitness(_Many):
    def test_what_is_back_is_judged_by_a_read_that_shows_the_undo(self):
        from git_remote_seafile.blob import overlay_ops
        self.ok("put", "d")
        self.ok("delete", "d/f01.txt", "--yes")
        real, asked = overlay_ops.proved_read, []

        def watched(writer, *a, **k):
            asked.append(k.get("witnesses"))
            return real(writer, *a, **k)

        with unittest.mock.patch.object(overlay_ops, "proved_read", watched):
            self.ok("undo", "d/f01.txt")
        self.assertTrue(asked and asked[-1], asked)


class TheInterrupt(_Many):
    def test_ctrl_c_is_a_sentence_not_a_traceback(self):
        from git_remote_seafile.blob import overlay_put

        def interrupt(*a, **k):
            raise KeyboardInterrupt

        with unittest.mock.patch.object(overlay_put.OverlayWriter, "put", interrupt):
            code, out, err = self.sf("put", "d")
        self.assertEqual(code, 130, out + err)
        self.assertIn("interrupted", err)


class TheHeartbeat(unittest.TestCase):
    def test_it_says_the_newest_step_and_nothing_for_a_short_command(self):
        said: "list[str]" = []
        with progress.Heartbeat(said.append) as beat:
            beat.set("reading 2 files")
        self.assertEqual(said, [])
        with unittest.mock.patch.object(progress, "FIRST", 0.05), progress.Heartbeat(said.append) as beat:
            beat.set("storing 2 files")
            time.sleep(0.3)
        self.assertTrue(said and said[0].startswith("put: storing 2 files"), said)


class TheSwitches(unittest.TestCase):
    def test_zero_and_false_are_not_set(self):
        for value, on in (("", False), ("0", False), ("false", False), ("No", False), ("1", True), ("yes", True)):
            with unittest.mock.patch.dict(os.environ, {"SFBLOB_NO_BATCH": value}):
                self.assertEqual(transfer.switched_off("SFBLOB_NO_BATCH"), on, value)


class TheHashCache(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        self.cache = self.dir / "c" / hashcache.CACHE_NAME

    def plain(self, path):
        return overlay_put.sha256_file(path)

    def test_past_the_cap_the_files_in_hand_are_still_kept(self):
        files = []
        for i in range(3):
            files.append(self.dir / f"f{i}")
            files[-1].write_bytes(b"x" * i)
        with unittest.mock.patch.object(hashcache, "ENTRIES_MAX", 2):
            hashcache.hasher(self.cache, False, self.plain)(files[:2])
            hashcache.hasher(self.cache, False, self.plain)(files[2:])
            self.assertEqual([k.endswith("/f2") for k in hashcache._load(self.cache)], [True])

    def test_a_file_swapped_while_it_is_hashed_is_not_cached(self):
        path = self.dir / "f"
        path.write_bytes(b"aaaa")
        real = payload_manifest.build_manifest

        def swapped(*a, **k):
            out = real(*a, **k)
            old = path.stat()
            other = self.dir / "other"
            other.write_bytes(b"bbbb")
            os.utime(other, ns=(old.st_atime_ns, old.st_mtime_ns))
            os.replace(other, path)
            return out

        with unittest.mock.patch.object(payload_manifest, "build_manifest", swapped):
            hashcache.hasher(self.cache, False, self.plain)([path])
        self.assertEqual(hashcache._load(self.cache), {})

    @unittest.skipUnless(os.name == "nt", "the long form of a share is a Windows path")
    def test_the_long_form_of_a_share_is_a_network_path(self):
        self.assertTrue(payload_manifest._is_network_fs(pathlib.Path("\\\\?\\UNC\\server\\share\\dir")))


if __name__ == "__main__":
    unittest.main()
