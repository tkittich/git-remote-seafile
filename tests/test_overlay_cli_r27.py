"""Round 27 (Gemini, DeepSeek): the CLI findings that were bugs, each with the stub run that showed it.  Run with ``unittest``, not pytest."""

from __future__ import annotations

import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

from git_remote_seafile.blob import overlay_cli, overlay_session, sfblob  # noqa: E402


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


class TheDispatcher(_Cli):
    def test_gc_is_found_behind_the_flags_zero_eleven_allows_before_it(self):
        for args in (["gc"], ["--store", "seafile://l/f", "gc"], ["-q", "--json", "gc"], ["--jobs", "2", "gc", "--apply"]):
            self.assertEqual(sfblob._first_word(args), "gc", args)
        self.assertEqual(sfblob._first_word(["--store", "gc", "put", "x"]), "put", "a value is not a command")
        self.assertIsNone(sfblob._first_word(["--json"]))


class TheStatusAndRepair(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)

    def test_an_empty_store_is_not_told_it_is_not_an_overlay_store(self):
        self.ok("config", "housekeeping", "auto")
        code, out, err = self.sf("status")
        self.assertEqual(code, 0)
        self.assertNotIn("not an overlay store", out + err)

    def test_an_unchanged_put_runs_the_housekeeper_too(self):
        """Round 27 (Gemini C8): a cron that puts an unchanged folder every night never ran it."""
        self.stub.clock += 2
        self.ok("config", "housekeeping", "auto")
        self.stub.faults["keep_days"] = -1
        self.ok("config", "wait", "2h")
        self.write("a.txt")
        self.write("b.txt", b"kept")
        self.ok("put", "a.txt", "b.txt")
        self.ok("delete", "a.txt", "--yes")
        self.stub.clock += 2 * 86400
        out = self.ok("put", "b.txt")
        self.assertIn("already there", out)
        self.assertIn("housekeeping (auto)", out)

    def test_a_read_only_share_is_refused_by_repair_even_as_a_dry_run(self):
        self.write("a.txt")
        self.ok("put", "a.txt")
        self.stub.files[self.rid][f"{self.store.root}/layers/0/not-a-record"] = b"x"

        def answer(path: str):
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
        self.assertTrue("read-only" in err or "nothing to repair" in out, (out, err))

    def test_a_dry_run_forgets_nothing(self):
        self.machine.cache_dir = self.work / "meta"
        self.write("a.txt")
        self.ok("put", "a.txt")
        out = self.ok("status", "--accept-revert", "--dry-run", "--yes")
        self.assertTrue("would forget" in out or "nothing to forget" in out, out)


class TheReplacedVersion(_Cli):
    def test_a_put_that_replaces_same_size_same_time_other_bytes_still_names_who_wrote_it(self):
        """Round 27 (Gemini 6.1, the sibling of A1): size and modification time agreed, the bytes did not, and the warning was skipped."""
        self.ok("init", ADDRESS)
        a = self.write("a.txt", b"alpha")
        self.ok("put", "a.txt")
        stamp = a.stat().st_mtime_ns
        a.write_bytes(b"omega")                                                     # the same five bytes long
        os.utime(a, ns=(stamp, stamp))
        real_modifier, real_me = overlay_cli._modifier_of, overlay_cli._me
        overlay_cli._modifier_of = lambda store, layer: ("bob@x.invalid", "Bob", 1)         # type: ignore[assignment]
        overlay_cli._me = lambda store: "alice@x.invalid"                                    # type: ignore[assignment]
        try:
            code, _o, err = self.sf("put", "a.txt")
        finally:
            overlay_cli._modifier_of, overlay_cli._me = real_modifier, real_me      # type: ignore[assignment]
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
    def test_report_only_says_what_is_due_and_how_to_free_it(self):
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
        self.assertIn("due to free now: 1 object (5 bytes): housekeeping is report-only, so they stay", out)
        self.assertIn("sfblob config housekeeping auto", out)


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
            total += int(out.split("verified ")[1].split(" object")[0])
        self.assertEqual(total, 12, "three parts of three cover the twelve objects, each once")
        for bad in ("0/3", "4/3", "x", "3"):
            code, out, err = self.sf("status", "--verify", "--subset", bad)
            self.assertEqual(code, 1, bad)
            self.assertIn("K/N", out + err)
        code, out, err = self.sf("status", "--subset", "1/3")
        self.assertEqual(code, 1)
