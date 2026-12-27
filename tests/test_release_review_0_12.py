"""The findings of the 0.12 release review (Opus), each as a test that fails without its fix.

F1/F2/F4 a broken ref keeps what exists of it, is cleared when a push replaces it or repair finds it whole; F3 a push without a pack still checks
its commit is reachable; F5 a library restore under a running push; F6 numbered copies of the fence's names; F7 a stray file stops `upgrade`
before the irreversible steps; F8 a push that records large files as lost says so."""

from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import time
import unittest
from dataclasses import replace

COPY = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(COPY / "tests"))

from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git  # noqa: E402

from git_remote_seafile import fence2, gc2, push2, repair2, repolog, upgrade2  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

import format1  # noqa: E402

REPO = "/rv"
URL = f"seafile://testlib{REPO}"
DAY = gc2.DAY


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls._tmp = tempfile.TemporaryDirectory(prefix="grs-rv-")
        cls.work = pathlib.Path(cls._tmp.name)
        cls.env = make_helper_env(cls.work / "bin", cls.stub.base_url, COPY)

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()
        cls._tmp.cleanup()

    def setUp(self):
        self.stub.reset()
        self.client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        self.rid = self.client.get_repo_id("testlib")
        self.files = self.stub.files.setdefault(self.rid, {})
        self.tag = self.id().rsplit(".", 1)[-1]
        self.src = init_repo(self.work / f"src-{self.tag}", self.env)
        run_git(["remote", "add", "origin", URL], self.src, self.env)
        commit_file(self.src, "a.txt", "one\n", "first", self.env)
        run_git(["push", "origin", "main"], self.src, self.env)
        run_git(["checkout", "-q", "-b", "side"], self.src, self.env)
        commit_file(self.src, "only-on-side.txt", "side data\n", "side", self.env)
        run_git(["push", "origin", "side"], self.src, self.env)
        run_git(["checkout", "-q", "main"], self.src, self.env)
        self.side_tip = run_git(["rev-parse", "side"], self.src, self.env).stdout.strip()

    def head(self):
        return repolog.read_head(self.client, self.rid, REPO)

    def newest_time(self):
        h = self.head()
        return gc2._entry_times(self.client, self.rid, REPO, {h.seq})[h.seq]

    def fetch_side_ok(self, ref="side"):
        dst = self.work / f"clone-{self.tag}-{ref}"
        r = run_git(["clone", "-q", "--no-checkout", "-b", ref, URL, str(dst)], self.work, self.env, check=False)
        if r.returncode != 0:
            return False
        return run_git(["fsck", "--full"], dst, self.env, check=False).returncode == 0


class BrokenRefTests(Base):
    def test_gc_full_moves_a_broken_refs_surviving_objects_into_removed_and_forget_deletes_them(self):
        # The head records side as broken (as upgrade/repair would), although all its objects are present.
        repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, broken=("refs/heads/side",)), started_from=None)
        said: "list[str]" = []
        report = gc2.gc(self.client, self.rid, REPO, full_run=True, say=said.append)
        self.assertEqual(report.moved, 0, "a broken ref keeps whatever of it exists (3.6.7)")
        # ... and keeping it is what let the run judge the rest: without its tip the run gives up ("cannot tell what is unused"), which moves nothing too
        self.assertIn("Every object in the repository is reached", " ".join(said), report.notes)
        gc2.gc(self.client, self.rid, REPO, now=self.newest_time() + 31 * DAY)
        self.assertTrue(self.fetch_side_ok(), "side must still be cloneable")

    def test_a_push_that_replaces_a_broken_ref_leaves_it_recorded_broken(self):
        repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, broken=("refs/heads/side",)), started_from=None)
        run_git(["checkout", "-q", "side"], self.src, self.env)
        commit_file(self.src, "fix.txt", "fixed\n", "fix", self.env)
        run_git(["push", "origin", "side"], self.src, self.env)
        self.assertNotIn("refs/heads/side", self.head().state.broken)
        gc2.gc(self.client, self.rid, REPO, full_run=True)
        gc2.gc(self.client, self.rid, REPO, now=self.newest_time() + 31 * DAY)
        self.assertTrue(self.fetch_side_ok(), "a healthy, re-pushed branch keeps its objects")


