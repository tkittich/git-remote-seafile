"""``gc`` of a repository in format 2: forget what is old enough, sweep unnamed uploads, delete only what a hash-checked list names and a read-back entry no longer does."""

from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import format1  # noqa: E402
from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git, run_helper  # noqa: E402

from git_remote_seafile import fence2, gc2, git_util, lists2, repolog, upgrade2  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
REPO = "/gc"
URL = f"seafile://testlib{REPO}"
DAY = gc2.DAY


class Gc2Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls._tmp = tempfile.TemporaryDirectory(prefix="grs-gc2-")
        cls.work = pathlib.Path(cls._tmp.name)
        cls.env = make_helper_env(cls.work / "bin", cls.stub.base_url, REPO_ROOT)

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()
        cls._tmp.cleanup()

    def setUp(self):
        self.stub.reset()
        self.client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        self.rid = self.client.get_repo_id("testlib")
        self.files = self.stub.files.setdefault(self.rid, {})
        tag = self.id().rsplit(".", 1)[-1]
        self.src = init_repo(self.work / f"src-{tag}", self.env)
        commit_file(self.src, "README.txt", "one\n", "first", self.env)
        run_git(["remote", "add", "origin", URL], self.src, self.env)
        format1.push(self.client, self.rid, REPO, self.src, self.env, ["refs/heads/main"])
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        format1.push(self.client, self.rid, REPO, self.src, self.env, ["refs/heads/main"])
        upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None)
        self.tag = tag

    def head(self) -> repolog.Head:
        found = repolog.read_head(self.client, self.rid, REPO)
        assert found is not None
        return found

    def entry_time(self, seq: int = 0) -> float:
        times = gc2._entry_times(self.client, self.rid, REPO, {seq})
        return times[seq]

    def old_files(self) -> list[str]:
        return sorted(p for p in self.files if p.startswith(f"{REPO}/objects/pack/") and fence2.PLACEHOLDER_STEM not in p)

    def clone_ok(self) -> None:
        dst = self.work / f"clone-{self.tag}"
        run_git(["clone", URL, str(dst)], self.work, self.env)
        self.assertEqual(run_git(["rev-parse", "HEAD"], dst, self.env).stdout.strip(), run_git(["rev-parse", "main"], self.src, self.env).stdout.strip())


class ARestoreUnderARunningGc(Gc2Case):
    """PLAN 5b, must (round 2, X1): the library is put back and written on while a ``gc`` works; the ``gc`` refuses to write on the new log and deletes nothing."""

    def test_forget_stops_when_the_entry_it_started_from_is_no_longer_in_the_log(self):
        from unittest.mock import patch
        before = dict(self.files)
        head = self.head()
        real = gc2._old_enough
        done: "list[int]" = []

        def restore_then_judge(*args, **kwargs):
            if not done:
                done.append(1)
                other = repolog.encode(head.seq, "", head.state, "f" * 32)              # a different entry 0: the library was restored and written on again
                self.files[repolog.entry_path(REPO, head.seq)] = other
            return real(*args, **kwargs)

        with patch.object(gc2, "_old_enough", restore_then_judge), self.assertRaises(repolog.LogRolledBack):
            gc2.forget(self.client, self.rid, REPO, gc2.Report(), now=self.entry_time() + 40 * DAY)
        self.assertEqual({k: v for k, v in self.files.items() if k.startswith(f"{REPO}/objects/")}, {k: v for k, v in before.items() if k.startswith(f"{REPO}/objects/")}, "nothing was deleted")


class NothingIsDeletedWhileAnOlderVersionsWorkWaits(Gc2Case):
    """Upgrade review 2026-12-25, 2: an older version pushed against the old packs, ``gc`` deleted those packs, and the take-in recorded the branch as broken."""

    STRAY = f"{REPO}/refs/heads/topic"

    def older_push(self) -> None:
        self.files[self.STRAY] = run_git(["rev-parse", "main"], self.src, self.env).stdout.strip().encode() + b"\n"

    def kept(self) -> "dict[str, bytes]":
        return {k: v for k, v in self.files.items() if k.startswith((f"{REPO}/objects/", f"{REPO}/refs.pre2-", f"{REPO}/lists2/"))}

    def later(self, days: int) -> float:
        return self.entry_time() + days * DAY

    def test_every_step_refuses_at_its_start_and_changes_nothing(self):
        orphan = "pack-" + "ab" * 20 + "-0-deadbeef.pack"
        self.client.upload_file(self.rid, f"{REPO}/objects/pack2", orphan, b"orphan", replace=False)
        self.older_push()
        before = dict(self.files)
        steps = {
            "forget": lambda: gc2.forget(self.client, self.rid, REPO, gc2.Report(), now=self.later(40)),
            "sweep": lambda: gc2.sweep(self.client, self.rid, REPO, gc2.Report(), now=self.later(100)),
            "merge": lambda: gc2.merge_small(self.client, self.rid, REPO, gc2.Report(), threshold=1, freeze_bytes=10 ** 9),
            "full": lambda: gc2.full(self.client, self.rid, REPO, gc2.Report()),
            "gc": lambda: gc2.gc(self.client, self.rid, REPO, now=self.later(100)),
        }
        for name, step in steps.items():
            with self.subTest(step=name), self.assertRaisesRegex(fence2.WorkWaiting, r"refs/heads/topic.*and it may need what looks unused here"):
                step()
            self.assertEqual(self.files, before, name)

    def test_a_push_that_lands_while_forget_or_sweep_runs_stops_it_before_the_next_delete(self):
        from unittest.mock import patch
        orphan = "pack-" + "ab" * 20 + "-0-deadbeef.pack"
        self.client.upload_file(self.rid, f"{REPO}/objects/pack2", orphan, b"orphan", replace=False)

        def then_a_push(real):
            def call(*args, **kwargs):
                done = real(*args, **kwargs)
                self.older_push()
                return done
            return call
        for name, module, attr, step in (
                ("forget", gc2.repolog, "commit", lambda: gc2.forget(self.client, self.rid, REPO, gc2.Report(), now=self.later(40))),
                ("sweep", gc2, "_unread_before", lambda: gc2.sweep(self.client, self.rid, REPO, gc2.Report(), now=self.later(100)))):
            self.files.pop(self.STRAY, None)
            before = {k: v for k, v in self.kept().items() if "/lists2/" not in k}
            with self.subTest(step=name), patch.object(module, attr, then_a_push(getattr(module, attr))), self.assertRaises(fence2.WorkWaiting):
                step()
            self.assertEqual({k: v for k, v in self.kept().items() if "/lists2/" not in k}, before, name)

    def test_after_the_take_in_the_same_gc_goes_on(self):
        self.older_push()
        upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None)
        self.assertEqual(self.head().state.broken, ())
        gc2.gc(self.client, self.rid, REPO, now=self.entry_time() + 40 * DAY)
        self.assertIn("refs/heads/topic-from-old-client", self.head().state.refs)
        self.assertEqual(self.old_files(), [])
        self.clone_ok()

    def test_the_command_says_so_and_fails(self):
        self.older_push()
        before = dict(self.files)
        done = run_helper(["gc", URL], self.work, self.env, check=False)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn(f"run 'git-remote-seafile upgrade {URL}' to take it in, then run again", done.stderr)
        self.assertEqual(self.files, before)

    def test_a_look_that_fails_deletes_nothing(self):
        from unittest.mock import patch

        from git_remote_seafile.client import SeafileAPIError
        before = dict(self.files)
        with patch.object(gc2.fence2, "strays", side_effect=SeafileAPIError("HTTP 503")), self.assertRaises(SeafileAPIError):
            gc2.gc(self.client, self.rid, REPO, now=self.later(100))
        self.assertEqual(self.files, before)


