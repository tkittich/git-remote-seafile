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
        return payload2.write_index(self.client, self.rid, REPO, start, names)

    def push_with(self, listed: "repolog.Listed | None"):
        env = dict(self.env)
        if listed is not None:
            env[payload2.HANDOFF_ENV] = f"{listed.name}:{listed.sha256}"
        return run_git(["push", "origin", "main"], self.src, env, check=False)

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

        repolog.commit(self.client, self.rid, REPO, lose)
        self.snapshot(gone)
        self.assertEqual(self.push_with(None).returncode, 0)

    def test_a_run_may_ask_for_hashes_to_be_recorded_as_lost_and_the_push_then_goes_through(self):
        gone = sha_of("gone")
        self.snapshot(gone)
        env = dict(self.env, **{payload2.LOST_ENV: gone})
        self.assertEqual(run_git(["push", "origin", "main"], self.src, env, check=False).returncode, 0)
        self.assertEqual(self.head().state.lost, (gone,))

    def test_a_lost_hash_is_cleared_when_an_index_lists_it_again(self):
        gone = sha_of("gone")
        self.snapshot(gone)
        env = dict(self.env, **{payload2.LOST_ENV: gone})
        self.assertEqual(run_git(["push", "origin", "main"], self.src, env, check=False).returncode, 0)
        self.snapshot(gone, message="found again")
        self.assertEqual(self.push_with(self.index_of(gone)).returncode, 0)
        self.assertEqual(self.head().state.lost, ())

    def test_a_malformed_lost_list_is_refused(self):
        env = dict(self.env, **{payload2.LOST_ENV: "not-a-hash"})
        proc = run_git(["push", "origin", "main"], self.src, env, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(payload2.LOST_ENV, proc.stderr)

    def test_an_index_that_cannot_be_read_back_is_an_error_not_an_empty_listing(self):
        self.snapshot(sha_of("a"))
        listed = self.index_of(sha_of("a"))
        self.assertEqual(self.push_with(listed).returncode, 0)
        for key in [k for k in self.files if "/lists2/index-" in k]:
            del self.files[key]
        self.snapshot(sha_of("a"), message="again")
        proc = self.push_with(None)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("is missing or is not the one the log records", proc.stderr)

    def test_a_manifest_that_cannot_be_understood_is_an_error_not_no_files(self):
        self.put_manifest("{not json", "bad")
        proc = self.push_with(None)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("not valid JSON", proc.stderr)

    def test_a_malformed_handoff_is_refused(self):
        env = dict(self.env, **{payload2.HANDOFF_ENV: "nonsense"})
        proc = run_git(["push", "origin", "main"], self.src, env, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(payload2.HANDOFF_ENV, proc.stderr)

    def test_object_names_carry_the_hash_and_the_start_and_are_not_reused(self):
        a, b = payload2.object_name(sha_of("x"), 7), payload2.object_name(sha_of("x"), 7)
        self.assertNotEqual(a, b)
        self.assertEqual(payload2.parse_name(a), (sha_of("x"), 7))
        self.assertIsNone(payload2.parse_name(sha_of("x")))


if __name__ == "__main__":
    unittest.main()
