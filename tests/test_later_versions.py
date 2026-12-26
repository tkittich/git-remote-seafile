"""What a file of a later version meets here: it is refused as that, never read as if it were understood, never called damage and never deleted (the format review of 2026-12-27; DESIGN.md
4.4, "Rules for later writers").  Run with ``unittest``, not pytest."""

from __future__ import annotations

import json
import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import test_overlay_cli  # noqa: E402
import test_payload2  # noqa: E402
import test_upgrade2  # noqa: E402

from git_remote_seafile import later, payload2, repolog, upgrade2  # noqa: E402
from git_remote_seafile.blob import overlay_cli  # noqa: E402
from git_remote_seafile.snapshot import payload_upload  # noqa: E402

SHA = "ab" * 32


def manifest(**changed) -> str:
    return json.dumps({"format": 2, "files": [{"path": "big.bin", "sha256": SHA, "size": 5, "mode": "100644", "mtime_ns": 1}], **changed})


class ALaterManifest(unittest.TestCase):
    """F1: a plain push read ``files`` whatever the format said, and passed a commit whose other files were nowhere."""

    def test_a_later_format_or_a_later_tool_is_newer_whatever_else_it_holds(self):
        for text in (manifest(format=3), manifest(format=3, files=[]), json.dumps({"format": 3, "parts": []}), manifest(min_git_remote_seafile="99.0"), manifest(min_git_remote_seafile="v99.0.0rc1")):
            with self.subTest(text), self.assertRaisesRegex(repolog.NewerFormat, "upgrade git-remote-seafile"):
                payload2.manifest_hashes(text, "x")

    def test_what_was_read_before_still_is(self):
        old = json.loads(manifest())
        del old["format"]
        for text in (manifest(), json.dumps(old), manifest(format=1), manifest(format=None), manifest(format="odd"), manifest(min_git_remote_seafile="0.9.0"), manifest(min_git_remote_seafile="odd"),
                     manifest(min_git_remote_seafile=None), manifest(extra=1)):
            with self.subTest(text):
                self.assertEqual(payload2.manifest_hashes(text, "x"), {SHA})

    def test_a_release_candidate_reads_what_asks_for_its_release(self):
        for have, needed, newer in (("0.12.0rc12", "0.12.0", False), ("0.12.0rc12", "0.12.1", True), ("0.12.0", "0.12.0rc1", False), ("0.12.0", "0.13", True)):
            with self.subTest((have, needed)), patch.object(later, "__version__", have):
                self.assertIs(later.asks_for_newer(needed), newer)

    def test_the_helper_and_the_snapshot_tool_know_the_same_format(self):
        self.assertEqual(payload2.MANIFEST_FORMAT, payload_upload.PAYLOAD_FORMAT)


class APushOfALaterManifest(test_payload2.PushCase):
    def test_it_is_refused_and_nothing_is_written(self):
        (self.src / ".seafile-payload").mkdir()
        test_payload2.commit_file(self.src, payload2.MANIFEST_PATH, manifest(format=3, files=[], parts=["x"]), "later", self.env)
        pushed = self.push_args()
        self.assertNotEqual(pushed.returncode, 0)
        self.assertIn("is in format 3: upgrade git-remote-seafile", pushed.stderr)
        self.assertNotIn("Traceback", pushed.stderr)
        self.assertIsNone(repolog.read_head(self.client, self.rid, test_payload2.REPO))


class AnUpgradeOverALaterManifest(test_upgrade2.UpgradeCase):
    def test_it_is_refused_before_the_lock_and_by_the_dry_run(self):
        """``upgrade`` passes over a manifest nobody can read; one of a later version can be read, by a later version."""
        self._vault_with([], [b"zzzz"])
        test_upgrade2.commit_file(self.src, ".seafile-payload/manifest.json", manifest(format=3), "later", self.env)
        test_upgrade2.format1.push(self.client, self.rid, test_upgrade2.REPO, self.src, self.env, ["refs/heads/main"])
        before = dict(self.files)
        for check_only in (True, False):
            with self.subTest(check_only=check_only), self.assertRaisesRegex(repolog.NewerFormat, "upgrade git-remote-seafile"):
                upgrade2.upgrade(self.client, self.rid, test_upgrade2.REPO, say=lambda text: None, sleep=lambda s: None, check_only=check_only)
            self.assertEqual({k for k in self.files if "/refs" in k or "/objects" in k or "lock" in k}, {k for k in before if "/refs" in k or "/objects" in k or "lock" in k})
        said = self.upgrade(check=False)
        self.assertNotEqual(said.returncode, 0)
        self.assertNotIn("Traceback", said.stderr)


