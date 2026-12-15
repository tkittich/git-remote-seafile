"""What real git sends to the helper, recorded (ROOT_CLASSES.md class J).

The helper's protocol was first written from the manual and one git version; other versions and settings send other forms (no value,
quoted, all zeros).  This test runs real clone, fetch and push forms through a launcher that logs every line git writes to the helper, and
fails when git sends a command or an option that nobody classified: so a new git version, or a setting not tried before, shows up here and
not in a user's push.  It records the git it ran with; a line is added to ``OPTIONS`` or ``COMMANDS`` only after the helper's answer to it
was looked at.
"""

from __future__ import annotations

import pathlib
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
URL = "seafile://testlib/captured"

#: Commands git sends to a remote helper that this helper answers.
COMMANDS = {"capabilities", "option", "list", "list for-push", "fetch", "push", ""}
#: ``option <name>``: what the helper accepts (``ok``) or answers ``unsupported`` on purpose, each looked at.
OPTIONS = {
    "object-format": "ok", "dry-run": "ok", "atomic": "ok", "cas": "ok", "force-if-includes": "ok", "progress": "ok", "verbosity": "ok",
    "followtags": "unsupported (git pushes the tags itself, the helper answers unsupported and git does it without)",
    "cloning": "unsupported (git says it is a clone; nothing to do)", "from-promisor": "unsupported (a partial clone; said by the filter note)",
    "push-option": "unsupported: git refuses `push -o` itself and says the remote does not support push options (USER_GUIDE lists it)",
    "depth": "unsupported, said", "deepen-since": "unsupported, said", "deepen-not": "unsupported, said", "deepen-relative": "unsupported, said",
    "filter": "unsupported, said", "refetch": "unsupported, said", "family": "unsupported, said",
}


class RealGitSendsOnlyWhatIsClassified(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls._tmp = tempfile.TemporaryDirectory(prefix="grs-capture-")
        cls.work = pathlib.Path(cls._tmp.name)
        cls.env = make_helper_env(cls.work / "bin", cls.stub.base_url, REPO_ROOT)
        cls.log = cls.work / "protocol.log"
        launcher = cls.work / "bin" / "_grs_launcher.py"
        launcher.write_text(
            "import os, sys\n"
            f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
            "class Tee:\n"
            "    def __init__(self, inner, path):\n"
            "        self.inner, self.path = inner, path\n"
            "    def readline(self, *a):\n"
            "        line = self.inner.readline(*a)\n"
            "        with open(self.path, 'a', encoding='utf-8') as fh:\n"
            "            fh.write(line)\n"
            "        return line\n"
            "    def __iter__(self):\n"
            "        return iter(self.readline, '')\n"
            "    def __getattr__(self, name):\n"
            "        return getattr(self.inner, name)\n"
            f"sys.stdin = Tee(sys.stdin, {str(cls.log)!r})\n"
            "from git_remote_seafile.cli import main\n"
            "sys.exit(main())\n",
            encoding="utf-8",
        )

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()
        cls._tmp.cleanup()

    def test_every_command_and_option_real_git_sends_is_classified(self):
        env = self.env
        src = init_repo(self.work / "src", env)
        commit_file(src, "a.txt", "one\n", "first", env)
        run_git(["remote", "add", "origin", URL], src, env)
        run_git(["push", "-u", "origin", "main"], src, env)
        run_git(["tag", "-a", "v1", "-m", "v1"], src, env)
        commit_file(src, "b.txt", "two\n", "second", env)
        forms = [
            ["push", "--follow-tags", "origin", "main"],
            ["push", "--atomic", "origin", "main"],
            ["push", "--dry-run", "origin", "main"],
            ["push", "--force-with-lease", "origin", "main"],
            ["push", "--force-with-lease=main:", "origin", "main"],
            ["push", "--force-if-includes", "--force-with-lease", "origin", "main"],
            ["push", "--no-thin", "origin", "main"],
            ["push", "-o", "ci.skip", "origin", "main"],
            ["push", "origin", "v1"],
            ["push", "origin", "--delete", "v1"],
            ["push", "--progress", "origin", "main"],
            ["push", "-q", "origin", "main"],
            ["push", "-v", "origin", "main"],
        ]
        for number, form in enumerate(forms):
            if form[1:2] != ["origin"] or "--delete" not in form:
                commit_file(src, f"f{number}.txt", f"{number}\n", f"change {number}", env)          # something to push, or git never sends its options
            run_git(form, src, env, check=False)
        for form in (["clone", URL, str(self.work / "c1")], ["clone", "--depth", "1", URL, str(self.work / "c2")],
                     ["clone", "--filter=blob:none", URL, str(self.work / "c3")], ["clone", "-4", URL, str(self.work / "c4")]):
            run_git(form, self.work, env, check=False)
        c1 = self.work / "c1"
        for form in (["fetch"], ["fetch", "--prune"], ["fetch", "--tags"], ["fetch", "--depth", "2"], ["fetch", "--unshallow"],
                     ["fetch", "--refetch"], ["fetch", "--deepen", "1"], ["ls-remote", "origin"], ["pull", "--ff-only"]):
            run_git(form, c1, env, check=False)

        seen_commands: set[str] = set()
        seen_options: set[str] = set()
        for raw in self.log.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line:
                seen_commands.add("")
                continue
            word = line.split(" ", 1)[0]
            if word == "option":
                seen_options.add(line.split(" ")[1])
            elif line.startswith("list for-push"):
                seen_commands.add("list for-push")
            elif word in COMMANDS:
                seen_commands.add(word)
            elif line.startswith("fetch ") or line.startswith("push "):
                seen_commands.add(line.split(" ", 1)[0])
            else:
                seen_commands.add(line[:40])
        git = subprocess.run(["git", "--version"], capture_output=True, text=True).stdout.strip()
        self.assertEqual(sorted(seen_commands - COMMANDS), [], f"git ({git}) sent commands nobody classified")
        self.assertEqual(sorted(seen_options - set(OPTIONS)), [], f"git ({git}) sent options nobody classified: look at the helper's answer, then list them")
        self.assertTrue({"capabilities", "list", "fetch", "push"} <= seen_commands, f"the capture saw too little: {sorted(seen_commands)}")


class ASourceThatHoldsAColon(unittest.TestCase):
    """Review of the classes J (W153): git splits a refspec at the last colon; the helper split at the first and answered an error for a ref git does not know,
    so ``git push`` printed a warning, "Everything up-to-date", and exited 0 with nothing pushed."""

    def test_the_source_is_everything_before_the_last_colon(self):
        from git_remote_seafile.helper import RemoteHelper

        for spec, expected in ((":/second:refs/heads/topic", (False, ":/second", "refs/heads/topic")),
                               ("+HEAD@{2099-01-01 10:00}:refs/heads/topic3", (True, "HEAD@{2099-01-01 10:00}", "refs/heads/topic3")),
                               ("main:refs/heads/main", (False, "main", "refs/heads/main"))):
            self.assertEqual(RemoteHelper._split_spec(object(), spec), expected)       # type: ignore[arg-type]
            self.assertEqual(RemoteHelper._spec_destination(spec), expected[2])


if __name__ == "__main__":
    unittest.main()