class FullGcVersusZeroPackPush(Base):
    def test_gc_full_refuses_when_a_ref_changed_while_it_ran(self):
        # second reviewer C7: a push that sends no pack creates a ref on an object gc --full is moving aside
        real = gc2.repolog.commit
        calls = []

        def racing(client, rid, repo, change, **kw):
            if not calls and "full" in change.__qualname__:
                calls.append(1)
                repolog.commit(client, rid, repo, lambda s: replace(s, refs={**s.refs, "refs/heads/rescued": self.side_tip}), started_from=None)
            return real(client, rid, repo, change, **kw)

        run_git(["push", "origin", ":side"], self.src, self.env)          # side's objects are now unreachable: gc --full means to move them aside
        from unittest.mock import patch
        with patch.object(gc2.repolog, "commit", racing):
            report = gc2.gc(self.client, self.rid, REPO, full_run=True)
        self.assertEqual(report.moved, 0)
        self.assertTrue(any("changed while this ran" in n for n in report.notes or []), report.notes)


class NoPackPushRace(Base):
    def test_a_push_with_no_new_objects_can_name_a_commit_gc_full_just_retired(self):
        head0 = self.head()
        exclude = {v for v in head0.state.refs.values() if v}
        upd = push2.Update("refs/heads/feature", self.side_tip, None)
        # meanwhile: someone deletes side, and gc --full runs
        run_git(["push", "origin", ":side"], self.src, self.env)
        gc2.gc(self.client, self.rid, REPO, full_run=True)
        self.assertTrue([r for r in self.head().state.retired if r.kind == "removed"])
        # the first push now writes its entry (it had decided on head0, with no pack to send)
        cwd = os.getcwd()
        os.chdir(self.src)
        try:
            entry = push2._Entry([upd], [], exclude, None)
            with self.assertRaises(push2._Rebuild):
                repolog.commit(self.client, self.rid, REPO, entry, started_from=None)
        finally:
            os.chdir(cwd)




class FenceCopyTests(Base):
    """Two first pushers both run fence2.put_back: each sees the marker (and ticket) missing and uploads it; Seafile numbers the second."""

    def test_a_numbered_copy_of_the_marker_refuses_every_later_push(self):
        # what the second of two simultaneous put_back calls leaves (replace=0 onto a taken name)
        self.client.upload_file(self.rid, f"{REPO}/refs/heads", fence2.MARKER_NAME, b"", replace=False)
        print(sorted(p for p in self.files if "/refs/" in p))
        commit_file(self.src, "more.txt", "more\n", "more", self.env)
        r = run_git(["push", "origin", "main"], self.src, self.env, check=False)
        self.assertEqual(r.returncode, 0, r.stderr[-400:])
        self.assertEqual(fence2.strays(self.client, self.rid, REPO), [])
        # Ignoring every name also passes the positive half of this test.
        self.files[f"{REPO}/refs/heads/older"] = (self.side_tip + "\n").encode()
        self.assertEqual(fence2.strays(self.client, self.rid, REPO), ["refs/heads/older"])

    def test_a_numbered_copy_of_the_ticket_blocks_upgrade_take_in(self):
        self.client.upload_file(self.rid, f"{REPO}/{fence2.TICKET_FOLDER}", f"{fence2.TICKET_NONCE}.json", fence2.ticket_body(), replace=False)
        print(sorted(p for p in self.files if fence2.TICKET_FOLDER in p))
        waits = []

        def sleep(s):
            waits.append(s)
            raise RuntimeError("would wait")

        upgrade2._wait_for_old_clients(self.client, self.rid, REPO, print, sleep)
        self.assertEqual(waits, [])


