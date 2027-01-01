"""Large files in format 2 (DESIGN_0.12_REDESIGN.md 3.4): the one rule, applied by the helper to every push, whatever pushed."""

from __future__ import annotations

import hashlib
import json
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import commit_file, run_git  # noqa: E402
from test_push2 import REPO, PushCase  # noqa: E402

from git_remote_seafile import payload2, repolog  # noqa: E402

MANIFEST = payload2.MANIFEST_PATH


def sha_of(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def manifest(*hashes: str, note: str = "") -> str:
    files = [{"path": f"big{n}.bin", "sha256": h, "size": 5, "mode": "100644", "mtime_ns": 1} for n, h in enumerate(hashes)]
    return json.dumps({"format": 2, "note": note, "files": files})


class OneRuleTests(PushCase):
    def snapshot(self, *hashes: str, message: str = "snap") -> None:
        self.put_manifest(manifest(*hashes, note=message), message)

    def put_manifest(self, text: str, message: str) -> None:
        (self.src / MANIFEST).parent.mkdir(exist_ok=True)
        commit_file(self.src, MANIFEST, text, message, self.env)

    def index_of(self, *hashes: str) -> repolog.Listed:
        head = repolog.read_head(self.client, self.rid, REPO)
        start = 0 if head is None else head.top + 1
        names = [payload2.object_name(h, start) for h in hashes]
        for name in names:          # a run uploads before it lists: an index of objects that are not there is refused
            self.client.upload_file(self.rid, f"{REPO}/{payload2.FOLDER}/{name[:2]}", name, b"12345", replace=True)
        return payload2.write_index(self.client, self.rid, REPO, start, names)

    def push_with(self, listed: "repolog.Listed | None", *refspec: str):
        """`git push -o seafile-payload-index=...`: how a snapshot run hands its index to its own push."""
        options = [] if listed is None else ["-o", f"{payload2.PUSH_OPTION}={listed.name}:{listed.sha256}"]
        return run_git(["push", *options, "origin", *(refspec or ("main",))], self.src, self.env, check=False)

    def lost_index(self, *hashes: str, **raw) -> repolog.Listed:
        """An index that lists nothing and records *hashes* as lost (the way a run says an earlier snapshot's file is gone)."""
        head = repolog.read_head(self.client, self.rid, REPO)
        start = 0 if head is None else head.top + 1
        return payload2.write_index(self.client, self.rid, REPO, start, [], hashes)

    def test_a_push_without_large_files_needs_no_index(self):
        self.assertEqual(self.push_args().returncode, 0)
        self.assertEqual(self.head().state.indexes, ())

    def test_a_snapshot_whose_large_files_are_not_listed_is_refused_and_changes_nothing(self):
        self.snapshot(sha_of("a"))
        proc = self.push_with(None)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("not in the repository's payload index", proc.stderr)
        self.assertIn("git seafile-snapshot", proc.stderr)
        self.assertIsNone(repolog.read_head(self.client, self.rid, REPO))

    def test_a_handed_over_index_that_lists_them_is_accepted_and_named_by_the_entry(self):
        self.snapshot(sha_of("a"), sha_of("b"))
        listed = self.index_of(sha_of("a"), sha_of("b"))
        proc = self.push_with(listed)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.head().state.indexes, (listed,))

    def test_an_index_that_lists_only_some_of_them_is_refused(self):
        self.snapshot(sha_of("a"), sha_of("b"))
        proc = self.push_with(self.index_of(sha_of("a")))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("1 large file(s)", proc.stderr)
        self.assertIsNone(repolog.read_head(self.client, self.rid, REPO))

    def test_later_pushes_need_no_index_for_what_is_already_listed_and_only_new_commits_count(self):
        self.snapshot(sha_of("a"))
        self.assertEqual(self.push_with(self.index_of(sha_of("a"))).returncode, 0)
        self.snapshot(sha_of("a"), message="again")
        self.assertEqual(self.push_with(None).returncode, 0)
        self.snapshot(sha_of("a"), sha_of("c"), message="new file")
        self.assertNotEqual(self.push_with(None).returncode, 0)
        self.assertEqual(self.push_with(self.index_of(sha_of("c"))).returncode, 0)
        self.assertEqual(len(self.head().state.indexes), 2)

    def test_a_hash_recorded_as_lost_satisfies_the_rule(self):
        self.assertEqual(self.push_args().returncode, 0)
        gone = sha_of("gone")

        def lose(parent):
            return repolog.State(**{**parent.__dict__, "lost": (gone,)})

        repolog.commit(self.client, self.rid, REPO, lose, started_from=None)
        self.snapshot(gone)
        self.assertEqual(self.push_with(None).returncode, 0)

    def test_a_run_may_ask_for_hashes_to_be_recorded_as_lost_and_the_push_then_goes_through(self):
        gone = sha_of("gone")
        self.snapshot(gone)
        self.assertEqual(self.push_with(self.lost_index(gone)).returncode, 0)
        self.assertEqual(self.head().state.lost, (gone,))

    def test_a_lost_hash_is_cleared_when_an_index_lists_it_again(self):
        gone = sha_of("gone")
        self.snapshot(gone)
        self.assertEqual(self.push_with(self.lost_index(gone)).returncode, 0)
        self.snapshot(gone, message="found again")
        self.assertEqual(self.push_with(self.index_of(gone)).returncode, 0)
        self.assertEqual(self.head().state.lost, ())

    def test_a_malformed_lost_list_is_refused(self):
        name, digest = payload2.lists2.write_list(self.client, self.rid, REPO, "index", 0, [], {"lost": ["not-a-hash"]})
        proc = self.push_with(repolog.Listed(name, digest))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("lost list is not a list of SHA-256", proc.stderr)

    def test_the_environment_hands_over_nothing(self):
        """The old channel (GRS_PAYLOAD_INDEX, GRS_PAYLOAD_LOST) is gone: a stale variable can neither hand over an index nor record a loss."""
        gone = sha_of("gone")
        self.snapshot(gone)
        env = dict(self.env, GRS_PAYLOAD_LOST=gone, GRS_PAYLOAD_INDEX=f"index-9-deadbeef:{'0' * 64}")
        proc = run_git(["push", "origin", "main"], self.src, env, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("not in the repository's payload index", proc.stderr)
        self.assertIsNone(repolog.read_head(self.client, self.rid, REPO))

    def test_a_ref_moved_onto_a_commit_that_was_reachable_already_is_still_checked(self):
        self.snapshot(sha_of("a"), message="s1")
        self.assertEqual(self.push_with(self.index_of(sha_of("a"))).returncode, 0)
        first = self.sha("HEAD")
        self.snapshot(sha_of("a"), sha_of("b"), message="s2")
        self.assertEqual(self.push_with(self.index_of(sha_of("b"))).returncode, 0)
        # a cleanup (here: by hand) takes the first index out of use; a new branch at the first snapshot is then a ref onto an unlisted payload
        head = self.head()

        def drop(parent):
            return repolog.State(**{**parent.__dict__, "indexes": parent.indexes[1:]})
        repolog.commit(self.client, self.rid, REPO, drop, started_from=None)
        self.assertEqual(head.state.indexes[0] in self.head().state.indexes, False)
        proc = run_git(["push", "origin", f"{first}:refs/heads/older"], self.src, self.env, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("not in the repository's payload index", proc.stderr)

    def test_a_handed_over_index_that_is_not_there_is_refused_and_never_named(self):
        self.assertEqual(self.push_args().returncode, 0)
        proc = self.push_with(repolog.Listed("index-9-deadbeef", "0" * 64), "main:refs/heads/other")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("could not be read back", proc.stderr)
        self.assertEqual(self.head().state.indexes, ())

    def test_a_large_file_a_restore_took_after_the_upload_is_not_listed_by_the_push(self):
        self.assertEqual(self.push_args().returncode, 0)
        self.snapshot(sha_of("a"))
        listed = self.index_of(sha_of("a"))
        for key in [k for k in self.files if f"/{payload2.FOLDER}/" in k]:
            del self.files[key]
        proc = self.push_with(listed)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("is not on the server", proc.stderr)
        self.assertEqual(self.head().state.indexes, ())

    def test_a_hash_an_index_lists_cannot_be_recorded_as_lost(self):
        self.snapshot(sha_of("a"))
        self.assertEqual(self.push_with(self.index_of(sha_of("a"))).returncode, 0)
        self.snapshot(sha_of("a"), message="again")
        self.assertEqual(self.push_with(self.lost_index(sha_of("a"))).returncode, 0)
        self.assertEqual(self.head().state.lost, ())

    def test_an_index_that_cannot_be_read_back_is_an_error_not_an_empty_listing(self):
        self.snapshot(sha_of("a"))
        listed = self.index_of(sha_of("a"))
        self.assertEqual(self.push_with(listed).returncode, 0)
        for key in [k for k in self.files if "/lists2/index-" in k]:
            del self.files[key]
        self.snapshot(sha_of("a"), message="again")
        proc = self.push_with(None)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("is not on the server", proc.stderr)

    def test_a_manifest_that_cannot_be_understood_is_an_error_not_no_files(self):
        self.put_manifest("{not json", "bad")
        proc = self.push_with(None)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("not valid JSON", proc.stderr)

    def test_a_malformed_handoff_is_refused(self):
        proc = run_git(["push", "-o", f"{payload2.PUSH_OPTION}=nonsense", "origin", "main"], self.src, self.env, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(payload2.PUSH_OPTION, proc.stderr)

    def test_any_other_push_option_is_refused_by_git_not_ignored(self):
        proc = run_git(["push", "-o", "ci.skip", "origin", "main"], self.src, self.env, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIsNone(repolog.read_head(self.client, self.rid, REPO))

    def test_object_names_carry_the_hash_and_the_start_and_are_not_reused(self):
        a, b = payload2.object_name(sha_of("x"), 7), payload2.object_name(sha_of("x"), 7)
        self.assertNotEqual(a, b)
        self.assertEqual(payload2.parse_name(a), (sha_of("x"), 7))
        self.assertEqual(payload2.parse_name(sha_of("x")), (sha_of("x"), 0))              # an object an upgrade took in keeps its old name
        self.assertEqual(payload2.parse_name(sha_of("x") + ".gc-0123456789abcdef"), (sha_of("x"), 0))
        self.assertIsNone(payload2.parse_name(sha_of("x") + ".part-1"))
        self.assertIsNone(payload2.parse_name("not-an-object"))


class WholeCopyHelperTests(PushCase):
    def test_has_whole_copy_accepts_same_file_or_verified_listed_copy(self):
        data = b"hello"
        sha = hashlib.sha256(data).hexdigest()
        good = payload2.object_name(sha, 0)
        bad = payload2.object_name(sha, 1)
        folder = f"{REPO}/{payload2.FOLDER}/{sha[:2]}"
        self.client.upload_file(self.rid, folder, good, data, replace=True)
        self.client.upload_file(self.rid, folder, bad, b"wrong", replace=True)
        entries = {e["name"]: e for e in self.client.list_dir(self.rid, folder, fresh=True)}
        good_path = f"{folder}/{good}"
        bad_path = f"{folder}/{bad}"

        self.assertTrue(payload2.has_whole_copy(self.client, self.rid, {good_path: entries[good]}, sha, same_as=entries[good]))
        self.assertFalse(payload2.has_whole_copy(self.client, self.rid, {bad_path: entries[bad]}, sha, same_as=entries[good]))
        self.assertTrue(payload2.has_whole_copy(self.client, self.rid, {bad_path: entries[bad], good_path: entries[good]}, sha))
        self.assertFalse(payload2.has_whole_copy(self.client, self.rid, {good_path: None}, sha))

    def test_find_whole_copies_skips_damaged_and_keeps_one_whole_per_hash(self):
        data = b"payload-bytes"
        sha = hashlib.sha256(data).hexdigest()
        folder = f"{REPO}/{payload2.FOLDER}/{sha[:2]}"
        bad = f"{sha}-0-00000001"
        good1 = f"{sha}-0-00000002"
        good2 = f"{sha}-0-00000003"
        self.client.upload_file(self.rid, folder, bad, b"corrupt-bytes", replace=True)
        self.client.upload_file(self.rid, folder, good1, data, replace=True)
        self.client.upload_file(self.rid, folder, good2, data, replace=True)
        self.client.upload_file(self.rid, folder, "not-an-object", data, replace=True)

        found = payload2.find_whole_copies(self.client, self.rid, REPO, {sha})
        self.assertEqual(found, {sha[:2]: {good1: len(data)}})


if __name__ == "__main__":
    unittest.main()
