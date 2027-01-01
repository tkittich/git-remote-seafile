"""Payload mode of the snapshot tool, against the in-process Seafile stub.

Large files bypass git: they are stored on the server by SHA-256 under
``<path>/payload/objects/<xx>/<sha256>`` and the vault commit carries a
manifest.  These tests drive the real tool (``snap.main``) with the real helper
behind a PATH shim, so the vault push and the payload upload both hit the stub.

Every requirement in PAYLOAD.md names a test here, and each was checked the way
a requirement should be: by breaking the code in one line and seeing a test fail
(the review that prompted the rewrite found five requirements whose tests did
not).
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import shlex
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import unittest
import unittest.mock

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "tools"))
sys.path.insert(0, str(_ROOT / "tests"))

import seafile_snapshot as snap  # noqa: E402
from e2e_harness import REPO_ID, SeafileStub, make_helper_env  # noqa: E402
from git_remote_seafile.client import SeafileAPIError  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402
from git_remote_seafile.repolog import LogError, OutcomeUnknown  # noqa: E402

try:
    from _helpers import remove_tree, requires_non_ascii_names  # noqa: E402
except ImportError:  # run as ``python -m unittest tests.<module>``
    from tests._helpers import remove_tree, requires_non_ascii_names  # noqa: E402

DAY = 86400
OLD_NS = 1_600_000_000_123_456_789  # September 2020, not a whole second


def _git(cwd: pathlib.Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True
    )
    return proc.stdout


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _good_entry(**over):
    entry = {"path": "a/b.bin", "size": 3, "mode": "100644", "mtime_ns": 1, "sha256": "0" * 64}
    entry.update(over)
    return entry


def _one_upload_at_a_time():
    """For a test whose fault must meet the uploads in order: the search has no room above one."""
    return unittest.mock.patch.object(snap.climb, "_UPLOAD_MAX_JOBS", 1)


class _PayloadFixture(unittest.TestCase):
    """Stub server, a small source tree and the helpers; holds no tests."""

    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls._tmp = tempfile.TemporaryDirectory(prefix="grs-payload-")
        cls.work = pathlib.Path(cls._tmp.name)
        cls.env = make_helper_env(cls.work / "bin", cls.stub.base_url, _ROOT)

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()
        cls._tmp.cleanup()

    def setUp(self):
        self.stub.reset()
        waits = unittest.mock.patch.object(snap.payload_restore, "_DOWNLOAD_WAITS", (0.0, 0.0, 0.0))     # no real pauses
        waits.start()
        self.addCleanup(waits.stop)
        self.case = pathlib.Path(tempfile.mkdtemp(prefix="case-", dir=self.work))
        self.addCleanup(remove_tree, self.case)
        self.src = self.case / "src"
        self.vault = self.case / "vault"
        (self.src / "sub").mkdir(parents=True)
        (self.src / ".gitignore").write_bytes(b"*.bin\n")
        (self.src / "small.txt").write_bytes(b"small\n")
        self.big1 = os.urandom(5000)
        self.big2 = os.urandom(7000)
        (self.src / "big1.bin").write_bytes(self.big1)  # ignored by git, payload by size
        (self.src / "sub" / "big2.bin").write_bytes(self.big2)
        _git(self.src, "init", "-q", "-b", "main", ".")
        _git(self.src, "config", "user.email", "dev@example.com")
        _git(self.src, "config", "user.name", "Dev")
        _git(self.src, "add", ".gitignore", "small.txt")
        _git(self.src, "commit", "-qm", "init")
        self.remote = "seafile://testlib/pvault"
        self.base = "/pvault/payload"
        self.objects = "/pvault/payload2"          # one folder per fan-out prefix; a name carries the hash, the start number and a random part

    # -- the vault's refs, kept in the repository's log ----------------------------
    def _log(self, change):
        from git_remote_seafile import repolog
        from git_remote_seafile.client import SeafileClient

        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        return repolog.commit(client, client.get_repo_id("testlib"), self.base[: -len("/payload")], change, started_from=None)

    def remote_ref(self, name: str) -> str:
        from git_remote_seafile import repolog
        from git_remote_seafile.client import SeafileClient

        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        head = repolog.read_head(client, client.get_repo_id("testlib"), self.base[: -len("/payload")])
        return head.state.refs[name]

    def set_ref(self, name: str, sha: str) -> None:
        def change(state):
            state.refs[name] = sha
            return state
        self._log(change)

    def set_seen(self, tips: "dict[str, str]") -> None:
        """What the last cleanup saw, as the head records it."""
        from git_remote_seafile import lists2, repolog
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        listed = lists2.write_seen(client, client.get_repo_id("testlib"), self.base[: -len("/payload")], self.head().top + 1, dict(tips))
        self._log(lambda state: repolog.State(**{**state.__dict__, "seen": listed}))

    def seen_tips(self) -> "dict[str, str]":
        from git_remote_seafile import lists2
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        return lists2.read_seen(client, client.get_repo_id("testlib"), self.base[: -len("/payload")], self.head().state.seen)

    def drop_ref(self, name: str) -> None:
        def change(state):
            state.refs.pop(name)
            return state
        self._log(change)

    # -- helpers --------------------------------------------------------------
    def run_tool(self, *argv: object) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with unittest.mock.patch.dict(os.environ, self.env), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = snap.main([str(a) for a in argv])
        return rc, out.getvalue(), err.getvalue()

    def snapshot(self, *extra: object) -> tuple[int, str, str]:
        return self.run_tool(
            self.src, "--vault", self.vault, "--remote", self.remote,
            "--payload-min-size", "1000", *extra,
        )

    def restore(self, name: str, *extra: object) -> tuple[int, str, str, pathlib.Path]:
        into = self.case / name
        rc, out, err = self.run_tool("restore", "--remote", self.remote, "--into", into, *extra)
        return rc, out, err, into

    def gc(self, *extra: object) -> tuple[int, str, str]:
        if "--payload-delete" in extra and "--vault" not in extra:
            extra = (*extra, "--vault", self.empty_vault())         # the history is then the remote's alone
        return self.run_tool("payload", "gc", "--remote", self.remote, *extra)

    def empty_vault(self) -> pathlib.Path:
        path = self.case / "empty-vault"
        if not (path / ".git").exists():
            subprocess.run(["git", "init", "-q", str(path)], check=True, capture_output=True)
        return path

    def server_files(self) -> dict[str, bytes]:
        return dict(self.stub.files.get(REPO_ID, {}))

    def object_key(self, data: bytes) -> str:
        sha = _sha(data)
        found = [k for k in self.server_files() if k.startswith(f"{self.objects}/{sha[:2]}/{sha}-")]
        return found[0] if found else f"{self.objects}/{sha[:2]}/{sha}-0-00000000"

    def object_count(self) -> int:
        return sum(1 for k in self.server_files() if k.startswith(self.objects + "/"))

    def stored_names(self) -> list[str]:
        return [k.rsplit("/", 1)[-1] for k in self.server_files() if k.startswith(self.objects + "/")]

    def age_cache_entries(self, seconds: float) -> None:
        """Age every hash-cache entry past the racy window, as time does.

        Handles both on-disk shapes: the machine-stamped wrapper (0.9.13+)
        and the flat map older tools wrote.
        """
        cache_path = self.vault / ".git" / "payload-cache.json"
        cache = json.loads(cache_path.read_text())
        entries = cache["entries"] if "entries" in cache else cache
        for entry in entries.values():
            entry["at"] -= seconds * 1_000_000_000
        cache_path.write_text(json.dumps(cache))

    def _marked_orphan(self):
        """An orphan a cleanup run has taken out of use (its entry is in the log, the file is still there); returns its key."""
        self.assertEqual(self.snapshot()[0], 0)
        orphan = self.orphan()
        rc, out, err = self.gc("--payload-delete")
        self.assertEqual(rc, 0, out + err)
        return orphan

    def head(self):
        from git_remote_seafile import repolog
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        return repolog.read_head(client, client.get_repo_id("testlib"), self.base[: -len("/payload")])

    def forget(self, days: float | None = None):
        """What `gc` does to retired lists: forget those old enough (as of *days* from now), delete what they listed."""
        from git_remote_seafile import gc2
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        report = gc2.Report()
        gc2.forget(client, client.get_repo_id("testlib"), self.base[: -len("/payload")], report,
                   now=None if days is None else time.time() + days * DAY)
        return report

    def age_objects(self, days: float = 30) -> None:
        self._age(f"{self.objects}/", days)

    def _age(self, prefix: str, days: float) -> None:
        for key in self.stub.files[REPO_ID]:
            if key.startswith(prefix):
                self.stub.mtimes[(REPO_ID, key)] = int(time.time() - days * DAY)

    def aside(self, key: str) -> "list[str]":
        """``[key]`` when a cleanup has taken the object out of use (a retired *removed* list names it), else ``[]``."""
        from git_remote_seafile import lists2
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        rid, repo = client.get_repo_id("testlib"), self.base[: -len("/payload")]
        leaf = key.rsplit("/", 1)[-1]
        for item in self.head().state.retired:
            if item.kind == "removed" and any(n.rsplit("/", 1)[-1] == leaf for n in lists2.read_list(client, rid, repo, item.name, item.sha256)):
                return [key]
        return []

    def orphan(self, content: bytes = b"orphaned object") -> str:
        """An object the repository's index lists and no snapshot names: what a cleanup takes out of use."""
        from git_remote_seafile import payload2, repolog
        from git_remote_seafile.client import SeafileClient

        sha = _sha(content)
        name = f"{sha}-0-0badc0de"
        key = f"{self.objects}/{sha[:2]}/{name}"
        self.stub.files.setdefault(REPO_ID, {})[key] = content
        self.stub.mtimes[(REPO_ID, key)] = int(time.time() - 30 * DAY)
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        rid, repo = client.get_repo_id("testlib"), self.base[: -len("/payload")]
        listed = payload2.write_index(client, rid, repo, 0, [name])

        def change(state):
            state = state or repolog.State()          # a repository with no log yet: another machine's object starts it
            return repolog.State(**{**state.__dict__, "indexes": state.indexes + (listed,)})
        self._log(change)
        return key

    # -- change detection (R4, R6, D6) --------------------------------------------
    def _tiles(self):
        a, b, c = (os.urandom(4000) for _ in range(3))
        for name, data in (("tile_1.bin", a), ("tile_2.bin", b), ("tile_3.bin", c)):
            path = self.src / name
            path.write_bytes(data)
            os.utime(path, ns=(OLD_NS, OLD_NS))
        return a, b, c

    # -- payload mode is on by default ------------------------------------------
    def bare(self, *extra: object, vault: pathlib.Path | None = None,
             remote: str | None = None) -> tuple[int, str, str]:
        """A run with no payload flag at all, the auto thresholds scaled to the fixture."""
        with unittest.mock.patch.object(snap.payload_upload, "_AUTO_UPPER", 8000), \
                unittest.mock.patch.object(snap.payload_upload, "_AUTO_LOWER", 2000):
            return self.run_tool(self.src, "--vault", vault or self.vault,
                                 "--remote", remote or self.remote, *extra)

    def _existing_vault_without_payload(self) -> None:
        """A vault with an earlier snapshot taken before payload mode was the default."""
        with unittest.mock.patch.object(snap.payload_upload, "_AUTO_UPPER", 8000), \
                unittest.mock.patch.object(snap.payload_upload, "_AUTO_LOWER", 2000):
            rc, out, err = self.run_tool(self.src, "--vault", self.vault, "--no-push")
        self.assertEqual(rc, 0, out + err)
        (self.src / "small.txt").write_bytes(b"changed\n")      # a new snapshot is due

    def _existing_vault_without_payload_other(self) -> None:
        other = self.case / "other-vault"
        with unittest.mock.patch.object(snap.payload_upload, "_AUTO_UPPER", 8000), \
                unittest.mock.patch.object(snap.payload_upload, "_AUTO_LOWER", 2000):
            self.assertEqual(
                self.run_tool(self.src, "--vault", other, "--no-push")[0], 0)
            (self.src / "small.txt").write_bytes(b"other\n")
            rc, out, err = self.run_tool(
                self.src, "--vault", other, "--remote", "seafile://testlib/pvault2",
                "--payload-min-size", "auto")
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("Notice: payload mode", out)    # the user asked for it

    # -- views (D10) ------------------------------------------------------------
    # -- clock domain of the racy rule, long paths, the periodic report ----------
    def _cache_case(self, *, behind_ns: int):
        """One 1 MiB candidate, hashed once, with an mtime ``behind_ns`` before 'now'."""
        path = self.case / "racy-unit.bin"
        path.write_bytes(b"x" * 1024)
        now = time.time_ns()
        mtime = now - behind_ns
        stale = {"size": 1024, "mtime_ns": mtime, "ino": 7, "sha256": "a" * 64, "at": now}
        return path, {"racy-unit.bin": (1024, mtime, "100644", 7)}, stale


