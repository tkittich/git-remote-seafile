"""One reader for a file of a snapshot, and one for the payload manifests of many: every state of each, and no second copy (merged 2026-12-27).

Six readers each had to remember that "it has none" and "git failed" lead to different actions, and three copies of the second one decide what a cleanup may delete."""

from __future__ import annotations

import ast
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from git_remote_seafile import payload2  # noqa: E402
from git_remote_seafile.client import SeafileAPIError  # noqa: E402
from git_remote_seafile.snapshot import common, gitrun, mtimes, payload_gc_run, payload_history, payload_manifest, payload_upload  # noqa: E402

SHA = "ab" * 32
GOOD = json.dumps({"format": 2, "files": [{"path": "f.bin", "sha256": SHA, "size": 3, "mode": "100644", "mtime_ns": 1}]})


class _Repository(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="grs-one-reader-")
        self.addCleanup(folder.cleanup)
        self.repo = pathlib.Path(folder.name)
        self.git("init", "-q")
        self.none = self.commit({"a.txt": "a"})
        self.good = self.commit({payload_upload.PAYLOAD_MANIFEST: GOOD})
        self.git_dir = self.repo / ".git"

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t.invalid", *args], check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, files: "dict[str, str]") -> str:
        for name, text in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "c")
        return self.git("rev-parse", "HEAD")

    def lose(self, spec: str) -> None:
        oid = self.git("rev-parse", spec)
        path = self.git_dir / "objects" / oid[:2] / oid[2:]
        path.chmod(0o600)
        path.unlink()


    def damage(self, spec: str, data: bytes) -> None:
        """The object file is there and cannot be read, as after a power cut."""
        oid = self.git("rev-parse", spec)
        path = self.git_dir / "objects" / oid[:2] / oid[2:]
        path.chmod(0o600)
        path.write_bytes(data)


class OneFileOfASnapshot(_Repository):
    def test_one_that_is_there_and_one_that_is_not(self):
        self.assertEqual(gitrun.read_file(self.git_dir, self.good, payload_upload.PAYLOAD_MANIFEST), GOOD.encode())
        self.assertIsNone(gitrun.read_file(self.git_dir, self.none, payload_upload.PAYLOAD_MANIFEST))

    def test_a_vault_that_names_its_own_folder_as_the_work_tree_still_has_its_manifest(self):
        """git then lists from ``.git/`` down, finds nothing there and exits 0: read as "it names no large files" (W563)."""
        subprocess.run(["git", "--git-dir", str(self.git_dir), "config", "core.worktree", str(self.git_dir.parent)], check=True)
        self.assertEqual(gitrun.read_file(self.git_dir, self.good, payload_upload.PAYLOAD_MANIFEST), GOOD.encode())

    def test_what_git_cannot_say_is_an_error(self):
        with self.assertRaises(common.SnapshotError):
            gitrun.read_file(self.git_dir, "f" * 40, "a.txt")
        self.lose(f"{self.good}:{payload_upload.PAYLOAD_MANIFEST}")
        with self.assertRaisesRegex(common.SnapshotError, "is there and git could not read it"):
            gitrun.read_file(self.git_dir, self.good, payload_upload.PAYLOAD_MANIFEST)

    def test_the_three_answers_about_times_agree_for_every_record(self):
        path = mtimes.mtimes_path()
        for text, times, sizes, usable in (
            ('{"format": 1, "files": {"a": 5}, "sizes": {"a": 7}}', {"a": 5}, {"a": 7}, True),
            ('{"format": 1, "files": {}}', {}, {}, True),
            ('{"format": 1, "files": {"a": true, "b": -1, "c": "x", "d": 6}, "sizes": [1]}', {"d": 6}, {}, True),
            ('{"format": 1, "sizes": {"a": 7}}', {}, {"a": 7}, False),
            ('{"format": 2, "files": {"a": 5}, "sizes": {"a": 7}}', {}, {}, False),
            ('{"files": {"a": 5}}', {}, {}, False), ("[1]", {}, {}, False), ("not json", {}, {}, False), ("[" * 100000, {}, {}, False),
        ):
            with self.subTest(text[:60]):
                rev = self.commit({path: text})
                self.assertEqual(mtimes._recorded_mtimes(self.git_dir, self.repo, rev), times)
                self.assertEqual(mtimes._recorded_sizes(self.git_dir, self.repo, rev), sizes)
                self.assertEqual(mtimes.has_usable_mtimes(self.git_dir, self.repo, rev), usable)
        for rev in (None, self.none):
            self.assertEqual((mtimes._recorded_mtimes(self.git_dir, self.repo, rev), mtimes._recorded_sizes(self.git_dir, self.repo, rev), mtimes.has_usable_mtimes(self.git_dir, self.repo, rev)),
                             ({}, {}, False))


    def test_one_that_is_there_and_damaged_is_an_error(self):
        for data in (b"", b"not an object"):
            self.damage(f"{self.good}:{payload_upload.PAYLOAD_MANIFEST}", data)
            with self.subTest(data), self.assertRaisesRegex(common.SnapshotError, "is there and git could not read it"):
                gitrun.read_file(self.git_dir, self.good, payload_upload.PAYLOAD_MANIFEST)


