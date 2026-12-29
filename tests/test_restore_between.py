"""A library put back, or a second command finishing, between a command's work and the log entry that records it (design review 2026-12-25).

The entry names what the command made or found.  What it names is asked for again when it is written, and what the command concluded is
written only if it still holds."""

from __future__ import annotations

import ast
import contextlib
import hashlib
import io
import json
import pathlib
import sys
import time
import unittest
from dataclasses import replace
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import format1
import test_gc2
import test_two_writers
import test_upgrade2
from e2e_harness import commit_file, init_repo, run_git

from git_remote_seafile import fence2, gc2, lists2, payload2, repair2, repolog, upgrade2
from git_remote_seafile.client import ListedButUnreadableError, SeafileAPIError

DAY = 86400
REPO = test_two_writers.REPO
SHA = "ab" * 32


class ARepairThatLooksWholeIsJudgedAgain(test_two_writers._Two):
    def test_the_record_another_repair_confirmed_is_not_cleared(self):
        repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, broken=("refs/heads/other",)), started_from=None)
        empty = self.work / "nothing"
        init_repo(empty, self.env)
        did: "list[int]" = []
        real = repolog.commit

        def a_pack_is_lost_and_another_repair_runs(*a: Any, **k: Any) -> Any:
            if not did:
                did.append(1)
                victim = self.head().state.packs[1].name
                for name in (victim, victim[:-5] + ".idx"):
                    self.files.pop(f"{REPO}/objects/pack2/{name}")
                with self.inside(empty):
                    repair2.repair(self.client, self.rid, REPO)
                self.assertIn("refs/heads/other", self.head().state.broken)
            return real(*a, **k)

        with patch.object(repair2.repolog, "commit", a_pack_is_lost_and_another_repair_runs), self.inside(self.src):
            repair2.repair(self.client, self.rid, REPO)
        self.assertTrue(did, "the first repair wrote nothing: nothing happened in between")
        state = self.head().state
        present = {p.name for p in state.packs if f"{REPO}/objects/pack2/{p.name}" in self.files}
        self.assertEqual({p.name for p in state.packs}, present)
        cloned = run_git(["clone", "-q", "-b", "other", test_two_writers.URL, str(self.work / "whole")], self.work, self.env, check=False)
        self.assertTrue(cloned.returncode == 0 or "refs/heads/other" in state.broken, f"recorded as sound and cannot be cloned: {cloned.stderr}")