class LostEnvTests(Base):
    def test_a_plain_push_with_a_stale_lost_variable_records_the_tips_own_payload_as_lost_silently(self):
        sha = "ab" * 32
        (self.src / ".seafile-payload").mkdir()
        (self.src / ".seafile-payload" / "manifest.json").write_text(
            '{"files": [{"path": "big.bin", "sha256": "%s", "size": 5}]}' % sha, encoding="utf-8")
        run_git(["add", "."], self.src, self.env)
        run_git(["commit", "-q", "-m", "snapshot with a large file"], self.src, self.env)
        r = run_git(["push", "origin", "main"], self.src, self.env, check=False)
        print("without the variable:", r.returncode, r.stderr.strip()[-200:])
        self.assertNotEqual(r.returncode, 0)
        from git_remote_seafile import payload2
        env = dict(self.env, GRS_PAYLOAD_LOST=sha)          # the old channel: it does nothing any more
        r2 = run_git(["push", "origin", "main"], self.src, env, check=False)
        self.assertNotEqual(r2.returncode, 0)
        head = repolog.read_head(self.client, self.rid, REPO)
        listed = payload2.write_index(self.client, self.rid, REPO, 0 if head is None else head.top + 1, [], [sha])
        r3 = run_git(["push", "-o", f"{payload2.PUSH_OPTION}={listed.name}:{listed.sha256}", "origin", "main"], self.src, self.env, check=False)
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertIn(sha, self.head().state.lost)
        self.assertIn("recorded 1 large file(s) as lost", r3.stderr)




class UpgradeStrayFileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls._tmp = tempfile.TemporaryDirectory(prefix="grs-rvu-")
        cls.work = pathlib.Path(cls._tmp.name)
        cls.env = make_helper_env(cls.work / "bin", cls.stub.base_url, COPY)

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()
        cls._tmp.cleanup()

    def test_a_stray_file_under_refs_is_found_only_after_the_irreversible_steps(self):
        self.stub.reset()
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        rid = client.get_repo_id("testlib")
        files = self.stub.files.setdefault(rid, {})
        src = init_repo(self.work / "src", self.env)
        commit_file(src, "a.txt", "one\n", "first", self.env)
        format1.push(client, rid, "/up", src, self.env, ["refs/heads/main"])
        client.upload_file(rid, "/up/refs/heads", "desktop.ini", b"[.ShellClassInfo]\n", replace=False)
        with self.assertRaises(upgrade2.UpgradeError) as caught:
            upgrade2.upgrade(client, rid, "/up", say=lambda text: None)
        self.assertIn("desktop.ini", str(caught.exception))
        top = sorted({p[len("/up/"):].split("/")[0] for p in files if p.startswith("/up/")})
        self.assertNotIn("log", top)
        self.assertFalse([t for t in top if t.startswith("refs.pre2-")], "nothing was renamed before the stray file was found")
        self.assertFalse([p for p in files if ".git-lock.d" in p], "no ticket was written either")