class ForgetIsNotGuessing(Gc2Case):
    """Round 4: the guards of the batched deletes, each of which a mutation showed untested."""

    def later(self) -> float:
        return self.entry_time() + 31 * DAY

    def test_a_folder_that_cannot_be_listed_afterwards_keeps_the_list(self):
        from unittest.mock import patch

        from git_remote_seafile.client import SeafileAPIError
        real = SeafileClient.list_dir_checked

        def fails_the_look(client, repo_id, path, *a, **k):
            if path.endswith("/objects/pack"):
                raise SeafileAPIError("HTTP 502")
            return real(client, repo_id, path, *a, **k)

        def not_found(client, repo_id, path, *a, **k):          # W394: a folder its parent lists, answering "not found", is not an empty one
            return None if path.endswith("/objects/pack") else real(client, repo_id, path, *a, **k)

        for answer in (fails_the_look, not_found):
            with self.subTest(answer=answer.__name__), patch.object(SeafileClient, "list_dir_checked", answer):
                report = gc2.Report()
                gc2.forget(self.client, self.rid, REPO, report, now=self.later())
                self.assertTrue(self.head().state.retired, "what cannot be seen to be gone is counted as there")
                self.assertTrue([n for n in report.notes or [] if "/objects/pack could not be listed" in n and "the list stays" in n], report.notes)

    def test_a_library_put_back_between_two_folders_stops_before_the_next_delete(self):
        from unittest.mock import patch
        gc2.merge_small(self.client, self.rid, REPO, gc2.Report(), threshold=1, freeze_bytes=10**12, max_pack_bytes=None, say=lambda t: None)          # a second folder to delete from
        later = self.entry_time(self.head().seq) + 31 * DAY
        real = SeafileClient.batch_delete_files
        deleted: "list[str]" = []

        def restore_after_the_first(client, repo_id, folder, names):
            done = real(client, repo_id, folder, names)
            if not deleted:          # the newest entry becomes another one of the same number: put back and written on
                head = self.head()
                path = repolog.entry_path(REPO, head.seq)
                parent = json.loads(self.files[path].split(b"\n")[0])["parent"]
                self.files[path] = repolog.encode(head.seq, parent, head.state, "f" * 32)
            deleted.append(folder)
            return done

        with patch.object(SeafileClient, "batch_delete_files", restore_after_the_first), self.assertRaises(repolog.LogRolledBack):
            gc2.forget(self.client, self.rid, REPO, gc2.Report(), now=later)
        self.assertEqual(len(deleted), 1, deleted)

    def test_an_account_that_may_not_see_everything_deletes_no_staging_folder(self):
        folder = f"{REPO}/grs-tmp/0-abcd0123"
        self.client.mkdir_p(self.rid, folder)
        self.client.upload_file(self.rid, folder, "x", b"y", replace=False)
        repolog.commit(self.client, self.rid, REPO, lambda s: s, started_from=None)          # entry 1, so that the floor can rise above the folder's start
        late = self.entry_time(1) + 100 * DAY
        gc2.sweep(self.client, self.rid, REPO, gc2.Report(), now=late, folders=False)
        self.assertIn(f"{folder}/x", self.files)
        gc2.sweep(self.client, self.rid, REPO, gc2.Report(), now=late)
        self.assertNotIn(f"{folder}/x", self.files, "the owner's sweep takes it, so the run above had something to leave")

    def test_the_sweep_never_deletes_the_list_the_head_names_as_what_the_last_cleanup_saw(self):
        from dataclasses import replace
        listed = lists2.write_seen(self.client, self.rid, REPO, self.head().top + 1, {"refs/heads/main": "a" * 40})
        repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, seen=listed), started_from=None)
        repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, broken=()), started_from=None)          # one entry more, so that the floor rises above the list's start
        gc2.sweep(self.client, self.rid, REPO, gc2.Report(), now=self.entry_time(self.head().seq) + 100 * DAY)
        self.assertGreater(self.head().state.floor, int(listed.name.split("-")[1]), "the floor is above the list's start: only the head's naming keeps it")
        self.assertIn(f"{REPO}/lists2/{listed.name}", self.files)

    def test_the_record_of_the_last_cleanup_is_kept_although_a_retired_list_names_it(self):
        from dataclasses import replace
        listed = lists2.write_seen(self.client, self.rid, REPO, self.head().top + 1, {"refs/heads/main": "a" * 40})
        retired = lists2.write_list(self.client, self.rid, REPO, "replaced", self.head().top + 1, [f"lists2/{listed.name}"])
        repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, seen=listed, retired=s.retired + (repolog.Retired(retired[0], retired[1], "replaced", 1),)), started_from=None)
        report = gc2.Report()
        gc2.forget(self.client, self.rid, REPO, report, now=self.entry_time(self.head().seq) + 40 * DAY)
        self.assertIn(f"{REPO}/lists2/{listed.name}", self.files)
        self.assertIn(f"lists2/{listed.name} is named by the log again: left alone", report.notes or [])
        self.assertNotIn(retired[0], {r.name for r in self.head().state.retired}, "a name left alone on purpose keeps its list for ever")

    def test_a_name_held_by_two_retired_lists_is_waited_for_and_is_not_a_failure(self):
        """Round 12, P2-7: a pack retired by the upgrade and again by a take-in was a *note* (gc exit 1) until the second list was a month old."""
        from dataclasses import replace
        old = self.head().state.retired[0]
        names = [n for n in lists2.read_list(self.client, self.rid, REPO, old.name, old.sha256) if n.startswith("objects/pack/")]
        self.assertTrue(names)
        again = lists2.write_list(self.client, self.rid, REPO, "retired", self.head().top + 1, names[:1])
        repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, retired=s.retired + (repolog.Retired(again[0], again[1], "removed", self.head().top + 1),)), started_from=None)
        self.stub.mtimes[(self.rid, repolog.entry_path(REPO, self.head().seq))] = self.entry_time(0) + 20 * DAY          # the second list is 11 days old when the first is 31
        report = gc2.Report()
        gc2.forget(self.client, self.rid, REPO, report, now=self.entry_time(0) + 31 * DAY)
        self.assertFalse(report.notes, report.notes)
        self.assertTrue(report.waiting and "also held by a retired list" in report.waiting[0], report.waiting)

    def test_the_taken_in_name_stays_while_another_list_keeps_the_folder(self):
        """W726: two take-ins at once listed one folder; the first list went, the folder stayed for the second, and its name was forgotten: every push was refused as after a write of an older version."""
        from dataclasses import replace
        taken = self.head().state.taken_in
        again = lists2.write_list(self.client, self.rid, REPO, "retired", self.head().top + 1, [f"{taken[0]}/"])
        repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, retired=s.retired + (repolog.Retired(again[0], again[1], "removed", self.head().top + 1),)), started_from=None)
        self.stub.mtimes[(self.rid, repolog.entry_path(REPO, self.head().seq))] = self.entry_time(0) + 20 * DAY          # as in the test above
        gc2.forget(self.client, self.rid, REPO, gc2.Report(), now=self.entry_time(0) + 31 * DAY)
        self.assertEqual({r.name for r in self.head().state.retired}, {again[0]}, "the first list went")
        self.assertTrue([n for n in self.files if n.startswith(f"{REPO}/{taken[0]}")])
        self.assertEqual(self.head().state.taken_in, taken)

    def test_the_taken_in_name_leaves_with_its_folder(self):
        self.assertTrue(self.head().state.taken_in)
        gc2.gc(self.client, self.rid, REPO, now=self.entry_time() + 31 * DAY)
        self.assertEqual(self.head().state.taken_in, ())

    def test_the_merge_refuses_a_repository_a_newer_version_writes(self):
        from unittest.mock import patch
        with patch.object(repolog, "WRITE_SUPPORTED", 0), self.assertRaises(repolog.NewerFormat):
            gc2.merge_small(self.client, self.rid, REPO, gc2.Report(), threshold=1, freeze_bytes=10**12, max_pack_bytes=None, say=lambda t: None)