class EveryCommandAsksTheMarker(test_overlay_cli._Cli):
    """F2: the marker's ``incompat`` list is how a later version stops this one, and ``ls`` and ``config`` never read it: a list of files with some missing, exit 0."""

    #: How each command of the table is run here.  ``root`` concerns this machine only and names no store.
    RUNS: "dict[str, list[tuple[str, ...]]]" = {
        "init": [("init", test_overlay_cli.ADDRESS)], "upgrade": [("upgrade",), ("upgrade", "--dry-run")], "free": [("free",)], "root": [], "put": [("put", "d2"), ("put", "d2", "--dry-run")],
        "get": [("get", "d", "-o", "back"), ("get", "d", "-o", "back", "--dry-run")], "cat": [("cat", "d/a.txt")], "delete": [("delete", "d/a.txt", "--yes"), ("delete", "d/a.txt", "--dry-run")],
        "undo": [("undo",), ("undo", "--dry-run")], "config": [("config",), ("config", "wait"), ("config", "wait", "60d")],
        "status": [("status",), ("status", "--verify"), ("status", "--repair", "--yes")], "ls": [("ls",), ("ls", "--deleted"), ("ls", "--history", "d/a.txt")]}

    def marked(self, **changed: object) -> None:
        """The marker as a later version left it, and a store object that has not read it yet, as every command starts with."""
        key = next(k for k in self.stub.files[self.rid] if k.endswith("/.seafile-store"))
        self.stub.files[self.rid][key] = json.dumps({**json.loads(self.stub.files[self.rid][key]), **changed}).encode()
        self.stub.touch(self.rid, key)

    def asked(self, *argv: str) -> "tuple[int, str]":
        self.store._marker_checked = False
        self.store._read_only_because = []
        code, out, err = self.sf(*argv)
        return code, out + err

    def setUp(self) -> None:
        super().setUp()
        self.rid = self.store.repo_id
        self.write("d/a.txt")
        self.write("d2/b.txt", b"other")
        self.ok("init", test_overlay_cli.ADDRESS)
        self.ok("put", "d")

    def test_the_whole_table_refuses_a_store_that_needs_a_later_version(self):
        self.assertEqual(set(self.RUNS), set(overlay_cli.COMMANDS), "a command that is new or gone: say here how it is run")
        for changed, words in (({"incompat": ["z"]}, "use a newer sfblob"), ({"format": 2}, "upgrade git-remote-seafile"), ({"incompat": "z"}, "use a newer sfblob")):
            self.marked(**{"incompat": [], "format": 1, **changed})
            before = dict(self.stub.files[self.rid])
            config = (self.cfg / "overlay.json").read_bytes()
            for runs in self.RUNS.values():
                for argv in runs:
                    if argv[0] == "init":
                        (self.cfg / "overlay.json").unlink()          # a machine that sets the store up: one that has it says so and asks nothing
                    with self.subTest(changed=changed, argv=argv):
                        code, said = self.asked(*argv)
                        self.assertNotEqual(code, 0, said)
                        self.assertIn(words, said)
                        self.assertEqual(self.stub.files[self.rid], before)
                    if argv[0] == "init":
                        (self.cfg / "overlay.json").write_bytes(config)

    def test_a_store_marked_read_only_or_with_a_name_to_ignore_is_still_read(self):
        for changed in ({"ro_compat": ["z"]}, {"compat": ["z"]}):
            self.marked(**{"ro_compat": [], **changed})
            for argv in (("ls",), ("ls", "--deleted"), ("config",), ("config", "wait")):
                with self.subTest(changed=changed, argv=argv):
                    code, said = self.asked(*argv)
                    self.assertEqual(code, 0, said)


if __name__ == "__main__":
    unittest.main()