class RestoreUnderPushTests(Base):
    def test_rollback_refuses_even_when_no_pack_is_missing(self):
        old = self.head()
        repolog.commit(self.client, self.rid, REPO, lambda s: s, started_from=None)
        started = self.head()
        del self.files[repolog.entry_path(REPO, started.seq)]
        with self.assertRaises(repolog.LogRolledBack):
            repolog.commit(self.client, self.rid, REPO, lambda s: s, started_from=(started.seq, started.digest))
        self.assertEqual(self.head().digest, old.digest)

    def test_a_push_in_flight_across_a_library_restore_names_a_pack_the_restore_removed(self):
        repolog.commit(self.client, self.rid, REPO, lambda s: s, started_from=None)          # e.g. a gc witness entry: changes no ref
        head = self.head()
        exclude = {v for v in head.state.refs.values() if v}
        run_git(["checkout", "-q", "-b", "feature", "main"], self.src, self.env)
        commit_file(self.src, "f.txt", "feature\n", "feature", self.env)
        tip = run_git(["rev-parse", "feature"], self.src, self.env).stdout.strip()
        cwd = os.getcwd()
        os.chdir(self.src)
        try:
            objs = push2.get_objects_to_push([tip], sorted(exclude))
            stage = pathlib.Path(tempfile.mkdtemp(dir=str(self.src / ".git")))
            push2.create_packfile(objs, staged_dir=stage)
            pack_path = next(stage.glob("pack-*.pack"))
            pack = push2.upload_pack(self.client, self.rid, f"{REPO}/objects/pack2", pack_path, pack_path.with_suffix(".idx"),
                                     pack_path.name[5:-5], head.top + 1)
            # the library's owner restores the library to the moment before the newest entry: the entry and the new pack go
            del self.files[repolog.entry_path(REPO, head.seq)]
            for name in (pack.name, pack.name[:-5] + ".idx"):
                del self.files[f"{REPO}/objects/pack2/{name}"]
            entry = push2._Entry([push2.Update("refs/heads/feature", tip, None)], [pack], exclude, None)
            with self.assertRaises(repolog.LogRolledBack):
                repolog.commit(self.client, self.rid, REPO, entry, started_from=(head.seq, head.digest))
        finally:
            os.chdir(cwd)

    def test_a_restore_that_takes_only_the_pack_out_stops_the_entry(self):
        head = self.head()
        exclude = {v for v in head.state.refs.values() if v}
        run_git(["checkout", "-q", "-b", "feature", "main"], self.src, self.env)
        commit_file(self.src, "f.txt", "feature\n", "feature", self.env)
        tip = run_git(["rev-parse", "feature"], self.src, self.env).stdout.strip()
        cwd = os.getcwd()
        os.chdir(self.src)
        try:
            objs = push2.get_objects_to_push([tip], sorted(exclude))
            stage = pathlib.Path(tempfile.mkdtemp(dir=str(self.src / ".git")))
            push2.create_packfile(objs, staged_dir=stage)
            pack_path = next(stage.glob("pack-*.pack"))
            pack = push2.upload_pack(self.client, self.rid, f"{REPO}/objects/pack2", pack_path, pack_path.with_suffix(".idx"),
                                     pack_path.name[5:-5], head.top + 1)
            del self.files[f"{REPO}/objects/pack2/{pack.name}"]

            class Helper:
                client, repo_id, repo_path = self.client, self.rid, REPO

                @staticmethod
                def _full_path(rel):
                    return f"{REPO}/{rel}"

            entry = push2._Entry([push2.Update("refs/heads/feature", tip, None)], [pack], exclude, Helper)
            with self.assertRaises(push2._Rebuild):
                repolog.commit(self.client, self.rid, REPO, entry, started_from=(head.seq, head.digest))
        finally:
            os.chdir(cwd)




class RepairClearsBrokenTests(Base):
    def test_repair_clears_a_broken_record_of_a_complete_ref(self):
        repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, broken=("refs/heads/side",)), started_from=None)
        cwd = os.getcwd()
        os.chdir(self.src)
        try:
            print(repair2.repair(self.client, self.rid, REPO))
        finally:
            os.chdir(cwd)
        self.assertEqual(self.head().state.broken, ())


class FloorGateTests(Base):
    def test_no_entry_may_name_a_new_file_that_started_below_the_floor(self):
        """Second reviewer C6: one gate in `commit` for every writer (packs, indexes, retired lists)."""
        repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, floor=5), started_from=None)
        stale = repolog.Retired("removed-1-deadbeef", "0" * 64, "removed", 9)
        self.client.upload_file(self.rid, f"{REPO}/lists2", stale.name, b"x", replace=False)          # it is there: only the floor speaks against it
        with self.assertRaises(repolog.FloorPassed):
            repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, retired=s.retired + (stale,)), started_from=None)
        fresh = repolog.Retired("removed-5-deadbeef", "0" * 64, "removed", 9)
        self.client.upload_file(self.rid, f"{REPO}/lists2", fresh.name, b"x", replace=False)
        repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, retired=s.retired + (fresh,)), started_from=None)


class SweepAfterTheFloorRoseTests(Base):
    def test_a_list_that_cannot_be_read_after_the_floor_rose_sweeps_nothing(self):
        """Second reviewer C2: `_listed_names(...) or {}` used to turn a failed read into 'nothing is retired'."""
        for _ in range(3):
            repolog.commit(self.client, self.rid, REPO, lambda s: s, started_from=None)
        now = self.newest_time() + 100 * DAY
        orphan = "pack-" + "ab" * 20 + "-0-deadbeef.pack"
        self.client.upload_file(self.rid, f"{REPO}/objects/pack2", orphan, b"orphan", replace=False)
        real = gc2._listed_names
        calls = []

        def flaky(*args, **kw):
            calls.append(1)
            return (args[3], "HTTP 503") if len(calls) >= 2 else real(*args, **kw)

        from unittest.mock import patch
        with patch.object(gc2, "_listed_names", flaky):
            report = gc2.Report()
            gc2.sweep(self.client, self.rid, REPO, report, now=now)
        self.assertEqual(report.swept, 0)
        self.assertIn(f"{REPO}/objects/pack2/{orphan}", self.files)
        self.assertTrue(any("could not be read after the floor was raised, so nothing was swept in this run: HTTP 503" in n for n in report.notes or []), report.notes)