class PayloadBasicsTests(_PayloadFixture):
    """Landing by hash, restore, naming, change detection."""


    # -- the basics (R1, R4, R5, R8, R10) ---------------------------------------
    @requires_non_ascii_names
    def test_a_small_file_beside_a_payload_file_of_the_other_unicode_form_is_kept(self):
        """Review 06cc623 (gemini E1): payload files were kept out of git by their NFC
        form.  Where the disk keeps both forms apart (NTFS, ext4), a small NFD
        ``cafe\\u0301.txt`` beside a payload-sized NFC ``caf\\u00e9.txt`` was dropped
        from git too, and from the manifest: gone from the restore, exit 0."""
        nfc, nfd = "café.txt", "café.txt"
        (self.src / nfc).write_bytes(os.urandom(6000))
        (self.src / nfd).write_bytes(b"precious small file\n")
        names = set(os.listdir(self.src))
        if not {nfc, nfd} <= names:
            self.skipTest("this filesystem keeps one Unicode form of a name")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        rc, out, err, into = self.restore("unicode")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((into / nfd).read_bytes(), b"precious small file\n")
        self.assertEqual((into / nfc).read_bytes(), (self.src / nfc).read_bytes())

    def test_payload_bypasses_git_and_lands_by_hash(self):
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("payload: 2 file(s)", out)
        files = self.server_files()
        self.assertEqual(files[self.object_key(self.big1)], self.big1)
        self.assertEqual(files[self.object_key(self.big2)], self.big2)
        self.assertEqual(self.object_count(), 2)
        self.assertFalse(any(".part-" in k for k in files), "a temporary name was left behind")
        tree = _git(self.vault, "ls-tree", "-r", "--name-only", "snapshot")
        self.assertIn("small.txt", tree)
        self.assertIn(".seafile-payload/manifest.json", tree)
        self.assertNotIn("big1.bin", tree)
        manifest = json.loads(_git(self.vault, "show", "snapshot:.seafile-payload/manifest.json"))
        by_path = {f["path"]: f for f in manifest["files"]}
        self.assertEqual(by_path["big1.bin"]["sha256"], _sha(self.big1))
        self.assertEqual(manifest["format"], 2)

    def test_restore_downloads_and_verifies_the_payload(self):
        self.assertEqual(self.snapshot()[0], 0)
        rc, out, err, into = self.restore("restored")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("payload verified: 2 file(s)", out)
        self.assertEqual((into / "big1.bin").read_bytes(), self.big1)
        self.assertEqual((into / "sub" / "big2.bin").read_bytes(), self.big2)
        self.assertEqual((into / "small.txt").read_bytes(), b"small\n")
        self.assertEqual(list(into.rglob("*.part")), [])

    def test_restore_accepts_wrong_recorded_size_when_sha256_matches(self):
        """W672: an earlier manifest with a wrong recorded size still restores when the object's SHA-256 matches."""
        import subprocess
        self.assertEqual(self.snapshot()[0], 0)
        manifest = json.loads(_git(self.vault, "show", "snapshot:.seafile-payload/manifest.json"))
        for recorded_size, label in ((len(self.big1) - 10, "smaller"), (len(self.big1) + 10, "larger")):
            with self.subTest(label=label):
                edited = json.loads(json.dumps(manifest))
                for entry in edited["files"]:
                    if entry["path"] == "big1.bin":
                        entry["size"] = recorded_size
                blob = subprocess.check_output(
                    ["git", "-C", str(self.vault), "hash-object", "-w", "--stdin"],
                    input=json.dumps(edited).encode("utf-8"),
                    text=False,
                ).decode("ascii").strip()
                _git(self.vault, "update-index", "--cacheinfo", f"100644,{blob},.seafile-payload/manifest.json")
                tree = _git(self.vault, "write-tree").strip()
                parent = _git(self.vault, "rev-parse", "snapshot").strip()
                commit = _git(self.vault, "-c", "user.name=t", "-c", "user.email=t@t.invalid",
                              "commit-tree", tree, "-p", parent, "-m", f"w672-{label}").strip()
                _git(self.vault, "update-ref", "refs/heads/snapshot", commit)
                with unittest.mock.patch.dict(os.environ, self.env):
                    snap.gitrun.git(self.vault / ".git", self.src, ["push", self.remote, "snapshot"], cwd=self.src)
                rc, out, err, into = self.restore(f"restored-{label}")
                self.assertEqual(rc, 0, out + err)
                self.assertEqual((into / "big1.bin").read_bytes(), self.big1)
                self.assertIn("recorded size in snapshot", out + err)

    def test_an_unchanged_tree_uploads_nothing_and_commits_nothing(self):
        self.assertEqual(self.snapshot()[0], 0)
        before = self.server_files()
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("no changes since the last snapshot", out)
        self.assertIn("uploaded 0 object(s)", out)
        self.assertEqual(self.server_files(), before)

    def test_a_run_on_another_payload_rule_than_the_last_snapshot_warns(self):
        """Review 06cc623 (gemini D4): two established vaults sharing a remote on different
        thresholds move the files between them in and out of git on alternate runs, and
        only a vault with no setting was refused.  A run whose rule differs from the
        last snapshot's says so; the next run on the same rule is quiet."""
        self.assertEqual(self.snapshot()[0], 0)                      # 1000 bytes
        rc, out, err = self.run_tool(
            self.src, "--vault", self.vault, "--remote", self.remote, "--payload-min-size", "6000")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("used a different payload rule (--payload-min-size 1000)", err)
        self.assertIn("than this run (--payload-min-size 6000)", err)
        rc, out, err = self.run_tool(
            self.src, "--vault", self.vault, "--remote", self.remote, "--payload-min-size", "6000")
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("different payload rule", err)

    def test_a_payload_file_whose_only_change_is_its_mtime_is_hashed_again_and_commits(self):
        """R4's second clause.  Review 06cc623 (gemini E3b): R4's named test above
        survived dropping the mtime from the hash cache's key, since it never
        touches a file.  A change time would catch a touch on its own (``utime`` moves
        it), so this runs where there is none: the mtime alone must.  Both mtimes are
        hours old, past every racy window."""
        import unittest.mock

        target = self.src / "big1.bin"
        hours_ago = time.time_ns() - 3 * 3600 * 1_000_000_000
        os.utime(target, ns=(hours_ago, hours_ago))
        no_ctime = unittest.mock.patch.object(snap.payload_guards, "change_time_ns", lambda path, st: None)
        with no_ctime:
            self.assertEqual(self.snapshot()[0], 0)
        before = self.server_files()
        later = hours_ago + 3600 * 1_000_000_000
        os.utime(target, ns=(later, later))
        with no_ctime:
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("no changes since the last snapshot", out)
        self.assertGreaterEqual(out.count("hashing ["), 1, out)
        self.assertIn("uploaded 0 object(s)", out)
        added = self.server_files().keys() - before.keys()
        self.assertEqual([k for k in added if k.startswith(self.objects + "/")], [],
                         "an object was uploaded for a file whose bytes did not change")

    def test_a_same_size_edit_is_a_new_object_and_the_old_one_stays(self):
        self.assertEqual(self.snapshot()[0], 0)
        edited = bytes(b ^ 0xFF for b in self.big1)
        (self.src / "big1.bin").write_bytes(edited)
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        files = self.server_files()
        self.assertEqual(files[self.object_key(edited)], edited)
        self.assertEqual(files[self.object_key(self.big1)], self.big1)

    def test_an_older_snapshot_restores_the_older_bytes(self):
        self.assertEqual(self.snapshot()[0], 0)
        (self.src / "big1.bin").write_bytes(os.urandom(6000))
        self.assertEqual(self.snapshot()[0], 0)
        rc, out, err, into = self.restore("old", "--ref", "snapshot~1")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((into / "big1.bin").read_bytes(), self.big1)

    def test_a_rename_uploads_nothing(self):
        self.assertEqual(self.snapshot()[0], 0)
        (self.src / "big1.bin").rename(self.src / "renamed.bin")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("uploaded 0 object(s)", out)
        self.assertEqual(self.object_count(), 2)
        rc, out, err, into = self.restore("renamed")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((into / "renamed.bin").read_bytes(), self.big1)
        self.assertFalse((into / "big1.bin").exists())

    def test_duplicate_content_is_one_object(self):
        (self.src / "copy.bin").write_bytes(self.big1)
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("payload: 3 file(s)", out)
        self.assertIn("uploaded 2 object(s)", out)
        rc, out, err, into = self.restore("dup")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((into / "copy.bin").read_bytes(), self.big1)

    def test_a_file_removed_from_the_source_keeps_its_object(self):
        self.assertEqual(self.snapshot()[0], 0)
        (self.src / "sub" / "big2.bin").unlink()
        self.assertEqual(self.snapshot()[0], 0)
        self.assertIn(self.object_key(self.big2), self.server_files())

    def test_an_object_every_copy_of_which_is_wrong_is_read_twice_not_four_times(self):
        """Round 11b, Opus B6: all copies hashed wrong and the loop asked all of them again, three more times and with no wait.  Twice since W752: one wrong download proves nothing."""
        self.assertEqual(self.snapshot()[0], 0)
        self.stub.files[REPO_ID][self.object_key(self.big1)] = bytes(len(self.big1))
        calls = []
        real = snap.payload_restore.payload_upload._sha256_file

        def counted(path):
            calls.append(path.name)
            return real(path)

        with unittest.mock.patch.object(snap.payload_restore.payload_upload, "_sha256_file", counted):
            rc, out, err, into = self.restore("bad-once")
        self.assertNotEqual(rc, 0)
        bad = [name for name in calls if _sha(self.big1) in name]
        self.assertEqual(len(bad), 2, calls)

    def test_corrupt_payload_fails_the_restore_and_leaves_nothing_behind(self):
        self.assertEqual(self.snapshot()[0], 0)
        self.stub.files[REPO_ID][self.object_key(self.big1)] = bytes(len(self.big1))
        rc, out, err, into = self.restore("bad")
        self.assertNotEqual(rc, 0)
        self.assertIn("SHA-256 does not match the manifest", out + err)
        self.assertFalse((into / "big1.bin").exists())
        self.assertEqual(list(into.rglob("*.part")), [])
        # The other file was still restored and verified.
        self.assertEqual((into / "sub" / "big2.bin").read_bytes(), self.big2)

    def test_a_missing_object_names_the_file_and_the_rest_restores(self):
        self.assertEqual(self.snapshot()[0], 0)
        del self.stub.files[REPO_ID][self.object_key(self.big2)]
        rc, out, err, into = self.restore("gone")
        self.assertNotEqual(rc, 0)
        self.assertIn("sub/big2.bin", out + err)
        self.assertIn("not found", out + err)
        self.assertEqual((into / "big1.bin").read_bytes(), self.big1)

    def test_a_fresh_vault_on_another_machine_follows_the_default(self):
        self.assertEqual(self.bare()[0], 0)
        # Payload mode is on by default, so a vault that remembered nothing -- a
        # fresh one on another machine -- carries on in payload mode rather than
        # staging the large files into git.
        rc, out, err = self.bare(vault=self.case / "fresh-vault")
        self.assertEqual(rc, 0, out + err)
        tree = _git(self.case / "fresh-vault", "ls-tree", "-r", "--name-only", "snapshot")
        self.assertNotIn("big1.bin", tree)
        self.assertIn(".seafile-payload/manifest.json", tree)

    def test_a_vault_that_used_payload_still_refuses_when_it_cannot_stay_in_it(self):
        self.assertEqual(self.snapshot()[0], 0)
        _git(self.vault, "config", "--unset", "snapshot.payload")
        # --no-push cannot use payload mode, so the default quietly stays off -- and
        # that must not stage the large files of a payload vault into git.
        rc, out, err = self.run_tool(self.src, "--vault", self.vault, "--no-push")
        self.assertNotEqual(rc, 0)
        self.assertIn("payload mode", out + err)

    def test_dry_run_reads_the_server_and_changes_nothing(self):
        rc, out, err = self.snapshot("--dry-run")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("to upload 2 object(s)", out)
        self.assertEqual(self.server_files(), {})
        self.assertFalse((self.vault / ".git" / "payload-cache.json").exists())

    # -- the object is what its name says (R2, R6) ------------------------------
    def test_an_object_is_never_stored_under_a_name_that_is_not_its_hash(self):
        original = SeafileClient.upload_file
        target = self.src / "big1.bin"
        stat = target.stat()
        altered = bytes(b ^ 0x55 for b in self.big1)
        state = {"done": False}

        def edit_in_place_then_upload(client, rid, parent, name, content, *a, **kw):
            # A same-size write that leaves the mtime exactly as it was: the case a
            # size-and-mtime comparison cannot see.
            if not state["done"] and name.startswith(_sha(self.big1)):
                state["done"] = True
                target.write_bytes(altered)
                os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            return original(client, rid, parent, name, content, *a, **kw)

        with unittest.mock.patch.object(SeafileClient, "upload_file", edit_in_place_then_upload):
            with _one_upload_at_a_time():
                rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0)
        self.assertIn("changed while it was being uploaded", out + err)
        files = self.server_files()
        self.assertNotIn(self.object_key(self.big1), files, "poisoned object left under the hash")
        self.assertFalse(any(".part-" in k for k in files), "temporary object left behind")

        # The file goes back to its original bytes; the next run must succeed and
        # a later snapshot of the genuine bytes must restore.
        target.write_bytes(self.big1)
        os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        rc, out, err, into = self.restore("healed")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((into / "big1.bin").read_bytes(), self.big1)

    def test_a_file_that_changes_between_hash_and_upload_is_refused(self):
        with unittest.mock.patch.object(snap.payload_upload, "_unchanged", return_value=False):
            rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0)
        self.assertIn("changed since it was hashed", out + err)
        self.assertEqual(self.object_count(), 0)

    def test_the_stat_check_itself_notices_a_size_or_a_time_that_moved(self):
        """AA15: the test above patches ``_unchanged`` to False, so the mutation
        ``_unchanged -> True`` survived it.  Here the real check runs against a file whose
        size, then only its mtime, moves after hashing."""
        target = self.src / "big1.bin"
        original = target.stat()
        real = snap._unchanged
        for how in ("size", "mtime"):
            with self.subTest(how=how):
                target.write_bytes(self.big1)
                os.utime(target, ns=(original.st_atime_ns, original.st_mtime_ns))
                moved = []

                def check(source, rel, size, mtime_ns, moved=moved, how=how):
                    if rel == "big1.bin" and not moved:
                        moved.append(True)
                        if how == "size":
                            with open(target, "ab") as fh:
                                fh.write(b"x")
                            os.utime(target, ns=(original.st_atime_ns, original.st_mtime_ns))
                        else:
                            os.utime(target, ns=(original.st_atime_ns,
                                                 original.st_mtime_ns + 4_000_000_000))
                    return real(source, rel, size, mtime_ns)

                with unittest.mock.patch.object(snap.payload_upload, "_unchanged", check):
                    rc, out, err = self.snapshot()
                self.assertNotEqual(rc, 0, out + err)
                self.assertIn("changed since it was hashed", out + err)
                self.assertNotIn(self.object_key(self.big1), self.server_files())

    def test_a_pre_push_check_that_cannot_list_its_commits_refuses_the_push(self):
        """``rev-list`` failing (a remote tip the vault does not hold, a damaged
        object) used to read as "no commits to check", and the push went ahead
        unverified: the guard against naming a lost object failed open."""
        self.assertEqual(self.snapshot()[0], 0)
        tip = _git(self.vault, "rev-parse", "snapshot").strip()
        with self.assertRaises(snap.SnapshotError) as ctx:
            snap.verify_payload_before_push(
                self.vault / ".git", self.src, self.remote, "0123456789" * 4, tip, None
            )
        self.assertIn("could not list the commits", str(ctx.exception))
        self.assertIn("refusing to push", str(ctx.exception))

    def test_bytes_that_differ_from_the_hash_are_never_named_after_it(self):
        """The digest of what is sent is the guard that cannot be fooled: a file
        rewritten in place with its size and mtime restored (a memory-mapped
        writer on Windows) passes every stat check.  Here the stat check is
        blinded and the bytes swapped between hashing and upload; only the
        hashing reader can notice, and the object must not land under the old
        content's name (the mutation ``clean = True`` fails this test)."""
        target = self.src / "big1.bin"
        original = target.stat()
        swapped = []

        def blind_stat_check(source, rel, size, mtime_ns):
            if rel == "big1.bin" and not swapped:
                swapped.append(True)
                target.write_bytes(os.urandom(len(self.big1)))
                os.utime(target, ns=(original.st_atime_ns, original.st_mtime_ns))
            return True

        with unittest.mock.patch.object(snap.payload_upload, "_unchanged", blind_stat_check):
            rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("changed while it was being uploaded", out + err)
        self.assertNotIn(self.object_key(self.big1), self.server_files())
        self.assertEqual(
            [n for n in self.stored_names() if ".part-" in n], [], "the temporary copy is removed"
        )

    def test_every_object_named_is_rechecked_just_before_the_push(self):
        # An object that was on the server when the run listed it, and gone by
        # the time of the push (a retention run on another machine), must be
        # put back.  The assertion that pins the *pre*-push half of R2: at the
        # moment push_snapshot runs, the object is already present again -- a
        # run that only repaired *after* the ref landed (the post-push check
        # prints the same "re-uploading" words) would fail here.
        self.assertEqual(self.snapshot()[0], 0)
        (self.src / "big1.bin").write_bytes(os.urandom(6000))
        real = snap.auto_incremental_repack
        real_push = snap.push_snapshot
        gone = {}
        seen_at_push = {}

        def delete_an_object_first(*a, **kw):
            # Called right after the commit and right before the push.
            victim = next(k for k in self.server_files() if k.startswith(self.objects)
                          and k != self.object_key(self.big1))
            gone["key"] = victim
            del self.stub.files[REPO_ID][victim]
            return real(*a, **kw)

        def push_only_after_repair(*a, **kw):
            # A copy is never put back under a name that was deleted (a late delete could take it): a new name, the same object.
            stem = gone["key"].rsplit("/", 1)[-1].split("-")[0]
            seen_at_push["present"] = any(k.rsplit("/", 1)[-1].startswith(stem + "-") for k in self.server_files())
            return real_push(*a, **kw)

        with unittest.mock.patch.object(snap.profile, "auto_incremental_repack", delete_an_object_first), \
                unittest.mock.patch.object(snap.remote_ops, "push_snapshot", push_only_after_repair):
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertTrue(seen_at_push.get("present"),
                        "the object was still missing when the ref was pushed")
        self.assertIn("re-uploading", out)
        self.assertNotIn(gone["key"], self.server_files())

    def test_the_look_after_the_push_covers_the_older_snapshots_it_carried(self):
        """P42: only the newest snapshot's objects were looked for, so one lost
        from an earlier, un-pushed snapshot during the push went unsaid."""
        self.assertEqual(self.snapshot()[0], 0)
        earlier = os.urandom(6000)
        (self.src / "big1.bin").write_bytes(earlier)
        with unittest.mock.patch.object(
            snap.remote_ops, "push_snapshot", side_effect=snap.common.SnapshotError("the network went away")
        ):
            self.assertNotEqual(self.snapshot()[0], 0)
        (self.src / "big1.bin").write_bytes(os.urandom(6000))
        real_push = snap.remote_ops.push_snapshot

        def push_then_lose_the_earlier_object(*a, **kw):
            result = real_push(*a, **kw)
            del self.stub.files[REPO_ID][self.object_key(earlier)]
            return result

        with unittest.mock.patch.object(snap.remote_ops, "push_snapshot", push_then_lose_the_earlier_object):
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 1, out + err)
        self.assertIn("belong only to an earlier snapshot in this push", err)
        self.assertIn("big1.bin", err)

    def test_a_post_push_verify_failure_still_remembers_the_settings(self):
        """The push landed; a check *behind* it must not un-remember the run.

        verify_payload_after_push used to raise past the remember block, so
        the vault forgot the payload setting it had just used and the next
        bare scheduled run was refused by R10's guard -- wedging the job until
        a human re-typed the flag (REVIEW.deepseek D5).  Now: the settings are
        remembered, a Warning says what could not be re-verified, exit 1.
        """
        self.assertEqual(self.snapshot()[0], 0)
        (self.src / "big1.bin").write_bytes(os.urandom(6000))
        with unittest.mock.patch.object(
            snap.payload_upload, "verify_payload_after_push",
            side_effect=snap.SnapshotError(
                "the snapshot was pushed, but 1 payload object(s) it names are missing"
            ),
        ):
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 1, out + err)
        self.assertIn("Warning:", out + err)
        self.assertIn("re-verified", out + err)
        # The vault remembers what this run used, so the next bare run works.
        remembered = subprocess.run(
            ["git", "-C", str(self.vault), "config", "--local", "--get", "snapshot.payload"],
            capture_output=True, text=True,
        ).stdout.strip()
        self.assertTrue(remembered, "snapshot.payload was not remembered")
        # And the next bare run goes through instead of being refused.
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)

    def test_an_unpushed_snapshot_whose_object_vanished_blocks_the_next_push(self):
        self.assertEqual(self.snapshot()[0], 0)
        s2 = os.urandom(6000)
        (self.src / "big1.bin").write_bytes(s2)
        with unittest.mock.patch.object(snap.remote_ops, "push_snapshot", side_effect=snap.SnapshotError("net down")):
            rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0)
        # S2's object is lost, and the file moves on again before the retry.
        del self.stub.files[REPO_ID][self.object_key(s2)]
        (self.src / "big1.bin").write_bytes(os.urandom(6100))
        rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0)
        self.assertIn("missing from the server", out + err)
        # 0.12 (design 3.4): an old gap must not stop every later backup. The push goes on and the entry records the hash as lost;
        # the run ends in an error that names it.
        self.assertIn(_sha(s2), self.head().state.lost)

    def test_renumbered_same_size_same_mtime_files_are_not_given_their_predecessors_hash(self):
        (self.src / "big1.bin").unlink()
        (self.src / "sub" / "big2.bin").unlink()
        a, b, c = self._tiles()
        self.assertEqual(self.snapshot()[0], 0)
        # delete tile_1, tile_2 -> tile_1, tile_3 -> tile_2: a rename keeps size and mtime
        (self.src / "tile_1.bin").unlink()
        (self.src / "tile_2.bin").rename(self.src / "tile_1.bin")
        (self.src / "tile_3.bin").rename(self.src / "tile_2.bin")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        rc, out, err, into = self.restore("tiles")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((into / "tile_1.bin").read_bytes(), b)
        self.assertEqual((into / "tile_2.bin").read_bytes(), c)

    def test_an_old_unchanged_file_is_not_rehashed(self):
        (self.src / "big1.bin").unlink()
        (self.src / "sub" / "big2.bin").unlink()
        self._tiles()
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(out.count("hashing ["), 3)
        # A cache entry is trusted only when the file is older than the moment it
        # was hashed by the racy window; age the entry, as the passage of time does.
        self.age_cache_entries(10)
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(out.count("hashing ["), 0, out)

    def test_a_failed_upload_keeps_the_hashes_so_the_next_run_does_not_start_over(self):
        (self.src / "big1.bin").unlink()
        (self.src / "sub" / "big2.bin").unlink()
        self._tiles()
        self.stub.faults["upload"] = 500
        with _one_upload_at_a_time():
            rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0)
        self.assertEqual(out.count("hashing ["), 3)
        cache_path = self.vault / ".git" / "payload-cache.json"
        self.assertTrue(cache_path.exists(), "the hashes were thrown away with the failed run")
        cache = json.loads(cache_path.read_text())
        self.assertEqual(len(cache["entries"]), 3)
        self.assertIn("machine", cache, "the cache records which machine wrote it")
        self.age_cache_entries(10)  # age them past the racy window, as time does
        del self.stub.faults["upload"]
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(out.count("hashing ["), 0, out)

    def test_a_dry_run_still_writes_no_cache_even_when_it_fails(self):
        with unittest.mock.patch.object(snap.payload_cli, "publish_payload", side_effect=snap.SnapshotError("x")):
            rc, out, err = self.snapshot("--dry-run")
        self.assertNotEqual(rc, 0)
        self.assertFalse((self.vault / ".git" / "payload-cache.json").exists())

    def test_a_long_upload_prints_how_much_is_left(self):
        for name in ("p1.bin", "p2.bin", "p3.bin"):
            (self.src / name).write_bytes(os.urandom(3000))
        with unittest.mock.patch.object(snap.payload_upload, "_PULSE_SECONDS", 0.0):
            with _one_upload_at_a_time():
                rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertRegex(out, r"progress: [\d.]+ \w+ of [\d.]+ \w+ uploaded \(\d+%\), \d+ MiB/s")
        self.assertIn("left", out)

    def test_the_progress_line_survives_a_zero_elapsed_time(self):
        self.assertIn("0 MiB/s", snap._progress_line(0, 100, 0.0))
        line = snap._progress_line(50 * 1048576, 100 * 1048576, 10.0)
        self.assertIn("(50%)", line)
        self.assertIn("5 MiB/s", line)
        self.assertIn("about 10.0s left", line)

    def test_one_changed_file_does_not_stop_the_other_uploads(self):
        for name in ("live.bin", "other1.bin", "other2.bin"):
            (self.src / name).write_bytes(os.urandom(3000))
        real = snap._unchanged

        def live_file_changed(source, rel, size, mtime_ns):
            return False if rel == "live.bin" else real(source, rel, size, mtime_ns)

        with unittest.mock.patch.object(snap.payload_upload, "_unchanged", side_effect=live_file_changed):
            with _one_upload_at_a_time():
                rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0)
        text = out + err
        self.assertIn("1 payload file(s) changed while the run was in progress", text)
        self.assertIn("live.bin: changed since it was hashed", text)
        self.assertIn("--exclude", text)
        # everything else landed, so the next run has only the live file left to send
        self.assertEqual(self.object_count(), 4)
        self.assertTrue((self.vault / ".git" / "payload-cache.json").exists())

    def test_a_file_that_vanishes_after_hashing_is_that_files_problem_not_the_servers(self):
        (self.src / "gone.bin").write_bytes(os.urandom(3000))
        real_open = open

        def open_failing_for_gone(file, *a, **kw):
            if str(file).endswith("gone.bin") and (a[:1] == ("rb",) or kw.get("mode") == "rb"):
                if state["hashed"]:
                    raise FileNotFoundError(2, "No such file", str(file))
            return real_open(file, *a, **kw)

        state = {"hashed": False}
        real_publish = snap.publish_payload

        def publish_after_hashing(*a, **kw):
            state["hashed"] = True  # build_manifest has read every file by now
            return real_publish(*a, **kw)

        with unittest.mock.patch.object(snap.payload_cli, "publish_payload", side_effect=publish_after_hashing), \
                unittest.mock.patch("builtins.open", side_effect=open_failing_for_gone):
            with _one_upload_at_a_time():
                rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0)
        self.assertIn("gone.bin: cannot be read any more", out + err)
        self.assertEqual(self.object_count(), 2)  # the other two went up

    def test_a_file_edited_within_the_racy_window_is_rehashed(self):
        # An mtime in the future can never be "older than the hash time by the racy
        # window", whatever the machine's load: deterministic, unlike "just now".
        target = self.src / "big1.bin"
        future = time.time_ns() + 60 * 1_000_000_000 + 123_456_789
        os.utime(target, ns=(future, future))
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        # Same size, same mtime, edited right after it was hashed.
        stat = target.stat()
        target.write_bytes(bytes(b ^ 0x0F for b in self.big1))
        os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        rc, out, err, into = self.restore("racy")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((into / "big1.bin").read_bytes(), bytes(b ^ 0x0F for b in self.big1))

    def test_a_placeholder_is_refused_below_the_payload_floor_too(self):
        """The attribute check runs before the size floor (ROADMAP S4).

        A OneDrive placeholder of, say, 1 KiB used to fall through to
        `git add`, which hydrates it (or fails) -- on a tree whose operator
        was told placeholders are refused.  PAYLOAD A13 now holds at any size.
        """
        import types
        import unittest.mock

        real_lstat = os.lstat
        small = self.src / "tiny-placeholder.bin"
        small.write_bytes(b"placeholder bytes")

        def fake_lstat(path, *a, **kw):
            st = real_lstat(path, *a, **kw)
            if str(path).endswith("tiny-placeholder.bin"):
                fake = types.SimpleNamespace(**{k: getattr(st, k) for k in dir(st) if not k.startswith("_")})
                fake.st_file_attributes = 0x1000 | 0x400000   # OFFLINE | RECALL_ON_DATA_ACCESS
                return fake
            return st

        with unittest.mock.patch.object(snap.os, "lstat", fake_lstat):
            with self.assertRaises(snap.SnapshotError) as caught:
                snap.find_payload_files(self.src, [], 1024 * 1024)
        self.assertIn("tiny-placeholder.bin", str(caught.exception))

        # And through a run: the refusal names the file and the remedy.
        with unittest.mock.patch.object(snap.os, "lstat", fake_lstat):
            rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0)
        self.assertIn("placeholder", out + err)
        self.assertIn("tiny-placeholder.bin", out + err)

    def test_a_volume_with_no_change_time_gets_the_hour_margin(self):
        """The FAT family keeps one timestamp; ctime answers the mtime back.

        Measured on vfat (REVIEW.iq3_s D2): a same-size in-place rewrite with
        the mtime restored left every field of the cache key unchanged and the
        second run vouched for the old hash.  Such a file is now trusted only
        after an hour, like an unprobed share, and the run says so.

        The mock is active in BOTH snapshots so the cached entry itself
        carries ctime == mtime -- the condition the coarse rule detects -- and
        the mtime is an hour-band value (60 s before the first hash): older
        than the 2 s racy window, so under the ordinary rule the entry is
        trusted and a same-size edit with the mtime restored vouches for the
        OLD bytes; under the coarse 1 h window it is not, and only the coarse
        rule makes the restore return the new bytes.

        (Two earlier drafts failed on all POSIX CI legs.  The first assumed
        NTFS in its control: on ext4/APFS a file that was merely created and
        written has ctime == mtime exactly -- both stamped by the same inode
        operation -- so big2, which the fixture never touches, trips the
        detection in any control run and the note's absence cannot be
        asserted.  The second moved the utime before the control but left the
        cache entry written unmocked, so the mocked run's ctime mismatch, not
        the coarse rule, did the work.  The mock is therefore active from the
        first hash, and the control assertion is gone.)
        """
        import unittest.mock

        target = self.src / "big1.bin"
        second = self.src / "sub" / "big2.bin"
        # An hour-band mtime for every payload file: older than the 2 s racy
        # window by the time the first hash lands, well inside the coarse hour.
        band = (time.time_ns() // 10_000_000 - 6_000) * 10_000_000          # and on a step of the FAT family
        for path in (target, second):
            os.utime(path, ns=(band, band))

        def fat_like(path, st):
            return st.st_mtime_ns   # the FAT family's only timestamp

        with unittest.mock.patch.object(snap.payload_guards, "change_time_ns", fat_like):
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        # Once per file: ``vouched`` runs twice for each and the count was doubled
        # (gemini-4-hydrogen-E2).  The two payload files of this tree are the whole count.
        self.assertIn("Note: 2 file(s) are on a filesystem with no change time of its own", out + err)
        # Windows' FAT driver answers 0 instead (review 06cc623, gemini E2).
        with unittest.mock.patch.object(snap.payload_guards, "change_time_ns", lambda path, st: 0):
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("no change time of its own", out + err)

        # Same size, same mtime, edited after the first hash: under the 2 s
        # racy window the entry is trusted (the mtime is a minute old) and
        # the OLD hash would stand; the coarse 1 h window is what forces the
        # re-hash the restore below asserts.
        stat = target.stat()
        edited = bytes(b ^ 0x11 for b in self.big1)
        target.write_bytes(edited)
        os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        with unittest.mock.patch.object(snap.payload_guards, "change_time_ns", fat_like):
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("no change time of its own", out + err)
        rc, out, err, into = self.restore("coarse")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((into / "big1.bin").read_bytes(), edited)

    def test_a_hash_the_remote_wrote_is_never_used(self):
        # The cache is this machine's: a manifest on the remote does not feed it.
        self.assertEqual(self.snapshot()[0], 0)
        cache_path = self.vault / ".git" / "payload-cache.json"
        cache_path.unlink()
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(out.count("hashing ["), 2)


class ARestoreWhoseReportFails(_PayloadFixture):
    def test_it_says_that_all_files_are_there_only_when_they_are(self):
        """W638: it said so of a restore that had left a file out."""
        from unittest import mock
        from git_remote_seafile.snapshot import payload_restore
        self.assertEqual(self.snapshot()[0], 0)
        real, walk = payload_restore.restore_payload, payload_restore.walk_long
        for left_out in (0, 1):
            done: "list[int]" = []

            def count(into, done=done, **kwargs):
                if done:
                    raise OSError(28, "No space left on device")
                return walk(into, **kwargs)

            def some(*args, left_out=left_out, done=done, **kwargs):
                skipped = real(*args, **kwargs) + left_out
                done.append(1)
                return skipped
            with self.subTest(left_out), mock.patch.object(payload_restore, "restore_payload", some), \
                    mock.patch.object(payload_restore, "walk_long", count):
                code, out, err, _into = self.restore(f"r{left_out}", "--only", "big1.bin")
            self.assertNotEqual(code, 0)
            self.assertEqual("no need to run this again" in out + err, not left_out, out + err)


class APasswordInTheAddress(_PayloadFixture):
    def test_it_is_not_kept_or_shown(self):
        """W641: "pushing to", "cloning", the `status` line, and the vault's own settings and reflogs."""
        plain = f"seafile://{self.stub.base_url}/testlib/pvault"
        self.remote = plain.replace("://127", "://me:pa55word@127")
        self.assertIn("pa55word", self.remote)
        runs = [self.snapshot(), self.run_tool("status", self.src, "--vault", self.vault)]
        _git(self.vault, "config", "snapshot.remote", self.remote)          # as an earlier version kept it
        runs += [self.run_tool("status", self.src, "--vault", self.vault), self.run_tool("drill", "--remote", self.remote), self.run_tool("payload", "verify", "--vault", self.vault)]
        runs += [self.run_tool("restore", "--remote", self.remote, "--into", self.case / "back")]
        self.assertEqual([rc for rc, *_ in runs], [0] * len(runs), runs)
        self.assertNotIn("pa55word", " ".join(out + err for _rc, out, err in runs))
        _git(self.vault, "config", "snapshot.remote", plain)
        for folder in (self.vault, self.case / "back"):
            for path in folder.rglob("*"):
                if path.is_file():
                    self.assertNotIn(b"pa55word", path.read_bytes(), path)


class ADeletedFolderOfLargeFiles(_PayloadFixture):
    """A snapshot made the folder again and reported success; the library's trash then does not list the deleted one (review of the recovery drill's fixes, 2026-12-28)."""

    def _delete(self, folder: str) -> "dict[str, bytes]":
        self.stub.explicit_dirs = True
        self.addCleanup(setattr, self.stub, "explicit_dirs", False)
        files = self.stub.files[REPO_ID]
        gone = {p: files.pop(p) for p in sorted(files) if p.startswith(folder + "/")}
        self.stub.dirs[REPO_ID] = {d for d in self.stub.dirs.get(REPO_ID, set()) if not (d + "/").startswith(folder + "/")}
        self.stub.listing_cache.clear()
        self.assertTrue(gone)
        return gone

    def test_it_is_not_made_again_over_files_only_older_snapshots_have(self):
        self.assertEqual(self.snapshot()[0], 0)
        (self.src / "big1.bin").unlink()
        (self.src / "new.bin").write_bytes(os.urandom(6000))
        gone = self._delete(self.objects)
        code, out, err = self.snapshot()
        self.assertNotEqual(code, 0)
        self.assertIn("was deleted, with 1 large file(s) that snapshots here still name and this run does not have", out + err)
        self.assertFalse([p for p in self.stub.files[REPO_ID] if p.startswith(self.objects)])
        self.stub.files[REPO_ID].update(gone)          # as the trash puts it back
        self.stub.listing_cache.clear()
        code, out, err = self.snapshot()
        self.assertEqual(code, 0, out + err)

    def test_one_that_nobody_needed_does_not_agree_to_a_later_deletion(self):
        """Review of W635: it stayed, and the deletion of months later was taken for one the person had agreed to."""
        self.assertEqual(self.snapshot()[0], 0)
        self.stub.explicit_dirs = True
        self.addCleanup(setattr, self.stub, "explicit_dirs", False)
        (self.src / "new.bin").write_bytes(os.urandom(6000))
        for every_file_is_here in (False, True):
            if every_file_is_here:
                self._delete(self.objects)
            self.stub.dirs.setdefault(REPO_ID, set()).update({self.objects, f"{self.objects}/gone-for-good"})
            self.stub.listing_cache.clear()
            code, out, err = self.snapshot()
            self.assertEqual(code, 0, out + err)
            self.assertIn("nothing was missing", out + err)
            self.assertNotIn(f"{self.objects}/gone-for-good", self.stub.dirs[REPO_ID])

    def test_gone_for_good_is_said_once_for_all_of_them(self):
        """W635: one run for each of up to 256 folders was refused, and a scheduled backup stopped again whenever a file fell into the next."""
        for i in range(12):
            (self.src / f"old{i}.bin").write_bytes(os.urandom(6000))
        self.assertEqual(self.snapshot()[0], 0)
        xx = hashlib.sha256((self.src / "old0.bin").read_bytes()).hexdigest()[:2]
        for i in range(12):
            (self.src / f"old{i}.bin").unlink()
            data = next(data for data in (os.urandom(6000) for _ in range(1000)) if hashlib.sha256(data).hexdigest()[:2] != xx)
            (self.src / f"new{i}.bin").write_bytes(data)
        self._delete(self.objects)
        code, out, err = self.snapshot()
        self.assertNotEqual(code, 0)
        self.assertIn(f"make an empty folder named gone-for-good in {self.objects})", out + err)
        self.stub.dirs[REPO_ID].update({self.objects, f"{self.objects}/gone-for-good"})
        for _ in range(2):
            code, out, err = self.snapshot()
            self.assertEqual(code, 0, out + err)
            (self.src / "later.bin").write_bytes(next(data for data in (os.urandom(6000) for _ in range(100000)) if hashlib.sha256(data).hexdigest()[:2] == xx))
        self.assertNotIn(f"{self.objects}/gone-for-good", self.stub.dirs[REPO_ID])
        self._delete(self.objects)          # it was said of the ones before
        (self.src / "later.bin").unlink()
        self.assertNotEqual(self.snapshot()[0], 0)

    def test_an_empty_folder_of_that_name_is_the_way_on_for_one(self):
        self.assertEqual(self.snapshot()[0], 0)
        (self.src / "big1.bin").unlink()
        (self.src / "new.bin").write_bytes(os.urandom(6000))
        self._delete(self.objects)
        self.stub.dirs[REPO_ID].add(self.objects)
        xx = hashlib.sha256(self.big1).hexdigest()[:2]
        beside = next(data for data in (os.urandom(6000) for _ in range(100000)) if hashlib.sha256(data).hexdigest()[:2] == xx)
        (self.src / "new.bin").write_bytes(beside)
        code, out, err = self.snapshot()
        self.assertNotEqual(code, 0)
        self.assertIn(f"the folder {self.objects}/{xx} was deleted", out + err)          # the one folder this run would make again
        self.stub.dirs[REPO_ID].add(f"{self.objects}/{xx}")
        code, out, err = self.snapshot()
        self.assertEqual(code, 0, out + err)

    def test_a_run_that_has_every_file_mends_it(self):
        self.assertEqual(self.snapshot()[0], 0)
        self._delete(self.objects)
        (self.src / "small.txt").write_bytes(b"changed\n")
        code, out, err = self.snapshot()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.restore("back")[0], 0)


class PayloadManifestAndSelectionTests(_PayloadFixture):
    """Hostile manifests, names, and what qualifies as payload."""


    # -- hostile and unusual manifests (R7, D4, D8, D12) ----------------------------
    def test_manifest_paths_that_could_escape_or_run_code_are_refused(self):
        dest = self.case / "dest"
        dest.mkdir()
        snap.validate_manifest({"format": 2, "files": [_good_entry()]}, dest)  # control
        bad_paths = (
            "../evil", "a/../../evil", "/etc/passwd", "a//b", "./a", "", "a/.",
            ".git/config", ".GIT/hooks/post-checkout", "a/.git/x", ".git ", "git~1/config",
            ".seafile-payload/manifest.json", ".SEAFILE-PAYLOAD/x", "a\0b",
            # NTFS stream spellings that Windows resolves to the real .git
            # (REVIEW.sonnet-5.5 D10): the string test passes, the filesystem
            # does not.
            ".git::$INDEX_ALLOCATION/config", ".git:$I30:$INDEX_ALLOCATION/x",
            ".git::$DATA", "x/git~1:y",
        )
        # gemini/fable E3 (review 134c8af): a ``..`` that stays inside the destination, and one
        # the reserved-directory test (first component only) cannot see.
        bad_paths += ("x/../.seafile-payload/manifest.json", "a/../b")
        for path in bad_paths + ("GIT~12/x", "a/Git~2"):
            with self.subTest(path=path), self.assertRaises(snap.SnapshotError):
                snap.validate_manifest({"format": 2, "files": [_good_entry(path=path)]}, dest)

    def test_a_manifest_snapshot_id_that_is_not_a_string_is_refused(self):
        """fable-E1 (review 134c8af): a number or a list passed and failed later as a KeyError or a
        folder name built from a list's text."""
        dest = self.case / "dest"
        dest.mkdir()
        for ident in (7, ["a"], {"x": 1}, ""):
            with self.subTest(ident=ident), self.assertRaises(snap.SnapshotError):
                snap.validate_manifest({"format": 2, "snapshot": ident, "files": [_good_entry()]}, dest)

    def test_a_name_that_only_starts_git_tilde_is_a_file_not_an_alias_of_dot_git(self):
        """Review 853a7a2 (sonnet E1): ``git~notes.zip`` made ``validate_manifest`` refuse the whole
        payload at restore, though capture had taken it; only ``GIT~<digits>`` is NTFS's short name."""
        dest = self.case / "dest"
        dest.mkdir()
        for path in ("git~notes.zip", "archive/git~old/x.bin", "git~", "gitx~1"):
            with self.subTest(path=path):
                snap.validate_manifest({"format": 2, "files": [_good_entry(path=path)]}, dest)

    def test_manifest_fields_are_checked(self):
        dest = self.case / "dest"
        dest.mkdir()
        for key, value in (("sha256", "../../x"), ("sha256", "A" * 64), ("size", -1),
                           ("size", True), ("mode", "120000"), ("mtime_ns", "now"),
                           ("mtime_ns", 10 ** 30)):
            with self.subTest(key=key, value=value), self.assertRaises(snap.SnapshotError):
                snap.validate_manifest({"format": 2, "files": [_good_entry(**{key: value})]}, dest)
        for broken in ({"files": "nope", "format": 2}, {"format": 2}, [], {"format": True, "files": []}):
            with self.subTest(broken=broken), self.assertRaises(snap.SnapshotError):
                snap.validate_manifest(broken, dest)

    def test_a_newer_manifest_format_is_refused_everywhere(self):
        with self.assertRaises(snap.SnapshotError) as ctx:
            snap.check_manifest_shape({"format": 3, "files": []})
        self.assertIn("format 3", str(ctx.exception))
        with self.assertRaises(snap.SnapshotError):
            snap.check_manifest_shape({"files": []})

    def test_a_symlink_in_the_tree_cannot_carry_a_payload_write_outside(self):
        # The link is built as a real filesystem object on every platform: a
        # symlink where creating one is allowed, and a directory junction on
        # Windows (no privilege needed, stdlib _winapi).  The test used to be
        # skipped on Windows -- the platform the project is developed and
        # released from -- which left R7's resolve-based containment guard
        # unguarded there (REVIEW.deepseek E3, mutation-reproduced).
        into = self.case / "linked"
        into.mkdir()
        outside = self.case / "outside"
        outside.mkdir()
        link = into / "link"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(outside), str(link))
            # stdlib has no removal counterpart; rmdir removes the junction,
            # not its target.
            self.addCleanup(os.rmdir, str(link))
        else:
            os.symlink(outside, link)
            self.addCleanup(link.unlink)
        self.assertTrue((into / "link").exists(), "the junction/link resolves")
        with self.assertRaises(snap.SnapshotError):
            snap.validate_manifest({"format": 2, "files": [_good_entry(path="link/evil.bin")]}, into)

    def test_a_link_to_dot_git_cannot_carry_a_payload_write_into_the_repository(self):
        into = self.case / "linked-git"
        (into / ".git" / "hooks").mkdir(parents=True)
        try:
            os.symlink(into / ".git", into / "tool", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("cannot create a symlink here")
        manifest = {"format": 2, "files": [_good_entry(path="tool/hooks/pre-commit", mode="100755")]}
        with self.assertRaises(snap.SnapshotError) as ctx:
            snap.validate_manifest(manifest, into)
        self.assertIn("reaches .git", str(ctx.exception))

    def test_a_path_through_a_link_is_refused_wherever_the_link_leads(self):
        """W735: links past 260 characters were not followed, and a chain of two only in part, so the restore wrote an executable hook into ``.git`` or left its folder."""
        for depth in (1, 4):
            into = self.case / f"linked-far-{depth}"
            (into / ".git" / "hooks").mkdir(parents=True)
            rel = "/".join(letter * 60 for letter in "abcd"[:depth])
            deep = snap.payload_restore.extended_path(into / rel)
            os.makedirs(deep)
            up = [".."] * depth
            try:
                for name, target in (("one", os.path.join(*up, ".git")), ("two", os.path.join("one", "hooks")), ("out", os.path.join(*up, "..", "..")), ("same", "."), ("dangling", "nowhere")):
                    os.symlink(target, deep / name, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("cannot create a symlink here")
            self.assertTrue((deep / "one").is_symlink())
            for name in ("one/hooks/pre-commit", "one/config", "two/pre-commit", "two/new/pre-commit", "out/x", "out/new/x", "same/x", "dangling/x"):
                with self.subTest(name, depth=depth), self.assertRaisesRegex(snap.SnapshotError, "goes through a link"):
                    snap.validate_manifest({"format": 2, "files": [_good_entry(path=f"{rel}/{name}", mode="100755")]}, into)
            snap.validate_manifest({"format": 2, "files": [_good_entry(path=f"{rel}/new/x"), _good_entry(path="top")]}, into)

    def test_dot_git_under_another_name_is_dot_git_where_the_disk_says_so(self):
        """W735: macOS keeps the spelling of a name, so ``.GIT`` was another folder to the comparison."""
        into = self.case / "linked-case"
        (into / ".git" / "hooks").mkdir(parents=True)
        (into / "other").mkdir()
        landing = snap.payload_manifest.Landing(into)
        self.assertEqual([landing.problem(rel) for rel in ("other/x", "absent/x", "top")], [None] * 3)
        landing = snap.payload_manifest.Landing(into)
        with unittest.mock.patch.object(os.path, "samestat", return_value=True):
            self.assertEqual(landing.problem("other/hooks/x"), "reaches .git")
        if (into / ".GIT").exists():
            self.assertEqual(landing.problem(".GIT/hooks/x"), "reaches .git")

    def test_a_restore_never_overwrites_something_already_there(self):
        # A manifest entry whose path is a file git already restored (or a name this
        # filesystem treats as another entry's) is skipped and reported, never
        # written over; the other entries are still restored.
        self.assertEqual(self.snapshot()[0], 0)
        into = self.case / "occupied"
        (into / ".seafile-payload").mkdir(parents=True)
        (into / "small.txt").write_bytes(b"keep me")
        entries = [
            {"path": "small.txt", "size": len(self.big1), "mode": "100644", "mtime_ns": 1,
             "sha256": _sha(self.big1)},
            {"path": "fresh.bin", "size": len(self.big2), "mode": "100644", "mtime_ns": 1,
             "sha256": _sha(self.big2)},
        ]
        (into / ".seafile-payload" / "manifest.json").write_bytes(
            json.dumps({"format": 2, "files": entries}).encode()
        )
        with unittest.mock.patch.dict(os.environ, self.env),                 self.assertRaises(snap.SnapshotError) as ctx:
            snap.restore_payload(self.remote, into)
        self.assertIn("something else is already there", str(ctx.exception))
        self.assertIn("a file with other content", str(ctx.exception))          # what it is, not a case collision (round 11b, B4)
        self.assertNotIn("treats the name as the same", str(ctx.exception))
        self.assertEqual((into / "small.txt").read_bytes(), b"keep me")
        self.assertEqual((into / "fresh.bin").read_bytes(), self.big2)

    def test_windows_name_rules(self):
        for bad in ("a:b.tif", "x?.bin", "trail.", "trail ", "CON", "aux.txt", "dir/NUL.x", 'q"q'):
            with self.subTest(name=bad):
                self.assertIsNotNone(snap.windows_name_problem(bad))
        for good in ("plain.bin", "sub/dir/file.tif", "café.bin", "กข.bin", "auxiliary.txt"):
            with self.subTest(name=good):
                self.assertIsNone(snap.windows_name_problem(good))

    def test_names_that_windows_cannot_hold_are_warned_about_at_snapshot_time(self):
        if os.name == "nt":
            self.skipTest("cannot create a name with a colon on Windows")
        (self.src / "2024-01-01T10:00.bin").write_bytes(os.urandom(3000))
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("cannot be restored on Windows", out)
        self.assertIn("2024-01-01T10:00.bin", out)

    @requires_non_ascii_names
    def test_names_need_no_special_handling(self):
        nfd = unicodedata.normalize("NFD", "café") + ".bin"
        content = {nfd: os.urandom(3000)}
        if os.name == "nt":
            # 262 bytes of UTF-8: refused as a server name.  A POSIX filesystem
            # cannot hold a name that long at all (255 bytes), so only NTFS can
            # make this file.
            content["ก" * 86 + ".bin"] = os.urandom(3100)
        else:
            content['say "hi".bin'] = os.urandom(3200)
        for name, data in content.items():
            (self.src / name).write_bytes(data)
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        rc, out, err, into = self.restore("names")
        self.assertEqual(rc, 0, out + err)
        for name, data in content.items():
            self.assertEqual((into / name).read_bytes(), data)

    def test_an_unreadable_file_names_itself(self):
        real_open = open

        def refuse(path, *a, **k):
            if str(path).endswith("big1.bin"):
                raise PermissionError(13, "sharing violation")
            return real_open(path, *a, **k)

        with unittest.mock.patch("builtins.open", side_effect=refuse):
            rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0)
        self.assertIn("big1.bin", out + err)

    def test_a_server_error_in_the_payload_step_is_a_message_not_a_traceback(self):
        from git_remote_seafile.client import SeafileAPIError

        real = SeafileClient.list_dir

        def listing_fails_for_objects(client, rid, path="/", **kw):
            if "/payload2" in path:
                raise SeafileAPIError(f"Failed to list dir {path}: HTTP 500 injected")
            return real(client, rid, path, **kw)

        with unittest.mock.patch.object(SeafileClient, "list_dir", listing_fails_for_objects):
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 1, out + err)
        self.assertIn("listing", err)
        self.assertIn("injected", err)
        self.assertNotIn("Traceback", err)

    def test_payload_paths_that_look_like_credentials_are_reported(self):
        (self.src / "server.pem").write_bytes(os.urandom(4000))
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("server.pem", out)
        self.assertIn("look like credentials", out)

    def test_the_payload_directory_in_a_source_is_never_staged(self):
        # A restored payload tree used as a source must not carry its old manifest
        # into a new vault, nor lock a plain vault into needing the flag.
        (self.src / ".seafile-payload").mkdir()
        (self.src / ".seafile-payload" / "manifest.json").write_bytes(
            json.dumps({"format": 2, "files": []}).encode()
        )
        for _ in range(2):
            rc, out, err = self.run_tool(self.src, "--vault", self.vault, "--remote", self.remote)
            self.assertEqual(rc, 0, out + err)
        tree = _git(self.vault, "ls-tree", "-r", "--name-only", "snapshot")
        self.assertNotIn(".seafile-payload/manifest.json", tree)  # no payload mode (the times record may be there)
        rc, out, err, into = self.restore("plain")
        self.assertEqual(rc, 0, out + err)

    # -- selection (D1) -----------------------------------------------------------
    def test_the_auto_rule_sends_big_and_incompressible_files_to_payload(self):
        (self.src / "big1.bin").unlink()
        (self.src / "sub" / "big2.bin").unlink()
        data = {
            "huge.bin": os.urandom(9000),
            "mid_random.bin": os.urandom(3000),
            "mid_text.bin": b"abcdefgh" * 500,
            "small_random.bin": os.urandom(1500),
        }
        for name, content in data.items():
            (self.src / name).write_bytes(content)
        with unittest.mock.patch.object(snap.payload_upload, "_AUTO_UPPER", 8000), \
                unittest.mock.patch.object(snap.payload_upload, "_AUTO_LOWER", 2000):
            rc, out, err = self.run_tool(
                self.src, "--vault", self.vault, "--remote", self.remote, "--payload-min-size", "auto",
            )
        self.assertEqual(rc, 0, out + err)
        manifest = json.loads(_git(self.vault, "show", "snapshot:.seafile-payload/manifest.json"))
        self.assertEqual(manifest["rule"], "auto")
        self.assertEqual({f["path"] for f in manifest["files"]}, {"huge.bin", "mid_random.bin"})
        tree = _git(self.vault, "ls-tree", "-r", "--name-only", "snapshot")
        self.assertIn("mid_text.bin", tree)
        self.assertNotIn("mid_random.bin", tree)

    def test_the_auto_ratio_flag_moves_moderately_compressible_files_and_is_remembered(self):
        (self.src / "big1.bin").unlink()
        (self.src / "sub" / "big2.bin").unlink()
        # Half noise, half zeros: deflate keeps about half of it, so the default
        # cut-off (0.9) leaves it in git and a cut-off of 0.3 sends it to payload.
        (self.src / "half.bin").write_bytes(os.urandom(1500) + b"\0" * 1500)
        (self.src / "noise.bin").write_bytes(os.urandom(3000))

        def paid():
            manifest = json.loads(_git(self.vault, "show", "snapshot:.seafile-payload/manifest.json"))
            return {f["path"] for f in manifest["files"]}

        with unittest.mock.patch.object(snap.payload_upload, "_AUTO_UPPER", 8000), \
                unittest.mock.patch.object(snap.payload_upload, "_AUTO_LOWER", 2000):
            rc, out, err = self.run_tool(
                self.src, "--vault", self.vault, "--remote", self.remote, "--payload-min-size", "auto",
            )
            self.assertEqual(rc, 0, out + err)
            self.assertEqual(paid(), {"noise.bin"})  # unchanged default
            self.assertEqual(snap._config(self.vault, "snapshot.payloadratio"), "")

            rc, out, err = self.run_tool(
                self.src, "--vault", self.vault, "--remote", self.remote,
                "--payload-min-size", "auto", "--payload-auto-ratio", "0.3",
            )
            self.assertEqual(rc, 0, out + err)
            self.assertEqual(paid(), {"noise.bin", "half.bin"})
            self.assertEqual(snap._config(self.vault, "snapshot.payloadratio"), "0.3")

            # A bare run keeps the tuned cut-off, as it keeps the payload value.
            (self.src / "extra.txt").write_text("a change, so there is a new snapshot")
            rc, out, err = self.run_tool(self.src, "--vault", self.vault, "--remote", self.remote)
            self.assertEqual(rc, 0, out + err)
            self.assertEqual(paid(), {"noise.bin", "half.bin"})

    # -- the placement report ------------------------------------------------------
    def test_the_survey_records_what_the_auto_rule_saw(self):
        (self.src / "big1.bin").unlink()
        (self.src / "sub" / "big2.bin").unlink()
        for name, content in {
            "huge.bin": os.urandom(9000), "noise.bin": os.urandom(3000),
            "half.bin": os.urandom(1500) + b"\0" * 1500, "tiny.bin": b"x" * 100,
        }.items():
            (self.src / name).write_bytes(content)
        survey = snap.new_survey()
        with unittest.mock.patch.object(snap.payload_upload, "_AUTO_UPPER", 8000), \
                unittest.mock.patch.object(snap.payload_upload, "_AUTO_LOWER", 2000):
            found = snap.find_payload_files(self.src, [], 8000, True, 0.9, survey)
        self.assertEqual(set(found), {"huge.bin", "noise.bin"})
        self.assertEqual(survey["big"][0], 1)
        self.assertGreaterEqual(survey["small"][0], 1)  # tiny.bin, and whatever the fixture holds
        band = {rel: ratio for _size, ratio, rel in survey["mid"]}
        self.assertEqual(set(band), {"noise.bin", "half.bin"})  # kept and left out alike
        self.assertGreater(band["noise.bin"], 0.9)
        self.assertLess(band["half.bin"], 0.9)

    def test_the_placement_tip_appears_only_when_a_lower_cutoff_clearly_pays(self):
        gib = 1024 ** 3
        band = [(gib, 0.8, f"f{i}") for i in range(4)] + [(gib, 0.2, "c0")]
        survey = {"small": [10, 5 * gib], "big": [1, 9 * gib], "mid": band}
        payload = {"huge": (9 * gib, 0, "100644", 0, 0, 0)}
        with unittest.mock.patch.object(snap.placement, "measure_deflate_mibs", return_value=40.0):
            lines = snap.placement_lines(survey, payload, 0.9, self.src, {})
            self.assertEqual(len(lines), 2, lines)
            self.assertIn("--payload-auto-ratio 0.5", lines[1])
            self.assertIn("assumed", lines[1])  # no measured link yet
            self.assertIn("Not applied", lines[1])
            # measured rates are used, and said to be
            measured = {"snapshot.uplink": ["53"], "snapshot.uplink1": ["32"]}
            self.assertNotIn("assumed", snap.placement_lines(survey, payload, 0.9, self.src, measured)[1])
            # nothing to gain at or below the what-if cut-off, or when the band is small
            self.assertEqual(len(snap.placement_lines(survey, payload, 0.5, self.src, {})), 1)
            small = {**survey, "mid": [(10 * 1024 ** 2, 0.8, "f")]}
            self.assertEqual(len(snap.placement_lines(small, payload, 0.9, self.src, {})), 1)
        # a fast deflate (it beats the link) leaves nothing to suggest
        with unittest.mock.patch.object(snap.placement, "measure_deflate_mibs", return_value=5000.0):
            self.assertEqual(len(snap.placement_lines(survey, payload, 0.9, self.src, {})), 1)

    def test_a_run_reports_its_placement(self):
        (self.src / "big1.bin").unlink()
        (self.src / "sub" / "big2.bin").unlink()
        (self.src / "huge.bin").write_bytes(os.urandom(9000))
        (self.src / "half.bin").write_bytes(os.urandom(1500) + b"\0" * 1500)
        with unittest.mock.patch.object(snap.payload_upload, "_AUTO_UPPER", 8000), \
                unittest.mock.patch.object(snap.payload_upload, "_AUTO_LOWER", 2000):
            rc, out, err = self.run_tool(
                self.src, "--vault", self.vault, "--remote", self.remote, "--payload-min-size", "auto",
            )
        self.assertEqual(rc, 0, out + err)
        self.assertRegex(out, r"placement: 1 file\(s\) \(.*\) go to payload; \d+ \(.*\) stay in git")

    def test_a_remembered_ratio_that_is_not_a_ratio_is_the_default_not_an_error(self):
        vault = self.vault
        snap.ensure_vault(vault, "snapshot")
        for junk in ("", "abc", "0", "-1", "1.5"):
            with self.subTest(junk=junk):
                if junk:
                    _git(vault, "config", "snapshot.payloadratio", junk)
                self.assertEqual(snap.resolve_payload_ratio(None, vault), snap._AUTO_INCOMPRESSIBLE)
        _git(vault, "config", "snapshot.payloadratio", "0.5")
        self.assertEqual(snap.resolve_payload_ratio(None, vault), 0.5)
        self.assertEqual(snap.resolve_payload_ratio(0.7, vault), 0.7)  # typed beats remembered

    def test_a_typed_ratio_with_a_remembered_size_rule_says_so(self):
        with self.assertRaises(snap.SnapshotError) as caught:
            snap.plan_payload("64M", self.remote, self.src, [], ratio=0.5, ratio_typed=True)
        self.assertIn("--payload-auto-ratio", str(caught.exception))
        snap.plan_payload("64M", self.remote, self.src, [], ratio=0.5)  # remembered alone: quiet

    def test_a_bare_flag_means_auto(self):
        rc, out, err = self.run_tool(
            self.src, "--vault", self.vault, "--remote", self.remote, "--payload-min-size"
        )
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("payload:", out)


