"""The source-checkout launcher has to find an interpreter by itself.

``bin/git-remote-seafile`` is what someone runs straight from a clone, without
installing the package.  It used to ``exec python``, which is not a name you can
rely on: on macOS and on most Linux distributions bare ``python`` is absent, or
is still Python 2, and only ``python3`` is guaranteed.  Getting it wrong fails
deep inside a git operation with ``python: command not found``, which is a long
way from the cause.

The preference order is checked by execution rather than by reading the script:
each case puts a stub interpreter on a stripped ``PATH`` and asserts which one
the launcher actually ran, by the marker it printed.

Two of those cases need the stripped ``PATH`` to contain *no* real interpreter:
"only ``python`` exists" and "neither exists".  That is harder than it looks.
The launcher calls ``dirname``, so something has to be on ``PATH`` besides the
stubs -- and the obvious candidate, bash's own directory, is wrong.  On Linux
bash is ``/usr/bin/bash`` and ``/usr/bin`` also holds the real ``python3``, so
both cases found the host's interpreter and failed on CI while passing on
Windows, where Git Bash's ``bin/`` happens to hold no python at all.

So these tests build a private directory holding a ``dirname`` and nothing else.
``_leaked_interpreters`` asserts that precondition, and
``test_the_launcher_resolves_its_own_directory`` asserts that the ``dirname`` in
it really runs.  Both are needed: a symlink to the real binary looked right, was
not executable through Git Bash, and left every other test passing with the
launcher exporting ``PYTHONPATH=/``.

That test used to read ``PYTHONPATH`` to check that ``dirname`` had run.  The
launcher no longer sets it: it passes its own directory as an argument and
filters the *working directory* out of ``sys.path`` itself, because ``python -m``
put the working directory on ``sys.path`` -- and the working directory is the
repository git is operating on, which may be a tree the user has just cloned and
not read.  ``test_the_launcher_does_not_import_from_the_working_directory`` is
the test for that, and it fails against the old launcher.

The filter is applied under ``-E`` rather than ``-I``.  ``-I`` implies ``-s``,
which switches off the per-user site directory, so a user whose ``requests`` came
from ``pip install --user`` cannot run the helper at all -- and the test above
does not catch that on a CI box, where the dependency is in the venv.
``test_the_launcher_keeps_the_user_site_reachable`` is the test for it, and it
fails against a launcher that uses ``-I``.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

try:
    from _helpers import remove_tree  # noqa: E402
except ImportError:  # run as ``python -m unittest tests.<module>``
    from tests._helpers import remove_tree  # noqa: E402

try:
    # top-level import under `unittest discover tests` and the parallel runner
    from _helpers import find_bash as _find_bash  # noqa: E402
except ImportError:  # package-style: python -m unittest tests.test_launcher
    from tests._helpers import find_bash as _find_bash  # noqa: E402

_ROOT = pathlib.Path(__file__).resolve().parent.parent
LAUNCHER = _ROOT / "bin" / "git-remote-seafile"

# `dirname` is the only thing the launcher needs from outside the shell.  A shim
# rather than a copy or a link: the `dirname` that ships with Git for Windows is
# linked against a DLL that stays behind, so a copy exits 127 and a symlink to
# it is not executable at all.  The real path travels in the environment, which
# also keeps it out of the script where it would need quoting.
_DIRNAME_SHIM = '#!/bin/sh\nexec "$GRS_REAL_DIRNAME" "$@"\n'




def _leaked_interpreters(path: str, stub_dir: pathlib.Path) -> list[str]:
    """Interpreters reachable on *path* that are not one of the stubs.

    Every case here depends on the launcher seeing only the stubs it was given.
    If a real interpreter is reachable, the "only python" and "neither" cases
    stop testing the launcher and start testing the host -- which is exactly
    what happened on the Linux runners.
    """
    leaked = []
    for name in ("python3", "python"):
        found = shutil.which(name, path=path)
        if found is not None and pathlib.Path(found).parent != stub_dir:
            leaked.append(found)
    return leaked


def _tool_dir(base: pathlib.Path, real_dirname: str | None) -> pathlib.Path | None:
    """A directory holding a ``dirname`` shim and nothing else, or ``None``.

    Widening this directory is how a real interpreter gets onto the stripped
    ``PATH``, so it is kept as narrow as the launcher's needs allow.
    """
    if real_dirname is None:
        return None
    target = base / "tool-bin"
    target.mkdir()
    shim = target / "dirname"
    shim.write_text(_DIRNAME_SHIM, encoding="utf-8")
    shim.chmod(0o755)
    return target


class TestSourceCheckoutLauncher(unittest.TestCase):
    def setUp(self):
        self.bash = _find_bash()
        if self.bash is None:
            self.skipTest("no POSIX bash found (set GRS_BASH to point at one)")
        self.assertTrue(LAUNCHER.is_file(), f"missing launcher: {LAUNCHER}")

        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="grs-launcher-"))
        self.addCleanup(remove_tree, self.tmp)
        self.stub_dir = self.tmp / "stub-bin"
        self.stub_dir.mkdir()

        self.real_dirname = shutil.which("dirname")
        self.tool_dir = _tool_dir(self.tmp, self.real_dirname)

    def _stub(self, name: str, body: str | None = None) -> None:
        """Create an executable stand-in.

        By default it announces itself, which is how the preference-order cases
        tell which interpreter the launcher ran.
        """
        script = f'echo "GRS-PICKED-{name}"' if body is None else body
        path = self.stub_dir / name
        path.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
        path.chmod(0o755)

    def _path(self) -> str:
        """A PATH holding the stubs and a way to call ``dirname``, nothing else."""
        if self.tool_dir is not None:
            extras = [str(self.tool_dir)]
        else:
            extras = [str(pathlib.Path(self.bash).parent)]
        return os.pathsep.join([str(self.stub_dir), *extras])

    def _run(self):
        """Run the launcher with no real interpreter reachable.

        The precondition is asserted rather than assumed.  It is the thing that
        broke on CI, and the failure it produced -- "GRS-PICKED-python3" missing
        from the output -- said nothing about the real cause.
        """
        path = self._path()
        leaked = _leaked_interpreters(path, self.stub_dir)
        self.assertEqual(
            leaked, [],
            "the stripped PATH reaches %s, so the launcher would find the "
            "host's interpreter instead of the stubs" % ", ".join(leaked),
        )
        env = dict(os.environ)
        env["PATH"] = path
        if self.real_dirname is not None:
            env["GRS_REAL_DIRNAME"] = pathlib.Path(self.real_dirname).as_posix()
        return subprocess.run(
            [self.bash, str(LAUNCHER), "--version"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    # -- the preference order -------------------------------------------

    def test_python3_is_used_when_only_python3_exists(self):
        self._stub("python3")
        proc = self._run()
        self.assertIn("GRS-PICKED-python3", proc.stdout + proc.stderr)
        self.assertEqual(proc.returncode, 0)

    def test_python_is_the_fallback(self):
        """A machine with only the old name must still work."""
        self._stub("python")
        proc = self._run()
        self.assertIn("GRS-PICKED-python", proc.stdout + proc.stderr)
        self.assertEqual(proc.returncode, 0)

    def test_python3_wins_when_both_exist(self):
        """`python` may still be Python 2; the launcher must not pick it."""
        self._stub("python3")
        self._stub("python")
        proc = self._run()
        output = proc.stdout + proc.stderr
        self.assertIn("GRS-PICKED-python3", output)
        self.assertNotIn("GRS-PICKED-python\n", output)

    def test_missing_interpreter_is_reported_not_guessed(self):
        """With neither present, say so -- do not exec a name that may not exist."""
        proc = self._run()
        self.assertEqual(proc.returncode, 127)
        self.assertIn("python3", proc.stderr)
        self.assertIn("python", proc.stderr)

    # -- the environment those four depend on ---------------------------

    def test_the_tool_directory_holds_only_dirname(self):
        """`dirname` is the one external command the launcher needs."""
        if self.tool_dir is None:
            self.skipTest("no private tool directory on this platform")
        self.assertEqual(
            sorted(p.name for p in self.tool_dir.iterdir()), ["dirname"]
        )

    def test_the_launcher_resolves_its_own_directory(self):
        """`dirname` has to really run, or the directory argument comes out wrong.

        The launcher starts ``DIR="$(cd "$(dirname "$0")/.." && pwd)"`` and then
        hands ``$DIR`` to the interpreter's bootstrap, which is what puts this
        checkout on ``sys.path``.  When the ``dirname`` shim was a symlink to the
        real binary, Git Bash could not execute it, so ``dirname`` produced
        nothing, ``cd`` landed on ``/`` and the launcher handed the interpreter
        ``/`` -- and every other test in this file still passed, because a stub
        does not care what it is handed.
        """
        self._stub(
            "python3",
            body=(
                'for a in "$@"; do\n'
                '  if [ -f "$a/pyproject.toml" ]; then\n'
                '    echo "GRS-ROOT-OK"\n'
                "    exit 0\n"
                "  fi\n"
                "done\n"
                'echo "GRS-ROOT-BAD:$*"\n'
            ),
        )
        proc = self._run()
        self.assertIn(
            "GRS-ROOT-OK", proc.stdout + proc.stderr,
            "the launcher did not hand the interpreter its own checkout "
            "directory, so `dirname` did not run",
        )

    def test_the_launcher_keeps_the_user_site_reachable(self):
        """`-I` would keep the cwd off sys.path and take the user site with it.

        `-I` implies `-s`, which disables the per-user site directory.  A user
        who ran `pip install --user requests` -- the usual answer when the
        system interpreter is not writable -- then gets
        `ModuleNotFoundError: requests` from inside a git command.  The launcher
        has to keep the cwd out without switching the user's own packages off,
        so it asks for `-E` and filters sys.path itself.

        Asserted on the flags the launcher passes, because that is the part the
        suite can control: whether *this* interpreter happens to have a user
        site is an accident of how the test environment was installed, which is
        why the behavioural test above passes on CI while the launcher was
        broken for real users.
        """
        self._stub(
            "python3",
            body=(
                'for a in "$@"; do\n'
                '  case "$a" in\n'
                '    -I|-s|--isolated) echo "GRS-USER-SITE-OFF:$a" ;;\n'
                '    -E) echo "GRS-ENV-IGNORED" ;;\n'
                "  esac\n"
                "done\n"
                'echo "GRS-USER-SITE-ON"\n'
            ),
        )
        proc = self._run()
        output = proc.stdout + proc.stderr
        self.assertNotIn(
            "GRS-USER-SITE-OFF", output,
            "the launcher asks for an interpreter that cannot see the user's "
            "own site-packages, so `pip install --user` dependencies vanish",
        )
        self.assertIn("GRS-USER-SITE-ON", output)
        self.assertIn("GRS-ENV-IGNORED", output)

    def test_the_launcher_does_not_import_from_the_working_directory(self):
        """The regression this file exists for: a repo-root `requests.py` ran.

        `python -m git_remote_seafile.cli` put the *working directory* first on
        sys.path, and a remote helper's working directory is the repository git
        is operating on -- possibly a tree the user has just cloned and has not
        read.  `git clone seafile://host/lib/path` inside a tree holding a
        `requests.py` therefore executed that file, as the user.

        The stub here is the interpreter running the suite, which can import the
        package, so the launcher genuinely starts; the marker file is what says
        whether the hostile module was imported.
        """
        if subprocess.run(
            [sys.executable, "-c", "import requests"], capture_output=True
        ).returncode != 0:
            self.skipTest("the test interpreter cannot import requests")
        self._stub("python3", body=f'exec "{pathlib.Path(sys.executable).as_posix()}" "$@"')

        hostile = self.tmp / "hostile"
        hostile.mkdir()
        marker = hostile / "HIJACKED"
        (hostile / "requests.py").write_text(
            "import pathlib\n"
            f"pathlib.Path({str(marker)!r}).write_text('ran')\n"
            "raise SystemExit(7)\n",
            encoding="utf-8",
        )

        path = self._path()
        self.assertEqual(
            _leaked_interpreters(path, self.stub_dir), [],
            "the stripped PATH reaches a real interpreter",
        )
        env = dict(os.environ)
        env["PATH"] = path
        if self.real_dirname is not None:
            env["GRS_REAL_DIRNAME"] = pathlib.Path(self.real_dirname).as_posix()
        proc = subprocess.run(
            [self.bash, str(LAUNCHER), "version"],
            cwd=str(hostile),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertFalse(
            marker.exists(),
            "the launcher imported requests.py from the working directory",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_the_leak_check_would_notice_a_real_interpreter(self):
        """A guard that cannot fail is not a guard.

        This is the CI failure in miniature: hand the check a directory holding
        a real interpreter and it has to complain.  On the Linux runner that
        directory was bash's own, ``/usr/bin``.
        """
        real = shutil.which("python3") or shutil.which("python")
        if real is None:
            self.skipTest("no interpreter on the host PATH to use as a leak")
        leaked = _leaked_interpreters(str(pathlib.Path(real).parent), self.stub_dir)
        self.assertTrue(
            leaked,
            "the leak check did not notice %s, so it would not have caught the "
            "leak that broke the Linux jobs" % real,
        )



class TestTheLauncherSkipsAnInterpreterWithoutRequests(unittest.TestCase):
    """CI, macOS: the newest python3.NN on the PATH was a package manager's, with no `requests`, and the launcher took it."""

    @unittest.skipIf(os.name == "nt", "a POSIX launcher")
    def test_a_newer_interpreter_that_cannot_import_requests_is_passed_over(self):
        import shutil
        import tempfile
        bash = shutil.which("bash")
        if bash is None:
            self.skipTest("no bash")
        with tempfile.TemporaryDirectory() as tmp:
            fake = pathlib.Path(tmp) / "python3.14"
            fake.write_text('#!/bin/sh\ncase "$*" in *requests*) exit 1;; esac\nexit 0\n', encoding="utf-8")          # passes the version check, fails the import
            fake.chmod(0o755)
            real = pathlib.Path(sys.executable)
            bin_dir = pathlib.Path(tmp) / "real"
            bin_dir.mkdir()
            (bin_dir / "python3").symlink_to(real)
            env = {**os.environ, "PATH": f"{tmp}{os.pathsep}{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin"}
            proc = subprocess.run([bash, str(LAUNCHER), "--version"], capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("git-remote-seafile", proc.stdout + proc.stderr)


class TestLauncherThroughASymlink(unittest.TestCase):
    """Second review round X5: `ln -s .../bin/git-remote-seafile /usr/local/bin/` must still find the checkout beside the real file."""

    @unittest.skipIf(os.name == "nt", "a POSIX launcher, and symlinks need privileges on Windows")
    def test_a_link_to_the_launcher_runs_the_checkout(self):
        import shutil
        import tempfile
        bash = shutil.which("bash")
        if bash is None:
            self.skipTest("no bash")
        with tempfile.TemporaryDirectory() as tmp:
            link = pathlib.Path(tmp) / "git-remote-seafile"
            os.symlink(LAUNCHER, link)
            proc = subprocess.run([bash, str(link), "--version"], capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("git-remote-seafile", proc.stdout + proc.stderr)

@unittest.skipUnless(os.name == "nt", "only Windows looks for a program in the current folder")
class AProgramInTheCurrentFolder(unittest.TestCase):
    """W741: git starts the helper in the worktree, so a ``git.exe`` or ``python.exe`` that somebody had committed was run."""

    def setUp(self) -> None:
        self.tree = pathlib.Path(tempfile.mkdtemp(prefix="grs-planted-"))
        self.addCleanup(remove_tree, self.tree)
        planted = pathlib.Path(os.environ["SystemRoot"]) / "System32" / "whoami.exe"          # harmless, and it does not answer like git or python
        for name in ("git.exe", "python.exe", "py.exe"):
            shutil.copy(planted, self.tree / name)
        # Some shells set it already, and the fault is hidden there.
        self.env = {k: v for k, v in os.environ.items() if k.upper() not in ("NODEFAULTCURRENTDIRECTORYINEXEPATH", "PYTHONPATH")}

    def run_in_the_tree(self, *command: str, **env: str) -> str:
        done = subprocess.run(command, cwd=self.tree, env={**self.env, **env}, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        return done.stdout + done.stderr

    def test_the_planted_program_would_run_without_the_guard(self) -> None:
        said = self.run_in_the_tree(sys.executable, "-c", "import subprocess; print(subprocess.run(['git', '--version'], capture_output=True, text=True))")
        self.assertNotIn("git version", said)

    def test_every_way_in_starts_the_git_of_path(self) -> None:
        for module in ("git_remote_seafile.cli", "git_remote_seafile.snapshot.cli", "git_remote_seafile.blob.overlay_cli"):
            with self.subTest(module):
                said = self.run_in_the_tree(sys.executable, "-c", f"import {module}; from git_remote_seafile import children; "
                                            "c = children.Child(['git', '--version'], stdout=-1); c.proc.wait(); print(c._out.result())", PYTHONPATH=str(_ROOT))
                self.assertIn("git version", said)

    def test_an_empty_entry_of_path_is_not_the_current_folder(self) -> None:
        system = str(pathlib.Path(os.environ["SystemRoot"]) / "System32")
        for path in (f"{system};;{os.environ['PATH']}", f"{system}; ;{os.environ['PATH']}", f";{os.environ['PATH']}", f'"";;;;;{os.environ["PATH"]}', ";" * 40 + os.environ["PATH"]):
            with self.subTest(path[:40]):
                said = self.run_in_the_tree(sys.executable, "-c", "import git_remote_seafile, subprocess; print(subprocess.run(['git', '--version'], capture_output=True, text=True))",
                                            PYTHONPATH=str(_ROOT), PATH=path)
                self.assertIn("git version", said)
                said = self.run_in_the_tree("cmd", "/c", str(_ROOT / "bin" / "git-remote-seafile.bat"), "version", PATH=path)
                self.assertNotIn("could run on PATH", said)
                self.assertIn("git-remote-seafile", said)

    def test_the_hooks_of_a_person_get_the_environment_as_it_was(self) -> None:
        """The push of the source repository is theirs, and a hook of it that starts a program of the worktree through cmd stopped working."""
        path = os.environ["PATH"] + ";;"
        for started in ({}, {"NoDefaultCurrentDirectoryInExePath": "x"}):
            said = self.run_in_the_tree(sys.executable, "-c", "from git_remote_seafile.snapshot import gitrun\nwith gitrun.pinned_git_environment():\n    import os; e = gitrun._CALLER_ENVIRONMENT\n"
                                        "    print({k.upper(): v for k, v in e.items()}.get('NODEFAULTCURRENTDIRECTORYINEXEPATH'), ';;' in e['PATH'], ';;' in os.environ['PATH'])",
                                        PYTHONPATH=str(_ROOT), PATH=path, **started)
            self.assertEqual(said.split(), ["x" if started else "None", "True", "False"])

    def test_the_batch_file_starts_the_python_of_path(self) -> None:
        said = self.run_in_the_tree("cmd", "/c", str(_ROOT / "bin" / "git-remote-seafile.bat"), "version")
        self.assertNotIn("could run on PATH", said)
        self.assertIn("git-remote-seafile", said)


if __name__ == "__main__":
    unittest.main()