class SurvivingMutationTests(Base):
    """Guards the reviewers' mutations removed without any test noticing (Opus M3, M4, M13, M15)."""

    def test_a_gap_in_the_newest_shard_is_damage(self):          # M3
        for _ in range(3):
            repolog.commit(self.client, self.rid, REPO, lambda s: s, started_from=None)
        top = self.head().top
        del self.files[repolog.entry_path(REPO, top - 1)]
        with self.assertRaises(repolog.LogDamaged):
            repolog.read_head(self.client, self.rid, REPO)

    def test_one_clock_that_says_old_enough_is_not_enough(self):          # M4, in the two-clock form
        listed = self.newest_time()
        seq = self.head().seq
        report = gc2.Report()
        server_ahead = gc2._Clocks(server=listed + 40 * DAY, machine=listed + 1)          # a node whose clock stepped, serving both the Date and the listed times
        self.assertFalse(gc2._old_enough(self.client, self.rid, REPO, report, server_ahead, seq, listed, 30 * DAY, "a list"))
        self.assertTrue(any("this machine's clock does not" in w for w in report.waiting or []), report.waiting)
        both = gc2._Clocks(server=listed + 40 * DAY, machine=time.time() + 40 * DAY)
        self.assertTrue(gc2._old_enough(self.client, self.rid, REPO, gc2.Report(), both, seq, listed, 30 * DAY, "a list"))

    def test_a_pack_that_started_at_the_floor_is_kept_and_one_below_it_is_swept(self):          # M15
        for _ in range(5):
            repolog.commit(self.client, self.rid, REPO, lambda s: s, started_from=None)
        now = self.newest_time() + 5 * DAY
        for n in range(0, 3):
            self.stub.mtimes[(self.rid, repolog.entry_path(REPO, n))] = now - 100 * DAY
        at_floor = "pack-" + "cd" * 20 + "-2-deadbeef.pack"
        below = "pack-" + "ab" * 20 + "-1-deadbeef.pack"
        for name in (at_floor, below):
            self.client.upload_file(self.rid, f"{REPO}/objects/pack2", name, b"x", replace=False)
        from unittest import mock
        with mock.patch.object(repolog, "entry_at", lambda *a, **k: 0):          # the mtimes were set by hand; the entries' own clocks are real
            gc2.gc(self.client, self.rid, REPO, now=now)
        self.assertEqual(self.head().state.floor, 2)
        self.assertIn(f"{REPO}/objects/pack2/{at_floor}", self.files)
        self.assertNotIn(f"{REPO}/objects/pack2/{below}", self.files)

    def test_merge_stops_when_another_gc_replaced_the_packs_it_read(self):          # M13
        for i in range(4):
            commit_file(self.src, f"m{i}.txt", f"{i}\n", f"m{i}", self.env)
            run_git(["push", "origin", "main"], self.src, self.env)
        real = gc2.repolog.commit
        calls = []

        def racing(client, rid, repo, change, **kw):
            if not calls and "merge" in change.__qualname__:
                calls.append(1)
                real(client, rid, repo, lambda s: replace(s, packs=s.packs[1:]), started_from=None)          # another gc already replaced one of them
            return real(client, rid, repo, change, **kw)

        from unittest.mock import patch
        report = gc2.Report()
        with patch.object(gc2.repolog, "commit", racing):
            gc2.merge_small(self.client, self.rid, REPO, report, threshold=2, freeze_bytes=10 ** 9)
        self.assertEqual(report.merged, 0)
        self.assertTrue(any("already replaced" in n for n in report.notes or []), report.notes)


