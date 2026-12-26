"""Round 27 (Gemini, DeepSeek): the CLI findings that were bugs, each with the stub run that showed it.  Run with ``unittest``, not pytest."""

from __future__ import annotations

import hashlib
import os
import pathlib
import sys
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

from git_remote_seafile.blob import overlay_cli, overlay_session  # noqa: E402
from git_remote_seafile.blob import cli_common, cli_put  # noqa: E402
from git_remote_seafile.blob import overlay as ov, overlay_hk as hk_mod  # noqa: E402


class TheInit(_Cli):
    def test_store_names_the_store_and_a_taken_name_is_refused(self):
        self.ok("init", ADDRESS, "--store", "mine")
        self.assertEqual(list(overlay_session.load_config(self.machine)["stores"]), ["mine"])
        code, _o, err = self.sf("init", "seafile://lib/other", "--store", "mine")
        self.assertEqual(code, 1)
        self.assertIn("a store called 'mine' is already set up", err)

    def test_a_dry_run_writes_nothing(self):
        out = self.ok("init", ADDRESS, "--dry-run")
        self.assertIn("would be set up here", out)
        self.assertEqual(overlay_session.load_config(self.machine)["stores"], {})


class TheStatusAndRepair(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)

    def test_an_empty_store_is_not_told_it_is_not_an_overlay_store(self):
        code, out, err = self.sf("status")
        self.assertEqual(code, 0)
        self.assertNotIn("not an overlay store", out + err)

    def test_a_read_only_share_is_refused_by_repair_even_as_a_dry_run(self):
        self.write("a.txt")
        self.ok("put", "a.txt")
        self.stub.files[self.rid][f"{self.store.root}/layers/0/0000000001-{'a' * 64}"] = b"x"      # a v1 name with no valid body: ours, so repair reaches its write check (round 28: with a name that is not ours it answered "nothing to repair" first and the test passed for the wrong reason)

        def answer(path: str, **_kw):
            if path.startswith("/api2/server-info"):
                return {"features": []}
            if path.startswith("/api/v2.1/repos/"):
                return {"owner_email": "ci@grs.invalid", "permission": "r"}
            if path.startswith("/api2/repos/"):
                return {"owner": "share", "permission": "r"}
            return None

        self.store.client._json_or_none = answer                                    # type: ignore[method-assign]
        code, out, err = self.sf("status", "--repair", "--dry-run")
        self.assertNotIn("would delete", out)
        self.assertIn("read-only", err)

    def test_a_dry_run_forgets_nothing(self):
        self.machine.cache_dir = self.work / "meta"
        self.write("a.txt")
        self.ok("put", "a.txt")
        out = self.ok("status", "--accept-revert", "--dry-run", "--yes")
        self.assertTrue("would forget" in out or "nothing to forget" in out, out)