class TheManifestsOfManySnapshots(_Repository):
    def found(self, *commits: str) -> "list[str]":
        return payload_manifest.manifests_in(self.git_dir, None, commits, cwd=self.repo)

    def test_one_for_each_snapshot_that_has_one(self):
        again = self.commit({"b.txt": "b"})
        oid = self.git("rev-parse", f"{self.good}:{payload_upload.PAYLOAD_MANIFEST}")
        self.assertEqual(self.found(self.none, self.good, again), [oid, oid])
        self.assertEqual(self.found(), [])
        items = list(payload_manifest.manifest_items(self.git_dir, None, [oid, oid], cwd=self.repo, refusal="no"))
        self.assertEqual([i["sha256"] for i in items], [SHA], "each is read once")
        self.assertEqual(payload_history._manifest_paths(self.git_dir, self.repo, {self.none, again}), {"f.bin"})

    def test_a_folder_in_its_place_is_not_a_snapshot_without_large_files(self):
        (self.repo / payload_upload.PAYLOAD_MANIFEST).unlink()
        folder = self.commit({payload_upload.PAYLOAD_MANIFEST + "/x": "x"})
        with self.assertRaisesRegex(common.SnapshotError, "is not a file"):
            self.found(self.none, folder)

    def test_one_that_is_there_and_damaged_is_not_a_snapshot_without_large_files(self):
        """W518: git says "missing" for it, exit 0, and the reason on its error output: the cleanup took its large files out of use."""
        for data in (b"", b"not an object"):
            self.damage(f"{self.good}:{payload_upload.PAYLOAD_MANIFEST}", data)
            with self.subTest(data), self.assertRaisesRegex(common.SnapshotError, "is there and git could not read it"):
                self.found(self.none, self.good)
            for unreadable in (None, []):          # push, take-in and the cleanup; and the upgrade, which goes on past a manifest that makes no sense, not past a damaged object
                with self.subTest(data, unreadable=unreadable), self.assertRaisesRegex(SeafileAPIError, "is there and git could not read it"):
                    payload2.needed_by(self.ask, [self.good], [], unreadable)

    def ask(self, args: "list[str]", input_bytes: "bytes | None" = None) -> "tuple[bytes, bytes, int]":
        done = subprocess.run(["git", "-C", str(self.repo), *args], input=input_bytes, capture_output=True)
        return done.stdout, done.stderr, done.returncode

    def test_a_noisy_git_is_no_damage(self):
        """A trace or a warning on the error output stops nothing when every snapshot answers."""
        with patch.dict(os.environ, {"GIT_TRACE": "1"}):
            self.assertEqual(len(self.found(self.none, self.good)), 1)
            self.assertEqual(payload2.needed_by(self.ask, [self.good], []), {SHA})

    def test_a_noisy_git_costs_no_process_for_each_commit(self):
        """A trace or a warning at every start of git: 100 commits took 9 to 12 seconds, a long history hours, without a word."""
        tip = self.none
        commits = [tip := self.git("commit-tree", f"{self.none}^{{tree}}", "-p", tip, "-m", f"c{i}") for i in range(12)]
        started: "list[int]" = []

        def ask(args, input_bytes=None):
            started.append(1)
            return self.ask(args, input_bytes)

        real = gitrun._run
        with patch.dict(os.environ, {"GIT_TRACE": "1"}):
            self.assertEqual(payload2.needed_by(ask, [tip], []), set())
            self.assertLessEqual(len(started), 5)
            started.clear()
            with patch.object(gitrun, "_run", lambda *a, **k: (started.append(1), real(*a, **k))[1]):
                self.assertEqual(self.found(*commits), [])
            self.assertLessEqual(len(started), 3)

    def test_the_second_question_tells_a_folder_without_a_manifest_from_one_with_it(self):
        path = pathlib.PurePosixPath(payload_upload.PAYLOAD_MANIFEST)
        (self.repo / payload_upload.PAYLOAD_MANIFEST).unlink()
        other = self.commit({f"{path.parent}/mtimes.json": "{}", f"{path.parent}/not {path.name}": "{}"})
        self.assertIsNone(payload2.unread_manifest(self.ask, [self.none, other]))
        self.assertEqual(payload2.unread_manifest(self.ask, [self.none, other, self.good]), self.good)
        shutil.rmtree((self.repo / payload_upload.PAYLOAD_MANIFEST).parent)
        a_file = self.commit({str(path.parent): "a file of that name"})
        with patch.object(payload2, "_TREES_AT_ONCE", 2):          # and in more than one group
            try:
                self.assertIsNone(payload2.unread_manifest(self.ask, [self.none, other, a_file]))
            except SeafileAPIError as exc:
                self.fail(f"an honest history was refused: {exc}")
            self.assertEqual(payload2.unread_manifest(self.ask, [self.none, other, a_file, self.none, self.good]), self.good)
        with self.assertRaises(SeafileAPIError):
            payload2.unread_manifest(self.ask, [self.none, "f" * 40])
        self.assertIsNone(payload2.unread_manifest(self.ask, []))

    def test_a_deleted_folder_is_not_a_snapshot_without_large_files(self):
        self.lose(f"{self.good}:{pathlib.PurePosixPath(payload_upload.PAYLOAD_MANIFEST).parent}")
        with patch.dict(os.environ, {"GIT_TRACE": "1"}):
            with self.assertRaises(common.SnapshotError):
                self.found(self.none, self.good)
            with self.assertRaises(SeafileAPIError):
                payload2.needed_by(self.ask, [self.good], [])

    def test_an_answer_cut_short_or_garbled_is_not_one_without_large_files(self):
        for said in ("", f"{self.none}:{payload_upload.PAYLOAD_MANIFEST} missing\n", f"{self.none}:{payload_upload.PAYLOAD_MANIFEST} missing\nsomething else\n"):
            with self.subTest(said), patch.object(gitrun, "git", lambda *a, **k: subprocess.CompletedProcess(a, 0, said, "")), self.assertRaises(common.SnapshotError):          # noqa: B023
                self.found(self.none, self.good)

    def test_one_that_makes_no_sense_stops_the_run_and_says_what_is_not_done(self):
        oid = self.found(self.commit({payload_upload.PAYLOAD_MANIFEST: "<<<<"}))
        with self.assertRaisesRegex(common.SnapshotError, "refusing to push it"):
            list(payload_manifest.manifest_items(self.git_dir, None, oid, cwd=self.repo, refusal="refusing to push it"))


