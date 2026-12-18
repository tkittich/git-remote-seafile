"""``--default-excludes`` never leaves out a file git holds, by any of the three matchers it uses, and an unreadable nested repository means keep (round 10, R10-4)."""

from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "tools"))

from e2e_harness import commit_file, init_repo  # noqa: E402

from git_remote_seafile.snapshot import cli_args, cli_checks, common, embedded, first_run, gitrun, stage  # noqa: E402


class _Source(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="grs-r10-")
        self.addCleanup(self._tmp.cleanup)
        self.root = pathlib.Path(self._tmp.name)
        self.src, self.vault = self.root / "src", self.root / "vault"
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")
        init_repo(self.src, env)
        commit_file(self.src, ".gitignore", "build/\n", "ignore build", env)

    def settings(self):
        args = cli_args.parse_args([str(self.src), "--vault", str(self.vault), "--no-push", "--default-excludes"])
        return cli_checks.resolve_snapshot_settings(args)[4]


class AnAmbiguousFolderBesideATrackedTwin(_Source):
    """``build/`` is ignored here and ``Build/make.py`` is committed: a case-folding match left out the committed one."""

    def test_the_folder_is_kept_when_a_tracked_file_matches_its_exclude(self):
        (self.src / "build").mkdir()
        (self.src / "build" / "out.o").write_bytes(b"obj")
        with patch.object(stage, "source_tracked_paths", return_value=[".gitignore", "Build/make.py"]):
            exclude = self.settings()
        self.assertFalse(stage.is_left_out("Build/make.py", exclude), "a committed file was left out")

    def test_the_folder_is_still_left_out_when_nothing_tracked_matches(self):
        (self.src / "build").mkdir()
        (self.src / "build" / "out.o").write_bytes(b"obj")
        with patch.object(stage, "source_tracked_paths", return_value=[".gitignore"]):
            exclude = self.settings()
        self.assertTrue(stage.is_left_out("build/out.o", exclude), "the guess about reproducible output no longer applies at all")

    def test_the_offer_does_not_name_a_folder_with_a_tracked_twin(self):
        (self.src / "venv").mkdir()
        (self.src / "venv" / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
        with patch.object(stage, "source_tracked_paths", return_value=[".gitignore", "Venv/keep.py"]):
            offered = [name for name, _size in first_run.reproducible_candidates(self.src)]
        self.assertNotIn("venv", offered)


class ANestedRepositoryGitCannotRead(_Source):
    def test_what_it_tracks_is_unknown_and_unknown_means_keep(self):
        nested = self.src / "subrepo"
        nested.mkdir()
        (nested / ".git").write_text("gitdir: /nonexistent/broken/path\n", encoding="utf-8")
        (nested / "node_modules").mkdir()
        (nested / "node_modules" / "committed.js").write_text("important\n", encoding="utf-8")
        tracked = stage.source_tracked_paths(self.src)
        self.assertIn(embedded.CANNOT_TELL, tracked)
        exclude = self.settings()
        self.assertFalse(stage.is_left_out("subrepo/node_modules/committed.js", exclude))
        self.assertNotIn("node_modules", exclude)

    def test_a_path_from_a_nested_repository_is_prefixed_and_the_unknown_is_not(self):
        self.assertEqual(embedded._from_the_root("a/b", ["x.py"]), ["a/b/x.py"])
        self.assertEqual(embedded._from_the_root("a/b", [embedded.CANNOT_TELL]), [embedded.CANNOT_TELL])

    def test_the_warning_says_what_happens_now(self):
        nested = self.src / "sub"
        nested.mkdir()
        with patch.object(gitrun, "ask_repository", side_effect=common.SnapshotError("refused")):
            self.assertEqual(embedded._tracked_of_nested(nested, "sub"), [embedded.CANNOT_TELL])


class APlanted(_Source):
    """Round 11b, Opus B2 (the fifth leak): the rule is "drop only what is proven reproducible", so a hand-written file planted in each kind of candidate is kept."""

    def test_a_project_folder_that_python_m_venv_was_run_in_is_kept(self):
        project = self.src / "projA"
        (project / "lib").mkdir(parents=True)
        (project / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
        (project / "main.py").write_text("my only copy\n", encoding="utf-8")
        (project / "lib" / "x.py").write_text("x = 1\n", encoding="utf-8")
        exclude = self.settings()
        self.assertFalse(stage.is_left_out("projA/main.py", exclude), exclude)
        self.assertNotIn("projA", [name for name, _size in first_run.reproducible_candidates(self.src)], "and it is not offered at the first run either")

    def test_a_pure_virtualenv_is_still_left_out_under_any_name(self):
        venv = self.src / "py312"
        (venv / "lib").mkdir(parents=True)
        (venv / "bin").mkdir()
        (venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
        (venv / ".gitignore").write_text("*\n", encoding="utf-8")
        (venv / "lib" / "x.py").write_text("x = 1\n", encoding="utf-8")
        self.assertTrue(stage.is_left_out("py312/lib/x.py", self.settings()))

    def test_a_file_called_like_a_default_exclude_is_kept(self):
        (self.src / "other").mkdir()
        (self.src / "other" / ".venv").write_text("myproject-env\n", encoding="utf-8")          # autoswitch-virtualenv: a FILE that names the environment
        (self.src / "web").mkdir()
        (self.src / "web" / "node_modules").mkdir()
        (self.src / "web" / "node_modules" / "left.js").write_text("x\n", encoding="utf-8")
        exclude = self.settings()
        self.assertFalse(stage.is_left_out("other/.venv", exclude), exclude)
        self.assertTrue(stage.is_left_out("web/node_modules/left.js", exclude), "a folder of another name is still decided on its own")


if __name__ == "__main__":
    unittest.main()
