"""The edge-case catalogue (EDGE_CASES.md) and the tests that pin its LIMIT rows.

Two kinds of test:

* ``CatalogueTests`` keep the page honest: every ``module::Class::test`` it names exists, and every bare
  module it names is a file in ``tests/``.  A row that points at a renamed or deleted test fails here,
  so the page cannot drift into a list of promises nobody checks.
* ``EdgeCaseTests`` pin what the tool does today in the cases that LIMITATIONS.md admits it cannot
  prevent.  They are *characterisation* tests: when a better design removes a limit, the matching test
  is turned around (and the row's class changed), not deleted.
"""

from __future__ import annotations

import ast
import pathlib
import re
import sys
import subprocess
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import REPO_ID, commit_file, init_repo, run_git  # noqa: E402
from test_e2e import E2ETestCase  # noqa: E402

from git_remote_seafile.client import SeafileClient  # noqa: E402

TESTS = pathlib.Path(__file__).resolve().parent
PAGE = TESTS.parent / "EDGE_CASES.md"
#: Names the page carries that this branch has no test for (0.10 tests not ported, features 0.12 removed).  May only shrink.
NOT_PORTED = TESTS / "edge_cases_not_ported.txt"


def _not_ported() -> set[str]:
    lines = NOT_PORTED.read_text(encoding="utf-8").splitlines()
    return {line.strip() for line in lines if line.strip() and not line.startswith("#")}