class ForgetTests(Gc2Case):
    def test_nothing_that_is_not_old_enough_is_touched(self):
        before = dict(self.files)
        report = gc2.gc(self.client, self.rid, REPO, now=self.entry_time() + 10 * DAY)
        self.assertEqual((report.forgotten, report.deleted, report.swept), (0, 0, 0))
        self.assertEqual(self.files, before)

    def test_a_month_later_the_old_copy_goes_and_the_repository_still_works(self):
        self.assertTrue(self.old_files())
        report = gc2.gc(self.client, self.rid, REPO, now=self.entry_time() + 31 * DAY)
        self.assertEqual(report.forgotten, 1)
        self.assertEqual(self.old_files(), [], "the old packs are gone")
        self.assertFalse([p for p in self.files if "/refs.pre2-" in p], "the renamed ref folder is gone")
        self.assertIn(f"{REPO}/objects/pack/{fence2.PLACEHOLDER_STEM}.pack", self.files, "the placeholder stays for ever")
        self.assertIn(f"{REPO}/refs/heads/{fence2.MARKER_NAME}", self.files)
        self.assertEqual(self.head().state.retired, ())
        self.clone_ok()
        again = gc2.gc(self.client, self.rid, REPO, now=self.entry_time() + 32 * DAY)
        self.assertEqual((again.forgotten, again.deleted), (0, 0))

    def test_a_non_owner_leaves_a_list_that_names_a_folder_for_the_owner_and_says_so(self):
        """W15 (measured on Pro 13.0.29, Z29): a folder delete by an account that is not the owner can remove what it cannot see."""
        report = gc2.gc(self.client, self.rid, REPO, now=self.entry_time() + 31 * DAY, folders=False)
        self.assertTrue([p for p in self.files if "/refs.pre2-" in p], "the renamed ref folder was left")
        self.assertTrue(self.old_files(), "and so was everything the same list names: nothing is half done")
        self.assertEqual([text.split(" name a folder")[0] for text in report.waiting or [] if "only the library's owner" in text], ["1 retired list(s)"])
        self.assertNotIn("deleting", {r.kind for r in self.head().state.retired}, "a list left for the owner was marked for deleting")
        self.assertFalse(report.notes, "waiting for the owner is not a problem: the exit code stays 0")
        gc2.gc(self.client, self.rid, REPO, now=self.entry_time() + 32 * DAY)             # the owner's gc
        self.assertEqual(self.old_files(), [])
        self.assertFalse([p for p in self.files if "/refs.pre2-" in p])

    def test_the_entry_that_stops_naming_the_files_is_written_before_any_is_deleted(self):
        seen = []
        real = gc2._delete

        def watch(client, rid, path, report, *, before=None):
            seen.append((path, self.head().state.retired))          # what the log says at the moment of each delete
            return real(client, rid, path, report, before=before)

        from unittest.mock import patch
        with patch.object(gc2, "_delete", watch):
            gc2.gc(self.client, self.rid, REPO, now=self.entry_time() + 31 * DAY)
        self.assertTrue(seen)
        files = [retired for path, retired in seen if "/lists2/" not in path]
        self.assertTrue(files)
        self.assertTrue(all(retired and all(r.kind == "deleting" for r in retired) for retired in files), "every delete came after the entry that makes the list 'deleting'")
        lists = [retired for path, retired in seen if "/lists2/" in path]
        self.assertTrue(all(retired == () for retired in lists), "the list file goes only after the entry that drops it")

    def test_a_list_that_cannot_be_read_stops_forgetting_and_says_so(self):
        name = self.head().state.retired[0].name
        del self.files[f"{REPO}/lists2/{name}"]
        before = dict(self.files)
        report = gc2.gc(self.client, self.rid, REPO, now=self.entry_time() + 31 * DAY)
        self.assertEqual(self.files, before)
        self.assertIn("could not be read", gc2.summary(report))

    def test_a_list_cannot_make_the_tool_delete_a_name_outside_the_allowed_ones(self):
        item = self.head().state.retired[0]
        names = lists2.read_list(self.client, self.rid, REPO, item.name, item.sha256) + ["refs/heads/main", "../x", "log/0/0000000000", "objects/pack2/../../x"]
        name, digest = lists2.write_list(self.client, self.rid, REPO, "retired", 0, names)

        def swap(state):
            return repolog.State(refs=state.refs, head=state.head, object_format=state.object_format, packs=state.packs,
                                 retired=(repolog.Retired(name, digest, "removed", 0),), taken_in=state.taken_in)

        repolog.commit(self.client, self.rid, REPO, swap, started_from=None)
        report = gc2.gc(self.client, self.rid, REPO, now=self.entry_time() + 31 * DAY)
        self.assertIn(f"{REPO}/log/0/0000000000", self.files)
        self.assertGreaterEqual(len([n for n in report.notes or [] if "not a name this tool deletes" in n]), 4)
        self.assertEqual(self.old_files(), [], "the legitimate names in the same list were still deleted")

    def test_a_large_file_is_not_deleted_while_the_indexes_cannot_be_read(self):
        from unittest.mock import patch
        sha = "ab" * 32
        leaf = f"{sha}-0-{'c' * 8}"
        self.files[f"{REPO}/payload2/ab/{leaf}"] = b"large"
        name, digest = lists2.write_list(self.client, self.rid, REPO, "retired", 0, [f"payload2/ab/{leaf}"])

        def swap(state):
            return repolog.State(refs=state.refs, head=state.head, object_format=state.object_format, packs=state.packs,
                                 retired=(repolog.Retired(name, digest, "removed", 0),), taken_in=state.taken_in)

        repolog.commit(self.client, self.rid, REPO, swap, started_from=None)
        later = self.entry_time() + 31 * DAY
        report = gc2.Report()
        with patch.object(gc2.payload2, "read_listing", side_effect=ValueError("damaged")):
            gc2.forget(self.client, self.rid, REPO, report, now=later)
        self.assertIn(f"{REPO}/payload2/ab/{leaf}", self.files)
        self.assertTrue(any("indexes could not be read (damaged); no large file was deleted" in n for n in report.notes), report.notes)

    def test_an_entry_whose_outcome_is_unknown_deletes_nothing(self):
        from unittest.mock import patch
        before = self.old_files()
        report = gc2.Report()
        with patch.object(gc2.repolog, "commit", side_effect=repolog.OutcomeUnknown("entry 9 was sent and could not be read back")):
            gc2.forget(self.client, self.rid, REPO, report, now=self.entry_time() + 31 * DAY)
        self.assertEqual((self.old_files(), report.deleted), (before, 0))
        self.assertIn("entry 9 was sent and could not be read back", report.notes)

    def test_a_live_pack_named_in_a_list_is_left_alone(self):
        live = self.head().state.packs[0].name
        name, digest = lists2.write_list(self.client, self.rid, REPO, "retired", 0, [f"objects/pack2/{live}"])

        def swap(state):
            return repolog.State(refs=state.refs, head=state.head, object_format=state.object_format, packs=state.packs,
                                 retired=(repolog.Retired(name, digest, "removed", 0),), taken_in=state.taken_in)

        repolog.commit(self.client, self.rid, REPO, swap, started_from=None)
        report = gc2.gc(self.client, self.rid, REPO, now=self.entry_time() + 31 * DAY)
        self.assertIn(f"{REPO}/objects/pack2/{live}", self.files)
        self.assertIn(f"objects/pack2/{live} is named by the log again: left alone", report.notes or [])
        self.assertEqual(self.head().state.retired, (), "a name left alone on purpose keeps its list for ever")
        self.clone_ok()

    def test_a_damaged_list_is_never_forgotten(self):
        item = self.head().state.retired[0]

        def damage(state):
            return repolog.State(refs=state.refs, head=state.head, object_format=state.object_format, packs=state.packs,
                                 retired=(repolog.Retired(item.name, item.sha256, "damaged", 0),), taken_in=state.taken_in)

        repolog.commit(self.client, self.rid, REPO, damage, started_from=None)
        before = {k: v for k, v in self.files.items() if "/log/" not in k}
        gc2.gc(self.client, self.rid, REPO, now=self.entry_time() + 3650 * DAY)
        self.assertEqual({k: v for k, v in self.files.items() if "/log/" not in k}, before, "no file but a log entry changed")

    def test_a_delete_that_fails_leaves_the_list_deleting_and_the_next_run_finishes_it(self):
        """Second review round A2: a list is dropped only when a fresh listing shows everything it named gone, so a failed or killed delete is retried."""
        real = gc2._delete
        calls = []

        def flaky(client, rid, path, report, *, before=None):
            calls.append(path)
            if len(calls) == 1:
                return False                                       # the first delete of the run fails
            return real(client, rid, path, report, before=before)

        from unittest.mock import patch
        with patch.object(gc2, "_delete", flaky):
            report = gc2.gc(self.client, self.rid, REPO, now=self.entry_time() + 31 * DAY)
        self.assertTrue(any("could not be deleted" in n and "next gc tries again" in n for n in report.notes or []), report.notes)
        self.assertIn("deleting", [r.kind for r in self.head().state.retired], "the list stays")
        again = gc2.gc(self.client, self.rid, REPO, now=self.entry_time() + 32 * DAY)
        self.assertEqual([r.kind for r in self.head().state.retired], [], "the next run deleted the rest and dropped the list")
        self.assertGreaterEqual(again.forgotten, 1)
        self.assertEqual(self.old_files(), [])

    def test_a_list_file_that_could_not_be_deleted_is_said(self):
        real = gc2._delete

        def no_list_file(client, rid, path, report, *, before=None):
            return False if "/lists2/" in path else real(client, rid, path, report, before=before)

        from unittest.mock import patch
        with patch.object(gc2, "_delete", no_list_file):
            report = gc2.gc(self.client, self.rid, REPO, now=self.entry_time() + 31 * DAY)
        self.assertTrue(any("the list file" in n and "could not be deleted" in n for n in report.notes or []), report.notes)