class PayloadDefaultAndSafeguardTests(_PayloadFixture):
    """On by default, the conversion warning, safeguards, flags, parallel uploads."""


    def test_payload_mode_is_on_without_any_flag_and_says_so(self):
        rc, out, err = self.bare()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("payload: on by default", out)
        self.assertIn("--no-payload", out)
        tree = _git(self.vault, "ls-tree", "-r", "--name-only", "snapshot")
        self.assertNotIn("big1.bin", tree)
        self.assertIn(".seafile-payload/manifest.json", tree)
        self.assertEqual(_git(self.vault, "config", "snapshot.payload").strip(), "auto")
        self.assertEqual(self.object_count(), 2)
        # The second run is not "by default" any more: the vault remembered it.
        rc, out, err = self.bare()
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("on by default", out)

    def test_the_vault_carries_a_note_on_how_to_read_it(self):
        self.assertEqual(self.bare()[0], 0)
        note = _git(self.vault, "show", "snapshot:.seafile-payload/README.txt")
        self.assertIn("seafile-snapshot restore", note)
        self.assertIn("manifest.json", note)
        raw = subprocess.run(
            ["git", "-C", str(self.vault), "show", "snapshot:.seafile-payload/README.txt"],
            capture_output=True, check=True,
        ).stdout
        self.assertNotIn(b"\r", raw)       # the same blob on every platform

    def test_no_payload_stages_into_git_and_is_remembered(self):
        rc, out, err = self.bare("--no-payload")
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("payload:", out)
        tree = _git(self.vault, "ls-tree", "-r", "--name-only", "snapshot")
        self.assertIn("big1.bin", tree)
        self.assertNotIn(".seafile-payload/manifest.json", tree)  # no payload mode (the times record may be there)
        self.assertEqual(self.object_count(), 0)
        self.assertEqual(_git(self.vault, "config", "snapshot.payload").strip(), "0")
        rc, out, err = self.bare()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.object_count(), 0)

    def test_a_tree_with_nothing_big_is_snapshotted_as_without_payload_mode(self):
        (self.src / "big1.bin").unlink()
        (self.src / "sub" / "big2.bin").unlink()
        rc, out, err = self.bare()
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("payload:", out)
        tree = _git(self.vault, "ls-tree", "-r", "--name-only", "snapshot")
        self.assertNotIn(".seafile-payload/manifest.json", tree)  # no payload mode (the times record may be there)
        self.assertFalse(any(k.startswith(self.base) for k in self.server_files()))

    def test_a_remembered_setting_does_not_break_a_local_no_push_run(self):
        # Found by CI: every vault now remembers `auto`, and a --no-push run (no
        # remote to upload to) failed with "payload mode needs a remote".  A
        # remembered value is not a request for this run.
        self.assertEqual(self.bare()[0], 0)
        self.assertEqual(_git(self.vault, "config", "snapshot.payload").strip(), "auto")
        (self.src / "small.txt").write_bytes(b"local only\n")
        with unittest.mock.patch.object(snap.payload_upload, "_AUTO_UPPER", 8000), \
                unittest.mock.patch.object(snap.payload_upload, "_AUTO_LOWER", 2000):
            rc, out, err = self.run_tool(self.src, "--vault", self.vault, "--no-push")
        # The payload vault is refused with the actionable message, not "needs a remote".
        self.assertNotEqual(rc, 0)
        self.assertIn("last snapshot used payload mode", out + err)
        self.assertIn("for a local-only snapshot use --no-payload", out + err)
        rc, out, err = self.run_tool(self.src, "--vault", self.vault, "--no-push", "--no-payload")
        self.assertEqual(rc, 0, out + err)                  # the route the message names
        # A vault that never used payload mode takes the same run without complaint.
        other = self.case / "plain-vault"
        (self.src / "big1.bin").unlink()
        (self.src / "sub" / "big2.bin").unlink()
        self.assertEqual(self.bare(vault=other, remote="seafile://testlib/plain")[0], 0)
        self.assertEqual(_git(other, "config", "snapshot.payload").strip(), "auto")
        (self.src / "small.txt").write_bytes(b"local again\n")
        rc, out, err = self.run_tool(self.src, "--vault", other, "--no-push")
        self.assertEqual(rc, 0, out + err)

    def test_a_local_only_no_payload_run_does_not_unhook_the_vault_from_payload_mode(self):
        """The refusal's own advice (``--no-payload --no-push``) used to write 0 into the vault,
        and the next scheduled push staged the large files into git (REVIEW.be01e37 sonnet X10)."""
        self.assertEqual(self.bare()[0], 0)
        self.assertEqual(_git(self.vault, "config", "snapshot.payload").strip(), "auto")
        (self.src / "small.txt").write_bytes(b"local only\n")
        with unittest.mock.patch.object(snap.payload_upload, "_AUTO_UPPER", 8000), \
                unittest.mock.patch.object(snap.payload_upload, "_AUTO_LOWER", 2000):
            rc, out, err = self.run_tool(self.src, "--vault", self.vault, "--no-push", "--no-payload")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(_git(self.vault, "config", "snapshot.payload").strip(), "auto")
        (self.src / "small.txt").write_bytes(b"pushed again\n")
        rc, out, err = self.bare()
        self.assertEqual(rc, 0, out + err)
        self.assertIn(".seafile-payload/manifest.json",
                      _git(self.vault, "ls-tree", "-r", "--name-only", "snapshot"))

    def test_the_default_stays_off_where_payload_mode_cannot_work(self):
        # No remote at all: a purely local snapshot.
        with unittest.mock.patch.object(snap.payload_upload, "_AUTO_UPPER", 8000), \
                unittest.mock.patch.object(snap.payload_upload, "_AUTO_LOWER", 2000):
            rc, out, err = self.run_tool(self.src, "--vault", self.vault, "--no-push")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("big1.bin", _git(self.vault, "ls-tree", "-r", "--name-only", "snapshot"))
        # --no-push: the explicit flag is an error (see the combinations test), the
        # default just stays off.
        with unittest.mock.patch.object(snap.payload_upload, "_AUTO_UPPER", 8000), \
                unittest.mock.patch.object(snap.payload_upload, "_AUTO_LOWER", 2000):
            rc, out, err = self.run_tool(self.src, "--vault", self.case / "v2", "--no-push")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("big1.bin",
                      _git(self.case / "v2", "ls-tree", "-r", "--name-only", "snapshot"))
        # A remote that is not a Seafile library cannot hold a payload.
        bare_remote = self.case / "plain.git"
        _git(self.case, "init", "-q", "--bare", str(bare_remote))
        rc, out, err = self.bare(vault=self.case / "v3", remote=str(bare_remote))
        self.assertEqual(rc, 0, out + err)
        self.assertIn("big1.bin",
                      _git(self.case / "v3", "ls-tree", "-r", "--name-only", "snapshot"))
        # Nothing was remembered from the runs that could not use it.
        for name in ("v2", "v3"):
            probe = subprocess.run(
                ["git", "-C", str(self.case / name), "config", "snapshot.payload"],
                capture_output=True, text=True,
            )
            self.assertNotEqual(probe.returncode, 0, name)

    def test_converting_an_existing_vault_warns_before_anything_is_uploaded(self):
        self._existing_vault_without_payload()
        rc, out, err = self.bare()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("Notice: payload mode is on by default", out)
        self.assertIn("2 file(s)", out)
        self.assertIn("--no-payload", out)
        self.assertLess(out.index("Notice: payload mode"), out.index("payload: 2 file(s)"))
        # ...and again as the last line, on both streams, where a log ends.
        self.assertTrue(out.rstrip().splitlines()[-1].startswith("Notice: this run moved 2 large"))
        self.assertIn("Notice: this run moved 2 large", err)
        # The warning is said once: the vault now remembers the setting.
        (self.src / "small.txt").write_bytes(b"changed again\n")
        rc, out, err = self.bare()
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("Notice: payload mode", out)

    def test_the_conversion_warning_is_also_in_a_preview_and_changes_nothing(self):
        self._existing_vault_without_payload()
        rc, out, err = self.bare("--dry-run")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("Notice: payload mode", out)
        self.assertIn("would move 2 file(s)", out)
        self.assertEqual(self.server_files(), {})

    def test_a_first_snapshot_and_an_explicit_flag_do_not_get_the_conversion_warning(self):
        rc, out, err = self.bare()                       # nothing to convert yet
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("Notice: payload mode", out)
        self.assertIn("payload: on by default", out)
        self._existing_vault_without_payload_other()

    # -- safeguards (PAYLOAD.md D13) ----------------------------------------------
    def test_a_fresh_vault_is_refused_when_the_remote_used_another_rule(self):
        self.assertEqual(self.snapshot()[0], 0)               # explicit size 1000
        fresh_vault = self.case / "fresh-vault"
        rc, out, err = self.bare(vault=fresh_vault)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("Note: adopting this remote's payload rule (files of at least 1000 bytes).", out + err)
        manifest = json.loads(_git(fresh_vault, "show", "snapshot:.seafile-payload/manifest.json"))
        self.assertEqual(manifest["rule"], "size")
        self.assertEqual(manifest["min_size"], 1000)
        self.assertEqual(_git(fresh_vault, "config", "--get", "snapshot.payload").strip(), "1000")

    def test_every_snapshot_carries_the_tool_version_as_a_trailer(self):
        self.assertEqual(self.snapshot()[0], 0)
        message = _git(self.vault, "log", "-1", "--format=%B", "snapshot")
        self.assertIn(f"{snap.TOOL_TRAILER}: {snap.tool_version()}", message)
        manifest = json.loads(_git(self.vault, "show", "snapshot:.seafile-payload/manifest.json"))
        self.assertEqual(manifest["min_git_remote_seafile"], snap.PAYLOAD_MIN_TOOL)

    def test_a_snapshot_by_a_newer_tool_is_warned_about(self):
        self.assertEqual(self.snapshot()[0], 0)
        with unittest.mock.patch.object(snap.payload_guards, "tool_of_commit", lambda *a: "99.1.0"):
            (self.src / "small.txt").write_bytes(b"newer tool\n")
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("was written by git-remote-seafile 99.1.0", err)

    def test_a_manifest_that_needs_a_newer_tool_is_refused(self):
        with self.assertRaises(snap.SnapshotError) as ctx:
            snap.check_manifest_shape({"format": 2, "min_git_remote_seafile": "99.0.0", "files": []})
        self.assertIn("needs git-remote-seafile 99.0.0", str(ctx.exception))
        snap.check_manifest_shape({"format": 2, "files": []})        # an older manifest is fine

    def test_delete_needs_a_vault(self):
        self.assertEqual(self.snapshot()[0], 0)
        rc, out, err = self.run_tool("payload", "gc", "--remote", self.remote, "--payload-delete")
        self.assertEqual(rc, snap.EXIT_USAGE, out + err)
        self.assertIn("--payload-delete needs --vault", err)

    def test_a_rewritten_history_stops_a_delete_until_it_is_accepted(self):
        self.assertEqual(self.snapshot()[0], 0)
        self.assertEqual(self.gc("--payload-delete")[0], 0)
        # What the last run saw is a tip the remote no longer contains.
        self.set_seen({"refs/heads/snapshot": "1" * 40})
        rc, out, err = self.gc("--payload-delete")
        self.assertEqual(rc, 1, out + err)
        self.assertIn("history was rewritten", err)
        option = "--payload-accept-rewrite", "refs/heads/snapshot=" + "1" * 12
        self.assertIn(" ".join(option), err)
        rc, out, err = self.gc("--payload-delete")
        self.assertEqual(rc, 1)                        # still refused: nothing was marked
        rc, out, err = self.gc("--payload-delete",
                               "--payload-accept-loss")      # the expiry consent: not this one
        self.assertEqual(rc, 1, out + err)
        rc, out, err = self.gc("--payload-delete", *option)
        self.assertEqual(rc, 0, out + err)

    def test_keep_that_expires_snapshots_needs_the_acknowledgement(self):
        for _ in range(2):
            (self.src / "big1.bin").write_bytes(os.urandom(6000))
            self.assertEqual(self.snapshot()[0], 0)
        rc, out, err = self.gc("--payload-delete", "--payload-keep", "1")
        self.assertEqual(rc, 1, out + err)
        self.assertIn("unrestorable", err)
        rc, out, err = self.gc("--payload-keep", "1")      # a report never needs it
        self.assertEqual(rc, 0, out + err)
        self.assertIn("older snapshot(s) become unrestorable", out)

    def test_keep_does_not_count_snapshots_that_never_used_payload(self):
        # Found on the real server: a snapshot taken before payload mode is whole in
        # git, so expiring it loses nothing and needs no acknowledgement.
        self.assertEqual(self.run_tool(self.src, "--vault", self.vault, "--remote", self.remote,
                                       "--no-payload")[0], 0)
        (self.src / "small.txt").write_bytes(b"second\n")
        self.assertEqual(self.snapshot()[0], 0)
        rc, out, err = self.gc("--payload-keep", "1")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("0 older snapshot(s) become unrestorable", out)
        rc, out, err = self.gc("--payload-delete", "--payload-keep", "1")
        self.assertEqual(rc, 0, out + err)

    def test_verify_leaves_a_marker_the_store_line_and_gc_report_show(self):
        self.assertEqual(self.snapshot()[0], 0)
        rc, out, err = self.gc()
        self.assertIn("last payload verify: never", out)
        rc, out, err = self.run_tool("payload", "verify", "all", "--remote", self.remote)
        self.assertEqual(rc, 0, out + err)
        rc, out, err = self.gc()
        self.assertIn("last payload verify: 0 day(s) ago", out)

    def test_an_upload_that_cannot_fit_the_quota_is_warned_about_first(self):
        with unittest.mock.patch.object(snap.payload_guards, "_account_quota", lambda c: (990, 1000)):
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("quota left", err)
        self.assertIn("will probably fail", err)

    def test_a_synced_payload_library_is_warned_about(self):
        fake = [{"repo_id": REPO_ID, "worktree": "C:/sync/lib", "auto_sync": True}]
        with unittest.mock.patch("git_remote_seafile.safety.discover_local_synced_libraries",
                                 lambda: fake):
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("library holding the payload is synced", err)

    def test_a_restore_that_cannot_fit_is_refused_before_downloading(self):
        self.assertEqual(self.snapshot()[0], 0)
        free = type("U", (), {"free": 100})()
        with unittest.mock.patch("shutil.disk_usage", lambda p: free):
            rc, out, err, into = self.restore("tight")
        self.assertNotEqual(rc, 0)
        self.assertIn("free space", out + err)
        self.assertIn("--allow-low-disk", out + err)

    def test_the_clone_volume_floor_refuses_before_the_clone(self):
        """The git half of a restore had no space check (the review's E1/D4).

        The payload's need is measured, but the vault's git size is unknowable
        before the transfer, so the destination volume gets a fixed headroom
        floor and the refusal says exactly that.
        """
        self.assertEqual(self.snapshot()[0], 0)
        free = type("U", (), {"free": 100})()

        def no_clone(*a, **kw):
            raise AssertionError("the clone started after the space refusal")

        def like_the_real_one(path):
            # ``shutil.disk_usage`` raises for a path that does not exist, which is what the
            # destination of a restore is: an answer for every path hid a floor that never ran
            # on a fresh destination (review 8eb416b, deepseek G4.1).
            if not os.path.exists(path):
                raise FileNotFoundError(path)
            return free

        with unittest.mock.patch("shutil.disk_usage", like_the_real_one), \
                unittest.mock.patch.object(snap.gitrun, "_run", side_effect=no_clone):
            rc, out, err, into = self.restore("tight-clone")
        self.assertNotEqual(rc, 0)
        self.assertIn("headroom", out + err)
        self.assertIn("cannot be known before the transfer", out + err)

    def test_allow_low_disk_tries_the_tight_restore_anyway(self):
        self.assertEqual(self.snapshot()[0], 0)
        free = type("U", (), {"free": 100})()
        with unittest.mock.patch("shutil.disk_usage", lambda p: free):
            rc, out, err, into = self.restore("lowdisk", "--allow-low-disk")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("restored", out)

    def test_an_mtimes_entry_in_a_stream_spelling_is_skipped(self):
        """`.git::$INDEX_ALLOCATION/config` in the times record is remote data.

        It passed the security check as a string and moved `.git/config`'s
        time on a real restore (REVIEW.sonnet-5.5 D10); the Windows-name
        check now skips it like a manifest entry.
        """
        into = self.case / "mt-stream"
        (into / ".git").mkdir(parents=True)
        record = into / ".seafile-payload" / "mtimes.json"
        record.parent.mkdir(parents=True)
        record.write_text(json.dumps(
            {"format": 1, "files": {".git::$INDEX_ALLOCATION/config": 1_600_000_000_000_000_000}}
        ), encoding="utf-8")
        applied, skipped = snap.apply_recorded_mtimes(into)
        self.assertEqual((applied, skipped), (0, 1))

    def test_a_ref_named_like_an_option_is_refused(self):
        """A remote branch called `--detach` reads as git's option (sonnet E3).

        The checkout refuses the name before git sees it, instead of dying
        with "a branch yet to be born" and a partial tree.
        """
        with self.assertRaises(snap.SnapshotError) as caught:
            snap._checkout(self.case, "--detach")
        self.assertIn("reads as a git option", str(caught.exception))

    def test_files_hashed_again_are_explained(self):
        self.assertEqual(self.snapshot()[0], 0)
        target = self.src / "big1.bin"
        stat = target.stat()
        os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
        (self.src / "small.txt").write_bytes(b"force a new snapshot\n")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("hashed again because their size, timestamp or inode changed", out)

    def test_the_store_line_reports_what_the_server_holds(self):
        rc, out, err = self.bare()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("payload store: 2 object(s)", out)
        rc, out, err = self.bare()          # nothing new uploaded: no line
        self.assertNotIn("payload store:", out)

    def test_parse_size_is_strict(self):
        self.assertEqual(snap.parse_size("64M"), 64 * 1024 ** 2)
        self.assertEqual(snap.parse_size("1g"), 1024 ** 3)
        self.assertEqual(snap.parse_size("500k"), 500 * 1024)
        self.assertEqual(snap.parse_size("1048576"), 1048576)
        self.assertEqual(snap.parse_size("0"), 0)
        for bad in ("lots", "-1", "0.5", "1e400", "", "1.5M"):
            with self.subTest(text=bad), self.assertRaises(snap.SnapshotError):
                snap.parse_size(bad)

    def test_a_size_that_is_also_a_directory_is_questioned(self):
        (self.src / "2024").mkdir()
        cwd = os.getcwd()
        os.chdir(self.src)  # the default SOURCE is the working directory
        try:
            rc, out, err = self.run_tool("--vault", self.vault, "--remote", self.remote,
                                         "--payload-min-size", "2024")
        finally:
            os.chdir(cwd)
        self.assertNotEqual(rc, 0)
        self.assertIn("also a directory", out + err)

    def test_no_payload_is_not_questioned_by_a_folder_called_0(self):
        # gemini-S3-2: --no-payload is the size "0", and a remembered value is not typed either; neither
        # can have swallowed the SOURCE, so a folder of that name must not break the run.
        (self.src / "0").mkdir()
        (self.src / "0" / "f.txt").write_text("x")
        cwd = os.getcwd()
        os.chdir(self.src)
        try:
            rc, out, err = self.run_tool("--vault", self.vault, "--remote", self.remote, "--no-payload")
        finally:
            os.chdir(cwd)
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("also a directory", out + err)

    def test_flag_combinations_that_would_be_ignored_are_refused(self):
        cases = (
            (("--vault", self.vault, "--payload-min-size", "1000", "--no-push"), "--no-push"),
            (("--vault", self.vault, "--no-payload", "--payload-min-size", "1000"),
             "contradict each other"),
            (("restore", "--remote", self.remote, "--into", self.case / "x", "--no-payload"), "does not apply"),
            (("--vault", self.vault, "--payload-delete"), "--payload-delete does not apply to snapshot"),
            (("--vault", self.vault, "--payload-auto-ratio", "0"), "above 0 and at most 1"),
            (("--vault", self.vault, "--payload-auto-ratio", "1.5"), "above 0 and at most 1"),
            (("--vault", self.vault, "--payload-min-size", "1000", "--payload-auto-ratio", "0.5"),
             "only applies to the auto rule"),
            (("--vault", self.vault, "--no-payload", "--payload-auto-ratio", "0.5"),
             "only applies to the auto rule"),
            (("restore", "--remote", self.remote, "--into", self.case / "x", "--payload-auto-ratio", "0.5"), "does not apply to restore"),
            (("payload", "verify", "--remote", self.remote, "--payload-auto-ratio", "0.5"),
             "does not apply to payload verify"),
            (("payload", "gc",), "requires --remote"),
            (("restore", "--remote", self.remote, "--into", self.case / "x", "--payload-min-size", "1000"), "does not apply"),
        )
        for argv, needle in cases:
            with self.subTest(argv=argv), unittest.mock.patch.object(snap.run_settings, "remote_of_the_vault_here", return_value=None):
                rc, out, err = self.run_tool(*argv) if argv[0] in ("restore", "payload") \
                    else self.run_tool(self.src, *argv)
                self.assertEqual(rc, snap.EXIT_USAGE, out + err)
                self.assertIn(needle, err)

    def test_many_files_upload_in_parallel_and_all_land(self):
        contents = {}
        for i in range(12):
            data = os.urandom(1500 + i * 100)
            (self.src / f"par{i:02d}.bin").write_bytes(data)
            contents[f"par{i:02d}.bin"] = data
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        files = self.server_files()
        for data in contents.values():
            self.assertEqual(files[self.object_key(data)], data)
        self.assertIn("uploaded 14 object(s)", out)

    def test_a_failed_parallel_upload_names_the_file_and_resumes(self):
        for i in range(4):
            (self.src / f"fail{i}.bin").write_bytes(os.urandom(2000))
        self.stub.faults["upload"] = 500
        rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0)
        self.assertIn("payload upload(s) failed", out + err)
        self.assertIn("Run it again", out + err)          # nothing arrived
        del self.stub.faults["upload"]
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.object_count(), 6)

    def _refusing(self, data):
        """Every upload of *data* is refused; the other files arrive."""
        original = SeafileClient.upload_file

        def upload(client, rid, parent, name, content, *a, **kw):
            if name.startswith(_sha(data)):
                raise SeafileAPIError("HTTP 500 refused")
            return original(client, rid, parent, name, content, *a, **kw)

        return unittest.mock.patch.object(SeafileClient, "upload_file", upload)

    def test_a_run_that_fails_keeps_what_arrived(self):
        """W764: each run that failed uploaded every large file again, so a first backup that never went through in one run never ended."""
        self.assertEqual(self.snapshot()[0], 0)          # the repository has a log
        before = self.object_count()
        new = [os.urandom(2000 + 10 * i) for i in range(4)]
        for i, data in enumerate(new):
            (self.src / f"new{i}.bin").write_bytes(data)
        with self._refusing(new[0]), _one_upload_at_a_time():          # the smallest goes last
            for _run in range(3):
                rc, out, err = self.snapshot()
                self.assertNotEqual(rc, 0)
                self.assertIn("1 payload upload(s) failed", out + err)
                self.assertEqual(self.object_count(), before + 3)
                self.assertIn("does not upload them again" if _run == 0 else "Run it again", out + err)
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.object_count(), before + 4)
        rc, out, err, into = self.restore("after-failures")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual([(into / f"new{i}.bin").read_bytes() for i in range(4)], new)

    def test_a_run_that_fails_because_one_file_changes_keeps_the_others(self):
        self.assertEqual(self.snapshot()[0], 0)
        before = self.object_count()
        for i in range(3):
            (self.src / f"new{i}.bin").write_bytes(os.urandom(2000 + 10 * i))
        real = snap.payload_upload._unchanged
        with unittest.mock.patch.object(snap.payload_upload, "_unchanged", lambda source, rel, *a: rel != "new0.bin" and real(source, rel, *a)):
            for _run in range(2):
                rc, out, err = self.snapshot()
                self.assertNotEqual(rc, 0)
                self.assertIn("changed while the run was in progress", out + err)
                self.assertEqual(self.object_count(), before + 2)

    def test_a_run_that_fails_says_when_the_next_one_starts_over(self):
        first = max((self.big1, self.big2), key=len)
        last = self.big1 if first is self.big2 else self.big2
        with self._refusing(last), _one_upload_at_a_time():
            rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0)
        self.assertIn("Nothing was pushed to this repository yet, so the next run uploads everything again", out + err)
        self.assertEqual(self.snapshot()[0], 0)
        (self.src / "new.bin").write_bytes(os.urandom(5000))
        (self.src / "smaller.bin").write_bytes(refused := os.urandom(2000))
        for why, told in ((SeafileAPIError("HTTP 503"), "could not be listed (SeafileAPIError: HTTP 503), so the next run uploads it again"),
                          (LogError("a cleanup took it"), "could not be listed (LogError: a cleanup took it), so the next run uploads it again"),
                          (OutcomeUnknown("no answer"), "is not known (no answer); the next run uploads what is not")):
            with self._refusing(refused), _one_upload_at_a_time(), unittest.mock.patch("git_remote_seafile.repolog.commit", side_effect=why):
                rc, out, err = self.snapshot()
            self.assertNotEqual(rc, 0)
            self.assertIn(told, out + err)
            self.assertIn("HTTP 500 refused", out + err)          # why the run failed stays the first thing said
        real = snap.payload_upload._keep_what_arrived

        def with_the_log_out_of_sight(run):          # W775: one empty listing of the log's folder
            with unittest.mock.patch("git_remote_seafile.repolog.read_head", return_value=None):
                return real(run)

        with self._refusing(refused), _one_upload_at_a_time(), unittest.mock.patch.object(snap.payload_upload, "_keep_what_arrived", with_the_log_out_of_sight):
            rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0)
        self.assertNotIn("Nothing was pushed to this repository yet", out + err)
        self.assertIn("had a log when this run began and it cannot be seen now", out + err)

    def test_a_set_aside_branch_that_fails_does_not_stop_the_next(self):
        """Check of W764: the second was handed the list of what the first had stored, so its push was refused, for a reason that was not true."""
        self.assertEqual(self.snapshot()[0], 0)
        vault = self.vault / ".git" if (self.vault / ".git").is_dir() else self.vault
        base = _git(self.vault, "rev-parse", "refs/heads/snapshot").strip()
        contents = {}
        for tag in "ab":          # two snapshots that were never sent, each with files of its own
            for i in range(3):
                contents[f"{tag}{i}.bin"] = os.urandom(2000 + 10 * i)
                (self.src / f"{tag}{i}.bin").write_bytes(contents[f"{tag}{i}.bin"])
            with unittest.mock.patch.object(snap.remote_ops, "push_snapshot", side_effect=snap.common.SnapshotError("stopped before the push")):
                rc, out, err = self.snapshot()
            self.assertIn("stopped before the push", out + err)
            self.assertNotEqual(_git(self.vault, "rev-parse", "refs/heads/snapshot").strip(), base)
            _git(self.vault, "update-ref", f"refs/heads/snapshot-kept-{tag}", _git(self.vault, "rev-parse", "refs/heads/snapshot").strip())
            _git(self.vault, "update-ref", "refs/heads/snapshot", base)
            for i in range(3):          # the second snapshot does not have the files of the first
                os.replace(self.src / f"{tag}{i}.bin", self.case / f"{tag}{i}.bin")
        for name in contents:
            os.replace(self.case / name, self.src / name)          # as they were, times too
        before = self.object_count()

        def send() -> "tuple[bool, str]":
            from git_remote_seafile import payload2
            payload2.reset()
            said = io.StringIO()
            with unittest.mock.patch.dict(os.environ, self.env), contextlib.redirect_stderr(said), contextlib.redirect_stdout(said), _one_upload_at_a_time():
                return snap.remote_ops.push_kept_branches(vault, self.src, self.remote, "snapshot"), said.getvalue()

        with self._refusing(contents["a0.bin"]):
            ok, said = send()
        self.assertFalse(ok)
        self.assertIn("the set-aside branch snapshot-kept-a was not sent", said)
        self.assertIn("The 2 large file(s) that this run did store are listed", said)
        self.assertNotIn("snapshot-kept-b was not sent", said)
        self.assertTrue(self.remote_ref("refs/heads/snapshot-kept-b"))
        self.assertEqual(self.object_count(), before + 5)
        ok, said = send()
        self.assertTrue(ok, said)
        self.assertEqual(self.object_count(), before + 6)

    def test_a_small_push_first_lets_a_new_repository_keep_them(self):
        """The way out that the message and SNAPSHOT.md give."""
        small = self.src.parent / "small"
        env = {**os.environ, **self.env, "GIT_AUTHOR_NAME": "x", "GIT_AUTHOR_EMAIL": "x@example.invalid", "GIT_COMMITTER_NAME": "x", "GIT_COMMITTER_EMAIL": "x@example.invalid"}
        for args in (["init", "-q", str(small)], ["-C", str(small), "commit", "-q", "--allow-empty", "-m", "start"], ["-C", str(small), "push", "-q", self.remote, "HEAD:refs/heads/start"]):
            subprocess.run(["git", *args], check=True, env=env, capture_output=True)
        last = min((self.big1, self.big2), key=len)
        with self._refusing(last), _one_upload_at_a_time():
            for _run in range(2):
                self.assertNotEqual(self.snapshot()[0], 0)
                self.assertEqual(self.object_count(), 1)
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.object_count(), 2)