class SfblobNamesTests(unittest.TestCase):
    def test_the_console_devices_with_a_dollar_sign_are_device_names_too(self):
        """Second reviewer M5: `CONIN$` and `CONOUT$` open the console on Windows, as the snapshot tool already knows."""
        from git_remote_seafile.blob import names
        for name in ("CONIN$", "conout$", "CONIN$.txt"):
            self.assertIsNotNone(names.check_component(name, "windows"), name)
        self.assertIsNone(names.check_component("console", "windows"))


import test_gc2  # noqa: E402


class TakeInTests(test_gc2.Gc2Case):
    """Second review round A6: two take-ins at once make one side ref, recorded broken by value, and `gc --full` is not blocked for good."""

    def test_two_take_ins_at_once_make_one_side_ref_and_record_it_broken(self):
        from unittest import mock
        ghost = "1234567890abcdef1234567890abcdef12345678"           # an old client's ref to a commit nobody stored
        self.client.upload_file(self.rid, f"{test_gc2.REPO}/refs/heads", "x", (ghost + "\n").encode(), replace=True)
        real = repolog.commit
        nested = {"done": False}

        def racing(*args, **kw):
            if not nested["done"]:
                nested["done"] = True
                first = upgrade2._take_in(self.client, self.rid, test_gc2.REPO, say=lambda t: None, sleep=lambda s: None, allow_low_disk=True)
                self.assertIn(" Warning: 1 of them are missing objects and recorded as broken.", first)
            return real(*args, **kw)

        with mock.patch.object(repolog, "commit", racing):
            text = upgrade2._take_in(self.client, self.rid, test_gc2.REPO, say=lambda t: None, sleep=lambda s: None, allow_low_disk=True)
        self.assertIn("Already taken in", text)
        state = repolog.read_head(self.client, self.rid, test_gc2.REPO).state
        sides = sorted(n for n in state.refs if "from-old-client" in n)
        self.assertEqual(sides, ["refs/heads/x-from-old-client"])
        self.assertEqual(state.broken, ("refs/heads/x-from-old-client",), "recorded by value, under the final name")
        report = gc2.Report()
        gc2.full(self.client, self.rid, test_gc2.REPO, report)
        self.assertFalse([n for n in report.notes or [] if "would not hold" in n], report.notes)


class TakeInPayloadTests(test_gc2.Gc2Case):
    def test_the_large_files_an_older_snapshot_client_wrote_are_copied_under_new_names_and_no_longer_lost(self):
        """Second review round A6: the take-in used to take the side ref in with no large files at all."""
        from git_remote_seafile import payload2
        sha = "ab" * 32
        (self.src / ".seafile-payload").mkdir()
        (self.src / ".seafile-payload" / "manifest.json").write_text('{"files": [{"path": "big.bin", "sha256": "%s", "size": 5}]}' % sha, encoding="utf-8")
        run_git(["add", "."], self.src, self.env)
        run_git(["commit", "-q", "-m", "a snapshot with a large file"], self.src, self.env)
        tip = run_git(["rev-parse", "HEAD"], self.src, self.env).stdout.strip()
        listed = payload2.write_index(self.client, self.rid, test_gc2.REPO, self.head().top + 1, [], [sha])          # the run records the file as lost: the bytes are in no index yet
        run_git(["push", "-o", f"{payload2.PUSH_OPTION}={listed.name}:{listed.sha256}", "origin", "main"], self.src, self.env)
        self.assertIn(sha, self.head().state.lost)
        # an older client then wrote a ref and its large file the old way
        self.client.upload_file(self.rid, f"{test_gc2.REPO}/refs/heads", "snap", (tip + "\n").encode(), replace=True)
        self.client.mkdir_p(self.rid, f"{test_gc2.REPO}/payload/objects/{sha[:2]}")
        self.client.upload_file(self.rid, f"{test_gc2.REPO}/payload/objects/{sha[:2]}", sha, b"12345", replace=False)
        text = upgrade2._take_in(self.client, self.rid, test_gc2.REPO, say=lambda t: None, sleep=lambda s: None, allow_low_disk=True)
        self.assertNotIn("Warning", text)
        state = self.head().state
        from git_remote_seafile import lists2
        taken = [r for r in state.retired if r.kind == "removed" and r.since == self.head().seq]
        self.assertIn(f"payload/objects/{sha[:2]}/{sha}", [n for r in taken for n in lists2.read_list(self.client, self.rid, test_gc2.REPO, r.name, r.sha256)], "the old copy is kept for ever")
        names = payload2.read_listing(self.client, self.rid, test_gc2.REPO, state.indexes).names
        self.assertEqual(list(names), [sha])
        self.assertNotEqual(names[sha][0], sha, "a fresh name, not the old one")
        self.assertEqual(self.files[f"{test_gc2.REPO}/payload2/{sha[:2]}/{names[sha][0]}"], b"12345")
        self.assertNotIn(sha, state.lost, "found now: no longer recorded as lost")
        self.assertIn(f"{test_gc2.REPO}/payload/objects/{sha[:2]}/{sha}", self.files, "the old copy is not touched")


class TruncatedConflictWalkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls._tmp = tempfile.TemporaryDirectory(prefix="grs-rvt-")
        cls.work = pathlib.Path(cls._tmp.name)
        cls.env = make_helper_env(cls.work / "bin", cls.stub.base_url, COPY)

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()
        cls._tmp.cleanup()

    def test_a_truncated_conflict_walk_stops_upgrade_before_anything_is_changed(self):
        from unittest import mock
        self.stub.reset()
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        rid = client.get_repo_id("testlib")
        files = self.stub.files.setdefault(rid, {})
        src = init_repo(self.work / "src2", self.env)
        commit_file(src, "a.txt", "one\n", "first", self.env)
        format1.push(client, rid, "/up", src, self.env, ["refs/heads/main"])
        before = dict(files)
        with mock.patch.object(upgrade2, "find_conflict_copies", return_value=([], True)):
            with self.assertRaisesRegex(upgrade2.UpgradeError, "stopped before the end"):
                upgrade2.upgrade(client, rid, "/up", say=lambda text: None)
        self.assertEqual(files, before)


class SmallRoundTwoTests(unittest.TestCase):
    def test_a_server_address_with_a_control_character_or_a_space_is_refused(self):
        from git_remote_seafile import login
        for bad in ("seafile.example.com\r\nX-Evil: 1", "seafile .example.com", "https://a.example\tb"):
            with self.assertRaisesRegex(login.LoginError, "space or a control character"):
                login.normalise_server(bad)
        self.assertEqual(login.normalise_server("seafile.example.com"), "https://seafile.example.com")

    def test_a_listing_without_a_size_is_not_a_size_of_zero(self):
        from git_remote_seafile import upgrade2
        with self.assertRaisesRegex(upgrade2.UpgradeError, "without a size"):
            upgrade2._listed_size({"name": "pack-x.pack"})
        self.assertEqual(upgrade2._listed_size({"name": "pack-x.pack", "size": 12}), 12)