class NoSecondCopy(unittest.TestCase):
    PACKAGE = pathlib.Path(__file__).resolve().parent.parent / "git_remote_seafile" / "snapshot"
    #: every function that asks git for the bytes or the kind of an object itself, and why it is not one of the two readers' work
    READERS = {
        "gitrun.py": {"read_file"}, "payload_manifest.py": {"manifests_in", "manifest_items"},
        "branches.py": {"warn_if_foreign_chain"}, "payload_guards.py": {"tool_of_commit"}, "status.py": {"_status_tip_facts"},          # `show -s`: the message of a commit
        "remote_ops.py": {"is_restored_snapshot"},          # chooses between two refusals only
        "restore_run.py": {"links_written_as_text", "verify_restore"}, "vault_store.py": {"_stored_with_another_size"},          # by object id
    }

    def test_no_other_function_reads_a_file_of_a_snapshot_itself(self):
        found: "dict[str, set[str]]" = {}
        for path in sorted(self.PACKAGE.glob("*.py")):
            for function in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(function, ast.FunctionDef) and any(
                        isinstance(node, (ast.List, ast.Tuple)) and any(isinstance(e, ast.Constant) and e.value in ("show", "cat-file") for e in node.elts) for node in ast.walk(function)):
                    found.setdefault(path.name, set()).add(function.name)
        self.assertEqual(found, self.READERS, "use gitrun.read_file or payload_manifest.manifests_in; a function that is gone or renamed leaves the list")

    def test_the_cleanup_and_the_push_use_it(self):
        for module in (payload_gc_run, payload_history, payload_upload):
            self.assertIn("payload_manifest.manifests_in(", pathlib.Path(module.__file__).read_text(encoding="utf-8"), module.__name__)


if __name__ == "__main__":
    unittest.main()