class PayloadHistoryReadTests(_PayloadFixture):
    """What retention reads to decide what is unused, and what it needs for that (ROADMAP S7)."""

    def test_the_vault_is_read_where_it_lies_not_copied_into_the_scratch_repository(self):
        self.assertEqual(self.snapshot()[0], 0)
        real, seen = snap.git, []
        vault = self.vault.resolve()     # the tool resolves it; macOS and Windows temp paths differ

        def spy(repo, work, args, **kwargs):
            vault_fetch = args[:2] == ["fetch", "-q"] and str(vault) in args
            before = real(repo, None, ["count-objects", "-v"], cwd=kwargs["cwd"]).stdout if vault_fetch else ""
            result = real(repo, work, args, **kwargs)
            if vault_fetch:
                after = real(repo, None, ["count-objects", "-v"], cwd=kwargs["cwd"]).stdout
                seen.append(((pathlib.Path(repo) / "objects" / "info" / "alternates").read_text(),
                             before == after))
            return result

        with unittest.mock.patch.object(snap.gitrun, "git", spy):
            rc, out, err = self.gc("--vault", self.vault)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("2 referenced object(s)", out)
        self.assertEqual(len(seen), 1, seen)
        self.assertIn((vault / ".git" / "objects").as_posix(), seen[0][0])
        self.assertTrue(seen[0][1], "fetching the vault copied objects into the scratch repository")

    def test_a_retention_run_that_cannot_hold_the_history_is_refused_before_the_fetch(self):
        self.assertEqual(self.snapshot()[0], 0)
        short = shutil._ntuple_diskusage(10 ** 12, 10 ** 12, 1024)
        with unittest.mock.patch.object(snap.shutil, "disk_usage", return_value=short):
            rc, out, err = self.gc("--payload-delete")
            self.assertEqual(rc, 1, out + err)
            self.assertIn("refusing to fetch the history", err)
            self.assertIn("--allow-low-disk", err)
            self.assertNotIn(f"{self.base}/gc-pending.json", self.server_files())
            rc, out, err = self.gc("--payload-delete", "--allow-low-disk")
        self.assertEqual(rc, 0, out + err)

    def test_verify_reads_the_same_history_and_is_refused_for_the_same_reason(self):
        """The check was only on `--payload-gc`; `--payload-verify` fetches the history too."""
        self.assertEqual(self.snapshot()[0], 0)
        short = shutil._ntuple_diskusage(10 ** 12, 10 ** 12, 1024)
        with unittest.mock.patch.object(snap.shutil, "disk_usage", return_value=short):
            rc, out, err = self.run_tool("payload", "verify", "all", "--remote", self.remote)
            self.assertEqual(rc, 1, out + err)
            self.assertIn("refusing to fetch the history", err)
            rc, out, err = self.run_tool(
                "payload", "verify", "all", "--remote", self.remote, "--allow-low-disk")
        self.assertEqual(rc, 0, out + err)

    def test_verify_does_not_read_every_older_manifest_for_a_list_it_never_prints(self):
        # fable-S2-7: --payload-verify asks for the newest snapshot, so it took the retention branch and
        # computed the paths that only older snapshots hold; one unreadable old manifest stopped it.
        self.assertEqual(self.snapshot()[0], 0)
        (self.src / "big1.bin").write_bytes(bytes(b ^ 0x02 for b in self.big1))
        self.assertEqual(self.snapshot()[0], 0)
        with unittest.mock.patch.object(snap.payload_history, "paths_only_in_older_snapshots",
                                        side_effect=AssertionError("read the older manifests")):
            rc, out, err = self.run_tool("payload", "verify", "all", "--remote", self.remote)
        self.assertEqual(rc, 0, out + err)

    # -- the state the delete decision rests on (REVIEW.af9e9e1 T2.1, T2.2, T8.1) -------


class CleanupReadsEveryRefOfTheLog(_PayloadFixture):
    """W310, W317: the fetch names what the log names, so a ref outside heads and tags, or two refs that differ in case only,
    neither stop the cleanup nor lose what they hold."""

    def cleanup_twice(self) -> None:
        self.age_objects()
        for _ in range(2):
            rc, out, err = self.gc("--payload-delete")
            self.assertEqual(rc, 0, out + err)

    def test_a_ref_outside_heads_and_tags_keeps_what_it_holds(self):
        self.assertEqual(self.snapshot()[0], 0)
        only = os.urandom(5000)
        (self.src / "only-there.bin").write_bytes(only)
        self.assertEqual(self.snapshot("--branch", "other")[0], 0)
        self.set_ref("refs/notes/keep", self.remote_ref("refs/heads/other"))
        self.drop_ref("refs/heads/other")
        kept = self.object_key(only)
        self.cleanup_twice()
        self.assertIn(kept, self.server_files())

    def test_two_branches_that_differ_in_case_only(self):
        self.assertEqual(self.snapshot()[0], 0)
        only = os.urandom(5000)
        (self.src / "only-there.bin").write_bytes(only)
        self.assertEqual(self.snapshot("--branch", "other")[0], 0)
        first = [tip for ref, tip in self.head().state.refs.items() if ref != "refs/heads/other"]
        self.set_ref("refs/heads/Other", first[0])
        kept = self.object_key(only)
        self.cleanup_twice()
        self.assertIn(kept, self.server_files())

    def test_a_ref_name_with_a_quote_a_hash_and_other_letters(self):
        """The names go into a config file, where each of these means something."""
        self.assertEqual(self.snapshot()[0], 0)
        tip = next(iter(self.head().state.refs.values()))
        self.set_ref('refs/heads/a"#;\u00e9', tip)
        self.cleanup_twice()

    def test_the_report_that_reads_only_the_vault_ignores_the_vaults_own_remote_refs(self):
        """It fetches nothing, so what lies under the vault's ``refs/remotes/remote/`` is not one of the log's refs."""
        self.assertEqual(self.snapshot()[0], 0)
        _git(self.vault, "update-ref", "refs/remotes/remote/main", "HEAD")
        history = snap.payload_gc_run._hashes_in_history(None, self.vault, wanted=dict(self.head().state.refs))
        self.assertEqual(history.tips, {})
        self.assertEqual(len(history.hashes), 2)

    def test_two_tags_that_differ_in_case_with_pruning_of_tags_switched_on(self):
        """``fetch.pruneTags`` adds ``refs/tags/*`` to a fetch of a named remote, which brings the names back."""
        self.assertEqual(self.snapshot()[0], 0)
        tip = next(iter(self.head().state.refs.values()))
        self.set_ref("refs/tags/v1", tip)
        self.set_ref("refs/tags/V1", tip)
        pruning = {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "fetch.prune", "GIT_CONFIG_VALUE_0": "true",
                   "GIT_CONFIG_KEY_1": "fetch.pruneTags", "GIT_CONFIG_VALUE_1": "true"}
        with unittest.mock.patch.dict(self.env, pruning):
            self.cleanup_twice()

    def test_a_ref_that_vanishes_before_the_fetch_stops_the_cleanup(self):
        """git refuses a named ref that is not there, so no set of used files is built without it."""
        self.assertEqual(self.snapshot()[0], 0)
        real = snap.payload_gc_run._name_the_refs
        with unittest.mock.patch.object(snap.payload_gc_run, "_name_the_refs",
                                        lambda repo, remote, refs: real(repo, remote, [*refs, "refs/heads/gone"])):
            rc, out, err = self.gc("--payload-delete")
        self.assertEqual(rc, 1, out + err)
        self.assertIn("failed", err)

    def test_verify_checks_the_objects_of_every_ref(self):
        self.assertEqual(self.snapshot()[0], 0)
        (self.src / "only-there.bin").write_bytes(os.urandom(5000))
        self.assertEqual(self.snapshot("--branch", "other")[0], 0)
        self.set_ref("refs/notes/keep", self.remote_ref("refs/heads/other"))
        self.drop_ref("refs/heads/other")
        rc, out, err = self.run_tool("payload", "verify", "all", "--remote", self.remote)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("verifying 3 of 3 object(s)", out)


class LostRefConsentTests(_PayloadFixture):
    """A consent to lose a snapshot ref names what is lost (design round 52).  Until 0.10.10 the flag a
    scheduled ``--payload-keep`` job must carry also accepted a deleted branch."""

    JOB = ("--payload-delete", "--payload-keep", "5", "--payload-accept-loss")

    def ref(self, name: str) -> str:
        return f"{self.base[: -len('/payload')]}/{name}"

    def other_branch(self) -> str:
        """Snapshot, then a second branch holding an object of its own; that object's key."""
        self.assertEqual(self.snapshot()[0], 0)
        only = os.urandom(5000)
        (self.src / "only-on-other.bin").write_bytes(only)
        rc, out, err = self.snapshot("--branch", "other")
        self.assertEqual(rc, 0, out + err)
        self.age_objects()
        return self.object_key(only)

    def options(self, err: str) -> "list[str]":
        """The printed options, split as a shell would."""
        return [word for line in err.splitlines() if line.strip().startswith("--payload-accept-rewrite ")
                for word in shlex.split(line.split("    (")[0])]

    def job(self, *extra: object) -> "tuple[int, str, str]":
        return self.gc(*self.JOB, *extra)

    def test_a_keep_job_stops_on_a_deleted_branch_and_nothing_is_touched(self):
        key = self.other_branch()
        self.assertEqual(self.job()[0], 0)
        self.drop_ref("refs/heads/other")
        before = self.server_files()
        for _ in range(2):
            rc, out, err = self.job()
            self.assertEqual(rc, 1, out + err)
            self.assertIn("refs/heads/other", err)
        self.assertIn(key, self.server_files())
        self.assertEqual(self.server_files(), before)

    def test_a_tag_moved_forward_is_a_lost_ref(self):
        """Snapshot history is linear, so the old tip stays an ancestor: it must not count as kept."""
        (self.src / "pinned.bin").write_bytes(os.urandom(5000))
        self.assertEqual(self.snapshot()[0], 0)
        key = self.object_key((self.src / "pinned.bin").read_bytes())
        self.stub.files[REPO_ID]
        self.set_ref("refs/tags/pin", self.remote_ref("refs/heads/snapshot"))
        (self.src / "pinned.bin").unlink()
        self.assertEqual(self.snapshot()[0], 0)
        self.age_objects()
        job = ("--payload-delete", "--payload-keep", "1", "--payload-accept-loss")
        self.assertEqual(self.gc(*job)[0], 0)
        self.set_ref("refs/tags/pin", self.remote_ref("refs/heads/snapshot"))
        rc, out, err = self.gc(*job)
        self.assertEqual(rc, 1, out + err)
        self.assertIn("refs/tags/pin", err)
        self.assertIn(key, self.server_files())

    def test_the_named_loss_is_accepted_once_and_the_value_cannot_stay(self):
        key = self.other_branch()
        self.assertEqual(self.job()[0], 0)
        self.drop_ref("refs/heads/other")
        option = self.options(self.job()[2])
        self.assertEqual(len(option), 2)
        rc, out, err = self.job(*option)
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(len(self.aside(key)), 1)
        rc, out, err = self.job(*option)                       # left in the job: it stops
        self.assertEqual(rc, 1, out + err)
        self.assertIn("matches no lost ref", err)

    def test_each_lost_ref_needs_its_own_value_even_at_one_snapshot(self):
        self.other_branch()
        self.stub.files[REPO_ID]
        self.set_ref("refs/tags/pin", self.remote_ref("refs/heads/other"))
        self.assertEqual(self.job()[0], 0)
        self.drop_ref("refs/tags/pin")
        first = self.options(self.job()[2])
        self.drop_ref("refs/heads/other")                # lost too before the value was used
        rc, out, err = self.job(*first)
        self.assertEqual(rc, 1, out + err)
        second = self.options(err)                             # only the one not yet named
        self.assertEqual(len(second), 2, err)
        both = first + second
        rc, out, err = self.job(*both)
        self.assertEqual(rc, 0, out + err)

    def test_a_report_names_the_option_and_json_carries_the_lost_ref(self):
        self.other_branch()
        self.assertEqual(self.job()[0], 0)
        self.drop_ref("refs/heads/other")
        rc, out, err = self.gc()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("--payload-accept-rewrite refs/heads/other=", out)
        rc, out, err = self.job("--json")
        self.assertEqual(rc, 1, out + err)
        lost = json.loads(out.strip().splitlines()[-1])["result"]["lost_refs"]
        self.assertEqual([item["ref"] for item in lost], ["refs/heads/other"])

    def test_the_printed_option_pastes_back_for_an_unusual_name(self):
        self.other_branch()
        self.stub.files[REPO_ID]
        name = "refs/tags/pin-\u00e9&(x)'"
        self.set_ref(name, self.remote_ref("refs/heads/other"))
        self.assertEqual(self.job()[0], 0)
        self.drop_ref(name)
        rc, out, err = self.job()
        self.assertEqual(rc, 1, out + err)
        option = self.options(err)
        self.assertEqual(option[1].rsplit("=", 1)[0], name, err)
        rc, out, err = self.job(option[0], f"'{option[1]}'")        # what cmd.exe passes for '...'
        self.assertEqual(rc, 0, out + err)

    def test_a_malformed_or_misplaced_value_is_a_usage_error(self):
        for value in ("refs/heads/x=123", "refs/heads/x", "x=" + "a" * 12, "refs/heads/x=" + "g" * 12):
            rc, out, err = self.gc("--payload-delete", "--payload-accept-rewrite", value)
            self.assertEqual(rc, 2, value + out + err)
        rc, out, err = self.gc("--payload-accept-rewrite", "refs/heads/x=" + "a" * 12)
        self.assertEqual(rc, 2, out + err)


