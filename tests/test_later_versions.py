"""What a file of a later version meets here: it is refused as that, never read as if it were understood, never called damage and never deleted (the format review of 2026-12-27; DESIGN.md
4.4, "Rules for later writers").  Run with ``unittest``, not pytest."""

from __future__ import annotations

import bz2
import dataclasses
import contextlib
import gzip
import hashlib
import io
import json
import lzma
import pathlib
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import test_gc2  # noqa: E402
import test_overlay_cli  # noqa: E402
import test_payload2  # noqa: E402
import test_upgrade2  # noqa: E402

from e2e_harness import run_git, run_helper  # noqa: E402
from git_remote_seafile import gc2, later, lists2, payload2, repolog, upgrade2  # noqa: E402
from git_remote_seafile.client import SeafileAPIError, SeafileConnectionError  # noqa: E402
from git_remote_seafile.blob import format_v1 as fmt, overlay_cli  # noqa: E402
from git_remote_seafile.snapshot import mtimes, payload_upload  # noqa: E402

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


class ALaterRecordOfFileTimes(unittest.TestCase):
    def test_a_restore_says_why_no_time_was_set(self):
        """F11: only "the modification time of 1 restored file(s) could not be set"."""
        with tempfile.TemporaryDirectory() as tmp:
            record = pathlib.Path(tmp) / ".seafile-payload" / "mtimes.json"
            record.parent.mkdir()
            for found, words in ((2, "is in format 2, which a newer version wrote: upgrade git-remote-seafile"), (0, ""), (None, "")):
                record.write_text(json.dumps({"format": found, "files": {"a": 1}}), encoding="utf-8")
                with self.subTest(found), contextlib.redirect_stderr(io.StringIO()) as said:
                    self.assertEqual(mtimes.apply_recorded_mtimes(pathlib.Path(tmp)), (0, 1))
                self.assertIn(words, said.getvalue())
                self.assertEqual(bool(words), bool(said.getvalue()))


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


class AnOlderClientPushedALaterManifest(test_upgrade2.UpgradeCase):
    """Review of F1: the take-in found it only after it had copied the packs, so each run left two more; every push was refused with the advice to run that ``upgrade``, and no other way out."""

    def stopped(self, text: str) -> str:
        """An older client's push of a snapshot with *text* for a manifest, taken in twice by this version; returns what it said."""
        self.upgrade()
        run_git(["checkout", "-q", "-b", "late"], self.src, self.env)
        (self.src / ".seafile-payload").mkdir()
        test_upgrade2.commit_file(self.src, payload2.MANIFEST_PATH, text, "later", self.env)
        test_upgrade2.format1.push(self.client, self.rid, test_upgrade2.REPO, self.src, self.env, ["refs/heads/late"])
        run_git(["checkout", "-q", "main"], self.src, self.env)
        test_upgrade2.commit_file(self.src, "c.txt", "three\n", "third", self.env)
        looked = run_helper(["upgrade", test_upgrade2.URL, "--dry-run"], self.src, self.env)
        self.assertIn("did not open the packfiles", looked.stdout + looked.stderr)
        said = self.upgrade(check=False)
        after_one = dict(self.files)
        again = self.upgrade(check=False)
        self.assertEqual(dict(self.files), after_one, "a run again left something")
        for done in (said, again):
            self.assertNotEqual(done.returncode, 0)
            self.assertIn("Nothing was taken in and nothing is lost, but until this is settled nobody can push here", done.stderr)
        self.assertEqual(self.head().seq, 0)
        refused = self.push()
        self.assertIn("run 'git-remote-seafile upgrade", refused.stderr)
        return again.stderr

    def push(self):
        return run_git(["push", "origin", "main"], self.src, self.env, check=False)

    def test_a_newer_version_takes_it_in_and_pushing_goes_on(self):
        self.assertIn("with that newer version", self.stopped(manifest(format=3)))
        with patch.object(payload2, "MANIFEST_FORMAT", 3):
            upgrade2.upgrade(self.client, self.rid, test_upgrade2.REPO, say=lambda text: None, sleep=lambda s: None)
        state = self.head().state
        self.assertEqual((state.refs["refs/heads/late-from-old-client"], state.lost), (self.sha("late"), (SHA,)))
        done = self.push()
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_without_one_the_advice_to_leave_it_out_is_followed_and_pushing_goes_on(self):
        for number, text in enumerate((manifest(format=3), "<<<<<<< ours\n")):
            with self.subTest(text):
                if number:
                    self.suffix = "-senseless"
                    self.setUp()
                said = self.stopped(text)
                self.assertIn("leaves out every one of these: refs/heads/late.", " ".join(said.split()))          # W549: another branch in the same folder went too, unsaid
                folder = re.search(r"move (refs\.pre2-\S+) out of the repository's folder", said).group(1)
                for path in [p for p in self.files if p.startswith(f"{test_upgrade2.REPO}/{folder}/")]:
                    self.files[f"/kept/{path.rsplit('/', 1)[-1]}"] = self.files.pop(path)
                self.stub.touch(self.rid, f"{test_upgrade2.REPO}/refs")
                done = self.push()
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(run_helper(["gc", test_upgrade2.URL], self.src, self.env, check=False).returncode, 0)


