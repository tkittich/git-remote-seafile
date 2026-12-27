"""A repository or a store written by a **newer** version is only read by this one: every command that would write or delete refuses before its first upload, and the server is left exactly
as it was (PRINCIPLES: decide the format before release; class Y; the maintainer, 2026-12-13).  A new writing command that forgets to ask fails here.  Run with ``unittest``, not pytest."""

from __future__ import annotations

import hashlib
import json
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git, run_helper  # noqa: E402
from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

from git_remote_seafile import repolog  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
REPO = "/newer"
URL = f"seafile://testlib{REPO}"


class ANewerRepository(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls._tmp = tempfile.TemporaryDirectory(prefix="grs-newer-")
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
        commit_file(self.src, "a.txt", "one\n", "first", self.env)
        run_git(["remote", "add", "origin", URL], self.src, self.env)
        run_git(["push", "origin", "main"], self.src, self.env)
        head = repolog.read_head(self.client, self.rid, REPO)
        body = json.loads(repolog.encode(head.seq + 1, head.digest, head.state, "n" * 32).split(b"\n")[0])
        body["write"] = 2                                                      # an entry a later version wrote
        line = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("ascii")
        folder, _, name = repolog.entry_path(REPO, head.seq + 1).rpartition("/")
        self.client.upload_file(self.rid, folder, name, line + b"\n" + hashlib.sha256(line).hexdigest().encode() + b"\n", replace=False)

    def unchanged(self, what: str, before: "dict[str, bytes]") -> None:
        self.assertEqual({k: v for k, v in self.files.items()}, before, f"{what} changed the server")

    def test_reading_works_and_every_writing_command_refuses_without_writing(self):
        dst = self.work / f"clone-{self.tag}"
        run_git(["clone", URL, str(dst)], self.work, self.env)                   # reading is fine
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        before = dict(self.files)
        refused = run_git(["push", "origin", "main"], self.src, self.env, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("written by a newer git-remote-seafile", refused.stderr)
        self.unchanged("push", before)
        for argv in (["gc", URL], ["gc", URL, "--full"], ["repair", URL], ["set-head", URL, "main"], ["doctor", URL, "--set-history", "30"], ["doctor", URL]):
            done = run_helper(argv, self.src, self.env, check=False)
            self.assertNotEqual(done.returncode, 0, f"{argv}: {done.stdout}{done.stderr}")
            self.assertIn("version 2", done.stdout + done.stderr, argv)
            self.unchanged(str(argv), before)
        done = run_helper(["upgrade", URL, "--yes"], self.src, self.env, check=False)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("nothing to do", done.stdout)
        self.unchanged("upgrade", before)

    def test_repair_says_it_and_does_not_crash(self):
        """The commands above ended in a message; ``repair`` ended in a traceback (round 10, R10-7)."""
        done = run_helper(["repair", URL], self.src, self.env, check=False)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertNotIn("Traceback", done.stdout + done.stderr)
        self.assertIn("version 2", done.stdout + done.stderr)

    def test_the_lfs_agent_uploads_nothing_into_it(self):
        from git_remote_seafile.lfs import LFSTransferAgent
        agent = LFSTransferAgent(self.client, self.rid, REPO)
        payload = self.work / f"big-{self.tag}"
        payload.write_bytes(b"large file")
        said: "list[dict]" = []
        agent._send_json = said.append          # type: ignore[method-assign]
        before = dict(self.files)
        agent.handle_upload({"event": "upload", "oid": hashlib.sha256(b"large file").hexdigest(), "path": str(payload), "size": 10})
        self.assertIn("version 2", said[-1].get("error", {}).get("message", ""), said)
        self.unchanged("lfs upload", before)

    def test_the_lfs_agent_says_when_it_cannot_ask_instead_of_crashing(self):
        from unittest.mock import patch

        from git_remote_seafile.client import SeafileAPIError
        from git_remote_seafile.lfs import LFSTransferAgent
        agent = LFSTransferAgent(self.client, self.rid, REPO)
        payload = self.work / f"big2-{self.tag}"
        payload.write_bytes(b"large file")
        said: "list[dict]" = []
        agent._send_json = said.append          # type: ignore[method-assign]
        with patch.object(repolog, "writer_head", side_effect=SeafileAPIError("HTTP 502")):
            agent.handle_upload({"event": "upload", "oid": hashlib.sha256(b"large file").hexdigest(), "path": str(payload), "size": 10})
        self.assertIn("could not be checked", said[-1].get("error", {}).get("message", ""), said)

    def test_the_large_files_of_a_snapshot_are_not_uploaded_into_it(self):
        from git_remote_seafile.snapshot import common, payload_upload
        big = self.work / f"large-{self.tag}.bin"
        big.write_bytes(b"large")
        todo = {hashlib.sha256(b"large").hexdigest(): {"path": big.name, "size": 5, "mtime_ns": big.stat().st_mtime_ns}}
        before = dict(self.files)
        with self.assertRaises((common.SnapshotError, repolog.NewerFormat)) as caught:
            payload_upload._upload_all(self.client, self.rid, None, REPO + "/payload", self.work, todo)
        self.assertIn("version 2", str(caught.exception), "refused for that reason, not for another")
        self.unchanged("payload upload", before)


class ANewerStore(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        self.write("docs/a.txt", b"a")
        self.ok("put", "docs")
        late = {"v": 2, "kind": "delete", "nonce": "0" * 16, "seq": 9, "wait": 600, "machine": "new", "path": "docs/a.txt", "layer": None}
        data = json.dumps(late, sort_keys=True, separators=(",", ":")).encode()
        self.stub.files[self.rid][f"{self.store.root}/deletes/0/{9:010d}-{hashlib.sha256(data).hexdigest()}"] = data

    def test_every_writing_command_refuses_without_writing_and_reading_works(self):
        code, stdout, stderr = self.sf("ls")
        self.assertIn("docs", stdout)
        self.assertIn("newer version", stderr)
        code, stdout, stderr = self.sf("get", "docs", "-o", str(self.elsewhere / "restored"))          # never a success: something may be missing from it
        self.assertNotEqual(code, 0, stdout)
        self.assertIn("not shown and not restored", stderr)
        before = dict(self.stub.files[self.rid])
        self.write("docs/b.txt", b"b")
        for argv in (("put", "docs"), ("delete", "docs/a.txt", "--yes"), ("config", "wait", "3d"), ("free",)):
            code, stdout, stderr = self.sf(*argv)
            self.assertNotEqual(code, 0, (argv, stdout, stderr))
            self.assertEqual(self.stub.files[self.rid], before, f"{argv} changed the store")
        code, stdout, stderr = self.sf("status", "--repair", "--yes")             # a report: it says the store is newer and writes nothing
        self.assertIn("written by a newer version", stderr)
        self.assertEqual(self.stub.files[self.rid], before, "status --repair changed the store")


if __name__ == "__main__":
    unittest.main()
