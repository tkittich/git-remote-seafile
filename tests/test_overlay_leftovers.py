"""BACKLOG 11e and 11h (round 30): numbered copies are collected by the weekly sweep, and a staging folder is seen.  Run with ``unittest``."""

from __future__ import annotations

import hashlib
import json
from unittest.mock import patch
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402


class _Left(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        self.write("a.txt", b"alpha")
        self.write("b.txt", b"bravo")
        self.ok("put", "a.txt", "b.txt")
        self.root = self.store.root
        self.stub.faults["replace_copies"] = 1

    def key(self, name: str) -> str:
        return f"{self.root}/blobs/{name[:2]}/{name}"

    def seed(self, path: str, data: bytes) -> None:
        self.stub.files[self.rid][path] = data
        self.stub.touch(self.rid, path)


class TheNumberedCopies(_Left):
    def collect(self, keep: "set[str]", *, whole: bool = True) -> "list[str]":
        from git_remote_seafile.blob import overlay_gc as gc
        from git_remote_seafile.blob import overlay_hk as hk
        h = hk.Housekeeper(self.store, "m1", local_now=self.now)
        report = hk.Report(run="0a1b2c3d")
        report.keep = frozenset(keep)
        if not any(p.endswith("/0a1b2c3d.json") for p in self.stub.files[self.rid]):
            h.writer.write_named("gc/runs", "0a1b2c3d.json", b"{}")           # the run's witness
        out = gc.Outcome()
        self.assertEqual(gc._collect_copies(h, report, out, gc._inventory(h, None), lambda: False), whole)
        return out.notes

    def test_a_copy_too_large_to_check_is_left_and_said(self):
        from git_remote_seafile.blob import overlay_gc as gc
        only, beside = hashlib.sha256(b"theta").hexdigest(), hashlib.sha256(b"alpha").hexdigest()
        self.seed(self.key(only) + " (1)", b"theta")
        with patch.object(gc, "COPY_READ_LIMIT", 4):
            notes = self.collect({only}, whole=False)
            self.assertTrue([n for n in notes if "may be the only copy of an object in use and is too large to check here" in n], notes)
            self.assertIn(self.key(only) + " (1)", self.stub.files[self.rid])
            del self.stub.files[self.rid][self.key(only) + " (1)"]
            self.seed(self.key(beside) + " (1)", b"other")          # another file id: only reading the one beside it could prove the copy spare
            self.collect({beside})
            self.assertEqual([self.stub.files[self.rid][p] for p in self.dups()], [b"other"])
        with patch.object(gc, "COPY_READ_LIMIT", 5):          # exactly the limit is read
            self.collect({beside})
            self.assertEqual(self.dups(), [])
            self.seed(self.key(only) + " (1)", b"theta")
            self.collect({only})
        self.assertEqual(self.stub.files[self.rid][self.key(only)], b"theta")

    def test_a_copy_set_aside_alone_gets_the_name_back_only_when_it_is_proved_and_nothing_else_holds_it(self):
        from git_remote_seafile.blob import overlay_gc as gc
        sha = hashlib.sha256(b"theta").hexdigest()
        alone, tomb = self.key(sha) + ".dup-0a1b2c3d-1", self.key(sha) + ".gc-1a2b3c4d00"
        for label, data, limit, beside, back in (("whole", b"theta", 5, False, True), ("too large to check", b"theta", 4, False, False), ("other bytes", b"thetb", 5, False, False),
                                                 ("a tombstone holds it too", b"theta", 5, True, False)):
            with self.subTest(label), patch.object(gc, "COPY_READ_LIMIT", limit):
                for p in (alone, tomb, self.key(sha)):
                    self.stub.files[self.rid].pop(p, None)
                self.seed(alone, data)
                if beside:
                    self.seed(tomb, data)
                self.collect({sha})
                self.assertEqual((self.key(sha) in self.stub.files[self.rid], alone in self.stub.files[self.rid]), (back, not back))

    def dups(self) -> "list[str]":
        return [p for p in self.stub.files[self.rid] if ".dup-" in p]

    def test_a_copy_beside_a_proved_original_is_set_aside_and_freed_by_its_own_name(self):
        sha = hashlib.sha256(b"alpha").hexdigest()
        self.seed(self.key(sha) + " (1)", b"alpha")
        self.collect({sha})
        self.assertNotIn(self.key(sha) + " (1)", self.stub.files[self.rid])
        self.assertEqual(self.dups(), [])
        self.assertEqual(self.stub.files[self.rid][self.key(sha)], b"alpha")

    def test_a_file_with_other_bytes_under_a_numbered_name_is_freed_when_the_original_is_proved(self):
        sha = hashlib.sha256(b"alpha").hexdigest()
        self.seed(self.key(sha) + " (1)", b"somebody else's")
        self.collect({sha})
        self.assertEqual(self.dups(), [])
        self.assertEqual(self.stub.files[self.rid][self.key(sha)], b"alpha")

    def test_a_copy_beside_a_damaged_original_is_kept_under_its_own_name_and_nothing_else_is_touched(self):
        sha = hashlib.sha256(b"alpha").hexdigest()
        self.stub.files[self.rid][self.key(sha)] = b"damaged"                      # the original does not hash right
        self.seed(self.key(sha) + " (1)", b"alpha")
        self.collect({sha})
        self.assertEqual(self.stub.files[self.rid][self.key(sha)], b"damaged")
        self.assertEqual([self.stub.files[self.rid][p] for p in self.dups()], [b"alpha"])
        self.assertNotIn(self.key(sha) + " (1)", self.stub.files[self.rid])

    def test_a_dup_a_late_rename_left_is_decided_by_the_next_run(self):
        sha = hashlib.sha256(b"alpha").hexdigest()
        self.seed(self.key(sha) + ".dup-0000aaaa-7", b"alpha")                      # an earlier run's, landed after it looked
        self.collect({sha})
        self.assertEqual(self.dups(), [])

    def test_a_dup_whose_original_is_gone_is_given_the_name_back_when_its_bytes_hash_right(self):
        sha = hashlib.sha256(b"gamma").hexdigest()
        self.seed(self.key(sha) + ".dup-0000aaaa-7", b"gamma")
        self.collect({sha})
        self.assertEqual(self.stub.files[self.rid].get(self.key(sha)), b"gamma")
        self.assertEqual(self.dups(), [])

    def test_a_dup_with_bad_bytes_and_no_original_is_kept(self):
        sha = hashlib.sha256(b"gamma").hexdigest()
        self.seed(self.key(sha) + ".dup-0000aaaa-7", b"not gamma")
        self.collect({sha})
        self.assertNotIn(self.key(sha), self.stub.files[self.rid])
        self.assertEqual(len(self.dups()), 1)

    def test_a_kept_object_found_only_as_a_copy_gets_its_name_back(self):
        sha = hashlib.sha256(b"gamma").hexdigest()
        self.seed(self.key(sha) + " (1)", b"gamma")
        self.collect({sha})
        self.assertEqual(self.stub.files[self.rid].get(self.key(sha)), b"gamma")
        self.assertNotIn(self.key(sha) + " (1)", self.stub.files[self.rid])

    def test_an_unkept_copy_of_a_gone_object_is_judged_like_any_other(self):
        sha, other = hashlib.sha256(b"delta").hexdigest(), hashlib.sha256(b"epsilon").hexdigest()
        self.seed(self.key(sha) + " (1)", b"delta")
        self.seed(self.key(other) + " (1)", b"not epsilon")
        self.collect(set())
        self.assertEqual(self.stub.files[self.rid].get(self.key(sha)), b"delta", "bytes that hash right get the name back; the normal collection judges the object after that")
        self.assertEqual([p[:-2] for p in self.stub.files[self.rid] if ".dup-" in p], [self.key(other) + ".dup-0a1b2c3d"], "bytes that do not hash right are kept under a name of their own, never given the name")
        self.assertNotIn(self.key(other), self.stub.files[self.rid])

    def test_one_sweep_takes_every_folder(self):
        shas = [hashlib.sha256(x).hexdigest() for x in (b"gamma", b"delta")]          # neither is stored under its own name
        self.assertNotEqual(shas[0][:2], shas[1][:2])
        self.seed(self.key(shas[0]) + " (1)", b"gamma")
        self.seed(self.key(shas[1]) + " (1)", b"delta")
        self.collect(set(shas))
        self.assertEqual([self.stub.files[self.rid].get(self.key(h)) for h in shas], [b"gamma", b"delta"])

    def test_a_kept_name_is_never_given_to_a_copy_with_other_bytes(self):
        sha = hashlib.sha256(b"theta").hexdigest()
        self.seed(self.key(sha) + " (1)", b"not theta")
        self.assertIn("1 numbered copy(ies) in blobs/ remain", " ".join(self.collect({sha})))
        self.assertNotIn(self.key(sha), self.stub.files[self.rid])
        self.assertIn(self.key(sha) + " (1)", self.stub.files[self.rid])

    def test_a_copy_beside_a_tombstone_is_left(self):
        sha = hashlib.sha256(b"zeta").hexdigest()
        self.seed(self.key(sha) + " (1)", b"zeta")
        self.seed(self.key(sha) + ".gc-1234abcd", b"zeta")
        self.collect(set())
        self.assertIn(self.key(sha) + " (1)", self.stub.files[self.rid])

    def test_a_root_without_this_runs_file_decides_nothing(self):
        from git_remote_seafile.blob import overlay_gc as gc
        from git_remote_seafile.blob import overlay_hk as hk
        sha = hashlib.sha256(b"alpha").hexdigest()
        self.seed(self.key(sha) + " (1)", b"alpha")
        h = hk.Housekeeper(self.store, "m1", local_now=self.now)
        h.writer.write_named("gc/runs", "ffffffff.json", b"{}")               # another run's: an old root would show it too
        report = hk.Report(run="0a1b2c3d")
        report.keep = frozenset({sha})
        self.assertFalse(gc._collect_copies(h, report, gc.Outcome(), gc._inventory(h, None), lambda: False))
        self.assertIn(self.key(sha) + " (1)", self.stub.files[self.rid])

    def test_out_of_time_is_not_a_finished_sweep(self):
        from git_remote_seafile.blob import overlay_gc as gc
        from git_remote_seafile.blob import overlay_hk as hk
        sha = hashlib.sha256(b"alpha").hexdigest()
        self.seed(self.key(sha) + " (1)", b"alpha")
        h = hk.Housekeeper(self.store, "m1", local_now=self.now)
        report = hk.Report(run="0a1b2c3d")
        self.assertFalse(gc._collect_copies(h, report, gc.Outcome(), gc._inventory(h, None), lambda: True))

    def test_the_weekly_sweep_of_an_auto_run_says_how_many_are_left(self):
        sha = hashlib.sha256(b"alpha").hexdigest()
        self.seed(self.key(sha) + " (1)", b"alpha")
        code, out, err = self.sf("free")
        self.assertIn("freed 1 duplicate(s)", out + err)
        self.assertNotIn(self.key(sha) + " (1)", self.stub.files[self.rid])


class ProvedCopyMoves(_Left):
    def setUp(self):
        super().setUp()
        self.sha = hashlib.sha256(b"alpha").hexdigest()
        self.plain = self.key(self.sha)
        self.files = self.stub.files[self.rid]

    def move_aside(self, suffix):
        copy = self.plain + suffix
        self.files[copy] = self.files.pop(self.plain)
        self.stub.touch(self.rid, copy, self.plain)
        return copy

    def swept(self):
        return any(json.loads(data).get("swept", False) for path, data in self.files.items() if path.endswith(".done"))

    def refused(self, suffix, *extra):
        copy = self.move_aside(suffix)
        self.stub.faults["rename_lost"] = suffix
        code, out, err = self.sf("free", *extra)
        self.assertNotIn("rename_lost", self.stub.faults)
        self.assertNotIn(self.plain, self.files)
        self.assertEqual(self.files.get(copy), b"alpha")
        self.assertFalse(self.swept())
        self.assertEqual(code, 1)
        message = json.loads(out)["stopped"] if extra else out + err
        self.assertIn("could not confirm", message)
        self.assertIn("sfblob free", message)
        self.assertNotIn("verified 1 object", out + err)
        code, out, err = self.sf("free")
        self.assertEqual(code, 0, out + err)
        self.assertIn("verified 1 object", err)
        self.assertEqual(self.files.get(self.plain), b"alpha")
        self.assertTrue(self.swept())

    def check_only_good_copy(self, suffix):
        self.move_aside(" (1)")
        self.seed(self.plain + suffix, b"wrong")
        code, out, err = self.sf("free")
        self.assertEqual(code, 0, out + err)
        self.assertTrue(any(self.sha in path and data == b"alpha" for path, data in self.files.items()))
        self.assertNotIn("delete them", err)
        self.assertNotIn("nothing needs", err)
        self.assertIn("keep every copy", err)
        self.assertIn("status --verify --deep", err)

    def test_preserve_numbered_copy_beside_a_damaged_plain_file(self):
        self.check_only_good_copy("")
        self.assertIn("1 brought back", self.ok("status", "--verify", "--deep"))
        self.assertEqual(self.files.get(self.plain), b"alpha")

    def test_a_numbered_copy_takes_the_place_of_a_damaged_object_before_any_free(self):
        self.move_aside(" (1)")
        self.seed(self.plain, b"wrong")
        self.assertIn("1 brought back", self.ok("status", "--verify", "--deep"))
        self.assertEqual(self.files.get(self.plain), b"alpha")

    def test_preserve_numbered_copy_beside_a_damaged_tombstone(self):
        self.check_only_good_copy(".gc-deadbeef")
        self.assertIn("1 brought back", self.ok("status", "--verify", "--deep"))
        self.assertEqual(self.files.get(self.plain), b"alpha")

    def test_a_dup_move_that_did_not_land_is_retried(self):
        self.refused(".dup-0000aaaa-7")

    def test_a_numbered_move_that_did_not_land_is_retried(self):
        self.refused(" (1)", "--json")

    def test_an_unconfirmed_aside_is_retried_before_the_week_is_out(self):
        other = self.plain + " (1)"
        self.seed(other, b"alpha")
        self.stub.faults["rename_lost"] = " (1)"
        code, out, err = self.sf("free")
        self.assertIn(other, self.files)
        self.assertFalse(self.swept())
        self.assertEqual(code, 1, out + err)
        self.ok("free")
        self.assertNotIn(other, self.files)
        self.assertEqual(self.files.get(self.plain), b"alpha")

    def test_a_lost_reply_after_the_move_is_not_a_failed_rescue(self):
        suffix = ".dup-0000aaaa-7"
        self.move_aside(suffix)
        self.stub.faults["rename_answer_lost"] = suffix
        code, out, err = self.sf("free")
        self.assertNotIn("rename_answer_lost", self.stub.faults)
        self.assertEqual(code, 0, out + err)
        self.assertIn("verified 1 object", err)
        self.assertTrue(self.swept())
        self.assertEqual(self.files.get(self.plain), b"alpha")

    def test_a_move_that_lands_numbered_is_not_a_rescue(self):
        suffix = ".dup-0000aaaa-7"
        self.move_aside(suffix)
        self.stub.faults["rename_lands_copy"] = suffix
        code, out, err = self.sf("free")
        self.assertNotIn(self.plain, self.files)
        self.assertFalse(self.swept())
        self.assertEqual(code, 1, out + err)
        self.assertIn(b"alpha", self.files.values())
        self.ok("free")
        self.assertEqual(self.files.get(self.plain), b"alpha")

    def concurrent(self, other):
        copy = self.move_aside(" (1)")
        real = self.store.client.rename_entry_result

        def restore(repo, path, new_name):
            if path == copy:
                self.seed(self.plain, other)
            return real(repo, path, new_name)

        with patch.object(self.store.client, "rename_entry_result", restore):
            return self.sf("free")

    def test_a_concurrent_restoration_is_verified_without_credit_for_the_rename(self):
        code, out, err = self.concurrent(b"alpha")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.files.get(self.plain), b"alpha")
        self.assertIn("verified 1 object", err)
        self.assertNotIn("gave 1 object", err)

    def test_a_different_file_of_the_same_size_under_the_plain_name_is_not_proof(self):
        code, out, err = self.concurrent(b"wrong")
        self.assertEqual(self.files.get(self.plain), b"wrong")
        self.assertEqual(code, 1, out + err)
        self.assertFalse(self.swept())
        self.assertIn(b"alpha", self.files.values())

    def test_auto_stops_before_quarantining_anything_else_on_an_unproved_move(self):
        from git_remote_seafile.blob import overlay_hk as hk
        self.ok("delete", "b.txt", "--yes")
        self.stub.clock += 100 * 86400
        copy = self.move_aside(".dup-0000aaaa-7")
        self.stub.faults["rename_lost"] = ".dup-"
        run = hk.Housekeeper(self.store, "m1", local_now=self.now)
        report = run.free()
        self.assertIn(hashlib.sha256(b"bravo").hexdigest(), report.due)
        self.assertIn("could not confirm", report.refused)
        self.assertFalse(run.swept)
        self.assertFalse(report.tombstoned)
        self.assertFalse(report.deleted)
        self.assertEqual(self.files.get(copy), b"alpha")
        self.assertFalse(self.swept())