class NothingIsBuiltOnWhatIsMissing(test_two_writers._Two):
    """Opus review 2026-12-26: a push that found its pack gone was refused once, and the next one said up to date, or ok, over a repository that cannot be cloned."""

    def lose_a_pack(self) -> None:
        victim = self.head().state.packs[-1].name
        del self.files[f"{REPO}/objects/pack2/{victim}"]
        self.stub.listing_cache.clear()

    def test_no_push_answers_ok_or_up_to_date_over_it(self):
        self.lose_a_pack()
        for refspec in ("main", "main:refs/heads/copy", ":topic"):
            with self.subTest(refspec=refspec):
                pushed = run_git(["push", "origin", refspec], self.src, self.env, check=False)
                self.assertNotEqual(0, pushed.returncode, pushed.stderr)
                self.assertNotIn("up-to-date", pushed.stderr)
                self.assertIn("git-remote-seafile repair", pushed.stderr)

    def test_one_false_not_found_on_the_pack_folder_is_not_lost_data(self):
        real, said = self.client._ask_now, []

        class NotFound:
            status_code, text, headers = 404, "", {}

        def ask(url, *a, **k):
            if "objects/pack2" in url and "/dir/" in url and not said:
                said.append(url)
                return NotFound()
            return real(url, *a, **k)

        with patch.object(self.client, "_ask_now", ask):
            self.assertIsNone(repolog.something_named_is_gone(self.client, self.rid, REPO))
        self.assertTrue(said, "the folder was listed")

    def test_one_false_not_found_does_not_send_an_upload_that_landed_again(self):
        name = self.head().state.packs[-1].name
        size = self.head().state.packs[-1].size
        real, said = self.client._ask_now, []

        class NotFound:
            status_code, text, headers = 404, "", {}

        def ask(url, *a, **k):
            if "objects/pack2" in url and "/dir/" in url and not said:
                said.append(url)
                return NotFound()
            return real(url, *a, **k)

        with patch.object(self.client, "_ask_now", ask):
            self.assertTrue(self.client._landed_after_lost_answer(self.rid, f"{REPO}/objects/pack2", name, size))
        self.assertTrue(said, "the folder was listed")

    def once_not_found(self, fragment: str) -> "tuple[Any, list[str]]":
        """The client, with the next request whose address holds *fragment* answered "not found"."""
        real, said = self.client._ask_now, []

        class NotFound:
            status_code, text, headers = 404, "", {}

        def ask(url, *a, **k):
            if fragment in url and not said:
                said.append(url)
                return NotFound()
            return real(url, *a, **k)

        return patch.object(self.client, "_ask_now", ask), said

    def test_one_false_not_found_on_a_list_file_does_not_call_it_damaged(self):
        body = repolog.canonical_json({"format": 2, "names": []}).encode()
        self.files[f"{REPO}/lists2/retired-0-00000000"] = body
        self.stub.listing_cache.clear()
        patched, said = self.once_not_found("/file/")
        with patched:
            self.assertEqual(lists2.read_body(self.client, self.rid, REPO, "retired-0-00000000", hashlib.sha256(body).hexdigest())["names"], [])
        self.assertTrue(said)
        with patch.object(self.client, "get_file_bytes", return_value=None), self.assertRaises(ListedButUnreadableError):
            lists2.read_body(self.client, self.rid, REPO, "retired-0-00000000", "0" * 64)

    def test_one_false_not_found_on_an_old_lock_does_not_say_delete_it(self):
        self.files[f"{REPO}/.git-lock.d/abc.json"] = json.dumps({"holding": False, "timestamp": 1}).encode()
        self.stub.listing_cache.clear()
        patched, said = self.once_not_found("/file/")
        with patched:
            self.assertEqual(fence2.old_locks(self.client, self.rid, REPO), fence2.OldLocks())
        self.assertTrue(said)
        with patch.object(self.client, "get_file_bytes", return_value=None), self.assertRaises(ListedButUnreadableError):
            fence2.old_locks(self.client, self.rid, REPO)

    def test_one_false_not_found_on_a_folder_repair_reads_does_not_say_restore_it(self):
        patched, said = self.once_not_found("objects/pack2")
        with patched:
            self.assertTrue(repair2._listed_folder(self.client, self.rid, f"{REPO}/objects/pack2"))
        self.assertTrue(said)

    def test_a_cleanup_deletes_nothing(self):
        report = gc2.Report()
        gc2.merge_small(self.client, self.rid, REPO, report, threshold=2, freeze_bytes=10 ** 9)
        self.assertGreater(report.merged, 0)
        self.lose_a_pack()
        before = sorted(self.files)
        with self.assertRaisesRegex(repolog.LogError, "repair"):
            gc2.gc(self.client, self.rid, REPO, now=time.time() + 40 * DAY)
        self.assertEqual(before, sorted(self.files))

    def test_an_entry_written_above_a_gap_is_not_reported_as_done(self):
        repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, head="refs/heads/topic"), started_from=None)
        before = dict(self.files)
        repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, head="refs/heads/main"), started_from=None)
        real = repolog.append

        def append(*a: Any, **k: Any) -> Any:
            self.files.clear()
            self.files.update(before)
            self.stub.listing_cache.clear()
            return real(*a, **k)

        repolog.commit(self.client, self.rid, REPO, lambda s: s, started_from=None)
        before = dict(self.files)
        repolog.commit(self.client, self.rid, REPO, lambda s: s, started_from=None)
        with patch.object(repolog, "append", append), self.assertRaisesRegex(repolog.LogRolledBack, "does not count"):
            repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, head="refs/heads/topic"), started_from=None)
        self.assertIsNotNone(self.head(), "the log can still be read (W511)")