class AnOldPushWaitsWhileAnIndexIsDamaged(test_upgrade2.UpgradeCase):
    def test_the_take_in_names_the_way_out_and_it_works(self):
        """W559: it locked older versions out, copied, and ended in "the list file ... is missing", with no word of what to do; every push is refused until it is taken in."""
        self.upgrade()
        self.stub.dirs.setdefault(self.rid, set()).add(f"{test_upgrade2.REPO}/lists2")
        name = f"{SHA}-1-deadbeef"
        self.client.mkdir_p(self.rid, f"{test_upgrade2.REPO}/{payload2.FOLDER}/{SHA[:2]}")
        self.client.upload_file(self.rid, f"{test_upgrade2.REPO}/{payload2.FOLDER}/{SHA[:2]}", name, b"large", replace=False)
        listed = payload2.write_index(self.client, self.rid, test_upgrade2.REPO, 1, [name])
        repolog.commit(self.client, self.rid, test_upgrade2.REPO, lambda state: dataclasses.replace(state, indexes=(listed,)), started_from=None)
        run_git(["checkout", "-q", "-b", "late"], self.src, self.env)
        test_upgrade2.commit_file(self.src, "late.txt", "late\n", "later", self.env)
        test_upgrade2.format1.push(self.client, self.rid, test_upgrade2.REPO, self.src, self.env, ["refs/heads/late"])
        path = f"{test_upgrade2.REPO}/lists2/{listed.name}"
        whole = self.files[path]
        for damage in (b"junk", None):
            if damage is None:
                del self.files[path]
            else:
                self.files[path] = damage
            self.stub.touch(self.rid, f"{test_upgrade2.REPO}/lists2")
            before = dict(self.files)
            for flags in ((), ("--dry-run",)):
                said = run_helper(["upgrade", test_upgrade2.URL, "--yes", *flags], self.src, self.env, check=False)
                self.assertNotEqual(said.returncode, 0)
                self.assertRegex(said.stdout + said.stderr, "not started: the list file index-1-.*Run 'git-remote-seafile repair \\S+' from a clone that has the history, then run the upgrade again")
            self.assertEqual(dict(self.files), before, "not started")
        self.files[path] = whole
        self.stub.touch(self.rid, path)
        self.stub.faults["raw_404_on"] = listed.name
        for command in (["upgrade", test_upgrade2.URL, "--yes"], ["upgrade", test_upgrade2.URL, "--dry-run"]):
            said = run_helper(command, self.src, self.env, check=False)
            self.assertRegex(said.stdout + said.stderr, "not started: .* is listed but could not be read. Run the upgrade again. If it says this every time, try from another computer", "one the server names and never gives")
        self.stub.faults.pop("raw_404_on")
        # under its right hash, in a spelling no writer uses, or with something else than object names in it: ``repair`` called it whole
        for number, odd in enumerate((b'{ "format": 2, "names": [] }', b'{"format":2,"names":["not-an-object"]}')):
            with self.subTest(odd):
                record = dataclasses.replace(listed, name=f"index-1-0000000{number}", sha256=hashlib.sha256(odd).hexdigest())
                self.files[f"{test_upgrade2.REPO}/lists2/{record.name}"] = odd
                self.stub.touch(self.rid, f"{test_upgrade2.REPO}/lists2/{record.name}")
                repolog.commit(self.client, self.rid, test_upgrade2.REPO, lambda state, record=record: dataclasses.replace(state, indexes=(record,)), started_from=None)
                self.assertEqual(self.upgrade(check=False).stderr.count("git-remote-seafile repair"), 1)
                looked = run_helper(["doctor", test_upgrade2.URL], self.src, self.env, check=False)
                self.assertNotEqual(looked.returncode, 0, looked.stdout + looked.stderr)
                self.assertIn(record.name, looked.stdout + looked.stderr)
                done = run_helper(["repair", test_upgrade2.URL], self.src, self.env, check=False)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertNotIn("nothing to repair", (done.stdout + done.stderr).lower())
                self.assertNotIn(record, self.head().state.indexes)
        said = b'{"format":2,"lost":[{"why":"x"}],"names":[]}'          # every reader of an index takes this one: it stays
        record = dataclasses.replace(listed, name="index-1-00000009", sha256=hashlib.sha256(said).hexdigest())
        self.files[f"{test_upgrade2.REPO}/lists2/{record.name}"] = said
        self.stub.touch(self.rid, f"{test_upgrade2.REPO}/lists2/{record.name}")
        repolog.commit(self.client, self.rid, test_upgrade2.REPO, lambda state: dataclasses.replace(state, indexes=(record,)), started_from=None)
        run_helper(["repair", test_upgrade2.URL], self.src, self.env, check=False)
        self.assertIn(record, self.head().state.indexes)
        done = self.upgrade(check=False)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.head().state.refs["refs/heads/late-from-old-client"], self.sha("late"))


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

    def test_a_damaged_or_deleted_marker_is_restored_as_the_advice_says_and_the_store_works(self):
        """The advice was to remove the marker and run ``put`` again, which then refused the folder: its files are there."""
        key = next(k for k in self.stub.files[self.rid] if k.endswith("/.seafile-store"))
        good = self.stub.files[self.rid][key]
        for bad, words in ((b"not json", "restore an earlier version"), (b"", "restore an earlier version"), (b"[]", "restore an earlier version"), (None, "from the library's trash or history")):
            if bad is None:
                del self.stub.files[self.rid][key]
            else:
                self.stub.files[self.rid][key] = bad
            self.stub.touch(self.rid, key)
            self.write("d2/new.txt", repr(bad).encode())          # a put of what is there already writes nothing and asks for no marker
            for argv in (("put", "d2"), ("put", "d2", "--dry-run"), ("status",), ("free",), *((("ls",), ("get", "d", "-o", "back"), ("cat", "d/a.txt")) if bad is not None else ())):
                with self.subTest(bad=bad, argv=argv):
                    code, said = self.asked(*argv)
                    self.assertEqual(code, 1, said)
                    self.assertIn(words, said)
                    self.assertNotIn("make it a store", said)
            self.stub.files[self.rid][key] = good
            self.stub.touch(self.rid, key)
            for argv in (("ls",), ("put", "d2")):
                self.assertEqual(self.asked(*argv)[0], 0, argv)

    def test_a_marker_that_could_not_be_read_ends_the_whole_command_not_part_of_it(self):
        """The guide's table: 1 refused or failed, a server error too; 3 the network; 4 only for a part of a ``get``.  A ``get`` whose marker could not be read said 4: each file had failed by itself."""
        real = self.store.client.get_file_bytes
        for error, exit_code in ((SeafileAPIError("HTTP 500"), 1), (SeafileConnectionError("the connection dropped"), 3)):
            def read(repo_id, path, error=error, **k):
                if path.endswith("/.seafile-store"):
                    raise error
                return real(repo_id, path, **k)

            with patch.object(self.store.client, "get_file_bytes", read):
                for argv in (("get", "d", "-o", "back"), ("cat", "d/a.txt"), ("ls",), ("config",)):
                    with self.subTest(error=str(error), argv=argv):
                        code, said = self.asked(*argv)
                        self.assertEqual(code, exit_code, said)
                        self.assertNotIn("restore", said)

    def test_a_store_marked_read_only_or_with_a_name_to_ignore_is_still_read(self):
        for changed in ({"ro_compat": ["z"]}, {"compat": ["z"]}):
            self.marked(**{"ro_compat": [], **changed})
            for argv in (("ls",), ("ls", "--deleted"), ("config",), ("config", "wait")):
                with self.subTest(changed=changed, argv=argv):
                    code, said = self.asked(*argv)
                    self.assertEqual(code, 0, said)


