"""Every command under a user's global git settings that change what git does.

The helper runs git in the user's repository and in scratch repositories of its own; a setting meant for the first
(``init.defaultObjectFormat``, hooks, a pack size limit) must not reach into what the helper decides in the second.
"""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import format1  # noqa: E402
from e2e_harness import SeafileStub, commit_file, make_helper_env, run_git, run_helper  # noqa: E402

from git_remote_seafile.client import SeafileClient  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
REPO = "/hostile"
URL = f"seafile://testlib{REPO}"


def hostile_config(folder: pathlib.Path) -> pathlib.Path:
    hooks = folder / "hooks"
    hooks.mkdir()
    for name in ("post-checkout", "reference-transaction", "post-index-change", "pre-auto-gc", "post-merge"):
        (hooks / name).write_text("#!/bin/sh\necho HOOK RAN >&2\nexit 1\n", encoding="utf-8", newline="\n")
        os.chmod(hooks / name, 0o755)
    template = folder / "template"
    (template / "hooks").mkdir(parents=True)
    for name in ("reference-transaction", "pre-auto-gc"):
        (template / "hooks" / name).write_text("#!/bin/sh\nexit 1\n", encoding="utf-8", newline="\n")
        os.chmod(template / "hooks" / name, 0o755)
    everywhere = folder / "everywhere"          # a global hook that objects to the helper's scratch repositories only
    everywhere.mkdir()
    (everywhere / "reference-transaction").write_text('#!/bin/sh\ncase "$PWD $GIT_DIR" in *git-seaf-*) exit 1;; esac\n', encoding="utf-8", newline="\n")
    os.chmod(everywhere / "reference-transaction", 0o755)
    text = f"""[init]
    defaultObjectFormat = sha256
    defaultBranch = elsewhere
    templateDir = {template.as_posix()}
[core]
    autocrlf = true
    hooksPath = {everywhere.as_posix()}
    abbrev = 4
    bigFileThreshold = 1
    quotepath = true
    warnAmbiguousRefs = true
[pack]
    packSizeLimit = 1m
    window = 0
[gc]
    auto = 1
[log]
    showSignature = true
    decorate = full
[i18n]
    logOutputEncoding = latin1
[color]
    ui = always
[fetch]
    fsckObjects = true
    prune = true
[transfer]
    fsckObjects = true
[rev]
    list = x
[grep]
    lineNumber = true
"""
    config = folder / "gitconfig"
    config.write_text(text, encoding="utf-8")
    return config


class UnderAHostileGlobalConfig(unittest.TestCase):
    def setUp(self):
        self.stub = SeafileStub().start()
        self.addCleanup(self.stub.stop)
        tmp = tempfile.TemporaryDirectory(prefix="grs-hostile-", ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.work = pathlib.Path(tmp.name)
        self.env = make_helper_env(self.work / "bin", self.stub.base_url, REPO_ROOT)
        self.env["GIT_CONFIG_GLOBAL"] = str(hostile_config(self.work))
        self.client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        self.rid = self.client.get_repo_id("testlib")

    def source(self, name: str) -> pathlib.Path:
        """A repository that was made before the settings: sha1, on main."""
        src = self.work / name
        src.mkdir()
        run_git(["init", "-q", "--object-format=sha1", "--template=", "-b", "main", "."], src, self.env)
        for key, value in (("user.email", "e2e@example.com"), ("user.name", "E2E"), ("core.autocrlf", "false")):
            run_git(["config", key, value], src, self.env)
        return src

    def test_push_clone_fetch_gc_and_repair(self):
        src = self.source("src")
        commit_file(src, "a.txt", "one\n", "first", self.env)
        run_git(["remote", "add", "origin", URL], src, self.env)
        run_git(["push", "origin", "main"], src, self.env)
        run_git(["clone", "-q", "--template=", "-b", "main", URL, "copy"], self.work, self.env)
        commit_file(src, "b.txt", "two\n", "second", self.env)
        run_git(["push", "origin", "main"], src, self.env)
        copy = self.work / "copy"
        run_git(["fetch", "-q", "origin"], copy, self.env)
        self.assertEqual(run_git(["rev-parse", "origin/main"], copy, self.env).stdout.strip(),
                         run_git(["rev-parse", "main"], src, self.env).stdout.strip())
        run_helper(["gc", "--full", URL], src, self.env)
        pack = sorted(p for p in self.stub.files[self.rid] if p.startswith(f"{REPO}/objects/pack2/") and p.endswith(".pack"))[-1]
        del self.stub.files[self.rid][pack]
        run_helper(["repair", URL], src, self.env)
        done = run_helper(["doctor", URL], src, self.env)
        self.assertNotIn("[FAIL]", done.stdout)
        run_git(["clone", "-q", "--template=", "-b", "main", URL, "again"], self.work, self.env)
        self.assertEqual((self.work / "again" / "b.txt").read_text().strip(), "two")

    def test_snapshot_restore_and_payload_checks(self):
        src = self.source("tree")
        (src / "big.bin").write_bytes(os.urandom(200_000))
        (src / "crlf.txt").write_bytes(b"one\r\ntwo\r\n")
        vault, out = self.work / "vault", self.work / "restored"
        run_git(["init", "-q", str(vault)], self.work, self.env)
        run_git(["symbolic-ref", "HEAD", "refs/heads/snapshot"], vault, self.env)
        run_git(["config", "snapshot.payload", "100000"], vault, self.env)
        tool = [sys.executable, "-c", f"import sys; sys.path.insert(0, {str(REPO_ROOT)!r}); from git_remote_seafile.cli import main; sys.exit(main())", "snapshot"]
        for args in ([str(src), "--vault", str(vault), "--remote", URL],
                     ["payload", "verify", "all", "--remote", URL, "--vault", str(vault)],
                     ["restore", "--remote", URL, "--into", str(out)]):
            done = subprocess.run([*tool, *args], env=self.env, cwd=str(self.work), capture_output=True, text=True, timeout=300)
            self.assertEqual(done.returncode, 0, f"{args[:2]}: {done.stdout}{done.stderr}")
        self.assertEqual((out / "crlf.txt").read_bytes(), b"one\r\ntwo\r\n")
        self.assertEqual((out / "big.bin").read_bytes(), (src / "big.bin").read_bytes())

    def test_upgrade_of_an_old_repository(self):
        src = self.source("old")
        commit_file(src, "a.txt", "one\n", "first", self.env)
        format1.push(self.client, self.rid, REPO, src, self.env, ["refs/heads/main"])
        run_helper(["upgrade", URL, "--yes"], src, self.env)
        run_git(["clone", "-q", "--template=", "-b", "main", URL, "up"], self.work, self.env)
        self.assertEqual((self.work / "up" / "a.txt").read_text().strip(), "one")


if __name__ == "__main__":
    unittest.main()
