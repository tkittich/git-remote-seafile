"""What keeps older versions out of a repository in format 2, and what stops a push that finds their writes."""

from __future__ import annotations

import io
import json
import os
import pathlib
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _helpers import remove_tree  # noqa: E402
from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git, run_helper  # noqa: E402

from git_remote_seafile import backup, diagnose, fence2, repolog, upgrade2  # noqa: E402
from git_remote_seafile.client import ListedButUnreadableError, SeafileAPIError, SeafileClient  # noqa: E402
from git_remote_seafile.listing import entries_of  # noqa: E402
from git_remote_seafile.snapshot import payload_gc_run  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
REPO = "/fmt2"
OLD_TAGS = ("v0.10.23", "v0.9.13", "v0.8.0")


class FenceCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls._tmp = tempfile.TemporaryDirectory(prefix="grs-fence-")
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
        self.tag = self.id().rsplit(".", 1)[-1]
        self.src = init_repo(self.work / f"src-{self.tag}", self.env)
        commit_file(self.src, "README.txt", "one\n", "first", self.env)
        run_git(["remote", "add", "origin", f"seafile://testlib{REPO}"], self.src, self.env)

    def push(self, check=True):
        return run_git(["push", "origin", "main"], self.src, self.env, check=check)


class PiecesTests(unittest.TestCase):
    def test_the_placeholder_is_a_pack_git_accepts(self):
        with tempfile.TemporaryDirectory() as tmp:
            stem = pathlib.Path(tmp) / fence2.PLACEHOLDER_STEM
            stem.with_suffix(".pack").write_bytes(fence2.empty_pack())
            stem.with_suffix(".idx").write_bytes(fence2.empty_index())
            done = subprocess.run(["git", "verify-pack", str(stem.with_suffix(".idx"))], capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            repo = pathlib.Path(tmp) / "r"
            subprocess.run(["git", "init", "-q", "--bare", str(repo)], check=True)
            (repo / "objects" / "pack").mkdir(exist_ok=True)
            for suffix in (".pack", ".idx"):
                (repo / "objects" / "pack" / f"{fence2.PLACEHOLDER_STEM}{suffix}").write_bytes(stem.with_suffix(suffix).read_bytes())
            self.assertEqual(subprocess.run(["git", "-C", str(repo), "fsck"], capture_output=True, text=True).returncode, 0)

    def test_the_ticket_does_not_run_out(self):
        body = json.loads(fence2.ticket_body(1000.0))
        self.assertGreater(body["timestamp"], 1000.0 + 10 * 365 * 86400)
        self.assertTrue(body["holding"])


class CreationTests(FenceCase):
    def test_a_repository_made_in_format_2_has_the_marker_the_placeholder_and_the_ticket(self):
        self.push()
        marker = f"{REPO}/refs/heads/{fence2.MARKER_NAME}"
        self.assertEqual(self.files[marker], b"", "the marker is empty: a marker with text is listed as a ref by the oldest versions")
        self.assertEqual(self.files[f"{REPO}/objects/pack/{fence2.PLACEHOLDER_STEM}.pack"], fence2.empty_pack())
        self.assertIn(f"{REPO}/.git-lock.d/{fence2.TICKET_NONCE}.json", self.files)
        self.assertFalse([p for p in self.files if p.startswith(f"{REPO}/refs/") and p != marker], "no ref files")

    def test_what_a_later_push_finds_missing_is_written_again_and_said(self):
        self.push()
        del self.files[f"{REPO}/refs/heads/{fence2.MARKER_NAME}"]
        del self.files[f"{REPO}/.git-lock.d/{fence2.TICKET_NONCE}.json"]
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        done = self.push()
        self.assertIn("has been written again", done.stderr)
        self.assertIn(f"{REPO}/refs/heads/{fence2.MARKER_NAME}", self.files)
        self.assertIn(f"{REPO}/.git-lock.d/{fence2.TICKET_NONCE}.json", self.files)


class SingleLockFileTests(FenceCase):
    """Versions 0.1, 0.2 and 0.4.0 to 0.4.2 lock with one file and never see the ticket (round 7 and the release sweep, W83)."""

    lock = f"{REPO}/{fence2.LOCK_FILE}"

    def test_a_new_repository_has_it_and_it_does_not_run_out(self):
        import json
        self.push()
        self.assertEqual(self.files[self.lock], fence2.LOCK_BODY)
        body = json.loads(fence2.LOCK_BODY)
        self.assertGreater(body["timestamp"], 7e9)

    def test_a_push_writes_it_again_and_says_so(self):
        self.push()
        del self.files[self.lock]
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        done = self.push()
        self.assertIn("has been written again", done.stderr)
        self.assertEqual(self.files[self.lock], fence2.LOCK_BODY)

    def test_a_dead_lock_an_old_version_left_is_replaced(self):
        self.push()
        self.files[self.lock] = b'{"owner": "x", "machine": "m", "timestamp": 1000.0, "lease": 60}'
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        self.push()
        self.assertEqual(self.files[self.lock], fence2.LOCK_BODY)

    def test_a_live_lock_of_an_old_version_is_left_alone_by_a_push(self):
        import json
        import time
        self.push()
        held = json.dumps({"owner": "x", "machine": "m", "timestamp": time.time(), "lease": 60}).encode()
        self.files[self.lock] = held
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        self.push()
        self.assertEqual(self.files[self.lock], held, "an old push in flight keeps its lock")


class TheFenceIsWrittenBackBeforeAnyRefusal(FenceCase):
    """An old version's ``gc`` deletes the placeholder pack once the lock file is gone (bug hunt on the fixes, 2026-12-14)."""

    parts = (f"{REPO}/{fence2.LOCK_FILE}", f"{REPO}/objects/pack/{fence2.PLACEHOLDER_STEM}.pack", f"{REPO}/objects/pack/{fence2.PLACEHOLDER_STEM}.idx")

    def lose_them(self):
        self.push()
        for path in self.parts:
            del self.files[path]

    def check_back(self):
        for path in self.parts:
            self.assertIn(path, self.files)

    def test_a_push_refused_for_an_old_write_still_writes_them(self):
        self.lose_them()
        self.files[f"{REPO}/refs/heads/main"] = b"a" * 40 + b"\n"
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        self.assertNotEqual(self.push(check=False).returncode, 0)
        self.check_back()

    def test_gc_writes_them(self):
        self.lose_them()
        run_helper(["gc", f"seafile://testlib{REPO}"], self.src, self.env)
        self.check_back()

    def test_doctor_writes_them_and_says_so(self):
        self.lose_them()
        done = run_helper(["doctor", f"seafile://testlib{REPO}"], self.src, self.env, check=False)
        self.assertIn("was missing and has been written again", done.stdout)
        self.check_back()

    def test_a_lock_of_the_same_length_as_the_fence_is_not_taken_for_it(self):
        import json
        import time
        self.push()
        held = {"owner": "x", "machine": "m", "timestamp": int(time.time()), "lease": 60}
        held["machine"] = "m" * (1 + len(fence2.LOCK_BODY) - len(json.dumps(held).encode()))
        body = json.dumps(held).encode()
        self.assertEqual(len(body), len(fence2.LOCK_BODY))
        self.files[f"{REPO}/{fence2.LOCK_FILE}"] = body
        self.assertIsNone(fence2.take_lock_file(self.client, self.rid, REPO))

    def test_an_unreadable_one_is_said_as_it_is_not_as_written_again(self):
        self.push()
        self.files[f"{REPO}/{fence2.LOCK_FILE}"] = b"not json"
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        done = self.push()
        self.assertIn("cannot be read as a lock (JSONDecodeError), so it was left as it is", done.stderr)
        self.assertIn("versions 0.1 to 0.4.2 are not held off by it", done.stderr)
        self.assertNotIn("has been written again", done.stderr)


class StrayTests(FenceCase):
    def refused(self, why: str):
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        before = dict(self.files)
        done = self.push(check=False)
        self.assertNotEqual(done.returncode, 0, why)
        self.assertIn("older version of git-remote-seafile wrote into this repository", done.stderr)
        self.assertEqual(self.files, before, "nothing was written")

    def test_a_ref_file_an_old_client_wrote_stops_the_push(self):
        self.push()
        self.files[f"{REPO}/refs/heads/main"] = b"a" * 40 + b"\n"
        self.refused("ref")

    def test_a_dry_run_refuses_what_the_push_would_and_writes_nothing(self):
        self.push()
        self.files[f"{REPO}/refs/heads/main"] = b"a" * 40 + b"\n"
        commit_file(self.src, "after.txt", "new\n", "something to push", self.env)
        before = dict(self.files)
        done = run_git(["push", "--dry-run", "origin", "main"], self.src, self.env, check=False)
        self.assertNotEqual(done.returncode, 0, done.stderr)
        self.assertIn("older version of git-remote-seafile wrote into this repository", done.stderr)
        self.assertEqual(self.files, before)

    def test_an_empty_numbered_copy_of_the_heads_folder_is_clutter_and_a_filled_one_is_not(self):
        """Review of the classes C, N (W160): two first pushers at once leave ``refs/heads (1)``; every push then refused, and the advised ``upgrade`` changed nothing."""
        self.push()
        self.stub.explicit_dirs = True
        self.addCleanup(setattr, self.stub, "explicit_dirs", False)
        self.client.mkdir_p(self.rid, f"{REPO}/refs/heads (1)")
        self.assertEqual(fence2.strays(self.client, self.rid, REPO), [])
        self.files[f"{REPO}/refs/heads (1)/main"] = b"a" * 40 + b"\n"
        self.assertEqual(fence2.strays(self.client, self.rid, REPO), ["refs/heads (1)"])

    def test_a_tag_folder_stops_the_push_too(self):
        self.push()
        self.files[f"{REPO}/refs/tags/v1"] = b"a" * 40 + b"\n"
        self.refused("tag")

    def test_a_folder_an_upgrade_renamed_late_stops_the_push_unless_the_log_names_it(self):
        self.push()
        self.files[f"{REPO}/refs.pre2-1a2b/heads/main"] = b"a" * 40 + b"\n"
        self.refused("unnamed folder")

        def name_it(state):
            return repolog.State(refs=state.refs, head=state.head, object_format=state.object_format, packs=state.packs,
                                 taken_in=("refs.pre2-1a2b",))

        repolog.commit(self.client, self.rid, REPO, name_it, started_from=None)
        commit_file(self.src, "c.txt", "three\n", "third", self.env)
        self.push()


class AFolderItsParentListsIsNeverReadAsEmpty(FenceCase):
    """Upgrade review 2026-12-25, finding 5 (class D): one false "not found" made a held lock wait 0 seconds and an older version's waiting branch read as "nothing to do".  Every reader below decides
    something from "nothing there": one such answer changes nothing, and one that stays is an error."""

    def readers(self):
        """``{what is asked: (folder whose listing fails, the question)}``."""
        ticket = {"owner": "x", "holding": True, "timestamp": self.client.get_server_time(), "lease": 900, "nonce": "abc"}
        self.push()
        self.files[f"{REPO}/refs/heads/late"] = b"a" * 40 + b"\n"
        self.files[f"{REPO}/refs/heads/main (SFConflict a 2026-01-01-00-00-00)"] = b"a" * 40 + b"\n"
        self.files[f"{REPO}/{fence2.TICKET_FOLDER}/abc.json"] = json.dumps(ticket).encode()
        self.files[f"{REPO}/{fence2.LOCK_FILE}"] = json.dumps(ticket).encode()
        self.files[f"/{REPO.strip('/')}.pre-0.12/{backup.DONE_FILE}"] = b"done"
        args = self.client, self.rid, REPO
        return {
            "a held ticket": (f"{REPO}/{fence2.TICKET_FOLDER}", lambda: fence2.old_locks(*args).wait > 0),
            "a held lock file": (REPO, lambda: fence2.take_lock_file(*args)),
            "a waiting branch": (f"{REPO}/refs/heads", lambda: fence2.strays(*args)),
            "a waiting folder": (f"{REPO}/refs", lambda: fence2.strays(*args)),
            "what is copied": (f"{REPO}/refs/heads", lambda: backup.tree(*args)),
            "the copies there are": ("/", lambda: backup.copies(*args)),
            "whether a copy is complete": (f"{REPO}.pre-0.12", lambda: backup.copies(*args)),
            "a push just made": (f"{REPO}/refs/heads", lambda: bool(upgrade2._just_pushed(*args))),
            "conflict copies": (f"{REPO}/refs/heads", lambda: diagnose.find_conflict_copies(*args)),
            "copies a cleanup cannot see": (f"{REPO}/refs/heads", lambda: payload_gc_run._refs_the_helper_cannot_see(*args)),
            "the log": (f"{REPO}/log", lambda: repolog.read_head(*args)),
            "the newest entries of the log": (f"{REPO}/log/0", lambda: repolog.read_head(*args)),
            "signs of a log": (f"{REPO}/objects/pack2", lambda: repolog.signs_of_a_log(*args)),
        }

    def not_found(self, folder: str, times: int):
        real, left = self.client.list_dir_listing, [times]

        def listing(repo_id, path="/", **options):
            if "/" + path.strip("/") == folder and left[0] > 0:
                left[0] -= 1
                return None
            return real(repo_id, path, **options)
        return patch.object(self.client, "list_dir_listing", listing)

    def test_one_false_not_found_changes_no_answer_and_one_that_stays_is_an_error(self):
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        for what, (folder, ask) in self.readers().items():
            with self.subTest(what=what):
                true = ask()
                if folder != "/":          # the library's root has no parent to say it is there: the first such answer is the error
                    with self.not_found(folder, 1):
                        self.assertEqual(ask(), true)
                with self.not_found(folder, 10**6), self.assertRaisesRegex((SeafileAPIError, upgrade2.UpgradeError), "is listed and could not be read"):
                    ask()

    def test_a_folder_that_is_not_there_is_still_empty(self):
        self.assertEqual(entries_of(self.client, self.rid, "/no/such/folder"), [])
        self.assertEqual(self.client.list_dir(self.rid, "/no/such/folder"), [])

    def test_the_plain_listing_believes_no_single_not_found_either(self):
        """The lenient listing was the default, so each new caller read one false "not found" as an empty folder until someone noticed (class D)."""
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        for folder in (folder for folder, _ask in self.readers().values()):
            if folder == "/":
                continue
            plain = lambda folder=folder: sorted(e["name"] for e in self.client.list_dir(self.rid, folder, fresh=True))
            true = plain()
            with self.subTest(folder=folder, answers=1), self.not_found(folder, 1):
                self.assertEqual(plain(), true)
            with self.subTest(folder=folder, answers="all"), self.not_found(folder, 10**6), self.assertRaisesRegex(SeafileAPIError, "is listed and could not be read"):
                plain()


def _export(tag: str, into: pathlib.Path) -> bool:
    """The source of a released version, from this repository's tags; ``False`` when the tag is not here (a shallow clone)."""
    common = subprocess.run(["git", "rev-parse", "--git-common-dir"], cwd=REPO_ROOT, capture_output=True, text=True)
    if common.returncode != 0:
        return False
    git_dir = pathlib.Path(common.stdout.strip())
    git_dir = git_dir if git_dir.is_absolute() else REPO_ROOT / git_dir
    done = subprocess.run(["git", "--git-dir", str(git_dir), "archive", f"refs/tags/{tag}"], capture_output=True)
    if done.returncode != 0:
        return False
    with tarfile.open(fileobj=io.BytesIO(done.stdout)) as archive:
        archive.extractall(into)
    return True


@unittest.skipUnless(os.environ.get("GRS_OLD_CLIENTS") == "1", "set GRS_OLD_CLIENTS=1 to run released versions against a fenced repository")
class OldClientTests(unittest.TestCase):
    """Every operation of a released version fails and changes nothing in a repository that holds the fence."""

    def old_writer(self, tag: str) -> None:
        """The oldest releases read a fenced repository as empty, so only what writes is asked of them: push and gc fail and change nothing."""
        self.old_tag(tag, writes_only=True)

    def old_tag(self, tag: str, writes_only: bool = False) -> None:
        work = pathlib.Path(tempfile.mkdtemp(prefix=f"grs-old-{tag}-"))
        self.addCleanup(remove_tree, work)
        code = work / "code"
        if not _export(tag, code):
            self.fail(f"{tag} is not among this repository's tags: fetch them (git fetch --tags)")
        stub = SeafileStub().start()
        self.addCleanup(stub.stop)
        env = make_helper_env(work / "bin", stub.base_url, code)
        env["SEAFILE_TEST_LOCK_SETTLE"] = "0"
        client = SeafileClient(server_url=stub.base_url, token="e2e-token")
        rid = client.get_repo_id("testlib")
        files = stub.files.setdefault(rid, {})
        url = "seafile://testlib/repo"
        src = init_repo(work / "src", env)
        commit_file(src, "a.txt", "one\n", "one", env)
        run_git(["remote", "add", "origin", url], src, env)
        run_git(["push", "origin", "main", "main:other"], src, env)
        run_git(["clone", url, str(work / "oldclone")], work, env)
        # The real upgrade, by this version, of what the old version made.
        new_env = make_helper_env(work / "bin-new", stub.base_url, REPO_ROOT)
        run_helper(["upgrade", url, "--yes"], work, new_env)
        before = dict(files)
        tracking = run_git(["for-each-ref", "refs/remotes"], work / "oldclone", env).stdout

        if writes_only:
            commit_file(src, "z.txt", "z\n", "three", env)
            self.assertNotEqual(run_git(["push", "origin", "main"], src, env, check=False).returncode, 0, "push")
            subprocess.run([sys.executable, str(work / "bin" / "_grs_launcher.py"), "gc", url], cwd=work, env=env, capture_output=True, text=True, timeout=180)
            self.assertEqual({k: (before.get(k, b"")[:80], files.get(k, b"")[:80]) for k in set(files) | set(before) if files.get(k) != before.get(k)}, {}, "an old client changed the repository")
            return
        self.assertNotEqual(run_git(["ls-remote", url], work, env, check=False).returncode, 0, "ls-remote")
        self.assertNotEqual(run_git(["clone", url, str(work / "fresh")], work, env, check=False).returncode, 0, "a fresh clone")
        self.assertNotEqual(run_git(["fetch", "--prune", "origin"], work / "oldclone", env, check=False).returncode, 0, "fetch --prune")
        self.assertEqual(run_git(["for-each-ref", "refs/remotes"], work / "oldclone", env).stdout, tracking, "tracking branches kept")
        commit_file(src, "z.txt", "z\n", "three", env)
        self.assertNotEqual(run_git(["push", "origin", "main"], src, env, check=False).returncode, 0, "push")
        launcher = work / "bin" / "_grs_launcher.py"
        gc = subprocess.run([sys.executable, str(launcher), "gc", url], cwd=work, env=env, capture_output=True, text=True, timeout=120)
        self.assertNotEqual(gc.returncode, 0, "gc")
        if tag.startswith(("v0.7.", "v0.8.")):          # they delete the single lock file as clutter when they try to push; the ticket still stops them, and the next 0.12 push writes it again
            files.setdefault("/repo/.git-lock.json", before["/repo/.git-lock.json"])
        self.assertEqual({k: (before.get(k, b"")[:80], files.get(k, b"")[:80]) for k in set(files) | set(before) if files.get(k) != before.get(k)}, {}, "an old client changed the repository")

    def test_v0_10_23(self):
        self.old_tag("v0.10.23")

    def test_v0_9_13(self):
        self.old_tag("v0.9.13")

    def test_v0_8_0(self):
        self.old_tag("v0.8.0")

    def test_v0_4_0(self):
        self.old_writer("v0.4.0")

    def test_v0_2_1(self):
        self.old_writer("v0.2.1")

    def test_v0_1_0(self):
        self.old_writer("v0.1.0")


class AnObsoleteLockFileThatDoesNotDownloadStopsNoPush(FenceCase):
    def test_a_push_goes_on_and_says_the_file_was_left(self):
        self.push()
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        self.stub.faults["raw_404_on"] = fence2.LOCK_FILE
        done = self.push(check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("left as it is", done.stderr)

    def garbled(self, times: int):
        """The client, with its first *times* downloads of a lock answered by a proxy's sign-in page."""
        real, left = self.client.get_file_bytes, [times]

        def read(repo_id, path, *a, **k):
            if ".git-lock" in path and left[0]:
                left[0] -= 1
                return b"<html>please sign in</html>"
            return real(repo_id, path, *a, **k)

        return patch.object(self.client, "get_file_bytes", read)

    def test_a_garbled_answer_does_not_say_to_delete_a_lock(self):
        """W492: one sign-in page in the place of a lock was "cannot be read as a lock ... delete that file"."""
        self.push()
        ticket = f"{REPO}/{fence2.TICKET_FOLDER}/other.json"
        for path, judge in ((f"{REPO}/{fence2.LOCK_FILE}", fence2.old_locks), (ticket, fence2.old_locks), (f"{REPO}/{fence2.LOCK_FILE}", fence2.take_lock_file)):
            with self.subTest(path=path, judge=judge.__name__):
                self.files.pop(ticket, None)
                if path == ticket:
                    self.files[ticket] = b'{"holding": false, "timestamp": 1}'
                self.stub.listing_cache.clear()
                with self.garbled(1):
                    said = judge(self.client, self.rid, REPO)
                self.assertIn(said, (fence2.OldLocks(), False))
                with self.garbled(2), self.assertRaisesRegex(ListedButUnreadableError, "run the command again"):
                    judge(self.client, self.rid, REPO)          # the same page twice is not the file either: the folder lists another size

    def test_the_upgrade_wait_looks_again_after_one_read_that_cannot_tell(self):
        looks = [ListedButUnreadableError("x is listed but could not be read"), True]
        with patch.object(fence2, "old_locks", return_value=fence2.OldLocks()), patch.object(fence2, "take_lock_file", side_effect=looks) as take:
            said: "list[str]" = []
            upgrade2._wait_for_old_clients(self.client, self.rid, REPO, said.append, sleep=lambda _s: None)
        self.assertEqual(take.call_count, 2)
        self.assertEqual(said, ["x is listed but could not be read. Looking again (at most 15 minutes)..."])

    def test_the_upgrade_wait_says_once_what_it_waits_for_and_ends_after_a_lease(self):
        unreadable = ListedButUnreadableError("x is listed but could not be read")
        for look, first, last in ((unreadable, "x is listed but could not be read. Looking again", "x is listed but could not be read"),
                                  (None, "Waiting for an older version that is using the repository", "held the repository's lock for longer than a lease can last")):
            said: "list[str]" = []
            clock = [1000.0]
            locks = fence2.OldLocks() if look else fence2.OldLocks(wait=5.0)

            def sleep(seconds: float, clock=clock) -> None:
                clock[0] += seconds

            with self.subTest(first), patch.object(fence2, "old_locks", return_value=locks), patch.object(fence2, "take_lock_file", side_effect=look), \
                    patch.object(upgrade2.time, "monotonic", lambda clock=clock: clock[0]), self.assertRaises(upgrade2.UpgradeError) as caught:
                upgrade2._wait_for_old_clients(self.client, self.rid, REPO, said.append, sleep=sleep)
            self.assertIn(last, str(caught.exception))
            self.assertEqual([line[:len(first)] for line in said], [first])
            self.assertGreater(clock[0], 1000 + upgrade2.LEASE_CAP)

    def test_a_clock_set_forward_does_not_end_the_wait(self):
        """"An older version has held the lock for longer than a lease can last", after one look."""
        set_forward = iter([1000.0])
        with patch.object(fence2, "old_locks", side_effect=[fence2.OldLocks(wait=5.0), fence2.OldLocks()]), patch.object(fence2, "take_lock_file", return_value="t"), \
                patch.object(upgrade2.time, "time", lambda: next(set_forward, 90000.0)):
            upgrade2._wait_for_old_clients(self.client, self.rid, REPO, lambda _line: None, sleep=lambda _s: None)


if __name__ == "__main__":
    unittest.main()
