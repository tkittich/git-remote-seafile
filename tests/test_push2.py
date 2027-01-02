"""Real git pushing to a repository in format 2 (the log) through the real helper."""

from __future__ import annotations

import contextlib
import io
import os
import pathlib
import sys
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git, run_helper  # noqa: E402

from git_remote_seafile import fence2, gc2, git_util, push2, remote2, repolog  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
REPO = "/fmt2"


class PushCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls._tmp = tempfile.TemporaryDirectory(prefix="grs-push2-")
        cls.work = pathlib.Path(cls._tmp.name)
        cls.env = make_helper_env(cls.work / "bin", cls.stub.base_url, REPO_ROOT)

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()
        cls._tmp.cleanup()

    def setUp(self):
        self.stub.reset()
        self.client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        self.rid = self.client.get_repo_id("testlib")
        self.files = self.stub.files.setdefault(self.rid, {})
        tag = self.id().rsplit(".", 1)[-1]
        self.tag = tag
        self.src = init_repo(self.work / f"src-{tag}", self.env)
        commit_file(self.src, "README.txt", "one\n", "first", self.env)
        run_git(["remote", "add", "origin", f"seafile://testlib{REPO}"], self.src, self.env)

    def head(self) -> repolog.Head:
        found = repolog.read_head(self.client, self.rid, REPO)
        assert found is not None
        return found

    def push(self, *args, check=True):
        return run_git(["push", *args], self.src, self.env, check=check)

    def push_args(self, *args):
        return run_git(["push", *args, "origin", "main"], self.src, self.env, check=False)

    def clone(self, name: str) -> pathlib.Path:
        dst = self.work / f"{name}-{self.tag}"
        run_git(["clone", f"seafile://testlib{REPO}", str(dst)], self.work, self.env)
        return dst

    def sha(self, rev: str, repo=None) -> str:
        return run_git(["rev-parse", rev], repo or self.src, self.env).stdout.strip()

    def once(self, when, what) -> None:
        """Run *what* at the first request whose path satisfies *when*, then stop looking."""
        def hook(path):
            return when(path)

        def fire():
            self.stub.get_hooks[:] = [h for h in self.stub.get_hooks if h[0] is not hook]
            what()

        self.stub.get_hooks.append((hook, fire))

    def during_pack_upload(self, what) -> None:
        self.once(lambda path: "upload-link" in path and "objects/pack2" in path, what)


class PhysicalHistoryTests(PushCase):
    def _roundtrip(self, replace, incremental=False):
        if incremental:
            self.push("origin", "main")
            commit_file(self.src, "middle", "middle\n", "middle", self.env)
        commit_file(self.src, "end", "end\n", "end", self.env)
        run_git(["tag", "-a", "-m", "version", "version"], self.src, self.env)
        expected = run_git(["rev-list", "--objects", "version"], self.src, self.env).stdout.splitlines()
        if replace:
            # Keep the advertised tip an ancestor on incremental pushes so
            # Git itself sends the update. The middle commit must survive.
            run_git(["replace", "--graft", "HEAD", *(["HEAD~2"] if incremental else [])], self.src, self.env)
        else:
            (self.src / ".git/info/grafts").write_bytes((self.sha("HEAD") + "\n").encode())
        sent = self.push("origin", "main", "version", check=False)
        self.assertEqual(sent.returncode, 0, sent.stderr)
        dst = self.work / f"mirror-{self.tag}"
        got = run_git(["clone", "--mirror", f"seafile://testlib{REPO}", str(dst)], self.work, self.env, check=False)
        self.assertEqual(got.returncode, 0, got.stderr)
        check = run_git(["fsck", "--full"], dst, self.env, check=False)
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertCountEqual(run_git(["rev-list", "--objects", "version"], dst, self.env).stdout.splitlines(), expected)

    def test_ignore_replacements(self):
        self._roundtrip(True)

    def test_ignore_grafts(self):
        self._roundtrip(False)

    def test_incremental_ancestry_is_physical(self):
        self._roundtrip(True, incremental=True)

    def test_sha256_grafts(self):
        self.env = dict(self.env, GIT_DEFAULT_HASH="sha256")
        self.src = init_repo(self.work / f"sha256-{self.tag}", self.env)
        commit_file(self.src, "README.txt", "one\n", "first", self.env)
        self.assertEqual(len(self.sha("HEAD")), 64)
        run_git(["remote", "add", "origin", f"seafile://testlib{REPO}"], self.src, self.env)
        self._roundtrip(False)