class SweepTests(Gc2Case):
    def test_an_upload_nobody_named_is_swept_once_its_start_is_below_a_floor_over_90_days_old(self):
        orphan = "pack-" + "ab" * 20 + "-0-deadbeef.pack"
        young = "pack-" + "cd" * 20 + "-9-deadbeef.pack"
        self.client.upload_file(self.rid, f"{REPO}/objects/pack2", orphan, b"orphan", replace=False)
        self.client.upload_file(self.rid, f"{REPO}/objects/pack2", young, b"young", replace=False)
        named = [p.name for p in self.head().state.packs]
        report = gc2.gc(self.client, self.rid, REPO, now=self.entry_time() + 100 * DAY)
        self.assertEqual(report.swept, 1)
        self.assertNotIn(f"{REPO}/objects/pack2/{orphan}", self.files)
        self.assertIn(f"{REPO}/objects/pack2/{young}", self.files, "started at or above the floor: left alone")
        for pack in named:
            self.assertIn(f"{REPO}/objects/pack2/{pack}", self.files)
        self.assertGreaterEqual(self.head().state.floor, 0)
        self.clone_ok()
        seq = self.head().seq
        gc2.gc(self.client, self.rid, REPO, now=self.entry_time() + 5 * DAY)
        self.assertEqual(self.head().seq, seq, "a gc that raises nothing wrote an entry")

    def test_r06_sweep_keeps_non_canonical_names_and_wrong_shard_files(self):
        orphan = "pack-" + "ab" * 20 + "-0-deadbeef.pack"
        not_pack_idx = "notes-0-deadbeef.idx"
        not_pack_bin = "customer-0-12345678.pack"
        wrong_shard = f"payload2/aa/{'b' * 64}-0-deadbeef"
        for rel in (f"objects/pack2/{orphan}", f"objects/pack2/{not_pack_idx}", f"objects/pack2/{not_pack_bin}"):
            self.client.upload_file(self.rid, f"{REPO}/objects/pack2", rel.rsplit("/", 1)[-1], b"x", replace=False)
        self.client.mkdir_p(self.rid, f"{REPO}/payload2/aa")
        self.client.upload_file(self.rid, f"{REPO}/payload2/aa", wrong_shard.rsplit("/", 1)[-1], b"x", replace=False)
        report = gc2.gc(self.client, self.rid, REPO, now=self.entry_time() + 100 * DAY)
        self.assertEqual(report.swept, 1)
        self.assertNotIn(f"{REPO}/objects/pack2/{orphan}", self.files)
        for kept in (f"objects/pack2/{not_pack_idx}", f"objects/pack2/{not_pack_bin}", wrong_shard):
            self.assertIn(f"{REPO}/{kept}", self.files)

    def test_the_floor_waits_for_the_clock_of_the_machine_that_wrote_the_entry(self):
        orphan = "pack-" + "ab" * 20 + "-0-deadbeef.pack"
        self.client.upload_file(self.rid, f"{REPO}/objects/pack2", orphan, b"orphan", replace=False)
        for _ in range(3):          # an entry above 0, or the floor would be 0 either way
            repolog.commit(self.client, self.rid, REPO, lambda state: state, started_from=None)
        when = self.entry_time(self.head().seq) + 100 * DAY
        from unittest.mock import patch
        with patch.object(repolog, "entry_at", return_value=when - DAY):          # that machine says a day ago
            report = gc2.gc(self.client, self.rid, REPO, now=when)
        self.assertEqual((report.swept, self.head().state.floor), (0, 0))
        self.assertIn(f"{REPO}/objects/pack2/{orphan}", self.files)
        self.assertTrue([w for w in report.waiting or [] if "this machine's clock does not" in w], report.waiting)

    def test_a_damaged_older_entry_is_named(self):
        """W755: `gc` said "gc failed:" and nothing more, each time, and nothing named the file."""
        for _ in range(3):
            repolog.commit(self.client, self.rid, REPO, lambda state: state, started_from=None)
        path = repolog.entry_path(REPO, 1)
        self.files[path] = b"x" * len(self.files[path])
        self.stub.listing_cache.clear()
        with self.assertRaisesRegex(repolog.LogDamaged, "log entry 1 .*history of the file.*" + path):
            repolog.entry_at(self.client, self.rid, REPO, 1)

    def test_what_a_live_retired_list_names_is_not_swept_and_its_twin_that_nothing_names_is(self):
        """Round 12, P5-14 (E1, E2): the sweep compared bare names with whole paths, so the fix of P2-1 in ``gc2.sweep`` had no test.  A pack, a large-file upload and a list file a retired list names
        stay (below the floor, inside the hold); the same kinds of file nothing names go."""
        from dataclasses import replace
        sha = "ab" * 32
        kept = {"pack": "pack-" + "ab" * 20 + "-0-deadbeef.pack", "large": f"{sha}-0-deadbeef"}
        gone = {"pack": "pack-" + "cd" * 20 + "-0-deadbeef.pack", "large": f"{'cd' * 32}-0-deadbeef"}
        held_list = "retired-0-deadbeef"
        for names in (kept, gone):
            self.client.upload_file(self.rid, f"{REPO}/objects/pack2", names["pack"], b"x", replace=False)
            self.client.upload_file(self.rid, f"{REPO}/payload2/{names['large'][:2]}", names["large"], b"x", replace=False)
        self.client.upload_file(self.rid, f"{REPO}/lists2", held_list, b"{}", replace=False)
        self.client.upload_file(self.rid, f"{REPO}/lists2", "retired-0-feedface", b"{}", replace=False)
        top = self.head().top + 1
        named = [f"objects/pack2/{kept['pack']}", f"payload2/{kept['large'][:2]}/{kept['large']}", f"lists2/{held_list}"]
        listed = lists2.write_list(self.client, self.rid, REPO, "retired", top, named)
        for _ in range(3):
            repolog.commit(self.client, self.rid, REPO, lambda state: state, started_from=None)
        repolog.commit(self.client, self.rid, REPO, lambda state: replace(state, floor=self.head().seq, retired=state.retired + (repolog.Retired(listed[0], listed[1], "removed", self.head().seq),)), started_from=None)
        gc2.gc(self.client, self.rid, REPO, now=self.entry_time() + 5 * DAY)
        for what, path in (("pack", "objects/pack2/{}"), ("large", "payload2/{p}/{}")):
            self.assertIn(f"{REPO}/" + path.format(kept[what], p=kept[what][:2]), self.files, f"{what} a live retired list names is kept")
            self.assertNotIn(f"{REPO}/" + path.format(gone[what], p=gone[what][:2]), self.files, f"{what} nothing names is swept")
        self.assertIn(f"{REPO}/lists2/{held_list}", self.files)
        self.assertNotIn(f"{REPO}/lists2/retired-0-feedface", self.files)

    def test_a_numbered_copy_a_retried_upload_left_is_swept_by_the_rule_of_the_upload_it_copies(self):
        """Review of the classes B, C, M (W158): ``pack-...-0-deadbeef (1).idx`` stayed for ever, though the tool says a gc sweeps what nobody names."""
        orphan = "pack-" + "ab" * 20 + "-0-deadbeef"
        young = "pack-" + "cd" * 20 + "-9-deadbeef"
        folder = f"{REPO}/objects/pack2"
        for name in (f"{orphan}.pack", f"{orphan} (1).idx", f"{orphan} (2).idx", f"{young} (1).idx"):
            self.client.upload_file(self.rid, folder, name, b"x", replace=False)
        report = gc2.gc(self.client, self.rid, REPO, now=self.entry_time() + 100 * DAY)
        self.assertEqual(report.swept, 3)
        self.assertEqual(sorted(n.rpartition("/")[2] for n in self.files if n.startswith(folder) and ("ab" * 20 in n or "cd" * 20 in n)), [f"{young} (1).idx"])

    def test_a_numbered_copy_of_an_old_name_pack_is_swept_and_the_named_original_is_not(self):
        """Round 12, P2-11: ``upgrade`` copies old packs under their old names; a numbered copy of one carries no start number, so nothing ever took it."""
        original = "pack-" + "ab" * 20
        stranger = "pack-" + "cd" * 20
        folder = f"{REPO}/objects/pack2"
        for name in (f"{original}.pack", f"{original} (1).pack", f"{original} (2).idx", f"{stranger}.pack"):
            self.client.upload_file(self.rid, folder, name, b"x", replace=False)
        report = gc2.gc(self.client, self.rid, REPO, now=self.entry_time() + 100 * DAY)
        self.assertEqual(report.swept, 2)
        left = sorted(n.rpartition("/")[2] for n in self.files if n.startswith(folder) and ("ab" * 20 in n or "cd" * 20 in n))
        self.assertEqual(left, [f"{original}.pack", f"{stranger}.pack"], "only the numbered copies go: a plain name nobody names is not this rule's")

    def test_the_copy_a_lost_race_left_in_the_log_is_swept_and_the_entries_are_not(self):
        """Round 12, P1-10: every lost race left ``0000000NNN (1)`` in the log folder for ever."""
        top = self.head().top
        folder = repolog.entry_path(REPO, top).rpartition("/")[0]
        leaf = f"{top:010d}"
        self.client.upload_file(self.rid, folder, leaf, b"someone else's", replace=False)          # taken: the server numbers it
        numbered = [n for n in self.files if n.startswith(f"{folder}/") and "(" in n]
        self.assertTrue(numbered, "the stub numbered the copy")
        before = repolog.read_head(self.client, self.rid, REPO)
        report = gc2.gc(self.client, self.rid, REPO, now=self.entry_time() + 5 * DAY)
        self.assertFalse([n for n in self.files if n.startswith(f"{folder}/") and "(" in n])
        self.assertIn(f"{folder}/{leaf}", self.files)
        self.assertEqual(repolog.read_head(self.client, self.rid, REPO).digest, before.digest)
        self.assertGreaterEqual(report.swept, 1)

    def test_the_floor_rises_when_more_than_a_window_of_entries_were_written_in_90_days(self):
        # Review F9: the sweep read only the newest entries, so a busy repository never saw an old one and its floor stayed where it was.
        for _ in range(5):
            repolog.commit(self.client, self.rid, REPO, lambda state: state, started_from=None)
        top = self.head().seq
        now = self.entry_time() + 5 * DAY
        for n in range(0, 3):
            self.stub.mtimes[(self.rid, repolog.entry_path(REPO, n))] = now - 100 * DAY
        orphan = "pack-" + "ab" * 20 + "-1-deadbeef.pack"
        self.client.upload_file(self.rid, f"{REPO}/objects/pack2", orphan, b"orphan", replace=False)
        old_window = gc2.SWEEP_WINDOW
        gc2.SWEEP_WINDOW = 2
        from unittest import mock
        try:
            self.assertGreater(top, 4)
            with mock.patch.object(repolog, "entry_at", lambda *a, **k: 0):          # the mtimes were set by hand; the entries' own clocks are real
                report = gc2.gc(self.client, self.rid, REPO, now=now)
        finally:
            gc2.SWEEP_WINDOW = old_window
        self.assertEqual(self.head().state.floor, 2)
        self.assertEqual(report.swept, 1)
        self.assertNotIn(f"{REPO}/objects/pack2/{orphan}", self.files)

    def test_an_orphan_below_a_floor_raised_earlier_is_swept_even_when_no_entry_is_old_today(self):
        """Second review round X3: `sweep` returned as soon as no entry was 90 days old, so a floor already raised never swept what started below it."""
        from dataclasses import replace
        for _ in range(4):
            repolog.commit(self.client, self.rid, REPO, lambda state: state, started_from=None)
        repolog.commit(self.client, self.rid, REPO, lambda state: replace(state, floor=3), started_from=None)
        orphan = "pack-" + "ab" * 20 + "-1-deadbeef.pack"
        self.client.upload_file(self.rid, f"{REPO}/objects/pack2", orphan, b"orphan", replace=False)
        report = gc2.gc(self.client, self.rid, REPO, now=self.entry_time() + 5 * DAY)
        self.assertEqual(report.swept, 1)
        self.assertNotIn(f"{REPO}/objects/pack2/{orphan}", self.files)

    def test_nothing_is_swept_while_every_entry_is_young(self):
        orphan = "pack-" + "ab" * 20 + "-0-deadbeef.pack"
        self.client.upload_file(self.rid, f"{REPO}/objects/pack2", orphan, b"orphan", replace=False)
        report = gc2.gc(self.client, self.rid, REPO, now=self.entry_time() + 5 * DAY)
        self.assertEqual(report.swept, 0)
        self.assertIn(f"{REPO}/objects/pack2/{orphan}", self.files)