#: What each compression makes of a text; zstd by its first bytes, for the Pythons that cannot write it.
COMPRESSED = {"zstd": b"\x28\xb5\x2f\xfd" + b"a frame" * 9, "xz": lzma.compress(b"text" * 9), "bzip2": bz2.compress(b"text" * 9)}


class AnotherCompressionIsSeen(unittest.TestCase):
    def test_each_is_named_and_nothing_this_version_writes_is(self):
        for name, data in COMPRESSED.items():
            self.assertEqual(later.compression(data), name)
        for data in (b"", b"{}", b"BZh", b"BZhello, a text", b"\x28\xb5", gzip.compress(b"x", mtime=0), b"PACK", b"\x00" * 9, lzma.compress(b"x", format=lzma.FORMAT_ALONE)):
            self.assertEqual(later.compression(data), "", data)


class _ARepository(test_gc2.Gc2Case):
    def add(self, **changed: object) -> None:
        head = self.head()
        body = json.loads(repolog.encode(head.seq + 1, head.digest, head.state, "n" * 32).split(b"\n")[0])
        body.update(changed)
        line = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("ascii")
        self.put(repolog.entry_path(test_gc2.REPO, head.seq + 1), line + b"\n" + hashlib.sha256(line).hexdigest().encode() + b"\n")

    def put(self, path: str, data: bytes) -> None:
        self.files[path] = data
        self.stub.touch(self.rid, path)

    def says_newer(self, *commands: str) -> None:
        before = dict(self.files)
        for command in commands:
            done = run_helper([command, test_gc2.URL], self.src, self.env, check=False)
            with self.subTest(command=command):
                said = done.stdout + done.stderr
                self.assertNotEqual(done.returncode, 0, said)
                self.assertIn("upgrade git-remote-seafile", said)
                for wrong in ("Traceback", "a backup", "is damaged", "git-remote-seafile repair", "nothing to repair"):
                    self.assertNotIn(wrong, said)
                self.assertEqual(dict(self.files), before)