class AnEntryNamesOnlyListsThatAreThere(test_two_writers._Two):
    def restored_before_the_lists(self, real: Any) -> Any:
        def write(*a: Any, **k: Any) -> Any:
            before = dict(self.files)
            out = real(*a, **k)
            self.files.clear()
            self.files.update(before)
            return out
        return write

    def lists_named(self) -> "list[str]":
        state = self.head().state
        return [i.name for i in (*state.indexes, *state.retired, *((state.seen,) if state.seen else ()))]

    def assert_all_there(self) -> None:
        self.assertEqual([], [n for n in self.lists_named() if f"{REPO}/{lists2.FOLDER}/{n}" not in self.files])

    def test_a_merge_of_small_packs(self):
        with patch.object(lists2, "write_lists", self.restored_before_the_lists(lists2.write_lists)):
            report = gc2.Report()
            gc2.merge_small(self.client, self.rid, REPO, report, threshold=2, freeze_bytes=10 ** 9)
        self.assert_all_there()
        self.assertEqual(0, report.merged)

    def test_the_index_of_a_repaired_large_file(self):
        session = payload2.Session(self.client, self.rid, REPO)
        name = payload2.object_name(SHA, session.start)
        self.client.upload_file(self.rid, f"{REPO}/payload2/ab", name, b"xx", replace=False)
        session.note_uploaded(SHA, name)
        session.replaced.add(SHA)
        with patch.object(payload2.lists2, "write_list", self.restored_before_the_lists(lists2.write_list)):
            session.make_indexes()
        with self.assertRaises(repolog.LogError):
            session.list_replacements()
        self.assert_all_there()


class ARestoreAsTheEntryIsSentIsSaid(test_two_writers._Two):
    """The server takes no write on a condition, so a restore between the last check and the write cannot be stopped.  It is looked for right after, and never passed over as done."""

    def test_a_new_pack(self):
        def change(state: Any) -> Any:
            name = f"pack-{'cd' * 20}-9-0badf00d.pack"
            self.client.upload_file(self.rid, f"{REPO}/objects/pack2", name, b"pack", replace=False)
            return replace(state, packs=state.packs + (repolog.Pack(name, 4, "0" * 64),))

        before = [p for p in self.files if p.startswith(f"{REPO}/objects/pack2/")]
        real = repolog.append

        def append(*a: Any, **k: Any) -> Any:
            for path in [p for p in self.files if p.startswith(f"{REPO}/objects/pack2/") and p not in before]:
                del self.files[path]
            return real(*a, **k)

        with patch.object(repolog, "append", append), self.assertRaisesRegex(repolog.OutcomeUnknown, "repair"):
            repolog.commit(self.client, self.rid, REPO, change, started_from=None)

    def test_a_new_list(self):
        written = payload2.write_index(self.client, self.rid, REPO, 9, [payload2.object_name(SHA, 9)])
        real = repolog.append

        def append(*a: Any, **k: Any) -> Any:
            del self.files[f"{REPO}/{lists2.FOLDER}/{written.name}"]
            return real(*a, **k)

        with patch.object(repolog, "append", append), self.assertRaisesRegex(repolog.OutcomeUnknown, "repair"):
            repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, indexes=s.indexes + (written,)), started_from=None)

    def test_a_check_that_cannot_be_made_is_said_and_the_entry_stands(self):
        written = payload2.write_index(self.client, self.rid, REPO, 9, [payload2.object_name(SHA, 9)])
        real_append, real_list = repolog.append, self.client.list_dir_checked
        sent: "list[int]" = []

        def append(*a: Any, **k: Any) -> Any:
            sent.append(1)
            return real_append(*a, **k)

        def listing(repo_id: str, path: str, *a: Any, **k: Any) -> Any:
            if sent and path.endswith(f"/{lists2.FOLDER}"):
                raise SeafileAPIError("HTTP 502")
            return real_list(repo_id, path, *a, **k)

        said = io.StringIO()
        with patch.object(repolog, "append", append), patch.object(self.client, "list_dir_checked", listing), contextlib.redirect_stderr(said):
            repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, indexes=s.indexes + (written,)), started_from=None)
        self.assertIn("could not be checked", said.getvalue())
        self.assertIn(written, self.head().state.indexes)


class TheSharedReadSaysAbsentOnlyWhenTheFolderDoes(test_gc2.Gc2Case):
    def test_not_listed_is_none_no_bytes_is_empty_and_listed_but_not_arriving_raises(self):
        from git_remote_seafile.listing import file_of
        folder = f"{test_gc2.REPO}/probe"
        self.client.mkdir_p(self.rid, folder)
        self.client.upload_file(self.rid, folder, "empty", b"", replace=False)
        self.client.upload_file(self.rid, folder, "full", b"abc", replace=False)
        self.assertIsNone(file_of(self.client, self.rid, f"{folder}/none", max_bytes=10))
        self.assertEqual(file_of(self.client, self.rid, f"{folder}/empty", max_bytes=10), b"")
        with patch.object(self.client, "get_file_bytes", return_value=None):
            with self.assertRaises(ListedButUnreadableError):
                file_of(self.client, self.rid, f"{folder}/full", max_bytes=10)

    def test_a_folder_of_the_large_file_store_is_not_gone_after_one_not_found(self):
        from git_remote_seafile.blob import freshness, store as store_mod
        store = store_mod.Store(self.client, self.rid, "/s")
        self.client.mkdir_p(self.rid, "/s/blobs/ab")
        self.client.upload_file(self.rid, "/s/blobs/ab", "kept", b"x", replace=False)
        for listed in (store._listing, store._list_or_none):
            asked, said = NothingIsBuiltOnWhatIsMissing.once_not_found(self, "blobs/ab")
            with asked, self.assertRaises(freshness.NotFresh):
                listed("/s/blobs/ab", fresh=True)
            self.assertTrue(said, "setup: nothing was answered not found")
            self.assertIsNone(listed("/s/blobs/cd", fresh=True))