if __name__ == "__main__":
    unittest.main()
    _ = json


class MergeTests(unittest.TestCase):
    """Many small packs become one; the old ones are replaced, kept a day, then deleted."""

    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls._tmp = tempfile.TemporaryDirectory(prefix="grs-merge-")
        cls.work = pathlib.Path(cls._tmp.name)
        cls.env = make_helper_env(cls.work / "bin", cls.stub.base_url, REPO_ROOT)

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()
        cls._tmp.cleanup()

    def setUp(self):
        self.stub.reset()
        self.client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        self.rid = self.client.get_repo_id("testlib")
        self.files = self.stub.files.setdefault(self.rid, {})
        self.stub.dirs.setdefault(self.rid, set()).add(f"{REPO}/lists2")          # a server keeps a folder whose last file goes
        self.src = init_repo(self.work / f"src-{self.id().rsplit('.', 1)[-1]}", self.env)
        run_git(["remote", "add", "origin", URL], self.src, self.env)
        for i in range(5):
            commit_file(self.src, f"f{i}.txt", f"{i}\n", f"c{i}", self.env)
            run_git(["push", "origin", "main"], self.src, self.env)

    def head(self) -> repolog.Head:
        found = repolog.read_head(self.client, self.rid, REPO)
        assert found is not None
        return found

    def test_a_merge_whose_packs_another_run_replaced_meanwhile_changes_nothing(self):
        """Surviving mutation M3: what a merge replaces must still be named by the entry it writes on."""
        from unittest.mock import patch
        from dataclasses import replace
        real = lists2.write_list
        gone: "list[str]" = []

        def after_another_gc(client, repo_id, base, kind, start, names, *a, **k):
            result = real(client, repo_id, base, kind, start, names, *a, **k)
            if kind == "replaced" and not gone:
                gone.append(self.head().state.packs[0].name)
                repolog.commit(client, repo_id, base, lambda state: replace(state, packs=tuple(p for p in state.packs if p.name != gone[0])), started_from=None)
            return result

        report = gc2.Report()
        with patch.object(gc2.lists2, "write_list", after_another_gc):
            gc2.merge_small(self.client, self.rid, REPO, report, threshold=3, freeze_bytes=10 ** 9, max_pack_bytes=None, say=lambda text: None)
        self.assertEqual(report.merged, 0)
        self.assertTrue(any("already replaced some of these packs" in note for note in report.notes), report.notes)
        self.assertNotIn(gone[0], {p.name for p in self.head().state.packs})

    def test_a_push_of_an_older_version_that_lands_meanwhile_takes_nothing_out_of_use(self):
        """Upgrade review 2026-12-25, 2: asked again just before the entry."""
        from unittest.mock import patch
        real = lists2.write_list

        def then_a_push(*args, **kwargs):
            self.files[f"{REPO}/refs/heads/topic"] = run_git(["rev-parse", "main"], self.src, self.env).stdout.strip().encode() + b"\n"
            return real(*args, **kwargs)
        before = self.head().seq
        with patch.object(gc2.lists2, "write_list", then_a_push), self.assertRaises(fence2.WorkWaiting):
            gc2.gc(self.client, self.rid, REPO, threshold=3, freeze_bytes=10 ** 9)
        self.assertEqual(self.head().seq, before)

    def test_a_merge_that_cannot_prove_the_new_pack_changes_nothing(self):
        """Each proof between reading the small packs and the entry that stops naming them, failing alone (no test reached them)."""
        from types import SimpleNamespace
        from unittest.mock import patch
        before, download, checked = self.head().seq, self.client.download_file_to, git_util.run_git_checked

        def other_bytes(repo, path, dest, *a, **k):
            ok = download(repo, path, dest, *a, **k)
            if pathlib.Path(dest).name.startswith("back-"):
                pathlib.Path(dest).write_bytes(b"something else")
            return ok

        def not_there(repo, path, dest, *a, **k):
            return False if pathlib.Path(dest).name.startswith("back-") else download(repo, path, dest, *a, **k)

        def one_object_short(cmd, *a, **k):
            done = checked(cmd, *a, **k)
            return SimpleNamespace(stdout=done.stdout.split(b"\n", 1)[1]) if "show-index" in cmd else done

        class OtherHashes(upgrade2.Walk):
            def add(self, *a, **k):
                super().add(*a, **k)
                self.hashes = dict.fromkeys(self.hashes, "0" * 64)
        for why, broken in (("is not what was uploaded", patch.object(self.client, "download_file_to", other_bytes)),
                            ("could not be read back", patch.object(self.client, "download_file_to", not_there)),
                            ("the merged pack holds", patch.object(git_util, "run_git_checked", one_object_short)),
                            ("does not hash to its record", patch.object(upgrade2, "Walk", OtherHashes))):
            with self.subTest(why), broken:
                report = gc2.Report()
                gc2.merge_small(self.client, self.rid, REPO, report, threshold=3, freeze_bytes=10 ** 9, max_pack_bytes=None, say=lambda text: None)
                self.assertIn(why, " ".join(report.notes or []))
                self.assertEqual((report.merged, self.head().seq), (0, before))

    def test_five_small_packs_become_one_and_nothing_is_lost(self):
        self.assertEqual(len(self.head().state.packs), 5)
        report = gc2.gc(self.client, self.rid, REPO, threshold=3, freeze_bytes=10 ** 9)
        self.assertEqual(report.merged, 5)
        state = self.head().state
        self.assertEqual(len(state.packs), 1)
        self.assertEqual([r.kind for r in state.retired], ["replaced"])
        dst = self.work / f"clone-{self.id().rsplit('.', 1)[-1]}"
        run_git(["clone", URL, str(dst)], self.work, self.env)
        self.assertEqual(run_git(["rev-list", "--count", "HEAD"], dst, self.env).stdout.strip(), "5")
        run_git(["fsck", "--connectivity-only"], dst, self.env)
        self.assertEqual(len([p for p in self.files if p.startswith(f"{REPO}/objects/pack2/") and p.endswith(".pack")]), 6, "the old packs stay for a day")

    def test_the_replaced_packs_are_deleted_a_day_later_and_the_clone_still_works(self):
        gc2.gc(self.client, self.rid, REPO, threshold=3, freeze_bytes=10 ** 9)
        times = gc2._entry_times(self.client, self.rid, REPO, {self.head().seq})
        later = max(times.values()) + 2 * DAY
        report = gc2.gc(self.client, self.rid, REPO, now=later, threshold=3, freeze_bytes=10 ** 9)
        self.assertEqual(report.forgotten, 1)
        self.assertEqual(len([p for p in self.files if p.startswith(f"{REPO}/objects/pack2/") and p.endswith(".pack")]), 1)
        dst = self.work / f"clone2-{self.id().rsplit('.', 1)[-1]}"
        run_git(["clone", URL, str(dst)], self.work, self.env)
        self.assertEqual(run_git(["rev-list", "--count", "HEAD"], dst, self.env).stdout.strip(), "5")

    def test_a_merge_leaves_no_downloaded_pack_in_the_temporary_folder(self):
        """git writes packs read-only, and Windows does not delete a read-only file: gigabytes stayed behind after every merge."""
        import tempfile as temp
        from unittest.mock import patch
        scratch = self.work / f"scratch-{self.id().rsplit('.', 1)[-1]}"
        scratch.mkdir()
        with patch.object(temp, "tempdir", str(scratch)):
            report = gc2.gc(self.client, self.rid, REPO, threshold=3, freeze_bytes=10 ** 9)
        self.assertEqual(report.merged, 5)
        self.assertEqual([p.name for p in scratch.iterdir()], [])

    def test_what_a_set_aside_retired_list_may_have_named_is_not_swept_at_once(self):
        """Round 8, R5-1 and R5-8: ``repair`` set a lost list aside, and the next ``gc`` deleted the packs it had named, though they were still inside their hold; and a lost *damaged* list stopped gc."""
        from git_remote_seafile import repair2
        gc2.gc(self.client, self.rid, REPO, threshold=3, freeze_bytes=10 ** 9)
        retired = self.head().state.retired
        olds = [n for n in self.files if n.startswith(f"{REPO}/objects/pack2/")]
        for item in retired:
            del self.files[f"{REPO}/lists2/{item.name}"]
        repair2.repair(self.client, self.rid, REPO)
        late = gc2._entry_times(self.client, self.rid, REPO, {self.head().seq}); later = max(late.values()) + 100 * DAY
        for stub_key in list(self.stub.mtimes):
            if stub_key[0] == self.rid and "/log/" in stub_key[1]:
                self.stub.mtimes[stub_key] = later - 100 * DAY
        gc2.gc(self.client, self.rid, REPO, now=later)
        self.assertEqual(sorted(n for n in self.files if n.startswith(f"{REPO}/objects/pack2/")), sorted(olds), "nothing the lost list may have named was swept")
        damaged = [r for r in self.head().state.retired if r.kind == "damaged"]
        self.assertEqual(len(damaged), 1)
        del self.files[f"{REPO}/lists2/{damaged[0].name}"]          # the set-aside record itself is lost
        stopped = gc2.gc(self.client, self.rid, REPO, now=later)
        self.assertTrue(any("could not be read" in note for note in (stopped.notes or [])), stopped.notes)
        repair2.repair(self.client, self.rid, REPO)
        after = gc2.gc(self.client, self.rid, REPO, now=later)
        self.assertFalse(any("could not be read" in note for note in (after.notes or [])), after.notes)
        self.assertEqual(sorted(n for n in self.files if n.startswith(f"{REPO}/objects/pack2/")), sorted(olds))

    def test_the_guard_of_a_set_aside_list_covers_the_entry_that_retired_it(self):
        """An upload of entry N starts AT N: ``unread_before`` must be above the highest ``since``, or the sweep takes the pack of that very entry (round 10, R10-2)."""
        from git_remote_seafile import repair2
        gc2.gc(self.client, self.rid, REPO, threshold=3, freeze_bytes=10 ** 9)
        gone = [r for r in self.head().state.retired]
        self.assertTrue(gone)
        for item in gone:
            del self.files[f"{REPO}/lists2/{item.name}"]
        repair2.repair(self.client, self.rid, REPO)
        guard = gc2._unread_before(self.client, self.rid, REPO, self.head().state)
        self.assertGreater(guard, max(r.since for r in gone))
        self.assertTrue(guard, "a guard of entry 0 must not read as no guard")

    def test_a_guard_an_old_repair_wrote_as_since_still_covers_that_entry(self):
        """Round 12, P1-13 (W210): an rc8 to rc11 ``repair`` wrote ``unread_before`` = ``since``; an upload that started AT ``since`` must stay."""
        from unittest.mock import patch
        from git_remote_seafile import lists2, repair2
        gc2.gc(self.client, self.rid, REPO, threshold=3, freeze_bytes=10 ** 9)
        gone = list(self.head().state.retired)
        for item in gone:
            del self.files[f"{REPO}/lists2/{item.name}"]
        repair2.repair(self.client, self.rid, REPO)
        since = max(r.since for r in gone)
        with patch.object(lists2, "read_body", lambda *a, **k: {"unread_before": [str(since)]}):
            self.assertEqual(gc2._unread_before(self.client, self.rid, REPO, self.head().state), since + 1)

    def test_a_guard_of_another_shape_is_refused_not_read_as_a_lower_one(self):
        """Round 12, P5-12: ``"150"`` read as 5 and ``[150]`` as 0 lowered a delete guard instead of stopping the sweep."""
        from unittest.mock import patch
        from git_remote_seafile import lists2, repair2
        gc2.gc(self.client, self.rid, REPO, threshold=3, freeze_bytes=10 ** 9)
        for item in list(self.head().state.retired):
            del self.files[f"{REPO}/lists2/{item.name}"]
        repair2.repair(self.client, self.rid, REPO)
        state = self.head().state
        for shape in ("150", [150], ["15x"], 150):
            with patch.object(lists2, "read_body", lambda *a, _s=shape, **k: {"unread_before": _s}):
                with self.assertRaises(lists2.DamagedList, msg=repr(shape)):
                    gc2._unread_before(self.client, self.rid, REPO, state)

    def test_fewer_packs_than_the_threshold_are_left_alone(self):
        before = dict(self.files)
        report = gc2.gc(self.client, self.rid, REPO, threshold=20, freeze_bytes=10 ** 9)
        self.assertEqual(report.merged, 0)
        self.assertEqual(self.files, before)

    def test_a_pack_that_does_not_hash_to_its_record_is_not_merged(self):
        pack = self.head().state.packs[0].name
        path = f"{REPO}/objects/pack2/{pack}"
        self.files[path] = b"x" * len(self.files[path])
        report = gc2.gc(self.client, self.rid, REPO, threshold=3, freeze_bytes=10 ** 9)
        self.assertEqual(report.merged, 0)
        self.assertTrue(report.notes)