class PayloadRetentionTests(_PayloadFixture):
    """gc and the second-round findings."""


    # -- retention (D9) ----------------------------------------------------------
    def test_gc_reports_and_changes_nothing_by_default(self):
        self.assertEqual(self.snapshot()[0], 0)
        orphan = self.orphan()
        seq = self.head().seq
        rc, out, err = self.gc()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("2 referenced object(s)", out)
        self.assertIn("unused : 1 object(s)", out)
        self.assertIn("report only", out)
        self.assertIn(orphan, self.server_files())
        self.assertEqual(self.head().seq, seq, "a report writes no entry")

    def test_gc_takes_out_of_use_first_and_deletes_only_a_month_later(self):
        self.assertEqual(self.snapshot()[0], 0)
        orphan = self.orphan()
        rc, out, err = self.gc("--payload-delete")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("took 1 unused object(s)", out)
        self.assertIn("protects only the snapshots of this machine", out)          # the vault note: another machine's unpushed snapshots are not seen
        self.assertIn(orphan, self.server_files(), "the file stays until the entry is a month old")
        self.assertEqual([r.kind for r in self.head().state.retired], ["removed", "replaced"])
        self.forget(10)          # the replaced index is due after a day; the object after a month
        self.assertIn(orphan, self.server_files())
        self.forget(31)
        self.assertNotIn(orphan, self.server_files())
        self.assertEqual(self.object_count(), 2)

    def test_a_short_listing_never_takes_a_referenced_name_out_of_the_index(self):
        """W1 (class D): a stale or short listing of the object folders must not make a cleanup drop what snapshots need."""
        self.assertEqual(self.snapshot()[0], 0)
        real = SeafileClient.list_dir

        def short(client, rid, path="/", **kw):
            return [] if "/payload2/" in path else real(client, rid, path, **kw)

        def names():
            from git_remote_seafile import payload2
            client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
            head = self.head()
            listing = payload2.read_listing(client, client.get_repo_id("testlib"), self.base[: -len("/payload")], head.state.indexes)
            return {n for ns in listing.names.values() for n in ns}

        before = names()
        self.assertEqual(len(before), 2)
        with unittest.mock.patch.object(SeafileClient, "list_dir", short):
            rc, out, err = self.gc("--payload-delete")
        self.assertEqual(rc, 3, out + err)          # the short listing makes referenced objects look missing, which is said
        self.assertEqual(names(), before)
        self.forget(31)
        self.assertEqual(self.object_count(), 2)

    def test_forget_deletes_the_list_files_and_leaves_what_an_index_lists(self):
        orphan = self._marked_orphan()
        lists = lambda: [k for k in self.server_files() if k.startswith("/pvault/lists2/") and ("removed-" in k or "replaced-" in k)]
        self.assertTrue(lists())
        self.forget(31)
        self.assertNotIn(orphan, self.server_files())
        self.assertEqual(lists(), [], "a list file goes after the names in it")
        self.assertEqual(self.head().state.retired, ())

    def test_sweep_deletes_uploads_and_index_files_no_entry_names_below_the_floor(self):
        """3.6.6: an upload or an index file that started below the floor and that no entry names is a killed run's."""
        from git_remote_seafile import gc2, payload2
        self.assertEqual(self.snapshot()[0], 0)
        self.set_seen({})          # entries after the one the killed run started from: the floor rises to the newest old entry
        self.set_seen({})
        sha = _sha(b"killed run")
        stray = f"{self.objects}/{sha[:2]}/{sha}-0-0badc0de"
        self.stub.files[REPO_ID][stray] = b"killed run"
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        rid, repo = client.get_repo_id("testlib"), self.base[: -len("/payload")]
        lost_index = payload2.write_index(client, rid, repo, 0, [f"{sha}-0-0badc0de"])
        self.assertIn(f"/pvault/lists2/{lost_index.name}", self.server_files())
        before = self.object_count()
        gc2.sweep(client, rid, repo, gc2.Report(), now=time.time() + 100 * DAY)
        self.assertNotIn(stray, self.server_files())
        self.assertNotIn(f"/pvault/lists2/{lost_index.name}", self.server_files())
        self.assertEqual(self.object_count(), before - 1, "what an index lists stays")
        young = f"{self.objects}/{sha[:2]}/{sha}-999999-0badc0de"
        self.stub.files[REPO_ID][young] = b"killed run"
        gc2.sweep(client, rid, repo, gc2.Report(), now=time.time() + 100 * DAY)
        self.assertIn(young, self.server_files(), "started above the floor: not swept")

    def test_an_upload_no_index_lists_is_left_alone_and_said(self):
        """A run that is still working has uploaded what no index lists yet: a cleanup must not touch it."""
        self.assertEqual(self.snapshot()[0], 0)
        sha = _sha(b"in flight")
        key = f"{self.objects}/{sha[:2]}/{sha}-9-0badc0de"
        self.stub.files[REPO_ID][key] = b"in flight"
        rc, out, err = self.gc("--payload-delete")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("unnamed: 1 file(s)", out)
        self.assertIn(key, self.server_files())
        self.forget(31)
        self.assertIn(key, self.server_files())

    def test_an_object_taken_out_of_use_stays_when_an_index_names_it_again(self):
        orphan = self._marked_orphan()
        name = orphan.rsplit("/", 1)[-1]
        from git_remote_seafile import payload2, repolog
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        rid, repo = client.get_repo_id("testlib"), self.base[: -len("/payload")]
        listed = payload2.write_index(client, rid, repo, 50, [name])
        self._log(lambda state: repolog.State(**{**state.__dict__, "indexes": state.indexes + (listed,)}))
        notes = self.forget(31).notes or []
        self.assertIn(orphan, self.server_files(), "a name an index lists is never deleted")
        self.assertTrue([n for n in notes if n.endswith(f"{name} is left alone: it is named by an index")], notes)
        self.assertFalse([r for r in self.head().state.retired if r.kind == "deleting"], "a name left alone on purpose keeps its list for ever")

    def test_a_server_whose_date_header_runs_ahead_of_its_listed_times_deletes_nothing_early(self):
        """Class E: the month is read from the server's listed time on the entry's file; "now" must be in the same clock domain.  A node whose
        ``Date`` header is a month ahead of the times it lists (F25, F29) must not make the cleanup's files due."""
        orphan = self._marked_orphan()
        self.stub.faults["date_skew"] = 40 * DAY
        self.addCleanup(self.stub.faults.pop, "date_skew", None)
        self.forget()
        self.assertIn(orphan, self.server_files(), "a Date a month ahead of the listed times made a fresh retirement due")

    def test_a_server_and_a_machine_that_agree_delete_after_the_month_in_two_entries(self):
        """A month is over only when the server's times and this machine's clock say so (A9 of the second review round); no witness entry is written."""
        self.stub.clock = int(time.time())
        self.addCleanup(setattr, self.stub, "clock", None)
        orphan = self._marked_orphan()
        seq = self.head().seq
        self.stub.clock += 31 * DAY
        later = time.time() + 31 * DAY
        with unittest.mock.patch("time.time", lambda: later):
            report = self.forget()
        self.assertNotIn(orphan, self.server_files())
        self.assertEqual(self.head().seq, seq + 2, "one entry makes the list 'deleting', one drops it: no witness")
        self.assertEqual(report.notes, None)

    def test_a_server_node_that_stepped_a_month_ahead_cannot_make_a_month_pass_alone(self):
        """One node serves both the Date header and the listed time of what it writes (the round 2 probe): this machine's clock still says it is fresh."""
        orphan = self._marked_orphan()
        self.stub.clock = int(time.time())
        self.addCleanup(setattr, self.stub, "clock", None)
        self.stub.clock += 40 * DAY
        self.forget()
        self.assertIn(orphan, self.server_files())

    def test_a_local_clock_jump_deletes_nothing(self):
        """The age of an entry is the server's time on its file, not this machine's clock."""
        orphan = self._marked_orphan()
        later = time.time() + 30 * DAY
        # The stub's server runs in this process: give it a clock of its own, or the jump moves it too.
        self.stub.clock = int(time.time())
        self.addCleanup(setattr, self.stub, "clock", None)
        with unittest.mock.patch("time.time", lambda: later):
            self.forget()
        self.assertIn(orphan, self.server_files())

    def test_a_delete_by_a_non_owner_on_pro_is_refused_and_a_report_still_runs(self):
        """ROADMAP B2: an invisible folder hides snapshots from a non-owner's history."""
        self.assertEqual(self.snapshot()[0], 0)
        orphan = self.orphan()
        self.stub.faults.update(pro_server=1, owner="someone-else@example.com")
        pack_reads: list[str] = []
        hook = (lambda p: ".pack" in p, lambda: pack_reads.append("read"))
        self.stub.get_hooks.append(hook)
        self.addCleanup(self.stub.get_hooks.remove, hook)
        rc, out, err = self.gc("--payload-delete")
        self.assertNotEqual(rc, 0, out + err)
        self.assertEqual(pack_reads, [], "the refusal came after the history was downloaded (E1)")
        self.assertIn("is not the library's owner", out + err)
        self.assertIn("run it as the library's owner", out + err)
        self.assertIn(orphan, self.server_files())
        rc, out, err = self.gc()
        self.assertEqual(rc, 0, out + err)

    def test_a_report_by_a_non_owner_on_pro_says_its_count_may_be_too_high(self):
        """ROADMAP Z34: the history a non-owner reads may lack a hidden folder's refs, so
        objects only those refs reach are printed as unused.  The report says so; the owner,
        Community Edition and the routine report after a push stay quiet."""
        self.assertEqual(self.snapshot()[0], 0)
        rc, out, err = self.gc()
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("may count live objects as unused", out + err)
        self.stub.faults.update(pro_server=1, owner="someone-else@example.com")
        rc, out, err = self.gc()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("may count live objects as unused", out)
        self.assertIn("is not the library's owner", out)
        rc, out, err = self.snapshot()
        self.assertNotIn("may count live objects as unused", out + err)
        self.stub.faults.update(owner="self")
        rc, out, err = self.gc()
        self.assertNotIn("may count live objects as unused", out + err)

    def test_a_delete_run_removes_what_a_killed_link_probe_left(self):
        """ROADMAP B4: a run killed during the link probe left a 16 MiB ``probe-*`` in
        ``objects/`` for good, where no payload tool reads.  A delete run now removes one
        a day old; the stub stamps every listing with now, so the age bound is lowered."""
        self.assertEqual(self.snapshot()[0], 0)
        debris = f"{self.objects}/probe-0a1b2c3d-1.part-0a1b2c3d"
        lookalike = f"{self.objects}/probe-notes.txt"
        self.stub.files[REPO_ID][debris] = b"x" * 1024
        self.stub.files[REPO_ID][lookalike] = b"mine"
        objects_before = self.object_count() - 2
        with unittest.mock.patch.object(snap.placement, "_PROBE_DEBRIS_SECONDS", -1):
            rc, out, err = self.gc("--payload-delete")
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn(debris, self.server_files())
        self.assertIn(lookalike, self.server_files(), "a name the probe does not make is not touched")
        self.assertIn("killed link probe", out)
        self.assertEqual(self.object_count() - 1, objects_before)

    def test_the_probe_sweep_takes_only_old_probe_files(self):
        now = 10_000_000.0

        class Fake:
            deleted: list[str] = []

            def get_server_time(self):
                return now

            def remove_leftover(self, rid, path, **kw):
                self.deleted.append(path.rsplit("/", 1)[-1])
                return True

        name = "probe-0a1b2c3d-2.part-0a1b2c3d"
        entries = [
            {"type": "file", "name": name, "mtime": now - 2 * DAY},                     # taken
            {"type": "file", "name": "probe-0a1b2c3d-3.part-0a1b2c3d", "mtime": now - 60},  # running
            {"type": "file", "name": "probe-0a1b2c3d-4.part-0a1b2c3d", "mtime": True},
            {"type": "file", "name": "probe-0a1b2c3d-5.part-0a1b2c3d"},
            {"type": "file", "name": "probe-0a1b2c3d-6.part-0a1b2c3d", "mtime": 0},   # gemini G4.1b
            {"type": "file", "name": "probe-0a1b2c3d-7.part-0a1b2c3d", "mtime": -5.0},
            {"type": "dir", "name": name, "mtime": now - 2 * DAY},
            {"type": "file", "name": "PROBE-0a1b2c3d-1.part-0a1b2c3d", "mtime": now - 2 * DAY},
            {"type": "file", "name": "ab" * 32, "mtime": now - 2 * DAY},
        ]
        fake = Fake()
        self.assertEqual(snap.sweep_probe_debris(fake, "rid", "/v/payload/objects", entries), 1)
        self.assertEqual(fake.deleted, [name])

    def test_a_marker_that_does_not_read_back_says_so(self):
        """The upload's 2xx is not evidence the baseline landed (S3 write half)."""
        import contextlib
        import io

        class Fake:
            def mkdir_p(self, rid, base):
                pass

            def upload_file(self, rid, base, name, body, replace):
                return True

            def get_file_text(self, rid, path):
                return "{}"   # anything but what was written

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            snap.payload_guards._write_json_marker(Fake(), "r", "/base", "gc-verified.json", {"at": 1})
        self.assertIn("did not read back as what was written", err.getvalue())

    def test_a_baseline_that_reads_back_as_missing_is_warned_about(self):
        """gemini-S2-4: get_file_text answers None for a 404, which is an upload that did not land."""
        import contextlib
        import io

        class Fake:
            def mkdir_p(self, rid, base):
                pass

            def upload_file(self, rid, base, name, body, replace):
                return True

            def get_file_text(self, rid, path):
                return None

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            snap.payload_guards._write_json_marker(Fake(), "r", "/base", "gc-verified.json", {"at": 1})
        self.assertIn("did not read back as what was written", err.getvalue())

    def test_the_manifest_records_the_ratio_that_produced_it(self):
        """The auto cut-off travels beside the rule it belongs to (ROADMAP T6)."""
        rc, out, err = self.bare()
        self.assertEqual(rc, 0, out + err)
        manifest = json.loads(_git(self.vault, "show", "snapshot:.seafile-payload/manifest.json"))
        self.assertEqual(manifest["rule"], "auto")
        self.assertEqual(manifest["ratio"], 0.9)

    def test_a_manifest_ratio_that_is_not_one_is_refused(self):
        """The field feeds the cross-machine guard, so it is validated."""
        dest = self.case / "dest"
        dest.mkdir()
        with self.assertRaises(snap.SnapshotError):
            snap.check_manifest_shape({"format": 2, "files": [], "ratio": 1.5})
        with self.assertRaises(snap.SnapshotError):
            snap.check_manifest_shape({"format": 2, "files": [], "ratio": "0.9"})
        # A genuine value passes.
        snap.check_manifest_shape({"format": 2, "files": [], "ratio": 0.5})

    def test_a_fresh_vault_is_refused_when_the_remote_used_another_ratio(self):
        """A fresh vault adopts the remote's auto cut-off instead of moving files between git and payload."""
        self.assertEqual(self.bare("--payload-auto-ratio", "0.5")[0], 0)
        manifest = json.loads(_git(self.vault, "show", "snapshot:.seafile-payload/manifest.json"))
        self.assertEqual(manifest["ratio"], 0.5)
        fresh_vault = self.case / "fresh-ratio"
        rc, out, err = self.bare(vault=fresh_vault)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("Note: adopting this remote's payload auto cut-off (0.5).", out + err)
        adopted = json.loads(_git(fresh_vault, "show", "snapshot:.seafile-payload/manifest.json"))
        self.assertEqual(adopted["ratio"], 0.5)
        self.assertEqual(_git(fresh_vault, "config", "--get", "snapshot.payloadratio").strip(), "0.5")
        # A vault that remembers its own ratio keeps its choice.
        other = self.case / "chose-ratio"
        rc, out, err = self.bare("--payload-auto-ratio", "0.9", vault=other)
        self.assertEqual(rc, 0, out + err)

    def test_a_cache_written_by_another_machine_is_not_trusted(self):
        """The cache is per-machine (PAYLOAD D6); the file can be shared.

        An entry's validity depends on the writing machine's clock and its
        probe of the share clock, so a reader on another machine hashes
        everything again and says so (REVIEW.iq3_s D5).
        """
        self.assertEqual(self.snapshot()[0], 0)
        cache_path = self.vault / ".git" / "payload-cache.json"
        cache = json.loads(cache_path.read_text())
        cache["machine"] = "other-machine/0x1a2b"
        cache_path.write_text(json.dumps(cache))
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("written by another machine", out + err)
        self.assertEqual(out.count("hashing ["), 2, out)

    def test_a_legacy_flat_cache_is_still_adopted(self):
        """A cache an older tool wrote has no stamp; its entries are kept."""
        for path in (self.src / "big1.bin", self.src / "sub" / "big2.bin"):
            os.utime(path, ns=(OLD_NS, OLD_NS))   # far older than any window
        self.assertEqual(self.snapshot()[0], 0)
        cache_path = self.vault / ".git" / "payload-cache.json"
        cache = json.loads(cache_path.read_text())
        cache_path.write_text(json.dumps(cache["entries"]))   # the pre-0.9.14 shape
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(out.count("hashing ["), 0, out)
        self.assertEqual(out.count("written by another machine"), 0)

    def test_a_report_records_nothing_and_a_delete_run_records_the_tips_in_the_head(self):
        """The tips a cleanup saw are what the next one compares against (ROADMAP S2); they live in the log's head,
        written by the cleanup's own entry, so no machine and no side file holds the fence."""
        self.assertEqual(self.snapshot()[0], 0)
        self.assertIsNone(self.head().state.seen)
        rc, out, err = self.gc()   # report only
        self.assertEqual(rc, 0, out + err)
        self.assertIsNone(self.head().state.seen, "a report writes no entry")
        self.orphan()
        rc, out, err = self.gc("--payload-delete")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("there is no record of the branches and tags", out, "the lost-history check is off on this run, and it is said")
        seen = self.head().state.seen
        self.assertEqual(self.seen_tips().get("refs/heads/snapshot"), self.remote_ref("refs/heads/snapshot"))
        # The weekly vault-only report after a push must not rewrite the record.
        _git(self.vault, "config", "snapshot.payloadgcreport", str(time.time() - 8 * 86400))
        (self.src / "small.txt").write_bytes(b"force a snapshot\n")
        self.assertEqual(self.snapshot()[0], 0)
        self.assertEqual(self.head().state.seen, seen, "the vault-only report rewrote the record")

    def test_a_report_that_may_not_see_the_whole_history_seeds_no_baseline(self):
        """gemini-4-hydrogen-E6 (review 134c8af): a Pro non-owner's report goes on, and a baseline
        written from tips that miss the hidden branches made a later rewrite there invisible."""
        import unittest.mock

        self.assertEqual(self.snapshot()[0], 0)
        with unittest.mock.patch(
            "git_remote_seafile.client.SeafileClient.hidden_history_risk",
            return_value="a folder permission hides part of this library from this account",
        ):
            rc, out, err = self.gc()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("may count live objects as unused", out)
        self.assertIsNone(self.head().state.seen)

    def test_a_snapshot_that_lands_while_gc_is_deciding_loses_nothing(self):
        """The 0.10.9 loss: gc read the refs, another machine pushed a snapshot reusing the object
        and checked it was there, and gc then deleted it.  In 0.12 the cleanup's one entry is checked against
        the head it read: a push that landed in between stops it, and nothing is taken out of use."""
        self.assertEqual(self.snapshot()[0], 0)
        reuse = os.urandom(2500)
        key = self.orphan(reuse)
        real, done = snap.payload_gc_run._hashes_in_history, {}

        def read_then_another_machine_snapshots(*args, **kwargs):
            history = real(*args, **kwargs)                  # gc has decided from the old refs
            if not done:
                done["x"] = None
                (self.src / "reuse.bin").write_bytes(reuse)
                done["writer"] = self.snapshot()
            return history

        with unittest.mock.patch.object(snap.payload_gc_run, "_hashes_in_history", read_then_another_machine_snapshots):
            rc, out, err = self.gc("--payload-delete")
        self.assertEqual(done["writer"][0], 0, done["writer"])
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("the repository changed while the cleanup was working out what is unused", out + err)
        self.assertEqual(self.aside(key), [], "nothing was taken out of use")
        rc, out, err, into = self.restore("while-gc-decided")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((into / "reuse.bin").read_bytes(), reuse)
        rc, out, err = self.gc("--payload-delete")           # run again: the object is in use now
        self.assertEqual(rc, 0, out + err)
        self.forget(31)
        self.assertIn(key, self.server_files())

    def test_a_restore_takes_an_object_a_cleanup_took_out_of_use_from_its_retired_copy(self):
        """W8: a month's notice means the bytes are still there; a snapshot that needs them is restorable."""
        from git_remote_seafile import lists2, payload2, repolog
        self.assertEqual(self.snapshot()[0], 0)
        key = self.object_key(self.big1)
        name = key.rsplit("/", 1)[-1]
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        rid, repo = client.get_repo_id("testlib"), self.base[: -len("/payload")]
        head = repolog.read_head(client, rid, repo)
        listing = payload2.read_listing(client, rid, repo, head.state.indexes)
        keep = sorted({n for names in listing.names.values() for n in names} - {name})
        index = payload2.write_index(client, rid, repo, head.top + 1, keep)
        removed = lists2.write_list(client, rid, repo, "removed", head.top + 1, [f"payload2/{name[:2]}/{name}"])

        def change(state):
            return repolog.State(**{**state.__dict__, "indexes": (index,),
                                    "retired": state.retired + (repolog.Retired(removed[0], removed[1], "removed", head.top + 1),)})
        self._log(change)
        rc, out, err, into = self.restore("from-retired")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((into / "big1.bin").read_bytes(), self.big1)

    def test_an_object_that_vanishes_between_the_check_and_the_push_is_said_and_the_next_run_stores_it_again(self):
        """In 0.12 a cleanup only retires (the file stays a month), so a vanished object is damage from outside.  The entry that
        lists it has landed: the run says so and fails, and the next snapshot uploads the bytes under a new name."""
        self.assertEqual(self.snapshot()[0], 0)
        victim = self.object_key(self.big1)
        (self.src / "note.txt").write_bytes(b"a change so there is something to push\n")
        real_push = snap.push_snapshot

        def push_then_lose_an_object(*args, **kwargs):
            result = real_push(*args, **kwargs)
            self.stub.files[REPO_ID].pop(victim, None)
            return result

        with unittest.mock.patch.object(snap.remote_ops, "push_snapshot", push_then_lose_an_object):
            rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("big1.bin", out + err)
        self.assertIn("a restore of the snapshots that name them would fail", out + err)
        (self.src / "note.txt").write_bytes(b"and another\n")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        rc, out, err, into = self.restore("after-vanish")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((into / "big1.bin").read_bytes(), self.big1)

    def test_an_object_taken_out_of_use_is_uploaded_again_when_a_snapshot_needs_it(self):
        """No revive in the first build: a writer never moves a retired name back; it uploads under a new name
        and the retired copy goes a month later."""
        self.assertEqual(self.snapshot()[0], 0)
        reuse = os.urandom(2500)
        key = self.orphan(reuse)
        self.assertEqual(self.gc("--payload-delete")[0], 0)
        (self.src / "reuse.bin").write_bytes(reuse)
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn(key, self.server_files())
        sha = _sha(reuse)
        self.assertEqual(len([k for k in self.server_files() if f"/{sha}-" in k]), 2, "uploaded again under a new name")
        self.forget(31)
        self.assertNotIn(key, self.server_files(), "the retired copy goes after its month")
        self.assertEqual(len([k for k in self.server_files() if f"/{sha}-" in k]), 1)
        rc, out, err, into = self.restore("again")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((into / "reuse.bin").read_bytes(), reuse)

    def test_a_push_after_a_cleanup_took_an_unpushed_snapshots_object_out_of_use_loses_nothing(self):
        """Round 51 F1: the snapshot was not pushed when the cleanup looked, and its file changed since."""
        self.assertEqual(self.snapshot()[0], 0)
        reuse = os.urandom(2500)
        key = self.orphan(reuse)
        (self.src / "reuse.bin").write_bytes(reuse)
        with unittest.mock.patch.object(snap.remote_ops, "push_snapshot", side_effect=snap.SnapshotError("net down")):
            self.assertNotEqual(self.snapshot()[0], 0)
        self.assertEqual(self.gc("--payload-delete")[0], 0)
        self.assertEqual(len(self.aside(key)), 1)
        (self.src / "reuse.bin").write_bytes(os.urandom(2600))
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("bringing back 1 payload object(s) that a cleanup took out of use", out)     # W2: the retired copy is the only source
        self.assertEqual(self.head().state.lost, (), "nothing is recorded as lost while a retired copy holds the bytes")
        self.forget(31)
        sha = _sha(reuse)
        self.assertTrue([k for k in self.server_files() if f"/{sha}-" in k], "the bytes the earlier snapshot needs are still held")

    def test_a_copy_that_cannot_be_fetched_is_not_recorded_as_lost(self):
        """W112: the same state, and the download of the retired copy fails: nothing may be called lost."""
        self.assertEqual(self.snapshot()[0], 0)
        reuse = os.urandom(2500)
        key = self.orphan(reuse)
        (self.src / "reuse.bin").write_bytes(reuse)
        with unittest.mock.patch.object(snap.remote_ops, "push_snapshot", side_effect=snap.SnapshotError("net down")):
            self.assertNotEqual(self.snapshot()[0], 0)
        self.assertEqual(self.gc("--payload-delete")[0], 0)
        self.assertEqual(len(self.aside(key)), 1)
        (self.src / "reuse.bin").write_bytes(os.urandom(2600))
        from git_remote_seafile.client import SeafileClient
        with unittest.mock.patch.object(SeafileClient, "download_file_to", side_effect=ConnectionError("dropped")), \
                unittest.mock.patch.object(snap.payload_restore, "_DOWNLOAD_WAITS", (0.0,)):
            rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("could not be fetched", out + err)
        self.assertEqual(self.head().state.lost, ())

    def test_a_cleanup_whose_entry_may_not_have_landed_deletes_nothing(self):
        """The one entry is the only thing a cleanup writes; when its outcome is unknown nothing is deleted
        until a later `gc` reads which way it went (class B)."""
        from git_remote_seafile import repolog
        self.assertEqual(self.snapshot()[0], 0)
        self.orphan()
        before = sorted(self.server_files())
        with unittest.mock.patch.object(repolog, "commit", side_effect=repolog.OutcomeUnknown("the reply was lost")):
            rc, out, err = self.gc("--payload-delete")
        self.assertNotEqual(rc, 0)
        self.assertIn("nothing is deleted until a later `gc` reads which", out + err)
        self.assertEqual([k for k in sorted(self.server_files()) if not k.startswith("/pvault/lists2/")],
                         [k for k in before if not k.startswith("/pvault/lists2/")])

    def test_a_cleanup_that_meets_a_newer_log_says_it_and_deletes_nothing(self):
        """Round 10 review, F6 (R10-7): the cleanup's commit raised ``LogError`` out of the command as a traceback."""
        from git_remote_seafile import repolog
        self.assertEqual(self.snapshot()[0], 0)
        self.orphan()
        before = sorted(self.server_files())
        with unittest.mock.patch.object(repolog, "commit", side_effect=repolog.FloorPassed("the floor rose")):
            rc, out, err = self.gc("--payload-delete")
        self.assertNotEqual(rc, 0)
        self.assertNotIn("Traceback", out + err)
        self.assertIn("nothing was taken out of use", out + err)
        self.assertEqual([k for k in sorted(self.server_files()) if not k.startswith("/pvault/lists2/")],
                         [k for k in before if not k.startswith("/pvault/lists2/")])

    def test_gc_protects_the_objects_of_an_unpushed_local_snapshot(self):
        self.assertEqual(self.snapshot()[0], 0)
        s2 = os.urandom(6000)
        (self.src / "big1.bin").write_bytes(s2)
        with unittest.mock.patch.object(snap.remote_ops, "push_snapshot", side_effect=snap.SnapshotError("net down")):
            self.assertNotEqual(self.snapshot()[0], 0)
        key = self.object_key(s2)
        self.assertIn(key, self.server_files())
        self.gc("--payload-delete", "--vault", self.vault)
        self.forget(31)
        self.assertIn(key, self.server_files(), "the local vault's snapshot must protect its object")
        # An upload no index lists yet is nobody's to clean up (0.12): without --vault it is left alone too.
        # It is swept only when it started below the floor, 90 days of log entries back (3.6.6).
        self.gc("--payload-delete")
        self.forget(31)
        self.assertIn(key, self.server_files())

    def test_gc_will_not_run_with_a_vault_that_is_not_one(self):
        self.assertEqual(self.snapshot()[0], 0)
        rc, out, err = self.gc("--vault", self.case / "no-such-vault")
        self.assertNotEqual(rc, 0)
        self.assertIn("is not a vault", out + err)

    def test_gc_leaves_names_that_are_not_objects_alone(self):
        self.assertEqual(self.snapshot()[0], 0)
        stranger = f"{self.objects}/ab/not-a-hash.txt"
        part = f"{self.objects}/ab/{'c' * 64}.bak"   # looks like an object, is not one
        self.stub.files[REPO_ID][stranger] = b"x"
        self.stub.files[REPO_ID][part] = b"y"
        self.gc("--payload-delete")
        self.forget(31)
        self.assertIn(stranger, self.server_files())
        self.assertIn(part, self.server_files())
        rc, out, err = self.gc()
        self.assertIn("unnamed: 2 file(s)", out)
        self.assertIn("unused : 0 object(s)", out)

    def test_gc_refuses_when_a_ref_is_a_conflict_copy(self):
        self.assertEqual(self.snapshot()[0], 0)
        self.stub.files[REPO_ID]["/pvault/refs/heads/snapshot (SFConflict a@b 2026-10-13)"] = b"0" * 40
        rc, out, err = self.gc("--payload-delete")
        self.assertNotEqual(rc, 0)
        self.assertIn("conflict copies", out + err)

    def test_gc_refuses_when_a_ref_folder_carries_the_conflict_marker(self):
        """gemini-4-hydrogen-2-B3: the marker was looked for on files only."""
        self.assertEqual(self.snapshot()[0], 0)
        self.stub.files[REPO_ID]["/pvault/refs/heads/team (SFConflict a@b 2026-10-13)/snapshot"] = b"0" * 40
        rc, out, err = self.gc("--payload-delete")
        self.assertNotEqual(rc, 0)
        self.assertIn("conflict copies", out + err)

    def test_gc_refuses_when_a_ref_is_a_numbered_copy(self):
        """A snapshot reachable only from `snapshot (1)` looked unused (review of the 0.12 port, 2026-12-11)."""
        self.assertEqual(self.snapshot()[0], 0)
        self.stub.files[REPO_ID]["/pvault/refs/heads/snapshot (1)"] = b"0" * 40
        rc, out, err = self.gc("--payload-delete")
        self.assertNotEqual(rc, 0)
        self.assertIn("numbered copies", out + err)
        self.assertIn("refs/heads/snapshot (1)", out + err, "the copy is named")
        self.assertIn(f"git-remote-seafile upgrade {self.remote}", out + err, "and so is a safe remedy")
        self.assertNotIn("<url>", out + err)

    def test_a_remedy_names_the_address_wherever_the_snapshot_tool_says_it(self):
        """The upgrade and repair hints printed ``<url>``: the cleanup's own, and one that reaches the tool from the package."""
        from git_remote_seafile import lists2, repolog, upgrade2
        self.assertEqual(self.snapshot()[0], 0)
        repair = f"git-remote-seafile repair {self.remote}"
        with unittest.mock.patch.object(lists2, "read_seen", side_effect=ValueError("torn")):
            rc, out, err = self.gc("--payload-delete")
            self.assertNotEqual(rc, 0)
            self.assertIn(repair, out + err)
            self.assertNotIn("<url>", out + err)
        with unittest.mock.patch.object(repolog, "writer_head", return_value=None), \
                unittest.mock.patch.object(upgrade2, "describe", return_value=("old", [])):          # both looks at the log agree
            rc, out, err = self.gc("--payload-delete")
        self.assertIn(f"git-remote-seafile upgrade {self.remote}", out + err)
        with unittest.mock.patch.object(repolog, "read_head", side_effect=repolog.LogError("run 'git-remote-seafile doctor <url>'")):
            rc, out, err = self.run_tool("payload", "verify", "--remote", self.remote)
        self.assertNotEqual(rc, 0)
        self.assertIn(f"git-remote-seafile doctor {self.remote}", out + err)

    def test_the_weekly_report_that_is_skipped_names_the_address(self):
        said = io.StringIO()
        with unittest.mock.patch.object(snap.payload_gc_run, "payload_gc", side_effect=snap.SnapshotError("run 'git-remote-seafile upgrade <url>'")), \
                unittest.mock.patch.object(snap.run_settings, "_read_config_key", return_value="1"), \
                unittest.mock.patch.object(snap.gitrun, "_run"), contextlib.redirect_stdout(said):
            snap.payload_cli.maybe_report_payload_gc(self.case, self.case, self.remote)
        self.assertIn(f"git-remote-seafile upgrade {self.remote}", said.getvalue())

    def test_gc_refuses_a_history_it_cannot_read(self):
        self.assertEqual(self.snapshot()[0], 0)
        # A manifest of a format this tool does not know, committed to the local
        # vault (as a newer tool on another machine would push it).
        bad = json.dumps({"format": 3, "entries": []}).encode()
        gd = str(self.vault / ".git")
        blob = subprocess.run(["git", f"--git-dir={gd}", "hash-object", "-w", "--stdin"],
                              input=bad, capture_output=True, check=True).stdout.decode().strip()
        env = dict(os.environ, GIT_INDEX_FILE=str(self.vault / ".git" / "tmp-index"),
                   GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@e")
        def plumbing(*args, **kw):
            return subprocess.run(["git", f"--git-dir={gd}", *args], env=env, capture_output=True,
                                  check=True, **kw).stdout.decode().strip()
        plumbing("read-tree", "snapshot")
        plumbing("update-index", "--add", "--cacheinfo", f"100644,{blob},.seafile-payload/manifest.json")
        tree = plumbing("write-tree")
        commit = plumbing("commit-tree", tree, "-p", "snapshot", "-m", "from the future")
        plumbing("update-ref", "refs/heads/snapshot", commit)
        orphan = self.orphan()
        rc, out, err = self.gc("--payload-delete", "--vault", self.vault)
        self.assertNotEqual(rc, 0)
        self.assertIn("format 3", out + err)
        self.assertIn(orphan, self.server_files())

    # -- round 2: findings of the second review round ---------------------------
    def test_a_retried_chunk_cannot_hide_an_edit_between_attempts(self):
        # The uploader reads the file again on a retry; the digest of the first
        # attempt must not vouch for what the second attempt sent.
        original = SeafileClient.upload_file
        target = self.src / "big1.bin"
        stat = target.stat()
        altered = bytes(b ^ 0x33 for b in self.big1)
        state = {"done": False}

        def read_edit_then_upload(client, rid, parent, name, content, *a, **kw):
            if not state["done"] and name.startswith(_sha(self.big1)):
                state["done"] = True
                content.read()               # the first attempt sends everything...
                target.write_bytes(altered)  # ...the file moves before the retry...
                os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                content.seek(0)              # ...and the retry re-reads it from the start
            return original(client, rid, parent, name, content, *a, **kw)

        with unittest.mock.patch.object(SeafileClient, "upload_file", read_edit_then_upload):
            with _one_upload_at_a_time():
                rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0)
        self.assertIn("changed while it was being uploaded", out + err)
        self.assertNotIn(self.object_key(self.big1), self.server_files())

    def test_a_same_size_edit_with_the_mtime_put_back_cannot_land_under_the_old_name(self):
        """The one case the stat check cannot see, so the guard is the hash of
        the bytes actually sent.  Mutation check: with `clean = True` in
        `_upload_all` the earlier tests all stayed green, because they mock the
        stat check or truncate the file instead."""
        original = SeafileClient.upload_file
        target = self.src / "big1.bin"
        stat = target.stat()
        altered = bytes(b ^ 0x55 for b in self.big1)
        state = {"done": False}

        def edit_then_read(client, rid, parent, name, content, *a, **kw):
            if not state["done"] and name.startswith(_sha(self.big1)):
                state["done"] = True
                # after the stat check, before the first read
                target.write_bytes(altered)
                os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            return original(client, rid, parent, name, content, *a, **kw)

        with unittest.mock.patch.object(SeafileClient, "upload_file", edit_then_read):
            with _one_upload_at_a_time():
                rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("changed while it was being uploaded", out + err)
        self.assertNotIn(self.object_key(self.big1), self.server_files())

    def test_a_large_file_that_is_not_in_place_after_its_download_fails_the_restore(self):
        self.assertEqual(self.snapshot()[0], 0)
        with unittest.mock.patch.object(snap.payload_restore, "_download_verified", return_value=None):
            rc, out, err, _into = self.restore("nothing-placed")
        self.assertNotEqual(rc, 0)
        self.assertIn("big1.bin: downloaded and verified, but the file is not in place", out + err)
        self.assertNotIn("byte-exact", out)

    def test_a_large_file_whose_folder_cannot_be_made_is_named_and_the_others_come(self):
        self.assertEqual(self.snapshot()[0], 0)
        real = pathlib.Path.mkdir

        def refused(path, *a, **k):
            if path.name == "sub" and "no-folder" in str(path):
                raise PermissionError(13, "refused", str(path))
            return real(path, *a, **k)

        with unittest.mock.patch.object(pathlib.Path, "mkdir", refused):
            rc, out, err, into = self.restore("no-folder")
        self.assertNotEqual(rc, 0)
        self.assertIn("sub/big2.bin: skipped, cannot create its directory", out + err)
        self.assertEqual((into / "big1.bin").read_bytes(), self.big1)

    def test_a_repaired_copy_that_cannot_be_listed_stops_a_strict_run_and_warns_after_a_push(self):
        from git_remote_seafile import payload2
        from git_remote_seafile.client import SeafileAPIError
        run = unittest.mock.Mock()
        run.list_replacements.side_effect = SeafileAPIError("HTTP 503")
        with unittest.mock.patch.dict(payload2._SESSIONS, {("x",): run}, clear=True), contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaisesRegex(snap.common.SnapshotError, "could not be listed .*HTTP 503.*run again"):
                snap.payload_upload.list_repaired_copies(strict=True)
            snap.payload_upload.list_repaired_copies()
        self.assertIn("Warning: a repaired copy of a large file could not be listed", err.getvalue())

    def test_a_history_whose_settings_git_cannot_read_decides_no_delete(self):
        failed = subprocess.CompletedProcess([], 128, "", "fatal: bad config")
        with unittest.mock.patch.object(snap.gitrun, "git", return_value=failed):
            with self.assertRaisesRegex(snap.common.SnapshotError, "its configuration could not be read"):
                snap.payload_guards.require_complete_history(self.src / ".git", walk=False)

    def _uploads_answer(self, answers):
        """The first uploads of big1 store something and raise what *answers* holds, one after another; the names they were sent under are returned."""
        original, names = SeafileClient.upload_file, []

        def upload(client, rid, parent, name, content, *a, **kw):
            if name.startswith(_sha(self.big1)):
                names.append(name)
                if len(names) <= len(answers):
                    self.stub.files[rid][f"{parent}/{name}"] = b"what a broken upload left"
                    raise answers[len(names) - 1]
            return original(client, rid, parent, name, content, *a, **kw)

        with unittest.mock.patch.object(SeafileClient, "upload_file", upload), _one_upload_at_a_time():
            rc, out, err = self.snapshot()
        left = [k for k, v in self.stub.files[self.client_rid()].items() if v == b"what a broken upload left"]
        return names, rc, out + err, left

    def client_rid(self) -> str:
        return SeafileClient(server_url=self.stub.base_url, token="e2e-token").get_repo_id("testlib")

    def test_an_upload_whose_source_changed_leaves_nothing_and_the_others_go_on(self):
        from git_remote_seafile.client import UploadSourceChangedError
        names, rc, said, left = self._uploads_answer([UploadSourceChangedError("changed")])
        self.assertEqual((len(names), left), (1, []))
        self.assertNotEqual(rc, 0)
        self.assertIn("big1.bin: changed while it was being uploaded; run again", said)
        self.assertTrue(any(_sha(self.big2) in k for k in self.server_files()), "the other file is up")

    def test_a_copy_the_server_stored_wrong_is_removed_and_sent_again_under_a_new_name(self):
        from git_remote_seafile.client import UPLOAD_RESTARTS, UploadCorruptedError
        names, rc, said, left = self._uploads_answer([UploadCorruptedError("one byte too long")])
        self.assertEqual((rc, len(set(names)), left), (0, 2, []), said)
        self.stub.reset()
        remove_tree(self.vault)
        names, rc, said, left = self._uploads_answer([UploadCorruptedError("one byte too long")] * (UPLOAD_RESTARTS + 1))
        self.assertEqual((len(set(names)), left), (UPLOAD_RESTARTS + 1, []))
        self.assertNotEqual(rc, 0)
        self.assertIn("one byte too long", said)

    def test_a_file_that_shrinks_mid_upload_is_refused(self):
        original = SeafileClient.upload_file
        target = self.src / "big1.bin"
        state = {"done": False}

        def truncate_then_upload(client, rid, parent, name, content, *a, **kw):
            if not state["done"] and name.startswith(_sha(self.big1)):
                state["done"] = True
                os.truncate(target, len(self.big1) // 2)
            return original(client, rid, parent, name, content, *a, **kw)

        with unittest.mock.patch.object(SeafileClient, "upload_file", truncate_then_upload):
            with _one_upload_at_a_time():
                rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0)
        self.assertNotIn(self.object_key(self.big1), self.server_files())

    def test_an_upload_the_listing_does_not_confirm_is_an_error(self):
        # D5 step 4: an upload that reports success but that a fresh listing does not show at its size is not stored.
        with unittest.mock.patch.object(snap.payload_upload, "_stored", lambda *args, **kw: False):
            with _one_upload_at_a_time():
                rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0)
        self.assertIn("does not list the object under its name", out + err)

    def test_a_lying_listing_is_a_message_not_a_traceback(self):
        self.assertEqual(self.snapshot()[0], 0)
        real = SeafileClient.list_dir

        def liar(client, rid, path="/", **kw):
            entries = real(client, rid, path, **kw)
            if "/payload2/" in path:
                for entry in entries:
                    entry["size"] = None
            return entries

        with unittest.mock.patch.object(SeafileClient, "list_dir", liar):
            rc_gc, out_gc, err_gc = self.gc()
        self.assertNotIn("Traceback", err_gc)
        self.assertEqual(rc_gc, 1, out_gc + err_gc)          # W605: whether they are whole cannot be told
        self.assertIn("without a size, so it cannot be told whether it is whole", err_gc)

    def test_gc_protects_a_snapshot_reachable_only_from_a_local_tag(self):
        self.assertEqual(self.snapshot()[0], 0)
        s1_commit = _git(self.vault, "rev-parse", "snapshot").strip()
        s2 = os.urandom(6000)
        (self.src / "big1.bin").write_bytes(s2)
        with unittest.mock.patch.object(snap.remote_ops, "push_snapshot", side_effect=snap.SnapshotError("down")):
            self.assertNotEqual(self.snapshot()[0], 0)
        _git(self.vault, "tag", "keep", "snapshot")
        _git(self.vault, "update-ref", "refs/heads/snapshot", s1_commit)  # the branch moves back
        key = self.object_key(s2)
        self.gc("--payload-delete", "--vault", self.vault)
        self.forget(31)
        self.assertIn(key, self.server_files(), "an object named only from a tag was collected")

    def test_gc_refuses_a_manifest_that_is_not_json(self):
        self.assertEqual(self.snapshot()[0], 0)
        gd = str(self.vault / ".git")
        env = dict(os.environ, GIT_INDEX_FILE=str(self.vault / ".git" / "tmp-index"),
                   GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@e")

        def plumbing(*args):
            return subprocess.run(["git", f"--git-dir={gd}", *args], env=env, capture_output=True,
                                  check=True).stdout.decode().strip()

        blob = subprocess.run(["git", f"--git-dir={gd}", "hash-object", "-w", "--stdin"],
                              input=b"{not json", capture_output=True, check=True).stdout.decode().strip()
        plumbing("read-tree", "snapshot")
        plumbing("update-index", "--add", "--cacheinfo", f"100644,{blob},.seafile-payload/manifest.json")
        commit = plumbing("commit-tree", plumbing("write-tree"), "-p", "snapshot", "-m", "garbled")
        plumbing("update-ref", "refs/heads/snapshot", commit)
        orphan = self.orphan()
        rc, out, err = self.gc("--payload-delete", "--vault", self.vault)
        self.assertNotEqual(rc, 0)
        self.assertIn("unreadable", out + err)
        self.assertIn(orphan, self.server_files())

    def test_restore_sets_the_recorded_mode_and_mtime(self):
        target = self.src / "big1.bin"
        os.utime(target, ns=(OLD_NS, OLD_NS))
        if os.name != "nt":
            os.chmod(target, 0o755)
        self.assertEqual(self.snapshot()[0], 0)
        rc, out, err, into = self.restore("meta")
        self.assertEqual(rc, 0, out + err)
        restored = into / "big1.bin"
        self.assertLess(abs(restored.stat().st_mtime_ns - OLD_NS), 200)  # NTFS: 100 ns ticks
        if os.name != "nt":
            self.assertTrue(restored.stat().st_mode & 0o100, "executable bit was not restored")

    def test_a_run_without_the_flag_is_refused_on_a_payload_vault(self):
        self.assertEqual(self.snapshot()[0], 0)
        with self.assertRaises(snap.SnapshotError):
            snap.refuse_flagless_payload_vault(self.vault / ".git", self.src, "snapshot", None)
        snap.refuse_flagless_payload_vault(self.vault / ".git", self.src, "snapshot", 1000)

    def test_the_reserved_directory_in_any_spelling_is_refused(self):
        for spelling in (".seafile-payload./x", ".seafile-payload /x", ".SEAFILE-PAYLOAD/x"):
            with self.subTest(spelling=spelling):
                self.assertIsNotNone(snap.path_security_problem(spelling))

    def test_a_name_another_writer_just_stored_is_not_deleted_by_a_collision(self):
        class Fake:
            def __init__(self):
                self.deleted = []

            def rename_entry(self, rid, path, new):
                raise SeafileAPIError("the name is taken")

            def list_dir(self, rid, directory, fresh=False):
                return [{"name": "h" * 64, "size": 10}]

            def remove_leftover(self, rid, path, **kw):
                self.deleted.append(path)
                return True

        fake = Fake()
        self.assertTrue(snap._commit_object(fake, "r", "/d", "h" * 64 + ".part-1", "h" * 64, 10))
        self.assertEqual(fake.deleted, ["/d/" + "h" * 64 + ".part-1"])

    def test_a_rename_onto_a_taken_name_makes_a_copy_that_is_left_alone(self):
        """The server's rename is create-or-duplicate (measured on CE 13.0.28).  The commit lists the folder
        afterwards and says whether a file of the right size holds the name; it deletes nothing."""
        sha = "h" * 64

        class Fake:
            def __init__(self):
                self.deleted = []
                self.files: dict[str, bytes] = {sha: b"stale"}

            def rename_entry(self, rid, path, new):
                src = path.rsplit("/", 1)[-1]
                if src not in self.files:
                    raise SeafileAPIError("no such file")
                if new in self.files:          # create-or-duplicate on leaf names, like the server's API
                    self.files[f"{new} (1)"] = self.files.pop(src)
                    return True
                self.files[new] = self.files.pop(src)
                return True

            def list_dir(self, rid, directory, fresh=False):
                return [{"name": name, "size": len(body)} for name, body in self.files.items()]

            def remove_leftover(self, rid, path, **kw):
                self.deleted.append(path.rsplit("/", 1)[-1])
                return True

        # A wrong-size object under the hash name: not stored (the next run repairs it by overwriting); nothing deleted.
        wrong = Fake()
        wrong.files[f"{sha}.part-1"] = b"good-bytes-here"
        self.assertFalse(snap._commit_object(wrong, "r", "/d", f"{sha}.part-1", sha, 15))
        self.assertEqual(wrong.files[sha], b"stale")
        self.assertEqual(wrong.deleted, [])

        # The right bytes under the name already: stored; the numbered copy stays, the right object is never replaced.
        right = Fake()
        right.files[sha] = b"x" * 15
        right.files[f"{sha}.part-1"] = b"y" * 15
        self.assertTrue(snap._commit_object(right, "r", "/d", f"{sha}.part-1", sha, 15))
        self.assertEqual(right.files[sha], b"x" * 15)
        self.assertEqual(right.deleted, [])

    def test_a_commit_never_deletes_what_it_did_not_create(self):
        """Replaces the stale-listing tests: with no delete by a judgment there is no stale judgment to make."""
        sha = "h" * 64

        class Fake:
            def __init__(self):
                self.deleted = []
                self.reads = 0

            def rename_entry(self, rid, path, new):
                return True      # create-or-duplicate

            def list_dir(self, rid, directory, fresh=False):
                self.reads += 1
                if self.reads == 1:
                    return [{"name": sha, "size": 3}, {"name": f"{sha} (1)", "size": 15}]
                return [{"name": sha, "size": 15}, {"name": f"{sha} (1)", "size": 15}]

            def remove_leftover(self, rid, path, **kw):
                self.deleted.append(path.rsplit("/", 1)[-1])
                return True

        fake = Fake()
        snap._commit_object(fake, "r", "/d", f"{sha}.part-1", sha, 15)
        self.assertEqual(fake.deleted, [])

    def test_a_damaged_object_is_overwritten_from_a_verified_copy_and_nothing_is_deleted_or_renamed(self):
        data = b"payload-bytes" * 100
        sha = hashlib.sha256(data).hexdigest()
        folder = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        (folder / "f.bin").write_bytes(data)

        class Fake:
            def __init__(self, listing):
                self.listing = listing
                self.calls = []

            def list_dir(self, rid, directory, fresh=False):
                self.calls.append("list")
                return self.listing

            def upload_file(self, rid, directory, name, content, replace=False, **kw):
                self.calls.append(("upload", name, replace, content.read()))
                self.listing = [{"name": sha, "size": len(data)}]
                return True

            def delete_entry(self, *a):
                self.calls.append("delete")
                return True

            def rename_entry(self, *a):
                self.calls.append("rename")
                return True

        damaged = Fake([{"name": sha, "size": 5}])
        self.assertEqual(snap.repair_object(damaged, "r", "/d", folder, "f.bin", sha, len(data), None), "stored")
        uploads = [c for c in damaged.calls if isinstance(c, tuple)]
        self.assertEqual([(u[1], u[2], u[3]) for u in uploads], [(sha, True, data)])
        self.assertNotIn("delete", damaged.calls)
        self.assertNotIn("rename", damaged.calls)

        self.assertEqual(snap.repair_object(Fake([]), "r", "/d", folder, "f.bin", sha, len(data), None), "fresh")
        again = Fake([{"name": sha, "size": len(data)}])
        self.assertEqual(snap.repair_object(again, "r", "/d", folder, "f.bin", sha, len(data), None), "present")
        self.assertEqual([c for c in again.calls if c != "list"], [])
        a_folder = Fake([{"name": sha, "type": "dir"}])
        self.assertTrue(snap.repair_object(a_folder, "r", "/d", folder, "f.bin", sha, len(data), None).startswith("failed:"))
        self.assertEqual([c for c in a_folder.calls if c != "list"], [])

    def test_a_folder_that_appears_while_the_repair_copy_is_made_is_never_overwritten(self):
        data = b"payload-bytes" * 100
        sha = hashlib.sha256(data).hexdigest()
        folder = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        (folder / "f.bin").write_bytes(data)

        class Fake:
            reads = 0
            uploads = 0

            def list_dir(self, rid, directory, fresh=False):
                Fake.reads += 1
                return [{"name": sha, "size": 5}] if Fake.reads == 1 else [{"name": sha, "type": "dir"}]

            def upload_file(self, *a, **kw):
                Fake.uploads += 1
                return True

        verdict = snap.repair_object(Fake(), "r", "/d", folder, "f.bin", sha, len(data), None)
        self.assertTrue(verdict.startswith("failed:"), verdict)
        self.assertEqual(Fake.uploads, 0)

    def test_an_object_of_a_gibibyte_or_more_is_not_repaired_in_place(self):
        sha = "a" * 64

        class Fake:
            def list_dir(self, rid, directory, fresh=False):
                return [{"name": sha, "size": 5}]

            def upload_file(self, *a, **kw):
                raise AssertionError("no upload")

        verdict = snap.repair_object(Fake(), "r", "/d", pathlib.Path("."), "f.bin", sha, 1 << 30, None)
        self.assertIn("is not repaired in place", verdict)
        self.assertTrue(verdict.startswith("failed:"))

    def test_a_source_that_changed_is_never_uploaded_onto_the_name_for_a_repair(self):
        data = b"payload-bytes" * 100
        sha = hashlib.sha256(data).hexdigest()
        folder = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        (folder / "f.bin").write_bytes(b"other" * 260)           # same length, other bytes

        class Fake:
            uploads = 0

            def list_dir(self, rid, directory, fresh=False):
                return [{"name": sha, "size": 5}]

            def upload_file(self, *a, **kw):
                Fake.uploads += 1
                return True

        self.assertEqual(snap.repair_object(Fake(), "r", "/d", folder, "f.bin", sha, len(data), None), "changed")
        self.assertEqual(Fake.uploads, 0)

    def test_a_copy_of_the_wrong_size_is_never_moved_onto_the_name(self):
        sha = "h" * 64

        class Fake:
            def __init__(self):
                self.renamed = []

            def rename_entry(self, rid, path, new):
                self.renamed.append((path, new))
                return True

            def list_dir(self, rid, directory, fresh=False):
                return [{"name": sha, "size": 3}, {"name": f"{sha} (1)", "size": 4}]

            def delete_entry(self, rid, path):
                return True

        fake = Fake()
        self.assertFalse(snap._commit_object(fake, "r", "/d", f"{sha}.part-1", sha, 15))
        self.assertEqual(len(fake.renamed), 1)     # only the first rename, never the move

    def test_repair_lists_the_objects_again_when_an_index_file_is_damaged_and_keeps_the_damaged_file(self):
        """Slice 4: an index that cannot be read stops every snapshot and cleanup; the object names carry their hashes, so repair can list them again."""
        from git_remote_seafile import doctor2, payload2, repair2
        self.assertEqual(self.snapshot()[0], 0)
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        rid, repo = client.get_repo_id("testlib"), self.base[: -len("/payload")]
        broken = self.head().state.indexes[0]
        key = f"{repo}/lists2/{broken.name}"
        self.stub.files[REPO_ID][key] = b"garbage"
        self.assertTrue(any(level == "FAIL" and "cannot be read" in text for level, text in doctor2.check(client, rid, repo)))
        rc, out, err = self.snapshot()                       # loud, not an empty listing
        self.assertNotEqual(rc, 0)
        said = repair2.repair(client, rid, repo, dry_run=True)
        self.assertIn("cannot be read", said)
        self.assertEqual(self.head().state.indexes, (broken,), "a dry run changes nothing")
        said = repair2.repair(client, rid, repo)
        self.assertIn("listed again", said)
        state = self.head().state
        self.assertNotIn(broken, state.indexes)
        self.assertIn(key, self.server_files(), "the damaged file is kept")
        self.assertEqual([r.kind for r in state.retired if r.kind == "damaged"], ["damaged"])
        listing = payload2.read_listing(client, rid, repo, state.indexes)
        self.assertEqual(sorted(listing.names), sorted([_sha(self.big1), _sha(self.big2)]))
        self.assertFalse(any(level == "FAIL" and "list file" in text for level, text in doctor2.check(client, rid, repo)))
        rc, out, err, into = self.restore("after-index-repair")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((into / "big1.bin").read_bytes(), self.big1)

    def test_repair_sets_aside_a_damaged_record_of_what_the_last_cleanup_saw(self):
        """The seen tags are a list file the head names: a damaged one stops the cleanup (never read as "nothing seen") until repair sets it aside."""
        from git_remote_seafile import repair2
        self.assertEqual(self.snapshot()[0], 0)
        self.orphan()
        self.assertEqual(self.gc("--payload-delete")[0], 0)
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        rid, repo = client.get_repo_id("testlib"), self.base[: -len("/payload")]
        record = self.head().state.seen
        key = f"{repo}/lists2/{record.name}"
        self.stub.files[REPO_ID][key] = b"garbage"
        rc, out, err = self.gc("--payload-delete")
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("what the last cleanup saw", out + err)
        self.assertIn("would set it aside", repair2.repair(client, rid, repo, dry_run=True))
        self.assertEqual(self.head().state.seen, record, "a dry run changes nothing")
        self.assertIn("set aside", repair2.repair(client, rid, repo))
        self.assertIsNone(self.head().state.seen)
        self.assertIn(key, self.server_files(), "the damaged file is kept")
        rc, out, err = self.gc("--payload-delete")          # "not known" is not "nothing seen": it asks once (round 5)
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("--payload-accept-rewrite", out + err)

    def test_the_cleanup_splits_its_new_index_like_every_list(self):
        from unittest.mock import patch

        from git_remote_seafile import payload2
        self.assertEqual(self.snapshot()[0], 0)
        self.orphan()
        with patch.object(payload2, "MAX_NAMES_PER_INDEX", 1):
            self.assertEqual(self.gc("--payload-delete")[0], 0)
        self.assertGreaterEqual(len(self.head().state.indexes), 2)

    def test_the_cleanup_refuses_a_repository_a_newer_version_writes(self):
        from unittest.mock import patch

        from git_remote_seafile import repolog
        self.assertEqual(self.snapshot()[0], 0)
        self.orphan()
        before = self.server_files()
        with patch.object(repolog, "WRITE_SUPPORTED", 0):
            rc, out, err = self.gc("--payload-delete")
        self.assertNotEqual(rc, 0, out + err)
        self.assertEqual(self.server_files(), before)

    def test_a_record_that_was_set_aside_is_not_taken_for_nothing_seen(self):
        """Round 5: after repair sets the record aside, a deleted branch cannot be noticed, so a person accepts that once, by the value shown."""
        import re

        from git_remote_seafile import repair2
        self.assertEqual(self.snapshot()[0], 0)
        self.orphan()
        self.assertEqual(self.gc("--payload-delete")[0], 0)
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        rid, repo = client.get_repo_id("testlib"), self.base[: -len("/payload")]
        self.stub.files[REPO_ID][f"{repo}/lists2/{self.head().state.seen.name}"] = b"garbage"
        rc, out, err = self.gc("--payload-delete")
        self.assertIn("git-remote-seafile repair", out + err)
        repair2.repair(client, rid, repo)
        rc, out, err = self.gc("--payload-delete", "--payload-keep", "5", "--payload-accept-loss")
        self.assertNotEqual(rc, 0, "a scheduled job's standing consent does not cover it: " + out + err)
        value = re.search(r"--payload-accept-rewrite [\"']?(refs/cleanup-record=[0-9a-f]+)", out + err).group(1)
        rc, out, err = self.gc("--payload-delete", "--payload-accept-rewrite", value)
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.gc("--payload-delete")[0], 0, "asked once")

    def test_a_cleanup_stops_when_another_one_recorded_what_it_saw_meanwhile(self):
        from unittest.mock import patch

        from git_remote_seafile import lists2
        self.assertEqual(self.snapshot()[0], 0)
        self.orphan()
        real = lists2.write_seen

        def another_first(client, rid, repo_path, start, tips):
            listed = real(client, rid, repo_path, start, tips)
            other = real(client, rid, repo_path, start, {"refs/heads/snapshot": "a" * 40})
            self._log(lambda state: repolog.State(**{**state.__dict__, "seen": other}))
            return listed

        from git_remote_seafile import repolog
        with patch.object(lists2, "write_seen", another_first):
            rc, out, err = self.gc("--payload-delete")
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("changed while the cleanup", out + err)

    def test_a_cleanup_stops_when_an_older_version_writes_meanwhile(self):
        """Upgrade review 2026-12-25, 2: asked at the start only, and a fetch of the whole history lies between that and the entry."""
        from unittest.mock import patch

        from git_remote_seafile import lists2
        self.assertEqual(self.snapshot()[0], 0)
        self.orphan()
        real = lists2.write_lists

        def then_a_push(*args, **kwargs):
            self.stub.files[REPO_ID][self.base[: -len("/payload")] + "/refs/heads/older"] = b"a" * 40 + b"\n"
            return real(*args, **kwargs)
        before = self.head().seq
        with patch.object(lists2, "write_lists", then_a_push):
            rc, out, err = self.gc("--payload-delete")
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("older version of git-remote-seafile wrote into this repository (refs/heads/older)", out + err)
        self.assertEqual(self.head().seq, before, "nothing was taken out of use")

    def test_a_run_with_more_uploads_than_one_index_holds_hands_over_all_of_them(self):
        from unittest.mock import patch

        from git_remote_seafile import payload2
        with patch.object(payload2, "MAX_NAMES_PER_INDEX", 1):
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertGreaterEqual(len(self.head().state.indexes), 2)

    def test_the_record_a_cleanup_replaces_goes_on_a_list_to_be_deleted(self):
        from git_remote_seafile import lists2
        self.assertEqual(self.snapshot()[0], 0)
        self.orphan()
        self.assertEqual(self.gc("--payload-delete")[0], 0)
        first = self.head().state.seen.name
        (self.src / "small.txt").write_bytes(b"another tip\n")
        self.assertEqual(self.snapshot()[0], 0)
        self.assertEqual(self.gc("--payload-delete")[0], 0)
        self.assertNotEqual(self.head().state.seen.name, first)
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        rid, repo = client.get_repo_id("testlib"), self.base[: -len("/payload")]
        retired = [n for r in self.head().state.retired if r.kind == "replaced" for n in lists2.read_list(client, rid, repo, r.name, r.sha256)]
        self.assertIn(f"lists2/{first}", retired)

    def test_a_record_line_that_is_not_a_commit_and_a_ref_is_an_error(self):
        from git_remote_seafile import lists2, repolog
        from git_remote_seafile.client import SeafileAPIError
        self.assertEqual(self.snapshot()[0], 0)
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        rid, repo = client.get_repo_id("testlib"), self.base[: -len("/payload")]
        listed = repolog.Listed(*lists2.write_list(client, rid, repo, "seen", 1, ["not-a-sha refs/heads/x"]))
        with self.assertRaises(SeafileAPIError):
            lists2.read_seen(client, rid, repo, listed)

    def test_a_restore_reads_the_head_again_once_when_the_names_it_started_with_fail(self):
        """W11: a cleanup or repair that moved an object to a new name while a restore ran must not fail the restore."""
        from git_remote_seafile import payload2, repolog
        self.assertEqual(self.snapshot()[0], 0)
        key = self.object_key(self.big1)
        old_name = key.rsplit("/", 1)[-1]
        sha = _sha(self.big1)
        real = snap.payload_restore._download_verified
        done = {}

        def move_then_download(client, rid, paths, dest, item, scratch, **kw):
            if not done and item["sha256"] == sha:
                done["x"] = True                              # the object moves after this run read the names
                new_name = f"{sha}-5-0badc0de"
                self.stub.files[REPO_ID][f"{self.objects}/{sha[:2]}/{new_name}"] = self.stub.files[REPO_ID].pop(key)
                client2 = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
                repo = self.base[: -len("/payload")]
                rid2 = client2.get_repo_id("testlib")
                others = [n for ns in payload2.read_listing(client2, rid2, repo, self.head().state.indexes).names.values() for n in ns if n != old_name]
                listed = payload2.write_index(client2, rid2, repo, 5, sorted(others + [new_name]))
                self._log(lambda state: repolog.State(**{**state.__dict__, "indexes": (listed,)}))
            return real(client, rid, paths, dest, item, scratch, **kw)

        with unittest.mock.patch.object(snap.payload_restore, "_download_verified", move_then_download):
            rc, out, err, into = self.restore("reread")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((into / "big1.bin").read_bytes(), self.big1)

    def test_the_lost_record_is_said_by_restore_verify_and_gc(self):
        """3.4: a person must not learn that large files are lost only from a failed restore."""
        from git_remote_seafile import repolog
        self.assertEqual(self.snapshot()[0], 0)
        key = self.object_key(self.big1)
        del self.stub.files[REPO_ID][key]
        sha = _sha(self.big1)
        self._log(lambda state: repolog.State(**{**state.__dict__, "lost": (sha,)}))
        rc, out, err, into = self.restore("lost")
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("records 1 large file(s) as lost", out + err)
        self.assertIn("big1.bin: recorded as lost by the repository", out + err)
        rc, out, err = self.gc()
        self.assertIn("records 1 large file(s) as lost", out)
        rc, out, err = self.run_tool("payload", "verify", "all", "--remote", self.remote)
        self.assertIn("records 1 large file(s) as lost", out + err)

    def test_a_repaired_copy_is_listed_even_when_there_is_nothing_to_push(self):
        """W13: the run finds a listed object damaged, uploads a whole copy under a new name, has no new commit, and still lists the copy."""
        self.assertEqual(self.snapshot()[0], 0)
        victim = self.object_key(self.big1)
        self.stub.files[REPO_ID][victim] = self.stub.files[REPO_ID][victim][:3]
        seq = self.head().seq
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("nothing to push", out)
        self.assertIn("had to upload again are listed in the repository", out)
        self.assertEqual(self.head().seq, seq + 1)
        rc, out, err, into = self.restore("repaired")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((into / "big1.bin").read_bytes(), self.big1)
        rc, out, err = self.snapshot()          # and the next run finds nothing to repair
        self.assertNotIn("listed in the repository", out)
        self.assertEqual(self.head().seq, seq + 1)

    def test_a_damaged_object_no_longer_blocks_snapshots_through_the_stub(self):
        """End to end against the duplicate-modelling stub: the R3 carve-out.

        Before the fix the run failed with "missing or the wrong size" on
        every later run, each retry adding a full-size <sha> (N) copy.
        """
        self.assertEqual(self.snapshot()[0], 0)
        victim = self.object_key(self.big1)
        self.stub.files[REPO_ID][victim] = self.stub.files[REPO_ID][victim][:3]
        (self.src / "small.txt").write_bytes(b"a change, so the new copy's index is pushed (EDGE_CASES W13 for the run with no change)\n")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        prefix = "/".join(victim.split("/")[:-1])
        dups = [
            k for k in self.server_files()
            if k.startswith(prefix + "/") and "(1)" in k.rsplit("/", 1)[-1]
        ]
        self.assertEqual(dups, [], f"duplicate copies were left: {dups}")
        # Names are used once and never overwritten (0.12): the damaged one stays as it is, and a whole copy is listed under a new name.
        self.assertEqual(len(self.stub.files[REPO_ID][victim]), 3)
        whole = [k for k in self.server_files() if f"/{_sha(self.big1)}-" in k and len(self.stub.files[REPO_ID][k]) == len(self.big1)]
        self.assertEqual(len(whole), 1, "a whole copy is stored under a new name")
        rc, out, err, into = self.restore("after-damage")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((into / "big1.bin").read_bytes(), self.big1)