class NothingStuckIsCalledDone(_Cli):
    """The silent-failure scan of 2026-12-14, the rows still open on 2026-12-26."""

    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)

    def test_free_that_doubts_its_own_keep_set_does_not_exit_0(self):
        self.write("a.txt")
        self.ok("put", "a.txt")
        with patch.object(ov.Store, "candidates_in_use", lambda _self, *a: ["ab" * 32]):
            code, out, err = self.sf("free")
        self.assertEqual(code, 1, out + err)
        self.assertNotIn("nothing is due", out.splitlines()[-1])

    def test_free_that_left_an_object_set_aside_does_not_exit_0(self):
        real = hk_mod.Housekeeper.free

        def free(hk):
            report = real(hk)
            report.unrescued = ["cd" * 32]
            return report

        with patch.object(hk_mod.Housekeeper, "free", free):
            code, out, err = self.sf("free")
        self.assertEqual(code, 1, out + err)
        self.assertIn("could not be brought back", out.splitlines()[-1])

    def test_free_does_not_fail_over_an_object_that_is_back_by_the_end(self):
        self.write("a.txt", b"alpha")
        self.ok("put", "a.txt")
        real, h = hk_mod.Housekeeper.free, hashlib.sha256(b"alpha").hexdigest()

        def free(hk):
            report = real(hk)
            report.unrescued = [h]          # stuck in this run; the object is under its name when ``free`` ends
            return report

        with patch.object(hk_mod.Housekeeper, "free", free):
            code, out, err = self.sf("free")
        self.assertEqual(code, 0, out + err)

    def test_a_deep_verify_reads_an_object_whose_hash_another_files_name_holds(self):
        y = hashlib.sha256(b"y" * 100).hexdigest()
        other = f"0-{y[:12]}.bin"          # listed before y.bin in no particular order: its problem line holds y's prefix
        self.write("y.bin", b"y" * 100)
        self.write(other, b"x" * 50)
        self.ok("put", "y.bin", other)
        files = self.stub.files[self.rid]
        x = hashlib.sha256(b"x" * 50).hexdigest()
        files[f"{self.store.root}/blobs/{x[:2]}/{x}"] = b"x" * 49          # a size problem for the file whose name holds the prefix
        files[f"{self.store.root}/blobs/{y[:2]}/{y}"] = b"z" * 100          # y: the right size, the wrong bytes
        self.stub.listing_cache.clear()
        code, out, err = self.sf("status", "--verify", "--deep")
        self.assertEqual(code, 1, out + err)
        self.assertIn("does not read back right", out + err)


class TheReplacedVersion(_Cli):
    def test_a_put_that_replaces_same_size_same_time_other_bytes_still_names_who_wrote_it(self):
        """Round 27 (Gemini 6.1, the sibling of A1): size and modification time agreed, the bytes did not, and the warning was skipped."""
        self.ok("init", ADDRESS)
        a = self.write("a.txt", b"alpha")
        self.ok("put", "a.txt")
        stamp = a.stat().st_mtime_ns
        a.write_bytes(b"omega")                                                     # the same five bytes long
        os.utime(a, ns=(stamp, stamp))
        real_modifier, real_me = cli_common._modifier_of, cli_common._me
        cli_common._modifier_of = cli_put._modifier_of = lambda store, layer: ("bob@x.invalid", "Bob", 1)         # type: ignore[assignment]
        cli_common._me = cli_put._me = lambda store: "alice@x.invalid"                                    # type: ignore[assignment]
        try:
            code, _o, err = self.sf("put", "a.txt")
        finally:
            cli_common._modifier_of, cli_common._me = real_modifier, real_me
            cli_put._me, cli_put._modifier_of = real_me, real_modifier      # type: ignore[assignment]
        self.assertEqual(code, 0, err)
        self.assertIn("written by Bob", err)


class TheLsOfAnUnknownName(_Cli):
    def test_the_hint_does_not_repeat_the_command_that_failed(self):
        self.ok("init", ADDRESS)
        self.write("a.txt", b"hello")
        self.ok("put", "a.txt")
        code, out, err = self.sf("ls", "nothing-here")
        self.assertEqual(code, 1)
        self.assertNotIn("sfblob ls nothing-here", out + err)
        self.assertIn("`sfblob ls` lists what is stored", out + err)


class TheDueLine(_Cli):
    def test_status_says_what_is_due_and_how_to_free_it(self):
        """Round 27 (Gemini Cut 2 #4, Opus 5a): the guide's rollout ("read what ``status`` says is due") had nothing to read."""
        self.ok("init", ADDRESS)
        self.stub.faults["keep_days"] = -1
        self.ok("config", "wait", "2h")
        self.write("a.txt", b"hello")
        self.ok("put", "a.txt")
        self.ok("delete", "a.txt", "--yes")
        self.assertNotIn("due to free", self.ok("status"), "inside the wait: nothing is due")
        self.stub.clock += 2 * 86400
        out = self.ok("status")
        self.assertIn("due to free now: 1 object (5 bytes): `sfblob free` frees them", out)


