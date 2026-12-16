"""The two protocol channels carry protocol and nothing else.

``git-remote-seafile`` as git's remote helper answers on standard output in git's own grammar, and ``lfs-transfer`` answers git-lfs
in JSON lines.  A ``Warning:``, ``Note:`` or ``Error:`` on either would be read by git or git-lfs as protocol.  The one-report
refactor (``DESIGN_COMMAND_REPORT.md``) never migrates these two paths, and shared modules (client, refs, git_util) print their own
warnings: this test holds that the warnings go to the other stream (step 0 of the refactor).
"""

from __future__ import annotations

import json
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import format1  # noqa: E402
from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git  # noqa: E402

from git_remote_seafile import upgrade2  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
REPO = "/rep"
URL = f"seafile://testlib{REPO}"

#: what git's remote-helper grammar lets the helper say on stdout
_PROTOCOL = re.compile(
    r"^(|:[a-z-]+ .+|ok|ok .+|unsupported|error .+|fetch|push|option|check-connectivity|\*?[a-z][a-z-]*(=.*)?"
    r"|[0-9a-f]{40,64} \S+|@\S+ HEAD|\? \S+( .*)?|\S+ [0-9a-f]{40,64}|connectivity-ok|connectivity-not-supported)$"
)


class TheProtocolChannels(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls._tmp = tempfile.TemporaryDirectory(prefix="grs-purity-")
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
        self.src = init_repo(self.work / "src", self.env) if not (self.work / "src").exists() else self.work / "src"
        commit_file(self.src, "a.txt", f"{self.id()}\n", "first", self.env)
        run_git(["remote", "add", "origin", URL], self.src, self.env, check=False)
        format1.push(self.client, self.rid, REPO, self.src, self.env, ["refs/heads/main"])
        upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None)

    def session(self, args: "list[str]", stdin: str) -> "subprocess.CompletedProcess[str]":
        launcher = pathlib.Path(self.env["PATH"].split(";" if sys.platform == "win32" else ":")[0]) / "_grs_launcher.py"
        return subprocess.run([sys.executable, str(launcher), *args], input=stdin, cwd=str(self.src), env=self.env, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=120)

    def test_the_remote_helper_says_only_protocol_on_stdout_even_when_it_has_notes_to_make(self):
        done = self.session(["origin", URL], "capabilities\noption depth 1\noption filter blob:none\nlist\n\n")
        self.assertEqual(done.returncode, 0, done.stderr)
        for line in done.stdout.splitlines():
            self.assertRegex(line, _PROTOCOL, f"not protocol: {line!r}")
            self.assertNotRegex(line, r"^\s*(Warning|Note|Notice|Hint|Error):")
        self.assertIn("Note: seafile:// remotes do not support this", done.stderr, "the notes exist and are on stderr")

    def test_lfs_transfer_says_only_json_on_stdout(self):
        events = [{"event": "init", "operation": "download", "remote": "origin", "concurrent": True, "concurrenttransfers": 1},
                  {"event": "terminate"}]
        done = self.session(["lfs-transfer", URL], "".join(json.dumps(e) + "\n" for e in events))
        for line in done.stdout.splitlines():
            self.assertIsInstance(json.loads(line), dict, f"not a JSON object: {line!r}")
        self.assertNotRegex(done.stdout, r"(?m)^\s*(Warning|Note|Error):")


if __name__ == "__main__":
    unittest.main()