class ARepositoryCompressedAnotherWay(_ARepository):
    """F3: a whole zstd entry was called void, with the advice to restore a backup, and a whole list damaged, with the advice to run ``repair``."""

    def test_a_log_entry(self):
        path = repolog.entry_path(test_gc2.REPO, self.head().seq + 1)
        for data in COMPRESSED.values():
            self.put(path, data)
            with self.assertRaisesRegex(repolog.NewerFormat, "is compressed with"):
                repolog.read_head(self.client, self.rid, test_gc2.REPO)
        self.says_newer("doctor", "repair", "gc")

    def test_a_list_file_and_repair_does_not_say_all_is_well(self):
        """A list of a later ``format`` too: ``repair`` judged a list by its hash alone and ended in "nothing to repair", exit 0."""
        for number, data in enumerate((*COMPRESSED.values(), b'{"format":3,"names":[]}')):
            name = f"retired-1-{number:08x}"
            self.put(f"{test_gc2.REPO}/lists2/{name}", data)
            first = self.head().state.retired[0]
            self.add(retired=[{"name": name, "sha256": hashlib.sha256(data).hexdigest(), "kind": first.kind, "since": first.since}])
            self.says_newer("doctor", "repair")
            done = run_helper(["gc", test_gc2.URL], self.src, self.env, check=False)
            said = done.stdout + done.stderr
            self.assertRegex(said, f"a retired list could not be read, so nothing was forgotten or swept in this run: the list file {name} is .*: upgrade git-remote-seafile", "W558")
            self.assertNotIn("git-remote-seafile repair", said)
            self.assertIn(f"{test_gc2.REPO}/lists2/{name}", self.files)

    def test_a_retired_list_of_a_later_kind_says_that_an_upgrade_may_help(self):
        first = self.head().state.retired[0]
        self.add(retired=[{"name": first.name, "sha256": first.sha256, "kind": "archived", "since": first.since}])
        with self.assertRaisesRegex(repolog.LogError, "a kind this version does not know, 'archived': a newer git-remote-seafile may have written it"):
            self.head()

    def test_a_gzip_file_that_is_damaged_is_still_damage(self):
        whole = self.files[repolog.entry_path(test_gc2.REPO, self.head().seq)]
        self.put(repolog.entry_path(test_gc2.REPO, self.head().seq + 1), gzip.compress(whole, mtime=0)[:-9])
        with self.assertRaises(repolog.LogError) as caught:
            repolog.writer_head(self.client, self.rid, test_gc2.REPO)
        self.assertNotIsInstance(caught.exception, repolog.NewerFormat)


