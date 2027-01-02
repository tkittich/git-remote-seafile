"""The fence's marker, and a copy of it the server numbered, are one thing everywhere (round 11, Opus O2; class AB).

Two first pushers at once, or an upload sent twice, leave ``<marker> (1)`` beside the marker.  Seven places spelled the test of the marker
themselves; three of them missed the copy, and ``doctor`` then failed for good, with advice that was untrue in format 2, on a state that
``gc``, a push and a fetch accept.  ``fence2.is_marker`` is the one test; this file holds it to that.
"""

from __future__ import annotations

import pathlib
import sys
import re

import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _helpers import remove_tree
from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git, run_helper
from git_remote_seafile import fence2
from git_remote_seafile.client import SeafileClient

URL = "seafile://testlib/r"
PACKAGE = pathlib.Path(__file__).resolve().parent.parent / "git_remote_seafile"


class IsMarker(unittest.TestCase):
    def test_the_marker_a_numbered_copy_and_a_path_to_either(self):
        name = fence2.MARKER_NAME
        for yes in (name, f"{name} (1)", f"{name} (12)", f"refs/heads/{name}", f"/r/refs/heads/{name} (2)"):
            self.assertTrue(fence2.is_marker(yes), yes)
        for no in ("main", f"x {name}", f"{name} (0)", f"{name} (1) (1)x", f"{name}.bak", "refs/heads/UPGRADED"):
            self.assertFalse(fence2.is_marker(no), no)

    def test_no_other_module_spells_the_test_itself(self):
        """The register: a bare comparison with the marker's name is how three readers came to miss the numbered copy."""
        spelled = re.compile(r"(==|!=)\s*(fence2\.)?MARKER_NAME\b|\bMARKER_NAME\s*(==|!=)|endswith\(\s*(fence2\.)?MARKER_NAME|\bMARKER_NAME\s+(not\s+)?in\b|in\s+(fence2\.)?MARKER_NAME\b")
        bad = []
        for path in sorted(PACKAGE.rglob("*.py")):
            if path.name in ("refs.py", "fence2.py"):
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if spelled.search(line) and not line.lstrip().startswith("#"):
                    bad.append(f"{path.relative_to(PACKAGE.parent).as_posix()}:{number}: {line.strip()[:100]}")
        self.assertEqual(bad, [], "use fence2.is_marker(name)")


class EveryCommandOnANumberedMarker(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.stub = SeafileStub().start()
        cls.tmp = pathlib.Path(tempfile.mkdtemp(prefix="grs-marker-"))
        cls.env = make_helper_env(cls.tmp / "bin", cls.stub.base_url, PACKAGE.parent)
        client = SeafileClient(server_url=cls.stub.base_url, token="e2e-token")
        cls.rid = client.get_repo_id("testlib")
        cls.src = init_repo(cls.tmp / "src", cls.env)
        commit_file(cls.src, "a.txt", "one\n", "first", cls.env)
        run_git(["remote", "add", "origin", URL], cls.src, cls.env)
        run_git(["push", "-q", "origin", "main"], cls.src, cls.env)
        cls.stub.files[cls.rid][f"/r/refs/heads/{fence2.MARKER_NAME} (1)"] = b""

    @classmethod
    def tearDownClass(cls) -> None:
        cls.stub.stop()
        remove_tree(cls.tmp)

    def test_doctor_says_nothing_of_it_and_passes(self):
        done = run_helper(["doctor", URL], self.src, self.env, check=False)
        text = done.stdout + done.stderr
        self.assertEqual(done.returncode, 0, text)
        self.assertIn("no Seafile conflict copies", text)
        self.assertNotIn("FAIL", text)

    def test_gc_fetch_and_a_push_do_not_warn_of_it(self):
        for done in (run_helper(["gc", URL], self.src, self.env, check=False), run_git(["fetch", "origin"], self.src, self.env, check=False)):
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertNotIn("conflict copy", done.stdout + done.stderr)
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        pushed = run_git(["push", "origin", "main"], self.src, self.env, check=False)
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        self.assertNotIn("conflict copy", pushed.stderr)


if __name__ == "__main__":
    unittest.main()