class SetAsideCopiesThatDiffer(_Left):
    """W509: two tombstones of one object, the first of them cut short: that one was given the object's name, and the whole one stayed aside."""

    def setUp(self):
        super().setUp()
        self.sha = hashlib.sha256(b"alpha").hexdigest()
        self.plain = self.key(self.sha)
        self.files = self.stub.files[self.rid]

    def aside(self, *copies: bytes) -> "list[str]":
        del self.files[self.plain]
        self.stub.touch(self.rid, self.plain)
        paths = [f"{self.plain}.gc-0000aaaa0000000{n}00" for n in range(len(copies))]
        for path, data in zip(paths, copies, strict=True):
            self.seed(path, data)
        return paths

    def test_get_gives_the_name_to_the_whole_copy(self):
        from git_remote_seafile.blob import recover
        short, _whole = self.aside(b"alp", b"alpha")
        self.assertTrue(recover.rescue(self.store, self.sha))
        self.assertEqual((self.files.get(self.plain), self.files.get(short)), (b"alpha", b"alp"))

    def test_the_weekly_run_gives_the_name_to_the_whole_copy(self):
        self.aside(b"alp", b"alpha")
        self.sf("free")
        self.assertEqual(self.files.get(self.plain), b"alpha")

    def test_a_copy_that_cannot_be_chosen_is_reported_under_its_hash(self):
        from git_remote_seafile.blob import recover
        short, whole = self.aside(b"ALPHA", b"alpha")
        folder = self.plain.rpartition("/")[0]
        names = {str(e["name"]): e for e in self.store._listing(folder, fresh=True).entries}
        report = recover.Recovery()
        recover.rename_whole_back(self.store, folder, self.sha, names, report, 5, read=False)
        self.assertEqual((report.failed, report.renamed_back), ([self.sha], []))
        self.assertEqual((self.files.get(short), self.files.get(whole)), (b"ALPHA", b"alpha"))

    def test_a_damaged_object_keeps_its_name_when_the_copy_cannot_take_it(self):
        """The server refuses the first rename; or the folder changed since it was read."""
        from git_remote_seafile.blob import recover
        for state in ("refused", "the object is another file now", "the copy is another file now"):
            with self.subTest(state):
                for path in [n for n in self.files if n.startswith(self.plain)]:
                    del self.files[path]
                self.files[self.plain] = b"alpha"
                [copy] = self.aside(b"alpha")
                self.seed(self.plain, b"alp")
                folder, _, name = copy.rpartition("/")
                by_name = {str(e["name"]): dict(e) for e in self.store._listing(folder, fresh=True).entries}
                entry, present = by_name[name], by_name[self.sha]
                if state != "refused":
                    (present if "object" in state else entry)["id"] = "f" * 40
                asked = []
                with patch.object(self.store.client, "rename_entry_result", lambda *a, asked=asked: asked.append(a) or (403, None)):
                    self.assertFalse(recover._take_the_name(self.store, folder, name, self.sha, entry, present))
                self.assertEqual(len(asked), 1 if state == "refused" else 0)
                self.assertEqual((self.files.get(self.plain), self.files.get(copy)), (b"alp", b"alpha"))

    def test_with_no_whole_copy_nothing_is_given_the_name(self):
        from git_remote_seafile.blob import recover
        paths = self.aside(b"alp", b"alphaXX")
        self.assertFalse(recover.rescue(self.store, self.sha))
        self.assertNotIn(self.plain, self.files)
        self.assertEqual([self.files.get(p) for p in paths], [b"alp", b"alphaXX"])

    def test_copies_of_the_same_bytes_are_not_downloaded(self):
        from git_remote_seafile.blob import recover
        self.aside(b"alpha", b"alpha")
        with patch.object(recover, "_holds", side_effect=AssertionError("downloaded")):
            self.assertTrue(recover.rescue(self.store, self.sha))
        self.assertEqual(self.files.get(self.plain), b"alpha")


    def test_a_copy_of_the_recorded_size_is_taken_unread_and_another_is_not(self):
        from git_remote_seafile.blob import recover
        for copies, read in (((b"alp", b"alpha"), 0), ((b"ALPHA", b"alpha"), 2), ((b"alp",), 1)):
            with self.subTest(copies=copies):
                self.files[self.plain] = b"alpha"
                paths = self.aside(*copies)
                with patch.object(recover, "_holds", side_effect=recover._holds) as asked:
                    self.assertEqual(recover.rescue(self.store, self.sha, 5), b"alpha" in copies)
                self.assertEqual(asked.call_count, read)
                self.assertEqual(self.files.get(self.plain), b"alpha" if b"alpha" in copies else None)
                for path in paths:
                    self.files.pop(path, None)

    def test_a_weekly_run_reads_no_copy_and_leaves_what_it_cannot_tell(self):
        from git_remote_seafile.blob import recover
        self.aside(b"ALPHA", b"alpha")
        with patch.object(recover, "_holds", side_effect=AssertionError("downloaded")):
            self.sf("free")
        self.assertNotIn(self.plain, self.files)
        self.assertTrue(recover.rescue(self.store, self.sha, 5))
        self.assertEqual(self.files.get(self.plain), b"alpha")

    def test_a_copy_that_does_not_arrive_is_not_judged_and_does_not_hide_the_whole_one(self):
        from git_remote_seafile.blob import recover
        broken, _whole = self.aside(b"ALPHA", b"alpha")
        real = self.store.client.download_file_to
        with patch.object(self.store.client, "download_file_to", side_effect=lambda repo, path, *a, **k: False if path == broken else real(repo, path, *a, **k)):
            self.assertTrue(recover.rescue(self.store, self.sha))
        self.assertEqual(self.files.get(self.plain), b"alpha")

    def under_the_name(self, bad: bytes, *copies: bytes) -> None:
        self.aside(*copies)
        self.seed(self.plain, bad)

    def mended_by(self, bad: bytes, *command: str) -> None:
        """The state W509 left on a server: the short copy has the name, and the whole one is still aside."""
        self.under_the_name(bad, b"alpha")
        self.ok(*command)
        self.assertEqual(self.files.get(self.plain), b"alpha")
        self.assertEqual([b for n, b in self.files.items() if n.startswith(self.plain + ".dup-")], [bad], "set aside, not deleted")
        self.ok("free")          # reads the object, and then the damaged one may go
        self.assertEqual((self.files.get(self.plain), [b for n, b in self.files.items() if n.startswith(self.plain + ".dup-")]), (b"alpha", []))

    def test_get_puts_a_whole_copy_in_the_place_of_a_short_object(self):
        self.mended_by(b"alp", "get", "a.txt", "-o", str(self.work / "out"))
        self.assertEqual((self.work / "out").read_bytes(), b"alpha")

    def test_get_puts_a_whole_copy_in_the_place_of_a_damaged_object(self):
        self.mended_by(b"ALPHA", "get", "a.txt", "-o", str(self.work / "out"))
        self.assertEqual((self.work / "out").read_bytes(), b"alpha")

    def test_verify_puts_a_whole_copy_in_the_place_of_a_short_object(self):
        self.mended_by(b"alp", "status", "--verify")

    def test_a_deep_verify_puts_a_whole_copy_in_the_place_of_a_damaged_object(self):
        self.mended_by(b"ALPHA", "status", "--verify", "--deep")

    def forget_the_cache(self) -> None:
        """Its files are read-only: a removal that ignored errors left them on Windows, and every ``get`` after the first read nothing from the store."""
        from git_remote_seafile.git_util import remove_tree
        if (self.work / "cache").exists():
            remove_tree(self.work / "cache")
        self.assertEqual(self.store.cache.objects(), [])

    def in_every_state(self, *command: str) -> None:
        """Every state of the object's name and of one copy beside it, before *command*: when a whole copy exists, ``get`` gives the right bytes afterwards and a whole copy is still there (W512)."""
        whole, asides, before = b"alpha", (".gc-0000aaaa0000000000", ".dup-0000aaaa-0", " (1)"), dict(self.files)
        for plain in (None, whole, b"wrong", b"alp"):
            for aside in asides:
                for copy in (whole, b"wrong", b"alp"):
                    with self.subTest(command=command, plain=plain, aside=aside, copy=copy):
                        changed = [n for n in {*self.files, *before} if self.files.get(n) != before.get(n)]
                        self.files.clear()          # with the records of the last run, or `free` finds this week's work done and looks at nothing
                        self.files.update(before)
                        del self.files[self.plain]
                        self.stub.touch(self.rid, self.plain, *changed)
                        self.stub.listing_cache.clear()
                        if plain is not None:
                            self.seed(self.plain, plain)
                        self.seed(self.plain + aside, copy)
                        out = self.work / "out"
                        out.unlink(missing_ok=True)
                        self.forget_the_cache()
                        if command != ("get",):
                            self.sf(*command)
                            if whole in (plain, copy):
                                self.assertIn(whole, [b for n, b in self.files.items() if self.sha in n], f"{command} lost the last whole copy")
                            self.forget_the_cache()
                        code = self.sf("get", "a.txt", "-o", str(out))[0]
                        if whole in (plain, copy):
                            self.assertIn(whole, [b for n, b in self.files.items() if self.sha in n], "the last whole copy is gone")
                            self.assertEqual((code, out.read_bytes() if out.exists() else None), (0, whole))
                        elif code == 0:
                            self.assertEqual(out.read_bytes(), whole, "damaged bytes were given as the file")

    def test_no_state_makes_get_lose_or_miss_a_whole_copy(self):
        self.in_every_state("get")

    def test_no_state_makes_a_verify_lose_or_miss_a_whole_copy(self):
        self.in_every_state("status", "--verify")

    def test_no_state_makes_a_deep_verify_lose_or_miss_a_whole_copy(self):
        self.in_every_state("status", "--verify", "--deep")

    def test_no_state_makes_free_lose_or_miss_a_whole_copy(self):
        self.in_every_state("free")

    def test_no_state_makes_put_lose_or_miss_a_whole_copy(self):
        self.in_every_state("put", "a.txt")

    def test_two_machines_that_mend_it_at_once_leave_the_object_under_its_name(self):
        """The second one had listed the folder before the first was done, set the good file aside, and its own copy was gone."""
        from git_remote_seafile.blob import recover
        for beside in ("whole_copy", "_holds"):
            for damaged in (True, False):
                with self.subTest(beside=beside, damaged=damaged):
                    for path in [n for n in self.files if n.startswith(self.plain)]:
                        del self.files[path]
                    self.files[self.plain] = b"alpha"
                    self.aside(b"alpha", b"alphaXX")
                    if damaged:
                        self.seed(self.plain, b"alp")
                    real, first = getattr(recover, beside), [True]

                    def late(*a, real=real, first=first, damaged=damaged, **k):
                        chosen = real(*a, **k)
                        if first and first.pop():
                            self.assertTrue(recover.rescue(self.store, self.sha, 5, damaged=damaged))
                        return chosen

                    renames, rename = [], self.store.client.rename_entry_result
                    with patch.object(recover, beside, late), patch.object(self.store.client, "rename_entry_result", lambda *a, renames=renames, rename=rename: renames.append(a) or rename(*a)):
                        recover.rescue(self.store, self.sha, 5, damaged=damaged)
                    if damaged:
                        self.assertEqual(len(renames), 2, "the good file the other machine gave its name was never moved")
                    self.assertEqual(self.files.get(self.plain), b"alpha")

    def test_the_good_one_set_aside_by_a_machine_that_was_stopped_is_found(self):
        self.files[f"{self.plain}.dup-0000aaaa-0"] = self.files.pop(self.plain)
        self.stub.touch(self.rid, self.plain)
        self.ok("status", "--verify")
        self.assertEqual(self.files.get(self.plain), b"alpha")

    def test_a_disk_that_is_full_here_says_nothing_about_the_object(self):
        from git_remote_seafile.blob import recover, store
        self.under_the_name(b"alpha", b"alpha")
        with patch.object(store.Store, "get_to", side_effect=store.StoreError("cannot write out: no space left")), patch.object(recover, "rescue", side_effect=AssertionError("judged damaged")):
            self.assertNotEqual(self.sf("get", "a.txt", "-o", str(self.work / "out"))[0], 0)

    def test_a_dry_run_replaces_nothing(self):
        self.under_the_name(b"alp", b"alpha")
        before = {n: b for n, b in self.files.items() if "/blobs/" in n}
        from git_remote_seafile.blob import recover
        for deep in ((), ("--deep",)):          # nor even tries: a dry run's client would refuse the rename, and that would be told as a failed rescue
            with patch.object(recover, "rescue", side_effect=AssertionError("a dry run tried to bring it back")):
                self.assertNotEqual(self.sf("status", "--verify", "--dry-run", *deep)[0], 0)
        self.assertEqual({n: b for n, b in self.files.items() if "/blobs/" in n}, before)

    def test_a_taken_name_is_left_when_the_caller_has_not_read_what_is_there(self):
        from git_remote_seafile.blob import recover
        self.under_the_name(b"alp", b"alpha")
        self.assertFalse(recover.rescue(self.store, self.sha, 5))
        self.assertEqual(self.files.get(self.plain), b"alp")

    def test_a_damaged_object_is_not_replaced_by_a_copy_that_is_damaged_too(self):
        from git_remote_seafile.blob import recover
        self.under_the_name(b"alp", b"ALPHA")
        self.assertFalse(recover.rescue(self.store, self.sha, 5, damaged=True))
        self.assertEqual(self.files.get(self.plain), b"alp")


class TheStagingFolderIsSeen(_Left):
    def test_status_says_what_a_put_left_in_staging(self):
        self.seed(f"{self.root}/staging/{'dead0000' * 8}/{'1' * 64}", b"x" * 3000)
        out = self.ok("status")
        self.assertIn("staging", out)
        self.assertIn("2.9 KiB", out)

    def test_a_run_that_removes_it_says_so(self):
        self.seed(f"{self.root}/staging/{'dead0000' * 8}/{'1' * 64}", b"x" * 3000)
        code, out, err = self.sf("free")
        self.assertEqual(code, 0, out + err)
        self.assertIn("removed 1 staging folder", out + err)


if __name__ == "__main__":
    unittest.main()
