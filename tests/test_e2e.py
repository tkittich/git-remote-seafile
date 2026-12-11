"""test_e2e.py - end-to-end tests: real `git` driving the real helper.

These run against an in-memory Seafile API stub (see e2e_harness.py) over a
loopback socket.  No network, no real server, no credentials.
"""

from __future__ import annotations

import pathlib
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import (  # noqa: E402
    REPO_ID,
    SeafileStub,
    commit_file,
    init_repo,
    make_helper_env,
    run_git,
    run_helper,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


class E2ETestCase(unittest.TestCase):
    """Shared stub + helper environment for the whole class."""

    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls._tmp = tempfile.TemporaryDirectory(prefix="grs-e2e-")
        cls.work = pathlib.Path(cls._tmp.name)
        cls.env = make_helper_env(cls.work / "bin", cls.stub.base_url, REPO_ROOT)

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()
        cls._tmp.cleanup()

    def setUp(self):
        self.stub.reset()

    def url(self, name: str) -> str:
        return f"seafile://testlib/{name}"


class TestPushFetchRoundTrip(E2ETestCase):
    def test_push_then_clone(self):
        src = init_repo(self.work / "src1", self.env)
        commit_file(src, "README.txt", "hello from the stub\n", "initial commit", self.env)
        run_git(["remote", "add", "origin", self.url("repo1")], src, self.env)

        run_git(["push", "-u", "origin", "main"], src, self.env)

        dst = self.work / "clone1"
        run_git(["clone", self.url("repo1"), str(dst)], self.work, self.env)

        self.assertEqual((dst / "README.txt").read_text(encoding="utf-8").replace("\r\n", "\n"),
                         "hello from the stub\n")
        self.assertIn("initial commit", run_git(["log", "--oneline"], dst, self.env).stdout)
        # The push really stored a pack + index on the "server".
        self.assertTrue(any(p.endswith(".pack") for p in self.stub.packs("/repo1")))
        self.assertTrue(any(p.endswith(".idx") for p in self.stub.packs("/repo1")))

    def test_incremental_fetch_pulls_only_new_commits(self):
        src = init_repo(self.work / "src2", self.env)
        commit_file(src, "a.txt", "one\n", "c1", self.env)
        run_git(["remote", "add", "origin", self.url("repo2")], src, self.env)
        run_git(["push", "-u", "origin", "main"], src, self.env)

        dst = self.work / "clone2"
        run_git(["clone", self.url("repo2"), str(dst)], self.work, self.env)

        commit_file(src, "b.txt", "two\n", "c2", self.env)
        run_git(["push", "origin", "main"], src, self.env)
        run_git(["pull", "--ff-only", "origin", "main"], dst, self.env)

        self.assertTrue((dst / "b.txt").is_file())
        self.assertIn("c2", run_git(["log", "--oneline"], dst, self.env).stdout)

    def test_push_then_clone_sha256(self):
        """End-to-end push and clone of SHA-256 repository (N-1)."""
        src = self.work / "src_sha256"
        run_git(["init", "--object-format=sha256", "-b", "main", str(src)], self.work, self.env)
        commit_file(src, "README.txt", "hello sha256\n", "initial sha256 commit", self.env)
        run_git(["remote", "add", "origin", self.url("repo_sha256")], src, self.env)

        run_git(["push", "-u", "origin", "main"], src, self.env)

        dst = self.work / "clone_sha256"
        run_git(["clone", self.url("repo_sha256"), str(dst)], self.work, self.env)

        self.assertEqual(
            (dst / "README.txt").read_text(encoding="utf-8").replace("\r\n", "\n"),
            "hello sha256\n"
        )
        self.assertIn("initial sha256 commit", run_git(["log", "--oneline"], dst, self.env).stdout)
        # Verify local object format of cloned repository is sha256
        res = run_git(["rev-parse", "--show-object-format"], dst, self.env)
        self.assertEqual(res.stdout.strip(), "sha256")

    def test_a_remote_with_no_refs_left_keeps_its_object_format(self):
        """Review 06cc623 (gemini B3): with every ref of a SHA-256 remote deleted, the
        format was read from refs alone, so a SHA-1 push went through and left 40-hex
        packs and refs beside 64-hex packs -- gc and every clone then failed.  Its
        packs still name the format."""
        src = self.work / "src_noref256"
        run_git(["init", "--object-format=sha256", "-b", "main", str(src)], self.work, self.env)
        commit_file(src, "a.txt", "a\n", "sha256 commit", self.env)
        run_git(["push", self.url("noref256"), "main"], src, self.env)
        run_git(["push", self.url("noref256"), ":main"], src, self.env)
        other = init_repo(self.work / "src_noref1", self.env)
        commit_file(other, "b.txt", "b\n", "sha1 commit", self.env)
        proc = run_git(["push", self.url("noref256"), "main"], other, self.env, check=False)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("holds sha256 objects", proc.stderr)
        packs = [p for p in self.stub.files[REPO_ID] if p.startswith("/noref256/objects/pack/")
                 and p.endswith(".pack")]
        self.assertTrue(packs)
        self.assertTrue(all(len(p.rsplit("pack-", 1)[-1]) == 64 + len(".pack") for p in packs), packs)


class TestFaultInjection(E2ETestCase):
    """Failure paths a healthy live server will never show on demand."""

    def test_listing_failure_surfaces_as_error(self):
        self.stub.faults["dir"] = 500
        proc = run_git(["ls-remote", self.url("repo3")], self.work, self.env, check=False)
        self.assertNotEqual(proc.returncode, 0, "git should report the helper failure")
        # The helper names the failing transfer itself ("git-remote-seafile
        # fatal error: ... HTTP 500"); matching that -- as the loud-clone test
        # below does -- cannot be satisfied by an unrelated git error.
        combined = proc.stdout + proc.stderr
        self.assertIn("git-remote-seafile", combined)
        self.assertIn("HTTP 500", combined)


class TestServerThatAnswersForbiddenForAMissingFolder(E2ETestCase):
    """Seafile Professional answers a file read under a missing folder with 403 (one level
    missing) or a 500 page (two or more), where Community Edition answers 404 (issue 6).
    The first push to a new path read ``HEAD`` and ``refs/heads/main`` before any folder
    existed and stopped at the first of them."""

    def setUp(self):
        super().setUp()
        self.stub.faults["pro_missing_parent"] = 1

    def test_listing_a_path_nobody_has_pushed_to_is_empty_not_an_error(self):
        proc = run_git(["ls-remote", self.url("pro_empty")], self.work, self.env, check=False)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.strip(), "")

    def test_first_push_to_a_new_path_then_clone_and_second_push(self):
        src = init_repo(self.work / "src_pro", self.env)
        commit_file(src, "a.txt", "one\n", "c1", self.env)
        run_git(["remote", "add", "origin", self.url("pro_repo")], src, self.env)
        run_git(["push", "-u", "origin", "main"], src, self.env)

        dst = self.work / "clone_pro"
        run_git(["clone", self.url("pro_repo"), str(dst)], self.work, self.env)
        self.assertIn("c1", run_git(["log", "--oneline"], dst, self.env).stdout)

        commit_file(src, "b.txt", "two\n", "c2", self.env)
        run_git(["push", "origin", "main"], src, self.env)
        run_git(["pull", "--ff-only", "origin", "main"], dst, self.env)
        self.assertTrue((dst / "b.txt").is_file())

    def test_an_existing_ref_that_answers_500_is_still_an_error(self):
        # The stub's 500 on a ref that exists (its parent lists fine) must stay loud: only a
        # parent the directory listing proves missing turns a 403/500 into "not there".
        src = init_repo(self.work / "src_pro_loud", self.env)
        commit_file(src, "a.txt", "one\n", "c1", self.env)
        run_git(["remote", "add", "origin", self.url("pro_loud")], src, self.env)
        run_git(["push", "-u", "origin", "main"], src, self.env)
        self.stub.faults["file_500_on"] = "refs/heads/main"
        proc = run_git(["ls-remote", self.url("pro_loud")], self.work, self.env, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("HTTP 500", proc.stdout + proc.stderr)


class TestUnverifiedUploadCleanup(E2ETestCase):
    """A push whose pack cannot be proven present must not leave it behind.

    A pack that lands truncated under a 2xx stays at its final name, where
    every later fetch dies in index-pack and gc dies the same way -- the
    repository is unusable until someone deletes the file by hand. The push
    already refused; it now also removes what it posted (REVIEW.iq3_s B4).
    """

    def test_an_unverifiable_upload_is_removed_and_no_ref_moves(self):
        src = init_repo(self.work / "src_unverified", self.env)
        commit_file(src, "a.txt", "hello\n", "base commit", self.env)
        run_git(["remote", "add", "origin", self.url("unverified")], src, self.env)

        # Drop the pack from the store at the moment the push's verification
        # listing reads the pack directory (the second listing of that path:
        # the first is the mkdir existence probe before the upload).
        seen = {"n": 0}

        def drop_the_pack():
            seen["n"] += 1
            if seen["n"] >= 2:
                for key in list(self.stub.files.get(REPO_ID, {})):
                    if key.startswith("/unverified/objects/pack/") and key.endswith(".pack"):
                        del self.stub.files[REPO_ID][key]

        self.stub.get_hooks.append(
            (lambda path: "/dir/" in path and "objects/pack" in path, drop_the_pack)
        )

        proc = run_git(["push", "-u", "origin", "main"], src, self.env, check=False)
        self.assertNotEqual(proc.returncode, 0, "the push must not report success")
        combined = proc.stdout + proc.stderr
        self.assertIn("could not be verified", combined)
        self.assertIn("removed from the remote", combined)

        leftovers = self.stub.packs("/unverified")
        self.assertEqual(
            leftover := [n for n in leftovers], [],
            f"nothing of this push may remain, found {leftover}",
        )
        # And no ref was published over the hole.
        self.assertNotIn(
            "/unverified/refs/heads/main", self.stub.files.get(REPO_ID, {})
        )


class TestPackStoredOneByteLong(E2ETestCase):
    """The server's parser can store an upload one byte too long under its final name and answer 200 (measured, CE 13.0).

    The client sends again and, when every attempt is stored wrong, raises ``UploadCorruptedError``.  A pack left at its
    final name would break every later fetch and gc, so the push removes what it wrote (review R6 N2).
    """

    def test_a_push_whose_pack_is_stored_long_every_time_leaves_nothing_behind_and_moves_no_ref(self):
        src = init_repo(self.work / "src_long", self.env)
        commit_file(src, "a.txt", "hello" + chr(10), "base commit", self.env)
        run_git(["remote", "add", "origin", self.url("longpack")], src, self.env)
        self.stub.faults["store_long_for"] = "/objects/pack/"
        proc = run_git(["push", "-u", "origin", "main"], src, self.env, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(self.stub.packs("/longpack"), [], "a pack stored wrong must not stay at its final name")
        self.assertNotIn("/longpack/refs/heads/main", self.stub.files.get(REPO_ID, {}))


class TestFetchFailureIsLoud(E2ETestCase):
    """A clone whose pack transfer fails must fail, not produce an empty repo.

    Regression guard for the fetch half of the silent-success class: cmd_fetch
    caught the error, wrote the protocol terminator and returned normally, so
    the helper exited 0 and `git clone` "succeeded" with an empty repository.
    The failure only surfaced later, as missing objects.

    The stub's `raw_pack` fault fails *only* the pack download, so the ref
    listing still succeeds and the fetch stage is isolated.
    """

    def test_clone_fails_when_the_pack_transfer_fails(self):
        src = init_repo(self.work / "src_fetchfail", self.env)
        commit_file(src, "a.txt", "hello\n", "base commit", self.env)
        run_git(["remote", "add", "origin", self.url("fetchfail")], src, self.env)
        run_git(["push", "-u", "origin", "main"], src, self.env)

        self.stub.faults["raw_pack"] = 500

        dest = self.work / "clone_fetchfail"
        proc = run_git(
            ["clone", self.url("fetchfail"), str(dest)], self.work, self.env, check=False
        )

        self.assertNotEqual(proc.returncode, 0, "git must not report a successful clone")
        combined = proc.stdout + proc.stderr

        # The helper must report the failure *itself*, naming the transfer that
        # failed.  Previously it wrote the protocol terminator and exited 0, so
        # git only discovered the damage later and blamed the object graph:
        # "fatal: remote did not send all necessary objects" -- which names
        # neither the pack nor the transfer that actually failed.
        self.assertIn("git-remote-seafile fatal error:", combined)
        self.assertIn("HTTP 500", combined)

    def test_a_healthy_clone_still_succeeds(self):
        # The control: with no fault injected the same sequence must work, so a
        # passing test above cannot be an artefact of the setup.
        src = init_repo(self.work / "src_fetchok", self.env)
        commit_file(src, "a.txt", "hello\n", "base commit", self.env)
        run_git(["remote", "add", "origin", self.url("fetchok")], src, self.env)
        run_git(["push", "-u", "origin", "main"], src, self.env)

        dest = self.work / "clone_fetchok"
        run_git(["clone", self.url("fetchok"), str(dest)], self.work, self.env)

        listing = run_git(["log", "--oneline"], dest, self.env)
        self.assertIn("base commit", listing.stdout)


class TestNestedBranchRefs(E2ETestCase):
    """refs/heads/<a>/<b> must be advertised, fetched, and survive gc.

    Regression guard for the Tier-1 data-loss bug found by review: cmd_list
    iterates a single level under refs/heads and ignores ``type == "dir"``
    entries, so a slash-named branch is never advertised.  It is then neither
    fetched by a clone nor considered reachable by compact_repository, which
    prunes its objects as garbage -- silently and irreversibly.
    """

    def test_nested_branch_is_advertised_and_cloned(self):
        src = init_repo(self.work / "src_nested", self.env)
        commit_file(src, "a.txt", "base\n", "base commit", self.env)
        run_git(["remote", "add", "origin", self.url("nested")], src, self.env)
        run_git(["push", "-u", "origin", "main"], src, self.env)

        run_git(["checkout", "-q", "-b", "feature/auth"], src, self.env)
        commit_file(src, "b.txt", "feature\n", "feature commit", self.env)
        run_git(["push", "-u", "origin", "feature/auth"], src, self.env)

        # 1. The remote must advertise the nested ref.
        ls = run_git(["ls-remote", self.url("nested")], self.work, self.env)
        self.assertIn(
            "refs/heads/feature/auth",
            ls.stdout,
            f"nested branch not advertised by the helper:\n{ls.stdout}",
        )

        # 2. A fresh clone must contain it, with its commit.
        dst = self.work / "clone_nested"
        run_git(["clone", self.url("nested"), str(dst)], self.work, self.env)
        branches = run_git(["branch", "-r"], dst, self.env).stdout
        self.assertIn(
            "origin/feature/auth",
            branches,
            f"nested branch missing after clone:\n{branches}",
        )
        log = run_git(["log", "--oneline", "origin/feature/auth"], dst, self.env).stdout
        self.assertIn("feature commit", log)


class TestGcPreservesNestedRefs(E2ETestCase):
    """gc must not treat a nested branch's objects as garbage.

    compact_repository mirrors remote refs into a scratch bare repository so
    that ``git repack -a -d`` knows which objects are reachable.  While that
    mirror was single-level, any ref with a slash in its name was omitted, its
    objects looked unreachable, and repack deleted them -- the unrecoverable
    half of the nested-ref bug.
    """

    def test_gc_keeps_nested_branch_objects(self):
        src = init_repo(self.work / "src_gc", self.env)
        commit_file(src, "a.txt", "base\n", "base commit", self.env)
        run_git(["remote", "add", "origin", self.url("gcrepo")], src, self.env)
        run_git(["push", "-u", "origin", "main"], src, self.env)

        run_git(["checkout", "-q", "-b", "topic/x"], src, self.env)
        commit_file(src, "c.txt", "topic\n", "topic only commit", self.env)
        run_git(["push", "-u", "origin", "topic/x"], src, self.env)

        packs = [p for p in self.stub.packs("/gcrepo") if p.endswith(".pack")]
        self.assertGreaterEqual(len(packs), 2, f"expected >=2 packs to compact, got {packs}")

        res = run_helper(["gc", self.url("gcrepo")], self.work, self.env)
        self.assertIn("Compacted", res.stdout + res.stderr, f"gc did not run:\n{res.stdout}\n{res.stderr}")

        # After compaction the nested branch, and the commit unique to it, must
        # still be retrievable by a fresh clone.
        dst = self.work / "clone_gc"
        run_git(["clone", self.url("gcrepo"), str(dst)], self.work, self.env)
        log = run_git(["log", "--oneline", "origin/topic/x"], dst, self.env).stdout
        self.assertIn("topic only commit", log)


class TestGcRefusesUnsafeCompaction(E2ETestCase):
    """gc must never delete packfiles it cannot prove are superseded.

    compact_repository mirrors remote refs into a scratch bare repo so that
    ``git repack -a -d`` can tell reachable objects from garbage.  If the ref
    listing fails, the mirror comes up empty, every object looks unreachable,
    and gc deletes the lot -- while reporting success.
    """

    def test_gc_refuses_when_ref_listing_is_empty(self):
        src = init_repo(self.work / "src_gcunsafe", self.env)
        commit_file(src, "a.txt", "base\n", "base commit", self.env)
        run_git(["remote", "add", "origin", self.url("gcunsafe")], src, self.env)
        run_git(["push", "-u", "origin", "main"], src, self.env)
        commit_file(src, "b.txt", "more\n", "second commit", self.env)
        run_git(["push", "origin", "main"], src, self.env)

        before = sorted(p for p in self.stub.packs("/gcunsafe") if p.endswith(".pack"))
        self.assertGreaterEqual(len(before), 2, f"need >=2 packs to compact, got {before}")

        # A transient failure on the refs listing makes a populated repo look
        # ref-less.  gc must not treat that as "everything is unreachable".
        self.stub.faults["dir_404"] = "refs/"
        res = run_helper(["gc", self.url("gcunsafe")], self.work, self.env, check=False)

        after = sorted(p for p in self.stub.packs("/gcunsafe") if p.endswith(".pack"))
        self.assertEqual(after, before, "gc destroyed remote packfiles after an empty ref listing")
        self.assertNotEqual(res.returncode, 0, f"gc reported success:\n{res.stdout}\n{res.stderr}")


class TestGcSha256Repositories(E2ETestCase):
    """gc must compact SHA-256 remotes, not only SHA-1 ones.

    The scratch bare repository used by compaction defaulted to SHA-1, so a
    SHA-256 remote's 64-hex packs were unreadable to it -- index-pack rejected
    them with "pack is corrupted (SHA1 mismatch)" and gc failed outright.  The
    verify-pack/index-pack calls also need the scratch repo as their *context*
    (-C) to pick up its object format, since they run with GIT_DIR scrubbed.
    """

    def test_gc_compacts_a_sha256_remote(self):
        src = self.work / "src_gc_sha256"
        run_git(["init", "--object-format=sha256", "-b", "main", str(src)], self.work, self.env)
        commit_file(src, "a.txt", "one\n", "c1", self.env)
        run_git(["remote", "add", "origin", self.url("gc_sha256")], src, self.env)
        run_git(["push", "-q", "-u", "origin", "main"], src, self.env)
        commit_file(src, "b.txt", "two\n", "c2", self.env)
        run_git(["push", "-q", "origin", "main"], src, self.env)

        before = sorted(p for p in self.stub.packs("/gc_sha256") if p.endswith(".pack"))
        self.assertGreaterEqual(len(before), 2, f"need >=2 packs to compact, got {before}")

        res = run_helper(["gc", self.url("gc_sha256")], self.work, self.env, check=False)
        self.assertEqual(res.returncode, 0, f"gc failed on a SHA-256 remote:\n{res.stdout}\n{res.stderr}")
        self.assertIn("Compacted", res.stdout + res.stderr)

        after = sorted(p for p in self.stub.packs("/gc_sha256") if p.endswith(".pack"))
        self.assertLess(len(after), len(before), f"gc did not reduce the pack count: {before} -> {after}")

        # The compacted remote must still clone back, as SHA-256, with history intact.
        dst = self.work / "clone_gc_sha256"
        run_git(["clone", self.url("gc_sha256"), str(dst)], self.work, self.env)
        self.assertEqual(
            run_git(["rev-parse", "--show-object-format"], dst, self.env).stdout.strip(),
            "sha256",
        )
        self.assertIn("c2", run_git(["log", "--oneline"], dst, self.env).stdout)


class TestGcAfterTailMergeOnSha256(E2ETestCase):
    """Tail merge writes ``pack-tail-<hash>.pack``; a later manual gc must cope.

    The object-format detector counted what remained after stripping ``pack-``
    and read ``tail-<64 hex>`` as a 69-character hash, so a SHA-256 remote
    whose only packs were tail-merge packs was compacted with a SHA-1 scratch
    repository and ``index-pack`` rejected them.
    """

    def test_manual_gc_after_a_tail_merge(self):
        src = self.work / "src_tail_gc_sha256"
        run_git(["init", "--object-format=sha256", "-b", "main", str(src)], self.work, self.env)
        run_git(["config", "seafile.autogc", "true"], src, self.env)
        run_git(["config", "seafile.gcthreshold", "3"], src, self.env)
        run_git(["remote", "add", "origin", self.url("tail_gc_sha256")], src, self.env)
        for n in range(3):
            commit_file(src, f"f{n}.txt", f"{n}\n" * 20, f"c{n}", self.env)
            run_git(["push", "-q", "origin", "main"], src, self.env)

        packs = sorted(p for p in self.stub.packs("/tail_gc_sha256") if p.endswith(".pack"))
        self.assertTrue(
            packs and all(p.startswith("pack-tail-") for p in packs),
            f"expected the third push to leave only a tail-merge pack, got {packs}",
        )

        res = run_helper(
            ["gc", self.url("tail_gc_sha256"), "--min-packs", "1"], self.work, self.env, check=False
        )
        self.assertEqual(res.returncode, 0, f"gc failed after a tail merge:\n{res.stdout}\n{res.stderr}")

        dst = self.work / "clone_tail_gc_sha256"
        run_git(["clone", self.url("tail_gc_sha256"), str(dst)], self.work, self.env)
        self.assertIn("c2", run_git(["log", "--oneline"], dst, self.env).stdout)


class TestPackSizeCap(E2ETestCase):
    """No pack the helper writes exceeds ``seafile.gcmaxpackmib``.

    Measured against a real server, a single upload of 2 GiB is reset while
    1.75 GiB is accepted, so one giant pack is a push that cannot complete (and
    a tail merge that cannot upload its result).  git splits the output when
    asked; each piece is self-contained and fetches like any other pack.
    """

    def test_a_push_larger_than_the_cap_arrives_as_several_packs(self):
        import os

        src = self.work / "src_cap"
        run_git(["init", "-b", "main", str(src)], self.work, self.env)
        run_git(["config", "seafile.gcmaxpackmib", "1"], src, self.env)
        run_git(["remote", "add", "origin", self.url("cap")], src, self.env)
        for n in range(3):
            # ~700 kB of incompressible bytes per file, as hex text (so ~1.4 MB
            # on disk, about 700 kB once git compresses it).
            (src / f"blob{n}.txt").write_text(os.urandom(700_000).hex())
            run_git(["add", "--", f"blob{n}.txt"], src, self.env)
        run_git(["-c", "user.email=e2e@example.com", "-c", "user.name=E2E Tester",
                 "commit", "-q", "-m", "big"], src, self.env)
        run_git(["push", "-q", "origin", "main"], src, self.env)

        packs = sorted(p for p in self.stub.packs("/cap") if p.endswith(".pack"))
        self.assertGreaterEqual(len(packs), 2, f"expected the push to be split, got {packs}")

        dst = self.work / "clone_cap"
        run_git(["clone", self.url("cap"), str(dst)], self.work, self.env)
        self.assertEqual(run_git(["fsck", "--no-dangling"], dst, self.env, check=False).returncode, 0)
        self.assertEqual((dst / "blob2.txt").stat().st_size, 1_400_000)


class TestTailMergeUnderTheCap(E2ETestCase):
    """A tail merge whose union exceeds the cap writes several packs, all valid."""

    def test_merge_splits_at_the_cap_and_the_result_clones_and_fscks(self):
        import os

        src = self.work / "src_tail_cap"
        run_git(["init", "-b", "main", str(src)], self.work, self.env)
        run_git(["config", "seafile.gcmaxpackmib", "1"], src, self.env)
        run_git(["config", "seafile.gcthreshold", "3"], src, self.env)
        run_git(["config", "seafile.autogc", "false"], src, self.env)
        run_git(["remote", "add", "origin", self.url("tail_cap")], src, self.env)
        for n in range(4):
            (src / f"blob{n}.txt").write_text(os.urandom(300_000).hex())
            run_git(["add", "--", f"blob{n}.txt"], src, self.env)
            run_git(["-c", "user.email=e2e@example.com", "-c", "user.name=E2E Tester",
                     "commit", "-q", "-m", f"c{n}"], src, self.env)
            run_git(["push", "-q", "origin", "main"], src, self.env)
        before = sorted(p for p in self.stub.packs("/tail_cap") if p.endswith(".pack"))
        self.assertGreaterEqual(len(before), 4, before)

        res = run_helper(["gc", "--tail", self.url("tail_cap")], src, self.env, check=False)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

        after = sorted(p for p in self.stub.packs("/tail_cap") if p.endswith(".pack"))
        self.assertTrue(all(p.startswith("pack-tail-") for p in after), after)
        self.assertLess(len(after), len(before))
        dst = self.work / "clone_tail_cap"
        run_git(["clone", self.url("tail_cap"), str(dst)], self.work, self.env)
        fsck = run_git(["fsck", "--no-dangling"], dst, self.env, check=False)
        self.assertEqual(fsck.returncode, 0, fsck.stdout + fsck.stderr)
        self.assertEqual(run_git(["rev-list", "--count", "HEAD"], dst, self.env).stdout.strip(), "4")


class TestChunkedUpload(E2ETestCase):
    """A file past the single-request ceiling goes up as Content-Range chunks.

    Measured on a real server: a 2 GiB request is reset, yet the same server
    assembled a 5 GiB file from chunks.  The thresholds are shrunk here so the
    same code path runs on kilobytes.
    """

    def _client(self):
        from git_remote_seafile.client import SeafileClient

        return SeafileClient(server_url=self.stub.base_url, token="t")

    def test_a_large_file_is_assembled_from_chunks_and_read_back_whole(self):
        import os
        from unittest.mock import patch

        from git_remote_seafile import client as client_mod

        data = os.urandom(10_000)
        path = self.work / "chunk_src.bin"
        path.write_bytes(data)
        c = self._client()
        rid = c.get_repo_id("testlib")
        progress = []
        with patch.object(client_mod, "CHUNKED_UPLOAD_MIN_BYTES", 1000),              patch.object(client_mod, "UPLOAD_CHUNK_BYTES", 3000):
            self.assertTrue(
                c.upload_file(rid, "/big", "pack.bin", path, replace=True,
                              progress_callback=lambda done, total: progress.append(done))
            )
        self.assertEqual(self.stub.files[rid]["/big/pack.bin"], data)
        self.assertEqual(progress[-1], len(data))
        self.assertEqual(progress, sorted(progress), "progress must never go backwards")

    def test_a_server_that_ignores_content_range_is_detected_not_trusted(self):
        import os
        from unittest.mock import patch

        from git_remote_seafile import client as client_mod
        from git_remote_seafile.client import SeafileAPIError

        path = self.work / "chunk_src2.bin"
        path.write_bytes(os.urandom(10_000))
        c = self._client()
        rid = c.get_repo_id("testlib")
        self.stub.faults["ignore_range"] = 1
        with patch.object(client_mod, "CHUNKED_UPLOAD_MIN_BYTES", 1000),              patch.object(client_mod, "UPLOAD_CHUNK_BYTES", 3000):
            with self.assertRaises(SeafileAPIError) as ctx:
                c.upload_file(rid, "/big", "pack2.bin", path, replace=True)
        self.assertIn("Content-Range", str(ctx.exception))

    def test_a_failing_chunk_is_retried_then_reported_with_its_range(self):
        import os
        from unittest.mock import patch

        from git_remote_seafile import client as client_mod
        from git_remote_seafile.client import SeafileAPIError

        path = self.work / "chunk_src3.bin"
        path.write_bytes(os.urandom(5_000))
        c = self._client()
        rid = c.get_repo_id("testlib")
        self.stub.faults["upload"] = 503
        with patch.object(client_mod, "CHUNKED_UPLOAD_MIN_BYTES", 1000),              patch.object(client_mod, "UPLOAD_CHUNK_BYTES", 2000):
            with self.assertRaises(SeafileAPIError) as ctx:
                c.upload_file(rid, "/big", "pack3.bin", path, replace=True)
        self.assertIn("bytes 0-1999 of 5000", str(ctx.exception))


class TestRefsListingFailureIsNotSilent(E2ETestCase):
    """A failed refs listing must not be reported as an empty repository.

    Seafile answers 404 for a directory that does not exist, which is the
    correct answer for a brand-new repo.  But the same status is produced by a
    transient failure, and the helper cannot tell them apart -- so a populated
    repo silently looks empty and clone/fetch/ls-remote all "succeed" while
    doing nothing.
    """

    def _seed(self, name: str) -> None:
        src = init_repo(self.work / f"src_{name}", self.env)
        commit_file(src, "a.txt", "hello\n", "initial commit", self.env)
        run_git(["remote", "add", "origin", self.url(name)], src, self.env)
        run_git(["push", "-u", "origin", "main"], src, self.env)

    def test_ls_remote_fails_loudly_when_refs_listing_fails(self):
        self._seed("refs404a")
        self.stub.faults["dir_404"] = "refs/"
        proc = run_git(["ls-remote", self.url("refs404a")], self.work, self.env, check=False)
        self.assertNotEqual(
            proc.returncode, 0,
            f"ls-remote claimed success on a failed refs listing:\n{proc.stdout}",
        )

    def test_clone_does_not_silently_produce_an_empty_repo(self):
        self._seed("refs404b")
        self.stub.faults["dir_404"] = "refs/"
        proc = run_git(
            ["clone", self.url("refs404b"), str(self.work / "clone_refs404")],
            self.work, self.env, check=False,
        )
        self.assertNotEqual(
            proc.returncode, 0,
            f"clone claimed success while the refs listing had failed:\n{proc.stderr}",
        )

    def test_genuinely_empty_remote_still_clones_as_empty(self):
        """Guard against a false positive: a new, empty remote is not an error.

        The empty-listing check must only fire when the object store proves the
        repository is not empty, otherwise a brand-new remote becomes unusable.
        """
        proc = run_git(
            ["clone", self.url("brandnew"), str(self.work / "clone_brandnew")],
            self.work, self.env, check=False,
        )
        self.assertEqual(
            proc.returncode, 0,
            f"cloning a new empty remote failed:\n{proc.stderr}",
        )


class TestGcByAnAccountThatMayNotSeeEveryRef(E2ETestCase):
    """ROADMAP B2: on Seafile Professional an ``invisible`` folder permission leaves the
    folder out of a non-owner's listing (measured on 13.0.29), so a full gc by that
    account would read refs under it as absent and delete their objects.  It refuses
    on Pro unless the account owns the library or says no rule applies to it."""

    def _two_packs(self, name):
        src = init_repo(self.work / f"src_{name}", self.env)
        commit_file(src, "a.txt", "base\n", "base", self.env)
        run_git(["remote", "add", "origin", self.url(name)], src, self.env)
        run_git(["push", "-u", "origin", "main"], src, self.env)
        commit_file(src, "b.txt", "more\n", "more", self.env)
        run_git(["push", "origin", "main"], src, self.env)
        return sorted(p for p in self.stub.packs(f"/{name}") if p.endswith(".pack"))

    def test_a_non_owner_on_pro_is_refused_and_nothing_changes(self):
        before = self._two_packs("gc_nonowner")
        self.stub.faults.update(pro_server=1, owner="someone-else@example.com")
        res = run_helper(["gc", self.url("gc_nonowner")], self.work, self.env, check=False)
        out = res.stdout + res.stderr
        self.assertNotEqual(res.returncode, 0, out)
        self.assertIn("is not the library's owner (someone-else@example.com)", out)
        self.assertIn("run it as the library's owner", out)
        self.assertEqual(sorted(p for p in self.stub.packs("/gc_nonowner") if p.endswith(".pack")),
                         before, "gc changed the packs it refused to compact")
        res = run_helper(["gc", self.url("gc_nonowner"), "--allow-non-owner"],
                         self.work, self.env, check=False)
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn("--allow-non-owner was removed in 0.12", res.stderr)
        self.assertEqual(sorted(p for p in self.stub.packs("/gc_nonowner") if p.endswith(".pack")), before)

    def test_the_owner_on_pro_and_anyone_on_ce_compact(self):
        for name, faults in (("gc_owner_pro", {"pro_server": 1}),
                             ("gc_ce_other", {"owner": "someone-else@example.com"})):
            with self.subTest(name):
                self.stub.reset()
                self._two_packs(name)
                self.stub.faults.update(faults)
                res = run_helper(["gc", self.url(name)], self.work, self.env, check=False)
                self.assertIn("Compacted", res.stdout + res.stderr, res.stdout + res.stderr)


class TestAVanishedRepositoryPathIsNotAnEmptyRepository(E2ETestCase):
    """A repository path that is gone on the server is not a new, empty repository.

    Seafile answers 404 for the missing folder, which reads the same as "nobody has
    pushed here yet".  A clone that tracks branches from that remote then fetched an
    empty advertisement: `git fetch --prune` deleted every remote-tracking branch and
    exited 0 (review 4f1cdd4, glm-5.3 B1, reproduced; ROADMAP B1).  With no HEAD, no
    ref and no pack, and branches tracked from this remote, the listing now fails.
    """

    def _pushed_and_moved(self, name: str) -> pathlib.Path:
        src = init_repo(self.work / f"src_{name}", self.env)
        commit_file(src, "a.txt", "hello\n", "initial commit", self.env)
        run_git(["remote", "add", "origin", self.url(name)], src, self.env)
        run_git(["push", "-u", "origin", "main"], src, self.env)
        run_git(["push", "origin", "main:feature"], src, self.env)
        run_git(["fetch", "origin"], src, self.env)
        # Moved in the web UI: every file under the path is gone.
        for key in list(self.stub.files.get(REPO_ID, {})):
            if key.startswith(f"/{name}/"):
                del self.stub.files[REPO_ID][key]
        return src

    def _tracking(self, repo: pathlib.Path) -> list[str]:
        out = run_git(["for-each-ref", "--format=%(refname)", "refs/remotes/origin/"],
                      repo, self.env).stdout
        return sorted(line for line in out.splitlines() if line.strip())

    def test_fetch_prune_fails_and_keeps_the_tracking_branches(self):
        src = self._pushed_and_moved("vanished")
        before = self._tracking(src)
        self.assertIn("refs/remotes/origin/feature", before)
        proc = run_git(["fetch", "--prune", "origin"], src, self.env, check=False)
        self.assertNotEqual(proc.returncode, 0, f"fetch --prune succeeded:\n{proc.stderr}")
        self.assertIn("this clone tracks", proc.stderr)
        self.assertIn("git remote set-url origin", proc.stderr)
        self.assertEqual(self._tracking(src), before, "the tracking branches were pruned")

    def test_a_mirror_clone_keeps_its_branches(self):
        """A mirror keeps the remote's branches in refs/heads itself (fetch refspec
        +refs/*:refs/*), not under refs/remotes/<name>/: what the clone tracks is read
        from the remote's fetch refspecs, or an empty listing prunes the mirror bare."""
        self._pushed_and_moved("vanished_mirror_src")
        # Restore the repository long enough to make the mirror, then move it again.
        src = self.work / "src_vanished_mirror_src"
        run_git(["push", "origin", "main", "main:feature"], src, self.env)
        mirror = self.work / "mirror_vanished.git"
        run_git(["clone", "--mirror", self.url("vanished_mirror_src"), str(mirror)],
                self.work, self.env)
        for key in list(self.stub.files.get(REPO_ID, {})):
            if key.startswith("/vanished_mirror_src/"):
                del self.stub.files[REPO_ID][key]
        heads = run_git(["for-each-ref", "--format=%(refname)", "refs/heads/"], mirror,
                        self.env).stdout.split()
        self.assertIn("refs/heads/feature", heads)
        proc = run_git(["fetch", "--prune", "origin"], mirror, self.env, check=False)
        self.assertNotEqual(proc.returncode, 0, f"the mirror fetch succeeded:\n{proc.stderr}")
        self.assertEqual(run_git(["for-each-ref", "--format=%(refname)", "refs/heads/"], mirror,
                                 self.env).stdout.split(), heads, "the mirror was pruned")

    def test_a_push_to_the_vanished_path_is_still_allowed(self):
        # Pushing again (the repository was deleted on purpose) is how one recreates
        # it; only the listing for a fetch refuses.
        src = self._pushed_and_moved("vanished_push")
        proc = run_git(["push", "origin", "main"], src, self.env)
        self.assertIn("/vanished_push/refs/heads/main", self.stub.files[REPO_ID])
        # It says so, though: a folder that was only moved would be recreated here
        # with one branch (review 06cc623, opus A1).
        self.assertIn("this push creates the repository anew", proc.stderr)
        self.assertIn("git remote set-url origin", proc.stderr)
        again = run_git(["push", "origin", "main"], src, self.env)
        self.assertNotIn("creates the repository anew", again.stderr)

    def test_a_branch_missing_on_pro_for_a_non_owner_is_warned_about(self):
        """Review 06cc623 (glm A1): on Pro an ``invisible`` folder leaves a branch out of
        a non-owner's listing, which reads like a deletion, and ``fetch --prune`` then
        drops the tracking ref.  The helper cannot tell, so it warns -- and only there:
        the same missing branch on Community Edition is an ordinary deletion."""
        name = "hidden_branch"
        src = init_repo(self.work / f"src_{name}", self.env)
        commit_file(src, "a.txt", "hello\n", "initial commit", self.env)
        run_git(["remote", "add", "origin", self.url(name)], src, self.env)
        run_git(["push", "-u", "origin", "main", "main:feature"], src, self.env)
        run_git(["fetch", "origin"], src, self.env)
        del self.stub.files[REPO_ID][f"/{name}/refs/heads/feature"]   # as the listing hides it
        quiet = run_git(["fetch", "origin"], src, self.env)
        self.assertNotIn("not listed by the server", quiet.stderr)
        self.stub.faults["pro_server"] = True
        self.stub.faults["owner"] = "someone-else@example.com"
        try:
            loud = run_git(["fetch", "origin"], src, self.env)
        finally:
            self.stub.faults.pop("pro_server", None)
            self.stub.faults.pop("owner", None)
        self.assertIn("not listed by the server (for example refs/heads/feature)", loud.stderr)
        self.assertIn("is not the library's owner", loud.stderr)

    def test_a_first_clone_and_an_anonymous_ls_remote_are_not_refused(self):
        src = self._pushed_and_moved("vanished_anon")
        clone = run_git(["clone", self.url("vanished_anon"), str(self.work / "fresh_anon")],
                        self.work, self.env, check=False)
        self.assertEqual(clone.returncode, 0, clone.stderr)
        # A URL rather than a remote name tracks nothing, even inside this clone.
        listing = run_git(["ls-remote", self.url("vanished_anon")], src, self.env, check=False)
        self.assertEqual(listing.returncode, 0, listing.stderr)
        self.assertEqual(listing.stdout.strip(), "")


class TestAVanishedRepositoryIsRecognisedWhateverTheRefspec(E2ETestCase):
    """ROADMAP Z27: the helper never sees a command-line refspec, so what a ``fetch --prune`` would
    delete cannot be inferred from ``remote.<name>.fetch`` alone.  A ``git clone --bare`` has no
    such refspec, and ``refs/tags/`` is never a configured destination.  The helper therefore
    remembers what it advertised (``<git-dir>/seafile-advertised/<remote>``) and refuses an empty
    advertisement for a remote that was not empty."""

    def _pushed(self, name: str) -> pathlib.Path:
        src = init_repo(self.work / f"src_{name}", self.env)
        commit_file(src, "a.txt", "hello\n", "initial commit", self.env)
        run_git(["remote", "add", "origin", self.url(name)], src, self.env)
        run_git(["push", "-u", "origin", "main"], src, self.env)
        run_git(["push", "origin", "main:feature"], src, self.env)
        run_git(["tag", "v1"], src, self.env)
        run_git(["push", "origin", "v1"], src, self.env)
        return src

    def _vanish(self, name: str) -> None:
        for key in list(self.stub.files.get(REPO_ID, {})):
            if key.startswith(f"/{name}/"):
                del self.stub.files[REPO_ID][key]

    def _refs(self, repo: pathlib.Path, pattern: str) -> list[str]:
        return sorted(run_git(["for-each-ref", "--format=%(refname)", pattern], repo, self.env).stdout.split())

    def _bare_clone_of(self, name: str) -> pathlib.Path:
        self._pushed(name)
        bare = self.work / f"bare_{name}.git"
        run_git(["clone", "--bare", self.url(name), str(bare)], self.work, self.env)
        return bare

    def test_a_bare_clone_fetched_with_a_command_line_refspec_keeps_its_branches(self):
        bare = self._bare_clone_of("rs-bare")
        before = self._refs(bare, "refs/heads/")
        self.assertIn("refs/heads/feature", before)
        self._vanish("rs-bare")
        proc = run_git(["fetch", "--prune", "origin", "+refs/heads/*:refs/heads/*"], bare, self.env, check=False)
        self.assertNotEqual(proc.returncode, 0, f"the fetch succeeded:\n{proc.stderr}")
        self.assertIn("this clone fetched", proc.stderr)
        self.assertEqual(self._refs(bare, "refs/heads/"), before, "branches were pruned")

    def test_prune_tags_keeps_the_tags(self):
        bare = self._bare_clone_of("rs-tags")
        run_git(["fetch", "origin", "+refs/tags/*:refs/tags/*"], bare, self.env)
        before = self._refs(bare, "refs/tags/")
        self.assertEqual(before, ["refs/tags/v1"])
        self._vanish("rs-tags")
        proc = run_git(["fetch", "--prune", "--prune-tags", "origin", "+refs/tags/*:refs/tags/*"],
                       bare, self.env, check=False)
        self.assertNotEqual(proc.returncode, 0, f"the fetch succeeded:\n{proc.stderr}")
        self.assertEqual(self._refs(bare, "refs/tags/"), before, "tags were pruned")

    def test_the_record_holds_the_names_and_is_per_remote(self):
        bare = self._bare_clone_of("rs-record")
        record = bare / "seafile-advertised" / "origin"
        self.assertTrue(record.is_file(), "no record was written")
        names = record.read_text(encoding="utf-8").splitlines()[1:]
        self.assertEqual(names, ["refs/heads/feature", "refs/heads/main", "refs/tags/v1"])

    def test_a_first_fetch_from_a_new_empty_remote_passes_in_a_repository_with_its_own_tags(self):
        """The case that made 'include refs/tags/' naive: no record, so no refusal."""
        src = init_repo(self.work / "src_rs_new", self.env)
        commit_file(src, "a.txt", "x\n", "c1", self.env)
        run_git(["tag", "mine"], src, self.env)
        run_git(["remote", "add", "origin", self.url("rs-new-empty")], src, self.env)
        proc = run_git(["fetch", "--prune", "origin"], src, self.env, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._refs(src, "refs/tags/"), ["refs/tags/mine"])
        # --prune-tags is git's own request to drop local tags the remote lacks: an empty remote
        # has none, git does it, and the helper must not refuse a fetch that was never at risk.
        again = run_git(["fetch", "--prune", "--prune-tags", "origin"], src, self.env, check=False)
        self.assertEqual(again.returncode, 0, again.stderr)

    def test_a_remote_pointed_at_another_repository_is_not_judged_by_the_old_record(self):
        bare = self._bare_clone_of("rs-moved")
        self._vanish("rs-moved")
        run_git(["remote", "set-url", "origin", self.url("rs-moved-elsewhere")], bare, self.env)
        proc = run_git(["fetch", "origin", "+refs/heads/*:refs/heads/*"], bare, self.env, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_a_record_that_cannot_be_written_does_not_break_a_fetch(self):
        bare = self._bare_clone_of("rs-ro")
        shutil.rmtree(bare / "seafile-advertised")
        (bare / "seafile-advertised").write_text("in the way\n", encoding="utf-8")
        proc = run_git(["fetch", "origin", "+refs/heads/*:refs/heads/*"], bare, self.env, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)


class TestAutoGcDoesNotDeadlock(E2ETestCase):
    """`seafile.autogc` must actually compact, not stall on its own lock.

    cmd_push held RemoteLock and then called compact_repository, which acquires
    the same lock again.  RemoteLock is not reentrant, so the inner acquire read
    back the caller's own unexpired lease, waited out the full timeout and
    failed -- and that failure was swallowed.  Auto-GC therefore never compacted
    anything, and every threshold-crossing push stalled for the whole timeout.
    """

    def test_push_compacts_once_threshold_is_reached(self):
        src = init_repo(self.work / "src_autogc", self.env)
        run_git(["config", "seafile.autogc", "true"], src, self.env)
        run_git(["config", "seafile.gcthreshold", "2"], src, self.env)

        commit_file(src, "a.txt", "one\n", "c1", self.env)
        run_git(["remote", "add", "origin", self.url("autogc")], src, self.env)
        run_git(["push", "-u", "origin", "main"], src, self.env)

        # Second push brings the pack count to the configured threshold.
        commit_file(src, "b.txt", "two\n", "c2", self.env)
        run_git(["push", "origin", "main"], src, self.env)

        packs = sorted(p for p in self.stub.packs("/autogc") if p.endswith(".pack"))
        self.assertEqual(len(packs), 1, f"auto-GC did not compact the remote: {packs}")

        # The repository must still be intact and cloneable after compaction.
        dst = self.work / "clone_autogc"
        run_git(["clone", self.url("autogc"), str(dst)], self.work, self.env)
        self.assertIn("c2", run_git(["log", "--oneline"], dst, self.env).stdout)


class TestAListedRefThatCannotBeReadIsNotOverwritten(E2ETestCase):
    """Review 4f1cdd4 (opus-5.5 C1): a ref the listing names but the file host will not
    serve (a 404 for that one file) or serves empty read as "not there", so a push of
    unrelated history skipped the ancestry check and overwrote the branch as
    ``[new branch]``.  The push must be refused and the remote ref left alone."""

    def test_a_push_over_an_unreadable_listed_ref_is_refused(self):
        for fault in ("raw_404_on", "raw_empty_on"):
            with self.subTest(fault=fault):
                self.stub.reset()
                name = f"unreadable_{fault}"
                a = init_repo(self.work / f"src_{name}_a", self.env)
                commit_file(a, "a.txt", "A\n", "A", self.env)
                run_git(["push", self.url(name), "main"], a, self.env)
                key = f"/{name}/refs/heads/main"
                before = self.stub.files[REPO_ID][key]
                b = init_repo(self.work / f"src_{name}_b", self.env)
                commit_file(b, "b.txt", "B\n", "unrelated history", self.env)
                self.stub.faults[fault] = "/refs/heads/main"
                proc = run_git(["push", self.url(name), "main"], b, self.env, check=False)
                self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("but its content could not be read", proc.stderr)
                self.assertEqual(self.stub.files[REPO_ID][key], before, "the ref was overwritten")

    def test_an_unreadable_listed_head_is_not_replaced_by_a_pushed_branch(self):
        # Review 06cc623 (gemini G2.1c): after a branch push the helper sets HEAD
        # when there is none, and a HEAD the file host would not serve read as
        # none -- the remote's default branch became the side branch.
        for fault in ("raw_404_on", "raw_empty_on"):
            with self.subTest(fault=fault):
                self.stub.reset()
                name = f"head_{fault}"
                a = init_repo(self.work / f"src_{name}", self.env)
                commit_file(a, "a.txt", "A\n", "A", self.env)
                run_git(["push", self.url(name), "main"], a, self.env)
                head = f"/{name}/HEAD"
                self.assertEqual(self.stub.files[REPO_ID][head], b"ref: refs/heads/main\n")
                run_git(["checkout", "-b", "side"], a, self.env)
                commit_file(a, "s.txt", "S\n", "S", self.env)
                self.stub.faults[fault] = "/HEAD"
                proc = run_git(["push", self.url(name), "side"], a, self.env, check=False)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(self.stub.files[REPO_ID][head], b"ref: refs/heads/main\n",
                                 "the default branch was replaced")
                self.assertIn("default branch (HEAD) could not be set", proc.stderr)

    def test_deleting_an_unreadable_listed_ref_names_it_and_deletes_nothing(self):
        # Review 06cc623 (glm B4.1) read the delete path's "remote ref does not
        # exist" as misleading.  git never sends the delete: the listing does not
        # advertise a ref it cannot read, and its warning names the cause.
        self.stub.reset()
        name = "delete_unreadable"
        a = init_repo(self.work / f"src_{name}", self.env)
        commit_file(a, "a.txt", "A\n", "A", self.env)
        run_git(["push", self.url(name), "main", "main:other"], a, self.env)
        key = f"/{name}/refs/heads/other"
        before = self.stub.files[REPO_ID][key]
        self.stub.faults["raw_404_on"] = "/refs/heads/other"
        proc = run_git(["push", self.url(name), ":other"], a, self.env, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("is listed but its content could not be read", proc.stderr)
        self.assertEqual(self.stub.files[REPO_ID][key], before)


class TestForcePushOverDivergedHistory(E2ETestCase):
    """A force-push must work when the remote tip is unknown locally.

    cmd_push excludes the remote tip from the object set so the pack stays
    small, but over diverged history that tip is a commit this clone has never
    fetched.  "git rev-list --not <unknown>" then dies with "bad object", so a
    perfectly legitimate force-push fails.
    """

    def test_force_push_succeeds_when_remote_tip_is_not_held_locally(self):
        # Machine A creates the repository.
        a = init_repo(self.work / "src_fp_a", self.env)
        commit_file(a, "a.txt", "base\n", "base commit", self.env)
        run_git(["remote", "add", "origin", self.url("diverged")], a, self.env)
        run_git(["push", "-u", "origin", "main"], a, self.env)

        # Machine B clones, commits and pushes.  A never learns of this commit.
        b = self.work / "clone_fp_b"
        run_git(["clone", self.url("diverged"), str(b)], self.work, self.env)
        commit_file(b, "b.txt", "from B\n", "commit from B", self.env)
        run_git(["push", "origin", "main"], b, self.env)

        # A has diverged from a tip it does not have, and force-pushes over it.
        commit_file(a, "a2.txt", "from A\n", "commit from A", self.env)
        proc = run_git(["push", "--force", "origin", "main"], a, self.env, check=False)

        self.assertEqual(proc.returncode, 0, f"force-push failed:\n{proc.stdout}\n{proc.stderr}")

        # The remote branch must now be exactly A's HEAD.
        a_head = run_git(["rev-parse", "HEAD"], a, self.env).stdout.strip()
        ls = run_git(["ls-remote", self.url("diverged"), "refs/heads/main"], self.work, self.env)
        self.assertIn(a_head, ls.stdout, f"remote main is not A's HEAD:\n{ls.stdout}")


class TestForceWithLease(E2ETestCase):
    """``--force-with-lease`` rewrites history over exactly the value the user saw."""

    def _diverged(self, name):
        src = init_repo(self.work / f"src_{name}", self.env)
        commit_file(src, "a.txt", "base\n", "base commit", self.env)
        run_git(["remote", "add", "origin", self.url(name)], src, self.env)
        run_git(["push", "-u", "origin", "main"], src, self.env)
        commit_file(src, "b.txt", "second\n", "second", self.env)
        run_git(["push", "origin", "main"], src, self.env)
        # amend: same parent, different commit -- a non-fast-forward over origin/main
        run_git(["commit", "--amend", "-q", "-m", "second, amended"], src, self.env)
        return src

    def _remote_main(self, name):
        out = run_git(["ls-remote", self.url(name), "refs/heads/main"], self.work, self.env).stdout
        return out.split()[0]

    def test_a_plain_push_of_rewritten_history_is_still_refused(self):
        src = self._diverged("lease_plain")
        proc = run_git(["push", "origin", "main"], src, self.env, check=False)
        self.assertNotEqual(proc.returncode, 0)

    def test_force_with_lease_over_the_value_the_user_saw_succeeds(self):
        src = self._diverged("lease_ok")
        proc = run_git(["push", "--force-with-lease", "origin", "main"], src, self.env, check=False)
        self.assertEqual(proc.returncode, 0, f"{proc.stdout}\n{proc.stderr}")
        head = run_git(["rev-parse", "HEAD"], src, self.env).stdout.strip()
        self.assertEqual(self._remote_main("lease_ok"), head)

    def test_force_with_lease_against_a_moved_remote_is_rejected(self):
        src = self._diverged("lease_stale")
        other = self.work / "clone_lease_stale"
        run_git(["clone", self.url("lease_stale"), str(other)], self.work, self.env)
        commit_file(other, "c.txt", "elsewhere\n", "someone else", self.env)
        run_git(["push", "origin", "main"], other, self.env)
        moved = self._remote_main("lease_stale")
        proc = run_git(["push", "--force-with-lease", "origin", "main"], src, self.env, check=False)
        self.assertNotEqual(proc.returncode, 0, f"{proc.stdout}\n{proc.stderr}")
        self.assertEqual(self._remote_main("lease_stale"), moved, "the lease did not protect the remote")


class TestLeaseOptionsAsGitSendsThem(E2ETestCase):
    """Real git, with its default ``core.quotePath``, on a non-ASCII branch."""

    #: The UTF-8 bytes of "caf\u00e9" as this process can pass them on, whatever its encoding
    #: (surrogate escapes under ASCII), so these run in the C locale too.
    BRANCH = b"caf\xc3\xa9".decode(sys.getfilesystemencoding(), "surrogateescape")

    def setUp(self):
        super().setUp()
        self.env = dict(self.env, GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.quotePath",
                        GIT_CONFIG_VALUE_0="true")

    def _pushed(self, name):
        src = init_repo(self.work / f"src_{name}", self.env)
        commit_file(src, "a.txt", "base\n", "base commit", self.env)
        run_git(["remote", "add", "origin", self.url(name)], src, self.env)
        run_git(["checkout", "-q", "-b", self.BRANCH], src, self.env)
        run_git(["push", "-u", "origin", self.BRANCH], src, self.env)
        return src

    def _remote_branch(self, name):
        out = run_git(["ls-remote", self.url(name)], self.work, self.env).stdout
        # The one branch besides what a push of main would make: matched by its ASCII start.
        found = [line.split()[0] for line in out.splitlines() if "refs/heads/caf" in line]
        return found[0] if found else None

    def test_force_with_lease_on_a_non_ascii_branch(self):
        src = self._pushed("quoted_lease")
        run_git(["commit", "--amend", "-q", "-m", "amended"], src, self.env)
        proc = run_git(["push", "--force-with-lease", "origin", self.BRANCH], src, self.env, check=False)
        self.assertEqual(proc.returncode, 0, f"{proc.stdout}\n{proc.stderr}")
        head = run_git(["rev-parse", "HEAD"], src, self.env).stdout.strip()
        self.assertEqual(self._remote_branch("quoted_lease"), head)

    def _someone_else_pushes(self, name):
        other = self.work / f"clone_{name}"
        run_git(["clone", "--branch", self.BRANCH, self.url(name), str(other)], self.work, self.env)
        commit_file(other, "c.txt", "elsewhere\n", "someone else", self.env)
        run_git(["push", "origin", self.BRANCH], other, self.env)
        return self._remote_branch(name)

    def test_force_with_lease_publishes_a_new_branch(self):
        """Git sends an all-zero id for a branch it has no tracking ref of."""
        src = self._pushed("new_lease")
        run_git(["checkout", "-q", "-b", "feature"], src, self.env)
        proc = run_git(["push", "--force-with-lease", "origin", "feature"], src, self.env, check=False)
        self.assertEqual(proc.returncode, 0, f"{proc.stdout}\n{proc.stderr}")

    def test_force_if_includes_pushes_work_that_includes_the_remote(self):
        src = self._pushed("includes_ok")
        run_git(["commit", "--amend", "-q", "-m", "amended"], src, self.env)
        proc = run_git(["push", "--force-with-lease", "--force-if-includes", "origin", self.BRANCH],
                       src, self.env, check=False)
        if "unknown option" in proc.stderr:
            self.skipTest("this git has no --force-if-includes (before 2.30)")
        self.assertEqual(proc.returncode, 0, f"{proc.stdout}\n{proc.stderr}")

    def test_force_if_includes_refuses_a_fetched_but_unmerged_update(self):
        src = self._pushed("includes_stale")
        moved = self._someone_else_pushes("includes_stale")
        # A background fetch: the tracking ref now matches, so the lease alone would pass.
        run_git(["fetch", "-q", "origin"], src, self.env)
        run_git(["commit", "--amend", "-q", "-m", "amended"], src, self.env)
        proc = run_git(["push", "--force-with-lease", "--force-if-includes", "origin", self.BRANCH],
                       src, self.env, check=False)
        if "unknown option" in proc.stderr:
            self.skipTest("this git has no --force-if-includes (before 2.30)")
        self.assertNotEqual(proc.returncode, 0, f"{proc.stdout}\n{proc.stderr}")
        self.assertIn("rejected", proc.stderr)
        self.assertEqual(self._remote_branch("includes_stale"), moved)


class TestHarnessDoesNotNeedAmbientGitIdentity(E2ETestCase):
    """`commit_file` must not depend on the machine's git identity.

    A clone does not inherit the local ``user.name``/``user.email`` that
    ``init_repo()`` sets, and CI runners have no global identity -- so
    committing in a clone failed there with "Author identity unknown" while
    passing on developer machines and on GitHub's macOS images.

    Every other E2E test commits only in a repository that ``init_repo()``
    configured, which is why exactly one test failed, and only on Linux and
    Windows.  This test blanks every config source that could supply an
    identity, so the dependency cannot come back unnoticed.
    """

    def test_commit_in_a_clone_succeeds_without_any_ambient_identity(self):
        src = init_repo(self.work / "src_ident", self.env)
        commit_file(src, "a.txt", "base\n", "base commit", self.env)
        run_git(["remote", "add", "origin", self.url("ident")], src, self.env)
        run_git(["push", "-u", "origin", "main"], src, self.env)

        clone = self.work / "clone_ident"
        run_git(["clone", self.url("ident"), str(clone)], self.work, self.env)

        # Hide every config source that could supply an identity.
        empty_cfg = self.work / "empty-gitconfig"
        empty_cfg.write_text("", encoding="utf-8")
        clean_env = dict(self.env)
        clean_env["GIT_CONFIG_GLOBAL"] = str(empty_cfg)
        clean_env["GIT_CONFIG_SYSTEM"] = str(empty_cfg)

        self.assertEqual(
            run_git(["config", "user.email"], clone, clean_env, check=False).stdout.strip(),
            "",
            "precondition: the clone must have no identity of its own",
        )

        commit_file(clone, "b.txt", "from the clone\n", "commit from the clone", clean_env)

        self.assertIn(
            "commit from the clone",
            run_git(["log", "--oneline"], clone, clean_env).stdout,
        )


class TestConcurrentPushRaceCondition(E2ETestCase):
    """N-1: A push that lands while another client waits for the lock must not be lost."""

    def test_interleaved_push_during_lock_acquisition_rejected(self):
        # 1. Machine A initializes repo and pushes c0
        a = init_repo(self.work / "race_a", self.env)
        commit_file(a, "file.txt", "c0\n", "c0", self.env)
        run_git(["remote", "add", "origin", self.url("repo_race")], a, self.env)
        run_git(["push", "-u", "origin", "main"], a, self.env)

        # 2. Machine A creates a1 and pushes it to side branch 'a_tip' so objects exist on remote
        commit_file(a, "file.txt", "a1\n", "a1", self.env)
        a1_sha = run_git(["rev-parse", "HEAD"], a, self.env).stdout.strip()
        run_git(["push", "origin", "main:refs/heads/a_tip"], a, self.env)

        # 3. Machine B clones at c0 and creates b1
        b = self.work / "race_b"
        run_git(["clone", self.url("repo_race"), str(b)], self.work, self.env)
        commit_file(b, "b.txt", "b1\n", "b1", self.env)

        # 4. Install GET hook: the moment B requests an upload link for .git-lock.d,
        # move remote refs/heads/main to a1 (simulating A landing a push right then).
        hook_fired = []

        def on_lock_attempt():
            self.stub.files.setdefault(REPO_ID, {})["/repo_race/refs/heads/main"] = f"{a1_sha}\n".encode("utf-8")
            hook_fired.append(True)

        self.stub.get_hooks.append((
            lambda p: "upload-link" in p and ".git-lock.d" in p,
            on_lock_attempt,
        ))

        # 5. Machine B pushes to main. Must be rejected as non-fast-forward / fetch first!
        proc = run_git(["push", "origin", "main"], b, self.env, check=False)
        self.assertTrue(len(hook_fired) > 0, "Hook should have fired during push lock acquisition")
        self.assertNotEqual(proc.returncode, 0, "Push B should have been rejected as non-fast-forward")
        combined_err = (proc.stdout + proc.stderr).lower()
        self.assertTrue(
            "non-fast-forward" in combined_err or "fetch first" in combined_err,
            f"Expected non-fast-forward error, got:\n{proc.stdout}\n{proc.stderr}",
        )

        # 6. Verify remote refs/heads/main still points to a1 (A was NOT overwritten!)
        ls = run_git(["ls-remote", self.url("repo_race"), "refs/heads/main"], self.work, self.env)
        self.assertIn(a1_sha, ls.stdout, "A1 must not be overwritten by B1")


class TestDefaultSettlementWindow(E2ETestCase):
    """The shipped settlement window must not block an ordinary push.

    Every other repo here runs with ``SEAFILE_TEST_LOCK_SETTLE=0`` so the suite
    does not pay a second per push (see e2e_harness.make_helper_env).  That leaves the *default*
    -- one second plus a second read of the queue -- untested end to end, and a
    lock-acquisition change that only works with the window switched off would
    otherwise reach users.
    """

    def test_a_push_succeeds_with_the_default_window(self):
        src = init_repo(self.work / "src_settle", self.env)
        # The default window: drop the suite-wide override for this one run.
        self.env = {k: v for k, v in self.env.items() if k != "SEAFILE_TEST_LOCK_SETTLE"}
        commit_file(src, "a.txt", "hello\n", "initial commit", self.env)
        run_git(["remote", "add", "origin", self.url("repo_settle")], src, self.env)

        run_git(["push", "-u", "origin", "main"], src, self.env)

        ls = run_git(["ls-remote", self.url("repo_settle"), "refs/heads/main"], self.work, self.env)
        self.assertIn("refs/heads/main", ls.stdout)

        # The lock must also have been released, not left behind by the
        # confirming read.
        self.assertEqual(
            [p for p in self.stub.list_dir(REPO_ID, "/repo_settle/.git-lock.d")],
            [],
        )


class TestStubRealismAndRefFault(E2ETestCase):
    """Verify stub Date headers, directory entry mtime/size, and N-2 per-path fault propagation."""

    def test_server_date_header_and_time_offset_sync(self):
        from git_remote_seafile.client import SeafileClient
        import time

        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        # Perform an API call to trigger response hook
        client.list_dir(REPO_ID, "/")
        self.assertTrue(len(client._server_time_offsets) > 0)
        server_now = client.get_server_time()
        self.assertAlmostEqual(server_now, time.time(), delta=3.0)

    def test_stub_listing_includes_mtime_and_size(self):
        # Put a file in the stub
        self.stub.files.setdefault(REPO_ID, {})["/test_repo/sample.txt"] = b"sample content"
        listing = self.stub.list_dir(REPO_ID, "/test_repo")
        self.assertEqual(len(listing), 1)
        entry = listing[0]
        self.assertEqual(entry["name"], "sample.txt")
        self.assertEqual(entry["type"], "file")
        self.assertIn("mtime", entry)
        self.assertIsInstance(entry["mtime"], int)
        self.assertIn("size", entry)
        self.assertEqual(entry["size"], len(b"sample content"))

    def test_single_ref_read_failure_surfaces_as_error(self):
        # 1. Initialize repo and push branches main and feature
        src = init_repo(self.work / "src_ref_fault", self.env)
        commit_file(src, "base.txt", "base\n", "base commit", self.env)
        run_git(["remote", "add", "origin", self.url("repo_ref_fault")], src, self.env)
        run_git(["push", "-u", "origin", "main"], src, self.env)

        run_git(["checkout", "-q", "-b", "feature"], src, self.env)
        commit_file(src, "feat.txt", "feat\n", "feat commit", self.env)
        run_git(["push", "-u", "origin", "feature"], src, self.env)

        # 2. Inject fault on 'feature' ref only
        self.stub.faults["file_500_on"] = "refs/heads/feature"

        # 3. Running ls-remote should fail loudly rather than silently dropping feature
        proc = run_git(["ls-remote", self.url("repo_ref_fault")], self.work, self.env, check=False)
        self.assertNotEqual(proc.returncode, 0, "ls-remote should fail when a ref read fails")
        # Name the helper's own diagnosis, like the loud-clone test: "500" or
        # "error" alone can come from an unrelated git failure.
        combined = proc.stdout + proc.stderr
        self.assertIn("git-remote-seafile", combined)
        self.assertIn("HTTP 500", combined)


if __name__ == "__main__":
    unittest.main()
