"""The last commands of the batch: ``--at``, ``ls --long``/``--history``, ``init`` with no address, "already there", the put warnings.  Run with ``unittest``."""

from __future__ import annotations

import hashlib
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

from git_remote_seafile.blob import overlay_cli  # noqa: E402
from git_remote_seafile.blob import cli_common, cli_put  # noqa: E402
from git_remote_seafile.blob import overlay_session


class TheReadings(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        self.write("a.txt", b"one")
        self.ok("put", "a.txt")
        self.first = self.writer.read_store().layers[0].id
        self.write("a.txt", b"two two")
        self.ok("put", "a.txt")

    def test_ls_at_a_layer_id_shows_the_older_version(self):
        out = self.ok("ls", "a.txt", "--at", self.first[:8])
        self.assertIn("3 bytes", out)
        self.assertIn("7 bytes", self.ok("ls", "a.txt"))

    def test_a_bad_at_is_a_refusal_with_the_forms(self):
        code, _o, err = self.sf("ls", "--at", "yesterday-ish")
        self.assertEqual(code, 1)
        self.assertIn("an age is 30d", err)

    def test_ls_long_shows_time_and_what_deleting_frees(self):
        out = self.ok("ls", "a.txt", "--long")
        self.assertIn("deleting it frees", out)

    def test_history_lists_both_layers_newest_first(self):
        out = self.ok("ls", "--history", "a.txt")
        rows = [ln for ln in out.splitlines() if "file" in ln and "," in ln]
        self.assertEqual(len(rows), 2)
        self.assertTrue(rows[1].startswith(self.first[:12]))

    def test_get_takes_at(self):
        (self.home / "a.txt").unlink()
        self.ok("get", "a.txt", "--at", self.first[:8])
        self.assertEqual((self.home / "a.txt").read_bytes(), b"one")


class TheRepeats(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)

    def test_a_repeated_put_is_already_there_and_writes_no_layer(self):
        self.write("a.txt", b"one")
        self.ok("put", "a.txt")
        n = len(self.writer.read_store().layers)
        out = self.ok("put", "a.txt")
        self.assertIn("already there", out)
        self.assertEqual(len(self.writer.read_store().layers), n)

    def test_a_put_whose_object_is_gone_from_the_server_stores_it_again(self):
        """It said "already there" from the names alone, and a person deletes the local copy after that."""
        self.write("a.txt", b"one")
        self.ok("put", "a.txt")
        sha = hashlib.sha256(b"one").hexdigest()
        gone = [k for k in self.stub.files[self.rid] if k.endswith("/" + sha)]
        self.assertEqual(len(gone), 1)
        del self.stub.files[self.rid][gone[0]]
        out = self.ok("put", "a.txt")
        self.assertNotIn("already there", out)
        self.assertEqual(self.stub.files[self.rid][gone[0]], b"one")

    def test_same_size_and_time_but_different_bytes_is_not_already_there(self):
        import os
        f = self.write("a.txt", b"AAAA")
        os.utime(f, ns=(1_700_000_000 * 10**9, 1_700_000_000 * 10**9))
        self.ok("put", "a.txt")
        f.write_bytes(b"BBBB")
        os.utime(f, ns=(1_700_000_000 * 10**9, 1_700_000_000 * 10**9))
        out = self.ok("put", "a.txt")
        self.assertNotIn("already there", out)
        (self.home / "a.txt").unlink()
        self.ok("get", "a.txt")
        self.assertEqual((self.home / "a.txt").read_bytes(), b"BBBB")

    def test_a_folder_put_that_hides_most_of_the_folder_warns(self):
        for i in range(4):
            self.write(f"d/f{i}.txt", b"x" * (i + 1))
        self.ok("put", "d")
        for i in range(1, 4):
            (self.home / "d" / f"f{i}.txt").unlink()
        code, _o, err = self.sf("put", "d")
        self.assertEqual(code, 0, err)
        self.assertIn("this put hides 3 of 4", err)

    def test_init_with_no_address_lists_the_libraries(self):
        m = overlay_cli.Machine(home=self.home, config_dir=self.home / "cfg", cache_dir=self.home / "c", libraries=lambda: ["Alpha", "Beta"])
        code, out, _e = self.sf("init", machine=m)
        self.assertEqual(code, 0)
        self.assertIn("Beta", out)
        self.assertIn("sfblob init seafile://LIBRARY/FOLDER", out)


class TheOpener(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)

    def test_a_put_of_many_replaced_files_asks_the_server_once_per_layer_not_once_per_path(self):
        for i in range(30):
            self.write(f"d/f{i}.txt", b"one")
        self.ok("put", "d")
        for i in range(30):
            self.write(f"d/f{i}.txt", b"changed!")
        calls: "list[str]" = []
        real = self.store._listing

        def counting(path, **k):
            calls.append(path)
            return real(path, **k)

        self.store._listing = counting                                              # type: ignore[method-assign]
        real_me = cli_common._me
        cli_common._me = cli_put._me = lambda store: "bob@auth.local"
        try:
            code, _o, err = self.sf("put", "d")
        finally:
            cli_common._me = cli_put._me = real_me
            self.store._listing = real                                              # type: ignore[method-assign]
        self.assertEqual(code, 0, err)
        self.assertLess(sum(1 for c in calls if "/layers" in c), 6, calls)

    def test_a_department_library_is_not_mine_and_is_called_by_its_name(self):
        def answer(path: str, **_kw):
            if path.startswith("/api2/server-info"):
                return {"features": []}
            if path.startswith("/api/v2.1/repos/"):
                return {"owner_email": "7@seafile_group", "owner_name": "Research", "permission": "rw"}
            if path.startswith("/api2/repos/"):
                return {"owner": "7@seafile_group", "permission": "rw"}
            return []

        self.store.client._json_or_none = answer                                    # type: ignore[method-assign]
        self.store._sfblob_access = None                                            # type: ignore[attr-defined]
        acc = overlay_cli.library_access(self.store)
        self.assertFalse(acc.mine)
        self.assertTrue(acc.group_owned)
        self.assertEqual(acc.owner, "Research")

    def test_a_pro_non_owner_is_told_that_a_listing_may_be_incomplete(self):
        self.write("a.txt")
        self.ok("put", "a.txt")
        self.store.client.hidden_history_risk = lambda repo, noun="refs", **_kw: "this account is not the owner and a folder permission may hide part of it"      # type: ignore[method-assign]
        code, _o, err = self.sf("ls")
        self.assertEqual(code, 0, err)
        self.assertIn("what is listed or restored here may be incomplete", err)
        code, _o, err = self.sf("put", "a.txt", "--dry-run")
        self.assertEqual(code, 1)
        self.assertIn("folder permission", err)

    def test_accept_revert_reaches_the_cache_the_next_put_reads(self):
        self.write("a.txt")
        self.ok("put", "a.txt")
        self.machine.cache_dir = self.work / "meta"
        keys = []
        real = overlay_session.store_key

        def spy(*a):
            keys.append(a)
            return real(*a)

        overlay_session.store_key = spy                                                 # type: ignore[assignment]
        try:
            self.ok("status")
            self.ok("put", "a.txt")
        finally:
            overlay_session.store_key = real                                            # type: ignore[assignment]
        self.assertEqual(len({k[3] for k in keys}), 1, "every verb keys the cache by the same marker id")
        self.assertNotEqual(keys[0][3], "")


class TheDailyHousekeeping(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)

    def runs(self) -> int:
        from git_remote_seafile.blob import runs as runs_mod
        return len(runs_mod.runs(self.store))

    def test_report_only_runs_nothing(self):
        self.write("a.txt")
        self.ok("put", "a.txt")
        self.assertEqual(self.runs(), 0)

    def test_tombstone_mode_runs_once_after_a_put_and_not_again_inside_a_day(self):
        self.ok("config", "housekeeping", "tombstone")
        self.write("a.txt")
        self.ok("put", "a.txt")
        self.assertEqual(self.runs(), 1)
        self.write("b.txt")
        self.ok("put", "b.txt")
        self.assertEqual(self.runs(), 1, "one run a day")

    def test_it_runs_again_once_a_day_has_passed_and_that_run_frees_what_came_due(self):
        """The brief's weak spot: only "not again inside a day" was tested.  A day later the next put runs the housekeeper again, and in ``auto`` it frees what a delete left due."""
        self.stub.clock += 2
        self.ok("config", "housekeeping", "auto")
        self.stub.faults["keep_days"] = -1                                          # full history: the guard passes
        self.ok("config", "wait", "2h")
        self.write("a.txt")
        self.ok("put", "a.txt")
        self.ok("delete", "a.txt", "--yes")
        first = self.runs()
        self.write("b.txt")
        self.ok("put", "b.txt")
        self.assertEqual(self.runs(), first, "still the same day: no new run")
        self.stub.clock += 2 * 86400                                                 # the wait and the day pass
        self.write("c.txt")
        self.ok("put", "c.txt")
        self.assertGreater(self.runs(), first, "a day later the next put runs the housekeeper again")
        names = [n for n in self.stub.files.get(self.rid, {}) if "/blobs/" in n]
        self.assertFalse([n for n in names if ".gc-" in n], "and nothing is left as a tombstone")

    def delete_and_walk_away(self) -> str:
        """A person puts and deletes, and does nothing else for days: the run at the end of the delete found nothing due."""
        self.stub.clock += 2
        self.ok("config", "housekeeping", "auto")
        self.stub.faults["keep_days"] = -1
        self.ok("config", "wait", "2h")
        self.write("a.txt")
        self.ok("put", "a.txt")
        self.ok("delete", "a.txt", "--yes")
        self.stub.clock += 2 * 86400                                                 # the wait and the day pass: nobody runs put or delete
        return next(h for h in self.blob_objects())

    def blob_objects(self) -> "list[str]":
        prefix = f"{self.store.root}/blobs/"
        return [k[len(prefix):].split("/", 1)[1] for k in self.stub.files.get(self.rid, {}) if k.startswith(prefix) and "/" in k[len(prefix):] and ".gc-" not in k]

    def test_status_frees_what_came_due_for_a_person_who_deleted_and_walked_away(self):
        self.delete_and_walk_away()
        out = self.ok("status")
        self.assertIn("housekeeping (auto)", out)
        self.assertEqual(self.blob_objects(), [], "the bytes went to the trash from a plain `status`")

    def test_verify_after_the_walk_away_free_does_not_pull_the_object_back_out_of_the_trash(self):
        """Round 27 (Gemini C1): ``status --verify`` kept the deleted object in its keep set (the newest record never moved), reported it gone, and restored it from the trash: ``auto`` undone."""
        self.delete_and_walk_away()
        self.ok("status")
        self.assertEqual(self.blob_objects(), [])
        out = self.ok("status", "--verify")
        self.assertNotIn("PROBLEM", out)
        self.assertEqual(self.blob_objects(), [], "still freed after the verify")

    def test_ls_stays_a_read_only_listing(self):
        """Round 27 (Gemini, DeepSeek): ``ls`` is often scripted and piped; a read command that deletes writes housekeeping lines into the pipe and drops them from ``--json``.  ``status`` carries the walk-away case."""
        self.delete_and_walk_away()
        out = self.ok("ls")
        self.assertNotIn("housekeeping", out)
        self.assertEqual(len(self.blob_objects()), 1)

    def test_a_status_that_checks_or_dry_runs_frees_nothing(self):
        self.delete_and_walk_away()
        self.ok("status", "--verify")
        self.sf("status", "--dry-run")
        self.sf("ls", "--dry-run")
        self.assertEqual(len(self.blob_objects()), 1)

    def test_a_read_only_share_runs_nothing_from_status(self):
        self.delete_and_walk_away()

        def answer(path: str, **_kw):
            if path.startswith("/api2/server-info"):
                return {"features": []}
            if path.startswith("/api/v2.1/repos/"):
                return {"owner_email": "ci@grs.invalid", "permission": "r"}
            if path.startswith("/api2/repos/"):
                return {"owner": "share", "permission": "r"}
            return None

        self.store.client._json_or_none = answer                                    # type: ignore[method-assign]
        code, _o, _e = self.sf("status")
        self.assertEqual(code, 0)
        self.assertEqual(len(self.blob_objects()), 1, "an account that cannot write frees nothing")

    def test_a_status_at_the_same_time_every_day_runs_every_day(self):
        """Round 27 (Opus 2a): the done file is written seconds after a command starts, so "a day since the last run" is a day minus those seconds for a person who looks at the same hour."""
        self.delete_and_walk_away()
        self.ok("status")
        before = self.runs()
        self.stub.clock += 86400 - 60
        self.ok("status")
        self.assertGreater(self.runs(), before, "a day less a minute is a day for the gate")

    def test_without_a_date_header_the_local_clock_is_a_hint_to_try(self):
        """Round 27 (Opus 2b): a server or a proxy that sends no ``Date`` header: the newest record is all the gate has, and the object stayed for 30 days."""
        from git_remote_seafile import client as client_mod
        real = client_mod.SeafileClient.server_time_measured
        client_mod.SeafileClient.server_time_measured = property(lambda self: False)          # type: ignore[assignment,misc]
        self.addCleanup(setattr, client_mod.SeafileClient, "server_time_measured", real)
        self.delete_and_walk_away()
        self.ok("status")
        self.assertEqual(self.blob_objects(), [])

    def test_a_run_listed_in_the_future_does_not_shut_the_gate(self):
        """Round 27 (Opus 2c): a done file stamped ahead (the server's clock was ahead for a while) silenced the gate until that date."""
        self.delete_and_walk_away()
        self.stub.clock += 20 * 86400
        self.ok("status")                                                           # a run listed 20 days ahead
        self.stub.clock -= 19 * 86400                                               # the server's clock is right again
        self.write("b.txt")
        self.ok("put", "b.txt")
        before = self.runs()
        code, _o, err = self.sf("status")
        self.assertEqual(code, 0, err)
        self.assertIn("listed in the future", err)
        self.assertGreater(self.runs(), before)

    def test_a_failed_run_is_a_note_and_the_put_still_succeeds(self):
        self.ok("config", "housekeeping", "auto")
        self.write("a.txt")
        real = overlay_cli.hk_mod.Housekeeper.report

        def boom(self_):
            raise overlay_cli.StoreError("the server went away")

        overlay_cli.hk_mod.Housekeeper.report = boom                                # type: ignore[method-assign]
        try:
            code, _o, err = self.sf("put", "a.txt")
        finally:
            overlay_cli.hk_mod.Housekeeper.report = real                            # type: ignore[method-assign]
        self.assertEqual(code, 0, err)
        self.assertIn("housekeeping did not run: the server went away", err)


class TheClocks(_Cli):
    def test_verify_judges_by_the_stores_time_not_this_machines(self):
        self.ok("init", ADDRESS)
        self.write("a.txt", b"precious")
        self.ok("put", "a.txt")
        sha = next(iter(self.writer.read_store().view_entries().values()))[0]
        self.ok("delete", "a.txt", "--yes")
        self.stub.files[self.rid].pop(f"{self.store.root}/blobs/{sha[:2]}/{sha}")        # the object is lost while the delete is still inside its wait
        self.machine.now = lambda: 4_000_000_000                                         # this machine's clock is 30 years fast
        code, out, err = self.sf("status", "--verify")
        self.assertNotEqual(code, 0, out + err)
        self.assertIn("an object a layer names is gone", out + err)


class TheUndoAnswer(_Cli):
    def test_undoing_a_layer_delete_says_when_a_path_delete_still_hides_the_file(self):
        self.ok("init", ADDRESS)
        self.write("a.txt", b"one")
        self.ok("put", "a.txt")
        layer = self.writer.read_store().layers[0].id
        self.ok("delete", "a.txt", "--yes")
        self.ok("delete", "--at", layer[:12], "--yes")
        code, out, err = self.sf("undo", "--at", layer[:12])
        self.assertNotEqual(code, 0, "nothing came back: it must not say back")
        self.assertNotIn("back: layer", out)
        self.assertIn("another delete may still hide it", err + out)


class TheGetNamesTheWriter(_Cli):
    def test_a_get_that_leaves_a_different_file_alone_says_who_wrote_the_stored_one(self):
        self.ok("init", ADDRESS)
        self.write("a.txt", b"stored")
        self.ok("put", "a.txt")
        self.write("a.txt", b"my own different bytes")
        real = self.store._listing

        def with_modifier(path, **k):
            listing = real(path, **k)
            if listing is not None and "/layers/" in path:
                for e in listing.entries:
                    e["modifier_email"], e["modifier_name"] = "alice-id@auth.local", "Alice"
            return listing

        self.store._listing = with_modifier                                            # type: ignore[method-assign]
        try:
            code, out, err = self.sf("get", "a.txt")
        finally:
            self.store._listing = real                                                 # type: ignore[method-assign]
        self.assertEqual(code, 4)
        self.assertIn("the stored version was written by Alice", out + err)


class TheMarkerStaysHome(_Cli):
    def test_a_roots_marker_is_never_stored(self):
        self.ok("init", ADDRESS)
        self.write("proj/a.txt", b"x")
        self.ok("root", "work", str(self.home / "proj"))
        self.ok("put", str(self.home / "proj"))
        self.assertEqual(sorted(self.writer.read_store().view_entries()), ["+work/a.txt"])

    def test_get_into_a_root_whose_folder_moved_does_not_recreate_the_old_path(self):
        import shutil
        self.ok("init", ADDRESS)
        self.write("proj/a.txt", b"x")
        self.ok("root", "work", str(self.home / "proj"))
        self.ok("put", str(self.home / "proj"))
        shutil.rmtree(self.home / "proj")
        code, _o, err = self.sf("get", "+work/a.txt")
        self.assertEqual(code, 1)
        self.assertIn("is not there", err)
        self.assertFalse((self.home / "proj").exists())


if __name__ == "__main__":
    unittest.main()


class TheCatchUp(_Cli):
    def test_the_gate_opens_after_an_hour_when_the_last_run_said_more_and_stays_shut_when_it_did_not(self):
        """Round 28: a delete of 2,000 files is several runs; each need not wait a day."""
        from git_remote_seafile.blob import runs as runs_mod
        self.ok("init", ADDRESS)
        self.write("a.txt")
        self.ok("put", "a.txt")
        store = self.store
        client = store.client
        run = "aaaaaaaaaaaaaaaa"
        runs_mod.start(store, run, [])
        client.upload_file(store.repo_id, f"{store.root}/gc/runs", f"{run}.done", b'{"more": true, "tombstones": {}, "adopted": []}', replace=False)
        last = runs_mod.runs(store)[run].finished
        self.assertTrue(overlay_cli._more_to_do(store, runs_mod.runs(store), last))
        self.stub.clock += 5                                             # the newer run is listed later
        run2 = "bbbbbbbbbbbbbbbb"
        runs_mod.start(store, run2, [])
        client.upload_file(store.repo_id, f"{store.root}/gc/runs", f"{run2}.done", b'{"tombstones": {}, "adopted": []}', replace=False)
        runs2 = runs_mod.runs(store)
        self.assertFalse(overlay_cli._more_to_do(store, runs2, runs2[run2].finished))
