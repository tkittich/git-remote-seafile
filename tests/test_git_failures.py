"""A git command that fails is a failure, not an empty answer.

``run_git_checked`` ignored the exit code unless asked, and no caller of ``gc`` or ``repair`` asked: a listing that died part way was read as
the whole list, the small packs were replaced by a short one, and the next ``gc`` deleted the originals (found 2026-12-14).
"""

from __future__ import annotations

import ast
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import format1  # noqa: E402
from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git  # noqa: E402

from git_remote_seafile import children, gc2, git_util, repolog, upgrade2  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

PACKAGE = ROOT / "git_remote_seafile"
#: every place that reads git's exit code itself instead of letting a failure raise.  Only fewer.
READS_THE_EXIT_CODE = {"scratch.py": 1, "upgrade2.py": 5}          # three of them were ``subprocess.run`` until W499, seen by no list


def failing(part: str):
    """git really fails for the command that holds *part* (an option it does not know)."""
    real = children.run

    def run(cmd, *args, **kw):
        if isinstance(cmd, list) and part in cmd:
            cmd = [*cmd, "--no-such-option"]
        return real(cmd, *args, **kw)

    return patch.object(children, "run", run)


class AFailedListingInGc(unittest.TestCase):
    def test_does_not_replace_the_packs(self):
        stub = SeafileStub().start()
        self.addCleanup(stub.stop)
        holder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(holder.cleanup)
        base = pathlib.Path(holder.name)
        env = make_helper_env(base / "bin", stub.base_url, pathlib.Path(os.getcwd()))
        client = SeafileClient(server_url=stub.base_url, token="e2e-token")
        self.addCleanup(client.close)
        rid = client.get_repo_id("testlib")
        src = init_repo(base / "src", env)
        commit_file(src, "a.txt", "one\n", "first", env)
        url = "seafile://testlib/r"
        run_git(["remote", "add", "origin", url], src, env)
        format1.push(client, rid, "/r", src, env, ["refs/heads/main"])
        upgrade2.upgrade(client, rid, "/r", say=lambda text: None)
        commit_file(src, "b.txt", "two\n", "second", env)
        run_git(["push", "-q", "origin", "main"], src, env)
        before = [pack.name for pack in repolog.read_head(client, rid, "/r").state.packs]
        self.assertGreater(len(before), 1)
        report = gc2.Report()
        with failing("--batch-all-objects"), self.assertRaisesRegex(RuntimeError, "git .* failed"):
            gc2.merge_small(client, rid, "/r", report, threshold=1, freeze_bytes=10**12)
        self.assertEqual([pack.name for pack in repolog.read_head(client, rid, "/r").state.packs], before)


class NobodyIgnoresAFailureByDefault(unittest.TestCase):
    def test_the_runner_raises_unless_told_not_to(self):
        with self.assertRaisesRegex(RuntimeError, "failed"):
            git_util.run_git_checked(["no-such-command"], git_util.clean_git_env(), capture_output=True)

    def test_only_the_listed_places_read_the_exit_code_themselves(self):
        found = {}
        for module in sorted(PACKAGE.rglob("*.py")):
            count = sum(isinstance(node, ast.Call) and getattr(node.func, "id", "") == "run_git_checked"
                        and any(k.arg == "check" and isinstance(k.value, ast.Constant) and k.value.value is False for k in node.keywords)
                        for node in ast.walk(ast.parse(module.read_text(encoding="utf-8"))))
            if count:
                found[module.name] = count
        self.assertEqual(found, READS_THE_EXIT_CODE)


if __name__ == "__main__":
    unittest.main()