class CreateAndUpdateTests(PushCase):
    def test_the_first_push_makes_the_repository_in_format_2_and_it_clones_back(self):
        self.push("-u", "origin", "main")
        self.assertEqual(self.head().state.refs, {"refs/heads/main": self.sha("main")})
        self.assertEqual(self.head().seq, 0)
        refs = [p for p in self.files if "/refs/" in p or p.endswith("/HEAD")]
        self.assertEqual(refs, [f"{REPO}/refs/heads/{fence2.MARKER_NAME}"], "no ref files in format 2: only the fence's marker")
        dst = self.clone("c")
        self.assertEqual((dst / "README.txt").read_text(encoding="utf-8").replace("\r\n", "\n"), "one\n")

    def test_a_push_to_a_repository_in_the_old_format_is_refused_and_writes_nothing(self):
        import format1

        format1.push(self.client, self.rid, REPO, self.src, self.env, ["refs/heads/main"])
        before = dict(self.files)
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        done = self.push("origin", "main", check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("old format", done.stderr)
        self.assertEqual(done.stderr.count(f"git-remote-seafile upgrade seafile://testlib{REPO}'"), 2, done.stderr)          # the refused ref, and the Error: line
        self.assertNotIn("<url>", done.stderr)
        self.assertIn("Error: push refused:", done.stderr)          # round 12, P1-11
        self.assertEqual(self.files, before)

    def test_a_dry_run_against_the_old_format_says_so(self):
        import format1

        format1.push(self.client, self.rid, REPO, self.src, self.env, ["refs/heads/main"])
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        done = self.push_args("--dry-run")
        self.assertIn("old format", done.stderr)
        self.assertIn(f"git-remote-seafile upgrade seafile://testlib{REPO}'", done.stderr)

    def test_a_later_push_adds_an_entry_and_one_pack_and_replaces_nothing(self):
        self.push("origin", "main")
        first = dict(self.files)
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        done = self.push("origin", "main")
        self.assertEqual(self.head().seq, 1)
        self.assertEqual(len(self.head().state.packs), 2)
        for path, data in first.items():
            self.assertEqual(self.files[path], data, f"{path} was rewritten")
        self.assertEqual(done.stderr.count("uploading packfile"), 1)

    def test_a_clone_sees_what_a_second_clone_pushed(self):
        self.push("origin", "main")
        other = self.clone("o")
        commit_file(other, "from-other.txt", "x\n", "other", self.env)
        run_git(["push", "origin", "main"], other, self.env)
        run_git(["pull", "--ff-only", "origin", "main"], self.src, self.env)
        self.assertTrue((self.src / "from-other.txt").is_file())

    def test_a_branch_named_otherwise_than_main_becomes_the_default(self):
        run_git(["checkout", "-q", "-b", "trunk"], self.src, self.env)
        self.push("origin", "trunk")
        self.assertEqual(self.head().state.head, "refs/heads/trunk")
        dst = self.clone("t")
        self.assertEqual(run_git(["branch", "--show-current"], dst, self.env).stdout.strip(), "trunk")

    def test_a_tag_on_a_commit_the_remote_has_needs_no_pack(self):
        self.push("origin", "main")
        run_git(["tag", "v1"], self.src, self.env)
        done = self.push("origin", "v1")
        self.assertEqual(done.stderr.count("uploading packfile"), 0)
        self.assertEqual(len(self.head().state.packs), 1)
        self.assertIn("refs/tags/v1", self.head().state.refs)

    def test_a_branch_is_deleted_by_an_entry_that_leaves_every_file_alone(self):
        self.push("origin", "main")
        run_git(["branch", "side"], self.src, self.env)
        self.push("origin", "side")
        before = dict(self.files)
        self.push("origin", ":side")
        self.assertNotIn("refs/heads/side", self.head().state.refs)
        for path, data in before.items():
            self.assertEqual(self.files[path], data)

    def test_a_dry_run_says_what_would_happen_and_writes_nothing(self):
        self.push("origin", "main")
        before = dict(self.files)
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        done = self.push("--dry-run", "origin", "main")
        self.assertEqual(self.files, before)
        self.assertIn("main -> main", done.stderr)


    def test_an_atomic_dry_run_with_one_ref_refused_answers_no_ok(self):
        """Scan V6: the preview answered ``ok`` for the refs an atomic push would not have written."""
        self.push("origin", "main")
        other = self.clone("o")
        commit_file(other, "a.txt", "x\n", "other", self.env)
        run_git(["push", "origin", "main"], other, self.env)
        commit_file(self.src, "b.txt", "y\n", "mine", self.env)
        run_git(["branch", "feat"], self.src, self.env)
        done = self.push("--dry-run", "--atomic", "origin", "main", "feat", check=False)
        self.assertNotEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("[new branch]      feat -> feat", done.stderr)


class GitFlagsTheHelperHasToAnswer(PushCase):
    """Review of the classes J (W163): forms of ``git push`` that were never sent to the helper in a test."""

    def test_a_mirror_push_is_repeatable_and_exits_0(self):
        """The helper advertised ``HEAD`` for a push, git planned to delete it, and every ``git push --mirror`` after the first exited 1."""
        tag = self.id().rsplit(".", 1)[-1]
        plain = init_repo(self.work / f"plain-{tag}", self.env)          # no remote of its own: its mirror holds only branches and tags
        commit_file(plain, "m.txt", "mirrored\n", "first", self.env)
        mirror = self.work / f"mirror-{tag}"
        run_git(["clone", "-q", "--mirror", str(plain), str(mirror)], self.work, self.env)
        run_git(["remote", "add", "--mirror=push", "other", f"seafile://testlib{REPO}"], mirror, self.env)          # as a migration does: no tracking refs of its own to push
        for _again in range(2):
            run_git(["push", "--mirror", "other"], mirror, self.env)
        self.assertEqual(self.head().state.refs["refs/heads/main"], self.sha("main", plain))

    #: every flag of ``git push`` and ``git fetch`` a person can reasonably type, each of which must give git's own exit code on a plain bare remote (exit 0 here), never "unexpected
    #: status", "does not support" or a death after the helper was asked something it had never been shown (the class J check: what git sends is not guessed from the manual)
    PUSH_FLAGS = (("--atomic",), ("--follow-tags",), ("--force",), ("--force-with-lease",), ("--no-verify",), ("--thin",), ("--no-thin",), ("--progress",), ("--quiet",), ("--verbose",),
                  ("--set-upstream",), ("--recurse-submodules=no",), ("--no-signed",), ("--signed=if-asked",), ("--porcelain",), ("--tags",), ("--prune",), ("--no-force-with-lease",))
    FETCH_FLAGS = (("--prune",), ("--tags",), ("--no-tags",), ("--force",), ("--depth=1",), ("--update-shallow",), ("--quiet",), ("--verbose",), ("--progress",), ("--no-recurse-submodules",),
                   ("--prune", "--prune-tags"), ("--atomic",), ("--dry-run",), ("--set-upstream",))

    def test_every_flag_of_push_gives_what_a_plain_remote_gives(self):
        bare = self.work / f"oracle-{self.id().rsplit('.', 1)[-1]}.git"
        run_git(["init", "-q", "--bare", str(bare)], self.work, self.env)
        run_git(["remote", "add", "oracle", str(bare)], self.src, self.env)          # a named remote: ``--force-with-lease`` needs its tracking refs, as ``origin`` has
        run_git(["push", "-q", "oracle", "main"], self.src, self.env)
        problems = []
        for n, flags in enumerate(self.PUSH_FLAGS):
            commit_file(self.src, f"flag{n}.txt", "x\n", f"flag {n}", self.env)
            oracle = run_git(["push", *flags, "oracle", "main"], self.src, self.env, check=False)
            ours = run_git(["push", *flags, "origin", "main"], self.src, self.env, check=False)
            if ours.returncode != oracle.returncode or "unexpected status" in ours.stderr or ("does not support" in ours.stderr and "does not support" not in oracle.stderr):
                problems.append(f"{' '.join(flags)}: a plain remote exits {oracle.returncode}, the helper {ours.returncode}: {ours.stderr.strip()[-200:]}")
        self.assertEqual(problems, [])

    def test_every_flag_of_fetch_gives_what_a_plain_remote_gives(self):
        problems = []
        for flags in self.FETCH_FLAGS:
            done = run_git(["fetch", *flags, "origin"], self.src, self.env, check=False)
            said = done.stderr
            if done.returncode != 0 or "unexpected status" in said or "does not support" in said:
                problems.append(f"fetch {' '.join(flags)}: exit {done.returncode}: {said.strip()[-160:]}")
        self.assertEqual(problems, [])

    def test_push_gpgsign_if_asked_is_answered(self):
        """``push.gpgSign=if-asked`` is a documented value: git died with "helper seafile does not support --signed=if-asked"."""
        run_git(["-c", "push.gpgSign=if-asked", "push", "origin", "main"], self.src, self.env)
        self.assertEqual(self.head().state.refs["refs/heads/main"], self.sha("main"))


class LargeFileWarningTests(PushCase):
    def test_a_very_large_file_committed_without_lfs_is_named_and_the_push_goes_on(self):
        commit_file(self.src, "disk image.bin", "\0" * (101 << 20), "large", self.env)          # zeros pack to almost nothing
        done = self.push("origin", "main")
        self.assertIn("Warning: disk image.bin is 101 MiB and is stored in git itself", done.stderr)
        self.assertIn("git lfs", done.stderr)
        self.assertIn("is stored in git itself: every clone downloads it, and removing it later means rewriting history", done.stderr)
        self.assertEqual(self.head().state.refs["refs/heads/main"], self.sha("HEAD"), "the push went on")

    def test_ordinary_files_say_nothing(self):
        done = self.push("origin", "main")
        self.assertNotIn("is stored in git itself", done.stderr)


class RefusalAndRaceTests(PushCase):
    def test_a_push_that_is_not_a_fast_forward_is_refused(self):
        self.push("origin", "main")
        other = self.clone("o")
        commit_file(other, "a.txt", "x\n", "other", self.env)
        run_git(["push", "origin", "main"], other, self.env)
        commit_file(self.src, "b.txt", "y\n", "mine", self.env)
        done = self.push("origin", "main", check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("rejected", done.stderr)
        self.assertEqual(self.head().state.refs["refs/heads/main"], self.sha("main", other))

    def _main_moves_while_this_push_uploads(self, *flags):
        """Another clone pushes main while this one uploads; this one pushes main and a new branch ``feat``."""
        self.push("origin", "main")
        other = self.clone("o")
        commit_file(other, "a.txt", "x\n", "other", self.env)
        commit_file(self.src, "b.txt", "y\n", "mine", self.env)
        run_git(["branch", "feat"], self.src, self.env)
        self.during_pack_upload(lambda: run_git(["push", "origin", "main"], other, self.env))
        return self.push(*flags, "origin", "main", "feat", check=False)

    def test_an_atomic_push_writes_every_ref_in_one_entry(self):
        self.push("origin", "main")
        run_git(["branch", "feat"], self.src, self.env)
        commit_file(self.src, "m.txt", "mine\n", "mine", self.env)
        seq = self.head().seq
        self.push("--atomic", "origin", "main", "feat")
        self.assertEqual(self.head().seq, seq + 1)
        self.assertEqual(sorted(self.head().state.refs), ["refs/heads/feat", "refs/heads/main"])

    def test_an_atomic_push_with_one_ref_that_moved_meanwhile_writes_none(self):
        done = self._main_moves_while_this_push_uploads("--atomic")
        self.assertNotEqual(done.returncode, 0)
        self.assertRegex(done.stderr, r"feat -> feat \(atomic push failed: refs/heads/main was refused \(")
        self.assertRegex(done.stderr, r"main -> main \((?!atomic)", "the ref that was refused gives its own reason")
        self.assertNotIn("refs/heads/feat", self.head().state.refs, "the other ref was not written")

    def test_without_atomic_the_other_ref_still_lands(self):
        done = self._main_moves_while_this_push_uploads()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("refs/heads/feat", self.head().state.refs)

    def test_a_repository_of_the_other_object_format_is_refused_and_the_remote_is_untouched(self):
        """R17: the log records the object format, so it holds even when every ref is gone."""
        self.push("origin", "main")
        seq = self.head().seq
        other = self.work / f"sha256-{self.tag}"
        other.mkdir()
        run_git(["init", "-q", "--object-format=sha256", "-b", "main", "."], other, self.env)
        run_git(["config", "user.email", "t@example.com"], other, self.env)
        run_git(["config", "user.name", "T"], other, self.env)
        commit_file(other, "x.txt", "x\n", "x", self.env)
        run_git(["remote", "add", "origin", f"seafile://testlib{REPO}"], other, self.env)
        done = run_git(["push", "origin", "main"], other, self.env, check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("holds sha1 objects", done.stderr)
        self.assertEqual(self.head().seq, seq)

    def test_a_forced_push_over_it_is_allowed(self):
        self.push("origin", "main")
        other = self.clone("o")
        commit_file(other, "a.txt", "x\n", "other", self.env)
        run_git(["push", "origin", "main"], other, self.env)
        commit_file(self.src, "b.txt", "y\n", "mine", self.env)
        self.push("--force", "origin", "main")
        self.assertEqual(self.head().state.refs["refs/heads/main"], self.sha("main"))

    def test_a_branch_moved_by_another_push_while_this_one_uploads_is_refused_with_fetch_first(self):
        self.push("origin", "main")
        other = self.clone("o")
        commit_file(other, "a.txt", "x\n", "other", self.env)
        commit_file(self.src, "b.txt", "y\n", "mine", self.env)
        self.during_pack_upload(lambda: run_git(["push", "origin", "main"], other, self.env))
        done = self.push("origin", "main", check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("fetch first", done.stderr)
        self.assertEqual(self.head().state.refs["refs/heads/main"], self.sha("main", other))

    def test_a_push_that_was_made_is_no_failure_when_the_clone_cannot_note_it(self):
        """W728: `ok`, and then "Error: push failed"."""
        said = io.StringIO()
        with patch.object(remote2, "_clone_dir", return_value=self.src / ".git"), contextlib.redirect_stderr(said):
            self.push("origin", "main")
            with patch.object(remote2, "remember_seen", side_effect=OSError(28, "No space left on device")):
                remote2.remember_head(Mock(repo_id=self.rid, repo_path=REPO), self.head())
        self.assertIn("Warning: the push was made; that this clone has seen it could not be written down", said.getvalue())

    def test_advice_that_cannot_be_given_after_a_push_does_not_call_the_push_failed(self):
        """W734: a setting that is not UTF-8, read after the push was made."""
        with open(self.src / ".git" / "config", "ab") as fh:
            fh.write(b"[seafile]\n\tautogc = \xe9\n")
        done = self.push("origin", "main")
        self.assertEqual(self.head().state.refs["refs/heads/main"], self.sha("main"))
        self.assertNotIn("push failed", done.stderr)
        self.assertIn("Warning: whether the small packfiles should be merged could not be told", done.stderr)

    def test_a_git_that_was_stopped_is_not_a_commit_this_clone_lacks(self):
        """W720: "fetch first" sent the person to fetch what the clone had all along."""
        self.push("origin", "main")
        old = self.sha("main")
        commit_file(self.src, "b.txt", "y\n", "mine", self.env)
        helper = Mock(_advertised=None, cas_expect={}, _split_spec=lambda spec: (False, *spec.split(":")))
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        os.chdir(self.src)
        with patch.object(push2, "is_ancestor", side_effect=git_util.GitStopped("git merge-base was stopped")):
            updates, refused = push2._decide(helper, replace(self.head().state, refs={"refs/heads/main": old}), ["refs/heads/main:refs/heads/main"])
        os.chdir(here)
        self.assertEqual((updates, refused), ([], {"refs/heads/main": "git merge-base was stopped; push again"}))

    def test_a_winner_the_loser_already_has_the_objects_of_is_still_not_written_over(self):
        """Round 12, P1-14 (M5): the stale check ``now != expected`` is the only guard when the loser holds the winner's commit (fetched elsewhere): the
        reachability layer passes, so without the check the loser's entry would write over the winner's branch."""
        self.push("origin", "main")
        other = self.clone("o")
        commit_file(other, "a.txt", "x\n", "other", self.env)
        run_git(["fetch", "-q", str(other), "main"], self.src, self.env)          # the loser has the winner's commit, and does not build on it
        commit_file(self.src, "b.txt", "y\n", "mine", self.env)
        self.during_pack_upload(lambda: run_git(["push", "origin", "main"], other, self.env))
        done = self.push("origin", "main", check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("fetch first", done.stderr)
        self.assertEqual(self.head().state.refs["refs/heads/main"], self.sha("main", other))

    def test_a_ref_a_late_try_of_this_very_push_already_set_is_ok_not_fetch_first(self):
        """Round 12, P1-10: an earlier try of this push whose answer was lost lands after the list was read; the rerun finds the ref equal to what it
        pushes and said "fetch first" although the remote was exactly as pushed."""
        self.push("origin", "main")
        twin = self.clone("t")
        commit_file(self.src, "b.txt", "y\n", "mine", self.env)
        run_git(["fetch", "-q", str(self.src), "main"], twin, self.env)
        run_git(["merge", "-q", "--ff-only", "FETCH_HEAD"], twin, self.env)          # the twin holds the very commit this push sends
        self.during_pack_upload(lambda: run_git(["push", "origin", "main"], twin, self.env))
        done = self.push("origin", "main", check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("fetch first", done.stderr)
        self.assertEqual(self.head().state.refs["refs/heads/main"], self.sha("main"))

    def test_a_gc_full_that_runs_while_a_push_uploads_loses_nothing(self):
        """Concurrency (audit of 2026-12-12): two people, one running `gc --full` while the other pushes.  The pack being uploaded is named
        by no entry yet, so the gc must leave it and the log must stay whole; a clone then has every commit and git finds nothing wrong."""
        from git_remote_seafile import gc2

        self.push("origin", "main")
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        reports = []
        self.during_pack_upload(lambda: reports.append(gc2.gc(self.client, self.rid, REPO, full_run=True)))
        self.push("origin", "main")
        self.assertEqual(len(reports), 1, "the gc ran while the pack was being uploaded")
        self.assertEqual(self.head().state.refs["refs/heads/main"], self.sha("main"))
        dst = self.clone("after-gc-and-push")
        self.assertEqual(self.sha("HEAD", dst), self.sha("main"))
        fsck = run_git(["fsck", "--full"], dst, self.env, check=False)
        self.assertEqual(fsck.returncode, 0, fsck.stderr)
        # and a second gc over the finished state keeps everything too
        gc2.gc(self.client, self.rid, REPO, full_run=True)
        dst2 = self.clone("after-two-gcs")
        self.assertEqual(self.sha("HEAD", dst2), self.sha("main"))

    def test_two_clones_pushing_different_branches_while_a_gc_runs_keep_both(self):
        from git_remote_seafile import gc2

        self.push("origin", "main")
        other = self.clone("o2")
        commit_file(other, "o.txt", "other\n", "other", self.env)
        run_git(["checkout", "-q", "-b", "side"], other, self.env)
        commit_file(self.src, "m.txt", "mine\n", "mine", self.env)
        self.during_pack_upload(lambda: (run_git(["push", "origin", "side"], other, self.env), gc2.gc(self.client, self.rid, REPO, full_run=True)))
        self.push("origin", "main")
        refs = self.head().state.refs
        self.assertEqual(sorted(refs), ["refs/heads/main", "refs/heads/side"])
        dst = self.clone("both")
        run_git(["fetch", "-q", "origin"], dst, self.env)
        self.assertEqual(run_git(["fsck", "--full"], dst, self.env, check=False).returncode, 0)

    def test_a_branch_cannot_be_made_inside_another_or_around_it(self):
        self.push("origin", "main")
        run_git(["branch", "feature/x"], self.src, self.env)
        self.push("origin", "feature/x")
        run_git(["branch", "other"], self.src, self.env)
        run_git(["push", "origin", "other:feature"], self.src, self.env, check=False)
        before = dict(self.head().state.refs)
        done = run_git(["push", "origin", "other:feature"], self.src, self.env, check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("cannot be created", done.stderr)
        self.assertEqual(self.head().state.refs, before)
        run_git(["branch", "wide/y/z"], self.src, self.env)
        self.push("origin", "wide/y/z")
        done = run_git(["push", "origin", "other:wide/y"], self.src, self.env, check=False)
        self.assertIn("cannot be created", done.stderr)
        dst = self.clone("nested")
        self.assertIn("origin/feature/x", run_git(["branch", "-r"], dst, self.env).stdout)

    def test_a_push_of_one_branch_goes_through_beside_another_pusher_of_a_second(self):
        self.push("origin", "main")
        other = self.clone("o")
        run_git(["checkout", "-q", "-b", "theirs"], other, self.env)
        commit_file(other, "t.txt", "x\n", "theirs", self.env)
        run_git(["checkout", "-q", "-b", "mine"], self.src, self.env)
        commit_file(self.src, "m.txt", "y\n", "mine", self.env)
        self.during_pack_upload(lambda: run_git(["push", "origin", "theirs"], other, self.env))
        self.push("origin", "mine")
        refs = self.head().state.refs
        self.assertEqual((refs["refs/heads/mine"], refs["refs/heads/theirs"]), (self.sha("mine"), self.sha("theirs", other)))

    def test_a_pack_that_left_out_what_the_remote_no_longer_has_is_built_again(self):
        self.push("origin", "main")
        run_git(["checkout", "-q", "-b", "keep-x"], self.src, self.env)
        commit_file(self.src, "b.txt", "two\n", "only on keep-x", self.env)
        self.push("origin", "keep-x")
        run_git(["checkout", "-q", "main"], self.src, self.env)
        commit_file(self.src, "b.txt", "two\n", "second", self.env)          # the same file: the pack leaves its blob out, the remote has it under keep-x

        def delete_the_branch_the_pack_relied_on():
            def change(state):
                refs = {k: v for k, v in state.refs.items() if k != "refs/heads/keep-x"}
                return repolog.State(refs=refs, head=state.head, object_format=state.object_format, packs=state.packs)
            repolog.commit(self.client, self.rid, REPO, change, started_from=None)

        self.during_pack_upload(delete_the_branch_the_pack_relied_on)
        done = self.push("origin", "main", check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("built again", done.stderr)
        self.assertEqual(self.head().state.refs["refs/heads/main"], self.sha("main"))
        dst = self.clone("full")
        self.assertEqual(run_git(["rev-parse", "HEAD"], dst, self.env).stdout.strip(), self.sha("main"))
        run_git(["fsck", "--connectivity-only"], dst, self.env)


class PushRaceTests(PushCase):
    """Two writers that each looked before the other landed (W345 to W347)."""

    def mirror_is_sound(self) -> None:
        dst = self.work / f"mirror-{self.tag}"
        got = run_git(["clone", "--mirror", f"seafile://testlib{REPO}", str(dst)], self.work, self.env, check=False)
        self.assertEqual(got.returncode, 0, got.stderr)
        check = run_git(["fsck", "--full"], dst, self.env, check=False)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)

    def test_two_first_pushes_of_two_object_formats_leave_a_repository_that_clones(self):
        other = self.work / f"sha256-{self.tag}"
        other.mkdir()
        run_git(["init", "-q", "--object-format=sha256", "-b", "main", "."], other, self.env)
        commit_file(other, "a.txt", "x\n", "first", self.env)
        self.during_pack_upload(lambda: run_git(["push", f"seafile://testlib{REPO}", "main:refs/heads/other"], other, self.env))
        done = self.push("origin", "main", check=False)
        self.assertNotEqual(done.returncode, 0, done.stderr)
        self.assertIn("object format", done.stderr)
        self.assertEqual(sorted(self.head().state.refs), ["refs/heads/other"])
        self.mirror_is_sound()

    def test_a_tag_object_moved_out_of_use_while_it_is_pushed_again_is_sent_again(self):
        run_git(["tag", "-a", "-m", "v1", "v1"], self.src, self.env)
        self.push("origin", "main", "v1")
        bob = self.clone("bob")
        commit_file(self.src, "b.txt", "b\n", "b", self.env)
        raced: "list[int]" = []

        def race() -> None:
            run_git(["push", "origin", ":refs/tags/v1"], bob, self.env)
            gc2.gc(self.client, self.rid, REPO, full_run=True)
            raced.append(1)

        self.during_pack_upload(race)
        done = self.push("origin", "main", "v1:refs/tags/release", check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(raced, [1])
        self.assertEqual(sorted(self.head().state.refs), ["refs/heads/main", "refs/tags/release"])
        self.mirror_is_sound()

    def test_a_tag_another_person_made_meanwhile_is_not_moved_without_force(self):
        self.push("origin", "main")
        bob = self.clone("bob")
        first = self.sha("main")
        commit_file(self.src, "b.txt", "b\n", "b", self.env)
        run_git(["tag", "v1"], self.src, self.env)
        run_git(["tag", "v1", first], bob, self.env)
        looked: list[str] = []
        fired: list[int] = []

        def count(path: str) -> bool:          # never fires: only counts the log listings
            if "/log" in path and "dir" in path:
                looked.append(path)
            return False

        def fire() -> None:          # after git has its list of refs, before the helper reads the log again
            fired.append(1)
            run_git(["push", "origin", "v1"], bob, self.env)

        self.stub.get_hooks.append((count, lambda: None))
        self.stub.get_hooks.append((lambda path: len(looked) > 2 and not fired, fire))
        done = self.push("origin", "v1", check=False)
        self.assertTrue(fired, "the race did not happen")
        self.assertEqual(self.head().state.refs.get("refs/tags/v1"), first, done.stderr)
        self.assertNotEqual(done.returncode, 0)


class NothingLeftTests(PushCase):
    def test_gc_full_of_a_repository_with_no_branch_left_is_not_an_error(self):
        """W349"""
        self.push("origin", "main")
        self.push("origin", ":main")
        done = run_helper(["gc", "--full", f"seafile://testlib{REPO}"], self.src, self.env, check=False)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


class SettingsTests(unittest.TestCase):
    def test_a_pack_size_setting_that_cannot_be_read_is_said_and_the_push_goes_on_unsplit(self):
        import contextlib
        import io
        from unittest.mock import patch

        from git_remote_seafile.config import RemoteConfig

        helper = type("H", (), {"remote_name": "origin"})()
        out = io.StringIO()
        with patch.object(RemoteConfig, "load", side_effect=ValueError("bad value")), contextlib.redirect_stderr(out):
            self.assertIsNone(push2._max_pack_bytes(helper))
        self.assertIn("pack size setting could not be read", out.getvalue())


class UnreliableServerTests(PushCase):
    def test_a_lost_reply_after_the_entry_landed_is_still_a_successful_push(self):
        self.push("origin", "main")
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        self.stub.faults["upload_lost_answer"] = "/log/"
        entries = self.head().seq
        self.push("origin", "main")
        self.assertEqual(self.head().seq, entries + 1, "the entry that landed is the push: it is not made twice")
        self.assertEqual(self.head().state.refs["refs/heads/main"], self.sha("main"))

    def test_an_entry_that_never_landed_is_an_error_that_says_it_may_have(self):
        self.push("origin", "main")
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        self.stub.faults["drop_upload"] = "/log/"
        done = self.push("origin", "main", check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("may or may not have been made", done.stderr)
        self.assertNotEqual(self.head().state.refs["refs/heads/main"], self.sha("main"))

    def test_a_pack_the_server_refuses_is_an_error_that_opens_with_a_level_word(self):
        """Round 12, P1-11: ``Push failed:`` and ``Uploading packfile`` carried no level word (AUTOMATION.md: every message opens with one)."""
        self.push("origin", "main")
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        self.stub.faults["upload"] = 500
        done = self.push("origin", "main", check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("Error: push failed: Failed to upload", done.stderr)
        self.assertIn("Note: uploading packfile", done.stderr)

    def test_a_log_that_went_backwards_is_not_pushed_to(self):
        self.push("origin", "main")
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        self.push("origin", "main")
        del self.files[repolog.entry_path(REPO, 1)]
        commit_file(self.src, "c.txt", "three\n", "third", self.env)
        done = self.push("origin", "main", check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("put back to an earlier state", done.stderr)

    def test_r01_a_failed_scandir_on_staging_still_publishes_all_packs(self):
        real_glob = pathlib.Path.glob

        def broken_glob(self_path, pattern):
            if "grs-push-" in str(self_path):
                raise PermissionError(13, "denied")
            return real_glob(self_path, pattern)

        helper = type("H", (), {
            "client": self.client,
            "repo_id": self.rid,
            "repo_path": REPO,
            "atomic": False,
            "cas_expect": {},
            "push_options": [],
            "_advertised": None,
            "_log": None,
            "_log_read": False,
            "_full_path": lambda _self, p: f"{REPO}/{p}",
            "_split_spec": lambda _self, s: (False, s.split(":")[0], s.split(":")[1]),
            "_spec_destination": lambda _self, s: s.split(":")[1],
        })()
        reported: set[str] = set()
        errors: list[tuple[str, object]] = []
        os.chdir(self.src)
        self.addCleanup(os.chdir, REPO_ROOT)
        with patch.object(pathlib.Path, "glob", broken_glob):
            push2.push(helper, ["refs/heads/main:refs/heads/main"], reported, lambda d, e: errors.append((d, e)))
        self.assertEqual(errors, [])
        self.assertTrue(self.head().state.packs, "pack must be uploaded without scanning staging")

    def test_r02_a_retry_after_remote_change_keeps_the_initial_local_commit(self):
        self.push("origin", "main:refs/heads/feature")
        commit_file(self.src, "b.txt", "two\n", "commit B", self.env)
        b_sha = self.sha("main")

        def mutate_meanwhile():
            commit_file(self.src, "c.txt", "three\n", "commit C", self.env)
            repolog.commit(
                self.client, self.rid, REPO,
                lambda s: replace(s, refs={k: v for k, v in s.refs.items() if k != "refs/heads/feature"}),
                started_from=repolog.start_of(self.head()),
            )

        self.during_pack_upload(mutate_meanwhile)
        done = self.push("origin", "main:main", check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.head().state.refs["refs/heads/main"], b_sha)

    def test_r03_a_retry_does_not_write_a_ref_already_reported_as_refused(self):
        self.push("origin", "main:refs/heads/feature")
        commit_file(self.src, "b.txt", "two\n", "commit B", self.env)
        b_sha = self.sha("main")

        def drop_feature():
            repolog.commit(
                self.client, self.rid, REPO,
                lambda s: replace(s, refs={k: v for k, v in s.refs.items() if k != "refs/heads/feature"}),
                started_from=repolog.start_of(self.head()),
            )

        self.during_pack_upload(drop_feature)
        done = self.push("origin", "main:main", "main:feature/new", check=False)
        self.assertNotEqual(done.returncode, 0)
        refs = self.head().state.refs
        self.assertEqual(refs["refs/heads/main"], b_sha)
        self.assertNotIn("refs/heads/feature/new", refs)


if __name__ == "__main__":
    unittest.main()


class ThePayloadParentsSkipBrokenRefs(unittest.TestCase):
    """Round 8 (R5-9b): a ref recorded as broken is not a parent whose large files a push may take on trust."""

    def test_a_broken_ref_is_left_out_of_the_parents(self):
        from git_remote_seafile import push2, repolog
        state = repolog.State(refs={"refs/heads/main": "a" * 40, "refs/heads/old": "b" * 40, "refs/heads/empty": ""}, broken=("refs/heads/old",))
        self.assertEqual(push2.payload_parents(state), ["a" * 40])
