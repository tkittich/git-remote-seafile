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
    def collect(self, keep: "set[str]") -> None:
        from git_remote_seafile.blob import overlay_gc as gc
        from git_remote_seafile.blob import overlay_hk as hk
        h = hk.Housekeeper(self.store, "m1", local_now=self.now)
        report = hk.Report(run="0a1b2c3d", mode="auto")
        report.keep = frozenset(keep)
        if not any(p.endswith("/0a1b2c3d.json") for p in self.stub.files[self.rid]):
            h.writer.write_named("gc/runs", "0a1b2c3d.json", b"{}")           # the run's witness
        self.assertTrue(gc._collect_copies(h, report, gc.Outcome(), gc._inventory(h, None), lambda: False))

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
        self.assertEqual([p for p in self.stub.files[self.rid] if ".dup-" in p], [self.key(other) + ".dup-0a1b2c3d-2"], "bytes that do not hash right are kept under a name of their own, never given the name")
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
        self.collect({sha})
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
        report = hk.Report(run="0a1b2c3d", mode="auto")
        report.keep = frozenset({sha})
        self.assertFalse(gc._collect_copies(h, report, gc.Outcome(), gc._inventory(h, None), lambda: False))
        self.assertIn(self.key(sha) + " (1)", self.stub.files[self.rid])

    def test_out_of_time_is_not_a_finished_sweep(self):
        from git_remote_seafile.blob import overlay_gc as gc
        from git_remote_seafile.blob import overlay_hk as hk
        sha = hashlib.sha256(b"alpha").hexdigest()
        self.seed(self.key(sha) + " (1)", b"alpha")
        h = hk.Housekeeper(self.store, "m1", local_now=self.now)
        report = hk.Report(run="0a1b2c3d", mode="auto")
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
        code, out, err = self.sf("status", "--verify", "--deep")
        self.assertNotEqual(code, 0, out + err)
        self.assertIn("PROBLEM", out + err)

    def test_preserve_numbered_copy_beside_a_damaged_tombstone(self):
        self.check_only_good_copy(".gc-deadbeef")
        code, out, err = self.sf("status", "--verify", "--deep")
        self.assertNotEqual(code, 0, out + err)
        self.assertIn("PROBLEM", out + err)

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
        run = hk.Housekeeper(self.store, "m1", mode="auto", local_now=self.now)
        report = run.report()
        self.assertIn(hashlib.sha256(b"bravo").hexdigest(), report.due)
        self.assertIn("could not confirm", report.refused)
        self.assertFalse(run.swept)
        self.assertFalse(report.tombstoned)
        self.assertFalse(report.deleted)
        self.assertEqual(self.files.get(copy), b"alpha")
        self.assertFalse(self.swept())


class TheStagingFolderIsSeen(_Left):
    def test_status_says_what_a_put_left_in_staging(self):
        self.seed(f"{self.root}/staging/dead0000dead0000/{'1' * 64}", b"x" * 3000)
        out = self.ok("status")
        self.assertIn("staging", out)
        self.assertIn("2.9 KiB", out)

    def test_a_run_that_removes_it_says_so(self):
        self.seed(f"{self.root}/staging/dead0000dead0000/{'1' * 64}", b"x" * 3000)
        code, out, err = self.sf("free")
        self.assertEqual(code, 0, out + err)
        self.assertIn("removed 1 staging folder", out + err)


if __name__ == "__main__":
    unittest.main()
