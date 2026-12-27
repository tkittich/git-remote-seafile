"""RUNBOOK section 2, "The newest log entry cannot be read" (W311): the printed commands, run as a person would."""
from __future__ import annotations

import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from e2e_harness import SeafileStub, commit_file, make_helper_env, run_git  # noqa: E402

URL = "seafile://testlib/t"
HEADING = "### The newest log entry cannot be read"


def recipe() -> str:
    page = (ROOT / "RUNBOOK.md").read_text(encoding="utf-8")
    return page[page.index(HEADING):].split("\n## ", 1)[0]


class RecoverTheReadableHistory(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls._tmp = tempfile.TemporaryDirectory(prefix="grs-recover-", ignore_cleanup_errors=True)
        cls.work = pathlib.Path(cls._tmp.name)
        cls.env = make_helper_env(cls.work / "bin", cls.stub.base_url, ROOT)

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()
        cls._tmp.cleanup()

    def git(self, cwd: pathlib.Path, *args: str, check: bool = True) -> "subprocess.CompletedProcess":
        return run_git(list(args), cwd, self.env, check=check)

    def recover(self, object_format: str) -> None:
        self.stub.reset()
        case = pathlib.Path(tempfile.mkdtemp(dir=self.work))
        source = case / "source"
        source.mkdir()
        self.git(source, "init", "-q", "-b", "main", f"--object-format={object_format}", ".")
        self.git(source, "config", "user.email", "e2e@example.com")
        self.git(source, "config", "user.name", "e2e")
        self.git(source, "remote", "add", "origin", URL)
        tips = []
        for number in "123":
            commit_file(source, "f", number, f"c{number}", self.env)
            self.git(source, "tag", "-a", "-m", "t", f"v{number}")
            self.git(source, "push", "-q", "origin", "HEAD:refs/heads/main", f"v{number}")
            tips.append(self.git(source, "rev-parse", "HEAD").stdout.strip())
        files = next(iter(self.stub.files.values()))
        last = sorted(k for k in files if "/t/log/" in k)[-1]
        files[last] = files[last][:20]          # the newest entry is damaged

        refused = self.git(case, "clone", "-q", URL, "cloned", check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("RUNBOOK section 2", refused.stderr)

        settings = pathlib.Path(self.env["HOME"]) / ".gitconfig"          # git may be told to open a bare repository only by name (W561)
        settings.write_text("[safe]\n\tbareRepository = explicit\n", encoding="utf-8")
        self.addCleanup(settings.unlink)
        out = case / "out"
        out.mkdir()
        listing = self.git(out, "ls-remote", URL).stdout
        flags = [f"--object-format={object_format}"] if object_format == "sha256" else []
        self.git(out, "init", "-q", "--bare", *flags, "recovered.git")
        packs = out / "recovered.git" / "objects" / "pack"
        for name, body in files.items():          # the web interface's download of objects/pack2
            if "/t/objects/pack2/" in name and name.endswith(".pack"):
                (packs / name.rsplit("/", 1)[1]).write_bytes(body)
        for pack in sorted(packs.glob("*.pack")):
            self.git(out, "--git-dir=recovered.git", "index-pack", f"recovered.git/objects/pack/{pack.name}")
        for line in listing.splitlines():
            oid, ref = line.split("\t")
            if ref.startswith("refs/") and not ref.endswith("^{}"):
                self.git(out, "--git-dir=recovered.git", "update-ref", "refs/recovered/" + ref[len("refs/"):], oid)

        said = self.git(out, "--git-dir=recovered.git", "fsck", "--full", "--no-reflogs").stdout
        recovered = self.git(out, "--git-dir=recovered.git", "for-each-ref", "--format=%(refname)").stdout.split()
        self.assertIn("refs/recovered/heads/main", recovered)
        self.assertTrue(all(ref.startswith("refs/recovered/") for ref in recovered), recovered)          # it cannot pass for complete
        self.assertEqual(self.git(out, "--git-dir=recovered.git", "rev-parse", "refs/recovered/heads/main").stdout.strip(), tips[1])
        found = said + self.git(out, "--git-dir=recovered.git", "fsck", "--full", "--no-reflogs", "--unreachable").stdout
        self.assertIn(tips[2], found)          # the push whose entry was damaged is still in the packs
        self.git(out, "--git-dir=recovered.git", "push", "-q", "seafile://testlib/new", "refs/recovered/heads/*:refs/heads/*", "refs/recovered/tags/*:refs/tags/*")
        published = self.git(out, "ls-remote", "seafile://testlib/new").stdout
        for ref in ("refs/heads/main", "refs/tags/v1", "refs/tags/v2"):
            self.assertIn(ref, published)
        self.git(case, "clone", "-q", "seafile://testlib/new", "again")

    def test_a_sha1_repository(self):
        self.recover("sha1")

    def test_a_sha256_repository(self):
        self.recover("sha256")

    def test_the_page_prints_the_commands_the_test_runs(self):
        for command in ("git ls-remote <url> > refs.txt", "git init --bare recovered.git", "--object-format=sha256", "objects/pack2",
                        "git --git-dir=recovered.git index-pack recovered.git/objects/pack/", "git --git-dir=recovered.git update-ref refs/recovered/",
                        "git --git-dir=recovered.git fsck --full --no-reflogs", 'git --git-dir=recovered.git push <new url> "refs/recovered/heads/*:refs/heads/*" "refs/recovered/tags/*:refs/tags/*"'):
            self.assertIn(command, recipe())


if __name__ == "__main__":
    unittest.main()