class FullTests(unittest.TestCase):
    """``gc --full``: what no branch reaches goes into a pack kept a month, and nothing a branch reaches is touched."""

    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls._tmp = tempfile.TemporaryDirectory(prefix="grs-full-")
        cls.work = pathlib.Path(cls._tmp.name)
        cls.env = make_helper_env(cls.work / "bin", cls.stub.base_url, REPO_ROOT)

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
        run_git(["push", "origin", ":side"], self.src, self.env)               # the branch is deleted: its commit is reached by nothing

    def head(self) -> repolog.Head:
        found = repolog.read_head(self.client, self.rid, REPO)
        assert found is not None
        return found

    def test_the_commit_of_a_deleted_branch_moves_into_a_pack_that_is_kept_a_month(self):
        report = gc2.gc(self.client, self.rid, REPO, full_run=True)
        self.assertGreater(report.moved, 0)
        state = self.head().state
        self.assertEqual(sorted(r.kind for r in state.retired), ["removed", "replaced"])
        dst = self.work / f"clone-{self.tag}"
        run_git(["clone", URL, str(dst)], self.work, self.env)
        self.assertEqual(run_git(["rev-parse", "HEAD"], dst, self.env).stdout.strip(), run_git(["rev-parse", "main"], self.src, self.env).stdout.strip())
        self.assertNotEqual(run_git(["cat-file", "-e", self.side_tip], dst, self.env, check=False).returncode, 0, "the deleted branch's commit is not served")
        run_git(["fsck", "--connectivity-only"], dst, self.env)

    def test_a_push_of_an_older_version_that_lands_meanwhile_takes_nothing_out_of_use(self):
        """Upgrade review 2026-12-25, 2: asked again just before the entry."""
        from unittest.mock import patch
        real = lists2.write_list

        def then_a_push(*args, **kwargs):
            self.files[f"{REPO}/refs/heads/topic"] = run_git(["rev-parse", "main"], self.src, self.env).stdout.strip().encode() + b"\n"
            return real(*args, **kwargs)
        before = self.head().seq
        with patch.object(gc2.lists2, "write_list", then_a_push), self.assertRaises(fence2.WorkWaiting):
            gc2.gc(self.client, self.rid, REPO, full_run=True)
        self.assertEqual(self.head().seq, before)

    def test_packs_that_do_not_prove_everything_move_nothing(self):
        from unittest.mock import patch
        before = self.head().seq

        class OtherHashes(upgrade2.Walk):
            def add(self, *a, **k):
                super().add(*a, **k)
                self.hashes = dict.fromkeys(self.hashes, "0" * 64)

        class Unread(upgrade2.Walk):
            def add(self, *a, **k):
                raise upgrade2.UpgradeError("the download stopped")
        for why, broken in (("does not hash to its record", patch.object(upgrade2, "Walk", OtherHashes)), ("a packfile could not be read (the download stopped)", patch.object(upgrade2, "Walk", Unread)),
                            ("the live packs would not hold everything", patch.object(upgrade2.Walk, "incomplete", lambda walk, refs: list(refs)))):
            with self.subTest(why), broken:
                report = gc2.gc(self.client, self.rid, REPO, full_run=True)
                self.assertIn(why, " ".join(report.notes or []))
                self.assertEqual((report.moved, self.head().seq), (0, before))

    def test_a_new_pack_that_reads_back_wrong_moves_nothing(self):
        """Surviving mutation M7 of the second round: the read-back hash of every new pack is checked before the entry that names it."""
        from unittest.mock import patch
        before = self.head().seq
        real = self.client.download_file_to

        def wrong_back(repo, path, dest, *a, **k):
            ok = real(repo, path, dest, *a, **k)
            if "/back-" in str(dest) or str(dest).rsplit("/", 1)[-1].startswith("back-") or "back-" in str(dest).replace("\\", "/").rsplit("/", 1)[-1]:
                with open(dest, "ab") as fh:
                    fh.write(b"x")                                         # the server handed back something else
            return ok

        with patch.object(self.client, "download_file_to", wrong_back):
            report = gc2.gc(self.client, self.rid, REPO, full_run=True)
        self.assertEqual(report.moved, 0)
        self.assertTrue(any("could not be read back as uploaded" in note for note in report.notes), report.notes)
        self.assertEqual(self.head().seq, before, "no entry was written")

    def test_the_moved_objects_are_still_on_the_server_for_a_month_and_gone_after(self):
        gc2.gc(self.client, self.rid, REPO, full_run=True)
        times = gc2._entry_times(self.client, self.rid, REPO, {self.head().seq})
        t = max(times.values())
        removed = next(r for r in self.head().state.retired if r.kind == "removed")
        names = lists2.read_list(self.client, self.rid, REPO, removed.name, removed.sha256)
        gc2.gc(self.client, self.rid, REPO, now=t + 5 * DAY)
        self.assertTrue(all(f"{REPO}/{n}" in self.files for n in names), "kept after five days")
        gc2.gc(self.client, self.rid, REPO, now=t + 31 * DAY)
        self.assertTrue(all(f"{REPO}/{n}" not in self.files for n in names), "gone after a month")
        dst = self.work / f"clone2-{self.tag}"
        run_git(["clone", URL, str(dst)], self.work, self.env)

    def test_nothing_is_moved_while_a_branch_cannot_be_read_to_the_end(self):
        """W365: the walk stopped at the gap, so the branch's older history looked unused and was moved aside, to be deleted a month later."""
        from dataclasses import replace
        for name in ("b.txt", "c.txt"):
            commit_file(self.src, name, name + "\n", name, self.env)
            run_git(["push", "origin", "main"], self.src, self.env)
        head = self.head()
        middle = head.state.packs[-2].name
        repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, packs=tuple(p for p in s.packs if p.name != middle), broken=("refs/heads/main",)),
                       started_from=repolog.start_of(head))
        before = self.head().seq
        report = gc2.gc(self.client, self.rid, REPO, full_run=True)
        self.assertEqual(report.moved, 0)
        self.assertTrue(any("cannot be read to the end" in note for note in report.notes), report.notes)
        self.assertEqual(self.head().seq, before, "no entry was written")

    def test_live_packs_that_would_not_hold_everything_move_nothing(self):
        """The proof is a second walk, over a repository that holds only the new packs: whatever it misses stops the run before an upload."""
        from unittest.mock import patch
        before, files = self.head().seq, set(self.files)
        real = upgrade2.Walk.incomplete

        def incomplete(walk, refs):
            return {"refs/heads/main"} if "proof" in str(walk.bare) else real(walk, refs)

        with patch.object(upgrade2.Walk, "incomplete", incomplete):
            report = gc2.gc(self.client, self.rid, REPO, full_run=True)
        self.assertEqual((report.moved, self.head().seq, set(self.files)), (0, before, files))
        self.assertTrue([n for n in report.notes or [] if "nothing was moved (the ref that needs it: refs/heads/main;" in n], report.notes)

    def test_when_every_object_is_reached_nothing_changes(self):
        gc2.gc(self.client, self.rid, REPO, full_run=True)
        before = len(self.head().state.retired)
        report = gc2.gc(self.client, self.rid, REPO, full_run=True)
        self.assertEqual(report.moved, 0)
        self.assertEqual(len(self.head().state.retired), before)

    def test_a_push_that_lands_while_it_runs_makes_it_stop_without_harm(self):
        from unittest.mock import patch

        real = gc2.lists2.write_list
        once = []

        def push_meanwhile(*args, **kwargs):
            if not once:
                once.append(1)
                commit_file(self.src, "late.txt", "late\n", "late", self.env)
                run_git(["push", "origin", "main"], self.src, self.env)
            return real(*args, **kwargs)

        with patch.object(gc2.lists2, "write_list", push_meanwhile):
            report = gc2.gc(self.client, self.rid, REPO, full_run=True)
        self.assertEqual(report.moved, 0)
        self.assertTrue(report.notes)
        dst = self.work / f"clone3-{self.tag}"
        run_git(["clone", URL, str(dst)], self.work, self.env)
        self.assertTrue((dst / "late.txt").is_file())

    def test_r01_gc_full_retains_removed_pack_even_if_scandir_fails_on_staging(self):
        from unittest.mock import patch
        real_glob = pathlib.Path.glob

        def broken_glob(self_path, pattern):
            if str(self_path).replace("\\", "/").endswith("/removed"):
                raise PermissionError(13, "denied")
            return real_glob(self_path, pattern)

        with patch.object(pathlib.Path, "glob", broken_glob):
            report = gc2.gc(self.client, self.rid, REPO, full_run=True)
        self.assertGreater(report.moved, 0)
        self.assertIn("removed", [r.kind for r in self.head().state.retired])