def _index() -> set[tuple[str, str, str]]:
    found = set()
    for path in TESTS.glob("test_*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ClassDef):
                for fn in node.body:
                    if isinstance(fn, ast.FunctionDef) and fn.name.startswith("test"):
                        found.add((path.stem, node.name, fn.name))
    return found


class CatalogueTests(unittest.TestCase):
    def test_every_test_the_page_names_exists(self):
        text = PAGE.read_text(encoding="utf-8")
        have = _index()
        missing, last, named = [], None, set()
        for ref in re.findall(r"(?:[a-z0-9_]+|\.\.\.)::(?:[A-Za-z0-9_]+::)?[A-Za-z0-9_]+", text):
            parts = ref.split("::")
            if parts[0] == "...":                      # "...::test_x" repeats the previous module and class
                if last is None:
                    missing.append(ref)
                    continue
                parts = [last[0], last[1], parts[-1]]
            if len(parts) != 3:
                continue
            last = (parts[0], parts[1])
            named.add("::".join(parts))
            if tuple(parts) not in have and "::".join(parts) not in _not_ported():
                missing.append(ref)
        self.assertEqual(missing, [], "EDGE_CASES.md names tests that do not exist")
        listed = {n for n in _not_ported() if "::" in n}
        self.assertEqual(sorted(n for n in listed if tuple(n.split("::")) in have), [],
                         "these exist now: delete them from tests/edge_cases_not_ported.txt")
        self.assertEqual(sorted(listed - named), [], "the page no longer names these: delete them from tests/edge_cases_not_ported.txt")

    def test_every_bare_module_the_page_names_is_a_test_file(self):
        text = PAGE.read_text(encoding="utf-8")
        files = {p.stem for p in TESTS.glob("test_*.py")}
        missing = []
        for token in re.findall(r"`(test_[a-z0-9_]+)`", text):
            if token not in files and f"module:{token}" not in _not_ported():
                missing.append(token)
        self.assertEqual(missing, [])
        for token in (n.removeprefix("module:") for n in _not_ported() if n.startswith("module:")):
            self.assertNotIn(token, files, f"{token} exists now: delete it from tests/edge_cases_not_ported.txt")

    def test_every_row_has_an_id_that_is_used_once(self):
        text = PAGE.read_text(encoding="utf-8")
        ids = re.findall(r"^\| ([A-Z]\d+) \|", text, re.M)
        self.assertGreater(len(ids), 60)
        self.assertEqual(sorted(i for i in set(ids) if ids.count(i) > 1), [])


class EdgeCaseTests(E2ETestCase):
    def _two_commits(self, name: str):
        src = init_repo(self.work / f"src-{name}", self.env)
        commit_file(src, "a.txt", "one\n", "c1", self.env)
        run_git(["remote", "add", "origin", self.url(name)], src, self.env)
        run_git(["push", "origin", "main"], src, self.env)
        c1 = run_git(["rev-parse", "HEAD"], src, self.env).stdout.strip()
        commit_file(src, "b.txt", "two\n", "c2", self.env)
        c2 = run_git(["rev-parse", "HEAD"], src, self.env).stdout.strip()
        return src, c1, c2

    def test_a_late_conditional_update_brings_back_a_branch_deleted_since(self):
        """R11.  The server's conditional write treats "deleted since the head I read" as "unchanged",
        so an update that arrives after the branch was deleted creates it again.  The lock cannot
        prevent this (a machine that slept wakes after its lease was taken over)."""
        src, c1, c2 = self._two_commits("late")
        ref = "/late/refs/heads/main"
        self.assertIn(ref, self.stub.files[REPO_ID])

        def delete_meanwhile():
            self.stub.files[REPO_ID].pop(ref, None)          # someone deletes the branch just before our write lands

        self.stub.get_hooks.append((lambda path: "/update-link/" in path, delete_meanwhile))
        proc = run_git(["push", "origin", "main"], src, self.env, check=False)
        self.stub.get_hooks.clear()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.stub.files[REPO_ID].get(ref, b"").decode().strip(), c2,
                         "the deleted branch is expected to come back (a known limit)")

    def test_a_late_delete_removes_a_branch_pushed_again_under_that_name(self):
        """R12.  A delete is unconditional and by path: one that arrives late removes whatever is
        there now, including a newer push.  (The commits stay in the pusher's clone.)"""
        src, c1, c2 = self._two_commits("latedel")
        ref = "/latedel/refs/heads/main"
        run_git(["push", "origin", "main"], src, self.env)            # the branch now holds c2
        self.assertEqual(self.stub.files[REPO_ID][ref].decode().strip(), c2)
        client = SeafileClient(server_url=self.stub.base_url, token="t")
        self.assertTrue(client.delete_entry(REPO_ID, ref))            # the delete that was sent for the older value
        self.assertNotIn(ref, self.stub.files[REPO_ID])

    def test_a_delete_of_a_branch_that_moved_since_it_was_listed_is_refused(self):
        """R23.  Git lists the refs, then the push waits (for the lock, or a slow link) while
        somebody pushes to the branch.  Deleting it then would take their commits; git's own
        server refuses that, and so does the helper."""
        src, c1, c2 = self._two_commits("moved")
        ref = "/moved/refs/heads/main"
        self.assertEqual(self.stub.files[REPO_ID][ref].decode().strip(), c1)
        helper = subprocess.Popen(
            [sys.executable, "-m", "git_remote_seafile", "origin", self.url("moved")],
            cwd=str(src), env=dict(self.env, GIT_DIR=str(src / ".git")),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.addCleanup(helper.kill)
        helper.stdin.write(b"list for-push\n")
        helper.stdin.flush()
        while helper.stdout.readline().strip():
            pass                                                     # the advertisement
        run_git(["push", "origin", "main"], src, self.env)           # somebody else: the branch now holds c2
        out, err = helper.communicate(b"push :refs/heads/main\n\n\n", timeout=120)
        self.assertIn(b"error refs/heads/main the ref changed since this push listed it", out, err)
        self.assertEqual(self.stub.files[REPO_ID][ref].decode().strip(), c2)

    def test_a_remote_restored_to_an_older_state_takes_a_newer_clone_back(self):
        """R18.  A library restored to an older state takes its branches back with it; a clone that has
        the newer commits can push them again, and nothing is lost."""
        src, c1, c2 = self._two_commits("restored")
        run_git(["push", "origin", "main"], src, self.env)
        ref = "/restored/refs/heads/main"
        self.stub.files[REPO_ID][ref] = f"{c1}\n".encode()            # the library is restored: the branch is back at c1
        fresh = self.work / "fresh"
        run_git(["clone", self.url("restored"), str(fresh)], self.work, self.env)
        self.assertEqual(run_git(["rev-parse", "HEAD"], fresh, self.env).stdout.strip(), c1)
        run_git(["push", "origin", "main"], src, self.env)            # the newer clone pushes again
        self.assertEqual(self.stub.files[REPO_ID][ref].decode().strip(), c2)


if __name__ == "__main__":
    unittest.main()