class AListedLargeFileIsStillThere(test_two_writers._Two):
    def uploaded(self, start: "int | None" = None) -> "tuple[payload2.Session, str]":
        """A run that has a large file to list: recorded as lost before, and uploaded again (or found where an earlier run left it)."""
        repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, lost=(SHA,)), started_from=None)
        session = payload2.Session(self.client, self.rid, REPO)
        name = payload2.object_name(SHA, session.start) if start is None else f"{SHA}-{start}-22222222"
        self.client.upload_file(self.rid, f"{REPO}/payload2/ab", name, b"xx", replace=False)
        session.note_uploaded(SHA, name)
        return session, f"{REPO}/payload2/ab/{name}"

    def refused(self, session: payload2.Session) -> None:
        entries = self.head().seq
        with self.assertRaises(payload2.PayloadNotListed):
            session.list_replacements()
        self.assertEqual((entries, (SHA,)), (self.head().seq, self.head().state.lost))

    def test_one_a_restore_took_is_not_listed_and_stays_lost(self):
        session, path = self.uploaded()
        del self.files[path]
        self.refused(session)

    def test_one_that_started_below_the_floor_is_not_listed(self):
        session, _path = self.uploaded(start=1)
        repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, floor=2), started_from=None)
        self.refused(session)

    def test_one_that_is_there_is_listed(self):
        session, _path = self.uploaded()
        self.assertTrue(session.list_replacements())
        self.assertEqual((), self.head().state.lost)


class ALargeFileAnUpgradeCopiedIsStillThere(test_upgrade2.UpgradeCase):
    """The same for the copies an upgrade or a take-in makes inside the library."""

    def run_with_the_copies_taken(self, error: "type[Exception]") -> None:
        real = payload2.write_indexes

        def write(*a: Any, **k: Any) -> Any:
            for path in [p for p in self.files if f"/{payload2.FOLDER}/" in p]:
                del self.files[path]
            return real(*a, **k)

        with patch.object(payload2, "write_indexes", write), self.assertRaisesRegex(error, "is not on the server"):
            upgrade2.upgrade(self.client, self.rid, test_upgrade2.REPO, say=lambda t: None, sleep=lambda s: None)

    def test_the_first_entry_of_an_upgrade(self):
        self._vault_with([b"aaaa"], [b"aaaa"])
        self.run_with_the_copies_taken(upgrade2.UpgradeError)
        self.assertIsNone(repolog.read_head(self.client, self.rid, test_upgrade2.REPO))

    def test_the_entry_of_a_take_in(self):
        self.upgrade()
        self._vault_with([b"bbbb"], [b"bbbb"])
        format1.push(self.client, self.rid, test_upgrade2.REPO, self.src, self.env, ["refs/heads/main"])
        entries = self.head().seq
        self.run_with_the_copies_taken(payload2.PayloadNotListed)
        self.assertEqual(self.head().seq, entries)


class EveryWriterOfAnIndexAsks(unittest.TestCase):
    #: a function that makes a state with other large-file indexes -> why it need not ask whether the files are there
    NEED_NOT = {"repolog.py:_decode": "reads an entry", "snapshot/payload_gc_run.py:payload_gc": "names only files that an index of the log named already",
                "push2.py:__call__": "asks through the check it calls first (test_payload2.OneRuleTests)"}

    def test_a_new_one_does(self):
        """W702: four asked and the fifth did not."""
        package = pathlib.Path(payload2.__file__).parent
        silent = set()
        for path in package.rglob("*.py"):
            for node in ast.parse(path.read_text(encoding="utf-8")).body:
                for function in (node.body if isinstance(node, ast.ClassDef) else [node]):
                    if isinstance(function, ast.FunctionDef) and any(isinstance(n, ast.Call) and any(k.arg == "indexes" for k in n.keywords) for n in ast.walk(function)):
                        if not any(isinstance(n, (ast.Name, ast.Attribute)) and "require_still_there" in ast.unparse(n) for n in ast.walk(function)):
                            silent.add(f"{path.relative_to(package).as_posix()}:{function.name}")
        self.assertEqual(silent, set(self.NEED_NOT))


