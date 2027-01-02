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

from git_remote_seafile.snapshot import cli_args, cli_checks, common, embedded, first_run, gitrun, prewrite, stage, virtualenv  # noqa: E402


class _Source(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="grs-r10-")
        self.addCleanup(self._tmp.cleanup)
        self.root = pathlib.Path(self._tmp.name)
        self.src, self.vault = self.root / "src", self.root / "vault"
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")
        init_repo(self.src, env)
        commit_file(self.src, ".gitignore", "build/\nnode_modules/\n", "ignore build", env)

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
        # The literal matcher alone protects the other spelling. Check the
        # actual directory too, where a case-insensitive disk holds the file.
        self.assertFalse(stage.is_left_out("build/make.py", exclude))

    def test_a_nested_repository_with_only_uncommitted_work_is_kept(self):
        inner = self.src / "build"
        inner.mkdir()
        init_repo(inner, dict(os.environ))
        (inner / "deploy.sh").write_bytes(b"echo deploy\n")
        self.assertFalse(stage.is_left_out("build/deploy.sh", self.settings()))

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
        self.assertIn(f"subrepo/{embedded.CANNOT_TELL}", tracked)
        exclude = self.settings()
        self.assertFalse(stage.is_left_out("subrepo/node_modules/committed.js", exclude))
        self.assertNotIn("node_modules", exclude)

    def test_a_path_from_a_nested_repository_is_prefixed_and_the_unknown_is_not(self):
        self.assertEqual(embedded._from_the_root("a/b", ["x.py"]), ["a/b/x.py"])
        self.assertEqual(embedded._from_the_root("a/b", [embedded.CANNOT_TELL]), [f"a/b/{embedded.CANNOT_TELL}"])          # the unknown says where it is (round 12, W204)

    def test_an_unknown_folder_keeps_what_is_in_and_around_it_and_nothing_else(self):
        """Round 12, W204: one nested repository git cannot read kept every default exclude for the whole source."""
        tracked = embedded._from_the_root("subrepo", [embedded.CANNOT_TELL])
        for pattern in ("subrepo/node_modules", "subrepo", "subrepo/a/b", "SubRepo/node_modules"):
            self.assertTrue(first_run.tracked_why(tracked, prewrite.literal_exclude(pattern)), pattern)
        for pattern in ("node_modules", "other/node_modules", "subrepository"):
            self.assertIsNone(first_run.tracked_why(tracked, prewrite.literal_exclude(pattern)), pattern)
        self.assertTrue(first_run.tracked_why(tracked, "*.pyc"), "a pattern that is no one folder is kept: it cannot be scoped")
        self.assertTrue(first_run.tracked_why([embedded.CANNOT_TELL], prewrite.literal_exclude("node_modules")), "a walk that ran out of time says nothing of any folder")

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
        (venv / "lib" / "python3.12").mkdir(parents=True)
        (venv / "bin").mkdir()
        (venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
        (venv / ".gitignore").write_text("*\n", encoding="utf-8")
        (venv / "lib" / "python3.12" / "x.py").write_text("x = 1\n", encoding="utf-8")
        self.assertTrue(stage.is_left_out("py312/lib/python3.12/x.py", self.settings()))

    def _environment(self, name):
        """What the tools make: launchers with and without a record, a record of data files, hooks that hold no command."""
        venv = self.src / name
        packages = venv / "lib" / "python3.12" / "site-packages"
        (packages / "tool-1.dist-info").mkdir(parents=True)
        (packages / "tool-1.dist-info" / "RECORD").write_text('tool/x.py,,\n../../../bin/tool-setup.sh,sha256=a,3\n"../../../share/applications/a,b.desktop",,\n' + f"{(venv / 'bin' / 'app').as_posix()},,\n", encoding="utf-8")
        for folder in ("bin", "share/man/man1", "share/applications", "include/python3.12", "etc/jupyter"):
            (venv / folder).mkdir(parents=True)
        (venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
        (venv / "share" / "applications" / "a,b.desktop").write_text("x", encoding="utf-8")
        for script, text in (("activate", "x"), ("activate.fish", "x"), ("Activate.ps1", "x"), ("npm.cmd", "x"), ("tool-setup.sh", "echo"), ("app", "#!/v/bin/python\nimport app\n"), ("tsc", '#!/bin/sh\nbasedir=$(dirname "$(echo "$0" | sed -e \'s,\\\\,/,g\')")\n'), ("python3", "\x7fELF"),
                             ("postactivate", "#!/bin/zsh\n# This hook is sourced after this virtualenv is activated.\n"),
                             ("dev", f"#!{venv.as_posix()}/bin/python\nimport re, sys\nsys.argv[0] = 'dev'\n"), ("old", "#!/v/bin/python\n# EASY-INSTALL-ENTRY-SCRIPT: 'old'\n")):
            (venv / "bin" / script).write_text(text, encoding="utf-8", newline="")
        return venv

    def test_an_environment_that_tools_made_is_left_out(self):
        self._environment("py312")
        self.assertEqual(virtualenv.foreign_entries(self.src / "py312"), [])
        self.assertTrue(stage.is_left_out("py312/bin/activate", self.settings()))

    def test_a_script_of_ones_own_beside_them_keeps_it(self):
        """W700: a project that is an environment too, with the person's scripts in its ``bin``."""
        for n, (path, text) in enumerate((("bin/deploy.sh", "#!/bin/sh\nrsync\n"), ("bin/report.py", "#!/v/bin/python\nimport sys\nsys.exit(1)\n"), ("bin/postactivate", "#!/bin/zsh\nexport A=1\n"), ("bin/long.sh", "# a comment\n" * 500 + "rsync\n"), ("bin/activate.sh", "rsync\n"), ("bin/build.sh", '#!/bin/sh\nbasedir=$(dirname "$0")\n$basedir/node_modules/x\n'),
                                          ("share/notes", "mine"), ("etc/app.ini", "mine"), ("include/mine.h", "int x;"))):
            with self.subTest(path=path):
                name = f"proj{n}"
                (self._environment(name) / path).write_text(text, encoding="utf-8")
                self.assertEqual(virtualenv.foreign_entries(self.src / name), [path])
                self.assertFalse(stage.is_left_out(f"{name}/{path}", self.settings()))

    def test_a_file_called_like_a_default_exclude_is_kept(self):
        (self.src / "other").mkdir()
        (self.src / "other" / ".venv").write_text("myproject-env\n", encoding="utf-8")          # autoswitch-virtualenv: a FILE that names the environment
        (self.src / "web").mkdir()
        (self.src / "web" / "node_modules").mkdir()
        (self.src / "web" / "node_modules" / "left.js").write_text("x\n", encoding="utf-8")
        (self.src / "web" / "package.json").write_text("{}\n", encoding="utf-8")          # a project file beside it: what makes node_modules output
        exclude = self.settings()
        self.assertFalse(stage.is_left_out("other/.venv", exclude), exclude)
        self.assertTrue(stage.is_left_out("web/node_modules/left.js", exclude), "a folder of another name is still decided on its own")


class OneJudgeForTheFamily(_Source):
    """Round 12, P3-1, P3-2, P3-4: every folder a default would drop is judged on what it holds, by one function, for the run, the offer and the advice."""

    def put(self, rel: str, text: str = "mine\n") -> None:
        path = self.src / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def test_what_a_person_wrote_in_a_default_named_folder_is_kept_whatever_the_folder_is_called(self):
        self.put(".venv/pyvenv.cfg", "home = /usr/bin\n")
        self.put(".venv/lib/python3.12/x.py", "x = 1\n")
        self.put(".venv/NOTES.md")                         # a venv plus the person's own file
        self.put(".Venv/notes.md")                         # not a virtualenv at all
        self.put("pkg/__pycache__/README.txt")             # not bytecode
        self.put("pkg/__pycache__/m.cpython-312.pyc", "bytecode")
        self.put("data.pyc/table.csv", "a,b\n")           # a folder the glob would take
        exclude = self.settings()
        for kept in (".venv/NOTES.md", ".venv/lib/python3.12/x.py", ".Venv/notes.md", "pkg/__pycache__/README.txt", "pkg/__pycache__/m.cpython-312.pyc", "data.pyc/table.csv"):
            with self.subTest(kept=kept):
                self.assertFalse(stage.is_left_out(kept, exclude), exclude)

    def test_a_folder_the_tool_found_names_its_own_spelling_and_not_its_case_twin(self):
        """Round 12, P5-5: on a volume that keeps ``.venv`` and ``.VENV`` apart the judge kept ``.VENV``, and the exclude found for ``.venv`` took ``.VENV/notes.md`` out all the same."""
        from git_remote_seafile.snapshot import prewrite
        found = prewrite.literal_exclude(".venv")
        self.assertTrue(stage.exclude_matches(".venv/lib/python3.12/x.py", found))
        self.assertFalse(stage.exclude_matches(".VENV/notes.md", found))
        self.assertFalse(stage.exclude_matches("sub/.venv/x.py", found), "found at the root: only that one")
        typed = prewrite.TypedAnchoredExclude("private", "/private")
        self.assertTrue(stage.exclude_matches("PRIVATE/a.txt", typed), "what a person typed keeps the reading of every typed pattern")
        self.assertTrue(stage.exclude_matches(".VENV/notes.md", ".venv"), "a typed bare name folds case")

    def test_a_dot_venv_with_no_pyvenv_cfg_is_kept_even_where_a_project_file_sits_beside_it(self):
        """Outside a git repository a project file beside a folder is what calls it build output; ``.venv`` is not that without the file that makes a virtualenv."""
        plain = self.root / "plain"
        (plain / ".venv").mkdir(parents=True)
        (plain / "package.json").write_text("{}\n", encoding="utf-8")
        (plain / ".venv" / "notes.md").write_text("mine\n", encoding="utf-8")
        self.assertIsNotNone(first_run.why_kept(plain, ".venv", []))
        (plain / "dist").mkdir()
        (plain / "dist" / "a.whl").write_text("built\n", encoding="utf-8")
        self.assertIsNone(first_run.why_kept(plain, "dist", []), "a build folder beside a project file is still left out")

    def test_what_can_be_made_again_is_still_left_out(self):
        self.put("pkg/__pycache__/m.cpython-312.pyc", "bytecode")
        self.put("web/package.json", "{}\n")
        self.put("web/node_modules/left.js", "x\n")
        self.put("a.pyc", "bytecode")
        self.put("py312/pyvenv.cfg", "home = /usr/bin\n")
        self.put("py312/lib/python3.12/x.py", "x = 1\n")
        exclude = self.settings()
        for gone in ("pkg/__pycache__/m.cpython-312.pyc", "web/node_modules/left.js", "a.pyc", "py312/lib/python3.12/x.py"):
            with self.subTest(gone=gone):
                self.assertTrue(stage.is_left_out(gone, exclude), exclude)

    def test_a_file_named_like_a_default_in_another_case_is_kept(self):
        self.put("other/.VENV", "myproject-env\n")
        self.put("other/Node_Modules", "not a folder\n")
        exclude = self.settings()
        self.assertFalse(stage.is_left_out("other/.VENV", exclude), exclude)
        self.assertFalse(stage.is_left_out("other/Node_Modules", exclude), exclude)

    def test_the_advice_never_names_what_the_run_kept(self):
        import io
        import subprocess
        from contextlib import redirect_stdout
        self.put("projA/pyvenv.cfg", "home = /usr/bin\n")
        self.put("projA/main.py", "print(1)\n")
        self.put("other/.venv", "myproject-env\n")
        self.put("py312/pyvenv.cfg", "home = /usr/bin\n")
        self.put("py312/lib/python3.12/x.py", "x = 1\n")
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")
        gd = self.root / "snapshot.git"
        subprocess.run(["git", "init", "--bare", str(gd)], env=env, check=True, capture_output=True)
        subprocess.run(["git", "--git-dir", str(gd), "--work-tree", str(self.src), "add", "-A", "-f"], env=env, check=True, capture_output=True)
        with redirect_stdout(io.StringIO()) as out:
            found = stage.suggest_excludes(gd, self.src, [], remember=False)
        self.assertNotIn("projA", found, out.getvalue())
        self.assertNotIn(".venv", found, out.getvalue())
        self.assertIn("py312", found)
        self.assertNotIn("--exclude '.venv'", out.getvalue())

    def test_r20_sibling_candidates_scale_linearly(self):
        from unittest.mock import patch
        from git_remote_seafile.snapshot import payload_restore
        entries = [(".", [f"package{i}" for i in range(2000)], [])]
        for i in range(2000):
            entries.append((f"package{i}", ["__pycache__"], []))
            entries.append((f"package{i}/__pycache__", [], ["foo.pyc"]))
        with patch.object(payload_restore, "walk_long", lambda root, onerror=None: iter(entries)), \
                patch.object(first_run, "why_kept", lambda *a, **k: None):
            found, matched = first_run.scan_first_run_candidates(
                pathlib.Path("."), tracked=[], excludes=[], folder_pattern="*.pyc"
            )
        self.assertEqual(len(found), 2000)
        self.assertIsNone(matched)


if __name__ == "__main__":
    unittest.main()
