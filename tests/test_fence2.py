"""What keeps older versions out of a repository in format 2, and what stops a push that finds their writes."""

from __future__ import annotations

import io
import os
import pathlib
import subprocess
import sys
import tarfile
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git  # noqa: E402

from git_remote_seafile import fence2, push2, repolog  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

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
        cls.env[push2.NEW_REPOSITORIES_VARIABLE] = "1"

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
        import json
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

        repolog.commit(self.client, self.rid, REPO, name_it)
        commit_file(self.src, "c.txt", "three\n", "third", self.env)
        self.push()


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

    def old_tag(self, tag: str) -> None:
        work = pathlib.Path(tempfile.mkdtemp(prefix=f"grs-old-{tag}-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(work, ignore_errors=True))
        code = work / "code"
        if not _export(tag, code):
            self.skipTest(f"{tag} is not among this repository's tags")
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
        # What `upgrade` will do to the old layout: move refs away, add the three fences.
        for path in [p for p in files if p.startswith("/repo/refs/")]:
            files[path.replace("/repo/refs/", "/repo/refs.pre2-aaaa/", 1)] = files.pop(path)
        fence2.put_back(client, rid, "/repo")
        before = dict(files)
        tracking = run_git(["for-each-ref", "refs/remotes"], work / "oldclone", env).stdout

        self.assertNotEqual(run_git(["ls-remote", url], work, env, check=False).returncode, 0, "ls-remote")
        self.assertNotEqual(run_git(["clone", url, str(work / "fresh")], work, env, check=False).returncode, 0, "a fresh clone")
        self.assertNotEqual(run_git(["fetch", "--prune", "origin"], work / "oldclone", env, check=False).returncode, 0, "fetch --prune")
        self.assertEqual(run_git(["for-each-ref", "refs/remotes"], work / "oldclone", env).stdout, tracking, "tracking branches kept")
        commit_file(src, "z.txt", "z\n", "three", env)
        self.assertNotEqual(run_git(["push", "origin", "main"], src, env, check=False).returncode, 0, "push")
        launcher = work / "bin" / "_grs_launcher.py"
        gc = subprocess.run([sys.executable, str(launcher), "gc", url], cwd=work, env=env, capture_output=True, text=True, timeout=120)
        self.assertNotEqual(gc.returncode, 0, "gc")
        self.assertEqual(files, before, "an old client changed the repository")

    def test_v0_10_23(self):
        self.old_tag("v0.10.23")

    def test_v0_9_13(self):
        self.old_tag("v0.9.13")

    def test_v0_8_0(self):
        self.old_tag("v0.8.0")


if __name__ == "__main__":
    unittest.main()
