"""Witness the effects at the bytes, checkout and working-tree boundaries."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_overlay_cli import _Cli, ADDRESS  # noqa: E402
from test_push2 import PushCase, run_git  # noqa: E402
from test_repolog import Base, REPO, A  # noqa: E402
from test_snapshot_payload import _PayloadFixture, _git  # noqa: E402
from git_remote_seafile import lists2, repolog, push2  # noqa: E402
from git_remote_seafile.client import SeafileAPIError  # noqa: E402


class WriteBudget(Base):
    def test_entry_must_fit_before_any_upload(self):
        parent = self.commit("refs/heads/main", A)
        state = repolog.State(refs={"refs/heads/main": A}, x=repolog.canonical_json({"sample": "\u00e9" * 50}))
        length = len(repolog.encode(1, parent.digest, state, "a" * 32))
        before = self.files.copy()
        with patch.object(repolog, "MAX_ENTRY_BYTES", length - 1), patch.object(
            self.client, "upload_file", wraps=self.client.upload_file
        ) as upload:
            with self.assertRaisesRegex(repolog.LogError, "log entry exceeds"):
                repolog.append(self.client, self.rid, REPO, parent, state)
            upload.assert_not_called()
            self.assertEqual(self.head().digest, parent.digest)
        self.assertEqual(self.files, before)
        with patch.object(repolog, "MAX_ENTRY_BYTES", length):
            repolog.append(self.client, self.rid, REPO, parent, state)
            self.assertEqual(self.head().state.x, state.x)

    def test_list_and_seen_share_the_encoded_byte_limit(self):
        tips = {"refs/tags/caf\u00e9": A}
        names = [A + " refs/tags/caf\u00e9"]
        length = len(repolog.canonical_json({"format": 2, "names": names}).encode("ascii"))
        args = self.client, self.rid, REPO
        with patch.object(lists2, "MAX_LIST_BYTES", length - 1), patch.object(
            self.client, "upload_file", wraps=self.client.upload_file
        ) as upload:
            with self.assertRaisesRegex(SeafileAPIError, "list exceeds"):
                lists2.write_seen(*args, 1, tips)
            with self.assertRaisesRegex(SeafileAPIError, "list exceeds"):
                lists2.write_lists(*args, "removed", 1, names)
            with self.assertRaisesRegex(SeafileAPIError, "list exceeds"):
                lists2.write_list(*args, "index", 1, [], {"extra": names})
            upload.assert_not_called()
        for cap in (length, length + 1):
            with patch.object(lists2, "MAX_LIST_BYTES", cap):
                stored = lists2.write_seen(*args, 1, tips)
                self.assertEqual(lists2.read_seen(*args, stored), tips)


class FirstBranch(PushCase):
    def test_fresh_reader_gets_a_warning_and_cannot_publish(self):
        self.push("origin", "main")
        run_git(["tag", "tag"], self.src, self.env)
        self.push("origin", "refs/tags/tag")
        from test_push2 import REPO as pushed
        self.files[repolog.entry_path(pushed, 1)] = b"truncated"
        before = self.files.copy()
        other = self.work / "independent"
        other.mkdir()
        url = "seafile://testlib" + pushed
        result = run_git(["ls-remote", url], other, self.env, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("serving an older state for recovery", result.stderr)
        strict = run_git(["ls-remote", url], other, {**self.env, "SEAFILE_STRICT_REFS": "1"}, check=False)
        self.assertNotEqual(strict.returncode, 0)
        self.assertIn("unreadable final log", strict.stderr)
        from test_push2 import init_repo, commit_file
        fresh = init_repo(self.work / "new-push", self.env)
        commit_file(fresh, "new", "new", "new", self.env)
        failed = run_git(["push", url, "main:other"], fresh, self.env, check=False)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("unreadable final log", failed.stderr)
        self.assertEqual(self.files, before)

    def test_recovery_cannot_prune_a_mirror_with_no_watermark(self):
        from test_push2 import REPO as pushed
        self.push("origin", "main")
        run_git(["tag", "keep"], self.src, self.env)
        self.push("origin", "refs/tags/keep")
        url = "seafile://testlib" + pushed
        mirror = self.work / "mirror"
        run_git(["clone", "--mirror", url, str(mirror)], self.work, self.env)
        # A mirror imported from another transport has refs but no Seafile record.
        memory = mirror / "seafile-log-seen.json"
        if memory.exists():
            memory.rename(mirror / "saved-memory")
        before = run_git(["show-ref"], mirror, self.env).stdout
        self.assertIn("refs/tags/keep", before)
        self.files[repolog.entry_path(pushed, 1)] = b"truncated"
        result = run_git(["fetch", "--prune", "origin"], mirror, self.env, check=False)
        self.assertEqual(run_git(["show-ref"], mirror, self.env).stdout, before, result.stderr)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unreadable final log", result.stderr)
        fresh = self.work / "recovery"
        # Git sends "option cloning true" only after list. Up to that point
        # even a real clone looks exactly like a fetch with explicit pruning.
        recovered = run_git(["clone", url, str(fresh)], self.work, self.env, check=False)
        self.assertNotEqual(recovered.returncode, 0)
        self.assertIn("older listing could remove local refs", recovered.stderr)

    def test_even_an_empty_fetch_target_cannot_prune_from_an_older_listing(self):
        from test_push2 import REPO as pushed
        self.push("origin", "main")
        run_git(["tag", "keep"], self.src, self.env)
        self.push("origin", "refs/tags/keep")
        self.files[repolog.entry_path(pushed, 1)] = b"truncated"
        empty = self.work / "empty"
        run_git(["init", "-q", str(empty)], self.work, self.env)
        # A tag can appear after the last ref query and before Git prunes.
        self.assertFalse(run_git(["for-each-ref"], empty, self.env).stdout)
        result = run_git(["fetch", "--prune", "seafile://testlib" + pushed,
                          "+refs/tags/*:refs/tags/*"], empty, self.env, check=False)
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("older listing could remove local refs", result.stderr)

    def test_linked_worktrees_share_the_rollback_check(self):
        from test_push2 import REPO as pushed
        self.push("origin", "main")
        run_git(["tag", "-a", "keep", "-m", "only copy"], self.src, self.env)
        self.push("origin", "refs/tags/keep")
        linked = self.work / "linked"
        run_git(["worktree", "add", "--detach", str(linked), "HEAD"], self.src, self.env)
        before = self.sha("refs/tags/keep")
        del self.files[repolog.entry_path(pushed, 1)]
        result = run_git(["fetch", "--prune", "--prune-tags", "origin"], linked, self.env, check=False)
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("has seen entry 1", result.stderr)
        self.assertEqual(self.sha("refs/tags/keep"), before)

    def test_a_linked_push_protects_the_primary_and_legacy_observations(self):
        from test_push2 import REPO as pushed
        self.push("origin", "main")
        linked = self.work / "linked-source"
        run_git(["worktree", "add", "--detach", str(linked), "HEAD"], self.src, self.env)
        run_git(["tag", "keep"], linked, self.env)
        run_git(["push", "origin", "refs/tags/keep"], linked, self.env)
        memory = self.src / ".git/seafile-log-seen.json"
        old_path = Path(self.sha("--absolute-git-dir", linked)) / memory.name
        del self.files[repolog.entry_path(pushed, 1)]
        args = ["fetch", "--prune", "--prune-tags", "origin"]
        result = run_git(args, self.src, self.env, check=False)
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("has seen entry 1", result.stderr)
        memory.rename(old_path)  # the only record left by a pre-fix helper
        result = run_git(args, self.src, self.env, check=False)
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("linked worktree", result.stderr)
        self.assertEqual(self.sha("refs/tags/keep"), self.sha("main"))

    def test_first_branch_after_a_tag_checks_out(self):
        run_git(["tag", "v1"], self.src, self.env)
        self.push("origin", "refs/tags/v1")
        self.push("--atomic", "origin", "main:trunk")
        self.assertEqual(self.head().state.head, "refs/heads/trunk")
        checkout = self.clone("ordinary")
        self.assertEqual(self.sha("HEAD", checkout), self.sha("main"))
        self.assertTrue((checkout / "README.txt").is_file())

    def test_existing_and_explicit_heads_are_preserved(self):
        name = "refs/heads/chosen"
        other = "refs/heads/other"
        update = push2.Update(other, A, None)
        for base in (repolog.State(refs={name: A}, head=name),
                     repolog.State(refs={"refs/tags/v": A}, head=name)):
            self.assertEqual(push2._head(base, {other: A}, [update]), name)


class Anchored(_Cli):
    def test_wildcards_below_put_root_keep_nested_controls(self):
        self.ok("init", ADDRESS)
        for f in ("cache1/a", "top/f.tmp", "nested/cache1/a", "nested/top/f.tmp", "top/b.txt", "out1.log"):
            self.write("tree/" + f)
        args = ("put", "tree", "--exclude", "/cache*", "--exclude", "/top/*.tmp", "--exclude", "/out[12].log")
        for flags in (("--dry-run",), ()):
            rc, out, err = self.sf(*args, *flags)
            self.assertEqual(rc, 0, out + err)
            self.assertNotIn("matched nothing", out + err)
        out = self.home / "restore"
        self.ok("get", "tree", "-o", str(out))
        found = {p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()}
        self.assertEqual(found, {"tree/nested/cache1/a", "tree/nested/top/f.tmp", "tree/top/b.txt"})


class RecoveryNote(_PayloadFixture):
    def test_fresh_note_and_help_use_the_restore_command(self):
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        note = _git(self.vault, "show", "snapshot:.seafile-payload/README.txt")
        self.assertIn("seafile-snapshot restore", note)
        self.assertNotIn("payload/objects", note)
        text = subprocess.check_output([sys.executable, str(Path(__file__).resolve().parents[1] / "tools" / "seafile_snapshot.py"), "--help"], text=True)
        self.assertNotIn("payload/objects", text)
        self.assertIn("restore", text)


class Tail(Base):
    def test_unreadable_tail_stops_every_writer_before_callback(self):
        from git_remote_seafile import doctor2
        self.commit("refs/heads/main", A)
        self.files[self.path(1)] = b"damaged"
        args = self.client, self.rid, REPO
        head = self.head()
        self.assertEqual((head.seq, head.top), (0, 1))
        before = self.files.copy()
        with self.assertRaisesRegex(repolog.LogDamaged, "unreadable final log"):
            repolog.commit(*args, lambda state: self.fail("callback already ran"), started_from=None)
        with self.assertRaisesRegex(repolog.LogDamaged, "unreadable final log"):
            repolog.writer_head(*args)
        with self.assertRaisesRegex(repolog.LogDamaged, "unreadable final log"):
            repolog.append(*args, head, head.state)
        self.assertEqual(doctor2.check(*args)[0][0], "FAIL")
        self.assertEqual(self.files, before)

    def test_old_internal_void_with_valid_successor_is_readable(self):
        first = self.commit("refs/heads/main", A)
        self.files[self.path(1)] = b"bad"
        self.files[self.path(2)] = repolog.encode(2, first.digest, first.state, "c" * 32)
        self.assertEqual(self.head().seq, 2)
        self.assertEqual(self.commit("refs/tags/v", A).seq, 3)


class FolderNames(_Cli):
    def setUp(self):
        super().setUp()
        self.ok("init", ADDRESS)
        self.empty = self.home / "empty"
        self.empty.mkdir()
        self.write("dir", b"file")
        self.ok("put", "empty", "dir")
        self.empty.rmdir()

    def test_file_called_dir_and_an_empty_folder_are_distinct(self):
        out = self.ok("ls", "/")
        self.assertIn("dir  4 bytes", out)
        self.assertIn("empty/", out)
        self.assertNotIn("dir/", out)
        self.assertIn("empty", self.ok("ls", "empty"))
        self.assertIn("0 files", self.ok("ls", "--history", "empty"))

    def test_folder_metadata_is_recognized_before_deleting_any_file(self):
        for flag in ("--dry-run", "--yes"):
            rc, out, err = self.sf("delete", "dir", "empty", flag)
            self.assertEqual(rc, 1, out + err)
            self.assertIn("has no files to delete", out + err)
            self.assertIn("dir  4 bytes", self.ok("ls", "/"))

    def test_contents_only_still_needs_a_folder_destination(self):
        self.empty.write_bytes(b"local")
        for flags in (("--dry-run",), (), ("--overwrite",), ("-o", str(self.empty))):
            with self.subTest(flags=flags):
                rc, out, err = self.sf("get", "empty/", *flags)
                self.assertEqual(rc, 4, out + err)
                self.assertIn("not a folder", out + err)
                self.assertEqual(self.empty.read_bytes(), b"local")
        self.empty.unlink()
        self.ok("get", "empty/")
        self.assertFalse(self.empty.exists())

    def test_local_file_cannot_stand_in_for_a_folder(self):
        self.empty.write_bytes(b"local")
        for flags in (("--dry-run",), (), ("--overwrite",)):
            rc, out, err = self.sf("get", "empty", *flags)
            self.assertNotEqual(rc, 0, out + err)
            self.assertIn("not a folder", out + err)
            self.assertEqual(self.empty.read_bytes(), b"local")