class ACleanupDropsOnlyWhatItStillKnowsToBeGone(test_gc2.Gc2Case):
    def forget_with_the_library_put_back_before_the_drop(self, *, accepted: bool, put_back: bool = True) -> None:
        report = gc2.Report()
        kept: "dict[str, bytes]" = {}
        entries: "list[int]" = []
        real_commit = repolog.commit

        def commit(client: Any, rid: str, path: str, change: Any, **options: Any) -> Any:
            entries.append(1)
            if len(entries) == 2:          # the drop: the lists were just listed as deleted
                if put_back:
                    self.files.clear()
                    self.files.update(kept)
                if accepted:
                    real_commit(client, rid, path, lambda s: replace(s, retired=tuple(replace(r, since=r.since + 1, kind="removed") for r in s.retired)), started_from=None)
            written = real_commit(client, rid, path, change, **options)
            if len(entries) == 1:          # the library as it is after the mark and before any delete
                kept.update(self.files)
            return written

        when = self.entry_time()
        with patch.object(repolog, "commit", commit):
            with contextlib.suppress(fence2.WorkWaiting):          # the older files being back is also an older version's work to take in
                gc2.forget(self.client, self.rid, test_gc2.REPO, report, now=when + 40 * DAY)
                self.assertTrue([n for n in report.notes or [] if "no retired list was forgotten; run gc again" in n], report.notes)
        self.assertGreaterEqual(len(entries), 2, "the drop was not reached: nothing was put back")

    def assert_every_old_file_is_still_named(self) -> None:
        self.assertTrue(self.old_files(), "the library was put back, so the old files are there")
        state = self.head().state
        named = {n for r in state.retired for n in lists2.read_list(self.client, self.rid, test_gc2.REPO, r.name, r.sha256)}
        self.assertEqual([], [p for p in self.old_files() if p[len(test_gc2.REPO) + 1:] not in named])
        commit_file(self.src, "z.txt", "z\n", "z", self.env)
        pushed = run_git(["push", "-q", "origin", "main"], self.src, self.env, check=False)
        self.assertEqual(0, pushed.returncode, pushed.stderr)

    def test_a_library_put_back_keeps_its_retired_lists(self):
        self.forget_with_the_library_put_back_before_the_drop(accepted=False)
        self.assert_every_old_file_is_still_named()

    def test_a_restart_of_the_month_is_not_thrown_away(self):
        self.forget_with_the_library_put_back_before_the_drop(accepted=True)
        self.assertEqual(["removed"] * len(self.head().state.retired), [r.kind for r in self.head().state.retired])
        self.assert_every_old_file_is_still_named()

    def test_lists_started_again_meanwhile_are_not_forgotten(self):
        """Nothing is put back: only the record of each list says its month began again."""
        self.forget_with_the_library_put_back_before_the_drop(accepted=True, put_back=False)
        self.assertEqual({"removed"}, {r.kind for r in self.head().state.retired})


class ACleanupStopsWhenWhatItKeepsIsGone(test_gc2.Gc2Case):
    def test_a_named_pack_that_goes_missing_before_the_delete_stops_it(self):
        """What is about to be deleted may be the last copy of what the missing pack held."""
        real, marked = repolog.commit, []

        def commit(client: Any, rid: str, path: str, change: Any, **options: Any) -> Any:
            written = real(client, rid, path, change, **options)
            if not marked:
                marked.append(sorted(self.old_files()))
                del self.files[f"{test_gc2.REPO}/objects/pack2/{self.head().state.packs[0].name}"]
                self.stub.listing_cache.clear()
            return written

        when = self.entry_time()
        with patch.object(repolog, "commit", commit), self.assertRaisesRegex(repolog.LogError, "nothing more is deleted"):
            gc2.forget(self.client, self.rid, test_gc2.REPO, gc2.Report(), now=when + 40 * DAY)
        self.assertTrue(marked[0], "setup: there was something to delete")
        self.assertEqual(sorted(self.old_files()), marked[0])


if __name__ == "__main__":
    unittest.main()