class TheJsonContract(_Cli):
    def test_ok_is_false_whenever_the_exit_code_is_not_zero(self):
        """Round 27 (Gemini Cut 2 #5): a script that checks ``.ok`` must not read a failed verify or a partial get as success."""
        import json
        self.ok("init", ADDRESS)
        self.write("a.txt", b"hello")
        code, out, _e = self.sf("put", "a.txt", "--json")
        self.assertEqual((code, json.loads(out)["ok"]), (0, True))
        self.stub.files[self.rid][f"{self.store.root}/layers/0/not-a-record"] = b"x"            # an unreadable record: status exits 1
        code, out, _e = self.sf("status", "--json")
        self.assertEqual(code, 1)
        self.assertIs(json.loads(out)["ok"], False)


class TheVerifySubset(_Cli):
    def test_the_parts_of_a_verify_cover_every_object_once_and_a_bad_part_is_refused(self):
        self.ok("init", ADDRESS)
        for i in range(12):
            self.write(f"f{i}.txt", f"file number {i}".encode())
        self.ok("put", ".")
        total = 0
        for k in range(1, 4):
            out = self.ok("status", "--verify", "--subset", f"{k}/3")
            self.assertIn(f"(part {k} of 3)", out)
            total += int(out.split("checked ")[1].split(" object")[0])
        self.assertEqual(total, 12, "three parts of three cover the twelve objects, each once")
        for bad in ("0/3", "4/3", "x", "3"):
            code, out, err = self.sf("status", "--verify", "--subset", bad)
            self.assertEqual(code, 1, bad)
            self.assertIn("K/N", out + err)
        code, out, err = self.sf("status", "--subset", "1/3")
        self.assertEqual(code, 1)


class TheRound28Cli(_Cli):
    def test_status_stops_saying_due_once_free_has_freed_the_object(self):
        """Round 28 (Gemini 4.3): the records say an object is due for ever; only what is still listed under its own name is."""
        self.ok("init", ADDRESS)
        self.stub.faults["keep_days"] = -1
        self.ok("config", "wait", "2h")
        self.write("a.txt", b"hello")
        self.ok("put", "a.txt")
        self.ok("delete", "a.txt", "--yes")
        self.stub.clock += 2 * 86400
        self.ok("free")
        self.assertNotIn("due to free", self.ok("status"))

    def test_a_non_owners_delete_does_not_promise_a_date(self):
        """Round 28 (DeepSeek R28-3): the history length is unknown to that account, so no run ever frees from it."""
        self.ok("init", ADDRESS)
        self.write("a.txt", b"hello")
        self.ok("put", "a.txt")
        self.store.client.get_history_limit = lambda repo: None           # type: ignore[method-assign]
        out = self.ok("delete", "a.txt", "--yes")
        self.assertIn("the bytes cannot be freed from this account yet", out)
        self.assertNotIn("space may come back from", out)

    def test_root_remove_dry_run_changes_nothing(self):
        self.write("work/x.txt", b"x")
        self.ok("root", "work", str(self.home / "work"))
        out = self.ok("root", "work", "--remove", "--dry-run")
        self.assertIn("would forget", out)
        self.assertIn("work", self.machine.roots.load())

    def test_status_paths_shows_the_object_cache_that_sfblob_cache_moves(self):
        import os
        old = os.environ.get("SFBLOB_CACHE")
        os.environ["SFBLOB_CACHE"] = str(self.work / "objects-here")
        self.addCleanup(lambda: os.environ.pop("SFBLOB_CACHE") if old is None else os.environ.__setitem__("SFBLOB_CACHE", old))
        out = self.ok("status", "--paths")
        self.assertIn("objects-here", out)

    def test_the_same_note_is_said_once(self):
        import io as _io
        err = _io.StringIO()
        p = overlay_cli.Printer(False, _io.StringIO(), err)
        p.note("Note: same")
        p.note("Note: same")
        p.note("Note: other")
        self.assertEqual(err.getvalue(), "Note: same\nNote: other\n")