class AStoreCompressedAnotherWay(test_overlay_cli._Cli):
    """F3: ``status --repair`` deleted a whole zstd layer, and ``put`` wrote on without it."""

    def setUp(self) -> None:
        super().setUp()
        self.ok("init", test_overlay_cli.ADDRESS)
        self.write("d/a.txt")
        self.ok("put", "d")
        self.files = self.stub.files[self.store.repo_id]

    def path_of(self, kind: str) -> str:
        """A name this version gives a file of *kind*; ``seq`` one above the layer that is there."""
        return fmt.path_of(kind, {"seq": 2, "name": "wait"}, "ab" * 32)

    def test_no_kind_of_record_is_taken_for_damage(self):
        for kind in ("layer", "pending", "undo", "delete", "setting"):
            path = self.path_of(kind)
            for name, data in COMPRESSED.items():
                with self.subTest(kind=kind, name=name), self.assertRaisesRegex(fmt.TooNew, name):
                    fmt.decode(path, data)
            with self.subTest(kind=kind), self.assertRaises(fmt.FormatError) as caught:
                fmt.decode(path, gzip.compress(b"{}", mtime=0)[:-9])
            self.assertNotIsInstance(caught.exception, fmt.TooNew)

    def test_repair_leaves_it_and_a_put_refuses(self):
        path = self.store.root + "/" + self.path_of("layer")
        self.files[path] = COMPRESSED["zstd"]
        self.stub.touch(self.store.repo_id, path)
        self.write("d2/b.txt", b"other")
        before = dict(self.files)
        for argv in (("status", "--repair", "--yes"), ("put", "d2"), ("free",), ("ls",)):
            code, out, err = self.sf(*argv)
            with self.subTest(argv=argv):
                self.assertRegex(out + err, "newer version|later format")
                self.assertTrue(code or argv[0] == "status", out + err)
                self.assertEqual(dict(self.files), before)

    def test_a_layer_whose_gzip_is_cut_short_is_still_removed_by_repair(self):
        path = self.store.root + "/" + self.path_of("layer")
        self.files[path] = gzip.compress(b"{}" * 50, mtime=0)[:-9]
        self.stub.touch(self.store.repo_id, path)
        self.sf("status", "--repair", "--yes")
        self.assertNotIn(path, self.files)

    def test_free_leaves_a_folder_in_staging_that_no_put_made(self):
        """F4: every folder there with no pending file of its name was deleted, a later version's upload in progress with it."""
        ours = [f"{'cd' * 32}", f"{'cd' * 32} (2)"]
        theirs = ["v2-uploads", "ab" * 16, "AB" * 32, "ab" * 33, f"{'ab' * 32}.v2", f"{'ab' * 32} (0)"]
        for name in ours + theirs:
            path = f"{self.store.root}/staging/{name}/part"
            self.files[path] = b"x" * 5
            self.stub.touch(self.store.repo_id, path)
        self.assertIn("2 staging folders (10 bytes)", self.ok("status"))
        self.assertIn("removed 2 staging folders", self.sf("free")[2])
        self.assertEqual({k.split("/staging/")[1].split("/")[0] for k in self.files if "/staging/" in k}, set(theirs))