class UndoDeadlineTests(unittest.TestCase):
    """The undo's deadline is the delete's listed time plus its wait, less the drift: the `expires` an undo carries is not believed (X12 of the second reviewer)."""

    def store(self, undo_listed: int, claimed_expires: int):
        from git_remote_seafile.blob import overlay as ov
        delete = ov.Rec("delete", "d" * 64, {"v": 1, "kind": "delete", "nonce": "0" * 16, "seq": 2, "wait": 86400, "machine": "m", "path": "a.txt"}, 2000, "deletes/x")
        undo = ov.Rec("undo", "u" * 64, {"v": 1, "kind": "undo", "nonce": "1" * 16, "seq": 3, "cancels": "d" * 64, "paths": "all", "expires": claimed_expires, "machine": "m"},
                      undo_listed, "deletes/y")
        st = ov.Store()
        st.deletes, st.undos = [delete], [undo]
        return st, ov

    def test_a_late_undo_does_not_count_whatever_it_claims(self):
        st, ov = self.store(undo_listed=500_000, claimed_expires=9_999_999_999)
        self.assertEqual(st._undos_by_record(), {})
        self.assertEqual(len(st.late_undos()), 1)

    def test_a_timely_undo_counts_even_when_its_author_claimed_less(self):
        st, ov = self.store(undo_listed=3000, claimed_expires=10)
        self.assertEqual(list(st._undos_by_record()), ["d" * 64])
        self.assertEqual(st.late_undos(), [])

    def test_an_undo_of_a_delete_nobody_has_cancels_nothing(self):
        st, ov = self.store(undo_listed=3000, claimed_expires=9_999_999_999)
        st.deletes = []
        self.assertEqual(st._undos_by_record(), {})

    def test_the_folders_of_format_2_are_layout_folders_too(self):
        """B(n): two first pushers at once on Pro left `log (1)`; a numbered copy of a folder the helper lays out is now recognised and removed when empty."""
        from git_remote_seafile.client_base import _is_layout_dir
        for parent, name in (("/r", "log"), ("/r", "pack2"), ("/r", "payload2"), ("/r", "lists2"), ("/r/log", "0"), ("/r/payload2", "ab")):
            self.assertTrue(_is_layout_dir(parent, name, root="/r"), (parent, name))

    def test_login_keeps_netrc_out_and_a_file_token_drops_the_credential_store_note(self):
        """Second round X6, X7 of the second reviewer."""
        import json
        from git_remote_seafile import login
        seen = {}

        def post(url, **kw):
            seen.update(kw)
            raise login.requests.ConnectionError("stop")

        with self.assertRaises(login.LoginError):
            login.request_token("https://s.example", "u", "p", post=post)
        self.assertTrue(callable(seen.get("auth")), "an explicit auth keeps requests from reading ~/.netrc")
        path = pathlib.Path(tempfile.mkdtemp()) / "cfg.json"
        path.write_text(json.dumps({"server": "https://s.example", "username": "u", "credential_store": "git"}), encoding="utf-8")
        login.save_credentials(path, "https://s.example", "tok", "u")
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertNotIn("credential_store", saved)
        self.assertEqual(saved["token"], "tok")

    def test_macos_has_a_process_start_token_and_a_machine_token(self):
        """X9 of the second reviewer: without /proc, `ps` and `ioreg` stand in (the macOS commands are faked here: no macOS machine is at hand)."""
        from unittest import mock
        from git_remote_seafile.snapshot import lock

        def fake(command):
            if command[0] == "ps":
                return "Sat Dec 12 10:00:00 2026"
            if command[0] == "ioreg":
                return '    | "IOPlatformUUID" = "AAAA-BBBB"'
            return "{ sec = 1765000000, usec = 0 }"

        with mock.patch.object(lock, "_run_text", fake), mock.patch.object(lock.sys, "platform", "darwin"), mock.patch.object(lock.os, "name", "posix"):
            self.assertEqual(lock.process_start_token(4242), "Sat_Dec_12_10:00:00_2026")          # one word (W149); this test once asked for the date with its spaces
            token = lock.machine_token()
        self.assertIsNotNone(token)
        self.assertEqual(len(token.split(".")), 3)


class CaseCollidingRefTests(unittest.TestCase):
    """Gemini round 2, E2: a new ref that differs from an old one only in case would be one file in a clone on Windows or macOS."""

    def test_a_new_ref_differing_only_in_case_is_clashing_and_the_old_one_is_not(self):
        from git_remote_seafile import push2
        refs = {"refs/heads/main": "a" * 40}
        self.assertEqual(push2._clashing_ref("refs/heads/Main", refs), "refs/heads/main")
        self.assertEqual(push2._clashing_ref("refs/heads/MAIN/x", refs), "refs/heads/main")
        self.assertIsNone(push2._clashing_ref("refs/heads/other", refs))
        self.assertIsNone(push2._clashing_ref("refs/heads/main", refs))


class ListFilesAreReadWithALimit(unittest.TestCase):
    """Gemini round 2, E3: a list file is read with a size limit, so a runaway file cannot fill memory."""

    def test_read_body_and_write_list_pass_the_limit(self):
        from git_remote_seafile import lists2
        seen: "list[object]" = []

        class Client:
            def get_file_bytes(self, repo, path, max_bytes=None):
                seen.append(max_bytes)
                return None

            def list_dir_checked(self, repo, path="/", fresh=False):
                return []

        from git_remote_seafile.client import SeafileAPIError
        with self.assertRaises(SeafileAPIError):
            lists2.read_body(Client(), "r", "/x", "n", "0" * 64)
        self.assertEqual(seen, [lists2.MAX_LIST_BYTES])
