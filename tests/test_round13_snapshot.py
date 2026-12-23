"""Snapshot identity checks at the filesystem, revision and index boundaries."""

import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_snapshot_payload import _PayloadFixture, snap, requires_non_ascii_names  # noqa: E402


def _git(repo, *args, data=None):
    return subprocess.run(["git", "-C", str(repo), *args], input=data, capture_output=True, check=True).stdout


class SnapshotIdentityTests(_PayloadFixture):
    @requires_non_ascii_names
    def test_discovered_folders_exclude_only_their_own_spelling(self):
        source = self.case / "plain"
        source.mkdir()
        _git(source, "init", "-q", "-b", "main")
        _git(source, "config", "user.name", "Test")
        _git(source, "config", "user.email", "test@example.invalid")
        (source / "keep").write_bytes(b"keep")
        expected = {"keep"}
        for folder, neighbour in [(" myenv", "myenv"), ("caf\u00e9", "cafe\u0301"), ("e[1]", "e[[]1]")]:
            (source / folder).mkdir()
            (source / folder / "pyvenv.cfg").write_bytes(b"env")
            if not (source / neighbour).exists():  # some volumes normalise Unicode
                (source / neighbour).mkdir()
                (source / neighbour / "work.txt").write_bytes(b"work")
                expected.add(neighbour + "/work.txt")
        for threshold, content in [(10**9, b"first"), (1, b"changed")]:
            with self.subTest(threshold=threshold), patch.object(snap.prewrite, "_INDEX_ROUTE_MIN_PATHS", threshold):
                for path in expected:
                    (source / path).write_bytes(content)
                rc, out, err = self.run_tool("--source", source, "--vault", self.vault, "--no-push", "--default-excludes")
                self.assertEqual(rc, 0, out + err)
                names = _git(self.vault, "ls-tree", "-rz", "--name-only", "snapshot").decode().split("\0")
                self.assertEqual(set(filter(None, names)), expected)
                for path in expected:
                    self.assertEqual(_git(self.vault, "show", "snapshot:" + path), content)

    def test_tracked_literal_with_special_spelling_is_kept(self):
        for name in [" env", "a[1]", "a*b", "a?b", "x\\y"]:
            with self.subTest(name=name):
                self.assertTrue(snap.tracked_why([name + "/work.txt"], snap.literal_exclude(name)))

    def publish(self, versions):
        repo = self.case / "source"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "snapshot")
        parent = []
        for ref, content, names in versions:
            blob = _git(repo, "hash-object", "-w", "--stdin", data=content).strip()
            tree = _git(repo, "mktree", data=b"".join(b"100644 blob " + blob + b"\t" + n + b"\n" for n in names))
            commit = _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                          "commit-tree", tree.strip().decode(), *parent, "-m", "fixture").strip().decode()
            _git(repo, "update-ref", ref, commit)
            parent = ["-p", commit]
        with patch.dict(os.environ, self.env):
            _git(repo, "push", self.remote, *(f"{ref}:{ref}" for ref, _, _ in versions))

    def test_branch_and_tag_of_the_same_name(self):
        self.publish([("refs/tags/snapshot", b"old", [b"report.txt"]),
                      ("refs/heads/snapshot", b"new", [b"report.txt"])])
        for i, args in enumerate([["--branch", "snapshot", "--only", "report.txt"], ["--branch", "snapshot"], []]):
            with self.subTest(args=args):
                rc, out, err, into = self.restore(f"restore{i}", *args)
                self.assertEqual(rc, 0, out + err)
                self.assertEqual((into / "report.txt").read_bytes(), b"new")
                self.assertEqual(_git(into, "symbolic-ref", "HEAD").strip(), b"refs/heads/snapshot")
                self.assertEqual(_git(into, "status", "--porcelain"), b"")
                self.assertEqual(_git(into, "write-tree"), _git(into, "rev-parse", "refs/heads/snapshot^{tree}"))
        rc, out, err, into = self.restore("pin", "--ref", "refs/tags/snapshot", "--only", "report.txt")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((into / "report.txt").read_bytes(), b"old")

    @unittest.skipUnless(os.name == "nt", "Windows forbids a colon in a file name")
    def test_unholdable_paths_warn_about_staged_deletions_even_outside_selection(self):
        self.publish([("refs/heads/snapshot", b"x", [b"good.txt", b"odd:name.txt"])])
        for i, only in enumerate([["--only", "good.txt"], ["--only", "odd:name.txt"], []]):
            with self.subTest(only=only):
                rc, out, err, into = self.restore(f"restore{i}", "--branch", "snapshot", *only)
                self.assertEqual(_git(into, "status", "--porcelain").strip(), b"D  odd:name.txt")
                self.assertEqual(rc, 3, out + err)
                self.assertIn("staged for deletion", out)
                self.assertIn("Do not commit", out)
                self.assertEqual((into / "good.txt").exists(), i != 1)
                original = _git(into, "rev-parse", "refs/heads/snapshot")
                self.assertEqual(original, _git(into, "rev-parse", "HEAD"))
                # Even ignoring the warning and committing all staged changes
                # must not put the deletion on the recovered branch.
                _git(into, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                     "commit", "-qm", "accidental commit")
                self.assertEqual(_git(into, "rev-parse", "refs/heads/snapshot"), original)
                self.assertEqual(_git(into, "show", "refs/heads/snapshot:odd:name.txt"), b"x")
                self.assertIn("detached", out)
                if i == 1:
                    self.assertNotIn("verified byte-exact for the 1 selected", out)
                    self.assertIn("restored 0 files", out)