class PayloadRememberVerifyViewAndClockTests(_PayloadFixture):
    """The remembered setting, verify, views, the clock domain, the report."""

    def test_status_does_not_call_every_git_file_new_when_the_snapshot_has_no_mtimes(self):
        """A payload snapshot taken with --no-record-mtimes has a manifest but no
        baseline for the git-stored files; the report must say so instead of
        counting every one of them as new."""
        self.assertEqual(self.snapshot("--no-record-mtimes")[0], 0)
        rc, out, err = self.run_tool("status", self.src, "--vault", self.vault)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("0 new", out)
        self.assertIn("could not be compared", out)
        rc, out, err = self.run_tool("status", self.src, "--vault", self.vault, "--json")
        status = json.loads(out)["result"]["status"]
        self.assertGreater(status["uncompared"], 0)
        self.assertEqual(status["new"], 0)

    def test_two_manifest_names_that_are_one_file_on_disk_are_not_both_restored(self):
        """gemini-4-hydrogen-2-G1.1: on a folding volume ``Alpha.bin`` and ``alpha.bin`` with the
        same bytes are one file; the second was counted as verified.  A hard link stands in for
        the folding volume here, so the test runs on any platform."""
        into = self.case / "twins"
        into.mkdir()
        data = b"same bytes"
        (into / "Alpha.bin").write_bytes(data)
        if not (into / "alpha.bin").exists():        # a case-sensitive volume: a link stands in
            try:
                os.link(into / "Alpha.bin", into / "alpha.bin")
            except OSError:
                self.skipTest("this volume neither folds case nor hard-links")
        sha = hashlib.sha256(data).hexdigest()
        files = [{"path": name, "sha256": sha, "size": len(data), "mtime_ns": 0, "mode": "100644"}
                 for name in ("Alpha.bin", "alpha.bin")]
        with self.assertRaises(snap.SnapshotError) as ctx:
            snap._restore_payload_files(None, "rid", "/base", files, into, into / ".scratch")
        self.assertIn("1 of 2 payload file(s) were not restored", str(ctx.exception))
        self.assertIn("same file as Alpha.bin", str(ctx.exception))

    def test_a_payload_name_that_differs_from_a_checked_out_file_only_by_case_is_not_verified(self):
        """gemini-S3-5 a (review c305b0a): git checked out ``Alpha.bin`` and the manifest holds ``alpha.bin``
        with the same bytes; on a folding volume the file "was already there" and the restore said
        ``payload verified`` while only ``Alpha.bin`` sat on disk."""
        into = self.case / "checked-out"
        into.mkdir()
        data = b"same bytes"
        (into / "Alpha.bin").write_bytes(data)
        if not (into / "alpha.bin").exists():
            self.skipTest("this volume does not fold case")
        sha = hashlib.sha256(data).hexdigest()
        files = [{"path": "alpha.bin", "sha256": sha, "size": len(data), "mtime_ns": 0, "mode": "100644"}]
        with self.assertRaises(snap.SnapshotError) as ctx:
            snap._restore_payload_files(None, "rid", "/base", files, into, into / ".scratch")
        self.assertIn("same file as Alpha.bin", str(ctx.exception))

    def test_the_names_the_volume_refuses_are_judged_by_the_volume_on_every_platform(self):
        """gemini-S3-5 b (review c305b0a): off Windows the payload restore never asked the volume, so a FAT
        volume's trailing dot was dropped by the rename and the file was reported verified under a name it
        does not have.  A volume that refuses ``:`` stands in here (measured on vfat, SNAPSHOT.md section 5)."""
        into = self.case / "fat-like"
        into.mkdir()
        files = [{"path": "a:b.bin", "sha256": "0" * 64, "size": 1, "mtime_ns": 0, "mode": "100644"}]
        with unittest.mock.patch.object(
                snap.restore_names, "destination_name_problem",
                lambda _into: lambda name: "has a colon this volume refuses" if ":" in name else None):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                snap._restore_payload_files(None, "rid", "/base", files, into, into / ".scratch")
        self.assertIn("a:b.bin: the name has a colon this volume refuses", out.getvalue())
        self.assertIn("payload verified: 0 file(s)", out.getvalue())

    def test_a_payload_file_with_a_pre_1970_mtime_does_not_brick_the_vault(self):
        """gemini-S2-1 (review c305b0a): such an mtime was committed in the manifest and then refused by
        ``check_manifest_shape`` at the pre-push check, leaving a vault commit every later run tripped on."""
        os.utime(self.src / "big1.bin", ns=(-10 ** 18, -10 ** 18))
        first = self.snapshot()
        second = self.snapshot()
        self.assertEqual((first[0], second[0]), (0, 0), first[1] + first[2] + second[1] + second[2])

    def test_status_does_not_call_a_file_with_an_epoch_mtime_changed(self):
        """gemini-4-hydrogen-2-E1: ``entry.get("mtime_ns") or -1`` read a recorded 0 as -1, so
        a payload file stamped 1970-01-01 showed as changed right after a clean snapshot."""
        os.utime(self.src / "big1.bin", ns=(0, 0))
        self.assertEqual(self.snapshot()[0], 0)
        rc, out, err = self.run_tool("status", self.src, "--vault", self.vault, "--json")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(json.loads(out)["result"]["status"]["changed"], 0, out)

    # -- the remembered setting and the force-rehash switch ---------------------
    def test_payload_rehash_ignores_the_cache_for_one_run(self):
        (self.src / "big1.bin").unlink()
        (self.src / "sub" / "big2.bin").unlink()
        self._tiles()
        self.assertEqual(self.snapshot()[0], 0)
        self.age_cache_entries(10)      # old enough to be trusted
        rc, out, err = self.snapshot()
        self.assertEqual(out.count("hashing ["), 0, out)
        rc, out, err = self.snapshot("--payload-rehash")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(out.count("hashing ["), 3, out)

    def test_a_bare_run_keeps_using_what_the_vault_remembered(self):
        self.assertEqual(self.snapshot()[0], 0)
        rc, out, err = self.run_tool(self.src, "--vault", self.vault, "--remote", self.remote)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("payload: 2 file(s)", out)
        self.assertIn("uploaded 0 object(s)", out)

    def test_leaving_payload_mode_deliberately_is_remembered_too(self):
        self.assertEqual(self.snapshot()[0], 0)
        base = (self.src, "--vault", self.vault, "--remote", self.remote)
        rc, out, err = self.run_tool(*base, "--payload-min-size", "0")
        self.assertEqual(rc, 0, out + err)
        tree = _git(self.vault, "ls-tree", "-r", "--name-only", "snapshot")
        self.assertIn("big1.bin", tree)            # now an ordinary file in git
        self.assertNotIn(".seafile-payload/manifest.json", tree)  # no payload mode (the times record may be there)
        rc, out, err = self.run_tool(*base)
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("payload:", out)

    def test_a_preview_does_not_set_the_remembered_flag(self):
        self.assertEqual(self.snapshot("--dry-run")[0], 0)
        rc, out, err = self.run_tool(self.src, "--vault", self.vault, "--remote", self.remote)
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("payload:", out)
        self.assertIn("big1.bin", _git(self.vault, "ls-tree", "-r", "--name-only", "snapshot"))

    def test_payload_keep_lets_older_snapshots_expire(self):
        versions = [self.big1]
        self.assertEqual(self.snapshot()[0], 0)
        for _ in range(2):
            versions.append(os.urandom(6000))
            (self.src / "big1.bin").write_bytes(versions[-1])
            self.assertEqual(self.snapshot()[0], 0)
        # Without --payload-keep every snapshot's objects are referenced.
        rc, out, err = self.gc()
        self.assertIn("unused : 0 object(s)", out)
        args = ("--payload-delete", "--payload-keep", "1",
                "--payload-accept-loss")
        rc, out, err = self.gc(*args)
        self.assertEqual(rc, 0, out + err)
        self.forget(31)
        files = self.server_files()
        self.assertNotIn(self.object_key(versions[0]), files)
        self.assertNotIn(self.object_key(versions[1]), files)
        self.assertIn(self.object_key(versions[2]), files)
        self.assertIn(self.object_key(self.big2), files)   # shared with the newest: kept
        rc, out, err, into = self.restore("newest")
        self.assertEqual(rc, 0, out + err)
        rc, out, err, _ = self.restore("expired", "--ref", "snapshot~2")
        self.assertNotEqual(rc, 0)
        self.assertIn("not found", out + err)

    def test_payload_keep_names_the_paths_whose_last_stored_version_goes(self):
        """Gemini D1 (review 9fe723f): a file kept out of every newer snapshot (deleted, or skipped
        as changing) has its only stored version in an older one; ``--payload-keep`` said only
        "N older snapshots become unrestorable"."""
        self.assertEqual(self.snapshot()[0], 0)
        (self.src / "big1.bin").unlink()
        (self.src / "note.txt").write_bytes(b"second\n")
        self.assertEqual(self.snapshot()[0], 0)
        rc, out, err = self.gc("--payload-keep", "1")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("1 payload path(s) are in no kept snapshot", out)
        self.assertIn("big1.bin", out)
        self.assertNotIn("big2.bin", out)       # still in the newest snapshot
        rc, out, err = self.gc("--payload-keep", "2")
        self.assertIn("no payload path is held only by the older snapshots", out)

    def test_a_tag_is_a_pin_whatever_payload_keep_says(self):
        """D13: a tagged snapshot's objects live, however many snapshots follow it.

        ``--payload-keep N`` counts the newest N commits reachable from each ref,
        and a tag always reaches at least its own commit.  Pushed, so the remote
        history the delete decides from holds it.
        """
        versions = [self.big1]
        self.assertEqual(self.snapshot()[0], 0)
        _git(self.vault, "tag", "keep-this")
        for _ in range(3):
            versions.append(os.urandom(6000))
            (self.src / "big1.bin").write_bytes(versions[-1])
            self.assertEqual(self.snapshot()[0], 0)
        # the tag has to be on the remote for the remote's history to hold it
        proc = subprocess.run(
            ["git", "-C", str(self.vault), "push", "-q", self.remote, "refs/tags/keep-this"],
            env={**os.environ, **self.env}, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        args = ("--payload-delete", "--payload-keep", "1",
                "--payload-accept-loss")
        rc, out, err = self.gc(*args)
        self.assertEqual(rc, 0, out + err)
        self.forget(31)
        files = self.server_files()
        self.assertIn(self.object_key(versions[0]), files, "a tagged snapshot's object was deleted")
        self.assertNotIn(self.object_key(versions[1]), files)
        self.assertNotIn(self.object_key(versions[2]), files)
        self.assertIn(self.object_key(versions[3]), files)

    def test_payload_keep_only_applies_to_gc_and_must_be_positive(self):
        rc, out, err = self.run_tool(self.src, "--vault", self.vault, "--payload-keep", "2")
        self.assertEqual(rc, snap.EXIT_USAGE, out + err)
        self.assertIn("--payload-keep does not apply to snapshot", err)
        rc, out, err = self.gc("--payload-keep", "0")
        self.assertEqual(rc, snap.EXIT_USAGE, out + err)
        self.assertIn("at least 1", err)

    def test_payload_verify_downloads_and_checks_the_objects(self):
        self.assertEqual(self.snapshot()[0], 0)
        rc, out, err = self.run_tool("payload", "verify", "all", "--remote", self.remote)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("verified 2 object(s)", out)
        # Damage one object without changing its size, and a missing one.
        self.stub.files[REPO_ID][self.object_key(self.big1)] = bytes(len(self.big1))
        rc, out, err = self.run_tool("payload", "verify", "all", "--remote", self.remote)
        self.assertNotEqual(rc, 0)
        self.assertIn("1 of 2 sampled object(s) are damaged", out + err)
        self.assertIn(_sha(self.big1), out + err)
        del self.stub.files[REPO_ID][self.object_key(self.big2)]
        rc, out, err = self.run_tool("payload", "verify", "all", "--remote", self.remote)
        self.assertIn("2 of 2", out + err)

    def test_payload_verify_samples_and_validates_its_argument(self):
        self.assertEqual(self.snapshot()[0], 0)
        rc, out, err = self.run_tool("payload", "verify", "1", "--remote", self.remote)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("verifying 1 of 2", out)
        rc, out, err = self.run_tool("payload", "verify", "lots", "--remote", self.remote)
        self.assertEqual(rc, snap.EXIT_USAGE, out + err)
        self.assertIn("count or 'all'", err)

    def test_gc_refuses_to_act_when_it_finds_no_manifest(self):
        from git_remote_seafile import payload2, repolog
        self.assertEqual(self.snapshot()[0], 0)
        other = "seafile://testlib/otherrepo"
        # A repository whose snapshots carry no payload manifest, but whose index lists two objects: every one would look unused.
        self.assertEqual(
            self.run_tool(self.src, "--vault", self.case / "v2", "--remote", other)[0], 0
        )
        names = []
        for key, data in list(self.server_files().items()):
            if key.startswith(self.objects):
                self.stub.files[REPO_ID][key.replace("/pvault/", "/otherrepo/")] = data
                names.append(key.rsplit("/", 1)[-1])
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        rid = client.get_repo_id("testlib")
        head = repolog.read_head(client, rid, "/otherrepo")
        listed = payload2.write_index(client, rid, "/otherrepo", head.top + 1, sorted(names))
        repolog.commit(client, rid, "/otherrepo",
                       lambda state: repolog.State(**{**state.__dict__, "indexes": state.indexes + (listed,)}), started_from=None)
        rc, out, err = self.run_tool(
            "payload", "gc", "--remote", other, "--payload-delete", "--vault", self.empty_vault(),
        )
        self.assertNotEqual(rc, 0)
        self.assertIn("found no payload manifest", out + err)
        self.assertEqual(
            len([k for k in self.server_files() if k.startswith("/otherrepo/payload2")]), 2
        )

    def test_a_share_whose_clock_is_behind_does_not_vouch_for_a_fresh_edit(self):
        # The share's clock is an hour behind, so a file edited this instant carries
        # an mtime an hour "old" by this machine's clock: the unmodified rule trusted
        # it, and a same-size edit within one granule kept its stale hash.
        hour = 3600 * 1_000_000_000
        path, cands, entry = self._cache_case(behind_ns=hour + 500_000_000)
        manifest, _ = snap.build_manifest(
            cands, self.case, {"racy-unit.bin": dict(entry)}, 1024, quiet=True,
            clock_offset_ns=-hour,
        )
        self.assertNotEqual(manifest["files"][0]["sha256"], "a" * 64)  # rehashed
        # Without the correction the same entry is (wrongly) trusted: the guard has
        # a reason to exist.
        manifest, _ = snap.build_manifest(
            cands, self.case, {"racy-unit.bin": dict(entry)}, 1024, quiet=True,
        )
        self.assertEqual(manifest["files"][0]["sha256"], "a" * 64)

    def test_a_hash_made_in_the_shares_clock_is_trusted_once_it_is_old_enough(self):
        hour = 3600 * 1_000_000_000
        _path, cands, entry = self._cache_case(behind_ns=hour + 10 * 1_000_000_000)
        entry["at"] -= hour
        entry["fs"] = True
        manifest, cache = snap.build_manifest(
            cands, self.case, {"racy-unit.bin": dict(entry)}, 1024, quiet=True,
            clock_offset_ns=-hour,
        )
        self.assertEqual(manifest["files"][0]["sha256"], "a" * 64)
        self.assertTrue(cache["racy-unit.bin"]["fs"])

    def test_the_clock_is_probed_only_on_a_network_filesystem(self):
        calls = []

        def probe(_dir):
            calls.append(1)
            return time.time_ns() - 7200 * 1_000_000_000

        self.assertEqual(
            snap.fs_clock_probe(self.case, is_network=lambda _p: False, probe=probe)[0], 0
        )
        self.assertEqual(calls, [])
        off = snap.fs_clock_probe(self.case, is_network=lambda _p: True, probe=probe)[0]
        self.assertLess(abs(off + 7200 * 1_000_000_000), 2_000_000_000)
        near = snap.fs_clock_probe(
            self.case, is_network=lambda _p: True, probe=lambda _d: time.time_ns() + 1_000_000_000
        )[0]
        self.assertEqual(near, 0)  # a second is a round trip, not a skewed clock
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            unknown = snap.fs_clock_probe(
                self.case, is_network=lambda _p: True, probe=lambda _d: None
            )[0]
        self.assertEqual(unknown, 0)
        self.assertIn("could not be measured", buf.getvalue())

    def test_the_probe_file_is_removed_and_leaves_the_directory_as_it_was(self):
        before = sorted(p.name for p in self.src.iterdir())
        stamp = snap._probe_fs_clock(self.src)
        self.assertIsNotNone(stamp)
        self.assertEqual(sorted(p.name for p in self.src.iterdir()), before)

    def test_a_local_source_is_never_written_to_by_the_clock_probe(self):
        with unittest.mock.patch.object(snap.payload_manifest, "_probe_fs_clock") as probe:
            rc, out, err = self.bare()
        self.assertEqual(rc, 0, out + err)
        probe.assert_not_called()

    def test_macos_mount_output_identifies_a_network_volume(self):
        mount = (
            "/dev/disk3s1s1 on / (apfs, sealed, local, read-only, journaled)\n"
            "//tk@nas.local/media on /Volumes/media (smbfs, nodev, nosuid, mounted by tk)\n"
            "nas:/export/data on /Volumes/data (nfs, nodev, nosuid)\n"
            "/dev/disk4s2 on /Volumes/USB DRIVE (msdos, local, nodev, nosuid)\n"
        )
        net = snap._darwin_mount_is_network
        self.assertTrue(net("/Volumes/media/projects/x", mount))
        self.assertTrue(net("/Volumes/data", mount))
        self.assertFalse(net("/Users/tk/code", mount))
        self.assertFalse(net("/Volumes/USB DRIVE/x", mount))

    def test_a_push_to_seafile_records_the_times_of_git_stored_files_and_a_restore_applies_them(self):
        want = 1_600_000_000 * 1_000_000_000 + 123_456_700
        os.utime(self.src / "small.txt", ns=(want, want))
        rc, out, err = self.bare()
        self.assertEqual(rc, 0, out + err)
        listing = _git(self.vault, "ls-tree", "-r", "--name-only", "snapshot")
        self.assertIn(".seafile-payload/mtimes.json", listing)
        record = json.loads(_git(self.vault, "show", "snapshot:.seafile-payload/mtimes.json"))
        self.assertEqual(record["files"]["small.txt"], want)
        # payload files carry theirs in the manifest, not here
        self.assertNotIn("big1.bin", record["files"])
        with unittest.mock.patch.object(snap.payload_upload, "_AUTO_UPPER", 8000),                 unittest.mock.patch.object(snap.payload_upload, "_AUTO_LOWER", 2000):
            rc, out, err, into = self.restore("mtimes")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((into / "small.txt").stat().st_mtime_ns, want)

    def test_a_git_file_named_like_the_download_temp_file_survives_the_restore(self):
        # big1.bin is payload (ignored by git); big1.bin.part is an ordinary file
        # that git restores beside it.  The download used to stage as
        # "<name>.part" and so overwrote and then renamed away the real file.
        decoy = b"a real file that happens to end in .part\n"
        (self.src / "big1.bin.part").write_bytes(decoy)
        rc, out, err = self.bare()
        self.assertEqual(rc, 0, out + err)
        with unittest.mock.patch.object(snap.payload_upload, "_AUTO_UPPER", 8000), \
                unittest.mock.patch.object(snap.payload_upload, "_AUTO_LOWER", 2000):
            rc, out, err, into = self.restore("decoy")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((into / "big1.bin.part").read_bytes(), decoy)
        self.assertEqual((into / "big1.bin").read_bytes(), self.big1)
        self.assertFalse((into / ".git" / "grs-restore").exists())

    def test_a_share_a_few_seconds_behind_is_not_mistaken_for_noise(self):
        def behind(seconds):
            return lambda _d: time.time_ns() - int(seconds * 1_000_000_000)

        off = snap.fs_clock_probe(self.case, is_network=lambda _p: True, probe=behind(4))[0]
        self.assertLess(off, -3_000_000_000, "a 4 s skew was swallowed as noise")
        ahead = snap.fs_clock_probe(
            self.case, is_network=lambda _p: True, probe=lambda _d: time.time_ns() + 3_000_000_000
        )[0]
        self.assertEqual(ahead, 0)  # ahead is the safe side: it only costs a rehash

    def test_names_hfs_ignores_cannot_smuggle_a_dot_git(self):
        ignorable = chr(0x200C)
        for rel in (f".git{ignorable}/hooks/pre-commit", f".git/{ignorable}hooks/x",
                    f".seafile-payload{ignorable}/x"):
            self.assertIsNotNone(snap.path_security_problem(rel), rel)
        self.assertIsNone(snap.path_security_problem("docs/notes.txt"))

    def test_the_routine_report_reads_the_local_vault_not_the_remote(self):
        seen = []
        real = snap._hashes_in_history

        def spy(remote, vault, *a, **kw):
            seen.append(remote)
            return real(remote, vault, *a, **kw)

        self.assertEqual(self.bare()[0], 0)   # starts the clock
        _git(self.vault, "config", "snapshot.payloadgcreport", str(time.time() - 8 * 86400))
        (self.src / "big1.bin").write_bytes(bytes(b ^ 0x01 for b in self.big1))
        with unittest.mock.patch.object(snap.payload_gc_run, "_hashes_in_history", spy):
            rc, out, err = self.bare()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("payload store report", out)
        self.assertEqual(seen, [None], "the report downloaded the remote's history")

    def test_an_interrupt_during_the_report_keeps_what_the_run_earned(self):
        with unittest.mock.patch.object(snap.payload_cli, "maybe_report_payload_gc", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.bare()
        self.assertEqual(_git(self.vault, "config", "snapshot.payload").strip(), "auto")
        # remember_settings (the remote, the branch) runs before the report too
        self.assertEqual(_git(self.vault, "config", "snapshot.remote").strip(), self.remote)

    def test_a_preview_does_not_write_a_probe_file_into_the_source(self):
        with unittest.mock.patch.object(snap.payload_manifest, "fs_clock_probe", return_value=(0, False)) as offset:
            rc, out, err = self.bare("--dry-run")
        self.assertEqual(rc, 0, out + err)
        offset.assert_not_called()

    # -- the hash cache key and window (R4 round) --------------------------------
    def _trusted(self, *, cached, now, window=None, root_dev=None, offset=0):
        """Whether build_manifest reuses the cached hash for one 1 KiB file.

        ``cached`` overrides fields of the cache entry; ``now`` is the candidate
        tuple.  A trusted entry keeps the cached sha ("a" * 64); a rehash makes
        the real one.
        """
        path = self.case / "cache-unit.bin"
        path.write_bytes(b"x" * 1024)
        hashed_at = 1_700_000_000 * 1_000_000_000
        entry = {"size": 1024, "mtime_ns": now[1], "ino": now[3], "sha256": "a" * 64,
                 "at": hashed_at, "ctime": now[5], "dev": now[4]}
        entry.update(cached)
        kwargs = {"clock_offset_ns": offset, "root_dev": root_dev}
        if window is not None:
            kwargs["racy_window_ns"] = window
        manifest, _ = snap.build_manifest(
            {"cache-unit.bin": now}, self.case, {"cache-unit.bin": entry}, 1024, quiet=True, **kwargs
        )
        return manifest["files"][0]["sha256"] == "a" * 64

    OLD = 1_600_000_000 * 1_000_000_000 + 5_000_000  # well before the hash time, not a whole second

    def test_an_edit_that_puts_the_old_mtime_back_is_still_a_new_file(self):
        now = (1024, self.OLD, "100644", 7, 3, 111)
        self.assertTrue(self._trusted(cached={}, now=now))
        # same size, same mtime, same inode -- but the inode change time moved
        self.assertFalse(self._trusted(cached={"ctime": 99}, now=now))

    def _output_of_a_run_with(self, cached: dict, now: tuple) -> str:
        path = self.case / "cache-unit.bin"
        path.write_bytes(b"x" * 1024)
        entry = {"size": 1024, "mtime_ns": now[1], "ino": now[3], "sha256": "a" * 64,
                 "at": 1_700_000_000 * 1_000_000_000, "ctime": now[5], "dev": now[4]}
        entry.update(cached)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            snap.build_manifest({"cache-unit.bin": now}, self.case, {"cache-unit.bin": entry}, 1024)
        return out.getvalue()

    def test_a_file_hashed_again_only_for_its_inode_is_named_as_that(self):
        """ROADMAP Z43: FAT and exFAT renumber inodes on a remount or a trimmed cache (measured),
        so every payload file reads as new; the run says why, and does not call it a change."""
        now = (1024, self.OLD, "100644", 7, 3, 111)
        said = self._output_of_a_run_with({"ino": 99}, now)
        self.assertIn("hashed again only because their inode number changed", said)
        self.assertIn("1 file(s) were hashed again only", said)
        # A changed size or stamp is a real change: the generic note, not this one.
        self.assertNotIn("inode number changed", self._output_of_a_run_with({"mtime_ns": self.OLD + 1_000_000_000}, now))
        self.assertNotIn("inode number changed", self._output_of_a_run_with({}, now))

    def test_an_entry_from_before_the_cache_kept_inodes_is_not_called_renumbered(self):
        """Review 8eb416b (deepseek, gemini, glm): ``None != ino`` counted an old cache entry
        as a renumbering and named a wrong cause."""
        now = (1024, self.OLD, "100644", 7, 3, 111)
        self.assertNotIn("inode number changed", self._output_of_a_run_with({"ino": None}, now))

    def test_the_change_time_in_the_key_moves_on_a_real_in_place_edit(self):
        """Not a synthetic tuple: a file on this filesystem, rewritten in place
        with the same size, the old mtime put back.  On NTFS ``st_ctime`` is the
        creation time and does not move; the key must use the change time."""
        target = self.case / "inplace.bin"
        target.write_bytes(b"A" * 4096)
        before = snap.find_payload_files(self.case, [], 1024)["inplace.bin"]
        st = target.stat()
        time.sleep(0.05)
        with open(target, "r+b") as fh:
            fh.write(b"B" * 4096)
        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))
        after = snap.find_payload_files(self.case, [], 1024)["inplace.bin"]
        self.assertEqual(before[:5], after[:5], "size, mtime, mode, inode, device must all be unchanged")
        self.assertNotEqual(before[5], after[5], "the change time did not move")

    def test_an_entry_written_before_ctime_and_device_were_keyed_is_adopted_not_rehashed(self):
        now = (1024, self.OLD, "100644", 7, 3, 111)
        path = self.case / "cache-unit.bin"
        path.write_bytes(b"x" * 1024)
        legacy = {"size": 1024, "mtime_ns": self.OLD, "ino": 7, "sha256": "a" * 64,
                  "at": 1_700_000_000 * 1_000_000_000}
        manifest, fresh = snap.build_manifest(
            {"cache-unit.bin": now}, self.case, {"cache-unit.bin": legacy}, 1024, quiet=True
        )
        self.assertEqual(manifest["files"][0]["sha256"], "a" * 64)
        self.assertEqual((fresh["cache-unit.bin"]["ctime"], fresh["cache-unit.bin"]["dev"]), (111, 3))

    def test_a_whole_second_mtime_is_trusted_once_it_is_old_enough(self):
        whole = 1_600_000_000 * 1_000_000_000
        now = (1024, whole, "100644", 7, 3, 111)
        self.assertTrue(self._trusted(cached={}, now=now))
        # ...but only with twice the margin: 3 s before the hash is inside it
        near = 1_700_000_000 * 1_000_000_000 - 3_000_000_000
        self.assertFalse(self._trusted(cached={"mtime_ns": near}, now=(1024, near, "100644", 7, 3, 111)))

    def test_an_unprobed_share_is_trusted_only_for_files_an_hour_older_than_their_hash(self):
        hashed_at = 1_700_000_000 * 1_000_000_000
        recent = hashed_at - 600 * 1_000_000_000 + 5_000_000  # 10 minutes before the hash
        now = (1024, recent, "100644", 7, 3, 111)
        self.assertTrue(self._trusted(cached={"mtime_ns": recent}, now=now))
        self.assertFalse(
            self._trusted(cached={"mtime_ns": recent}, now=now, window=snap._UNPROBED_WINDOW_NS)
        )
        self.assertTrue(self._trusted(cached={}, now=(1024, self.OLD, "100644", 7, 3, 111),
                                      window=snap._UNPROBED_WINDOW_NS))

    def test_a_file_on_another_device_than_the_source_gets_the_wide_window(self):
        hashed_at = 1_700_000_000 * 1_000_000_000
        recent = hashed_at - 600 * 1_000_000_000 + 5_000_000
        on_other = (1024, recent, "100644", 7, 9, 111)
        self.assertFalse(self._trusted(cached={"mtime_ns": recent, "dev": 9}, now=on_other, root_dev=3))
        self.assertTrue(self._trusted(cached={"mtime_ns": recent, "dev": 9}, now=on_other, root_dev=9))

    def test_the_gc_history_fetch_asks_the_helper_for_a_strict_listing(self):
        seen = []

        def fake_git(repo, work_tree, args, **kw):
            if args and args[0] == "fetch":
                seen.append(os.environ.get("SEAFILE_STRICT_REFS"))
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        os.environ.pop("SEAFILE_STRICT_REFS", None)
        with unittest.mock.patch.object(snap.gitrun, "git", fake_git):
            snap._hashes_in_history("seafile://lib/x", None)
        self.assertEqual(seen, ["1"])
        self.assertNotIn("SEAFILE_STRICT_REFS", os.environ)

    def test_a_failed_payload_restore_leaves_no_scratch_directory(self):
        self.assertEqual(self.bare()[0], 0)
        with unittest.mock.patch.object(
            snap.payload_restore, "_download_verified", side_effect=snap.SnapshotError("boom")
        ), unittest.mock.patch.object(snap.payload_upload, "_AUTO_UPPER", 8000), \
                unittest.mock.patch.object(snap.payload_upload, "_AUTO_LOWER", 2000):
            rc, out, err, into = self.restore("scratch-gone")
        self.assertNotEqual(rc, 0)
        self.assertFalse((into / ".git" / "grs-restore").exists())

    def test_a_probe_file_a_killed_run_left_behind_is_not_captured(self):
        (self.src / ".grs-clock-probe-4242-1").write_bytes(b"")
        rc, out, err = self.bare()
        self.assertEqual(rc, 0, out + err)
        listing = _git(self.vault, "ls-tree", "-r", "--name-only", "snapshot")
        self.assertNotIn(".grs-clock-probe", listing)
        self.assertIn("small.txt", listing)

    def test_the_probe_removes_old_debris_but_not_a_fresh_file(self):
        old = self.src / ".grs-clock-probe-1-1"
        fresh = self.src / ".grs-clock-probe-2-2"
        old.write_bytes(b"")
        fresh.write_bytes(b"")
        long_ago = time.time() - 7 * 24 * 3600
        os.utime(old, (long_ago, long_ago))
        self.assertIsNotNone(snap._probe_fs_clock(self.src))
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())

    def test_a_change_time_equal_to_the_mtime_in_one_epoch_is_no_change_time_and_not_in_two(self):
        """fable-S2-2: NTFS reports a plain write's change time as its mtime (1601-based), which must NOT
        read as "this volume has no change time"; only 0 and a same-epoch repeat do."""
        mtime = 1_700_000_000_123_456_700
        epoch = 11_644_473_600 * 1_000_000_000
        self.assertTrue(snap.change_time_is_not_its_own(mtime, mtime))
        self.assertTrue(snap.change_time_is_not_its_own(0, mtime))
        self.assertFalse(snap.change_time_is_not_its_own(mtime + epoch, mtime))
        self.assertFalse(snap.change_time_is_not_its_own(mtime + 5_000_000_000, mtime))

    def test_a_file_that_only_starts_like_a_probe_is_a_persons_file(self):
        """fable-E2: the prefix alone matched ``.grs-clock-probe-notes``, which was left out of
        every snapshot and deleted by the next probe once it was old."""
        mine = self.src / ".grs-clock-probe-notes.txt"
        mine.write_bytes(b"my notes")
        long_ago = time.time() - 7 * 24 * 3600
        os.utime(mine, (long_ago, long_ago))
        self.assertFalse(snap.is_clock_probe_debris(mine.name))
        self.assertTrue(snap.is_clock_probe_debris(".grs-clock-probe-4242-1"))
        self.assertIsNotNone(snap._probe_fs_clock(self.src))
        self.assertTrue(mine.exists())
        rc, out, err = self.bare()
        self.assertEqual(rc, 0, out + err)
        self.assertIn(".grs-clock-probe-notes.txt",
                      _git(self.vault, "ls-tree", "-r", "--name-only", "snapshot"))

    def test_an_unmeasurable_clock_is_said_once_per_vault(self):
        git_dir = self.vault / ".git"
        self.vault.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", str(self.vault)], check=True, capture_output=True)

        def unmeasurable(source, *, note=print, **kw):
            note("note: the source is on a network share and its clock could not be measured")
            return 0, True

        out = io.StringIO()
        with unittest.mock.patch.object(snap.payload_manifest, "fs_clock_probe", unmeasurable), \
                contextlib.redirect_stdout(out):
            snap._clock_offset_once_noted(git_dir, self.src)
            snap._clock_offset_once_noted(git_dir, self.src)
        self.assertEqual(out.getvalue().count("could not be measured"), 1)

    def test_restore_paths_are_extended_on_windows_and_untouched_elsewhere(self):
        long_dir = self.case.joinpath(*(["d" * 40] * 8))
        got = snap.extended_path(long_dir / "f.bin")
        if os.name == "nt":
            self.assertTrue(str(got).startswith(chr(92) * 2 + "?" + chr(92)))
            self.assertEqual(snap.extended_path(got), got)  # idempotent
            self.assertEqual(snap.extended_path(pathlib.Path("rel") / "x"), pathlib.Path("rel") / "x")
        else:
            self.assertEqual(got, long_dir / "f.bin")

    def test_the_vault_and_the_restored_clone_allow_long_paths(self):
        self.assertEqual(self.bare()[0], 0)
        self.assertEqual(_git(self.vault, "config", "core.longpaths").strip(), "true")
        self.assertEqual(_git(self.vault, "config", "core.quotepath").strip(), "false")
        rc, out, err, into = self.restore("longpaths")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(_git(into, "config", "core.longpaths").strip(), "true")
        self.assertEqual(_git(into, "config", "core.quotepath").strip(), "false")

    def test_the_payload_store_is_reported_once_a_week_and_never_changed(self):
        # The first run of a vault only starts the clock: what a report would
        # say is what that run just printed.
        rc, out, err = self.bare()
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("payload store report", out)
        self.assertTrue(_git(self.vault, "config", "snapshot.payloadgcreport").strip())
        before = dict(self.server_files())
        _git(self.vault, "config", "snapshot.payloadgcreport", str(time.time() - 8 * 86400))
        (self.src / "big1.bin").write_bytes(bytes(b ^ 0x01 for b in self.big1))
        rc, out, err = self.bare()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("payload store report (report only", out)
        self.assertIn("unused :", out)
        # report-only: nothing it wrote to the server is gc state
        added = {k for k in self.server_files() if k not in before}
        self.assertFalse(any("pending" in k or "gc-" in k.lower() for k in added), added)
        # and it is not due again
        (self.src / "big1.bin").write_bytes(bytes(b ^ 0x02 for b in self.big1))
        rc, out, err = self.bare()
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("payload store report", out)

    def test_a_scheduled_command_line_with_retired_options_still_backs_up(self):
        """A saved task that passes one of the options removed in 0.12 goes on: it snapshots and pushes, exits 0 even under --exit-warnings, says each one once and does what a run without them does."""
        self.assertEqual(self.bare()[0], 0)          # starts the report's clock
        _git(self.vault, "config", "snapshot.payloadgcreport", str(time.time() - 8 * 86400))
        (self.src / "big1.bin").write_bytes(bytes(b ^ 0x01 for b in self.big1))
        before = self.remote_ref("refs/heads/snapshot")
        with unittest.mock.patch.object(snap.profile, "auto_incremental_repack") as repack:
            rc, out, err = self.bare("--payload-jobs", "4", "--no-repack", "--payload-report-days=0", "--exit-warnings")
        self.assertEqual(rc, 0, out + err)
        self.assertNotEqual(self.remote_ref("refs/heads/snapshot"), before, "nothing was pushed")
        for flag in ("--payload-jobs", "--no-repack", "--payload-report-days"):
            self.assertEqual(err.count(f"Note: {flag} was removed in 0.12 and does nothing"), 1, err)
        repack.assert_called_once()
        self.assertIn("payload store report", out)

    def test_a_failing_report_never_fails_the_run_that_pushed(self):
        self.assertEqual(self.bare()[0], 0)   # starts the clock
        aged = str(int(time.time() - 8 * 86400))
        _git(self.vault, "config", "snapshot.payloadgcreport", aged)
        (self.src / "big1.bin").write_bytes(bytes(b ^ 0x01 for b in self.big1))
        with unittest.mock.patch.object(snap.payload_gc_run, "payload_gc", side_effect=snap.SnapshotError("boom")):
            rc, out, err = self.bare()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("payload report skipped: boom", out)
        # a failed report is retried next time: the stamp is still the aged one
        self.assertEqual(_git(self.vault, "config", "snapshot.payloadgcreport").strip(), aged)