class TheFreeVerb(_Cli):
    def _deleted_folder(self, n: int) -> None:
        self.ok("init", ADDRESS)
        self.stub.faults["keep_days"] = -1
        self.ok("config", "wait", "2h")
        for i in range(n):
            self.write(f"big/f{i}.txt", f"file {i}".encode())
        self.ok("put", "big")
        self.ok("delete", "big", "--yes")
        self.stub.clock += 2 * 86400

    def _with_a_limit(self, n: int):
        from git_remote_seafile.blob import overlay_gc as gc
        real = gc.BATCH_OBJECTS
        gc.BATCH_OBJECTS = n
        self.addCleanup(setattr, gc, "BATCH_OBJECTS", real)

    def test_free_runs_housekeeping_until_nothing_is_due(self):
        self._deleted_folder(30)
        self._with_a_limit(10)
        code, out, err = self.sf("free")
        self.assertEqual(code, 0, out + err)
        self.assertIn("run 1: freed 10 objects", out)
        self.assertIn("freed 30 objects", out.splitlines()[-1])
        self.assertIn("nothing is due", out.splitlines()[-1])
        self.assertNotIn("due to free", self.ok("status"))

    def test_free_whose_every_delete_is_refused_stops_and_does_not_exit_0(self):
        """Round 12, F1: re-adopting its own leftovers counted as progress, so the loop ran to --max-time and exited 0 with nothing freed."""
        from unittest.mock import patch
        from git_remote_seafile.client import SeafileAPIError, SeafileClient
        self._deleted_folder(5)

        def refuse(self_, repo_id, parent, names):
            raise SeafileAPIError("HTTP 403 Forbidden: permission denied (injected)")

        with patch.object(SeafileClient, "batch_delete_files", refuse):
            code, out, err = self.sf("free", "--max-time", "1h")
        runs = [line for line in out.splitlines() if line.startswith("run ")]
        self.assertLess(len(runs), 6, out)
        self.assertEqual(code, 1, out + err)
        self.assertIn("freed 0 objects", out.splitlines()[-1])

    def test_free_that_made_progress_and_hit_its_time_with_a_delete_refused_does_not_exit_0(self):
        """Round 12, P5-14 (F1 survived): a run that freed something, was refused for the rest and then reached ``--max-time`` exited 0."""
        from unittest.mock import patch
        from git_remote_seafile.blob import overlay_hk as hk_mod
        from git_remote_seafile.client import SeafileAPIError, SeafileClient
        self._deleted_folder(5)
        real_delete = SeafileClient.batch_delete_files
        real_report = hk_mod.Housekeeper.free
        calls: list[int] = []

        def first_goes_the_rest_is_refused(self_, repo_id, parent, names):
            calls.append(1)
            if len(calls) == 1:
                return real_delete(self_, repo_id, parent, names)
            raise SeafileAPIError("HTTP 403 Forbidden: permission denied (injected)")

        def slow_report(hk):
            out = real_report(hk)
            self.stub.clock += 3700                                     # a run "took" more than the hour the limit allows
            return out

        with patch.object(SeafileClient, "batch_delete_files", first_goes_the_rest_is_refused), patch.object(hk_mod.Housekeeper, "free", slow_report):
            code, out, err = self.sf("free", "--max-time", "1h")
        if len(calls) < 2:
            self.skipTest("this fixture frees everything in one delete: no refusal to meet")
        self.assertEqual(code, 1, out + err)

    def test_free_with_json_and_a_max_time_that_is_already_over_stops_after_one_run(self):
        import json
        self._deleted_folder(30)
        self._with_a_limit(10)
        from git_remote_seafile.blob import overlay_hk as hk_mod
        real_report = hk_mod.Housekeeper.free

        def slow_report(hk):
            out = real_report(hk)
            self.stub.clock += 3700                                     # a run "took" more than the hour the limit allows
            return out
        hk_mod.Housekeeper.free = slow_report                          # type: ignore[method-assign]
        self.addCleanup(setattr, hk_mod.Housekeeper, "free", real_report)
        code, out, err = self.sf("free", "--max-time", "1h", "--json")
        doc = json.loads(out)
        self.assertEqual(len(doc["runs"]), 1)
        self.assertIn("--max-time", doc["stopped"])
        self.assertEqual(code, 0)