class TheRulesForALaterWriter(_ARepository):
    """DESIGN.md 4.4, one test for each rule.  A change here changes what a version that is out can be asked to do, so it needs a reason."""

    def test_rule_1_a_plain_entry_that_raises_the_version_covers_any_encoding_after_it(self):
        """``read`` is what does it: see the next test."""
        seq = self.head().seq + 1
        self.add(read=2, write=2)
        self.put(repolog.entry_path(test_gc2.REPO, seq + 1), b"\x00\x01 an encoding of 2030")
        for ask in (repolog.read_head, repolog.writer_head):
            with self.subTest(ask.__name__), self.assertRaises(repolog.NewerFormat):
                ask(self.client, self.rid, test_gc2.REPO)

    def test_rule_1_an_entry_that_raises_write_alone_covers_none(self):
        """The strange entry is then damage at the end of the log, and the advice is to restore a backup."""
        seq = self.head().seq + 1
        self.add(write=2)
        self.put(repolog.entry_path(test_gc2.REPO, seq + 1), b"\x00\x01 an encoding of 2030")
        with self.assertRaisesRegex(repolog.LogDamaged, "unreadable final log entry"):
            repolog.writer_head(self.client, self.rid, test_gc2.REPO)

    def test_rule_1_a_known_compression_is_seen_at_the_newest_entry_and_any_other_costs_a_read_of_each(self):
        seq = self.head().seq + 1
        self.add(read=2, write=2)
        read = {}
        for name, data in (("zstd", COMPRESSED["zstd"]), ("other", b"\x00\x01 an encoding of 2030")):
            for each in range(seq + 1, seq + 9):
                self.put(repolog.entry_path(test_gc2.REPO, each), data)
            with patch.object(self.client, "get_file_bytes", wraps=self.client.get_file_bytes) as asked, self.assertRaises(repolog.NewerFormat):
                repolog.read_head(self.client, self.rid, test_gc2.REPO)
            read[name] = len({call.args[1] for call in asked.call_args_list})
        self.assertEqual(read, {"zstd": 1, "other": 9})

    def test_rule_2_a_new_key_is_ignored(self):
        data = b'{"format":2,"later":["what the names mean now"],"names":["objects/pack2/a"]}'
        name = "retired-1-00000001"
        self.put(f"{test_gc2.REPO}/lists2/{name}", data)
        self.assertEqual(lists2.read_list(self.client, self.rid, test_gc2.REPO, name, hashlib.sha256(data).hexdigest()), ["objects/pack2/a"])
        self.assertEqual(payload2.manifest_hashes(manifest(later=["what the files mean now"]), "x"), {SHA})

    def test_rule_4_a_new_folder_of_a_repository_is_left_alone(self):
        theirs = [f"{test_gc2.REPO}/{rest}" for rest in ("index3/0/a", "objects/pack3/a", "grs-tmp/v2/a")]
        for path in theirs:
            self.put(path, b"later")
        after = self.client.get_server_time() + 400 * test_gc2.DAY
        for clean in (gc2.forget, gc2.sweep):
            clean(self.client, self.rid, test_gc2.REPO, gc2.Report(), now=after)
        self.assertEqual([p for p in theirs if p not in self.files], [])


class TheRulesForALaterStore(test_overlay_cli._Cli):
    def test_rule_3_the_marker_covers_any_encoding_and_a_record_raises_v_or_needs(self):
        """That every command asks the marker is ``EveryCommandAsksTheMarker``."""
        self.ok("init", test_overlay_cli.ADDRESS)
        files = self.stub.files[self.store.repo_id]
        key = f"{self.store.root}/.seafile-store"
        strange = f"{self.store.root}/{fmt.path_of('layer', {'seq': 1}, 'ab' * 32)}"
        files[key] = json.dumps({**json.loads(files[key]), "incompat": ["z"]}).encode()
        files[strange] = b"\x00\x01 an encoding of 2030"
        for path in (key, strange):
            self.stub.touch(self.store.repo_id, path)
        self.store._marker_checked = False
        self.assertNotEqual(self.sf("status", "--repair", "--yes")[0], 0)
        self.assertIn(strange, files)
        record = {"v": 1, "kind": "setting", "nonce": "0" * 32, "seq": 1, "name": "wait", "value": 9 * 86400, "machine": "m"}
        for changed in ({"v": 2}, {"needs": ["z"]}):
            data = fmt.canon({**record, **changed})
            with self.subTest(changed), self.assertRaises(fmt.TooNew):
                fmt.decode(f"settings/{hashlib.sha256(data).hexdigest()}", data)

    def test_rule_4_a_new_folder_of_a_store_is_left_alone(self):
        self.ok("init", test_overlay_cli.ADDRESS)
        path = f"{self.store.root}/index2/0/a"
        self.stub.files[self.store.repo_id][path] = b"later"
        self.stub.touch(self.store.repo_id, path)
        self.sf("free")
        self.sf("status", "--repair", "--yes")
        self.assertIn(path, self.stub.files[self.store.repo_id])


if __name__ == "__main__":
    unittest.main()