class HashCacheKeyTests(unittest.TestCase):
    """Each part of the hash cache's key must refuse to vouch on its own (PAYLOAD D6).

    The named tests drove real edits, in which the racy window and the change time
    both catch the same rewrite: removing either left them green (mutation checks in
    two reviews).  Here the cache entry is forged with a wrong hash, so whether the
    cache vouched is read straight off the result, and exactly one part of the key
    differs per case.
    """

    SIZE = 5
    MTIME = 1_600_000_000_123_456_700   # not a whole second, so the window does not double
    CTIME = MTIME + 7_000_000           # differs from the mtime: the volume has a change time
    INO, DEV = 4242, 7
    FORGED = "0" * 64

    def _hash_with(self, **changes) -> str:
        """The sha the manifest records when the cache entry differs by ``changes``."""
        entry = {
            "size": self.SIZE, "mtime_ns": self.MTIME, "ino": self.INO, "dev": self.DEV,
            "ctime": self.CTIME, "sha256": self.FORGED,
            "at": self.MTIME + 10 * 1_000_000_000,   # hashed ten seconds after the edit
        }
        entry.update(changes)
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "f.bin").write_bytes(b"hello")
            candidates = {"f.bin": (self.SIZE, self.MTIME, "100644", self.INO, self.DEV, self.CTIME)}
            manifest, _cache = snap.build_manifest(
                candidates, root, {"f.bin": entry}, 1, quiet=True, root_dev=None,
            )
        return manifest["files"][0]["sha256"]

    def test_an_entry_that_matches_in_every_part_is_trusted(self):
        self.assertEqual(self._hash_with(), self.FORGED, "the control: a matching, old entry vouches")

    def test_each_part_of_the_key_refuses_on_its_own(self):
        real = hashlib.sha256(b"hello").hexdigest()
        cases = {
            "size": {"size": self.SIZE + 1},
            "mtime": {"mtime_ns": self.MTIME - 1_000},
            "inode": {"ino": self.INO + 1},
            "device": {"dev": self.DEV + 1},
            "change time": {"ctime": self.CTIME + 1},
            # hashed half a second after the edit: inside the racy window
            "racy window": {"at": self.MTIME + 500_000_000},
        }
        for part, change in cases.items():
            self.assertEqual(self._hash_with(**change), real, f"the {part} alone did not stop the cache vouching")


class PayloadSkipChangingTests(_PayloadFixture):
    """One payload file that is always being written must not stop every snapshot."""

    def _live(self, name: str):
        """A stat check that says ``name`` changed while it was read (a live file)."""
        real = snap._unchanged

        def check(source, rel, size, mtime_ns):
            return False if rel == name else real(source, rel, size, mtime_ns)

        return unittest.mock.patch.object(snap.payload_upload, "_unchanged", check)

    def _manifest(self) -> dict:
        return json.loads(_git(self.vault, "show", "snapshot:.seafile-payload/manifest.json"))

    def test_a_live_file_stops_the_run_by_default_and_the_error_names_the_way_out(self):
        with self._live("big1.bin"):
            rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0)
        self.assertIn("changed while the run was in progress", out + err)
        self.assertIn("--payload-skip-changing", out + err)

    def test_skip_changing_snapshots_everything_else_and_names_the_file(self):
        with self._live("big1.bin"):
            rc, out, err = self.snapshot("--payload-skip-changing")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("Warning: 1 payload file(s) changed while they were being read", out)
        self.assertIn("big1.bin", out)
        self.assertIn("are NOT in this snapshot", out)
        manifest = self._manifest()
        self.assertEqual({f["path"] for f in manifest["files"]}, {"sub/big2.bin"})
        self.assertEqual(manifest["snapshot"], snap.manifest_snapshot_id(manifest["files"]))
        files = self.server_files()
        self.assertEqual(files[self.object_key(self.big2)], self.big2)
        self.assertNotIn(self.object_key(self.big1), files, "the live file was never named")
        self.assertIn("small.txt", _git(self.vault, "ls-tree", "-r", "--name-only", "snapshot"))
        self.assertNotIn("big1.bin", _git(self.vault, "ls-tree", "-r", "--name-only", "snapshot"))
        # the snapshot restores, without the file it said it left out
        rc, out, err, into = self.restore("restored")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((into / "sub" / "big2.bin").read_bytes(), self.big2)
        self.assertFalse((into / "big1.bin").exists())

    def test_a_changing_file_does_not_take_its_identical_twin_s_object_with_it(self):
        """gemini-S3-1 (review c305b0a): two files of one content share one object, uploaded from the first
        by path; when that one changed and was left out, the other stayed in the manifest naming an object
        that was never uploaded."""
        (self.src / "twin.bin").write_bytes(self.big1)
        with self._live("big1.bin"):
            rc, out, err = self.snapshot("--payload-skip-changing")
        self.assertEqual(rc, 0, out + err)
        manifest = self._manifest()
        self.assertIn("twin.bin", {f["path"] for f in manifest["files"]})
        self.assertNotIn("big1.bin", {f["path"] for f in manifest["files"]})
        self.assertEqual(self.server_files()[self.object_key(self.big1)], self.big1,
                         "the object the manifest names was never uploaded")

    def test_the_next_quiet_run_picks_the_file_up_again(self):
        with self._live("big1.bin"):
            self.assertEqual(self.snapshot("--payload-skip-changing")[0], 0)
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(
            {f["path"] for f in self._manifest()["files"]}, {"big1.bin", "sub/big2.bin"}
        )

    def test_skip_changing_does_not_combine_with_the_other_modes(self):
        rc, out, err = self.run_tool(
            "restore", "--remote", self.remote, "--into", self.case / "x", "--payload-skip-changing"
        )
        self.assertEqual(rc, snap.EXIT_USAGE, out + err)
        self.assertIn("--payload-skip-changing does not apply to restore", err)


class PayloadTuningTests(_PayloadFixture):
    """A new vault measures this machine and its link once and remembers the cut-off."""

    def setUp(self):
        super().setUp()
        (self.src / "big1.bin").unlink()
        (self.src / "sub" / "big2.bin").unlink()
        # ~0.6 under a fast deflate: in git at the default cut-off, payload at 0.5
        (self.src / "half.bin").write_bytes(os.urandom(1800) + b"\0" * 1200)
        self.addCleanup(unittest.mock.patch.stopall)
        for name, value in (("_AUTO_UPPER", 8000), ("_AUTO_LOWER", 2000),
                            ("_WHATIF_MIN_BYTES", 1000), ("_PROBE_BYTES", 65536)):
            unittest.mock.patch.object(getattr(snap, snap._OWNER[name]), name, value).start()
        # Deflate far slower than any link the probe can measure on loopback, so the
        # break-even is below the floor however loaded the machine running the suite is
        # (at 20 MiB/s a busy runner's 5 MiB/s upload put it at 0.52, not 0.50).
        unittest.mock.patch.object(snap.placement, "measure_deflate_mibs", return_value=1.0).start()

    def paid(self) -> set[str]:
        manifest = json.loads(_git(self.vault, "show", "snapshot:.seafile-payload/manifest.json"))
        return {f["path"] for f in manifest["files"]}

    def setting(self, key: str) -> str:
        return snap._config(self.vault, key)

    def no_probe(self):
        return unittest.mock.patch.object(
            snap.placement, "probe_link", side_effect=AssertionError("the link was probed"))

    def test_the_cutoff_is_where_payload_and_git_take_equally_long_within_bounds(self):
        # fast link, slow deflate: payload wins at any ratio, so the floor
        self.assertEqual(snap.tuned_ratio(20.0, 500.0, 300.0), 0.5)
        # a slow link with a fast deflate: compressing in git pays, so the ceiling
        self.assertEqual(snap.tuned_ratio(500.0, 0.5, 0.5), 0.9)
        # in between it is the break-even itself
        middle = snap.tuned_ratio(88.0, 2.0, 1.2)
        self.assertGreater(middle, 0.5)
        self.assertLess(middle, 0.9)
        self.assertAlmostEqual(middle, 1.2 * (1 / 2.0 + 1 / 2000.0 - 1 / 88.0), places=6)

    def test_the_ratio_argument_is_a_ratio_or_measure(self):
        self.assertEqual(snap.parse_ratio_argument("measure"), "measure")
        self.assertEqual(snap.parse_ratio_argument("0.5"), 0.5)
        with self.assertRaises(argparse.ArgumentTypeError):
            snap.parse_ratio_argument("fast")

    def test_the_probe_measures_the_link_and_leaves_nothing_behind(self):
        with unittest.mock.patch.dict(os.environ, self.env):
            result = snap.probe_link(self.remote)
        self.assertIsNotNone(result)
        self.assertGreater(result["single"], 0)
        self.assertGreater(result["upload"], 0)
        self.assertFalse(result["in_use"])
        self.assertEqual(self.object_count(), 0, self.stored_names())

    def test_a_new_vault_measures_once_and_remembers(self):
        rc, out, err = self.bare()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("tuned: cut-off 0.50", out)
        self.assertEqual(self.paid(), {"half.bin"})  # the 0.6 file moved to payload
        self.assertEqual(self.setting("snapshot.payloadratio"), "0.5")
        self.assertEqual(self.setting("snapshot.payloadratiosource"), "measured")
        self.assertGreater(float(self.setting("snapshot.uplink")), 0)
        self.assertGreater(float(self.setting("snapshot.uplink1")), 0)
        self.assertNotIn("assumed", out)  # the tip would have used the rates just measured
        # the next run remembers: no probe, same placement
        (self.src / "small.txt").write_bytes(b"changed\n")
        with self.no_probe():
            rc, out, err = self.bare()
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("tuned:", out)
        self.assertEqual(self.paid(), {"half.bin"})

    def test_a_slow_measured_link_is_remembered_as_measured_not_as_zero(self):
        """The rates were stored with one decimal, so a probe slower than
        0.05 MiB/s (a loaded runner, a bad connection) was kept as "0.0", read
        back as unusable and replaced by the assumed 53 MiB/s: the opposite of
        what was measured.  It also made the test above fail on a busy machine."""
        snap.ensure_vault(self.vault, "snapshot")
        snap.remember_tuning(
            self.vault, {"ratio": 0.5, "upload": 0.0312, "single": 0.0187}, dry_run=False
        )
        self.assertGreater(float(self.setting("snapshot.uplink")), 0)
        self.assertGreater(float(self.setting("snapshot.uplink1")), 0)
        upload, single, assumed = snap.link_rates(snap._read_local_config_map(self.vault))
        self.assertAlmostEqual(upload, 0.0312, places=4)
        self.assertAlmostEqual(single, 0.0187, places=4)
        self.assertFalse(assumed, "a measured rate is not an assumed one")
        # ordinary rates keep their short form
        snap.remember_tuning(
            self.vault, {"ratio": 0.5, "upload": 53.21, "single": 32.0}, dry_run=False
        )
        self.assertEqual(self.setting("snapshot.uplink"), "53.21")
        self.assertEqual(self.setting("snapshot.uplink1"), "32")

    def test_an_established_vault_is_never_tuned_on_its_own(self):
        snap.ensure_vault(self.vault, "snapshot")
        _git(self.vault, "config", "snapshot.payload", "auto")
        with self.no_probe():
            rc, out, err = self.bare()
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("tuned:", out)
        self.assertNotIn("half.bin", self.paid_or_empty())

    def paid_or_empty(self) -> set[str]:
        try:
            return self.paid()
        except subprocess.CalledProcessError:
            return set()

    def test_a_remote_that_already_holds_payload_keeps_its_cutoff(self):
        self.orphan()  # another machine's object: the store is in use
        rc, out, err = self.bare()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("already holds payload objects", out)
        self.assertEqual(self.setting("snapshot.payloadratio"), "")
        self.assertNotIn("half.bin", self.paid_or_empty())
        self.assertEqual([n for n in self.stored_names() if ".part-" in n], [])  # nothing uploaded

    def test_a_probe_that_fails_leaves_the_default_and_the_run_succeeds(self):
        with unittest.mock.patch.object(snap.placement, "probe_link", return_value=None):
            rc, out, err = self.bare()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("could not measure the link", out)
        self.assertEqual(self.setting("snapshot.payloadratio"), "")

    def test_measure_asks_again_even_for_an_established_vault_and_a_shared_remote(self):
        snap.ensure_vault(self.vault, "snapshot")
        _git(self.vault, "config", "snapshot.payload", "auto")
        _git(self.vault, "config", "snapshot.payloadratio", "0.9")
        self.orphan()
        rc, out, err = self.bare("--payload-auto-ratio", "measure")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("tuned: cut-off 0.50", out)
        self.assertEqual(self.setting("snapshot.payloadratio"), "0.5")

    def test_a_typed_ratio_is_not_overridden(self):
        with self.no_probe():
            rc, out, err = self.bare("--payload-auto-ratio", "0.9")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.setting("snapshot.payloadratio"), "0.9")
        self.assertEqual(self.setting("snapshot.payloadratiosource"), "typed")

    def test_a_dry_run_never_touches_the_server_to_measure(self):
        with self.no_probe():
            rc, out, err = self.bare("--dry-run")
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("tuned:", out)



class ARetiredListThatIsNotThere(_PayloadFixture):
    """A retired list is a second chance to find a copy: without it a restore goes on, and nothing is called lost on its word (review of 2026-12-15)."""

    def test_a_missing_list_does_not_stop_the_restore_of_files_that_are_all_there(self):
        from git_remote_seafile import payload2
        self.assertEqual(self.snapshot()[0], 0)
        self.orphan()
        self.assertEqual(self.gc("--payload-delete")[0], 0)
        lists = [r.name for r in self.head().state.retired]
        self.assertTrue(lists)
        prefix = self.base[: -len("/payload")]
        for name in lists:
            self.stub.files[REPO_ID].pop(f"{prefix}/lists2/{name}")
        payload2.reset()
        rc, out, err, into = self.restore("after")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("a retired list is damaged", err)
        self.assertTrue((into / "big1.bin").is_file())

    def test_a_list_that_cannot_be_asked_for_records_nothing_as_lost(self):
        from git_remote_seafile import lists2
        from git_remote_seafile.client import SeafileAPIError
        self.assertEqual(self.snapshot()[0], 0)
        reuse = os.urandom(2500)
        self.orphan(reuse)
        (self.src / "reuse.bin").write_bytes(reuse)
        with unittest.mock.patch.object(snap.remote_ops, "push_snapshot", side_effect=snap.SnapshotError("net down")):
            self.assertNotEqual(self.snapshot()[0], 0)
        self.assertEqual(self.gc("--payload-delete")[0], 0)
        (self.src / "reuse.bin").write_bytes(os.urandom(2600))
        real = lists2.read_list

        def down(client, rid, path, name, sha256):
            if name.startswith(("removed-", "replaced-")):
                raise SeafileAPIError("HTTP 503")
            return real(client, rid, path, name, sha256)

        # without the folder listing that would find the copy by itself: only the list names it then
        with unittest.mock.patch.object(lists2, "read_list", down), unittest.mock.patch.object(snap.payload_upload, "_unlisted_paths", return_value=[]):
            rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("nothing was pushed or recorded as lost", out + err)
        self.assertRegex(out + err, r"Warning: the retired list \S+ could not be read \(HTTP 503\)")
        self.assertEqual(self.head().state.lost, ())

class AFileThatIsStillBeingCopied(_PayloadFixture):
    """W672: the size came from the walk and the hash from a read that can be hours later; beside a file with the same bytes nothing looked at it again."""

    def snapshot_while_it_grows(self, *same: str) -> bytes:
        whole = os.urandom(9000)
        for name in same:
            (self.src / name).write_bytes(whole)
        (self.src / "m.bin").write_bytes(whole[:4000])
        real = snap.payload_manifest.build_manifest

        def later(*args, **kwargs):
            (self.src / "m.bin").write_bytes(whole)
            os.utime(self.src / "m.bin", (1_700_000_000.5, 1_700_000_000.5))          # old enough for its record to be trusted
            return real(*args, **kwargs)
        with unittest.mock.patch.object(snap.payload_manifest, "build_manifest", later):
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        return whole

    def test_is_recorded_with_the_size_of_the_bytes_that_were_read(self):
        for same in (("a.bin", "z.bin"), ("a.bin",), ("z.bin",), ()):
            with self.subTest(same):
                self.setUp()
                whole = self.snapshot_while_it_grows(*same)
                rc, _out, err, into = self.restore("r1")
                self.assertEqual(rc, 0, err)
                self.assertEqual((into / "m.bin").read_bytes(), whole)
                rc, out, err = self.snapshot()
                self.assertEqual(rc, 0, err)
                self.assertNotIn("] m.bin", out)          # the record of the hash is that of the file as it was read

    def test_a_wrong_size_that_an_earlier_version_recorded_loses_no_file(self):
        """The snapshot that names it was never pushed; the whole copy on the server was called lost."""
        for size in (4000, 20000):          # of before it grew, and of before it shrank
            with self.subTest(size):
                self.setUp()
                self.wrong_size(size)

    def wrong_size(self, size: int) -> None:
        self.assertEqual(self.snapshot()[0], 0)
        whole = os.urandom(9000)
        for name in ("a.bin", "m.bin"):
            (self.src / name).write_bytes(whole)
        real = snap.payload_manifest.build_manifest

        def as_before(*args, **kwargs):
            manifest, cache = real(*args, **kwargs)
            for item in manifest["files"]:
                if item["path"] == "m.bin":
                    item["size"] = size
            return manifest, cache
        with unittest.mock.patch.object(snap.payload_manifest, "build_manifest", as_before), \
                unittest.mock.patch.object(snap.payload_upload, "verify_payload_before_push", side_effect=snap.common.SnapshotError("the connection failed")):
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 1, out + err)
        for name in ("a.bin", "m.bin"):
            (self.src / name).unlink()
        rc, out, err = self.snapshot()
        self.assertEqual((rc, "lost" in out + err), (0, False), out + err)
        rc, _out, err, into = self.restore("r1", "--ref", "snapshot~1", "--only", "a.bin")
        self.assertEqual(rc, 0, err)
        self.assertEqual((into / "a.bin").read_bytes(), whole)
        rc, out, err = self.gc()
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("NOT on the server", out + err)

    def test_one_that_is_changed_in_place_after_the_read_is_read_again(self):
        """Review of W672: Windows is asked for the change time by name, and the one of after the change stood beside the hash of before it."""
        big, old = self.src / "big1.bin", (1_700_000_000.5, 1_700_000_000.5)
        os.utime(big, old)
        self.assertEqual(self.snapshot()[0], 0)
        real, new, once = snap.payload_upload.hash_and_size, os.urandom(5000), []

        def changed_after(path, *args, **kwargs):
            found = real(path, *args, **kwargs)
            if path.name == "big1.bin" and not once:
                once.append(1)
                with open(big, "r+b") as handle:
                    handle.write(new)
                os.utime(big, old)
            return found
        with unittest.mock.patch.object(snap.payload_upload, "hash_and_size", changed_after):
            self.assertEqual(self.snapshot("--payload-rehash")[0], 0)
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, err)
        self.assertIn("] big1.bin", out)
        self.assertEqual((self.restore("r1")[3] / "big1.bin").read_bytes(), new)


class TheCommitThatIsReported(_PayloadFixture):
    def test_is_the_one_that_was_pushed_when_another_machine_was_first(self):
        """W673: ``--json`` named the commit from before the race, which is on no branch and cannot be restored."""
        self.assertEqual(self.snapshot()[0], 0)
        (self.src / "new.txt").write_bytes(b"n")
        first = self.remote_ref("refs/heads/snapshot")
        blob = subprocess.run(["git", "-C", str(self.vault), "commit-tree", f"{first}^{{tree}}", "-p", first, "-m", "another machine"], env=self.env, capture_output=True, text=True, check=True).stdout.strip()
        real = snap.payload_upload.verify_payload_before_push
        once = []

        def overtaken(*args, **kwargs):
            found = real(*args, **kwargs)
            if not once:
                once.append(1)
                subprocess.run(["git", "-C", str(self.vault), "push", "-q", self.remote, f"{blob}:refs/heads/snapshot"], env=self.env, capture_output=True, check=True)
            return found
        with unittest.mock.patch.object(snap.payload_upload, "verify_payload_before_push", overtaken):
            rc, out, err = self.snapshot("--json")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("re-parenting the snapshot", out + err)
        self.assertEqual(json.loads(out)["result"]["commit"], self.remote_ref("refs/heads/snapshot"))


if __name__ == "__main__":
    unittest.main()


class AListingThatMissesAFile(_PayloadFixture):
    def test_a_name_the_listing_does_not_show_waits_the_month_like_any_unused_one(self):
        """W377: dropped from the index at once, a file the listing had only missed was named by nothing and swept."""
        self.assertEqual(self.snapshot()[0], 0)
        key = self.orphan()
        del self.stub.files[REPO_ID][key]
        rc, out, err = self.gc("--payload-delete")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.aside(key), [key])


class AnOldWriteWhileTheCleanupWorks(_PayloadFixture):
    def test_it_is_seen_again_just_before_the_entry_that_takes_files_out_of_use(self):
        """An older version pushed after the cleanup's first look (upgrade review 2026-12-25, 2): what looked unused may be what its branch needs."""
        from git_remote_seafile import payload2
        self.assertEqual(self.snapshot()[0], 0)
        key = self.orphan()
        real = payload2.write_indexes

        def pushes_meanwhile(*args, **kwargs):
            self.stub.files[REPO_ID]["/pvault/refs/heads/late"] = b"a" * 40 + b"\n"
            return real(*args, **kwargs)

        with unittest.mock.patch.object(payload2, "write_indexes", pushes_meanwhile):
            rc, out, err = self.gc("--payload-delete")
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("an older version of git-remote-seafile wrote into this repository", err)
        self.assertEqual(self.aside(key), [], "nothing was taken out of use")


class KeptBranchTests(_PayloadFixture):
    """What a run sets aside because another machine got there first goes to the remote with its large files (round 7, W82): the advice to push it by hand could not work."""

    def diverge(self, source_still_has_it: bool, leftover_gone: bool = False) -> "tuple[bytes, str]":
        """Machine B's push fails after its upload, machine A goes on, and B runs again."""
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        src_b, self.vault_b = self.case / "src-b", self.case / "vault-b"
        shutil.copytree(self.src, src_b)
        big3 = os.urandom(6000)
        (src_b / "big3.bin").write_bytes(big3)
        args = ("--vault", self.vault_b, "--remote", self.remote, "--payload-min-size", "1000")
        self.stub.faults["upload_fail_path"] = "/pvault/log/"
        rc, out, err = self.run_tool(src_b, *args)
        self.assertNotEqual(rc, 0, "the push fails after the upload")
        self.stub.faults.pop("upload_fail_path")
        discarded = [line.split()[0] for line in _git(self.vault_b, "reflog", "--format=%H", "refs/heads/snapshot").splitlines()][1]
        _git(self.vault_b, "update-ref", "refs/heads/snapshot", discarded)          # as if the run was killed before it rolled back
        (self.src / "a2.txt").write_bytes(b"a2\n")
        self.assertEqual(self.snapshot()[0], 0)
        if not source_still_has_it:
            (src_b / "big3.bin").unlink()
        (src_b / "b2.txt").write_bytes(b"b2\n")
        if leftover_gone:
            files = self.stub.files[next(iter(self.stub.files))]
            for path in [p for p in files if p.startswith(f"{self.objects}/{_sha(big3)[:2]}/{_sha(big3)}")]:
                del files[path]
        rc, out, err = self.run_tool(src_b, *args)
        if leftover_gone:          # the file is nowhere: the branch goes all the same with it recorded as lost, and the run says so once
            kept = f"snapshot-kept-{discarded[:12]}"
            self.assertEqual(rc, 1, out + err)
            self.assertIn("big3.bin", err)
            self.assertIn("Warning: on the set-aside branch", err)
            self.assertEqual(self.remote_ref(f"refs/heads/{kept}"), discarded)
            (src_b / "b3.txt").write_bytes(b"b3\n")
            rc, out, err = self.run_tool(src_b, *args)
            self.assertEqual(rc, 0, "a lost file does not fail every run after it: " + out + err)
            return big3, kept
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("push origin", out + err)
        return big3, f"snapshot-kept-{discarded[:12]}"

    def check_restores(self, big3: bytes, kept: str) -> None:
        rc, out, err, into = self.restore("kept", "--branch", kept)
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((into / "big3.bin").read_bytes(), big3)

    def test_it_is_pushed_with_its_large_files_from_the_source(self):
        self.check_restores(*self.diverge(source_still_has_it=True))

    def test_one_that_cannot_be_sent_is_said_and_stays(self):
        _big3, kept = self.diverge(source_still_has_it=True)
        work = self.vault_b
        git_dir = work / ".git" if (work / ".git").is_dir() else work
        err = io.StringIO()
        with unittest.mock.patch.dict(os.environ, self.env), contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            sent = snap.remote_ops.push_kept_branches(git_dir, work, "seafile://no-such-library/x", "snapshot")
        self.assertFalse(sent)
        self.assertIn(f"Warning: the set-aside branch {kept} was not sent", err.getvalue())
        self.assertTrue(_git(work, "rev-parse", kept).strip(), "it stays in the vault")

    def test_a_server_that_fails_while_one_is_sent_does_not_end_the_run(self):
        """W553: what the package raised there ended the run as "failed", though the snapshot was stored: nothing said so, and its settings were not remembered."""
        _big3, kept = self.diverge(source_still_has_it=True)
        _git(self.vault_b, "config", "--unset-all", "seafilesnapshot.keptpushed")
        real = snap.payload_upload.verify_payload_before_push

        def fails(git_dir: object, work: object, remote: str, on_remote: object, tip: str, manifest: object) -> object:
            if tip == _git(self.vault_b, "rev-parse", kept).strip():
                raise SeafileAPIError("listing the log failed: 503")
            return real(git_dir, work, remote, on_remote, tip, manifest)

        (self.case / "src-b" / "b4.txt").write_bytes(b"b4\n")
        with unittest.mock.patch.object(snap.payload_upload, "verify_payload_before_push", fails):
            rc, out, err = self.run_tool(self.case / "src-b", "--vault", self.vault_b, "--remote", self.remote, "--payload-min-size", "1000", "--exclude", "*.none")
        self.assertEqual(rc, 1, out + err)
        self.assertIn(f"Warning: the set-aside branch {kept} was not sent", err)
        self.assertIn("the snapshot was taken, but something else in this run failed", err)
        self.assertIn("*.none", _git(self.vault_b, "config", "--get-all", "snapshot.exclude"))

    def test_a_failure_after_the_push_says_the_snapshot_went(self):
        for error in (snap.SnapshotError("the configuration is locked"), SeafileAPIError("503")):
            with self.subTest(type(error).__name__), unittest.mock.patch.object(snap.run_settings, "remember_settings", side_effect=error):
                (self.src / "a3.txt").write_bytes(str(error).encode())
                rc, out, err = self.snapshot()
                self.assertEqual(rc, 1, out + err)
                self.assertIn(f"Error: {error} (The snapshot itself was pushed before this", err)
        with unittest.mock.patch.object(snap.payload_gc_run, "payload_command", side_effect=SeafileAPIError("503")):
            rc, out, err = self.snapshot()
        self.assertNotIn("was pushed", err, "of this run, not of the one before it")

    def test_the_report_after_the_push_never_fails_the_run(self):
        said = io.StringIO()
        with unittest.mock.patch.object(snap.run_settings, "_read_config_key", side_effect=OSError("git did not start")), contextlib.redirect_stdout(said):
            self.assertFalse(snap.payload_cli.maybe_report_payload_gc(self.case, self.case, self.remote))
        self.assertIn("payload report skipped: git did not start", said.getvalue())

    def lose(self, data: bytes) -> None:
        files = self.stub.files[next(iter(self.stub.files))]
        gone = [p for p in files if p.startswith(f"{self.objects}/") and _sha(data) in p]
        self.assertTrue(gone)
        for path in gone:
            del files[path]

    def report(self, code: int, *args: object) -> str:
        rc, out, err = self.run_tool("payload", "gc", "--remote", self.remote, *args)
        self.assertEqual(rc, code, out + err)
        return out

    def test_what_payload_gc_says_of_a_missing_file_works_in_an_unchanged_folder(self):
        """W554: it said that the newest snapshot needs files the server does not have, and nothing of what to do."""
        self.assertEqual(self.snapshot()[0], 0)
        self.lose(self.big1)
        said = self.report(3)
        self.assertIn("A snapshot of a folder that holds those files as they were uploads them again, whatever its branch", said)
        self.assertRegex(said, r"the newest snapshot of a branch or tag needs 1 of them: snapshot \([^()]+\)\. ")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.report(0)

    def test_a_file_only_another_branch_needs_is_named_with_it_and_uploaded_from_any_folder(self):
        """W555: "take a new snapshot" did nothing for a set-aside branch, which never gets one, and ``payload gc`` stayed at exit 3 with the same words."""
        big3, kept = self.diverge(source_still_has_it=False)
        self.lose(big3)
        self.assertIn(f"needs 1 of them: {kept} (big3.bin). ", self.report(3))
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn(f"{kept} (big3.bin). ", self.report(3), "a folder without the file mends nothing, and it was not said to")
        (self.src / "back.bin").write_bytes(big3)
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("Warning", self.report(0), "the name that is gone is listed still, and another copy is there")
        self.check_restores(big3, kept)

    def test_the_advice_says_when_a_folder_that_holds_the_file_does_not_help(self):
        big3, kept = self.diverge(source_still_has_it=False)
        self.lose(big3)
        (self.src / "back.bin").write_bytes(big3)
        rc, out, err = self.run_tool(self.src, "--vault", self.vault, "--remote", self.remote, "--payload-min-size", "50000")
        self.assertEqual(rc, 0, out + err)
        said = self.report(3)
        self.assertIn(f"{kept} (big3.bin). ", said)
        self.assertIn("if they count as large files there (--payload-min-size)", said)

    def test_a_file_put_back_on_the_server_counts_and_that_is_said_only_while_it_is_listed(self):
        self.assertEqual(self.snapshot()[0], 0)
        files = self.stub.files[next(iter(self.stub.files))]
        held = {p: data for p, data in files.items() if p.startswith(f"{self.objects}/") and _sha(self.big1) in p}
        self.lose(self.big1)
        from git_remote_seafile import payload2
        self.assertIn(f"may still hold 1 of them, under {self.objects}: put back there under the same name", self.report(3))
        files.update(held)
        self.report(0)
        self.lose(self.big1)
        with unittest.mock.patch.object(payload2, "read_listing", return_value=payload2.Listing({})):
            self.assertNotIn("put back there", self.report(3))

    def test_what_is_said_of_each_kind_of_branch(self):
        say = snap.payload_gc_run._needed_by
        grows = "a new snapshot of a branch is whole"
        a, b = "a" * 64, "b" * 64
        self.assertIn(grows, say({"snapshot": {a: ["x"]}, "tag v1": {a: ["x"]}}, {a}))
        for name in ("tag v1", "snapshot-kept-0123456789ab", "snapshot-kept-0123456789ab in the vault"):
            self.assertNotIn(grows, say({name: {a: ["x"]}, "snapshot": {b: ["y"]}}, {a}), name)
        self.assertIn("snapshot (x\\x1b[2J, y). ", say({"snapshot": {a: ["y", "x\x1b[2J"]}}, {a}), "both paths of one file, and no control characters")

    def test_the_report_after_a_push_names_a_branch_the_remote_has_as_the_remotes(self):
        self.assertEqual(self.snapshot()[0], 0)
        self.lose(self.big1)
        said = io.StringIO()
        with unittest.mock.patch.dict(os.environ, self.env), contextlib.redirect_stdout(said):
            snap.payload_gc_run.payload_gc(self.remote, self.vault, delete=False, from_vault=True)
        self.assertRegex(said.getvalue(), r"needs 1 of them: snapshot \(")

    def test_a_branch_nobody_needs_can_be_deleted_where_it_is_named(self):
        big3, kept = self.diverge(source_still_has_it=False)
        self.lose(big3)
        self.assertIn(f"needs 1 of them: {kept} (big3.bin). ", self.report(3, "--vault", self.vault_b), "once, though the vault has it too")
        with unittest.mock.patch.dict(os.environ, self.env):
            _git(self.vault_b, "push", "-q", self.remote, "--delete", kept)
        self.report(0)
        self.assertIn(f"needs 1 of them: {kept} in the vault (big3.bin). ", self.report(3, "--vault", self.vault_b))
        _git(self.vault_b, "branch", "-q", "-D", kept)
        self.report(0, "--vault", self.vault_b)

    def test_a_file_that_changed_since_leaves_only_the_old_snapshot_incomplete(self):
        self.assertEqual(self.snapshot()[0], 0)
        self.lose(self.big1)
        name = next(p for p in self.src.rglob("*") if p.is_file() and p.read_bytes() == self.big1)
        name.write_bytes(os.urandom(len(self.big1)))
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        said = self.report(0)
        self.assertIn("are NOT on the server", said)
        self.assertNotIn("the newest snapshot of a branch or tag needs", said)

    def test_a_branch_whose_check_after_the_push_failed_is_checked_again(self):
        _big3, _kept = self.diverge(source_still_has_it=True)
        work = self.vault_b
        git_dir = work / ".git" if (work / ".git").is_dir() else work
        _git(work, "config", "--unset-all", "seafilesnapshot.keptpushed")

        def recorded() -> str:
            return _git(work, "config", "--default", "", "--get", "seafilesnapshot.keptpushed").strip()

        def send(**patched: object) -> bool:
            with unittest.mock.patch.dict(os.environ, self.env), contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                with unittest.mock.patch.object(snap.payload_upload, "verify_payload_after_push", **patched):
                    return snap.remote_ops.push_kept_branches(git_dir, work, self.remote, "snapshot")

        real = snap.gitrun.git
        with unittest.mock.patch.object(snap.gitrun, "git", lambda gd, wt, args, **k: subprocess.CompletedProcess(args, 128, "", "injected") if "--add" in args else real(gd, wt, args, **k)), \
                unittest.mock.patch("builtins.print") as said:
            send(return_value=None)
        self.assertIn("this vault could not record it", " ".join(str(c.args[0]) for c in said.call_args_list if c.args))
        self.assertEqual(recorded(), "")
        self.assertFalse(send(side_effect=snap.common.SnapshotError("no answer")))
        self.assertEqual("", recorded())
        self.assertTrue(send(return_value=None))
        self.assertNotEqual("", recorded())

    def test_a_large_file_that_is_nowhere_is_recorded_lost_and_the_branch_still_goes(self):
        self.diverge(source_still_has_it=False, leftover_gone=True)

    def test_a_large_file_the_source_lost_comes_from_the_upload_the_failed_push_left(self):
        big3, kept = self.diverge(source_still_has_it=False)
        self.check_restores(big3, kept)
        copies = [p for p in self.stub.files[next(iter(self.stub.files))] if p.startswith(f"{self.objects}/{_sha(big3)[:2]}/{_sha(big3)}")]
        self.assertEqual(len(copies), 1, "the upload that was there is listed, not sent a second time")
