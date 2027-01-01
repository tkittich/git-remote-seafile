"""Guards for ``tools/seafile_snapshot.py``.

``git push`` transfers commits, so anything matched by ``.gitignore`` never
reaches any remote -- including this project's helper.  The snapshot tool covers
that gap by recording the whole working tree, ignored files included, as commits
in a *separate* vault repository whose ``--work-tree`` points at the source.

The property that matters is not "it uploads the files" -- it is that **the
source repository is never modified**.  The obvious alternative, renaming
``.gitignore`` aside for the duration of the push, fails exactly there: it
mutates user-visible state, so a crash or a concurrent editor leaves a
repository with no ``.gitignore`` and a fully-staged index.  Most of what
follows pins the safer design: the source's ``HEAD``, index, ``.gitignore`` and
status are byte-identical before and after a snapshot.

Every case builds a throwaway source repository plus a vault directory and
drives ``main()`` against them.  Real ``git`` is used rather than a stub,
because the whole point is the interaction between git's index, work-tree and
ref-update semantics -- a stub would test the stub.
"""

from __future__ import annotations

import contextlib
import hashlib
import errno
import io
import json
import os
import random
import pathlib
import re
import shutil
import stat
import socket
import subprocess
import sys
import tempfile
import time
import types
import unicodedata
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "tools"))

import seafile_snapshot as snap  # noqa: E402
from git_remote_seafile import children  # noqa: E402

try:
    from _helpers import FS_HOLDS_NON_ASCII, remove_tree, requires_non_ascii_names  # noqa: E402
except ImportError:  # run as ``python -m unittest tests.<module>``
    from tests._helpers import FS_HOLDS_NON_ASCII, remove_tree, requires_non_ascii_names  # noqa: E402

BRANCH = "snapshot"


def _git(cwd: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def _symlinks_round_trip() -> bool:
    """Can this machine create a symlink *and* have git carry it as one?

    Probes the property the symlink tests actually need, rather than reading
    ``core.symlinks``: that key is usually unset (git auto-detects it), and
    ``os.symlink`` can succeed while git still stores the target path as an
    ordinary file.  Both halves matter -- a snapshot records a link only if
    ``git add`` writes a ``120000`` entry, and a restore reproduces one only
    if ``git checkout`` creates a link rather than a text file.

    Windows needs Developer Mode (or an elevated process) for either half, so
    the CI Windows runner answers False here and the tests skip instead of
    failing on something the platform cannot do.  Any failure at all reads as
    "no": a capability probe that raises is a probe that breaks collection.
    """
    probe = pathlib.Path(tempfile.mkdtemp(prefix="grs-symlink-probe-"))
    try:
        repo = probe / "repo"
        repo.mkdir()
        (repo / "target").write_bytes(b"x\n")
        os.symlink("target", repo / "link")
        _git(repo, "init", "-q", "-b", "main", ".")
        _git(repo, "config", "user.email", "probe@example.com")
        _git(repo, "config", "user.name", "Probe")
        _git(repo, "add", "-A")
        # Half one: is the on-disk link recorded as a 120000 entry?
        entry = _git(repo, "ls-files", "-s", "--", "link").stdout.split()
        if not entry or entry[0] != "120000":
            return False
        # Half two: does a checkout hand the link back?
        _git(repo, "commit", "-qm", "probe")
        (repo / "link").unlink()
        _git(repo, "checkout", "--", "link")
        return (repo / "link").is_symlink()
    except Exception:  # any failure means "this platform cannot do it"
        return False
    finally:
        remove_tree(probe)


class _SnapshotFixture(unittest.TestCase):
    """A source repository with ignored files, plus an empty vault path.

    Fixture only -- no test methods, on purpose.  Both the end-to-end class
    (:class:`SourceSafetyTests`) and the defaults class
    (:class:`DefaultsTests`) need this machinery, but neither may inherit the
    other's *tests*: the parallel runner schedules work by class, so a
    test-bearing base class would have every one of its cases run twice, once
    under the base's own name and once under the subclass's.
    """

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="grs-snapshot-"))
        self.addCleanup(remove_tree, self.tmp)

        self.code = self.tmp / "code"
        self.vault = self.tmp / "vault"
        self.code.mkdir()

        # write_bytes, not write_text: on Windows write_text rewrites every
        # "\n" to "\r\n", so a fixture meant to be LF would silently be CRLF --
        # and every byte-exactness assertion below would then be testing the
        # wrong thing.
        # dist/ is ignored build output here; --default-excludes leaves out only the
        # directories git ignores (an untracked, unignored dist/ may be source).
        (self.code / ".gitignore").write_bytes(b"node_modules/\n*.log\n.env\ndist/\n")
        (self.code / ".env").write_bytes(b"SECRET=abc\n")
        (self.code / "app.log").write_bytes(b"log\n")
        (self.code / "README.md").write_bytes(b"hello\n")
        (self.code / "dist").mkdir()
        (self.code / "dist" / "bundle.js").write_bytes(b"built\n")
        (self.code / "node_modules" / "pkg").mkdir(parents=True)
        (self.code / "node_modules" / "pkg" / "a.js").write_bytes(b"x\n")

        _git(self.code, "init", "-q", "-b", "main", ".")
        _git(self.code, "config", "user.email", "dev@example.com")
        _git(self.code, "config", "user.name", "Dev")
        _git(self.code, "add", ".gitignore", "README.md")
        _git(self.code, "commit", "-qm", "init")

        # A stand-in for the Seafile remote, and somewhere to restore into.
        self.remote = self.tmp / "remote.git"
        _git(self.tmp, "init", "-q", "--bare", str(self.remote))
        self.restored = self.tmp / "restored"

    # -- helpers ---------------------------------------------------------

    def _second_machine(self) -> tuple[pathlib.Path, pathlib.Path]:
        """A second source tree and its own (never cloned) vault.

        Lives on the fixture because two separate multi-machine classes need
        it; a shared *helper* is safe, where a shared *test* would be run twice.
        """
        code_b = self.tmp / "code-b"
        shutil.copytree(self.code, code_b)
        return code_b, self.tmp / "vault-b"

    def run_tool(self, *argv: object) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = snap.main([str(a) for a in argv])
        return rc, out.getvalue(), err.getvalue()

    def snapshot(self, *extra: object) -> tuple[int, str, str]:
        return self.run_tool(
            "--source", self.code, "--vault", self.vault, *extra
        )

    def restore_to(self, into: pathlib.Path, *extra: object):
        return self.run_tool(
            "restore", "--remote", self.remote, "--into", into, *extra
        )

    def tree(self) -> set[str]:
        proc = _git(self.vault, "ls-tree", "-r", "--name-only", BRANCH)
        return set(proc.stdout.split())

    def commits(self) -> int:
        proc = _git(self.vault, "rev-list", "--count", BRANCH)
        return int(proc.stdout.strip() or 0)

    def source_fingerprint(self) -> tuple[str, str, bytes]:
        return (
            _git(self.code, "status", "--porcelain").stdout,
            _git(self.code, "rev-parse", "HEAD").stdout,
            (self.code / ".gitignore").read_bytes(),
        )

class SourceSafetyTests(_SnapshotFixture):
    """Taking a snapshot: the source is untouched, and ignored files are in."""

    def test_snapshot_does_not_modify_the_source_repository(self):
        before = self.source_fingerprint()
        rc, _, _ = self.snapshot()
        self.assertEqual(rc, 0)
        self.assertEqual(self.source_fingerprint(), before)

    def test_dry_run_creates_no_commit(self):
        # The vault is initialised (so its location and config can be
        # inspected), but no branch and no commit is written.
        rc, out, _ = self.snapshot("--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("dry run", out)
        proc = _git(self.vault, "rev-parse", "-q", "--verify", f"refs/heads/{BRANCH}")
        self.assertNotEqual(proc.returncode, 0)
        # A *first* snapshot is not "no changes": a dry run never commits, so
        # the report has to compare trees rather than trust the missing commit.
        self.assertNotIn("no changes since the last snapshot", out)
        self.assertIn("a real run would record this tree", out)

    def test_captures_gitignored_files(self):
        rc, _, _ = self.snapshot()
        self.assertEqual(rc, 0)
        self.assertEqual(
            self.tree(),
            {
                ".env",
                ".gitignore",
                "README.md",
                "app.log",
                "dist/bundle.js",
                "node_modules/pkg/a.js",
            },
        )

    def test_never_captures_the_source_git_directory(self):
        self.snapshot()
        self.assertFalse([n for n in self.tree() if n.startswith(".git/")])

    def test_force_overrides_a_global_excludes_file(self):
        # A fresh vault with its own core.excludesFile must still be overridden
        # by `git add -f`, or a machine-level ignore rule would silently drop
        # files from every backup.
        self.snapshot()
        excludes = self.tmp / "global-excludes"
        excludes.write_text("*.log\n", encoding="utf-8")
        _git(self.vault, "config", "core.excludesFile", str(excludes))
        (self.code / "fresh.log").write_bytes(b"new\n")
        self.snapshot()
        self.assertIn("fresh.log", self.tree())

class BasicSnapshotTests(_SnapshotFixture):
    """Excludes, no-op runs, and how additions and deletions propagate."""

    def test_excludes_are_honoured(self):
        rc, _, _ = self.snapshot(
            "--exclude", "node_modules", "--exclude", "dist"
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            self.tree(), {".env", ".gitignore", "README.md", "app.log"}
        )

    @unittest.skipUnless(os.name == "nt", "the extended-length prefix is Windows'")
    def test_a_source_typed_with_the_extended_length_prefix_is_snapshotted(self):
        """``--source \\\\?\\C:\\...`` stayed prefixed while the walks yield plain paths, and the first run of a
        payload-sized profile ended in a traceback (``ValueError: path is on mount 'C:', start on mount
        '\\\\?\\C:'``; fable-G0.4, not reproduced until now)."""
        prefixed = pathlib.Path("\\\\?\\" + str(self.code))
        self.assertEqual(snap.expand_path(prefixed), snap.expand_path(self.code))
        self.assertFalse(str(snap.expand_path(prefixed)).startswith("\\\\?\\"))
        rc, _, err = self.run_tool("--source", prefixed, "--vault", self.vault)
        self.assertEqual(rc, 0, err)
        self.assertIn("README.md", self.tree())

    @unittest.skipUnless(os.name == "nt", "only Windows opens another entry for a name that ends in a dot")
    def test_a_source_that_ends_in_a_dot_is_not_the_folder_beside_it(self):
        """W792: ``code.`` (made by WSL) typed as the source snapshotted ``code``, the folder beside it."""
        odd = "\\\\?\\" + str(self.code) + "."
        os.mkdir(odd)
        self.addCleanup(os.rmdir, odd)
        for typed in (str(self.code) + ".", odd):
            with self.subTest(typed=typed), self.assertRaisesRegex(snap.SnapshotError, "ends in a dot or a blank"):
                snap.expand_path(pathlib.Path(typed))

    @unittest.skipUnless(os.name == "nt", "names only Windows cannot open")
    def test_a_name_windows_cannot_open_does_not_stop_the_snapshot(self):
        """``CON`` and a folder ending in a dot are creatable only through ``\\\\?\\``; ``git add`` stopped the whole
        run on them.  The rest is snapshotted and they are named."""
        targets = ["\\\\?\\" + str(self.code) + "\\" + name.replace("/", "\\") for name in ("CON", "dir./inner.txt")]
        try:
            for target in targets:
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(target, "wb") as handle:
                    handle.write(b"x")
            rc, out, err = self.snapshot()
            self.assertEqual(rc, 0, err)
            self.assertIn("CON", out)
            self.assertIn("README.md", self.tree())
            self.assertNotIn("CON", self.tree())
        finally:    # the fixture's own cleanup cannot remove these names
            os.path.lexists(targets[0]) and os.remove(targets[0])
            shutil.rmtree(os.path.dirname(targets[1]))

    def test_multi_segment_exclude_matches_a_directory_prefix(self):
        """--exclude packages/web/build must exclude MORE than a bare name, not nothing.

        The old component-match test could never match a pattern containing a
        slash, so the more-precise spelling silently excluded nothing and the
        whole directory went to the remote (SNAP-03).
        """
        build = self.code / "packages" / "web" / "build"
        build.mkdir(parents=True)
        (build / "bundle.js").write_bytes(b"console.log(1)\n")
        (self.code / "packages" / "keep.txt").write_bytes(b"keep\n")
        rc, _, err = self.snapshot("--exclude", "packages/web/build")
        self.assertEqual(rc, 0, err)
        tree = self.tree()
        self.assertNotIn("packages/web/build/bundle.js", tree)
        self.assertIn("packages/keep.txt", tree)

    def test_exclude_is_case_insensitive_and_takes_backslashes(self):
        """One command line must exclude the same set on every platform.

        Windows tab-completion hands the tool backslash separators, and the
        bare-name match was case-sensitive while fnmatch was not -- so
        `--exclude Build` behaved differently from `--exclude build` (SNAP-06,
        T-11).
        """
        (self.code / "Build").mkdir()
        (self.code / "Build" / "out.o").write_bytes(b"x\n")
        rc, _, err = self.snapshot("--exclude", "build")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("Build/out.o", self.tree())

    def test_unchanged_run_creates_no_commit(self):
        self.snapshot()
        before = self.commits()
        rc, out, _ = self.snapshot()
        self.assertEqual(rc, 0)
        self.assertIn("no changes since the last snapshot", out)
        self.assertEqual(self.commits(), before)

    def test_deletions_and_additions_propagate(self):
        self.snapshot()
        (self.code / "app.log").unlink()
        (self.code / "added.txt").write_bytes(b"new\n")
        self.snapshot()
        tree = self.tree()
        self.assertNotIn("app.log", tree)
        self.assertIn("added.txt", tree)

    def test_dry_run_reports_no_changes_on_a_second_pass(self):
        self.snapshot()
        rc, out, _ = self.snapshot("--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("nothing to commit", out)

class SnapshotGuardTests(_SnapshotFixture):
    """Layout refusals and the vault-local lock, before anything is committed."""

    def test_vault_inside_the_source_is_refused(self):
        rc, _, err = self.run_tool(
            "--source", self.code, "--vault", self.code / "inner", "--dry-run"
        )
        self.assertEqual(rc, 1)
        self.assertIn("outside the source directory", err)

    def test_source_inside_the_vault_is_refused(self):
        rc, _, err = self.run_tool(
            "--source", self.code,
            "--vault", self.code.parent,  # contains the source
            "--dry-run",
        )
        self.assertEqual(rc, 1)
        self.assertIn("must not live inside the vault", err)

    def test_concurrent_run_is_blocked_by_the_lock(self):
        self.snapshot()
        lock = self.vault / ".git" / "seafile-snapshot.lock"
        # No host, so the holder cannot be identified and nothing is reclaimed.
        lock.write_text("1234", encoding="utf-8")
        rc, _, err = self.snapshot("--dry-run")
        self.assertEqual(rc, 1)
        self.assertIn("another snapshot is running", err)

    def _nested_repo(self, name: str = "nested") -> pathlib.Path:
        nested = self.code / name
        nested.mkdir()
        (nested / "inner.txt").write_bytes(b"inner\n")
        (nested / "sub").mkdir()
        (nested / "sub" / "deep.txt").write_bytes(b"deep\n")
        _git(nested, "init", "-q", "-b", "main", ".")
        _git(nested, "config", "user.email", "inner@example.com")
        _git(nested, "config", "user.name", "Inner")
        _git(nested, "add", "-A")
        _git(nested, "commit", "-qm", "inner")
        (nested / "ignored.log").write_bytes(b"ignored\n")
        (nested / ".gitignore").write_bytes(b"*.log\n")
        return nested

    def test_embedded_repositories_are_captured_as_their_files(self):
        # git records a directory containing its own .git as a gitlink: the
        # commit id is captured, the contents are not, and a restore of that was
        # an empty directory.  The files go in (ignored ones too -- this is a
        # whole-tree backup) and the .git does not.
        self._nested_repo()
        rc, out, _ = self.snapshot()
        self.assertEqual(rc, 0)
        self.assertIn("embedded git repositories", out)
        self.assertIn("nested (4 file(s))", out)
        self.assertNotIn("Warning: these paths are embedded", out)
        tree = self.tree()
        for name in ("nested/inner.txt", "nested/sub/deep.txt", "nested/ignored.log"):
            self.assertIn(name, tree)
        self.assertFalse([p for p in tree if "/.git/" in p or p.endswith("/.git")])
        self.assertNotIn("160000", _git(self.vault, "ls-tree", "-r", BRANCH).stdout)

    def test_a_captured_repository_follows_changes_and_excludes(self):
        nested = self._nested_repo()
        self.assertEqual(self.snapshot()[0], 0)
        (nested / "added.txt").write_bytes(b"added\n")
        (nested / "inner.txt").unlink()
        rc, out, _ = self.snapshot("--exclude", "*.log")
        self.assertEqual(rc, 0)
        tree = self.tree()
        self.assertIn("nested/added.txt", tree)
        self.assertNotIn("nested/inner.txt", tree)
        self.assertNotIn("nested/ignored.log", tree)
        self.assertNotIn("160000", _git(self.vault, "ls-tree", "-r", BRANCH).stdout)

    def test_a_repository_with_no_commit_is_captured_not_a_crash(self):
        bare = self.code / "fresh"
        bare.mkdir()
        _git(bare, "init", "-q", "-b", "main", ".")
        (bare / "notes.txt").write_bytes(b"uncommitted\n")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("fresh/notes.txt", self.tree())

    def test_a_tracked_file_replaced_by_a_commitless_repository_is_captured_as_its_files(self):
        """fable-S1-4 (review c305b0a): ``-c`` still named the old file and ``-o`` the new directory, and the
        file went to ``git add``, which stopped every rerun with 'does not have a commit checked out'."""
        (self.code / "notes").write_bytes(b"a note\n")
        self.assertEqual(self.snapshot()[0], 0)
        (self.code / "notes").unlink()
        (self.code / "notes").mkdir()
        (self.code / "notes" / "inside.txt").write_bytes(b"now a repository\n")
        _git(self.code / "notes", "init", "-q", "-b", "main", ".")
        for _ in range(2):
            rc, out, err = self.snapshot()
            self.assertEqual(rc, 0, out + err)
        self.assertIn("notes/inside.txt", self.tree())
        self.assertNotIn("notes", self.tree())

    def test_the_joining_fetch_and_an_embedded_batch_run_under_the_watchdog_not_the_plain_clock(self):
        """fable-S1-5/S1-6 (review c305b0a): both wrote objects under the 600 s wall clock alone, so a vault
        or an embedded repository that took longer could never be joined or captured."""
        seen = []
        real = snap.git

        def spy(git_dir, work_tree, args, **kwargs):
            seen.append((next((a for a in args if a in ("fetch", "update-index")), args[0]), kwargs.get("status"), kwargs.get("measure_dir")))
            return real(git_dir, work_tree, args, **kwargs)

        self._nested_repo()
        with unittest.mock.patch.object(snap.gitrun, "git", spy):
            self.assertEqual(self.snapshot("--remote", self.remote)[0], 0)
            snap.fetch_remote_tip(self.vault / ".git", self.code, str(self.remote), BRANCH)
        by_command = {command: (status, measure) for command, status, measure in seen
                      if command in ("fetch", "update-index") and status}
        self.assertEqual(sorted(by_command), ["fetch", "update-index"], seen)
        for status, measure in by_command.values():
            self.assertTrue(status)
            self.assertTrue(os.path.samefile(measure, self.vault / ".git" / "objects"))

    @unittest.skipUnless(os.name == "nt" or sys.platform == "darwin", "NTFS and APFS fold every letter; ext4 does not")
    def test_a_file_renamed_by_the_case_of_a_non_ascii_letter_is_not_kept_under_both_names(self):
        """fable-S1-10 (review c305b0a): NTFS folds U-umlaut, git does not, so the old index entry still
        answered lstat and stayed in every snapshot next to the new name."""
        if sys.getfilesystemencoding().lower() != "utf-8":
            self.skipTest("the file system cannot name a non-ASCII file")
        (self.code / "\u00dcber.txt").write_bytes(b"one\n")
        (self.code / "plain.txt").write_bytes(b"plain\n")
        self.assertEqual(self.snapshot()[0], 0)
        os.rename(self.code / "\u00dcber.txt", self.code / "\u00fcber.txt")
        for _ in range(2):
            rc, out, err = self.snapshot()
            self.assertEqual(rc, 0, out + err)
        names = sorted(self.tree())
        self.assertEqual([n for n in names if n.lower().endswith("ber.txt")], ["\u00fcber.txt"], names)

    def _twin_index(self, spellings):
        """A repository whose index holds *spellings* (each the same blob) and whose disk holds one file, spelled
        as the last one, on ``core.ignorecase``.  Returns the repository folder."""
        if sys.getfilesystemencoding().lower().replace("-", "") != "utf8":
            self.skipTest("the file system cannot name a non-ASCII file")
        repo = self.tmp / "twins"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main", ".")
        _git(repo, "config", "core.ignorecase", "true")
        blob = subprocess.run(
            ["git", "-C", str(repo), "hash-object", "-w", "--stdin"], input=b"one\n", capture_output=True, check=True
        ).stdout.decode().strip()
        for name in spellings:
            _git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")
        return repo

    def _folding_lstat(self):
        """``os.lstat`` as a volume that folds case answers it: any spelling of a name that exists."""
        real = os.lstat

        def lstat(path, *args, **kwargs):
            try:
                return real(path, *args, **kwargs)
            except FileNotFoundError:
                folder, name = os.path.split(os.fspath(path))
                for listed in os.listdir(folder or "."):
                    if listed.casefold() == name.casefold():
                        return real(os.path.join(folder, listed), *args, **kwargs)
                raise
        return unittest.mock.patch.object(os, "lstat", lstat)

    def test_the_unfiltered_route_drops_the_old_spelling_of_a_renamed_file(self):
        """fable-S1-10, reproduced on macOS CI: the unfiltered route never read the index, so ``Über.txt`` renamed to
        ``über.txt`` stayed beside it in every snapshot (the filtered route's ``case_twins`` did not run there).
        The folding volume is simulated: only ``über.txt`` is on the disk and ``lstat`` answers either spelling."""
        repo = self._twin_index(["Über.txt", "über.txt", "plain.txt"])
        (repo / "über.txt").write_bytes(b"one\n")
        (repo / "plain.txt").write_bytes(b"plain\n")
        with self._folding_lstat():
            snap.drop_twin_spellings(repo / ".git", repo)
        listed = [n for n in _git(repo, "ls-files", "-z").stdout.split(chr(0)) if n]
        self.assertEqual(sorted(listed), ["plain.txt", "über.txt"])

    def test_a_rename_that_makes_both_spellings_new_to_git_still_drops_the_old_one(self):
        """Fuzz seed 2094 on macOS: ``straße.txt`` renamed to ``STRASSE.TXT``.  APFS answers ``lstat`` for either
        name, so git lists both as new or changed and both were staged: ``case_twins`` only looked at an old
        spelling that was *not* staged now, so neither was old and the snapshot kept both.  The disk's own
        listing says which spelling is live."""
        repo = self._twin_index(["STRASSE.TXT", "straße.txt"])
        (repo / "STRASSE.TXT").write_bytes(b"one" + bytes([10]))
        with self._folding_lstat():
            old = snap.case_twins(repo, ["STRASSE.TXT", "straße.txt"])
        self.assertEqual(old, ["straße.txt"])

    def test_paths_windows_cannot_open_are_left_out_and_named(self):
        """Found by running names from Linux through a Windows source: ``CON`` made ``git add`` stop the run
        (rc=128, ``unable to index file 'CON'``) on every rerun.  The helper that the Windows staging calls
        drops a reserved name, a trailing dot or space (in a folder too), and names what it dropped."""
        unreadable = ["dir.", "fine"]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            kept, nested = snap.leave_out_unaddressable(
                ["ok.txt", "CON", "a/aux.txt", "space ", "dir /x.txt", "deep/ok.txt"], ["sub/", "nul/"], unreadable)
        self.assertEqual(kept, ["ok.txt", "deep/ok.txt"])
        self.assertEqual(nested, ["sub/"])
        self.assertEqual(unreadable, ["fine"])
        said = out.getvalue()
        for name in ("CON", "a/aux.txt", "space ", "dir /x.txt", "nul/", "dir./"):
            self.assertIn(name, said)
        self.assertNotIn("ok.txt\n", said)

    def test_nothing_is_said_when_every_name_can_be_opened(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            kept, nested = snap.leave_out_unaddressable(["a.txt", "b/c.txt"], ["r/"], ["x"])
        self.assertEqual((kept, nested, out.getvalue()), (["a.txt", "b/c.txt"], ["r/"], ""))

    def test_two_spellings_that_are_both_on_the_disk_are_both_kept(self):
        """A case-sensitive disk (or two real files): nothing is a twin of anything."""
        repo = self._twin_index(["Über.txt", "über.txt"])
        (repo / "Über.txt").write_bytes(b"one\n")
        (repo / "über.txt").write_bytes(b"two\n")
        if len([n for n in os.listdir(repo) if n != ".git"]) < 2:
            self.skipTest("this disk folds the two spellings into one file")
        snap.drop_twin_spellings(repo / ".git", repo)
        self.assertEqual(len([n for n in _git(repo, "ls-files", "-z").stdout.split(chr(0)) if n]), 2)

    def test_a_vault_that_does_not_fold_case_is_not_looked_at(self):
        repo = self._twin_index(["Über.txt", "über.txt"])
        _git(repo, "config", "core.ignorecase", "false")
        (repo / "über.txt").write_bytes(b"one\n")
        with self._folding_lstat():
            snap.drop_twin_spellings(repo / ".git", repo)
        self.assertEqual(len([n for n in _git(repo, "ls-files", "-z").stdout.split(chr(0)) if n]), 2)

    def test_a_tracked_file_replaced_by_a_folder_holding_a_commitless_repository_is_captured(self):
        """Found by the widened differential fuzz (seed 2023): the replaced path is a plain folder, so the
        S1-4 check (the path itself is a repository) did not apply, and ``git add`` of the folder reached
        the nested repository: "'B.txt/f/' does not have a commit checked out", on every rerun."""
        (self.code / "B.txt").write_bytes(b"a note" + bytes([10]))
        self.assertEqual(self.snapshot()[0], 0)
        (self.code / "B.txt").unlink()
        (self.code / "B.txt" / "f").mkdir(parents=True)
        (self.code / "B.txt" / "plain.txt").write_bytes(b"beside it" + bytes([10]))
        (self.code / "B.txt" / "f" / "inside.txt").write_bytes(b"in the repository" + bytes([10]))
        _git(self.code / "B.txt" / "f", "init", "-q", "-b", "main", ".")
        for _ in range(2):
            rc, out, err = self.snapshot()
            self.assertEqual(rc, 0, out + err)
        tree = self.tree()
        self.assertIn("B.txt/f/inside.txt", tree)
        self.assertIn("B.txt/plain.txt", tree)
        self.assertNotIn("B.txt", tree)

    def test_a_file_replaced_by_a_renamed_repository_is_captured_under_one_spelling(self):
        """Found by the differential fuzz (seed 8090): ``G.BIN`` (a file) became ``g.bin`` (a repository with
        no commit).  The index's old spelling and the disk's new one were both captured, so every file sat in
        the index twice and the next ``git add`` refused the alias."""
        if not snap.source_folds_case(self.code):
            self.skipTest("the case alias needs a source that folds case")
        (self.code / "G.BIN").write_bytes(b"a file" + bytes([10]))
        self.assertEqual(self.snapshot()[0], 0)
        (self.code / "G.BIN").unlink()
        (self.code / "g.bin").mkdir()
        (self.code / "g.bin" / "build").write_bytes(b"in the repository" + bytes([10]))
        _git(self.code / "g.bin", "init", "-q", "-b", "main", ".")
        for _ in range(2):
            rc, out, err = self.snapshot()
            self.assertEqual(rc, 0, out + err)
        spellings = [p for p in self.tree() if p.lower().startswith("g.bin")]
        self.assertEqual(len(spellings), 1, spellings)

    def test_a_link_replaced_by_a_file_is_recorded_as_a_file_when_git_has_no_symlinks(self):
        """Found by the exotic differential fuzz (seed 11019 on a Windows git without ``core.symlinks``): git
        ignores a link-to-file change while that setting is off and kept mode ``120000`` for a regular file, so
        a restore elsewhere would make a link whose target is the file's bytes."""
        try:
            os.symlink("target", self.code / "f")
        except (OSError, NotImplementedError):
            self.skipTest("this machine cannot make a symlink")
        self.assertEqual(self.snapshot()[0], 0)
        _git(self.vault, "config", "core.symlinks", "false")
        (self.code / "f").unlink()
        (self.code / "f").write_bytes(b"now a plain file" + bytes([10]))
        self.assertEqual(self.snapshot()[0], 0)
        mode = _git(self.vault, "ls-tree", BRANCH, "--", "f").stdout.split()[0]
        self.assertEqual(mode, "100644")

    def test_only_a_link_that_became_a_file_is_released_and_only_without_symlinks(self):
        """Found by the mutation sweep: the release must leave a link that is still a link, a deleted link and
        any index when git has symlinks (git itself sees the type change there)."""
        try:
            os.symlink("target", self.code / "kept")
            os.symlink("target", self.code / "gone")
            os.symlink("target", self.code / "plain")
        except (OSError, NotImplementedError):
            self.skipTest("this machine cannot make a symlink")
        self.assertEqual(self.snapshot()[0], 0)
        (self.code / "gone").unlink()
        (self.code / "plain").unlink()
        (self.code / "plain").write_bytes(b"x")
        git_dir = self.vault / ".git"
        _git(self.vault, "config", "core.symlinks", "true")
        self.assertEqual(snap.release_links_that_became_files(git_dir, self.code), [])
        _git(self.vault, "config", "core.symlinks", "false")
        self.assertEqual(snap.release_links_that_became_files(git_dir, self.code), ["plain"])
        staged = _git(self.vault, "ls-files", "-s").stdout
        self.assertIn("kept", staged)
        self.assertIn("gone", staged)
        self.assertNotIn("plain", staged)

    def test_an_empty_dot_git_folder_is_not_recorded_as_the_sources_own_commit(self):
        """fable-S1-2 (review c305b0a): ``sub/.git`` that is not a repository made ``rev-parse`` walk up
        and answer with the source's HEAD, which was recorded as ``sub``'s commit and its files dropped."""
        (self.code / "sub" / ".git").mkdir(parents=True)
        (self.code / "sub" / "data.txt").write_bytes(b"only copy\n")
        source_head = _git(self.code, "rev-parse", "HEAD").stdout.strip()
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        listing = _git(self.vault, "ls-tree", "-r", BRANCH).stdout
        self.assertNotIn(source_head, listing, "the source's own commit was recorded for sub")
        self.assertIn("sub/data.txt", listing)

    def test_the_history_note_is_printed_on_every_capturing_run(self):
        nested = self._nested_repo()
        rc, first, err = self.snapshot()
        self.assertEqual(rc, 0, first + err)
        (nested / "more.txt").write_bytes(b"more\n")
        rc, second, err = self.snapshot()
        self.assertEqual(rc, 0, second + err)
        self.assertIn("embedded git repositories", first)
        self.assertIn("embedded git repositories", second)
        self.assertIn("nested (", second)

    @unittest.skipUnless(os.name == "nt", "a directory junction is a Windows reparse point")
    def test_paths_behind_a_junction_are_left_out_and_reported(self):
        target = self.tmp / "outside"
        target.mkdir()
        (target / "elsewhere.txt").write_bytes(b"not part of the source\n")
        link = self.code / "linked"
        made = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, text=True
        )
        if made.returncode != 0:
            self.skipTest(f"cannot create a junction here: {made.stderr or made.stdout}")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertFalse([p for p in self.tree() if p.startswith("linked/")], self.tree())
        self.assertIn("behind a Windows junction", out)

    @unittest.skipIf(
        os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        "needs POSIX permissions that bind the current user",
    )
    def test_a_directory_that_cannot_be_read_stops_the_run_and_is_named(self):
        # git add prints a warning and exits 0 for a directory it cannot open;
        # everything under it was silently missing from the snapshot.
        locked = self.code / "locked"
        locked.mkdir()
        (locked / "secret.txt").write_bytes(b"x\n")
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o755)
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 1, out + err)
        self.assertIn("the folder locked could not be listed", err)
        self.assertIn("--exclude", err)
        # leaving it out on purpose is allowed
        rc, out, err = self.snapshot("--exclude", "locked")
        self.assertEqual(rc, 0, out + err)

    def test_rebuild_index_rereads_the_git_side_bytes(self):
        """The git-side audit: an edit invisible to the stat cache is caught.

        Dropping the vault index forces git to re-hash every file, the
        counterpart of --payload-rehash for the files git stores (an edit that
        leaves size and timestamp untouched is otherwise trusted).
        """
        target = self.code / "tracked.txt"
        target.write_bytes(b"original\n")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        # Same size, same mtime: nothing the index's stat cache compares moves.
        import os as _os
        stat = target.stat()
        target.write_bytes(b"replaced\n")
        _os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        # The audit run re-reads the bytes even though the stats agree.
        rc, out, err = self.snapshot("--rehash")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("rebuilding the vault index", out + err)
        shown = _git(self.vault, "show", "HEAD:tracked.txt").stdout
        self.assertIn("replaced", shown, "the audit caught the invisible edit")
        # And the flag is refused where it cannot apply (a run-failure exit,
        # like every other argument conflict).
        rc, out, err = self.run_tool(
            "restore", "--remote", self.remote, "--into", str(self.tmp / "nope"), "--rehash",
        )
        self.assertEqual(rc, snap.EXIT_USAGE, out + err)
        self.assertIn("--rehash does not apply to restore", out + err)

    @requires_non_ascii_names
    def test_an_exclude_typed_composed_matches_a_decomposed_name(self):
        """The comparison is NFC on both sides.

        A decomposed name in the tree against a composed pattern on the command
        line did not match, and the file entered the snapshot behind the
        user's back (REVIEW.iq3_s E3, reproduced on Linux; the same
        normalisation is what S20's embedded-walk fix needs).
        """
        composed = "caf" + chr(233) + ".txt"           # U+00E9 (precomposed)
        decomposed = "cafe" + chr(769) + ".txt"        # e + U+0301 (decomposed)
        self.assertNotEqual(composed, decomposed)
        (self.code / decomposed).write_bytes(b"nfd")
        rc, out, err = self.snapshot("--exclude", composed)
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn(composed, self.tree())
        self.assertNotIn(decomposed, self.tree())
        self.assertIn("excluded", out)

    @unittest.skipIf(
        os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        "needs POSIX permissions that bind the current user",
    )
    def test_an_unreadable_directory_inside_an_embedded_repository_stops_the_run(self):
        """git cannot warn about a directory inside a repository it refuses to
        enter, so its stderr guard is structurally blind there; the tool's own
        walk must carry the refusal (REVIEW.iq3_s E1, reproduced on Linux)."""
        nested = self.code / "vendor"
        nested.mkdir()
        _git(nested, "init", "-q", "-b", "main", ".")
        (nested / "inner.txt").write_bytes(b"inner\n")
        locked = nested / "locked"
        locked.mkdir()
        (locked / "secret.txt").write_bytes(b"x\n")
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o755)
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 1, out + err)
        self.assertIn("the folder vendor/locked could not be listed", err)
        self.assertIn("--exclude", err)

    def test_the_embedded_walks_denied_directory_feeds_the_refusal_everywhere(self):
        """The walk's onerror hook, driven directly, so Windows sees it too."""
        import tempfile as _tf

        with _tf.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "f.txt").write_bytes(b"x\n")
            unreadable: list[str] = []
            real_walk = os.walk

            def walk_that_hits_a_denied_dir(top, **kw):
                onerror = kw.get("onerror")
                if onerror is not None and str(top).removeprefix("\\\\?\\") == str(root):
                    onerror(PermissionError(13, "Permission denied", str(root / "denied")))
                return real_walk(top, **kw)

            with unittest.mock.patch.object(snap.os, "walk", side_effect=walk_that_hits_a_denied_dir):
                snap._files_of_repository(root, "vend", unreadable)
            self.assertEqual(unreadable, ["vend/denied"])    # the folder, so --exclude on it can match (gemini-S1-2)

    def test_an_unreadable_directory_warning_from_git_stops_the_run_on_every_platform(self):
        """The test above needs POSIX permissions and is skipped on Windows,
        leaving the guard unexercised there.  This feeds git's own warning."""
        real_git = snap.git

        def git_with_a_warning(git_dir, work_tree, args, **kw):
            proc = real_git(git_dir, work_tree, args, **kw)
            staging = args[:1] == ["add"] or (
                args[:1] == ["ls-files"] and "-o" in args and "-z" in args
            )
            if staging:
                return subprocess.CompletedProcess(
                    proc.args, proc.returncode, proc.stdout,
                    "warning: could not open directory 'locked/': Permission denied\n",
                )
            return proc

        with unittest.mock.patch.object(snap.gitrun, "git", git_with_a_warning):
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 1, out + err)
        self.assertIn("could not be read", err)
        self.assertIn("locked", err)

    def test_git_is_asked_for_english_messages(self):
        seen: list[dict[str, str]] = []
        real_run = snap._run

        def spy(cmd, *a, **kw):
            seen.append(dict(kw.get("env") or {}))
            return real_run(cmd, *a, **kw)

        with unittest.mock.patch.dict(os.environ, {"LC_ALL": "de_DE.UTF-8"}):
            with unittest.mock.patch.object(snap.gitrun, "_run", spy):
                self.assertEqual(self.snapshot("--dry-run")[0], 0)
        gits = [e for e in seen if "GIT_LITERAL_PATHSPECS" in e]
        self.assertTrue(gits)
        for env in gits:
            self.assertEqual(env.get("LC_MESSAGES"), "C")
            self.assertEqual(env.get("LANGUAGE"), "C")
            self.assertEqual(env.get("LC_ALL"), "C")

    @unittest.skipUnless(os.name == "nt", "a directory junction is a Windows reparse point")
    def test_a_junction_to_a_repository_outside_the_source_is_not_followed(self):
        outside = self.tmp / "elsewhere-repo"
        outside.mkdir()
        (outside / "secret.txt").write_bytes(b"not mine\n")
        _git(outside, "init", "-q", "-b", "main", ".")
        _git(outside, "config", "user.email", "o@example.com")
        _git(outside, "config", "user.name", "O")
        _git(outside, "add", "-A")
        _git(outside, "commit", "-qm", "x")
        made = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(self.code / "lib"), str(outside)],
            capture_output=True, text=True,
        )
        if made.returncode != 0:
            self.skipTest(f"cannot create a junction here: {made.stderr or made.stdout}")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertFalse([p for p in self.tree() if p.startswith("lib/")], self.tree())
        self.assertIn("behind a Windows junction", out)

    def test_a_vault_that_holds_a_gitlink_converts_on_the_next_run(self):
        """As an older version, or its ``--no-embedded-repos``, left a vault."""
        nested = self._nested_repo()
        self.assertEqual(self.snapshot()[0], 0)
        sha = _git(nested, "rev-parse", "HEAD").stdout.strip()
        _git(self.vault, "rm", "-r", "-q", "--cached", "nested")
        _git(self.vault, "update-index", "--add", "--cacheinfo", f"160000,{sha},nested")
        self.assertIn("160000", _git(self.vault, "ls-files", "-s").stdout)
        self.assertEqual(self.snapshot()[0], 0)
        self.assertIn("nested/inner.txt", self.tree())

class ByteExactnessTests(_SnapshotFixture):
    """The round trip: bytes on disk come back unchanged, filters or not."""

    def test_vault_is_configured_to_be_byte_exact(self):
        self.snapshot()
        proc = _git(self.vault, "config", "--get", "core.autocrlf")
        self.assertEqual(proc.stdout.strip(), "false")
        proc_qp = _git(self.vault, "config", "--get", "core.quotepath")
        self.assertEqual(proc_qp.stdout.strip(), "false")
        attrs = (self.vault / ".git" / "info" / "attributes").read_text(
            encoding="utf-8"
        )
        self.assertIn("* -text -filter -ident", attrs)

    def test_restore_is_byte_identical(self):
        # The blob was always correct; it was the *checkout* that converted.
        # Git for Windows ships core.autocrlf=true in its system config, so a
        # naive clone rewrites LF to CRLF and the restore stops matching the
        # original.  These bytes are the whole point of the tool.
        (self.code / "lf.txt").write_bytes(b"a\nb\nc\n")
        (self.code / "crlf.txt").write_bytes(b"a\r\nb\r\nc\r\n")
        (self.code / "bin.dat").write_bytes(bytes(range(256)))
        (self.code / "nonl.txt").write_bytes(b"no trailing newline")

        self.snapshot("--remote", str(self.remote))
        rc, _, _ = self.restore_to(self.restored)
        self.assertEqual(rc, 0)

        for name in (
            "lf.txt",
            "crlf.txt",
            "bin.dat",
            "nonl.txt",
            ".gitignore",
            ".env",
            "README.md",
        ):
            self.assertEqual(
                (self.restored / name).read_bytes(),
                (self.code / name).read_bytes(),
                f"{name} did not restore byte-for-byte",
            )
        self.assertEqual(
            (self.restored / "node_modules" / "pkg" / "a.js").read_bytes(),
            (self.code / "node_modules" / "pkg" / "a.js").read_bytes(),
            "the ignored file did not restore byte-for-byte",
        )

    def test_a_source_gitattributes_does_not_defeat_byte_exactness(self):
        # info/attributes outranks a .gitattributes in the source tree, and the
        # source's own .gitattributes still has to survive the round trip.
        (self.code / ".gitattributes").write_bytes(b"* text=auto\n")
        (self.code / "lf.txt").write_bytes(b"a\nb\n")

        self.snapshot("--remote", str(self.remote))
        self.restore_to(self.restored)

        self.assertEqual((self.restored / "lf.txt").read_bytes(), b"a\nb\n")
        self.assertEqual(
            (self.restored / ".gitattributes").read_bytes(), b"* text=auto\n"
        )

    def test_a_source_filter_cannot_corrupt_the_backup(self):
        # Git LFS is the common case.  A source `filter=lfs` attribute makes
        # `git add` store a ~130-byte pointer instead of the file, and the real
        # bytes are uploaded nowhere -- the vault has no LFS remote.  The backup
        # would look fine and be worthless, so `filter` has to be neutralised
        # alongside `text`.
        (self.code / ".gitattributes").write_bytes(b"*.dat filter=upper\n")
        (self.code / "data.dat").write_bytes(b"payload\n")

        self.snapshot("--dry-run")  # creates the vault
        # A filter that would visibly mangle the content if it ever ran.
        _git(self.vault, "config", "filter.upper.clean", "tr a-z A-Z")

        self.snapshot()

        def vault_git(*args: str) -> subprocess.CompletedProcess[str]:
            return _git(
                self.code,
                "--git-dir",
                str(self.vault / ".git"),
                "--work-tree",
                str(self.code),
                *args,
            )

        self.assertEqual(
            vault_git("cat-file", "-p", "snapshot:data.dat").stdout, "payload\n"
        )
        self.assertIn(
            "filter: unset", vault_git("check-attr", "filter", "--", "data.dat").stdout
        )

    def test_a_source_working_tree_encoding_cannot_corrupt_the_backup(self):
        # `working-tree-encoding` re-encodes on add and on checkout, so the
        # stored blob was UTF-8 while the file on disk was UTF-16: the snapshot
        # looked fine and the restore failed byte verification.  The pin must
        # unset it too, in a fresh vault and in one pinned by an older version.
        (self.code / ".gitattributes").write_bytes(b"*.txt working-tree-encoding=UTF-16LE\n")
        utf16 = "héllo\n".encode("utf-16-le")
        (self.code / "u.txt").write_bytes(utf16)

        for older_pin in (None, b"* -text -filter -ident\n"):
            if older_pin is not None:
                (self.vault / ".git" / "info" / "attributes").write_bytes(older_pin)
                utf16 += "x".encode("utf-16-le")
                (self.code / "u.txt").write_bytes(utf16)
            rc, out, err = self.snapshot("--remote", str(self.remote))
            self.assertEqual(rc, 0, out + err)
            stored = subprocess.run(
                ["git", "--git-dir", str(self.vault / ".git"), "cat-file", "blob", "snapshot:u.txt"],
                check=True, capture_output=True,
            ).stdout
            self.assertEqual(stored, utf16, f"re-encoded under pin {older_pin!r}")

        self.restore_to(self.restored)
        self.assertEqual((self.restored / "u.txt").read_bytes(), utf16)

    def test_a_vault_written_by_an_older_version_is_upgraded(self):
        # Vaults created before the -filter fix carry only "* -text".  The
        # marker check must notice and append, and appending is safe because a
        # later line overrides an earlier one within an attributes file.
        self.snapshot("--dry-run")
        attributes = self.vault / ".git" / "info" / "attributes"
        attributes.write_bytes(b"* -text\n")

        _git(self.vault, "config", "filter.upper.clean", "tr a-z A-Z")
        (self.code / ".gitattributes").write_bytes(b"*.dat filter=upper\n")
        (self.code / "data.dat").write_bytes(b"payload\n")

        self.snapshot()

        self.assertIn(
            "* -text -filter -ident", attributes.read_text(encoding="utf-8")
        )
        stored = _git(
            self.code,
            "--git-dir",
            str(self.vault / ".git"),
            "--work-tree",
            str(self.code),
            "cat-file",
            "-p",
            "snapshot:data.dat",
        ).stdout
        self.assertEqual(stored, "payload\n")

    def test_restore_can_roll_back_to_an_older_snapshot(self):
        (self.code / "lf.txt").write_bytes(b"original\n")
        self.snapshot("--remote", str(self.remote))
        (self.code / "lf.txt").write_bytes(b"changed\n")
        self.snapshot("--remote", str(self.remote))

        rc, _, _ = self.restore_to(self.restored, "--ref", "snapshot~1")
        self.assertEqual(rc, 0)
        self.assertEqual((self.restored / "lf.txt").read_bytes(), b"original\n")

    def test_restore_requires_a_remote_and_a_destination(self):
        with unittest.mock.patch.object(snap.run_settings, "remote_of_the_vault_here", return_value=None):          # whatever lies beside the folder the tests run in
            rc, _, err = self.run_tool("restore", "--into", self.restored)
        self.assertEqual(rc, snap.EXIT_USAGE)      # a wrong command line, not a failed run (fable-E3)
        self.assertIn("restore requires --remote", err)

        rc, _, err = self.run_tool("restore", "--remote", self.remote)
        self.assertEqual(rc, snap.EXIT_USAGE)
        self.assertIn("restore requires --into", err)

    def test_restore_refuses_a_non_empty_destination(self):
        self.snapshot("--remote", str(self.remote))
        self.restored.mkdir(parents=True)
        (self.restored / "keep.txt").write_bytes(b"mine\n")

        rc, _, err = self.restore_to(self.restored)
        self.assertEqual(rc, 1)
        self.assertIn("not empty", err)
        # and it must not have touched what was already there
        self.assertEqual((self.restored / "keep.txt").read_bytes(), b"mine\n")

class MultiMachineTests(_SnapshotFixture):
    """One shared vault, several machines: a linear chain, or a loud refusal.

    Split from :class:`PushRaceTests` on purpose.  The parallel runner schedules
    one unit of work per class, so six end-to-end snapshots in one class is
    ~110 s that cannot overlap with anything -- and it was setting the module's
    wall time on its own.  Two classes of comparable weight overlap instead.
    """

    def test_a_second_machine_appends_to_a_shared_remote(self):
        # The bug this guards: a second machine built on its own unrelated
        # genesis, the helper rejected the push as non-fast-forward, and the
        # rejection never moved its branch back -- so it was rejected forever.
        self.snapshot("--remote", str(self.remote))
        a_tip = _git(self.remote, "rev-parse", BRANCH).stdout.strip()

        code_b, vault_b = self._second_machine()
        (code_b / "b-only.txt").write_bytes(b"from b\n")
        rc, out, err = self.run_tool(
            "--source", code_b, "--vault", vault_b, "--remote", str(self.remote)
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("push complete", out)

        # one linear chain holding both machines' snapshots
        self.assertEqual(
            _git(self.remote, "rev-list", "--count", BRANCH).stdout.strip(), "2"
        )
        tip = _git(self.remote, "rev-parse", BRANCH).stdout.strip()
        self.assertEqual(_git(self.remote, "rev-parse", f"{tip}^").stdout.strip(), a_tip)
        self.assertIn(
            "b-only.txt",
            _git(self.remote, "ls-tree", "-r", "--name-only", BRANCH).stdout,
        )

    def test_a_machine_that_is_behind_fast_forwards_first(self):
        self.snapshot("--remote", str(self.remote))
        # machine B starts from the shared chain rather than its own genesis: a
        # fresh clone of the remote is exactly what a second machine's vault
        # looks like.  It must NOT be self.vault -- that already holds machine
        # A's repository, so the clone would fail (and _git does not check
        # return codes): "machine B" was secretly machine A, and the reconcile
        # path this test exists for never ran.
        vault_b = self.tmp / "vault-b"
        proc = _git(self.tmp, "clone", "-q", "-b", BRANCH, str(self.remote), str(vault_b))
        self.assertEqual(proc.returncode, 0, proc.stderr)

        # machine A moves the chain on
        (self.code / "a2.txt").write_bytes(b"a2\n")
        self.snapshot("--remote", str(self.remote))
        a_tip = _git(self.remote, "rev-parse", BRANCH).stdout.strip()

        # machine B snapshots: it must extend A's newest commit, not its stale one
        (self.code / "b.txt").write_bytes(b"b\n")
        rc, out, _ = self.run_tool(
            "--source", self.code, "--vault", vault_b, "--remote", str(self.remote)
        )
        self.assertEqual(rc, 0)
        self.assertIn(a_tip[:12], out)
        # B's stale vault fast-forwarded to A's tip before building on it --
        # both locally and on the remote, B's commit's parent is A's tip.
        self.assertEqual(
            _git(vault_b, "rev-parse", f"{BRANCH}^").stdout.strip(), a_tip
        )
        self.assertEqual(
            _git(self.remote, "rev-parse", f"{BRANCH}^").stdout.strip(), a_tip
        )

    def test_unrelated_vaults_are_refused_without_changing_anything(self):
        self.snapshot("--remote", str(self.remote))

        code_b, vault_b = self._second_machine()
        # B's tree must differ from A's: two commits of the *same* tree, made
        # with the same identity inside the same wall-clock second (the
        # default message's timestamp has one-second granularity), are the
        # same commit object -- and then the vaults are legitimately not
        # divergent, so the refusal this test exists for cannot happen.
        (code_b / "b-only.txt").write_bytes(b"from b\n")
        # B snapshots while offline, so it never sees the remote's commit
        self.run_tool("--source", code_b, "--vault", vault_b)
        b_before = _git(vault_b, "rev-parse", BRANCH).stdout.strip()

        rc, _, err = self.run_tool(
            "--source", code_b, "--vault", vault_b, "--remote", str(self.remote)
        )
        self.assertEqual(rc, 1)
        self.assertIn("share no snapshot at all", err)
        # refusing is the whole point: nothing moved on either side
        self.assertEqual(_git(vault_b, "rev-parse", BRANCH).stdout.strip(), b_before)
        self.assertEqual(
            _git(self.remote, "rev-list", "--count", BRANCH).stdout.strip(), "1"
        )

    def test_snapshots_on_both_sides_keep_this_machines_on_a_branch_of_their_own(self):
        self.snapshot("--remote", str(self.remote))
        vault_b = self.tmp / "vault-b"
        proc = _git(self.tmp, "clone", "-q", "-b", BRANCH, str(self.remote), str(vault_b))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        (self.code / "b-offline.txt").write_bytes(b"b\n")
        rc, out, err = self.run_tool("--source", self.code, "--vault", vault_b)
        self.assertEqual(rc, 0, out + err)
        offline = _git(vault_b, "rev-parse", BRANCH).stdout.strip()
        (self.code / "a2.txt").write_bytes(b"a2\n")
        self.snapshot("--remote", str(self.remote))
        a_tip = _git(self.remote, "rev-parse", BRANCH).stdout.strip()

        rc, out, err = self.run_tool("--source", self.code, "--vault", vault_b, "--remote", str(self.remote),
                                     "--dry-run")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("would be kept in the vault as branch", out)
        self.assertEqual(_git(vault_b, "rev-parse", BRANCH).stdout.strip(), offline)

        (self.code / "b-again.txt").write_bytes(b"again\n")
        rc, out, err = self.run_tool("--source", self.code, "--vault", vault_b, "--remote", str(self.remote))
        self.assertEqual(rc, 0, out + err)
        kept = f"{BRANCH}-kept-{offline[:12]}"
        self.assertIn(f"are kept in the vault as branch '{kept}'", out)
        self.assertIn(f"are on branch '{kept}'", out + err)
        self.assertEqual(_git(self.remote, "rev-parse", kept).stdout.strip(), offline, "the run pushes what it set aside")
        self.assertEqual(_git(vault_b, "rev-parse", kept).stdout.strip(), offline)
        self.assertEqual(_git(self.remote, "rev-parse", f"{BRANCH}^").stdout.strip(), a_tip)


class ForeignChainTests(_SnapshotFixture):
    """A new vault continues whatever chain the remote has; it must say so, and
    say louder when the source does not look like the tree that wrote it."""

    def _populate(self, root: pathlib.Path, prefix: str, count: int = 8) -> None:
        for i in range(count):
            (root / f"{prefix}-{i}.txt").write_bytes(f"{prefix} {i}\n".encode())

    def test_the_same_tree_on_another_machine_joins_with_a_note(self):
        self._populate(self.code, "proj")
        self.assertEqual(self.snapshot("--remote", str(self.remote))[0], 0)
        code_b, vault_b = self._second_machine()
        rc, out, err = self.run_tool(
            "--source", code_b, "--vault", vault_b, "--remote", str(self.remote)
        )
        self.assertEqual(rc, 0, out + err)
        self.assertIn("Note: this vault is new, so it continues the snapshot chain", out)
        self.assertNotIn("does not look like the same tree", out)

    def test_a_different_project_on_the_same_remote_is_warned_about(self):
        """Reproduced: project B with a fresh vault and project A's --remote was
        chained onto A's history with no word about it, and the chain's newest
        tree was B's."""
        self._populate(self.code, "proj")
        self.assertEqual(self.snapshot("--remote", str(self.remote))[0], 0)
        other = self.tmp / "other-project"
        other.mkdir()
        self._populate(other, "elsewhere")
        _git(other, "init", "-q", "-b", "main", ".")
        # The vault takes its committer identity from the source repository; a
        # CI runner has no global one (the fixture sets it for self.code too).
        _git(other, "config", "user.email", "dev@example.com")
        _git(other, "config", "user.name", "Dev")
        rc, out, err = self.run_tool(
            "--source", other, "--vault", self.tmp / "vault-other", "--remote", str(self.remote)
        )
        self.assertEqual(rc, 0, out + err)
        self.assertIn("Warning: this vault is new, so it will continue the snapshot chain", out)
        self.assertIn("does not look like the same tree", out)
        self.assertIn("another --remote or --branch", out)

    def test_the_first_snapshot_to_an_empty_remote_says_nothing_about_a_chain(self):
        self._populate(self.code, "proj")
        rc, out, err = self.snapshot("--remote", str(self.remote))
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("continue the snapshot chain", out)
        self.assertNotIn("continues the snapshot chain", out)


class PushRaceTests(_SnapshotFixture):
    """A push that fails -- refused outright, or losing a race -- recovers."""

    def test_a_rejected_push_rolls_the_local_branch_back(self):
        # A push the remote refuses must not leave the vault claiming a snapshot
        # the remote never took -- that divergence is otherwise permanent,
        # because the next run builds on the advanced branch and is refused
        # again.
        hook = self.remote / "hooks" / "pre-receive"
        hook.write_bytes(b"#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)

        rc, _, err = self.snapshot("--remote", self.remote.as_uri())
        self.assertEqual(rc, 1)
        self.assertIn("rolled back", err)

        proc = _git(self.vault, "rev-parse", "-q", "--verify", f"refs/heads/{BRANCH}")
        self.assertNotEqual(proc.returncode, 0)

    def test_a_refused_push_says_so_once_and_does_not_blame_a_race(self):
        """Round 11, Opus O4: every failure said "it moved during the retry", and the helper's refusal was printed twice."""
        hook = self.remote / "hooks" / "pre-receive"
        hook.write_bytes(b"#!/bin/sh\necho refused-by-the-hook-4711 >&2\nexit 1\n")
        hook.chmod(0o755)

        rc, _, err = self.snapshot("--remote", self.remote.as_uri())
        self.assertEqual(rc, 1)
        self.assertEqual(err.count("refused-by-the-hook-4711"), 1, err)
        self.assertIn("did not take it", err)
        self.assertNotIn("moved during the retry", err)

    def test_a_push_the_remote_moved_under_is_not_called_unchanged_when_a_local_step_then_fails(self):
        """Round 12, P3-6: another snapshot landed, then git could not compare the two tips; the closing words said "the remote was not changed"."""
        self.snapshot("--remote", str(self.remote))
        r = _git(self.remote, "rev-parse", BRANCH).stdout.strip()
        _git(self.tmp, "clone", "-q", "-b", BRANCH, str(self.remote), str(self.vault))
        (self.code / "b.txt").write_bytes(b"b\n")
        _git(self.remote, "config", "user.name", "Other")
        _git(self.remote, "config", "user.email", "other@example.com")
        real_git = snap.git
        state = {"raced": False}

        def racing_git(git_dir, work_tree, args, **kwargs):
            if args and args[0] == "push" and not state["raced"]:
                state["raced"] = True
                tree = _git(self.remote, "rev-parse", f"{r}^{{tree}}").stdout.strip()
                rival = _git(self.remote, "commit-tree", tree, "-p", r, "-m", "rival").stdout.strip()
                _git(self.remote, "update-ref", f"refs/heads/{BRANCH}", rival)
            return real_git(git_dir, work_tree, args, **kwargs)

        with unittest.mock.patch.object(snap.gitrun, "git", racing_git), \
                unittest.mock.patch.object(snap.branches, "is_ancestor", side_effect=snap.SnapshotError("git could not compare")):
            rc, _, err = self.snapshot("--remote", str(self.remote))
        self.assertEqual(rc, 1, err)
        self.assertNotIn("was not changed", err)
        self.assertIn("may be ahead or on another line", err)

    def test_a_branch_deleted_on_the_remote_is_recreated_with_a_warning(self):
        """Opus round 1 (limit k): a scheduled job must not bring back a branch someone deleted without saying so."""
        rc, _, err = self.snapshot("--remote", str(self.remote))
        self.assertEqual(rc, 0, err)
        self.assertNotIn("no longer has it", err)
        _git(self.remote, "update-ref", "-d", f"refs/heads/{BRANCH}")
        (self.code / "b.txt").write_bytes(b"b\n")
        rc, _, err = self.snapshot("--remote", str(self.remote))
        self.assertEqual(rc, 0, err)
        self.assertIn("the remote no longer has it", err)

    def test_a_push_that_loses_a_race_is_reparented_and_retried(self):
        # Two machines can land between this run's fetch and its push.  The
        # loser's commit is rejected as non-fast-forward; because a snapshot is
        # just a tree it is re-committed on the new tip and pushed again, so the
        # chain stays linear and nothing is lost.
        self.snapshot("--remote", str(self.remote))
        r = _git(self.remote, "rev-parse", BRANCH).stdout.strip()

        _git(self.tmp, "clone", "-q", "-b", BRANCH, str(self.remote), str(self.vault))
        (self.code / "b.txt").write_bytes(b"b\n")

        _git(self.remote, "config", "user.name", "Other")
        _git(self.remote, "config", "user.email", "other@example.com")
        real_git = snap.git
        state = {"raced": False}

        def racing_git(git_dir, work_tree, args, **kwargs):
            # just before the push, another machine lands a commit on the remote
            if args and args[0] == "push" and not state["raced"]:
                state["raced"] = True
                tree = _git(self.remote, "rev-parse", f"{r}^{{tree}}").stdout.strip()
                rival = _git(
                    self.remote, "commit-tree", tree, "-p", r, "-m", "rival"
                ).stdout.strip()
                _git(self.remote, "update-ref", f"refs/heads/{BRANCH}", rival)
            return real_git(git_dir, work_tree, args, **kwargs)

        with unittest.mock.patch.object(snap.gitrun, "git", racing_git):
            rc, out, err = self.snapshot("--remote", str(self.remote))
        self.assertEqual(rc, 0, err)
        self.assertIn("re-parenting the snapshot and retrying", out)
        self.assertIn(f"{snap.payload_guards.TOOL_TRAILER}: ", _git(self.remote, "log", "-1", "--format=%B", BRANCH).stdout, "the new commit names the tool like every other (W582)")

        self.assertEqual(
            _git(self.remote, "rev-list", "--count", BRANCH).stdout.strip(), "3"
        )
        # the retried snapshot sits on top of the rival's commit, not beside it
        rival = _git(self.remote, "rev-parse", f"{BRANCH}^").stdout.strip()
        self.assertEqual(_git(self.remote, "rev-parse", f"{rival}^").stdout.strip(), r)

    def test_offline_snapshots_survive_a_push_that_fails_once(self):
        """fable-E1 (review dfd2269): with snapshots taken under ``--no-push`` the remote is
        *behind* the vault, not moved.  One failed push made the retry read "the tip differs
        from my base" as "the remote moved" and re-parent the new tree on the older remote
        tip: the offline snapshots left both the vault chain and the remote, and the run
        printed "push complete" and exited 0."""
        self.snapshot("--remote", str(self.remote))
        remote_tip = _git(self.remote, "rev-parse", BRANCH).stdout.strip()
        (self.code / "offline.txt").write_bytes(b"taken offline\n")
        self.snapshot("--no-push")
        offline_tip = _git(self.vault, "rev-parse", BRANCH).stdout.strip()
        self.assertNotEqual(offline_tip, remote_tip)

        (self.code / "again.txt").write_bytes(b"third\n")
        real_git = snap.git
        state = {"failed": False}

        def push_that_fails_once(git_dir, work_tree, args, **kwargs):
            if args and args[0] == "push" and not state["failed"]:
                state["failed"] = True
                return subprocess.CompletedProcess(args, 1, "", "error: transient failure\n")
            return real_git(git_dir, work_tree, args, **kwargs)

        with unittest.mock.patch.object(snap.gitrun, "git", push_that_fails_once):
            rc, out, err = self.snapshot("--remote", str(self.remote))

        self.assertEqual(rc, 1, out + err)
        self.assertNotIn("re-parenting", out)
        self.assertIn("rolled back", err)
        # the offline snapshot is still the vault's tip, and the remote was not touched
        self.assertEqual(_git(self.vault, "rev-parse", BRANCH).stdout.strip(), offline_tip)
        self.assertEqual(_git(self.remote, "rev-parse", BRANCH).stdout.strip(), remote_tip)

    def test_a_push_that_landed_but_reported_failure_is_not_pushed_again_on_top_of_itself(self):
        """Review c305b0a fable-S3-5: the answer was lost, the remote tip was this run's own commit,
        and the retry re-parented a second commit with the same tree on it."""
        self.snapshot("--remote", str(self.remote))
        (self.code / "late.txt").write_bytes(b"new\n")
        real_git = snap.git
        state = {"failed": False}

        def push_that_lands_then_fails(git_dir, work_tree, args, **kwargs):
            proc = real_git(git_dir, work_tree, args, **kwargs)
            if args and args[0] == "push" and not state["failed"]:
                state["failed"] = True
                return subprocess.CompletedProcess(args, 1, "", "error: connection lost\n")
            return proc

        with unittest.mock.patch.object(snap.gitrun, "git", push_that_lands_then_fails):
            rc, out, err = self.snapshot("--remote", str(self.remote))
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("re-parenting", out)
        tip = _git(self.remote, "rev-parse", BRANCH).stdout.strip()
        self.assertEqual(tip, _git(self.vault, "rev-parse", BRANCH).stdout.strip())
        trees = _git(self.remote, "log", "--format=%T", BRANCH).stdout.split()
        self.assertEqual(len(trees), len(set(trees)), "a snapshot was recorded twice")

    def test_a_fetch_failure_during_the_retry_still_rolls_back(self):
        # The rollback is the invariant that makes a re-run the correct remedy,
        # so it must survive a failure in the retry itself: the push is
        # rejected, the tool re-fetches the tip to look for a race, and that
        # fetch dies (a network blip is exactly when this happens).  The
        # branch used to stay advanced at the rejected commit, which read as
        # permanent divergence on the next run.
        hook = self.remote / "hooks" / "pre-receive"
        hook.write_bytes(b"#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)

        real_fetch = snap.fetch_remote_tip
        calls = {"n": 0}

        def fetch_that_dies_on_retry(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return real_fetch(*args, **kwargs)  # main()'s reconcile fetch
            raise snap.SnapshotError("network down")

        with unittest.mock.patch.object(
            snap.branches, "fetch_remote_tip", side_effect=fetch_that_dies_on_retry
        ):
            rc, _, err = self.snapshot("--remote", self.remote.as_uri())

        self.assertEqual(calls["n"], 2)
        self.assertEqual(rc, 1)
        self.assertIn("could not re-check the remote tip", err)
        self.assertIn("rolled back", err)
        proc = _git(self.vault, "rev-parse", "-q", "--verify", f"refs/heads/{BRANCH}")
        self.assertNotEqual(proc.returncode, 0)

    def test_a_failure_while_re_parenting_is_an_error_and_still_rolls_back(self):
        """Round 12, P1-11: the retry's failure opened with no level word; and a failure after the remote moved still rolls the local branch back."""
        hook = self.remote / "hooks" / "pre-receive"
        hook.write_bytes(b"#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        real_fetch = snap.fetch_remote_tip
        calls = {"n": 0}

        def a_remote_that_moved(*args, **kwargs):
            calls["n"] += 1
            return real_fetch(*args, **kwargs) if calls["n"] == 1 else "a" * 40

        real_commit_tree, made = snap.branches.commit_tree, {"n": 0}

        def commit_tree_that_dies(*args, **kwargs):          # the first call is the snapshot's own commit; the second is the re-parenting
            made["n"] += 1
            if made["n"] == 1:
                return real_commit_tree(*args, **kwargs)
            raise snap.SnapshotError("no room for a commit")

        with unittest.mock.patch.object(snap.branches, "fetch_remote_tip", side_effect=a_remote_that_moved), \
                unittest.mock.patch.object(snap.branches, "commit_tree", side_effect=commit_tree_that_dies), \
                unittest.mock.patch.object(snap.branches, "is_ancestor", return_value=True):
            rc, _, err = self.snapshot("--remote", self.remote.as_uri())
        self.assertEqual(rc, 1)
        self.assertIn("Error: the push retry failed (no room for a commit); rolling the local branch back", err)
        self.assertIn("rolled back", err)


class CommitterIdentityTests(_SnapshotFixture):
    """Who commits in the vault: the source's identity, never an inherited lie."""

    def test_identity_is_inherited_from_the_source_repo(self):
        empty = self.tmp / "no-global-config"
        empty.write_text("", encoding="utf-8")
        with unittest.mock.patch.dict(
            os.environ, {"GIT_CONFIG_GLOBAL": str(empty)}
        ):
            rc, _, _ = self.snapshot()
        self.assertEqual(rc, 0)
        proc = _git(self.vault, "config", "--local", "--get", "user.email")
        self.assertEqual(proc.stdout.strip(), "dev@example.com")

    def test_missing_identity_everywhere_is_a_clear_error(self):
        empty = self.tmp / "no-global-config"
        empty.write_text("", encoding="utf-8")
        _git(self.code, "config", "--local", "--unset", "user.email")
        _git(self.code, "config", "--local", "--unset", "user.name")
        with unittest.mock.patch.dict(
            os.environ, {"GIT_CONFIG_GLOBAL": str(empty)}
        ):
            rc, _, err = self.snapshot("--dry-run")
        self.assertEqual(rc, 1)
        self.assertIn("no git identity is configured", err)

    def test_a_fresh_dry_run_needs_no_identity_at_all(self):
        """A preview must work on a machine with no git identity anywhere.

        CI runners have none: the dry run writes nothing, so it cannot
        inherit-and-pin identity either, and building the
        preview commit used to die in commit-tree with "empty ident name".
        The preview stops at the tree, which answers everything it prints.
        """
        empty = self.tmp / "no-global"
        empty.write_text("", encoding="utf-8")
        with unittest.mock.patch.dict(
            os.environ,
            {"GIT_CONFIG_GLOBAL": str(empty), "GIT_CONFIG_SYSTEM": str(empty)},
        ):
            rc, out, err = self.snapshot("--dry-run")
        self.assertEqual(rc, 0, err)
        self.assertIn("dry run", out)

    def _global_config(self, name: str, email: str) -> pathlib.Path:
        path = self.tmp / "global-config"
        path.write_text(
            f"[user]\n\tname = {name}\n\temail = {email}\n", encoding="utf-8"
        )
        return path

    def test_the_source_identity_wins_over_a_global_one(self):
        # The bug this guards: `git config --get` reads through to the global
        # file, so the old check "does the vault have an identity?" was answered
        # *yes* by the global one, the source repo was never consulted, and the
        # vault committed under the global identity instead.  The inheritance
        # test above only passed because it cleared the global config -- a green
        # check for the wrong reason.
        global_cfg = self._global_config("Global Person", "global@example.com")
        with unittest.mock.patch.dict(
            os.environ, {"GIT_CONFIG_GLOBAL": str(global_cfg)}
        ):
            rc, _, _ = self.snapshot()
        self.assertEqual(rc, 0)
        self.assertEqual(
            _git(self.vault, "config", "--local", "--get", "user.email").stdout.strip(),
            "dev@example.com",
        )
        self.assertEqual(
            _git(self.vault, "config", "--local", "--get", "user.name").stdout.strip(),
            "Dev",
        )

    def test_a_global_identity_is_accepted_when_the_source_has_none(self):
        _git(self.code, "config", "--local", "--unset", "user.email")
        _git(self.code, "config", "--local", "--unset", "user.name")
        global_cfg = self._global_config("Global Person", "global@example.com")
        with unittest.mock.patch.dict(
            os.environ, {"GIT_CONFIG_GLOBAL": str(global_cfg)}
        ):
            rc, _, err = self.snapshot()
        self.assertEqual(rc, 0, err)
        # Nothing is copied into the vault: git resolves the global one itself.
        proc = _git(self.vault, "config", "--local", "--get", "user.email")
        self.assertNotEqual(proc.returncode, 0)

    def test_the_default_message_names_the_machine(self):
        # A shared vault is one chain of snapshots from several machines, and the
        # commit author is the same person on all of them -- so the message is
        # the only thing that makes `git log` readable across machines.
        self.snapshot()
        subject = _git(self.vault, "log", "-1", "--format=%s", BRANCH).stdout.strip()
        self.assertTrue(subject.startswith("snapshot "), subject)
        self.assertIn(socket.gethostname(), subject)

class ExcludeDepthTests(_SnapshotFixture):
    """The exclude matcher is not root-anchored -- monorepos depend on it."""

    def test_a_bare_exclude_name_matches_at_any_depth(self):
        # A `git rm` pathspec is anchored at the tree root, so this used to drop
        # the top-level `node_modules/` and silently keep the nested ones --
        # which is exactly the layout a monorepo has.
        (self.code / "packages" / "api" / "node_modules").mkdir(parents=True)
        (self.code / "packages" / "api" / "node_modules" / "b.js").write_bytes(b"y\n")
        (self.code / "packages" / "web" / "dist").mkdir(parents=True)
        (self.code / "packages" / "web" / "dist" / "c.js").write_bytes(b"z\n")
        (self.code / "packages" / "web" / "keep.js").write_bytes(b"k\n")

        rc, _, err = self.snapshot(
            "--exclude", "node_modules", "--exclude", "dist"
        )
        self.assertEqual(rc, 0, err)
        tree = self.tree()
        for gone in (
            "node_modules/pkg/a.js",
            "packages/api/node_modules/b.js",
            "dist/bundle.js",
            "packages/web/dist/c.js",
        ):
            with self.subTest(path=gone):
                self.assertNotIn(gone, tree)
        self.assertIn("packages/web/keep.js", tree)

    def test_a_wildcard_exclude_ignores_case_on_every_platform(self):
        """gemini-4-hydrogen-E3: ``fnmatch`` folds case on Windows only, so ``*.pyc`` kept
        ``FOO.PYC`` on Linux and macOS while the docstring promises one set everywhere."""
        self.assertTrue(snap.exclude_matches("FOO.PYC", "*.pyc"))
        self.assertTrue(snap.exclude_matches("A/B/foo.txt", "a/*"))
        self.assertTrue(snap.exclude_matches("Build/OUT/x.O", "build/*/*.o"))
        self.assertFalse(snap.exclude_matches("foo.pyd", "*.pyc"))

    def test_a_wildcard_exclude_matches_at_any_depth(self):
        (self.code / "src" / "deep").mkdir(parents=True)
        (self.code / "src" / "deep" / "cached.pyc").write_bytes(b"p\n")
        rc, _, err = self.snapshot("--exclude", "*.pyc")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("src/deep/cached.pyc", self.tree())

    def test_the_excluded_count_is_reported(self):
        rc, out, err = self.snapshot("--exclude", "node_modules")
        self.assertEqual(rc, 0, err)
        self.assertIn("excluded: 1 path(s)", out)

class ExcludeBeforeStagingTests(_SnapshotFixture):
    """B2 — an excluded path must never be read, hashed or written.

    ``git add -A -f .`` stages the whole tree and only then drops the excluded
    entries from the index, so the excluded bytes were read, compressed and left
    in the vault's object store as an unreferenced loose object -- on every run,
    because the excluded paths never reach the index and so the stat cache never
    helps.  Staging is now filtered before git sees the paths.
    """

    def _blob_of(self, path: pathlib.Path) -> str:
        return _git(
            self.vault, "hash-object", "--no-filters", str(path)
        ).stdout.strip()

    def test_an_excluded_file_never_reaches_the_object_store(self):
        rc, _, err = self.snapshot("--exclude", ".env")
        self.assertEqual(rc, 0, err)
        self.assertNotIn(".env", self.tree())

        blob = self._blob_of(self.code / ".env")
        self.assertNotEqual(blob, "", "could not hash the fixture's .env")
        self.assertNotEqual(
            _git(self.vault, "cat-file", "-e", blob).returncode,
            0,
            "the excluded file's content was written into the vault's object "
            "store, so the exclusion happened after staging",
        )

    def test_a_glob_shaped_name_does_not_stage_its_neighbours(self):
        """N4 -- a kept name must be staged as itself, never as a pattern.

        ``a[b].txt`` is a valid pathspec *glob*: it matches ``ab.txt`` as well as
        itself.  Handing the surviving paths to git as patterns therefore stages
        files the exclude pre-filter had already decided against -- and the
        safety net only removes them from the *index* afterwards, once their
        bytes have been read, hashed and written into the object store, which is
        the whole of B2.  ``GIT_LITERAL_PATHSPECS=1`` in the tool's git
        environment is what stops the expansion.
        """
        (self.code / "a[b].txt").write_bytes(b"kept\n")
        (self.code / "ab.txt").write_bytes(b"excluded\n")

        rc, _, err = self.snapshot("--exclude", "ab.txt")
        self.assertEqual(rc, 0, err)
        self.assertIn("a[b].txt", self.tree())
        self.assertNotIn("ab.txt", self.tree())

        blob = self._blob_of(self.code / "ab.txt")
        self.assertNotEqual(blob, "", "could not hash the fixture's ab.txt")
        self.assertNotEqual(
            _git(self.vault, "cat-file", "-e", blob).returncode,
            0,
            "the pathspec `a[b].txt` also matched `ab.txt`, so the excluded "
            "file was staged and hashed before the net dropped it",
        )

    @unittest.skipIf(os.name == "nt", "* and ? cannot exist in a Windows file name")
    def test_glob_shaped_names_do_not_stage_their_neighbours(self):
        """The literal-pathspec guard exercised with the other glob shapes.

        S19: the guard was proven with one bracketed name; `*` and `?` in a
        file name are the same hazard (git would expand them across the
        directory) and need a POSIX volume to exist at all.
        """
        (self.code / "a*b.txt").write_bytes(b"star kept\n")
        (self.code / "axb.txt").write_bytes(b"star neighbour\n")
        (self.code / "a?b.txt").write_bytes(b"query kept\n")
        (self.code / "aqb.txt").write_bytes(b"query neighbour\n")

        rc, _, err = self.snapshot("--exclude", "axb.txt", "--exclude", "aqb.txt")
        self.assertEqual(rc, 0, err)
        tree = self.tree()
        self.assertIn("a*b.txt", tree)
        self.assertIn("a?b.txt", tree)
        self.assertNotIn("axb.txt", tree)
        self.assertNotIn("aqb.txt", tree)

    def test_a_deleted_file_leaves_the_snapshot(self):
        """A pathspec add stages no deletion, so the stale entry must be dropped.

        Regression: switching staging to ``--pathspec-from-file`` would leave a
        file deleted from the source sitting in the snapshot for ever, because
        nothing in the pathspec names it and the index persists between runs.
        """
        self.assertEqual(self.snapshot("--exclude", "node_modules")[0], 0)
        self.assertIn("dist/bundle.js", self.tree())

        (self.code / "dist" / "bundle.js").unlink()
        rc, _, err = self.snapshot("--exclude", "node_modules")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("dist/bundle.js", self.tree())

    def test_a_file_that_becomes_excluded_leaves_the_snapshot(self):
        """An exclude added later must also drop what a previous run recorded."""
        self.assertEqual(self.snapshot("--exclude", "node_modules")[0], 0)
        self.assertIn("dist/bundle.js", self.tree())

        rc, _, err = self.snapshot("--exclude", "node_modules", "--exclude", "dist")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("dist/bundle.js", self.tree())

    def test_ignored_files_are_still_captured_without_excludes(self):
        """The enumeration must not quietly acquire `.gitignore` semantics.

        ``ls-files -o`` *with* ``--exclude-standard`` would drop exactly the
        ignored files ``-f`` exists to force in -- a silent, one-way data loss.
        """
        rc, _, err = self.snapshot()
        self.assertEqual(rc, 0, err)
        tree = self.tree()
        self.assertIn(".env", tree)
        self.assertIn("app.log", tree)
        self.assertIn("node_modules/pkg/a.js", tree)


class CodeRemoteRefusalTests(_SnapshotFixture):
    """A whole-tree backup must never land where the source repository pushes."""

    def test_a_restored_folder_is_told_how_to_go_on_and_not_to_lift_the_guard(self):
        # Review r54 F5: the refusal spoke of "the source repository's remote" and offered --allow-shared-remote.
        rc, _, err = self.snapshot("--remote", self.remote)
        self.assertEqual(rc, 0, err)
        into = self.tmp / "restored"
        rc, out, err = self.run_tool("restore", "--remote", self.remote, "--into", into)
        self.assertEqual(rc, 0, out + err)
        # The restored folder has no identity of its own, and a CI runner has no global one.
        config = self.tmp / "gitconfig"
        config.write_text("[user]\n\tname = t\n\temail = t@t.invalid\n", encoding="utf-8", newline="\n")
        patcher = unittest.mock.patch.dict(os.environ, GIT_CONFIG_GLOBAL=str(config))
        patcher.start()
        self.addCleanup(patcher.stop)
        again = ("--source", into, "--vault", self.tmp / "vault-after", "--remote", self.remote)
        rc, _, err = self.run_tool(*again)
        self.assertEqual(rc, 1)
        self.assertIn("is a restored snapshot", err)
        self.assertNotIn("--allow-shared-remote", err)
        (into / ".git").rename(self.tmp / "restored-git")          # what the message says to do
        (into / "after.txt").write_text("edited after the restore\n", encoding="utf-8")
        rc, out, err = self.run_tool(*again)
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(_git(self.remote, "rev-list", "--count", "snapshot").stdout.strip(), "2")

    def test_pushing_the_vault_to_a_code_remote_is_refused(self):
        # A separate *local* repository keeps the snapshot out of the code
        # repository's object database -- but not off the code remote's server.
        _git(self.code, "remote", "add", "origin", str(self.remote))
        rc, _, err = self.snapshot("--remote", self.remote)
        self.assertEqual(rc, 1)
        self.assertIn("the same place", err)
        self.assertIn("a different library", err)

    def test_housekeeping_and_status_push_nothing_so_a_remembered_remote_never_stops_them(self):
        # fable-S4-6: the vault remembered a remote the source has since added as its own, or a code remote that
        # went away.  Neither pushes, so refusing them was a dead end.
        self.snapshot("--remote", self.remote)
        _git(self.code, "remote", "add", "origin", str(self.remote))
        for mode in ("maintain", "status"):
            with self.subTest(mode=mode):
                rc, out, err = self.run_tool(mode, "--source", self.code, "--vault", self.vault)
                self.assertEqual(rc, 0, out + err)
        rc, _, err = self.snapshot()                          # a snapshot run that pushes still refuses
        self.assertEqual(rc, 1)
        self.assertIn("the same place", err)

    def test_a_pushurl_is_checked_too(self):
        _git(self.code, "remote", "add", "origin", str(self.tmp / "other.git"))
        _git(self.code, "remote", "set-url", "--push", "origin", str(self.remote))
        rc, _, err = self.snapshot("--remote", self.remote)
        self.assertEqual(rc, 1)
        self.assertIn("the same place", err)

    def test_a_different_vault_remote_is_allowed(self):
        _git(self.code, "remote", "add", "origin", str(self.tmp / "code.git"))
        rc, _, err = self.snapshot("--remote", self.remote)
        self.assertEqual(rc, 0, err)

    def test_a_second_run_against_the_same_remote_pushes_nothing(self):
        self.snapshot("--remote", self.remote)
        rc, out, err = self.snapshot("--remote", self.remote)
        self.assertEqual(rc, 0, err)
        self.assertIn("the remote already has this snapshot", out)

class DryRunTests(_SnapshotFixture):
    """--dry-run promises no push, and that promise covers the code repo too."""

    def test_dry_run_does_not_push_the_code_remote(self):
        # Pointed at a repository that does not exist, so a real push would
        # fail.  --dry-run promising "do not push" has to cover this too.
        _git(self.code, "remote", "add", "origin", str(self.tmp / "absent.git"))
        snap.ensure_vault(self.vault, BRANCH)
        _git(self.vault, "config", "snapshot.coderemote", "origin")
        rc, out, err = self.snapshot("--dry-run")
        self.assertEqual(rc, 0, err)
        self.assertIn("would push the source repo", out)
        self.assertNotIn("pushing source repo", out)

class CredentialWarningTests(_SnapshotFixture):
    """A backup should capture .env -- but the user has to be told it did."""

    def test_refuse_secrets_stops_the_run_before_the_branch_moves_or_anything_is_pushed(self):
        for extra in ((), ("--dry-run",), ("--no-push",)):
            with self.subTest(extra=extra):
                args = extra if extra else ("--remote", self.remote)
                rc, out, err = self.snapshot("--refuse-secrets", *args)
                self.assertEqual(rc, 1, out + err)
                self.assertIn("look like credentials", err)
                self.assertIn(".env", err)
                self.assertIn("Leave them out with --exclude", err)
                self.assertNotEqual(_git(self.vault, "rev-parse", "--verify", BRANCH).returncode, 0)
                self.assertFalse(self.remote.exists() and _git(self.remote, "rev-parse", "--verify", BRANCH).returncode == 0)

    def test_refuse_secrets_lets_a_run_through_once_the_credential_is_excluded(self):
        rc, out, err = self.snapshot("--refuse-secrets", "--exclude", ".env", "--no-push")
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn(".env", self.tree())

    def test_without_refuse_secrets_the_credential_is_captured_with_a_warning(self):
        rc, out, err = self.snapshot("--no-push")
        self.assertEqual(rc, 0, out + err)
        self.assertIn(".env", self.tree())

    def test_refuse_secrets_is_refused_in_every_mode_but_a_snapshot_run(self):
        for mode in (["status"], ["maintain"], ["restore", "--remote", "r", "--into", "d"],
                     ["drill", "--remote", "r"], ["payload", "gc", "--remote", "r"]):
            rc, out, err = self.run_tool(*mode, "--refuse-secrets")
            self.assertEqual(rc, snap.EXIT_USAGE, out + err)
            self.assertIn("--refuse-secrets does not apply to", err)

    def test_captured_credentials_are_reported(self):
        rc, out, _ = self.snapshot("--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("look like credentials", out)
        self.assertIn(".env", out)

    def test_the_warning_is_said_once_not_on_every_run(self):
        # On every run it made --exit-warnings exit 3 for ever on a tree with a .env.
        # --default-excludes: the fixture's dist/ would otherwise be a warning of its own.
        rc, out, err = self.snapshot("--no-push", "--default-excludes")
        self.assertIn("look like credentials", out)
        (self.code / "notes.txt").write_bytes(b"changed\n")
        rc, out, err = self.snapshot("--no-push", "--default-excludes", "--exit-warnings")
        self.assertNotIn("look like credentials", out)
        self.assertEqual(rc, 0, out + err)

    def test_a_new_credential_file_is_news_again(self):
        self.snapshot("--no-push")
        (self.code / "deploy.pem").write_bytes(b"-----BEGIN-----\n")
        rc, out, _ = self.snapshot("--no-push")
        self.assertIn("2 captured path(s) look like credentials", out)
        self.assertIn("deploy.pem", out)
        rc, out, _ = self.snapshot("--no-push")
        self.assertNotIn("look like credentials", out)

    def test_a_no_push_run_does_not_use_up_the_push_warning(self):
        """Review 06cc623 (gemini G4.1a): what a --no-push run warned about silenced the
        first push of the same files, the moment the warning is for.  A local run keeps
        its own record; the push is warned once, and then neither again."""
        rc, out, _ = self.snapshot("--no-push")
        self.assertIn("look like credentials", out)
        rc, out, _ = self.snapshot("--no-push")
        self.assertNotIn("look like credentials", out)
        rc, out, err = self.snapshot("--remote", self.remote)
        self.assertEqual(rc, 0, err)
        self.assertIn("look like credentials", out)
        rc, out, _ = self.snapshot("--remote", self.remote)
        self.assertNotIn("look like credentials", out)

    def test_a_dry_run_does_not_use_up_the_warning(self):
        self.snapshot("--dry-run")
        rc, out, _ = self.snapshot("--dry-run")
        self.assertIn("look like credentials", out)
        rc, out, _ = self.snapshot("--no-push")
        self.assertIn("look like credentials", out)

    def test_no_secret_warning_when_nothing_looks_like_one(self):
        rc, out, _ = self.snapshot("--dry-run", "--exclude", ".env")
        self.assertEqual(rc, 0)
        self.assertNotIn("look like credentials", out)

    def test_location_patterns_match_at_any_depth(self):
        # .ssh/* and .aws/credentials name a *location*, so they must match
        # below the tree root too -- fnmatch anchors at the start, which used
        # to make them root-only and blind to deploy/.ssh/known_hosts.
        self.assertEqual(
            snap.find_secrets(
                ["deploy/.ssh/known_hosts", "infra/.aws/credentials"]
            ),
            ["deploy/.ssh/known_hosts", "infra/.aws/credentials"],
        )
        (self.code / "deploy" / ".ssh").mkdir(parents=True)
        (self.code / "deploy" / ".ssh" / "known_hosts").write_bytes(b"host key\n")
        rc, out, _ = self.snapshot("--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("deploy/.ssh/known_hosts", out)

class WarningAndTipTests(_SnapshotFixture):
    """The warnings and tips say something true and name the way out."""

    def test_an_installed_packages_certificate_bundle_is_not_a_credential(self):
        self.assertEqual(
            snap.find_secrets([
                ".venv/Lib/site-packages/certifi/cacert.pem",
                "web/node_modules/tls/ca.pem",
                "certs/server.pem",
                ".env",
            ]),
            ["certs/server.pem", ".env"],
        )

    def test_a_run_with_nowhere_to_push_warns_and_counts_for_exit_warnings(self):
        # It used to print one quiet line and exit 0, so a scheduled job whose
        # remote was never set looked healthy.
        rc, out, err = self.snapshot("--exit-warnings")
        self.assertEqual(rc, 3, out + err)
        self.assertIn("Warning: no remote to push to", out + err)
        self.assertIn("exists only on this machine", out + err)
        self.assertIn("--remote seafile://<library>/", out + err)

    def test_no_push_on_purpose_does_not_warn_about_the_missing_remote(self):
        rc, out, err = self.snapshot("--no-push")
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("no remote to push to", out + err)
        self.assertIn("kept locally", out)

    def test_a_virtualenv_is_suggested_for_exclusion_whatever_its_name(self):
        venv = self.code / ".venv-audit"
        (venv / "Lib" / "site-packages").mkdir(parents=True)
        (venv / "pyvenv.cfg").write_bytes(b"home = x\n")
        (venv / "Lib" / "site-packages" / "mod.py").write_bytes(b"x = 1\n")
        rc, out, err = self.snapshot("--dry-run")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("--exclude '.venv-audit'", out)
        rc, out, err = self.snapshot("--dry-run", "--exclude", ".venv-audit")
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn(".venv-audit'", out)  # already left out: nothing to suggest

    def test_default_excludes_cover_a_virtualenv_under_any_name(self):
        venv = self.code / ".venv-audit"
        (venv / "Lib" / "site-packages").mkdir(parents=True)
        (venv / "pyvenv.cfg").write_bytes(b"home = x\n")
        (venv / "Lib" / "site-packages" / "mod.py").write_bytes(b"x = 1\n")
        nested = self.code / "tools" / "py312"
        nested.mkdir(parents=True)
        (nested / "pyvenv.cfg").write_bytes(b"home = y\n")
        (nested / "Lib" / "site-packages").mkdir(parents=True)
        (nested / "Lib" / "site-packages" / "x.py").write_bytes(b"y = 2\n")          # a .py at its root or directly in Lib is somebody's file (round 11b, B2; W696)
        rc, out, err = self.snapshot("--dry-run", "--default-excludes")
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("Warning: the snapshot includes reproducible build output", out)
        self.assertIn("path(s) left out", out)
        # without the flag the same tree is still advised about
        rc, out, err = self.snapshot("--dry-run")
        self.assertIn("--exclude '.venv-audit'", out)

    def test_when_the_repositories_could_not_be_looked_through_a_virtualenv_is_kept_and_nothing_is_offered(self):
        """Round 9 (Opus): the venv branch ignored the walk's "cannot tell", and the first-run offer recommended what --default-excludes would not do."""
        from git_remote_seafile.snapshot import embedded, first_run, stage
        venv = self.code / ".venv-audit"
        (venv / "Lib" / "site-packages").mkdir(parents=True)
        (venv / "pyvenv.cfg").write_bytes(b"home = x\n")
        (venv / "Lib" / "site-packages" / "mod.py").write_bytes(b"x = 1\n")
        with unittest.mock.patch.object(stage, "source_tracked_paths", lambda _source, _excludes=None: [embedded.CANNOT_TELL]):
            self.assertEqual(first_run.reproducible_candidates(self.code), [])
            rc, out, err = self.snapshot("--dry-run", "--default-excludes")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("keeps '.venv-audit' for this run: the repositories inside the source could not all be looked through", out)

    def test_the_tool_labels_its_messages_in_one_style_and_its_bytes_in_binary_units(self):
        self.assertEqual(snap.human_bytes(1536), "1.5 KiB")
        self.assertEqual(snap.human_bytes(5 * 1024 ** 3), "5.0 GiB")
        source = pathlib.Path(snap.__file__).read_text(encoding="utf-8")
        for loud in ("WARNING:", "NOTICE:", "NOTE:"):
            self.assertNotIn(loud, source, f"{loud!r} drifted back; the convention is Warning:/Note:/Notice:")

    def test_a_dry_run_help_says_it_stages_the_tree(self):
        with contextlib.redirect_stdout(io.StringIO()) as buf, self.assertRaises(SystemExit):
            snap.main(["--help"])
        flat = " ".join(buf.getvalue().split())
        self.assertIn("it uploads nothing", flat)

    def test_the_word_help_is_the_flag_unless_a_directory_has_that_name(self):
        # `git seafile-snapshot --help` is read by git as a man-page request.
        self.assertEqual(snap.help_word_to_flag(["help"]), ["--help"])
        self.assertEqual(snap.help_word_to_flag(["help", "--dry-run"]), ["help", "--dry-run"])
        self.assertEqual(snap.help_word_to_flag([]), [])
        with contextlib.redirect_stdout(io.StringIO()) as buf, self.assertRaises(SystemExit):
            snap.main(["help"])
        self.assertIn("ask for", " ".join(buf.getvalue().split()))
        self.assertIn("git seafile-snapshot help", " ".join(buf.getvalue().split()))
        here = pathlib.Path.cwd()
        (self.tmp / "help").mkdir()
        os.chdir(self.tmp)
        try:
            self.assertEqual(snap.help_word_to_flag(["help"]), ["help"])
        finally:
            os.chdir(here)

    def test_the_help_puts_the_options_a_first_run_needs_before_the_rest(self):
        with contextlib.redirect_stdout(io.StringIO()) as buf, self.assertRaises(SystemExit):
            snap.main(["--help"])
        text = buf.getvalue()
        order = [
            text.index(title + ":")
            for title in ("everyday options", "for scheduled runs", "advanced options")
        ]
        self.assertEqual(order, sorted(order))
        everyday = text[order[0]:order[1]]
        for flag in ("--remote", "--exclude", "--dry-run"):
            self.assertIn(flag, everyday)
        # a flag named in no section is still listed, in the last one
        advanced = text[order[-1]:text.index("payload mode")]
        self.assertIn("--rehash", advanced)
        self.assertNotIn("--rehash", everyday)

    def test_a_folder_restored_by_an_older_version_is_recognised_by_its_content(self):
        self.assertFalse(snap.is_restored_snapshot(self.code))
        old = self.tmp / "old-restore"
        (old / ".seafile-payload").mkdir(parents=True)
        (old / ".seafile-payload" / "mtimes.json").write_text("{}", encoding="utf-8")
        for args in (("init", "-q"), ("add", "-A"),
                     ("-c", "user.name=t", "-c", "user.email=t@t.invalid", "commit", "-qm", "snapshot")):
            self.assertEqual(_git(old, *args).returncode, 0)
        self.assertTrue(snap.is_restored_snapshot(old))

    def test_a_failed_code_push_does_not_stop_the_backup(self):
        # Review r61: a colleague's push, a branch with no upstream or a detached HEAD stopped
        # every scheduled backup, which is what holds the commits that could not be pushed.
        _git(self.code, "remote", "add", "origin", str(self.tmp / "absent.git"))
        snap.ensure_vault(self.vault, BRANCH)
        _git(self.vault, "config", "snapshot.coderemote", "origin")
        rc, out, err = self.snapshot("--remote", self.remote)
        self.assertEqual(rc, 1, out + err)
        self.assertIn("the snapshot is taken all the same", err)
        self.assertIn("something else in this run failed", err)
        self.assertEqual(_git(self.remote, "rev-list", "--count", "snapshot").stdout.strip(), "1")


class _Tty(io.StringIO):
    def isatty(self):
        return True


class FirstRunExcludePromptTests(_SnapshotFixture):
    """A person's first run is asked about reproducible directories; nothing else is."""

    def offer(self, *flags, answer="", interactive=True, remembered=None):
        words = [f for f in flags if f == "status"]           # a command word comes first
        rest = [f for f in flags if f != "status"]
        args = snap.parse_args([*words, "--source", str(self.code), "--vault", str(self.vault), *rest])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            snap.offer_default_excludes(
                args, self.code, self.vault, remembered or {},
                interactive=interactive, ask=lambda prompt: answer,
            )
        return args, out.getvalue()

    def test_the_candidates_are_listed_with_their_size_and_a_yes_turns_on_default_excludes(self):
        args, out = self.offer(answer="")
        self.assertIn("look reproducible and are usually not worth backing up", out)
        self.assertIn("node_modules  (", out)
        self.assertIn("dist  (", out)
        self.assertTrue(args.default_excludes)
        self.assertIn("Leaving them out; the vault remembers this", out)

    def test_a_no_captures_everything_and_says_how_to_change_its_mind(self):
        args, out = self.offer(answer="n")
        self.assertIsNone(args.default_excludes)
        self.assertIn("Capturing everything. Pass --default-excludes", out)

    def test_it_stays_quiet_when_the_user_already_decided_or_nobody_is_there(self):
        for flags, kw in (
            (("--default-excludes",), {}), (("--no-default-excludes",), {}),
            (("--exclude", "dist"), {}), ((), {"interactive": False}),
            (("--json",), {}), (("--exit-warnings",), {}), (("status",), {}),
            ((), {"remembered": {"exclude": ["dist"]}}),
        ):
            with self.subTest(flags=flags, kw=kw):
                args, out = self.offer(*flags, answer="y", **kw)
                self.assertEqual(out, "")

    def test_a_stall_limit_under_a_second_does_not_reach_the_helper_as_zero(self):
        # gemini-S1-3: int(0.5) is 0, which the helper rejects with a Warning (exit 3 under --exit-warnings).
        seen: dict[str, str] = {}

        def fake_run(cmd, **kw):
            seen.update(kw["env"])
            return subprocess.CompletedProcess(cmd, 0, "", "")

        env = {"SEAFILE_SNAPSHOT_STALL_LIMIT": "0.5"}
        with unittest.mock.patch.dict(os.environ, env), unittest.mock.patch.object(snap.gitrun, "_run", fake_run),                 unittest.mock.patch.object(snap.gitrun, "_owner_set_git_timeout", lambda: False):
            os.environ.pop("SEAFILE_GIT_TIMEOUT", None)
            snap.git(self.vault / ".git", self.code, ["status"], cwd=self.code, check=False)
        self.assertEqual(seen.get("SEAFILE_GIT_TIMEOUT"), "1")

    def test_it_does_not_ask_on_a_run_that_remembers_nothing(self):
        # fable-S4-7: a --dry-run or --no-push run writes no settings, yet the vault it creates ends the asking.
        for flag in ("--dry-run", "--no-push"):
            with self.subTest(flag=flag):
                args, out = self.offer(flag, answer="y")
                self.assertEqual(out, "")
                self.assertIsNone(args.default_excludes)

    def test_it_asks_only_before_the_vault_exists(self):
        self.snapshot("--no-push")
        args, out = self.offer(answer="y")
        self.assertEqual(out, "")
        self.assertIsNone(args.default_excludes)

    def test_committed_source_is_never_offered(self):
        (self.code / "build").mkdir()
        (self.code / "build" / "make.py").write_bytes(b"print(1)\n")
        _git(self.code, "add", "build/make.py")
        _git(self.code, "commit", "-qm", "build script")
        self.assertEqual([rel for rel, _ in snap.reproducible_candidates(self.code)],
                         ["dist", "node_modules"])

    def test_the_omission_is_named_with_the_files_it_holds(self):
        """Found by a review: ``--default-excludes`` dropped a never-committed ``src/build``
        and the run said only "3 path(s) left out"."""
        self.assertEqual(
            snap.excluded_summary(["src/build/a.py", "src/build/b/c.py", "dist/x", "m/a.pyc", "m/b.pyc"],
                                  ["src/build", "dist", "*.pyc"]),
            "excluded: 5 path(s) left out:" + chr(10) + "  *.pyc  (2 file(s))" + chr(10)
            + "  dist  (1 file(s))" + chr(10) + "  src/build  (2 file(s))",
        )
        many = [f"d{i}/f" for i in range(34)]
        self.assertTrue(snap.excluded_summary(many, []).endswith("  ... and 4 more"))
        rc, out, err = self.run_tool("--source", self.code, "--vault", self.vault, "--no-push",
                                     "--default-excludes")
        self.assertEqual(rc, 0, err)
        self.assertRegex(out, r"excluded: \d+ path\(s\) left out:")
        self.assertIn("  node_modules  (1 file(s))", out)

    def test_untracked_source_under_a_build_directory_is_kept_and_named(self):
        """The review's case: a ``src/build`` nobody has committed is the work a snapshot is for."""
        (self.code / "src" / "build").mkdir(parents=True)
        (self.code / "src" / "build" / "make.py").write_bytes(b"print(1)" + bytes([10]))
        rc, out, err = self.run_tool("--source", self.code, "--vault", self.vault, "--no-push",
                                     "--default-excludes")
        self.assertEqual(rc, 0, err)
        self.assertIn("src/build/make.py", self.tree())
        self.assertIn("keeps 'src/build' for this run", out)
        self.assertNotIn("node_modules/pkg/a.js", self.tree())    # the rest of the list applies

    def test_committed_source_of_an_embedded_repository_is_kept(self):
        """Review c305b0a fable-S4-1: ``git ls-files`` of the outer repository prints nothing
        for a path inside a nested one, so ``sub/build`` read as reproducible and was dropped."""
        sub = self.code / "sub"
        (sub / "build").mkdir(parents=True)
        (sub / "build" / "make.py").write_bytes(b"print(1)" + bytes([10]))
        _git(sub, "init", "-q")
        _git(sub, "add", "build/make.py")
        _git(sub, "commit", "-qm", "build script")
        rc, out, err = self.run_tool("--source", self.code, "--vault", self.vault, "--no-push",
                                     "--default-excludes")
        self.assertEqual(rc, 0, err)
        self.assertIn("sub/build/make.py", self.tree())
        self.assertIn("keeps 'sub/build' for this run", out)

    def test_a_committed_node_modules_of_an_embedded_repository_is_kept(self):
        """The sibling of fable-S4-1 (review c305b0a): the fixed patterns were held against the outer
        repository's tracked list only, so an embedded repository's committed ``node_modules`` was dropped."""
        _git(self.code, "init", "-q", "-b", "main")
        (self.code / "a.txt").write_bytes(b"a" + bytes([10]))
        _git(self.code, "add", "a.txt")
        _git(self.code, "commit", "-qm", "outer")
        sub = self.code / "sub"
        (sub / "node_modules").mkdir(parents=True)
        (sub / "node_modules" / "pkg.js").write_bytes(b"vendored" + bytes([10]))
        _git(sub, "init", "-q")
        _git(sub, "add", "node_modules/pkg.js")
        _git(sub, "commit", "-qm", "vendored")
        rc, out, err = self.run_tool("--source", self.code, "--vault", self.vault, "--no-push",
                                     "--default-excludes")
        self.assertEqual(rc, 0, err)
        self.assertIn("sub/node_modules/pkg.js", self.tree())
        self.assertIn("keeps 'sub/node_modules' for this run", out)

    def test_a_committed_node_modules_of_an_embedded_repository_is_kept_when_the_source_is_not_a_repository(self):
        """AA73, the non-repository variant of the sibling above: the source has no tracked list of its own, so
        the fixed patterns were held against nothing and an embedded repository's committed ``node_modules`` went."""
        plain = self.tmp / "plain"
        (plain / "node_modules" / "pkg").mkdir(parents=True)
        (plain / "node_modules" / "pkg" / "a.js").write_bytes(b"never committed" + bytes([10]))
        (plain / "top.txt").write_bytes(b"top" + bytes([10]))
        sub = plain / "sub"
        (sub / "node_modules").mkdir(parents=True)
        (sub / "node_modules" / "pkg.js").write_bytes(b"vendored" + bytes([10]))
        _git(sub, "init", "-q")
        _git(sub, "add", "node_modules/pkg.js")
        _git(sub, "commit", "-qm", "vendored")
        # A plain source has no repository config to lend the vault an identity (a CI runner has none).
        identity = self.tmp / "identity.gitconfig"
        identity.write_bytes(b"[user]" + bytes([10]) + b"	name = T" + bytes([10]) + b"	email = t@example.com" + bytes([10]))
        with unittest.mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(identity)}):
            rc, out, err = self.run_tool("--source", plain, "--vault", self.vault, "--no-push",
                                         "--default-excludes")
        self.assertEqual(rc, 0, err)
        self.assertIn("sub/node_modules/pkg.js", self.tree())
        self.assertIn("keeps 'node_modules' for this run", out)

    def test_an_ignored_build_directory_is_left_out_and_listed(self):
        (self.code / ".gitignore").write_bytes(b"node_modules/" + bytes([10]) + b"dist/" + bytes([10]) + b"build/" + bytes([10]))
        (self.code / "build").mkdir()
        (self.code / "build" / "out.bin").write_bytes(b"x")
        rc, out, err = self.run_tool("--source", self.code, "--vault", self.vault, "--no-push",
                                     "--default-excludes")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("build/out.bin", self.tree())
        self.assertIn("build  (1 file(s))", out)

    def test_outside_a_repository_a_build_directory_needs_a_project_file_beside_it(self):
        plain = self.tmp / "plain"
        for rel in ("a/build/x.o", "b/build/y.o", "b/package.json"):
            (plain / rel).parent.mkdir(parents=True, exist_ok=True)
            (plain / rel).write_bytes(b"o")
        identity = self.tmp / "identity.gitconfig"        # CI has none, and a plain directory brings none
        identity.write_bytes(b"[user]" + bytes([10]) + b"	name = t" + bytes([10]) + b"	email = t@example.com" + bytes([10]))
        with unittest.mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(identity)}):
            rc, out, err = self.run_tool("--source", plain, "--vault", self.tmp / "pv", "--no-push",
                                         "--default-excludes")
        self.assertEqual(rc, 0, err)
        tree = {n for n in _git(self.tmp / "pv", "ls-tree", "-r", "--name-only", BRANCH).stdout.split()}
        self.assertIn("a/build/x.o", tree)          # nothing says a build makes it
        self.assertNotIn("b/build/y.o", tree)       # package.json sits beside it
        self.assertIn("keeps 'a/build' for this run", out)

    def test_the_choice_is_remembered_and_what_it_expanded_to_is_not(self):
        args = ("--source", self.code, "--vault", self.vault, "--remote", self.remote)
        self.assertEqual(self.run_tool(*args, "--default-excludes")[0], 0)
        self.assertEqual(_git(self.vault, "config", "snapshot.defaultexcludes").stdout.strip(), "true")
        self.assertNotEqual(_git(self.vault, "config", "--get-all", "snapshot.exclude").returncode, 0)
        # A directory that gains source later is not left out for ever.
        (self.code / "src" / "build").mkdir(parents=True)
        (self.code / "src" / "build" / "late.py").write_bytes(b"x")
        rc, out, err = self.run_tool(*args)                       # no flag: the vault remembers
        self.assertEqual(rc, 0, err)
        self.assertIn("src/build/late.py", self.tree())
        self.assertNotIn("node_modules/pkg/a.js", self.tree())
        rc, out, err = self.run_tool(*args, "--no-default-excludes")
        self.assertEqual(rc, 0, err)
        self.assertIn("node_modules/pkg/a.js", self.tree())
        self.assertNotEqual(_git(self.vault, "config", "snapshot.defaultexcludes").returncode, 0)

    def test_a_virtualenv_is_offered_by_what_makes_it_one(self):
        venv = self.code / "env-audit"
        venv.mkdir()
        (venv / "pyvenv.cfg").write_bytes(b"home = x\n")
        inside = venv / "lib" / "python3.12" / "site-packages"
        inside.mkdir(parents=True)
        (inside / "lib.py").write_bytes(b"x = 1\n")
        (venv / "lib" / "libthing.so.1.2").write_bytes(b"")
        (venv / "lib" / "node_modules" / "npm").mkdir(parents=True)          # nodeenv
        (venv / "lib" / "tcl8.6").mkdir()
        found = dict(snap.reproducible_candidates(self.code))
        self.assertIn("env-audit", found)
        self.assertEqual(found["env-audit"], len(b"home = x\n") + len(b"x = 1\n"))

    def test_an_eof_at_the_prompt_is_a_no(self):
        args = snap.parse_args(["--source", str(self.code), "--vault", str(self.vault)])

        def eof(prompt):
            raise EOFError

        with contextlib.redirect_stdout(io.StringIO()):
            snap.offer_default_excludes(args, self.code, self.vault, {}, interactive=True, ask=eof)
        self.assertIsNone(args.default_excludes)

    def test_a_yes_at_a_terminal_leaves_the_directories_out_of_the_resolved_settings(self):
        args = snap.parse_args(["--source", str(self.code), "--vault", str(self.vault)])
        # The real input(), reading a "y" from a stdin that claims to be a terminal.
        with unittest.mock.patch("sys.stdin", _Tty("y\n")), unittest.mock.patch("sys.stdout", _Tty()):
            settings = snap.resolve_snapshot_settings(args)
        excluded = settings[4]
        self.assertIn("node_modules", excluded)
        self.assertIn("dist", excluded)


class StaleLockTests(_SnapshotFixture):
    """A lock left by a dead run is reclaimed; a live or foreign one is not."""

    def test_a_lock_from_another_machine_with_this_host_name_is_not_reclaimed(self):
        """Two containers started with one name, sharing a vault: the other's pid means nothing here."""
        if snap.machine_token() is None:
            self.skipTest("no machine id on this platform: the host name decides")
        self.assertEqual(self.snapshot()[0], 0)
        lock = self.vault / ".git" / "seafile-snapshot.lock"
        lock.write_text(f"{socket.gethostname()} 4294967295 123 0123456789abcdef", encoding="utf-8")
        rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("another machine or container with this host name", err)
        self.assertTrue(lock.exists(), "the other holder's lock was removed")

    def test_a_reboot_of_the_same_machine_is_not_another_place(self):
        with unittest.mock.patch.object(snap.lock, "_in_container", return_value=False):
            self.assertTrue(snap.lock_from_here("aaaa.boot1.ns1", "aaaa.boot2.ns2"), "rebooted")
            self.assertFalse(snap.lock_from_here("aaaa.boot1.ns1", "aaaa.boot1.ns2"), "another namespace now")
            self.assertFalse(snap.lock_from_here("bbbb.boot1.ns1", "aaaa.boot2.ns2"), "another machine")
            self.assertFalse(snap.lock_from_here("-.boot1.ns1", "-.boot2.ns2"), "no machine id: cannot tell")
        with unittest.mock.patch.object(snap.lock, "_in_container", return_value=True):
            self.assertFalse(snap.lock_from_here("aaaa.boot1.ns1", "aaaa.boot2.ns2"), "an image's machine id")
        self.assertTrue(snap.lock_from_here("0123456789abcdef", "0123456789abcdef"))

    def test_a_dead_run_of_this_machine_is_still_reclaimed(self):
        self.assertEqual(self.snapshot()[0], 0)
        lock = self.vault / ".git" / "seafile-snapshot.lock"
        mine = snap.machine_token()
        if mine is None:
            self.skipTest("no machine id on this platform: the host name decides")
        lock.write_text(f"{socket.gethostname()} 4294967295 123 {mine}", encoding="utf-8")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("reclaiming a stale lock", out)

    def test_a_stale_lock_from_a_dead_process_is_reclaimed(self):
        self.snapshot()
        lock = self.vault / ".git" / "seafile-snapshot.lock"
        lock.write_text(f"{socket.gethostname()} 4294967295", encoding="utf-8")
        rc, out, err = self.snapshot("--dry-run")
        self.assertEqual(rc, 0, err)
        self.assertIn("reclaiming a stale lock", out)

    def test_a_lock_taken_between_the_read_and_the_removal_is_not_removed(self):
        """fable-S1-8 (review c305b0a): the second run's ``unlink`` removed the first run's live lock and
        both held it.  The interleaving is forced at ``pid_is_alive``, as in the review's reproduction."""
        self.snapshot()
        lock = self.vault / ".git" / "seafile-snapshot.lock"
        host = socket.gethostname()
        lock.write_text(f"{host} 4294967295", encoding="utf-8")
        real = snap.pid_is_alive

        def first_run_reclaims_and_takes_the_lock(pid):
            if pid == 4294967295:
                lock.write_text(f"{host} {os.getpid()}", encoding="utf-8")     # run A, now the holder
            return real(pid)

        with unittest.mock.patch.object(snap.lock, "pid_is_alive", first_run_reclaims_and_takes_the_lock):
            reclaimed = snap.VaultLock(self.vault / ".git")._reclaim_if_stale()
        self.assertFalse(reclaimed)
        self.assertEqual(lock.read_text(encoding="utf-8"), f"{host} {os.getpid()}")
        self.assertEqual([p.name for p in lock.parent.glob("seafile-snapshot.lock*")], ["seafile-snapshot.lock"])

    def test_maintain_with_only_a_vault_runs_from_any_directory(self):
        """gemini-S4-6 (review c305b0a): ``--maintain`` never touches the source, but a source taken from the
        current directory made it refuse any vault that remembers another one."""
        self.assertEqual(self.snapshot()[0], 0)
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        before = pathlib.Path.cwd()
        os.chdir(elsewhere)
        try:
            rc, out, err = self.run_tool("maintain", "--vault", self.vault)
        finally:
            os.chdir(before)
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("different source directory", out + err)

    def test_a_lock_from_another_host_is_not_reclaimed(self):
        self.snapshot()
        lock = self.vault / ".git" / "seafile-snapshot.lock"
        lock.write_text("some-other-machine 4294967295", encoding="utf-8")
        rc, _, err = self.snapshot("--dry-run")
        self.assertEqual(rc, 1)
        self.assertIn("another snapshot is running", err)
        self.assertTrue(lock.exists())

    def test_a_lock_held_by_a_live_process_is_respected(self):
        self.snapshot()
        lock = self.vault / ".git" / "seafile-snapshot.lock"
        lock.write_text(f"{socket.gethostname()} {os.getpid()}", encoding="utf-8")
        rc, _, err = self.snapshot("--dry-run")
        self.assertEqual(rc, 1)
        self.assertIn("another snapshot is running", err)

    def test_an_unparseable_lock_is_reclaimed_once_it_is_old(self):
        # A run that died between creating the lock and writing it leaves an
        # empty file that can never name its owner.  A fresh one may be a run
        # mid-write, so it is respected; an old one is reclaimed.
        self.snapshot()
        lock = self.vault / ".git" / "seafile-snapshot.lock"
        lock.write_bytes(b"")
        rc, _, err = self.snapshot("--dry-run")
        self.assertEqual(rc, 1)
        self.assertIn("another snapshot is running", err)

        old = time.time() - (snap._UNPARSEABLE_LOCK_GRACE_SECONDS + 5)
        os.utime(lock, (old, old))
        rc, out, err = self.snapshot("--dry-run")
        self.assertEqual(rc, 0, err)
        self.assertIn("unparseable lock", out)

    def test_an_unparseable_lock_that_another_run_took_meanwhile_is_not_removed(self):
        """Round 12, P3-9: the age was judged, then the file was deleted by name; a run that had reclaimed and taken the lock in between lost it, and both held it."""
        self.snapshot()
        mine = snap.VaultLock(self.vault / ".git")
        path = mine.path
        path.write_bytes(b"")
        old = time.time() - (snap._UNPARSEABLE_LOCK_GRACE_SECONDS + 5)
        os.utime(path, (old, old))
        path.write_text(f"{socket.gethostname()} {os.getpid()}", encoding="utf-8")          # the other run took the lock after this one judged it empty and old
        self.assertFalse(mine._remove_if_still(None))
        self.assertEqual(path.read_text(encoding="utf-8"), f"{socket.gethostname()} {os.getpid()}", "the other run's lock is still there")

    @unittest.skipUnless(os.name == "nt", "exercises the Win32 API directly")
    def test_an_access_denied_process_is_not_declared_dead(self):
        # OpenProcess fails with ERROR_ACCESS_DENIED for a live process owned
        # by another (elevated) user; reading that as "dead" would let a
        # concurrent run steal its lock.  Only "no such process" proves death.
        #
        # pid_is_alive builds its own WinDLL("kernel32", use_last_error=True)
        # and reads the failure through ctypes.get_last_error() -- the
        # documented pattern: reading GetLastError()
        # through ctypes.windll can return a stale value.  The real module's
        # get_last_error is patched so both outcomes below exercise the
        # dispatch logic against a controlled error code.
        import ctypes

        # OpenProcess is stubbed to fail: with a real call, a hosted runner that
        # happens to be running a process with this pid opens it, never reaches
        # the error dispatch, and the second assertion fails (v0.9.8 release job,
        # windows-latest 3.12).
        failing_kernel32 = unittest.mock.Mock()
        failing_kernel32.OpenProcess.return_value = None
        real_get_last_error = ctypes.get_last_error
        with unittest.mock.patch.object(
            children, "_win_kernel32", return_value=failing_kernel32
        ):
            with unittest.mock.patch.object(
                ctypes, "get_last_error", return_value=5
            ):  # ERROR_ACCESS_DENIED
                self.assertTrue(snap.pid_is_alive(1234))
            with unittest.mock.patch.object(
                ctypes, "get_last_error", return_value=87
            ):  # ERROR_INVALID_PARAMETER: no such process
                self.assertFalse(snap.pid_is_alive(1234))
        # The patch restored the real reader (leak-check discipline).
        self.assertEqual(ctypes.get_last_error, real_get_last_error)

class RestoreVerificationTests(_SnapshotFixture):
    """--restore proves the bytes, by the only check that cannot be fooled."""

    def test_restore_verifies_byte_exactness(self):
        self.snapshot("--remote", str(self.remote))
        rc, out, err = self.restore_to(self.restored)
        self.assertEqual(rc, 0, err)
        self.assertIn("verified byte-exact against", out)
        self.assertNotIn("for the files written", out)

    def test_the_verified_line_names_a_long_branch_in_full(self):
        """gemini-4-hydrogen-S4-7: only a commit id is cut to 12 characters, never a branch name."""
        name = "a-branch-with-a-long-name"
        self.snapshot("--remote", str(self.remote), "--branch", name)
        rc, out, err = self.run_tool("restore", "--remote", self.remote, "--into", self.restored, "--branch", name)
        self.assertEqual(rc, 0, out + err)
        self.assertIn(f"verified byte-exact against {name}", out)

    def _vault_with_odd_names(self) -> None:
        """A snapshot chain on ``self.remote`` holding names Windows cannot hold.

        ``git add``, ``update-index`` and even ``fast-import`` refuse them on
        Windows, so the objects are written by hand (``hash-object --literally``):
        the shape of a vault captured on Linux and restored on Windows.
        """
        def put(kind: str, data: bytes) -> bytes:
            out = subprocess.run(
                ["git", "-C", str(self.remote), "hash-object", "-w", "--literally",
                 "-t", kind, "--stdin"],
                input=data, check=True, capture_output=True,
            ).stdout.decode().strip()
            return bytes.fromhex(out)

        def tree(entries: list[tuple[str, str, bytes]]) -> bytes:
            body = b"".join(
                f"{mode} {name}".encode() + b"\0" + sha
                for name, mode, sha in sorted(entries, key=lambda e: e[0].encode())
            )
            return put("tree", body)

        blob = {
            name: put("blob", data) for name, data in
            (("ok", b"one\n"), ("colon", b"two\n"), ("aux", b"three\n"), ("fine", b"four\n"))
        }
        sub = tree([("fine.txt", "100644", blob["fine"])])
        root = tree([
            ("ok.txt", "100644", blob["ok"]),
            ("a:b.txt", "100644", blob["colon"]),
            ("aux.js", "100644", blob["aux"]),
            ("sub", "40000", sub),
        ])
        env = {**os.environ, "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@example.com",
               "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.com"}
        commit = subprocess.run(
            ["git", "-C", str(self.remote), "commit-tree", root.hex(), "-m", "odd names"],
            check=True, capture_output=True, text=True, env=env,
        ).stdout.strip()
        _git(self.remote, "update-ref", f"refs/heads/{BRANCH}", commit)
        _git(self.remote, "symbolic-ref", "HEAD", f"refs/heads/{BRANCH}")

    @unittest.skipUnless(os.name == "nt", "only Windows refuses these names")
    def test_a_restore_on_windows_goes_around_names_it_cannot_hold(self):
        """``git checkout`` refused the whole tree for one such name ("invalid
        path 'a:b.txt'") and wrote nothing: no file of the snapshot came back
        (reproduced Debian -> Windows).  The rest is restored and verified, the
        names are listed, and relaxing core.protectNTFS is not how."""
        self._vault_with_odd_names()
        rc, out, err = self.restore_to(self.restored)
        self.assertEqual(rc, 3, out + err)          # something is not on the disk
        self.assertEqual((self.restored / "ok.txt").read_bytes(), b"one\n")
        self.assertEqual((self.restored / "sub" / "fine.txt").read_bytes(), b"four\n")
        self.assertFalse((self.restored / "aux.js").exists())
        self.assertIn("Warning: 2 file(s) in this snapshot have names Windows cannot hold", out)
        self.assertIn("a:b.txt", out)
        self.assertIn("2 unrepresentable name(s) excluded", out)
        # AA14: the proof covers the files written, and the line says so.
        self.assertIn("verified byte-exact for the files written", out)
        self.assertEqual(
            _git(self.restored, "config", "--get", "core.protectNTFS").stdout.strip(), ""
        )

    @unittest.skipUnless(os.name == "nt", "only Windows refuses these names")
    def test_a_restore_of_an_older_snapshot_on_windows_goes_around_them_too(self):
        self._vault_with_odd_names()
        rc, out, err = self.restore_to(self.restored, "--ref", BRANCH)
        self.assertEqual(rc, 3, out + err)          # something is not on the disk
        self.assertTrue((self.restored / "ok.txt").is_file())
        self.assertIn("have names Windows cannot hold", out)

    def test_a_fresh_restore_that_could_not_fetch_a_large_file_exits_3_as_the_continued_one_does(self):
        """Round 12, part 3 (M10): the fresh ending's exit for payload files not restored was asserted by no test, while the continued ending's was."""
        from unittest import mock

        from git_remote_seafile.snapshot import payload_restore
        self.snapshot("--remote", str(self.remote))      # plain names: nothing else leaves a file out
        with mock.patch.object(payload_restore, "restore_payload", return_value=2):
            rc, out, err = self.restore_to(self.restored)
        self.assertEqual(rc, 3, out + err)
        self.assertIn("2 large file(s) not restored", out)

    @unittest.skipIf(os.name == "nt", "Windows is where names are unrepresentable")
    def test_no_name_is_set_aside_off_windows(self):
        self._vault_with_odd_names()
        self.assertEqual(snap._unrepresentable_paths(self.remote, BRANCH), [])

    def test_a_gitlink_in_the_snapshot_warns_at_restore_time(self):
        """The snapshot-time warning must be repeated where the hole opens.

        A snapshot holding an embedded repository (a gitlink) restores as an
        empty directory -- the commit id was recorded, not the contents.  The
        only warning used to live at snapshot time, possibly years and
        machines away, while the restore printed "verified byte-exact".
        """
        inner = self.code / "vendor-lib"
        inner.mkdir()
        _git(inner, "init", "-q", "-b", "main")
        (inner / "lib.c").write_text("int f(void) { return 0; }\n", encoding="utf-8")
        _git(inner, "add", "-A")
        _git(inner, "-c", "user.email=e@x", "-c", "user.name=v",
             "commit", "-q", "-m", "inner")

        self.snapshot("--remote", str(self.remote))
        # A snapshot as an older version wrote it: the commit id of the nested repository, not its files.
        sha = _git(inner, "rev-parse", "HEAD").stdout.strip()
        _git(self.vault, "rm", "-r", "-q", "--cached", "vendor-lib")
        _git(self.vault, "update-index", "--add", "--cacheinfo", f"160000,{sha},vendor-lib")
        tree = _git(self.vault, "write-tree").stdout.strip()
        commit = _git(self.vault, "-c", "user.email=e@x", "-c", "user.name=v", "commit-tree", tree,
                      "-p", BRANCH, "-m", "with a gitlink").stdout.strip()
        _git(self.vault, "update-ref", f"refs/heads/{BRANCH}", commit)
        _git(self.vault, "push", "-q", str(self.remote), BRANCH)
        rc, out, err = self.restore_to(self.restored)
        self.assertEqual(rc, 0, err)
        self.assertIn("embedded git repositories", out)
        self.assertIn("vendor-lib", out)

    def test_a_restore_that_fails_after_the_clone_says_where_it_left_the_tree(self):
        """The retry used to stop with "destination is not empty" and no reason."""
        self.snapshot("--remote", str(self.remote))
        with unittest.mock.patch.object(snap.restore_run, "verify_restore", return_value=["README.md"]):
            rc, out, err = self.restore_to(self.restored)
        self.assertEqual(rc, 1, out + err)
        self.assertIn("left in", err)
        self.assertIn("delete it before running the restore again", err)
        self.assertTrue(any(self.restored.iterdir()))

    def test_verify_also_runs_fsck(self):
        self.snapshot("--remote", str(self.remote))
        limits: "list[object]" = []
        spawn = snap.gitrun._spawn

        def watched(cmd, **how):
            if "fsck" in cmd:
                limits.append((bool(how["status"]), how["stall_limit"]))
            return spawn(cmd, **how)

        with unittest.mock.patch.object(snap.gitrun, "_spawn", watched):
            rc, out, err = self.restore_to(self.restored, "--verify")
        self.assertEqual(rc, 0, err)
        self.assertIn("git fsck", out)
        self.assertEqual(limits, [(True, None)], "a large one was killed after ten minutes (W759)")

    def test_verification_catches_a_mangled_checkout(self):
        # The bug the check exists for: bytes on disk that disagree with the
        # snapshot's blobs.  Only --no-filters hashes the file as it lies on
        # disk; the two filter-aware checks can be fooled on a checkout made
        # by something other than our own `restore` (see verify_restore).
        self.snapshot("--remote", str(self.remote))
        rc, _, err = self.restore_to(self.restored)
        self.assertEqual(rc, 0, err)
        (self.restored / "README.md").write_bytes(b"hello\r\n")

        blob = _git(self.vault, "rev-parse", f"{BRANCH}:README.md").stdout.strip()
        self.assertEqual(snap.verify_restore(self.restored, BRANCH), ["README.md"])
        # The invariant the check rests on, and the only one of the three that
        # is true of *any* checkout: the bytes on disk do not hash to the blob.
        self.assertNotEqual(
            _git(self.restored, "hash-object", "--no-filters", "--", "README.md")
            .stdout.strip(),
            blob,
        )
        # For the record: our restore pins core.autocrlf=false and
        # `* -text -filter -ident`, so on this tree the filter-aware checks
        # happen to agree as well.  That is a property of our restore, not
        # something verify_restore may lean on.
        status = _git(self.restored, "status", "--porcelain")
        self.assertIn("README.md", status.stdout)
        self.assertNotEqual(
            _git(self.restored, "hash-object", "--", "README.md").stdout.strip(),
            blob,
        )


class RestoreNameLimitTests(_SnapshotFixture):
    """ROADMAP Z45: a name the destination cannot keep is said so, and is not called a defect.

    Measured: ``README`` and ``readme`` restored onto FAT, exFAT and NTFS ended with "this is
    a defect in the checkout, so please report it"; ``dot.`` came back as ``dot`` and passed
    the byte check, because opening ``dot.`` finds ``dot``.
    """

    def _folds_case(self) -> bool:
        probe = self.tmp / "CaseProbe"
        probe.mkdir()
        return (self.tmp / "caseprobe").exists()

    def _vault_with_twin_names(self, *names: str, same_bytes: bool = False) -> None:
        """A snapshot chain on ``self.remote`` whose root holds *names*, one blob each
        (the same bytes for every name with *same_bytes*)."""
        def put(kind: str, data: bytes) -> bytes:
            out = subprocess.run(
                ["git", "-C", str(self.remote), "hash-object", "-w", "--literally", "-t", kind, "--stdin"],
                input=data, check=True, capture_output=True,
            ).stdout.decode().strip()
            return bytes.fromhex(out)

        body = b"".join(
            f"100644 {name}".encode() + b"\0" + put("blob", b"shared\n" if same_bytes else f"content of {name}\n".encode())
            for name in sorted(names, key=lambda n: n.encode())
        )
        env = {**os.environ, "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@example.com",
               "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.com"}
        commit = subprocess.run(
            ["git", "-C", str(self.remote), "commit-tree", put("tree", body).hex(), "-m", "twins"],
            check=True, capture_output=True, text=True, env=env,
        ).stdout.strip()
        _git(self.remote, "update-ref", f"refs/heads/{BRANCH}", commit)
        _git(self.remote, "symbolic-ref", "HEAD", f"refs/heads/{BRANCH}")

    @staticmethod
    def _fat32_like(refuse_colon=True, keep_space=False, keep_dot=False, keep_non_ascii=True):
        """``_volume_keeps_name`` as FAT32 on Linux answers it: a colon and a trailing space
        refused, a trailing dot dropped (measured, SNAPSHOT.md section 5); with the default
        ``iocharset=ascii`` every non-ASCII name is refused too (``keep_non_ascii=False``)."""
        def keeps(folder, name):
            if any(ord(char) > 127 for char in name):
                return keep_non_ascii
            if ":" in name:
                return not refuse_colon
            if name.endswith(" "):
                return keep_space
            if name.endswith("."):
                return keep_dot
            return True
        return keeps

    def test_the_rules_are_the_ones_the_volume_enforces(self):
        probed = snap.probed_name_problem
        with unittest.mock.patch.object(snap.restore_names, "_volume_keeps_name", self._fat32_like()):
            fat32 = probed(self.tmp)
        self.assertIsNotNone(fat32.__call__("a:b.txt"))
        self.assertIsNotNone(fat32("dir/trail "))
        self.assertIsNotNone(fat32("dot."))
        self.assertIsNone(fat32("Normal name.txt"))
        # exFAT on Linux keeps a trailing space but still refuses a colon and drops a dot.
        with unittest.mock.patch.object(snap.restore_names, "_volume_keeps_name", self._fat32_like(keep_space=True)):
            exfat = probed(self.tmp)
        self.assertIsNone(exfat("trail "))
        self.assertIsNotNone(exfat("a:b"))
        # Debian mounts FAT with iocharset=ascii: café cannot be created at all.
        with unittest.mock.patch.object(
            snap.restore_names, "_volume_keeps_name", self._fat32_like(keep_space=True, keep_dot=True, keep_non_ascii=False)
        ):
            ascii_only = probed(self.tmp)
        self.assertIsNotNone(ascii_only("café.txt"))
        self.assertIsNone(ascii_only("cafe.txt"))
        # A volume that keeps all four has no rule at all: no extra git call, no listing.
        with unittest.mock.patch.object(
            snap.restore_names, "_volume_keeps_name",
            self._fat32_like(refuse_colon=False, keep_space=True, keep_dot=True, keep_non_ascii=True),
        ):
            self.assertIsNone(probed(self.tmp))

    def test_a_volume_that_counts_bytes_sets_aside_a_name_over_255_of_them(self):
        """fable-G7.1 (review 134c8af): 86 Thai letters are legal on NTFS and 258 bytes on ext4."""
        def ext4(folder, name):
            return len(name.encode("utf-8")) <= 255

        thai = "ก" * 86
        with unittest.mock.patch.object(snap.restore_names, "_volume_keeps_name", ext4):
            problem = snap.probed_name_problem(self.tmp)
        self.assertIsNotNone(problem)
        self.assertIsNotNone(problem(f"dir/{thai}.txt"))
        self.assertIsNone(problem("dir/" + "ก" * 80))
        with unittest.mock.patch.object(snap.restore_names, "_volume_keeps_name", lambda folder, name: True):
            self.assertIsNone(snap.probed_name_problem(self.tmp))     # NTFS and APFS: no rule

    def test_the_probe_names_its_file_in_bytes(self):
        """A ``str`` path with a non-ASCII letter raised ``UnicodeEncodeError`` (not ``OSError``)
        under an ASCII filesystem encoding and crashed every restore (found by the locale legs,
        ROADMAP Z39).  Asked of the volume in bytes, it cannot depend on what Python can encode."""
        seen = []
        real_open = os.open

        def recording(path, *args, **kwargs):
            seen.append(path)
            return real_open(path, *args, **kwargs)

        with unittest.mock.patch.object(snap.os, "open", recording):
            snap._volume_keeps_name(self.tmp, "probe-é")
        self.assertEqual(len(seen), 1)
        self.assertIsInstance(seen[0], bytes, "the probe must not hand Python a str path to encode")

    def test_a_real_volume_is_probed_and_leaves_nothing_behind(self):
        before = set(os.listdir(self.tmp))
        problem = snap.probed_name_problem(self.tmp)
        self.assertEqual(set(os.listdir(self.tmp)), before)
        if os.name != "nt":  # ext4, tmpfs, APFS hold all three
            self.assertTrue(problem is None or problem("plain.txt") is None)

    @unittest.skipIf(os.name == "nt", "Windows has fixed rules; the probe is for volumes under Linux and macOS")
    def test_a_restore_onto_a_volume_that_refuses_names_goes_around_them(self):
        """ROADMAP Z44: a restore onto FAT from Linux or macOS stopped at git's first
        ``unable to create file a:b.txt`` and left half a tree."""
        self._vault_with_twin_names("ok.txt", "a:b.txt", "trail ")
        with unittest.mock.patch.object(snap.restore_names, "_volume_keeps_name", self._fat32_like()):
            rc, out, err = self.restore_to(self.restored)
        self.assertEqual(rc, 3, out + err)          # two files are not on the disk
        self.assertIn("have names this volume cannot hold", out)
        self.assertIn("a:b.txt", out)
        self.assertEqual((self.restored / "ok.txt").read_bytes(), b"content of ok.txt\n")
        self.assertFalse((self.restored / "a:b.txt").exists())
        self.assertIn("2 unrepresentable name(s) excluded", out)

    def test_the_advice_for_links_written_as_text_fits_the_platform(self):
        """Developer Mode is Windows' fix; on FAT under Linux it sent a person to a setting
        that does not exist there (ROADMAP Z44, measured)."""
        self.assertIn("Developer Mode", snap.links_as_text_advice(windows=True))
        off = snap.links_as_text_advice(windows=False)
        self.assertNotIn("Developer Mode", off)
        self.assertIn("not FAT, exFAT or NTFS", off)
        self.assertEqual(snap.links_as_text_advice(), snap.links_as_text_advice(windows=os.name == "nt"))

    def test_a_twin_is_not_a_defect_whichever_spelling_the_byte_check_names(self):
        """Review 853a7a2 (sonnet G7.3): the byte check names the twin written last (``D/x.txt``),
        the listing the one that is missing (``d/x.txt``); only the exact spelling was removed
        from the defect list, so "report it" still printed beside the right warning."""
        names = ["D/x.txt", "d/x.txt", "plain.txt"]
        with unittest.mock.patch.object(snap.restore_names, "names_on_disk", return_value={"D/x.txt", "plain.txt"}),                 unittest.mock.patch.object(snap.restore_names, "snapshot_file_names", return_value=names),                 contextlib.redirect_stdout(io.StringIO()) as said:
            left = snap.report_names_not_restored_as_named(self.restored, "HEAD", set(), ["D/x.txt"])
        self.assertIn("share a name with another file", said.getvalue())
        self.assertEqual(left, [], "the twin that did land is a limit of the volume, not a defect")

    def test_a_volume_that_lists_names_decomposed_still_keeps_the_name_it_was_given(self):
        """Review 853a7a2 (sonnet G7.2): HFS+ and ZFS formD list ``é`` as ``e`` + U+0301; the byte
        comparison called the volume one without a UTF-8 charset and every non-ASCII name was set aside."""
        real = os.listdir

        def decomposed(path):
            return [unicodedata.normalize("NFD", name.decode("utf-8")).encode("utf-8") for name in real(path)]

        with unittest.mock.patch.object(snap.os, "listdir", decomposed):
            self.assertTrue(snap._volume_keeps_name(self.tmp, "grs-probe-1é"))

    def test_the_probe_deletes_only_names_it_made(self):
        """Review 8eb416b (glm E1): a name that appeared between the two listings is not ours."""
        real = os.listdir
        stranger = self.tmp / "someones-file.txt"

        def with_a_stranger(path):
            names = real(path)
            if not stranger.exists():
                stranger.write_bytes(b"keep me")
            return names

        with unittest.mock.patch.object(snap.os, "listdir", with_a_stranger):
            snap._volume_keeps_name(self.tmp, "grs-probe-2")
        self.assertEqual(stranger.read_bytes(), b"keep me")
        self.assertFalse((self.tmp / "grs-probe-2").exists())

    def test_the_listing_of_the_destination_is_read_in_bytes_off_windows(self):
        """Review 853a7a2 (sonnet G7.1): a ``str`` walk under an ASCII filesystem encoding lists
        a name with escaped bytes in place of the letter while the snapshot's names are decoded as UTF-8, so every
        non-ASCII file read as "not written under the name given"."""
        self.restored.mkdir(parents=True)

        def walking(root, onerror=None):
            if os.name != "nt":
                self.assertIsInstance(root, bytes)
            name = "café.txt"
            root = os.fspath(root)      # walk_long hands a Path on Windows
            yield root, [], [name.encode("utf-8") if isinstance(root, bytes) else name]

        with unittest.mock.patch.object(snap.os, "walk", walking):
            self.assertEqual(snap.names_on_disk(self.restored), {"café.txt"})

    def test_a_branch_the_remote_head_does_not_name_is_still_restored_around_unholdable_names(self):
        """Review 853a7a2 (sonnet G7.4): ``ls-tree <branch>`` failed for a branch that was only
        ``origin/<branch>``, the probe answered "nothing is unholdable" and a plain checkout stopped
        at git's first ``invalid path`` (Windows) and wrote nothing, which is what the probe is for."""
        self._vault_with_twin_names("ok.txt", "trail ")
        _git(self.remote, "symbolic-ref", "HEAD", "refs/heads/not-the-snapshot-branch")
        patch = (contextlib.nullcontext() if os.name == "nt"
                 else unittest.mock.patch.object(snap.restore_names, "_volume_keeps_name", self._fat32_like()))
        with patch:
            rc, out, err = self.restore_to(self.restored)
        self.assertEqual(rc, 3, out + err)          # something is not on the disk
        self.assertEqual((self.restored / "ok.txt").read_bytes(), b"content of ok.txt" + bytes([10]))
        self.assertIn("trail ", out)
        self.assertIn("cannot hold", out)

    def test_the_classifier_tells_a_twin_from_a_renamed_name(self):
        collided, renamed = snap.classify_missing_names(
            ["README", "readme", "a/dot.", "ok", "d/X", "D/x", "gone:"],
            {"readme", "ok", "D/x"},
            skip={"gone:"},
        )
        self.assertEqual(collided, ["README", "d/X"])
        self.assertEqual(renamed, ["a/dot."])

    def test_only_a_name_error_means_the_volume_refuses_the_name(self):
        """fable-G7.1 (review 9fe723f): no space, a quota or an I/O error said nothing about the
        name, yet set every colon, trailing-dot and non-ASCII file aside as unholdable."""
        import errno as errno_module
        folder = self.tmp / "probe-errors"
        folder.mkdir()
        for code, keeps in ((errno_module.EINVAL, False), (errno_module.ENOENT, False),
                            (errno_module.ENOSPC, True), (errno_module.EIO, True)):
            def refuse(*args, _code=code, **kwargs):
                raise OSError(_code, os.strerror(_code))
            with unittest.mock.patch.object(os, "open", refuse):
                self.assertEqual(snap._volume_keeps_name(folder, "grs-probe-x"), keeps, code)

    def test_folders_that_differ_only_by_case_are_merged_not_renamed(self):
        """Gemini C1/E2 (review 9fe723f): ``d/a.txt`` beside ``D/b.txt`` land in one folder; both
        are written, so neither is "a name the volume changed"."""
        self.assertEqual(
            snap.classify_missing_names(["d/a.txt", "D/b.txt"], {"d/a.txt", "d/b.txt"}), ([], []))

    def test_the_byte_check_names_a_file_whose_name_a_folder_holds(self):
        """W401: ``BUILD`` beside ``build/`` on a volume that folds case; the restore stopped and could not be continued."""
        repo = self.tmp / "folder-for-file"
        repo.mkdir()
        _git(repo, "init", "-q")
        for name, body in (("keep.txt", b"keep"), ("BUILD", b"rules")):
            (repo / name).write_bytes(body)
        _git(repo, "add", ".")
        _git(repo, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-q", "-m", "c")
        (repo / "BUILD").unlink()
        (repo / "BUILD").mkdir()
        self.assertEqual(snap.verify_restore(repo, "HEAD"), ["BUILD"])

    def test_the_byte_check_names_a_path_that_is_not_there_instead_of_failing_the_batch(self):
        """Gemini C1 (review 9fe723f): a folder that ignores case kept the file ``d`` and lost
        ``D/a.txt``; ``hash-object`` then failed the whole batch and the restore died with
        "could not hash the restored files" before the payload ran."""
        repo = self.tmp / "absent-path"
        repo.mkdir()
        _git(repo, "init", "-q")
        for name, body in (("keep.txt", b"keep"), ("gone.txt", b"gone")):
            (repo / name).write_bytes(body)
        _git(repo, "add", ".")
        _git(repo, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-q", "-m", "c")
        (repo / "gone.txt").unlink()
        self.assertEqual(snap.verify_restore(repo, "HEAD"), ["gone.txt"])
        (repo / "keep.txt").write_bytes(b"changed")
        self.assertEqual(sorted(snap.verify_restore(repo, "HEAD")), ["gone.txt", "keep.txt"])

    def test_a_file_and_a_folder_of_one_folded_name_are_a_collision(self):
        collided, renamed = snap.classify_missing_names(["d", "D/a.txt", "ok"], {"d", "ok"})
        self.assertEqual((collided, renamed), (["D/a.txt"], []))
        collided, renamed = snap.classify_missing_names(["d", "D/link"], {"D/link"})
        self.assertEqual((collided, renamed), (["d"], []))

    def test_a_decomposed_listing_is_not_a_missing_name(self):
        """HFS+ lists names decomposed: that is the same name, not an alarm."""
        composed = "café.txt"
        decomposed = "café.txt"
        self.assertEqual(snap.classify_missing_names([composed], {decomposed}), ([], []))

    def test_a_composed_and_a_decomposed_name_that_the_volume_writes_as_one_are_collided(self):
        """fable-S4-8, reproduced on macOS CI: both spellings read as present after NFC, so neither was collided
        and the byte check ended in "defect in the checkout"."""
        composed, decomposed = "café", "café"
        expected = [composed, decomposed, "plain"]
        self.assertEqual(snap.classify_missing_names(expected, {composed, "plain"}), ([composed, decomposed], []))
        self.assertEqual(snap.classify_missing_names(expected, {decomposed, "plain"}), ([composed, decomposed], []))

    def test_a_composed_and_a_decomposed_name_that_the_volume_keeps_apart_are_not_collided(self):
        composed, decomposed = "café", "café"
        self.assertEqual(snap.classify_missing_names([composed, decomposed], {composed, decomposed}), ([], []))

    def test_the_listing_leaves_out_the_git_directory_and_reads_names_as_listed(self):
        (self.restored / ".git").mkdir(parents=True)
        (self.restored / ".git" / "config").write_bytes(b"x")
        (self.restored / "sub").mkdir()
        (self.restored / "sub" / "f.txt").write_bytes(b"x")
        (self.restored / "top.txt").write_bytes(b"x")
        self.assertEqual(snap.names_on_disk(self.restored), {"sub/f.txt", "top.txt"})
        self.assertIsNone(snap.names_on_disk(self.restored / "absent"))

    @unittest.skipUnless(os.name == "nt", "extended_path is the identity elsewhere")
    def test_the_listing_reaches_a_folder_past_max_path(self):
        """gemini-4-hydrogen-2-G1.2 / fable-G0.3 (simulated: this machine may have long paths
        on): with them off the plain walk failed at the first long folder, the listing read as
        "cannot tell" and the name check was skipped without a word."""
        deep = self.restored / "a" / ("d" * 40)
        os.makedirs(snap.extended_path(deep))
        with open(snap.extended_path(deep / "lost.bin"), "wb") as handle:
            handle.write(b"x")
        limit = len(str(deep))
        real = os.scandir

        def scandir(path="."):
            text = os.fspath(path)
            if isinstance(text, str) and not text.startswith("\\\\?\\") and len(text) >= limit:
                raise FileNotFoundError(3, "simulated MAX_PATH", text)
            return real(path)

        with unittest.mock.patch.object(os, "scandir", scandir):
            names = snap.names_on_disk(self.restored)
        self.assertEqual(names, {"a/" + "d" * 40 + "/lost.bin"})

    @unittest.skipUnless(os.name == "nt", "extended_path is the identity elsewhere")
    def test_the_restored_file_count_reaches_a_folder_past_max_path(self):
        """gemini-4-hydrogen-S4-7: ``_restore`` counts what it wrote with ``walk_long``; with a plain ``os.walk`` a
        folder past MAX_PATH ended the walk silently and "restored N files" came out short (simulated, as above)."""
        deep = self.code / "a" / ("d" * 40)
        os.makedirs(snap.extended_path(deep))
        with open(snap.extended_path(deep / "lost.bin"), "wb") as handle:
            handle.write(b"x")
        self.assertEqual(self.snapshot("--remote", str(self.remote))[0], 0)
        shallow = self.restored / "a" / ("d" * 40)
        limit = len(str(shallow))
        real = os.scandir

        def scandir(path="."):
            text = os.fspath(path)
            if isinstance(text, str) and not text.startswith("\\\\?\\") and len(text) >= limit:
                raise FileNotFoundError(3, "simulated MAX_PATH", text)
            return real(path)

        with unittest.mock.patch.object(os, "scandir", scandir):
            rc, out, err = self.restore_to(self.restored)
        self.assertEqual(rc, 0, out + err)
        self.assertRegex(out, r"restored (\d+) files")
        count = int(re.search(r"restored (\d+) files", out).group(1))
        self.assertEqual(count, sum(len(names) for _f, _d, names in os.walk(snap.extended_path(self.restored))
                                    if ".git" not in _f))

    @unittest.skipUnless(sys.platform == "darwin", "needs a volume that treats a composed and a decomposed name as one")
    def test_a_unicode_twin_pair_written_as_one_file_is_a_collision_not_a_defect(self):
        """fable-S4-8, reproduced on macOS CI (the restore ended in "defect in the checkout" with rc 1)."""
        self._vault_with_twin_names("café", "café")
        rc, out, err = self.restore_to(self.restored)
        self.assertEqual(rc, 3 if "share a name with another file" in out else 0, out + err)          # merged: one of the two is not on the disk
        self.assertNotIn("defect in the checkout", out + err)
        listing = [n for n in os.listdir(self.restored) if n.startswith("caf")]
        if len(listing) == 1:                       # APFS: one file for the pair
            self.assertIn("share a name with another file", out)
            self.assertNotIn("verified byte-exact against", out)

    def test_a_pair_that_collides_is_warned_about_and_is_not_a_defect(self):
        self._vault_with_twin_names("README", "readme", "plain.txt")
        if not self._folds_case():
            # A case-sensitive destination keeps both; nothing to say.
            rc, out, err = self.restore_to(self.restored)
            self.assertEqual(rc, 0, out + err)
            self.assertTrue((self.restored / "README").is_file() and (self.restored / "readme").is_file())
            self.assertNotIn("share a name with another file", out)
            return
        rc, out, err = self.restore_to(self.restored)
        self.assertEqual(rc, 3, out + err)          # something is not on the disk
        self.assertIn("share a name with another file", out)
        self.assertNotIn("defect in the checkout", out + err)
        self.assertEqual((self.restored / "plain.txt").read_bytes(), b"content of plain.txt\n")
        kept = [n for n in ("README", "readme") if n in (p.name for p in self.restored.iterdir())]
        self.assertEqual(len(kept), 1, kept)

    def test_a_pair_with_the_same_bytes_still_qualifies_the_verified_line(self):
        """fable-G0.4: a case pair with identical bytes never enters the byte check's list, so
        the line ``verified byte-exact against`` stayed unqualified beside a missing file."""
        self._vault_with_twin_names("README", "readme", "plain.txt", same_bytes=True)
        if not self._folds_case():
            self.skipTest("this destination keeps both names: nothing is left out")
        rc, out, err = self.restore_to(self.restored)
        self.assertEqual(rc, 3, out + err)          # something is not on the disk
        self.assertIn("share a name with another file", out)
        self.assertIn("verified byte-exact for the files written", out)
        self.assertNotIn("verified byte-exact against", out)

    def test_a_name_the_volume_changed_is_reported_where_the_byte_check_cannot_see_it(self):
        """The check opens ``dot.``, which a FAT driver resolves to ``dot``: only a listing shows it."""
        self._vault_with_twin_names("keep.txt", "other.txt")
        rc, out, err = self.restore_to(self.restored)
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("were not written under the name", out)
        (self.restored / "other.txt").rename(self.restored / "other")   # the volume's doing, simulated
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            left = snap.report_names_not_restored_as_named(self.restored, "HEAD", set(), ["other.txt"])
        self.assertIn("were not written under the name", said.getvalue())
        self.assertIn("other.txt", said.getvalue())
        self.assertEqual(left, ["other.txt"], "a renamed name is a warning; the byte check still judges it")


class SymlinkVerificationTests(unittest.TestCase):
    """``verify_restore`` must judge a symlink by *its own* blob.

    A symlink is a tree entry of mode ``120000`` whose blob is the link
    target, and :func:`verify_restore` collects those entries into a list
    deliberately kept apart from the regular files'.  Reading that list as if
    it were parallel to the other one compared a link against an unrelated
    file's blob, so a correctly restored link was reported as a mismatch --
    and a mismatch aborts the restore -- while a tree holding nothing but
    symlinks raised IndexError outright.

    Both trees here are built with ``update-index --cacheinfo``, which records
    a ``120000`` entry *without* asking the OS for a symlink, so these cases
    run on every platform -- including the Windows CI runner, where a real
    symlink is not available.
    """

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="grs-symlink-"))
        self.addCleanup(remove_tree, self.tmp)

    def _repo_with(
        self, regular: dict[str, bytes], links: dict[str, str]
    ) -> pathlib.Path:
        """A committed repo holding the given files and ``120000`` entries.

        The links exist only in the index: ``--cacheinfo`` never touches the
        working tree, which is exactly the state a Windows checkout without
        ``core.symlinks`` leaves behind (a path that is not a link on disk).
        """
        repo = self.tmp / "repo"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main", ".")
        _git(repo, "config", "user.email", "dev@example.com")
        _git(repo, "config", "user.name", "Dev")
        for name, body in regular.items():
            (repo / name).write_bytes(body)
        _git(repo, "add", *regular)
        scratch = self.tmp / "scratch"
        for name, target in links.items():
            scratch.write_bytes(target.encode("utf-8", "surrogateescape"))
            sha = _git(repo, "hash-object", "-w", "--", str(scratch)).stdout.strip()
            # The comma form: the space-separated `--cacheinfo <mode> <sha>
            # <path>` spelling is rejected with "option `cacheinfo' takes no
            # value" on the git versions this project supports.
            _git(repo, "update-index", "--add", "--cacheinfo", f"120000,{sha},{name}")
        _git(repo, "commit", "-qm", "tree")
        return repo

    def test_a_tree_of_only_symlinks_does_not_raise(self):
        # The crash: `expected` (regular files) is empty while `symlinks` is
        # not, so indexing `expected` by the link's position raised IndexError
        # and no restore of such a tree could complete.
        #
        # The links have to be *readable* for the old code to reach the lookup
        # at all -- an unreadable one is reported and skipped -- so os.readlink
        # is patched to return the target the blobs hold: the tree as a POSIX
        # restore produces it, where every link is correct and the only thing
        # missing is a regular file to index.
        repo = self._repo_with({}, {"a": "target", "b": "target"})
        with unittest.mock.patch.object(os, "readlink", return_value="target"):
            self.assertEqual(snap.verify_restore(repo, "main"), [])

    def test_a_correctly_restored_link_matches_its_own_blob(self):
        # The regression, and the reason this is a bug rather than a doc fix:
        # with `expected` non-empty the old lookup used the *first regular
        # file's* blob for the link, so a link whose bytes on disk were right
        # was still reported -- and a report aborts the restore.
        #
        # os.readlink is what verify_restore uses to judge a link, so it is
        # patched to return the target the blob holds: the state a POSIX
        # restore produces.  The tree deliberately holds a regular file whose
        # blob differs from that target, because that file is what the old
        # positional lookup would have compared the link against.
        repo = self._repo_with({"data.txt": b"unrelated bytes\n"}, {"a": "target"})
        with unittest.mock.patch.object(os, "readlink", return_value="target"):
            self.assertEqual(snap.verify_restore(repo, "main"), [])
        with unittest.mock.patch.object(os, "readlink", return_value="somewhere else"):
            self.assertEqual(snap.verify_restore(repo, "main"), ["a"])

    def test_a_link_absent_from_the_working_tree_is_reported(self):
        # The Windows text-file case, and the one legitimate mismatch: the
        # entry is a link in the tree, but nothing readable as a link is on
        # disk.  verify_restore must still name it rather than pass silently.
        repo = self._repo_with({"data.txt": b"unrelated bytes\n"}, {"a": "target"})
        self.assertEqual(snap.verify_restore(repo, "main"), ["a"])

    @unittest.skipIf(_symlinks_round_trip(), "this machine can make links, so nothing is written as text")
    def test_a_whole_restore_goes_on_past_a_link_it_can_only_write_as_text(self):
        repo = self._repo_with({"data.txt": b"plain" + bytes([10])}, {"lnk": "data.txt"})
        _git(repo, "branch", "-m", "main", BRANCH)
        out, err = io.StringIO(), io.StringIO()
        into = self.tmp / "restored"
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = snap.main(["restore", "--remote", str(repo), "--into", str(into)])
        self.assertEqual(rc, 0, err.getvalue() + out.getvalue())
        self.assertIn("written as text files", out.getvalue())
        self.assertIn("lnk", out.getvalue())
        self.assertEqual((into / "data.txt").read_bytes(), b"plain" + bytes([10]))
        self.assertIn("(1 link(s) written as text)", out.getvalue())

    @unittest.skipUnless(os.name == "nt", "Windows changes the target")
    def test_a_target_that_windows_changes(self):
        """W803: git itself is asked what this system makes of a target; a link that somebody changed is still an error."""
        if not snap.restore_names.can_make_links(self.tmp):
            self.skipTest("this account cannot make links")
        targets = ("a:b.txt", "/usr/lib/../share/x", "/usr//lib/x", "/usr/./x", "/usr/x.", "C:/a/../b", "C:/a ", "//?/C:/x", "//srv/share/../x", "caf\udce9")
        repo = self._repo_with({"data.txt": b"plain\n"}, {f"l{n}": target for n, target in enumerate(targets)})
        names = [f"l{n}" for n in range(len(targets))]
        _git(repo, "config", "core.symlinks", "true")
        _git(repo, "checkout-index", "-f", "-a")
        self.assertEqual(snap.links_rewritten(repo, "main", names), names)
        from git_remote_seafile.snapshot import gitrun
        real = gitrun.git

        def git(git_dir, work_tree, args, **how):
            if "checkout-index" in args:
                how["stdin"] = "not there\0" + how["stdin"]
            return real(git_dir, work_tree, args, **how)
        with unittest.mock.patch.object(gitrun, "git", git):
            self.assertEqual(snap.links_rewritten(repo, "main", names), names)          # one that git cannot make says nothing of the others
        for name in names:
            (repo / name).unlink()
            os.symlink("evil.txt", repo / name)
        self.assertEqual(snap.links_rewritten(repo, "main", names), [])
        self.assertEqual([p.name for p in (repo / ".git").iterdir() if "probe" in p.name], [])

    def test_a_server_share_is_the_same_target(self):
        self.assertTrue(snap.link_text_equal(b"//srv/share", b"\\\\?\\UNC\\srv\\share", windows=True))
        self.assertFalse(snap.link_text_equal(b"//srv/other", b"\\\\?\\UNC\\srv\\share", windows=True))

    @unittest.skipUnless(os.name == "nt", "Windows changes the target")
    def test_a_restore_goes_on_past_a_link_whose_target_windows_changes(self):
        """W803, by the command."""
        if not snap.restore_names.can_make_links(self.tmp):
            self.skipTest("this account cannot make links")
        repo = self._repo_with({"data.txt": b"plain\n"}, {"lnk": "a:b.txt", "up": "/usr/lib/../share/x", "unc": "//srv/share", "good": "data.txt"})
        _git(repo, "branch", "-m", "main", BRANCH)
        out, err = io.StringIO(), io.StringIO()
        into = self.tmp / "restored"
        more = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.symlinks", "GIT_CONFIG_VALUE_0": "true"}
        with unittest.mock.patch.dict(os.environ, more), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = snap.main(["restore", "--remote", str(repo), "--into", str(into)])
            self.assertEqual(rc, 0, err.getvalue() + out.getvalue())
            self.assertIn("Windows cannot hold the target of 2 symbolic link(s) as it is in the snapshot and changed it, so these may lead elsewhere or nowhere: lnk, up.", out.getvalue())
            self.assertIn("verified byte-exact for the files written", out.getvalue())
            self.assertIn("(2 link(s) changed by Windows)", out.getvalue())
            self.assertEqual((into / "data.txt").read_bytes(), b"plain\n")
            sha = _git(into, "rev-parse", "HEAD").stdout.strip()
            ended = io.StringIO()
            with contextlib.redirect_stdout(ended):          # the end of one that was stopped in the large files
                snap.payload_restore._end_continued_restore(into, sha, 0, snap.restore_run.name_rewritten)
        self.assertIn("is complete", ended.getvalue())
        self.assertIn("Windows cannot hold the target of 2", ended.getvalue())

    def test_a_link_git_could_only_write_as_text_is_reported_not_fatal(self):
        """Windows without Developer Mode: the same class as a name it cannot hold.

        The vault is intact and the rest of the restore is verified, so one symlink must not
        fail the whole restore (and take ``--restore-drill`` with it) -- REVIEW.be01e37 deepseek D1.
        """
        repo = self._repo_with({"data.txt": b"unrelated bytes\n"}, {"a": "target"})
        (repo / "a").write_bytes(b"target")                      # what git writes without symlinks
        _git(repo, "config", "core.symlinks", "false")
        self.assertEqual(snap.links_written_as_text(repo, "main", ["a"]), ["a"])
        # Only a link: a regular file that differs is still a defect.
        self.assertEqual(snap.links_written_as_text(repo, "main", ["data.txt"]), [])
        # Only when git itself cannot make links, and only if the file holds the blob.
        (repo / "a").write_bytes(b"something else")
        self.assertEqual(snap.links_written_as_text(repo, "main", ["a"]), [])
        (repo / "a").write_bytes(b"target")
        _git(repo, "config", "core.symlinks", "true")
        self.assertEqual(snap.links_written_as_text(repo, "main", ["a"]), [])


@unittest.skipUnless(
    _symlinks_round_trip(), "this machine cannot round-trip a symlink"
)
class SymlinkSnapshotTests(_SnapshotFixture):
    """A real symlink survives a snapshot and comes back as a link.

    The unit cases above pin :func:`verify_restore` in isolation; these drive
    the whole tool, so the capture side (``git add`` recording ``120000``) and
    the restore side (``git checkout`` making a link) are covered too.  They
    skip where the platform cannot do either half.
    """

    def test_a_snapshot_records_a_symlink_as_a_120000_entry(self):
        os.symlink("README.md", self.code / "link.txt")
        rc, out, err = self.snapshot("--remote", str(self.remote))
        self.assertEqual(rc, 0, err)
        entry = _git(
            self.vault, "ls-tree", BRANCH, "--", "link.txt"
        ).stdout.split()
        self.assertEqual(entry[0], "120000")
        # The blob is the target *path*, not the target's contents.
        self.assertEqual(
            _git(self.vault, "cat-file", "blob", f"{BRANCH}:link.txt").stdout,
            "README.md",
        )

    def test_a_restored_symlink_is_not_reported_as_a_mismatch(self):
        os.symlink("README.md", self.code / "link.txt")
        self.snapshot("--remote", str(self.remote))
        rc, out, err = self.restore_to(self.restored)
        self.assertEqual(rc, 0, err)
        self.assertTrue((self.restored / "link.txt").is_symlink())
        self.assertEqual(os.readlink(self.restored / "link.txt"), "README.md")
        self.assertEqual(snap.verify_restore(self.restored, BRANCH), [])


class AnExcludeThatDidNothingTests(_SnapshotFixture):
    """A typo in ``--exclude`` uploads what was meant to stay, and nothing said so (W134, scan H4)."""

    def test_it_is_named_and_counts_as_a_warning(self):
        rc, out, err = self.snapshot("--exclude", "*.log", "--exclude", "app.log", "--exclude", "privte", "--exclude", "./", "--no-push", "--exit-warnings")
        said = out + err
        self.assertEqual(rc, 3, said)
        self.assertIn("--exclude 'privte' matched nothing", said)
        self.assertIn("--exclude './' matched nothing, so it left nothing out", said)
        self.assertIn("Warning: --exclude 'privte'", said)
        self.assertEqual(said.count("matched nothing"), 2, "app.log is the only file either of the first two matches: both did something")

    def test_a_remembered_one_stays_quiet_and_an_earlier_run_does_not_count_for_this_one(self):
        rc, out, err = self.snapshot("--exclude", "app.log", "--no-push")
        self.assertEqual(rc, 0, out + err)
        (self.code / "app.log").unlink()
        rc, out, err = self.snapshot("--no-push", "--exit-warnings")
        self.assertNotIn("matched nothing", out + err)
        rc, out, err = self.snapshot("--exclude", "app.log", "--no-push", "--exit-warnings")
        self.assertIn("Warning: --exclude 'app.log' matched nothing", out + err)          # it matched until now: news, once
        rc, out, err = self.snapshot("--exclude", "app.log", "--no-push", "--exit-warnings")
        self.assertIn("Note: --exclude 'app.log' matched nothing", out + err)

    def test_an_anchored_pattern_that_matched_does_not_hide_the_plain_one_that_did_not(self):
        """Round 8 (Opus F8): ``/build`` and ``build`` are two patterns; only the first matched."""
        import io
        import contextlib
        from git_remote_seafile.snapshot import prewrite, stage
        stage.MATCHED.clear()
        found = prewrite.AnchoredExclude("build")
        self.assertTrue(stage.is_left_out("build/x.js", [found]))
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            stage.warn_unmatched([("build", "build", True), ("/build", found, True)])
        self.assertIn("--exclude 'build' matched nothing", said.getvalue())
        self.assertNotIn("--exclude '/build'", said.getvalue())
        stage.MATCHED.clear()

    def test_a_memory_that_cannot_be_written_is_said(self):
        from unittest import mock
        self.assertEqual(self.snapshot("--no-push")[0], 0)
        from git_remote_seafile import git_util
        from git_remote_seafile.snapshot import stage
        real = git_util.write_atomic

        def denied(path, *args, **kwargs):
            if path.name == stage._NOTED:
                raise PermissionError("denied")
            return real(path, *args, **kwargs)

        with mock.patch("git_remote_seafile.git_util.write_atomic", denied):
            rc, out, err = self.snapshot("--exclude", "nothing-here", "--no-push")
        self.assertIn("what was said about unmatched excludes could not be remembered", out + err)

    def test_a_no_push_run_writes_no_setting(self):
        """Round 8 (R5-5a): the memory of what was said lived in ``.git/config``, which ``--no-push`` must never touch."""
        self.assertEqual(self.snapshot("--no-push")[0], 0)
        config = self.vault / ".git" / "config"
        before = config.read_bytes()
        rc, out, err = self.snapshot("--exclude", "nothing-here", "--no-push")
        self.assertIn("matched nothing", out + err)
        self.assertEqual(config.read_bytes(), before)

    def test_a_standing_command_line_warns_once_and_then_only_notes(self):
        """A scheduled run repeats its flags: a defensive exclude with nothing to match must not fail the job every night."""
        (self.code / ".env").unlink()          # no other warning in this tree, so the exit code is the exclude's
        line = ("--exclude", "nothing-here", "--exclude", "dist", "--exclude", "node_modules", "--no-push", "--exit-warnings")
        rc, out, err = self.snapshot(*line)
        self.assertEqual(rc, 3, out + err)
        for _night in range(2):
            rc, out, err = self.snapshot(*line)
            self.assertEqual(rc, 0, out + err)
            self.assertIn("Note: --exclude 'nothing-here' matched nothing", out + err)


    def test_status_names_it_too(self):
        snap.ensure_vault(self.vault, BRANCH)
        _git(self.vault, "config", "snapshot.mtimes", "0")
        rc, out, err = self.snapshot("--no-push")          # no change records: status compares nothing, and still says it
        self.assertEqual(rc, 0, out + err)
        rc, out, err = self.run_tool("status", "--source", self.code, "--vault", self.vault, "--exclude", "privte", "--exit-warnings")
        self.assertIn("--exclude 'privte' matched nothing", out + err)


class APayloadOptionThatDidNothingTests(_SnapshotFixture):
    """The command line refuses the options that contradict it; a remote or a vault that turns the mode off was not looked at (scan G4)."""

    def test_it_is_named_when_the_remote_leaves_large_file_mode_off(self):
        rc, out, err = self.snapshot("--remote", self.remote, "--payload-skip-changing", "--exit-warnings")
        said = out + err
        self.assertNotIn("Warning: --payload", said)          # a note: nothing is at risk, and a standing command line repeats it
        self.assertIn("--payload-skip-changing did nothing", said)


class ExcludeMatchingTests(unittest.TestCase):
    """The matcher behind --exclude, independent of git and of a filesystem."""

    def test_a_bare_name_matches_any_depth(self):
        for path in (
            "node_modules/x.js",
            "pkg/node_modules/y.js",
            "a/b/node_modules/z.js",
        ):
            with self.subTest(path=path):
                self.assertTrue(snap.exclude_matches(path, "node_modules"))

    def test_a_bare_name_does_not_match_a_longer_component(self):
        self.assertFalse(snap.exclude_matches("my_node_modules/x.js", "node_modules"))

    def test_a_wildcard_crosses_separators(self):
        self.assertTrue(snap.exclude_matches("a/b/c.pyc", "*.pyc"))

    def test_a_trailing_slash_is_ignored(self):
        self.assertTrue(snap.exclude_matches("pkg/dist/x.js", "dist/"))

    def test_an_unrelated_name_does_not_match(self):
        self.assertFalse(snap.exclude_matches("src/main.py", "dist"))

    def test_an_empty_pattern_matches_nothing(self):
        self.assertFalse(snap.exclude_matches("anything", "  "))


class RemoteNormalisationTests(unittest.TestCase):
    """``--remote`` comparison has to be loose, and in the safe direction."""

    def test_a_trailing_slash_and_git_are_ignored(self):
        self.assertEqual(
            snap.normalise_remote("seafile://code/lib.git/"),
            snap.normalise_remote("seafile://code/lib"),
        )

    def test_the_scheme_case_is_ignored(self):
        self.assertEqual(
            snap.normalise_remote("Seafile://code/lib"),
            snap.normalise_remote("seafile://code/lib"),
        )

    def test_different_libraries_do_not_collide(self):
        self.assertNotEqual(
            snap.normalise_remote("seafile://code/lib"),
            snap.normalise_remote("seafile://code/lib-vault"),
        )


class DefaultsTests(_SnapshotFixture):
    """Every option resolves on its own, most-specific-first."""

    def test_source_defaults_to_the_working_directory(self):
        previous = os.getcwd()
        os.chdir(self.code)
        try:
            rc, out, err = self.run_tool("--vault", self.vault, "--dry-run")
        finally:
            os.chdir(previous)
        self.assertEqual(rc, 0, err)
        # The tool resolves paths; CI temp dirs come back canonicalized
        # (/var -> /private/var on macOS, RUNNER~1 -> the long name on
        # Windows), so compare resolved forms rather than raw spellings.
        self.assertIn(f"source : {self.code.resolve()}", out)
        self.assertIn("vault  :", out)

    def test_a_positional_source_works_like_the_flag(self):
        rc, out, err = self.run_tool(str(self.code), "--vault", self.vault, "--dry-run")
        self.assertEqual(rc, 0, err)
        # Same canonicalization as above: resolve() on both sides.
        self.assertIn(f"source : {self.code.resolve()}", out)

    def test_two_different_sources_are_refused(self):
        other = self.tmp / "other"
        other.mkdir()
        rc, _, err = self.run_tool(
            str(other), "--source", self.code, "--vault", self.vault
        )
        self.assertEqual(rc, snap.EXIT_USAGE)
        self.assertIn("two different sources", err)

    def test_the_vault_defaults_to_a_sibling_of_the_source(self):
        self.assertEqual(
            snap.default_vault_for(pathlib.Path("/code/myproject")),
            pathlib.Path("/code/myproject-vault"),
        )

    def test_the_remote_is_derived_from_the_source_seafile_remote(self):
        _git(self.code, "remote", "add", "origin", "seafile://code/myproject.git")
        # fetch_remote_tip is stubbed because a dry run still fetches the real
        # base: with the derived seafile:// remote that means spawning the real
        # helper with real (or absent) credentials -- on the dev machine this
        # test was quietly talking to the actual Seafile server, and on CI the
        # helper aborted with no credentials at all.  What is under test is the
        # derivation, not the fetch; the fetch is covered by the multi-machine
        # tests against a local remote.
        with unittest.mock.patch.object(snap.branches, "fetch_remote_tip", return_value=None):
            rc, out, err = self.run_tool(
                "--source", self.code, "--vault", self.vault, "--dry-run"
            )
        self.assertEqual(rc, 0, err)
        self.assertIn("seafile://code/myproject.git-vault", out)

    def test_a_derived_destination_is_announced_as_the_code_library(self):
        _git(self.code, "remote", "add", "origin", "seafile://team/app")
        args = snap.parse_args(["--source", str(self.code), "--vault", str(self.vault)])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            _src, _vault, remote, *_rest = snap.resolve_snapshot_settings(args)
        self.assertEqual(remote, "seafile://team/app-vault")
        self.assertIn("same library as your code", out.getvalue())
        self.assertIn("--remote", out.getvalue())
        # an explicit --remote is not second-guessed
        args = snap.parse_args(["--source", str(self.code), "--vault", str(self.vault),
                                "--remote", "seafile://private/mine"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            snap.resolve_snapshot_settings(args)
        self.assertNotIn("same library as your code", out.getvalue())

    def test_a_second_seafile_remote_makes_derivation_give_up(self):
        # Two is ambiguous; guessing wrong files a whole-tree backup somewhere
        # the user did not choose, so it is better to push nothing.
        _git(self.code, "remote", "add", "a", "seafile://code/one")
        _git(self.code, "remote", "add", "b", "seafile://code/two")
        self.assertIsNone(snap.derive_vault_remote(self.code))

    def test_a_non_seafile_remote_derives_nothing(self):
        _git(self.code, "remote", "add", "origin", "https://github.com/x/y.git")
        self.assertIsNone(snap.derive_vault_remote(self.code))

    def test_a_subfolder_of_the_repository_derives_nothing(self):
        # git finds the enclosing repo's remote from a subfolder; deriving from
        # it would push a snapshot of the folder onto the whole repo's vault.
        _git(self.code, "remote", "add", "origin", "seafile://code/app")
        sub = self.code / "report"
        sub.mkdir()
        self.assertEqual(snap.derive_vault_remote(self.code), "seafile://code/app-vault")
        self.assertIsNone(snap.derive_vault_remote(sub))


class SubfolderSourceTests(_SnapshotFixture):
    """A snapshot is of the repository, wherever in it the command is run."""

    def setUp(self):
        super().setUp()
        self.sub = self.code / "report"
        self.sub.mkdir()
        (self.sub / "r.txt").write_text("r", encoding="utf-8")

    def test_the_toplevel_is_the_repository_root(self):
        self.assertEqual(snap.repo_toplevel(self.sub), self.code.resolve())
        self.assertEqual(snap.repo_toplevel(self.code), self.code.resolve())
        self.assertIsNone(snap.repo_toplevel(self.tmp))

    def test_running_from_a_subfolder_snapshots_the_whole_repository(self):
        previous = os.getcwd()
        os.chdir(self.sub)
        try:
            args = snap.parse_args(["--dry-run"])
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                source, vault, *_rest = snap.resolve_snapshot_settings(args)
        finally:
            os.chdir(previous)
        self.assertEqual(source, self.code.resolve())
        self.assertEqual(vault, self.code.resolve().with_name(self.code.name + "-vault"))
        self.assertIn("snapshotting the whole repository", out.getvalue())

    def test_an_explicit_subfolder_source_is_refused(self):
        rc, _out, err = self.run_tool("--source", self.sub, "--vault", self.vault)
        self.assertEqual(rc, 1)
        self.assertIn("subfolder of the repository", err)
        self.assertIn(str(self.code.resolve()), err)

    def test_a_vault_that_remembers_a_subfolder_keeps_working(self):
        # Made before roots were resolved: the vault's own memory is a default
        # that worked, so it is honoured rather than turned into an error.
        _git(self.vault.parent, "init", "-q", str(self.vault))
        _git(self.vault, "config", "--local", "snapshot.source", str(self.sub.resolve()))
        args = snap.parse_args(["--source", str(self.sub), "--vault", str(self.vault)])
        source, _vault, *_rest = snap.resolve_snapshot_settings(args)
        self.assertEqual(source, self.sub.resolve())


class VaultMemoryTests(_SnapshotFixture):
    """The vault is where the second run's defaults come from."""

    def test_settings_are_remembered_and_a_bare_re_run_repeats_them(self):
        self.snapshot("--remote", self.remote, "--exclude", "dist")
        # A second run with no remote and no excludes at all: both come back
        # from the vault's own config.
        rc, out, err = self.run_tool("--source", self.code, "--vault", self.vault)
        self.assertEqual(rc, 0, err)
        self.assertIn("push", out.lower())
        self.assertNotIn("dist/bundle.js", self.tree())

    def test_an_explicit_flag_overrides_what_the_vault_remembers(self):
        self.snapshot("--remote", self.remote, "--exclude", "dist")
        # --no-push wins over the remembered remote for THIS run...
        rc, out, err = self.run_tool(
            "--source", self.code, "--vault", self.vault, "--no-push"
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("kept locally", out)
        # ...but it is a per-run override, not a clearing: the scheduled job's
        # remote survives, and a bare re-run still pushes.  (A regression here
        # erased the memory, and this test still passed -- it only looked at
        # the run that did the damage.)
        self.assertEqual(
            snap._read_config_key(self.vault / ".git", "snapshot.remote"),
            str(self.remote),
        )
        rc, out, err = self.run_tool("--source", self.code, "--vault", self.vault)
        self.assertEqual(rc, 0, err)
        self.assertIn("push", out.lower())

    def test_no_push_suppresses_a_remembered_code_remote_too(self):
        # --no-push promises "pushes nothing"; a remembered --code-remote is
        # also a push, and it used to fire anyway.  The remote must accept the
        # first push, or the run aborts before it can remember anything.
        origin = self.tmp / "code-origin.git"
        _git(self.tmp, "init", "-q", "--bare", str(origin))
        _git(self.code, "remote", "add", "origin", str(origin))
        _git(self.code, "push", "-q", "-u", "origin", "main")
        snap.ensure_vault(self.vault, BRANCH)
        _git(self.vault, "config", "snapshot.coderemote", "origin")
        self.snapshot()
        self.assertEqual(
            snap._read_config_key(self.vault / ".git", "snapshot.coderemote"),
            "origin",
        )
        rc, out, err = self.run_tool(
            "--source", self.code, "--vault", self.vault, "--no-push"
        )
        self.assertEqual(rc, 0, err)
        self.assertNotIn("pushing source repo", out)
        self.assertIn("kept locally", out)

    def test_a_no_push_run_changes_no_remembered_setting(self):
        """Review 4f1cdd4 (glm-5.3 G1.1): SNAPSHOT.md section 4 promises that ``--no-push``
        "changes no remembered setting", but ``--exclude`` and ``--branch`` were written
        back, so a one-off local run narrowed the next scheduled backup.  The vault's
        config must be byte-for-byte what it was, and the next bare run must capture the
        whole tree again."""
        self.assertEqual(self.snapshot("--remote", self.remote)[0], 0)
        config = self.vault / ".git" / "config"
        before = config.read_bytes()
        (self.code / "src").mkdir(exist_ok=True)
        (self.code / "src" / "kept.txt").write_bytes(b"one\n")
        # Review 06cc623 (gemini G4.1a): a new credential-looking file, and a profile
        # the data would change, were written too -- the first must still be warned
        # about by the first push.
        (self.code / "id_rsa").write_bytes(b"-----BEGIN OPENSSH PRIVATE KEY-----\n")
        (self.code / "bulk.dat").write_bytes(os.urandom(3 * 1024 * 1024))
        # A small "large tree" bar, so the profile is sampled again on this run.
        with unittest.mock.patch.object(snap.profile, "_PROFILE_MIN_TREE_BYTES", 1024):
            rc, out, err = self.snapshot("--no-push", "--exclude", "src", "--branch", "side",
                                         "--default-excludes")
        self.assertEqual(rc, 0, err)
        self.assertIn("id_rsa", out)
        self.assertEqual(config.read_bytes(), before, "a --no-push run wrote a setting")
        rc, out, err = self.snapshot("--remote", self.remote)
        self.assertEqual(rc, 0, err)
        self.assertIn("src/kept.txt", self.tree())
        self.assertIn("id_rsa", out, "the push was not warned about the new key file")

    def test_a_dry_run_does_not_write_the_remembered_settings(self):
        self.snapshot("--dry-run", "--remote", self.remote)
        self.assertEqual(snap._read_config_key(self.vault / ".git", "snapshot.remote"), "")


class RunLiveTests(unittest.TestCase):
    """gemini-4-hydrogen-E4 (review 134c8af): a live run read stdout only after the child exited."""

    def _live(self, code, **kw):
        return snap._run(["git", "-c", f'alias.x=!"{pathlib.Path(sys.executable).as_posix()}" -c "{code}"', "x"], stall_limit=60.0, live_stderr=True, text=True, **kw)

    def test_a_child_that_writes_more_than_a_pipe_holds_does_not_hang_the_run(self):
        started = time.monotonic()
        done = self._live("import sys; sys.stdout.write('x' * 300000)")
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(len(done.stdout), 300000)

    def test_input_reaches_the_child_and_stderr_is_still_collected(self):
        done = self._live(
            "import sys; d = sys.stdin.read(); sys.stdout.write(d.upper()); sys.stderr.write('e')",
            input="abc")
        self.assertEqual(done.stdout, "ABC")
        self.assertEqual(done.stderr, "e")


class VaultSourceGuardTests(_SnapshotFixture):
    """A vault remembers its source; pointing it elsewhere is refused."""

    def test_a_vault_refuses_a_different_source(self):
        self.snapshot()  # records this source in the vault
        other = self.tmp / "elsewhere"
        shutil.copytree(self.code, other)
        rc, _, err = self.run_tool("--source", other, "--vault", self.vault)
        self.assertEqual(rc, 1)
        self.assertIn("belongs to a different source", err)

    def test_a_vault_that_only_ever_ran_with_no_push_refuses_a_different_source_too(self):
        """fable-E4 (review 134c8af): ``--no-push`` recorded nothing, so the second tree went onto
        the same chain as a snapshot that deleted every file of the first."""
        rc, out, err = self.run_tool("--source", self.code, "--vault", self.vault, "--no-push")
        self.assertEqual(rc, 0, err)
        self.assertIn("--no-push: snapshot kept locally", out)      # fable-G4.1
        self.assertNotIn("pass --remote", out)
        recorded = snap._read_config_key(self.vault / ".git", "snapshot.source")
        # the tool records the resolved path (macOS /private/var, Windows 8.3 names)
        self.assertEqual(pathlib.Path(recorded).resolve(), self.code.resolve())
        other = self.tmp / "elsewhere-nopush"
        shutil.copytree(self.code, other)
        rc, _, err = self.run_tool("--source", other, "--vault", self.vault, "--no-push")
        self.assertEqual(rc, 1)
        self.assertIn("belongs to a different source", err)


class BareRunTests(_SnapshotFixture):
    """The opt-in junk list, and a cron-safe bare run."""

    def test_default_excludes_can_be_opted_into(self):
        rc, out, err = self.run_tool(
            "--source", self.code, "--vault", self.vault, "--default-excludes"
        )
        self.assertEqual(rc, 0, err)
        tree = self.tree()
        self.assertNotIn("node_modules/pkg/a.js", tree)
        self.assertNotIn("dist/bundle.js", tree)
        self.assertIn("README.md", tree)  # ordinary files are untouched

    def test_default_excludes_never_drop_source_the_repository_tracks(self):
        """``build`` is a guess about reproducible output; the user's own repository
        knows ``tools/build/make.py`` is committed source.  A restore of a backup
        without it would not reconstitute the working directory."""
        (self.code / "tools" / "build").mkdir(parents=True)
        (self.code / "tools" / "build" / "make.py").write_bytes(b"print('build')\n")
        _git(self.code, "add", "tools/build/make.py")
        _git(self.code, "commit", "-qm", "tracked build dir")
        rc, out, err = self.run_tool(
            "--source", self.code, "--vault", self.vault, "--default-excludes"
        )
        self.assertEqual(rc, 0, err)
        tree = self.tree()
        self.assertIn("tools/build/make.py", tree)
        self.assertIn("keeps 'tools/build' for this run", out)
        self.assertIn("the source's own git repository tracks 'tools/build/make.py'", out)
        # the rest of the list still applies, and untracked output is still left out
        self.assertNotIn("node_modules/pkg/a.js", tree)
        self.assertNotIn("dist/bundle.js", tree)

    def test_default_excludes_keep_a_project_with_its_code_in_lib_that_is_a_virtualenv_too(self):
        """W696: ``python -m venv .`` in a project laid out as ``lib/`` and ``bin/``: the code nobody had committed was left out."""
        for number, lib in enumerate(("lib", "Lib")):
            project = self.code / f"proj{number}"
            (project / lib / "site-packages").mkdir(parents=True)
            (project / "pyvenv.cfg").write_bytes(b"home = x\n")
            (project / lib / "mycode.py").write_bytes(b"x = 1\n")
        rc, out, err = self.run_tool("--source", self.code, "--vault", self.vault, "--default-excludes")
        self.assertEqual(rc, 0, err)
        self.assertEqual(len([path for path in self.tree() if path.endswith("mycode.py")]), 2)
        self.assertIn("also lib/mycode.py, which no virtualenv makes", out)

    def test_default_excludes_keep_a_virtualenv_shaped_folder_that_holds_committed_files(self):
        """Review of the classes K (W161): a committed test fixture with a ``pyvenv.cfg`` was dropped with no more than a count; the guide says committed files are kept."""
        fixture = self.code / "tests" / "fixture_env"
        fixture.mkdir(parents=True)
        (fixture / "pyvenv.cfg").write_bytes(b"home = x\n")
        (fixture / "fixture.py").write_bytes(b"x = 1\n")
        _git(self.code, "add", "tests/fixture_env")
        _git(self.code, "commit", "-qm", "a fixture that looks like a virtualenv")
        rc, out, err = self.run_tool("--source", self.code, "--vault", self.vault, "--default-excludes")
        self.assertEqual(rc, 0, err)
        tree = self.tree()
        self.assertIn("tests/fixture_env/pyvenv.cfg", tree)
        self.assertIn("tests/fixture_env/fixture.py", tree)
        self.assertIn("keeps 'tests/fixture_env' for this run", out)

    def test_default_excludes_keep_a_build_folder_that_is_its_own_repository(self):
        """Review of the classes K (W161): git ignores ``build/``, and a repository inside it holds a committed ``deploy.sh`` that only that repository knows."""
        (self.code / ".gitignore").write_bytes(b"node_modules/\n*.log\n.env\ndist/\nbuild/\n")
        inner = self.code / "build"
        inner.mkdir()
        _git(inner, "init", "-q", "-b", "main", ".")
        _git(inner, "config", "user.email", "dev@example.com")
        _git(inner, "config", "user.name", "Dev")
        (inner / "deploy.sh").write_bytes(b"echo deploy\n")
        _git(inner, "add", "deploy.sh")
        _git(inner, "commit", "-qm", "deploy")
        rc, out, err = self.run_tool("--source", self.code, "--vault", self.vault, "--default-excludes")
        self.assertEqual(rc, 0, err)
        self.assertIn("build/deploy.sh", self.tree())
        self.assertIn("keeps 'build' for this run", out)

    @unittest.skipUnless(os.name == "nt", "a junction is a Windows reparse point")
    def test_a_junction_inside_a_nested_repository_is_said(self):
        """Review of the classes K (W162): the outer tree's junctions were warned about, a nested repository's were dropped in silence."""
        inner = self.code / "sub"
        inner.mkdir()
        _git(inner, "init", "-q", "-b", "main", ".")
        _git(inner, "config", "user.email", "dev@example.com")
        _git(inner, "config", "user.name", "Dev")
        (inner / "s.txt").write_bytes(b"s\n")
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "precious.txt").write_bytes(b"p\n")
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(inner / "data"), str(elsewhere)], capture_output=True, text=True)
        if made.returncode != 0:
            self.skipTest("no junction could be made here")
        rc, out, err = self.run_tool("--source", self.code, "--vault", self.vault)
        self.assertEqual(rc, 0, err)
        self.assertIn("sub/s.txt", self.tree())
        self.assertNotIn("sub/data/precious.txt", self.tree())
        self.assertIn("inside a nested repository are Windows junctions and were not captured", out)
        self.assertIn("sub/data", out)

    def _repo_with(self, folder: pathlib.Path, **files: str) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        _git(folder, "init", "-q", "-b", "main", ".")
        _git(folder, "config", "user.email", "dev@example.com")
        _git(folder, "config", "user.name", "Dev")
        for name, text in files.items():
            (folder / name.replace("__", "/")).parent.mkdir(parents=True, exist_ok=True)
            (folder / name.replace("__", "/")).write_bytes(text.encode())
        _git(folder, "add", ".")
        _git(folder, "commit", "-qm", "files")

    def test_a_walk_that_ran_out_of_time_says_why_it_keeps_the_names(self):
        from unittest import mock
        from git_remote_seafile.snapshot import embedded
        with mock.patch.object(embedded, "embedded_tracked_paths_walk", return_value=[embedded.CANNOT_TELL]):
            rc, out, err = self.run_tool("--source", self.code, "--vault", self.vault, "--default-excludes", "--no-push")
        self.assertIn("Note: --default-excludes keeps 'node_modules' for this run: the repositories inside the source could not all be looked through (the walk ran out of time, or git would not read one: a Warning above says which), so it cannot be told what they track", out + err)
        self.assertIn("node_modules/pkg/a.js", self.tree())

    def test_default_excludes_keep_what_a_repository_two_levels_down_committed(self):
        """Round 8 (R5-4b): the walk stopped at the first repository, which does not list the ones inside it."""
        self._repo_with(self.code / "proj" / "vendor" / "sub", node_modules__keep_js="x\n", build__app_py="y\n")
        self._repo_with(self.code / "proj", readme_txt="r\n")
        (self.code / "proj" / ".gitignore").write_bytes(b"vendor/\n")
        rc, out, err = self.run_tool("--source", self.code, "--vault", self.vault, "--default-excludes")
        self.assertEqual(rc, 0, err)
        tree = self.tree()
        self.assertIn("proj/vendor/sub/node_modules/keep_js", tree)
        self.assertIn("proj/vendor/sub/build/app_py", tree)

    def test_default_excludes_keep_a_repository_that_lives_inside_node_modules(self):
        """Round 8 (R5-4c): ``node_modules`` was skipped by the walk, and a checkout in it was dropped with the rest."""
        self._repo_with(self.code / "node_modules" / "my-pkg", index_js="module.exports = 1\n")
        # A second directory guard keeps the package even when the walk
        # forgets its files. Check the paths Git actually gave the walk.
        from git_remote_seafile.snapshot import embedded
        self.assertIn("node_modules/my-pkg/index_js", embedded.embedded_tracked_paths_walk(self.code))
        rc, out, err = self.run_tool("--source", self.code, "--vault", self.vault, "--default-excludes")
        self.assertEqual(rc, 0, err)
        self.assertIn("node_modules/my-pkg/index_js", self.tree())
        self.assertIn("keeps 'node_modules' for this run", out)

    def test_a_walk_that_runs_out_of_time_keeps_what_it_could_have_dropped(self):
        from unittest import mock
        from git_remote_seafile.snapshot import embedded
        with mock.patch.object(embedded.time, "monotonic", side_effect=[0.0, 1000.0, 1000.0, 1000.0]):
            self.assertIn(embedded.CANNOT_TELL, embedded.embedded_tracked_paths_walk(self.code, budget=1.0))

    def test_a_source_that_is_a_folder_of_a_repository_keeps_its_build_folder(self):
        """Round 8 (R5-4a): ``(source / ".git").exists()`` is false for a folder of a repository, so a ``Makefile`` made ``build/`` "reproducible"."""
        self._repo_with(self.code / "monorepo", apps__web__Makefile="all:\n", apps__web__build__app_py="z\n")
        (self.code / "monorepo" / ".gitignore").write_bytes(b"node_modules/\n")
        source = self.code / "monorepo" / "apps" / "web"
        from git_remote_seafile.snapshot import first_run
        self.assertFalse(first_run.is_reproducible_directory(source, "build"))

    def test_a_nested_repository_an_exclude_covers_is_named(self):
        inner = self.code / "vendor"
        inner.mkdir()
        _git(inner, "init", "-q", "-b", "main", ".")
        _git(inner, "config", "user.email", "dev@example.com")
        _git(inner, "config", "user.name", "Dev")
        (inner / "lib.c").write_bytes(b"int x;\n")
        _git(inner, "add", "lib.c")
        _git(inner, "commit", "-qm", "lib")
        rc, out, err = self.run_tool("--source", self.code, "--vault", self.vault, "--exclude", "vendor")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("vendor/lib.c", self.tree())
        self.assertIn("1 nested repository left out by an exclude, files and all: vendor", out)

    def test_an_explicit_exclude_of_a_tracked_path_is_still_honoured(self):
        (self.code / "tools" / "build").mkdir(parents=True)
        (self.code / "tools" / "build" / "make.py").write_bytes(b"print('build')\n")
        _git(self.code, "add", "tools/build/make.py")
        _git(self.code, "commit", "-qm", "tracked build dir")
        rc, out, err = self.run_tool(
            "--source", self.code, "--vault", self.vault, "--default-excludes",
            "--exclude", "build",
        )
        self.assertEqual(rc, 0, err)
        self.assertNotIn("tools/build/make.py", self.tree())

    def test_verbose_output_is_not_a_requirement(self):
        # A bare run must be quiet enough for cron: one summary, and no traceback.
        rc, out, err = self.run_tool(
            "--source", self.code, "--vault", self.vault, "--dry-run"
        )
        self.assertEqual(rc, 0, err)
        self.assertNotIn("Traceback", out + err)


class VaultBranchTests(_SnapshotFixture):
    """The vault's initial branch is the tool's choice, and it is named portably.

    ``ensure_vault`` used ``git init -b <branch>``, which is Git 2.28; the tool
    is documented to run on Git 2.20, so the branch is named with
    ``symbolic-ref`` on the unborn HEAD instead.  That is the same operation on
    every version -- the initial branch is only a symref -- so these pin the
    observable contract rather than the command used to reach it.
    """

    def test_the_vault_starts_on_the_requested_branch(self):
        vault = self.tmp / "named-vault"
        snap.ensure_vault(vault, "custom-name")
        proc = _git(vault, "symbolic-ref", "HEAD")
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "refs/heads/custom-name")

    def test_a_slash_in_the_branch_name_survives(self):
        # `refs/heads/team/audit` is a legal branch; naming it must not be
        # flattened to a single component by the plumbing.
        vault = self.tmp / "nested-vault"
        snap.ensure_vault(vault, "team/audit")
        proc = _git(vault, "symbolic-ref", "HEAD")
        self.assertEqual(proc.stdout.strip(), "refs/heads/team/audit")

    def test_an_existing_vault_keeps_its_branch(self):
        # A second call must be a no-op: it returns the same git dir and does
        # not re-point HEAD, so a vault already on its branch stays there.
        vault = self.tmp / "existing-vault"
        git_dir = snap.ensure_vault(vault, "snapshot")
        again = snap.ensure_vault(vault, "other-name")
        self.assertEqual(git_dir, again)
        proc = _git(vault, "symbolic-ref", "HEAD")
        self.assertEqual(proc.stdout.strip(), "refs/heads/snapshot")


class ArgumentValidationTests(unittest.TestCase):
    """Flags that used to be silently ignored now say so."""

    def run_tool(self, *argv: object) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = snap.main([str(a) for a in argv])
        return rc, out.getvalue(), err.getvalue()

    def test_ref_without_restore_is_refused(self):
        # The sharp one: without this, a run meant to restore an old snapshot
        # quietly takes a new one instead.
        rc, _, err = self.run_tool("--ref", "snapshot~3")
        self.assertEqual(rc, snap.EXIT_USAGE)
        self.assertIn("--ref does not apply to snapshot", err)

    def test_into_without_restore_is_refused(self):
        rc, _, err = self.run_tool("--into", "C:/tmp/x")
        self.assertEqual(rc, snap.EXIT_USAGE)
        self.assertIn("--into does not apply to snapshot", err)

    def test_no_push_and_remote_together_are_refused(self):
        rc, _, err = self.run_tool("--no-push", "--remote", "seafile://code/x")
        self.assertEqual(rc, snap.EXIT_USAGE)
        self.assertIn("contradict each other", err)

    def test_restore_rejects_snapshot_only_flags(self):
        rc, _, err = self.run_tool(
            "restore", "--remote", "seafile://code/x", "--into", "C:/tmp/x", "--dry-run",
        )
        self.assertEqual(rc, snap.EXIT_USAGE)
        self.assertIn("--dry-run does not apply to restore", err)

    def test_positional_source_with_restore_is_refused(self):
        # The restore tree comes from the remote; a positional SOURCE here
        # would be silently ignored, which is the failure class this guard
        # exists for.
        rc, _, err = self.run_tool(
            "restore", "--remote", "seafile://code/x", "--into", "C:/tmp/x", "C:/somewhere",
        )
        self.assertEqual(rc, snap.EXIT_USAGE)
        self.assertIn("SOURCE (positional) does not apply to restore", err)

    def test_source_flag_with_restore_is_refused(self):
        rc, _, err = self.run_tool(
            "restore", "--remote", "seafile://code/x", "--into", "C:/tmp/x", "--source", "C:/somewhere",
        )
        self.assertEqual(rc, snap.EXIT_USAGE)
        self.assertIn("--source does not apply to restore", err)

    def test_maintain_rejects_snapshot_only_flags(self):
        # Housekeeping works on the object store alone; a snapshot flag here
        # would be silently ignored.
        rc, _, err = self.run_tool("maintain", "--message", "m")
        self.assertEqual(rc, snap.EXIT_USAGE)
        self.assertIn("--message does not apply to maintain", err)

    def test_full_repack_requires_maintain(self):
        # Outside housekeeping there is no repack to select one for.
        rc, _, err = self.run_tool("--full-repack")
        self.assertEqual(rc, snap.EXIT_USAGE)
        self.assertIn("--full-repack does not apply to snapshot", err)


class AutoRepackTests(_SnapshotFixture):
    """The push-time incremental repack packs the loose tier and nothing else."""

    def test_packs_the_loose_tier_once_it_passes_the_gate(self):
        rc, _, _ = self.snapshot()
        self.assertEqual(rc, 0)
        git_dir = self.vault / ".git"
        before = snap._object_store_stats(git_dir, self.code)
        self.assertGreater(before["count"], 0)
        # A tiny test repo's loose tier is under 1 KiB, which `count-objects`
        # reports as 0, so the gate has to be lowered to zero to open it.
        with unittest.mock.patch.object(snap.profile, "_REPACK_MIN_LOOSE_BYTES", 0):
            snap.auto_incremental_repack(git_dir, self.code)
        after = snap._object_store_stats(git_dir, self.code)
        self.assertEqual(after["count"], 0)
        self.assertGreater(after.get("size-pack", 0), 0)

    def test_no_run_starts_while_the_git_of_a_killed_one_still_deletes(self):
        """W756: the prune of a killed run goes on by itself, and deleted what the next run had just written."""
        self.assertEqual(self.snapshot()[0], 0)
        git_dir = self.vault / ".git"
        record = git_dir / snap.gitrun.DELETER
        seen: "list[tuple[str, bool]]" = []
        real = snap.gitrun.children.Child.result

        def result(child, *args, **kwargs):
            if child.proc.args[0] == "git" and any(word in child.proc.args for word in ("repack", "prune")):
                seen.append(("ended", record.exists()))
            return real(child, *args, **kwargs)

        written: "list[str]" = []
        write = pathlib.Path.write_text

        def write_text(path, data, *args, **kwargs):
            if path.name == snap.gitrun.DELETER:
                written.append(data)
            return write(path, data, *args, **kwargs)

        with unittest.mock.patch.object(snap.gitrun.children.Child, "result", result), unittest.mock.patch.object(pathlib.Path, "write_text", write_text):
            rc, out, err = self.run_tool("maintain", "--vault", self.vault, "--full-repack")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(seen, [("ended", False)] * 2)
        self.assertTrue(written)          # git's own process, while it works

        still = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
        try:
            token = snap.lock.process_start_token(still.pid)
            here = snap.lock.machine_token() or "-"
            for stale in (f"{still.pid} another {here}", f"{still.pid} {snap.lock.ENDED} {here}", f"{still.pid}", ""):          # a pid used again; cut short as it was written
                record.write_text(stale, encoding="ascii")
                with self.subTest(stale):
                    self.assertEqual(self.snapshot()[0], 0)
            record.write_text(f"{still.pid} {token} {here}", encoding="ascii")
            (git_dir / "seafile-snapshot.lock").unlink(missing_ok=True)
            for command in (self.snapshot, lambda: self.run_tool("maintain", "--vault", self.vault, "--full-repack")):
                rc, out, err = command()
                self.assertNotEqual(rc, 0, out)
                self.assertIn(f"git still tidies this vault for a run that was stopped (pid {still.pid})", out + err)
                self.assertRegex(out + err, rf"delete .*{re.escape(record.name)} and retry")          # the folder may be spelled another way (RUNNER~1)
            with unittest.mock.patch.object(snap.lock, "process_start_token", return_value=None):          # another account's process
                self.assertNotEqual(self.snapshot()[0], 0)
        finally:
            still.communicate(b"\n")
        self.assertEqual(self.snapshot()[0], 0)

    def test_an_index_that_names_a_lost_object_says_what_helps(self):
        self.assertEqual(self.snapshot()[0], 0)
        (self.code / "one-more.txt").write_text("one more", encoding="utf-8")
        os.utime(self.code / "one-more.txt", (time.time() - 86400,) * 2)          # a file of this moment is read again by git, which stores its object anew
        self.assertEqual(self.snapshot()[0], 0)
        sha = _git(self.vault, "rev-parse", "HEAD:one-more.txt").stdout.strip()
        lost = self.vault / ".git" / "objects" / sha[:2] / sha[2:]
        lost.chmod(0o600)
        lost.unlink()
        (self.code / "another.txt").write_text("another", encoding="utf-8")
        rc, out, err = self.snapshot()
        self.assertNotEqual(rc, 0)
        self.assertIn("--rehash", out + err)
        rc, out, err = self.snapshot("--rehash")
        self.assertEqual(rc, 0, out + err)

    def test_skips_below_the_gate(self):
        rc, _, _ = self.snapshot()
        self.assertEqual(rc, 0)
        git_dir = self.vault / ".git"
        before = snap._object_store_stats(git_dir, self.code)
        with unittest.mock.patch.object(snap.profile, "_REPACK_MIN_LOOSE_BYTES", 1 << 60):
            snap.auto_incremental_repack(git_dir, self.code)
        after = snap._object_store_stats(git_dir, self.code)
        self.assertEqual(after["count"], before["count"])


class FreeSpaceGuardTests(unittest.TestCase):
    """Staging a tree the volume cannot hold fills the disk; refuse it up front.

    The incident: a 130 GiB tree and a vault on a volume with 60 GiB free.  A
    dry run stages exactly as much as a real run, so the guard covers both.
    """

    MARGIN = 1024 ** 3

    def _check(self, free, held_kib=0, allow=False, vault_config=None, mib=2):
        with tempfile.TemporaryDirectory() as td:
            src = pathlib.Path(td) / "src"
            src.mkdir()
            for i in range(3):
                (src / f"raw{i}.bin").write_bytes(os.urandom(mib * 1024 * 1024))
            usage = shutil._ntuple_diskusage(total=free * 2, used=free, free=free)
            with unittest.mock.patch.object(snap.shutil, "disk_usage", return_value=usage),                  unittest.mock.patch.object(snap.profile, "_object_store_stats",
                                            return_value={"size": held_kib, "size-pack": 0}):
                snap.check_free_space(pathlib.Path(td), pathlib.Path(td), src, [],
                                      vault_config or {}, allow_low_disk=allow)

    def test_a_tree_that_does_not_fit_is_refused_with_the_numbers(self):
        with self.assertRaises(snap.SnapshotError) as ctx:
            self._check(free=self.MARGIN + 1024 * 1024)
        msg = str(ctx.exception)
        self.assertIn("refusing to stage", msg)
        self.assertIn("--allow-low-disk", msg)

    def test_enough_room_passes_and_so_does_the_override(self):
        self._check(free=self.MARGIN + 64 * 1024 * 1024)
        self._check(free=1, allow=True)

    def test_what_the_vault_already_holds_is_not_counted_again(self):
        # 6 MiB tree, 6 MiB already stored: nothing new to write.
        self._check(free=self.MARGIN, held_kib=6 * 1024)


class DryRunUsesTheRawProfileTests(unittest.TestCase):
    """A preview must stage at the speed of the run it previews.

    On the flood tree the dry run deflated 8 GiB of incompressible zips on one
    core (~46 MiB/s) while the real run would have used core.compression=0
    (~186 MiB/s) -- four times slower, on a machine that looked idle.
    """

    def test_the_settings_reach_git_children_without_touching_the_vault(self):
        with unittest.mock.patch.dict(os.environ, {}, clear=False):
            for k in [k for k in os.environ if k.startswith("GIT_CONFIG_")]:
                del os.environ[k]
            snap._use_profile_for_this_process_only()
            self.assertEqual(os.environ["GIT_CONFIG_COUNT"], "2")
            pairs = {
                os.environ[f"GIT_CONFIG_KEY_{i}"]: os.environ[f"GIT_CONFIG_VALUE_{i}"]
                for i in range(2)
            }
            self.assertEqual(pairs["core.compression"], "0")
            self.assertEqual(pairs["core.bigFileThreshold"], "50m")

    def test_existing_config_environment_entries_are_kept(self):
        env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "x.y", "GIT_CONFIG_VALUE_0": "z"}
        with unittest.mock.patch.dict(os.environ, env):
            snap._use_profile_for_this_process_only()
            self.assertEqual(os.environ["GIT_CONFIG_COUNT"], "3")
            self.assertEqual(os.environ["GIT_CONFIG_KEY_0"], "x.y")
            self.assertEqual(os.environ["GIT_CONFIG_KEY_1"], "core.compression")

    def test_choose_profile_dry_run_applies_it_and_writes_no_config(self):
        gib_tree = {"total": 4.0 * 1024 ** 3, "payload": 4.0 * 1024 ** 3, "sampled": 1e6, "ratio": 0.99}
        with tempfile.TemporaryDirectory() as td,              unittest.mock.patch.dict(os.environ, {}, clear=False),              unittest.mock.patch.object(snap.profile, "sample_payload", return_value=gib_tree),              contextlib.redirect_stdout(io.StringIO()):
            for k in [k for k in os.environ if k.startswith("GIT_CONFIG_")]:
                del os.environ[k]
            vault = pathlib.Path(td)
            snap.choose_profile(vault, vault / ".git", vault, [], {}, write=False)
            self.assertEqual(os.environ.get("GIT_CONFIG_COUNT"), "2")
            self.assertFalse((vault / ".git").exists(), "a dry run writes nothing")


class TempPackSweepTests(unittest.TestCase):
    """A killed `git pack-objects` leaves `tmp_pack_*` that git never removes.

    On the flood vault one was 22.5 GiB (a killed run on 2026-10-12) and nothing
    reported it: `count-objects` calls it "garbage" and the tool read that number
    as unreachable objects.
    """

    def _vault(self, td):
        git_dir = pathlib.Path(td) / ".git"
        (git_dir / "objects" / "pack").mkdir(parents=True)
        return git_dir

    def test_only_old_temporary_packs_are_removed(self):
        with tempfile.TemporaryDirectory() as td:
            git_dir = self._vault(td)
            pack_dir = git_dir / "objects" / "pack"
            old = pack_dir / "tmp_pack_Old123"
            fresh = pack_dir / "tmp_pack_New456"
            real = pack_dir / "pack-abc.pack"
            for p, n in ((old, 5000), (fresh, 3000), (real, 100)):
                p.write_bytes(b"x" * n)
            stale = time.time() - 7200
            os.utime(old, (stale, stale))
            # git leaves its temporary packs read-only, and Windows will not
            # delete a read-only file: the real 22.5 GiB one survived the first
            # version of this sweep for exactly that reason.
            os.chmod(old, 0o444)
            os.utime(real, (stale, stale))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                freed = snap.sweep_temp_packs(git_dir)
            self.assertEqual(freed, 5000)
            self.assertFalse(old.exists())
            self.assertTrue(fresh.exists(), "a pack that may still be being written stays")
            self.assertTrue(real.exists(), "a finished pack is never touched")
            self.assertIn("leftover temporary pack", out.getvalue())

    def test_nothing_to_sweep_is_silent(self):
        with tempfile.TemporaryDirectory() as td:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(snap.sweep_temp_packs(self._vault(td)), 0)
            self.assertEqual(out.getvalue(), "")


class StaleGitLockHintTests(unittest.TestCase):
    def test_a_leftover_index_lock_is_explained_not_just_quoted(self):
        proc = unittest.mock.MagicMock(
            returncode=128, stdout="",
            stderr="fatal: Unable to create 'V/.git/index.lock': File exists.",
        )
        with unittest.mock.patch.object(snap.gitrun, "_run", return_value=proc):
            with self.assertRaises(snap.SnapshotError) as ctx:
                snap.git(pathlib.Path("V/.git"), None, ["add", "-A"], cwd=pathlib.Path("."))
        self.assertIn("left its lock behind", str(ctx.exception))
        self.assertIn("delete the file V/.git/index.lock and run again", str(ctx.exception))

    def test_a_file_rewritten_while_git_reads_it_is_explained_and_nothing_is_snapshotted(self):
        """Git's message names an object id, not the file or an action (reproduced
        six times out of six on Debian by rewriting a large file under ``git add``)."""
        proc = unittest.mock.MagicMock(
            returncode=128, stdout="",
            stderr="fatal: confused by unstable object source data for cda6b24ab12",
        )
        with unittest.mock.patch.object(snap.gitrun, "_run", return_value=proc):
            with self.assertRaises(snap.SnapshotError) as ctx:
                snap.git(pathlib.Path("V/.git"), None, ["add", "-A"], cwd=pathlib.Path("."))
        message = str(ctx.exception)
        self.assertIn("was rewritten while git was reading it", message)
        self.assertIn("Nothing was snapshotted", message)
        self.assertIn("--exclude it", message)

    def test_a_short_read_while_indexing_names_the_file_and_what_was_lost(self):
        """Seen 27 minutes into staging 222,000 files: git said only which file."""
        proc = unittest.mock.MagicMock(
            returncode=128, stdout="",
            stderr=(
                "error: short read while indexing .scratch/strict_scope_mutation.py\n"
                "error: .scratch/strict_scope_mutation.py: failed to insert into database\n"
                "error: unable to index file '.scratch/strict_scope_mutation.py'\n"
                "fatal: adding files failed\n"
            ),
        )
        with unittest.mock.patch.object(snap.gitrun, "_run", return_value=proc):
            with self.assertRaises(snap.SnapshotError) as ctx:
                snap.git(pathlib.Path("V/.git"), None, ["add", "-A"], cwd=pathlib.Path("."))
        message = str(ctx.exception)
        self.assertIn(".scratch/strict_scope_mutation.py changed while git", message)
        self.assertIn("Nothing was snapshotted", message)
        self.assertIn("--exclude it", message)


    def test_a_file_git_cannot_open_names_itself_and_the_way_out(self):
        """Round 11b, Opus B3: a file another program holds open (Windows) stopped the snapshot with git's raw lines and no next step."""
        proc = unittest.mock.MagicMock(
            returncode=128, stdout="",
            stderr='error: open("mail/archive.pst"): Permission denied\nerror: unable to index file \'mail/archive.pst\'\nfatal: adding files failed\n',
        )
        with unittest.mock.patch.object(snap.gitrun, "_run", return_value=proc):
            with self.assertRaises(snap.SnapshotError) as ctx:
                snap.git(pathlib.Path("V/.git"), None, ["add", "-A"], cwd=pathlib.Path("."))
        message = str(ctx.exception)
        self.assertIn("mail/archive.pst could not be opened", message)
        self.assertIn("Nothing was snapshotted", message)
        self.assertIn("--exclude 'mail/archive.pst'", message)
        self.assertNotIn("changed while git", message)
        proc.stderr = 'error: open("e/x y"): Permission denied\nfatal: Unable to process path e/x y\n'          # ``update-index``: a file of a nested repository
        with unittest.mock.patch.object(snap.gitrun, "_run", return_value=proc), self.assertRaisesRegex(snap.SnapshotError, "--exclude 'e/x y'"):
            snap.git(pathlib.Path("V/.git"), None, ["update-index"], cwd=pathlib.Path("."))


class ParallelStagingTests(_SnapshotFixture):
    """The objects are written by several ``hash-object`` processes before ``add``.

    Measured: 41.6 s for 20,000 files with ``add`` alone, 17 s with 16 processes
    writing first.  ``add`` still does the index update, so the stat cache and
    the tree are exactly what they were; these tests hold it to that.
    """

    def setUp(self):
        super().setUp()
        for i in range(12):
            (self.code / f"f{i:02d}.txt").write_bytes(f"file {i}\n".encode() * 20)
        patcher = unittest.mock.patch.object(snap.prewrite, "_PREWRITE_MIN_FILES", 3)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run_in(self, vault: pathlib.Path, workers: str, *extra: object):
        with unittest.mock.patch.dict(os.environ, {"SEAFILE_SNAPSHOT_STAGE_WORKERS": workers}):
            return self.run_tool("--source", self.code, "--vault", vault, *extra)

    def _tree_id(self, vault: pathlib.Path) -> str:
        return _git(vault, "rev-parse", f"{BRANCH}^{{tree}}").stdout.strip()

    def test_the_parallel_step_records_the_tree_the_serial_one_does(self):
        rc, _, err = self._run_in(self.tmp / "v-serial", "1")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("parallel git processes", err)
        rc, _, err = self._run_in(self.tmp / "v-par", "4")
        self.assertEqual(rc, 0, err)
        self.assertIn("parallel git processes", err)
        self.assertEqual(self._tree_id(self.tmp / "v-par"), self._tree_id(self.tmp / "v-serial"))

    def test_the_add_after_a_prewrite_is_not_killed_for_writing_nothing(self):
        """Measured: the object store is byte-identical across that add, so the
        no-growth watchdog saw a dead step on any disk slower than its limit."""
        self.assertEqual(snap.stall_limit_after_prewrite(10.0), snap._stall_limit_from_env())
        self.assertEqual(snap.stall_limit_after_prewrite(2000.0), 6000.0)
        calls = []
        real = snap.git

        expects = []

        def spy(git_dir, work_tree, args, **kw):
            if args[:2] == ["add", "-A"]:
                calls.append(kw.get("stall_limit", snap._UNSET_STALL))
                expects.append(kw.get("expect_bytes"))
            return real(git_dir, work_tree, args, **kw)

        with unittest.mock.patch.object(snap.gitrun, "git", spy):
            rc, _, err = self._run_in(self.vault, "4")
        self.assertEqual(rc, 0, err)
        self.assertIn("parallel git processes", err)
        self.assertEqual(len(calls), 1)
        self.assertNotIsInstance(calls[0], snap._UnsetStall,
                                 "the add after a pre-write kept the no-growth default")
        # It writes nothing, so it must not be shown as having the whole tree still to write:
        # "at most 11h27m left" was printed on a 226,000-file run that took two minutes.
        self.assertEqual(expects, [0])

    def test_both_staging_routes_raise_the_stall_limit_after_a_prewrite(self):
        """Triage T20: the two sites that raise the limit (the plain ``add -A .`` and the
        filtered ``--pathspec-from-file`` route) were held jointly by the test above, which
        takes one route on Windows (the junction check always filters) and the other on
        POSIX.  Each route is driven here on every platform, and asserted to be the one taken."""
        for route, extra, plain in (("plain", (), True),
                                    ("filtered", ("--exclude", "no-such-dir"), False)):
            with self.subTest(route=route):
                seen = []
                real = snap.git

                def spy(git_dir, work_tree, args, seen=seen, real=real, **kw):
                    if args[:2] == ["add", "-A"]:
                        seen.append((list(args), kw.get("stall_limit", snap._UNSET_STALL),
                                     kw.get("expect_bytes")))
                    return real(git_dir, work_tree, args, **kw)

                # The value, not only "a limit was set": a site that passed the plain
                # usual limit kept the test green, because max(usual, 3 x spent) is the
                # usual one in a run this short (review 4f1cdd4, glm-5.3 G1.2).
                raised = 98765.0
                with unittest.mock.patch.object(snap.gitrun, "git", spy), \
                        unittest.mock.patch.object(snap.embedded, "_junction_filter", lambda _w: None), \
                        unittest.mock.patch.object(snap.prewrite, "stall_limit_after_prewrite",
                                                   lambda _spent, raised=raised: raised):
                    rc, _, err = self._run_in(self.tmp / f"v-{route}", "4", *extra)
                self.assertEqual(rc, 0, err)
                self.assertEqual(len(seen), 1, seen)
                args, stall, expects = seen[0]
                self.assertEqual(args[-1] == ".", plain, f"{route}: took the other route {args}")
                self.assertEqual(stall, raised, f"{route}: the add after a pre-write did not get "
                                 "the raised limit")
                self.assertEqual(expects, 0, route)

    def test_a_raised_stall_limit_says_so_and_the_usual_one_is_quiet(self):
        """DESIGN 3.5 "say what was chosen": a kill on an unmeasured disk must be readable."""
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(snap.stall_limit_after_prewrite(2000.0), 6000.0)
        self.assertIn("may go 6000 s without writing anything", err.getvalue())
        with contextlib.redirect_stderr(io.StringIO()) as quiet:
            snap.stall_limit_after_prewrite(10.0)
        self.assertEqual(quiet.getvalue(), "")

    def test_without_a_prewrite_the_add_keeps_the_usual_limit(self):
        calls = []
        real = snap.git

        def spy(git_dir, work_tree, args, **kw):
            if args[:2] == ["add", "-A"]:
                calls.append(kw.get("stall_limit", snap._UNSET_STALL))
            return real(git_dir, work_tree, args, **kw)

        with unittest.mock.patch.object(snap.gitrun, "git", spy),                 unittest.mock.patch.object(snap.prewrite, "_PREWRITE_MIN_FILES", 10 ** 6):
            rc, _, err = self._run_in(self.vault, "4")
        self.assertEqual(rc, 0, err)
        self.assertIsInstance(calls[0], snap._UnsetStall)

    def test_the_step_itself_writes_the_objects(self):
        """Without this the tests above pass with a step that does nothing."""
        bare = self.tmp / "bare"
        _git(self.tmp, "init", "-q", "--bare", str(bare))
        with unittest.mock.patch.dict(os.environ, {"SEAFILE_SNAPSHOT_STAGE_WORKERS": "3"}):
            with contextlib.redirect_stderr(io.StringIO()):
                count, _spent = snap.prewrite_objects(bare, self.code)
        self.assertGreaterEqual(count, 12)
        blob = _git(bare, "hash-object", "--no-filters", str(self.code / "f01.txt")).stdout.strip()
        self.assertEqual(_git(bare, "cat-file", "-e", blob).returncode, 0)

    def test_a_disk_that_cannot_use_writers_leaves_the_rest_to_add(self):
        """End to end: the ramp gives up, says so, and the tree is still right."""
        (self.code / "more").mkdir()
        for i in range(30):
            (self.code / "more" / f"m{i:02d}.txt").write_bytes(b"more %d\n" % i * 10)
        rc, _, err = self._run_in(self.tmp / "v-serial", "1")
        self.assertEqual(rc, 0, err)
        env = {"SEAFILE_SNAPSHOT_STAGE_WORKERS": ""}
        with unittest.mock.patch.object(snap.prewrite, "_PREWRITE_BATCH_FILES", 2):
            with unittest.mock.patch.object(snap.climb, "_RAMP_GAIN", 1000.0):
                with unittest.mock.patch.dict(os.environ, env):
                    rc, _, err = self.run_tool("--source", self.code, "--vault", self.tmp / "v-auto")
        self.assertEqual(rc, 0, err)
        self.assertIn("did not help", err)
        self.assertEqual(self._tree_id(self.tmp / "v-auto"), self._tree_id(self.tmp / "v-serial"))

    def test_an_unchanged_tree_writes_nothing_in_parallel_the_second_time(self):
        rc, _, err = self._run_in(self.vault, "4")
        self.assertEqual(rc, 0, err)
        self.assertIn("parallel git processes", err)
        rc, _, err = self._run_in(self.vault, "4")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("parallel git processes", err)

    def test_an_excluded_file_is_not_opened_by_the_parallel_step(self):
        rc, _, err = self._run_in(self.vault, "4", "--exclude", ".env")
        self.assertEqual(rc, 0, err)
        self.assertIn("parallel git processes", err)
        blob = _git(self.vault, "hash-object", "--no-filters", str(self.code / ".env")).stdout.strip()
        self.assertNotEqual(_git(self.vault, "cat-file", "-e", blob).returncode, 0,
                            "the excluded file's bytes reached the object store")

    def test_candidates_are_the_files_add_would_have_to_write(self):
        git_dir = self.code / ".git"
        (self.code / "README.md").write_bytes(b"changed\n")
        found = dict(snap._prewrite_candidates(git_dir, self.code, None))
        self.assertIn("README.md", found)      # tracked and modified
        self.assertIn(".env", found)           # ignored: `add -f` takes it
        self.assertNotIn(".gitignore", found)  # tracked and unchanged
        self.assertEqual(found["README.md"], 8)
        only = dict(snap._prewrite_candidates(git_dir, self.code, {".env"}))
        self.assertEqual(list(only), [".env"])

    @unittest.skipIf(os.name == "nt", "symlinks need a privilege on Windows")
    def test_a_symlink_is_left_to_add(self):
        """``hash-object`` would store the target's bytes where ``add`` stores the link."""
        os.symlink("README.md", self.code / "link.md")
        found = dict(snap._prewrite_candidates(self.code / ".git", self.code, None))
        self.assertNotIn("link.md", found)

    def test_a_bad_worker_count_falls_back_with_a_warning(self):
        with unittest.mock.patch.dict(os.environ, {"SEAFILE_SNAPSHOT_STAGE_WORKERS": "many"}):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                workers, forced = snap.prewrite_workers()
        self.assertGreaterEqual(workers, 1)
        self.assertFalse(forced, "a bad value must not count as a typed setting")
        self.assertIn("is not a whole", err.getvalue())

    def test_batches_stop_at_the_file_and_byte_caps(self):
        files = [(f"a{i}", 10) for i in range(1250)]
        sizes = [len(b) for b in snap._prewrite_batches(files)]
        self.assertEqual(sizes, [500, 500, 250])
        big = [("x", 100 * 2**20), ("y", 100 * 2**20), ("z", 1)]
        self.assertEqual([len(b) for b in snap._prewrite_batches(big)], [1, 2])


class StagingRampTests(unittest.TestCase):
    """The number of writers is found on the disk, not assumed from an NVMe drive.

    ``_simulate`` feeds the controller a disk described by one function: the
    files per second ``level`` writers get between them.  Nothing here touches
    a real disk, so the slow cases are as real as the fast ones.
    """

    @staticmethod
    def _simulate(total_rate, ceiling=16, batches=400, batch_files=500):
        import heapq
        ramp = snap._Ramp(ceiling, False, 0.0)
        now, submitted, running = 0.0, 0, []
        while True:
            while submitted < batches and not ramp.gave_up and len(running) < ramp.level:
                per_writer = total_rate(ramp.level) / ramp.level
                heapq.heappush(running, (now + batch_files / per_writer, now, batch_files))
                submitted += 1
            if not running:
                return ramp, submitted
            end, began, files = heapq.heappop(running)
            now = end
            ramp.finished(began, files, now)

    def test_a_disk_that_scales_gets_many_writers(self):
        ramp, _ = self._simulate(lambda n: min(n, 12) * 800.0)
        self.assertFalse(ramp.gave_up)
        self.assertGreaterEqual(ramp.level, 8)

    def test_a_disk_that_saturates_at_four_settles_at_four(self):
        ramp, _ = self._simulate(lambda n: min(n, 4) * 400.0)
        self.assertEqual((ramp.level, ramp.gave_up, ramp.settled), (4, False, True))

    def test_a_spinning_disk_gets_no_parallel_writers_and_the_step_stops(self):
        # Seeking between writers: two are slightly worse than one.
        ramp, submitted = self._simulate(lambda n: 150.0 if n == 1 else 135.0)
        self.assertTrue(ramp.gave_up)
        self.assertEqual(ramp.level, 1)
        # Patience costs three levels' windows (1, 2, 4 writers), then it stops.
        self.assertLess(submitted, 30, "a disk that cannot use writers kept being fed")

    def test_a_barely_better_disk_is_not_worth_the_second_read(self):
        ramp, _ = self._simulate(lambda n: 150.0 * (1 + 0.05 * (n - 1)))
        self.assertTrue(ramp.gave_up)

    def test_a_typed_count_is_used_as_it_is_and_never_measured(self):
        ramp = snap._Ramp(8, True, 0.0)
        for i in range(40):
            ramp.finished(float(i), 500, i + 1.0)
        self.assertEqual((ramp.level, ramp.settled, ramp.gave_up), (8, True, False))

    def test_work_started_before_a_window_does_not_count_towards_it(self):
        ramp = snap._Ramp(16, False, 0.0)
        for began in (0.0, 1.0, 2.0):
            ramp.finished(began, 500, began + 1.0)   # 500 files/s: the window closes at 3.0
        self.assertEqual(ramp.level, 2)
        ramp.finished(2.5, 500, 3.5)       # started before the window opened at 3.0
        self.assertEqual(ramp._batches, 0)


class IncrementalStagingTests(_SnapshotFixture):
    """``git add`` is given the paths that changed, not every path of the tree.

    A path list is matched against every index entry, so listing 222,000 paths
    on a tree that had 2,600 new ones cost 22 minutes (measured on scratch
    repositories: 20,000 / 40,000 / 80,000 listed paths took 3.9 / 18 / 76 s, a
    plain ``git add .`` 0.1 s).  These tests hold the list to what changed and
    the tree to what the full list would have produced.
    """

    EXCLUDE = ("--exclude", "node_modules")

    def setUp(self):
        super().setUp()
        for i in range(12):
            (self.code / f"f{i:02d}.txt").write_bytes(f"file {i}\n".encode() * 20)

    def _adds(self, *extra: object) -> tuple[int, str, list[set[str]]]:
        """Run the tool; return rc, stderr and the path list of each ``add`` it made."""
        lists: list[set[str]] = []
        real = snap.git

        def spy(git_dir, work_tree, args, **kw):
            if args[:1] == ["add"] and "--pathspec-from-file=-" in args:
                lists.append({p for p in kw["stdin"].split("\0") if p})
            return real(git_dir, work_tree, args, **kw)

        with unittest.mock.patch.object(snap.gitrun, "git", spy):
            rc, _, err = self.snapshot(*self.EXCLUDE, *extra)
        return rc, err, lists

    def test_a_first_run_lists_every_kept_path(self):
        rc, err, lists = self._adds()
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(lists), 1)
        self.assertEqual(lists[0], self.tree())
        self.assertIn(f"staging: {len(lists[0])} of {len(lists[0])} path(s) are new or changed", err)

    def test_a_later_run_lists_only_what_is_new_or_modified(self):
        self.assertEqual(self._adds()[0], 0)
        (self.code / "f03.txt").write_bytes(b"edited\n")
        (self.code / "brand-new.txt").write_bytes(b"new\n")
        rc, err, lists = self._adds()
        self.assertEqual(rc, 0, err)
        self.assertEqual(lists, [{"f03.txt", "brand-new.txt"}],
                         "unchanged paths were handed to git add again")
        total = len(self.tree())
        self.assertIn(f"staging: 2 of {total} path(s) are new or changed", err)

    def test_an_unchanged_tree_runs_no_add(self):
        self.assertEqual(self._adds()[0], 0)
        rc, err, lists = self._adds()
        self.assertEqual(rc, 0, err)
        self.assertEqual(lists, [])
        self.assertIn("staging: 0 of ", err)

    def test_the_tree_is_what_the_full_list_gives(self):
        """Edits, additions, a deletion and a new exclude across runs, against a
        vault that stages everything from nothing."""
        self.assertEqual(self._adds()[0], 0)
        (self.code / "f01.txt").write_bytes(b"edited\n")
        (self.code / "f02.txt").unlink()
        (self.code / "sub").mkdir()
        (self.code / "sub" / "n.txt").write_bytes(b"n\n")
        self.assertEqual(self._adds()[0], 0)
        (self.code / "sub" / "n.txt").write_bytes(b"n again\n")
        rc, err, _ = self._adds("--exclude", "dist")
        self.assertEqual(rc, 0, err)
        fresh = self.tmp / "fresh"
        rc, _, err = self.run_tool("--source", self.code, "--vault", fresh,
                                   *self.EXCLUDE, "--exclude", "dist")
        self.assertEqual(rc, 0, err)
        tree = lambda v: _git(v, "rev-parse", f"{BRANCH}^{{tree}}").stdout.strip()  # noqa: E731
        self.assertEqual(tree(self.vault), tree(fresh))
        self.assertNotIn("f02.txt", self.tree())
        self.assertNotIn("dist/bundle.js", self.tree())

    def test_a_touched_file_is_brought_up_to_date_not_read_every_run(self):
        """Same bytes, new modification time: ``ls-files -m`` alone would keep
        reporting it and re-read it on every run, as it never refreshes the index."""
        self.assertEqual(self._adds()[0], 0)
        target = self.code / "f05.txt"
        later = target.stat().st_mtime + 3600
        os.utime(target, (later, later))
        rc, err, lists = self._adds()
        self.assertEqual(rc, 0, err)
        self.assertEqual(lists, [], "a file with unchanged bytes was staged")
        shown = _git(self.vault, "--work-tree", str(self.code), "ls-files", "--debug",
                     "--", "f05.txt").stdout
        match = re.search(r"mtime:\s*(\d+):", shown)
        self.assertIsNotNone(match, shown)
        self.assertEqual(int(match.group(1)), int(later))

    @unittest.skipUnless(sys.platform in ("win32", "darwin"), "needs a filesystem that ignores case")
    def test_a_new_file_in_a_directory_renamed_by_case_is_not_lost(self):
        """Found by a review: the index keeps ``d/``, the listing says ``D/new.txt``, and the
        file just staged as ``d/new.txt`` was dropped as stale on every run.  The two routes
        agree about this case (both lost it), so only a comparison with the disk sees it."""
        (self.code / "d").mkdir()
        (self.code / "d" / "x.txt").write_bytes(b"x\n")
        self.assertEqual(self.snapshot(*self.EXCLUDE)[0], 0)
        os.rename(self.code / "d", self.code / "tmp_d")
        os.rename(self.code / "tmp_d", self.code / "D")
        (self.code / "D" / "new.txt").write_bytes(b"new\n")
        rc, _, err = self.snapshot(*self.EXCLUDE)
        self.assertEqual(rc, 0, err)
        recorded = {name.casefold() for name in self.tree()}
        self.assertIn("d/new.txt", recorded)
        self.assertIn("d/x.txt", recorded)

    def test_an_exclude_spelled_with_a_dot_slash_or_an_absolute_path_still_matches(self):
        """fable-S1-3 (review c305b0a): ``--exclude ./private`` and ``/sub`` matched nothing and the
        file the person meant to leave out was committed, exit 0."""
        for pattern in ("./private", ".//private", "/private", "private/", ".\\private"):
            with self.subTest(pattern=pattern):
                self.assertTrue(snap.exclude_matches("private/key.txt", pattern))
        self.assertFalse(snap.exclude_matches("other/key.txt", "./private"))
        absolute = str(self.code / "private")
        self.assertEqual(snap.exclude_relative_to(absolute, self.code), "private")
        self.assertEqual(snap.exclude_relative_to("*.pyc", self.code), "*.pyc")
        self.assertEqual(snap.exclude_relative_to(str(self.tmp / "elsewhere"), self.code), str(self.tmp / "elsewhere"))

    @unittest.skipUnless(os.name == "nt", "a junction is a Windows thing")
    def test_a_junction_given_by_its_whole_path_is_the_junction(self):
        import _winapi
        (self.code / "real").mkdir()
        _winapi.CreateJunction(str(self.code / "real"), str(self.code / "junc"))
        self.assertEqual(snap.exclude_relative_to(str(self.code / "junc"), self.code), "junc")
        self.assertEqual(snap.exclude_relative_to(str(self.code / "junc" / "x"), self.code), "real/x")

    def test_a_link_given_by_its_whole_path_is_the_link_and_not_what_it_points_at(self):
        """W722: the pattern became the name of the link's target, whose files were left out of the backup."""
        (self.code / "real").mkdir()
        try:
            os.symlink(str(self.code / "real"), str(self.code / "lnk"), target_is_directory=True)
            os.symlink(str(self.code), str(self.tmp / "way"), target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"no links here: {exc}")
        self.assertEqual(snap.exclude_relative_to(str(self.code / "lnk"), self.code), "lnk")
        self.assertEqual(snap.exclude_relative_to(str(self.tmp / "way" / "real"), self.code), "real")          # a link on the way to the source is followed
        self.assertEqual(snap.exclude_relative_to(str(self.tmp / "way" / "lnk"), self.code), "lnk")
        (self.code / "sub").mkdir()
        self.assertEqual(snap.exclude_relative_to(os.path.join(str(self.code), "sub", "..", "lnk"), self.code), "lnk")
        self.assertEqual(snap.exclude_relative_to(str(self.code / "lnk" / "x"), self.code), "real/x")          # what is there: git reads nothing through a link, and "lnk/x" left nothing out
        os.symlink(str(self.code / "real"), str(self.tmp / "in"), target_is_directory=True)
        self.assertEqual(snap.exclude_relative_to(str(self.tmp / "in"), self.code), "real")          # a link elsewhere to a folder of the source

    def test_the_shared_remote_guard_compares_places_not_spellings(self):
        """fable-S3-1 (review c305b0a): ``seafile://lib`` and ``seafile://lib/git-repo`` (the default
        path) are one place; the guard compared strings and the vault was pushed to the code remote."""
        same = [("seafile://testlib", "seafile://testlib/git-repo"),
                ("seafile://host.example.com:443/lib/x", "seafile://host.example.com/lib/x"),
                ("https://host.example.com/lib/x", "seafile://host.example.com/lib/x"),
                ("seafile://my%20lib/x", "seafile://my lib/x"), ("seafile://lib//x", "seafile://lib/x"),
                ("seafile://lib/x?q=1", "seafile://lib/x")]
        for a, b in same:
            with self.subTest(a=a, b=b):
                self.assertTrue(snap.same_place(a, b))
        _git(self.code, "remote", "add", "origin", "seafile://testlib")
        with self.assertRaises(snap.SnapshotError):
            snap.check_remote_is_not_a_code_remote(self.code, "seafile://testlib/git-repo")
        snap.check_remote_is_not_a_code_remote(self.code, "seafile://testlib/vault")
        for a, b in (("seafile://lib/a", "seafile://lib/b"), ("seafile://lib1/x", "seafile://lib2/x"),
                     ("https://one.example.com/lib/x", "https://two.example.com/lib/x")):
            with self.subTest(a=a, b=b):
                self.assertFalse(snap.same_place(a, b))

    def test_a_raw_git_call_ignores_an_inherited_git_dir(self):
        """fable-S1-1 (review c305b0a): ``_run([\"git\", \"-C\", ...])`` did not scrub ``GIT_DIR``, which a hook
        of a linked worktree sets to an absolute path, so the call ran in the caller's repository."""
        other = self.tmp / "other-repo"
        other.mkdir()
        _git(other, "init", "-q", "-b", "elsewhere")
        with unittest.mock.patch.dict(os.environ, {"GIT_DIR": str(other / ".git")}):
            proc = snap._run(["git", "-C", str(self.code), "symbolic-ref", "--short", "HEAD"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(proc.stdout.strip(), "main")

    @unittest.skipUnless(sys.platform in ("win32", "darwin"), "needs a filesystem that ignores case")
    def test_a_new_file_in_a_renamed_directory_is_not_lost_when_another_path_changes_too(self):
        """fable-S1-9 (review c305b0a): the respelled pathspec ``d/new.txt`` was handed to ``git add``,
        which reads ``D/new.txt`` from the disk and finds no match for the literal pathspec once a
        second pathspec outside ``d`` makes it walk from the root: nothing added, exit 0."""
        (self.code / "d").mkdir()
        (self.code / "d" / "x.txt").write_bytes(b"x\n")
        self.assertEqual(self.snapshot(*self.EXCLUDE)[0], 0)
        os.rename(self.code / "d", self.code / "tmp_d")
        os.rename(self.code / "tmp_d", self.code / "D")
        (self.code / "D" / "new.txt").write_bytes(b"new\n")
        (self.code / "other.txt").write_bytes(b"other\n")      # a second changed path, outside the folder
        rc, _, err = self.snapshot(*self.EXCLUDE)
        self.assertEqual(rc, 0, err)
        recorded = {name.casefold() for name in self.tree()}
        self.assertTrue({"d/x.txt", "d/new.txt", "other.txt"} <= recorded, recorded)

    @unittest.skipUnless(sys.platform in ("win32", "darwin"), "needs a filesystem that ignores case")
    def test_both_routes_record_one_spelling_after_a_rename_by_case(self):
        """ROADMAP X2: on the ``update-index`` route the same rename recorded ``D/new.txt``
        beside ``d/x.txt`` -- two directories in the tree, two on a restore to a filesystem
        that keeps case.  Both routes must record what ``git add`` does: one spelling."""
        for route, threshold in (("add", 10 ** 9), ("update-index", 1)):
            with self.subTest(route=route):
                for name in ("d", "D", "tmp_d"):
                    if (self.code / name).exists():
                        shutil.rmtree(self.code / name)
                (self.code / "d").mkdir()
                (self.code / "d" / "x.txt").write_bytes(b"x\n")
                with unittest.mock.patch.object(snap.prewrite, "_INDEX_ROUTE_MIN_PATHS", threshold):
                    self.assertEqual(self.snapshot(*self.EXCLUDE)[0], 0)
                    os.rename(self.code / "d", self.code / "tmp_d")
                    os.rename(self.code / "tmp_d", self.code / "D")
                    (self.code / "D" / "new.txt").write_bytes(b"new\n")
                    rc, _, err = self.snapshot(*self.EXCLUDE)
                self.assertEqual(rc, 0, err)
                tops = {name.split("/")[0] for name in self.tree() if "/" in name
                        and name.split("/")[0].casefold() == "d"}
                self.assertEqual(len(tops), 1, f"{route}: the tree spells the directory {tops}")
                recorded = {name.casefold() for name in self.tree()}
                self.assertTrue({"d/x.txt", "d/new.txt"} <= recorded, recorded)

    @unittest.skipIf(sys.platform == "darwin", "APFS may fold the sharp s itself")
    @requires_non_ascii_names
    def test_a_name_git_does_not_fold_is_not_respelled_onto_another(self):
        """Review 4f1cdd4 (opus-5.5 G3.1): ``casefold`` maps the sharp s to ``ss``, git and
        NTFS do not.  With ``strasse/`` indexed, a new ``stra\\u00dfe/b.txt`` was respelled
        to ``strasse/b.txt``, which does not exist, and left out without a word ("no
        changes").  ``core.ignorecase`` is set by hand so a case-sensitive disk runs it too;
        ``git add`` records all four paths, so the snapshot must as well -- and an indexed
        ``STRASSE.txt`` deleted from the disk is not kept alive by the other spelling."""
        sharp = "straße"
        for route, threshold in (("add", 10 ** 9), ("update-index", 1)):
            with self.subTest(route=route):
                for name in ("strasse", sharp, "STRASSE.txt", sharp + ".txt", "gone.txt"):
                    target = self.code / name
                    if target.is_dir():
                        shutil.rmtree(target)
                    elif target.exists():
                        target.unlink()
                (self.code / "strasse").mkdir()
                (self.code / "strasse" / "a.txt").write_bytes(b"a\n")
                (self.code / "STRASSE.txt").write_bytes(b"T\n")
                # The source probe would set the case rule back to the disk's own.
                with unittest.mock.patch.object(snap.prewrite, "_INDEX_ROUTE_MIN_PATHS", threshold), \
                        unittest.mock.patch.object(snap.vault_store, "_SOURCE_CASE_PROBE", False):
                    self.assertEqual(self.snapshot(*self.EXCLUDE)[0], 0)
                    _git(self.vault, "config", "core.ignorecase", "true")
                    (self.code / sharp).mkdir()
                    (self.code / sharp / "b.txt").write_bytes(b"b\n")
                    (self.code / (sharp + ".txt")).write_bytes(b"t\n")
                    rc, _, err = self.snapshot(*self.EXCLUDE)
                    self.assertEqual(rc, 0, err)
                    recorded = set(self.tree())
                    for path in ("strasse/a.txt", "STRASSE.txt", f"{sharp}/b.txt", f"{sharp}.txt"):
                        self.assertIn(path, recorded, f"{route}: {path} missing from {recorded}")
                    (self.code / "STRASSE.txt").unlink()
                    rc, _, err = self.snapshot(*self.EXCLUDE)
                self.assertEqual(rc, 0, err)
                self.assertNotIn("STRASSE.txt", set(self.tree()), f"{route}: a deleted file stayed")

    def _case_sensitive_folder(self, path: pathlib.Path) -> bool:
        """Make *path* a folder that keeps ``a`` and ``A`` apart, if this machine can."""
        path.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            proc = subprocess.run(["fsutil.exe", "file", "setCaseSensitiveInfo", str(path), "enable"],
                                  capture_output=True)
            if proc.returncode != 0:
                return False
        (path / "probe").write_bytes(b"")
        sensitive = not (path / "PROBE").exists()
        (path / "probe").unlink()
        return sensitive

    def test_the_source_decides_how_names_fold_not_the_vault(self):
        """Review 06cc623 (opus G1.1, gemini G1.1): git set ``core.ignorecase`` by probing
        the *vault's* folder and the tool staged the *source* by it.  A case-sensitive
        source (a WSL-created folder, Windows' per-directory flag) beside a vault on
        ordinary NTFS recorded one of ``d/x.txt`` and ``D/x.txt`` and exited 0, and a later
        ``d/y.txt`` was filed under ``D/``.  The vault's rule is set to fold the way the
        source does; on a case-sensitive disk the NTFS vault is simulated by hand."""
        source = self.tmp / "sensitive"
        if not self._case_sensitive_folder(source):
            self.skipTest("this machine cannot make a case-sensitive folder")
        (source / "d").mkdir()
        (source / "D").mkdir()
        (source / "d" / "x.txt").write_bytes(b"lower\n")
        (source / "D" / "x.txt").write_bytes(b"UPPER\n")
        self.assertIs(snap.source_folds_case(source), False)
        for route, threshold in (("add", 10 ** 9), ("update-index", 1)):
            with self.subTest(route=route):
                vault = self.tmp / f"sensitive-vault-{route}"
                snap.ensure_vault(vault, BRANCH)
                _git(vault, "config", "core.ignorecase", "true")
                # The source is no repository to inherit an identity from, and CI has
                # no global one.
                _git(vault, "config", "user.email", "dev@example.com")
                _git(vault, "config", "user.name", "Dev")
                with unittest.mock.patch.object(snap.prewrite, "_INDEX_ROUTE_MIN_PATHS", threshold):
                    rc, _, err = self.run_tool("--source", source, "--vault", vault)
                    self.assertEqual(rc, 0, err)
                    self.assertEqual(_git(vault, "config", "core.ignorecase").stdout.strip(), "false")
                    (source / "d" / "y.txt").write_bytes(b"y\n")
                    rc, _, err = self.run_tool("--source", source, "--vault", vault)
                    self.assertEqual(rc, 0, err)
                    (source / "d" / "y.txt").unlink()
                recorded = set(_git(vault, "ls-tree", "-r", "--name-only", BRANCH).stdout.split())
                self.assertEqual(recorded, {"d/x.txt", "D/x.txt", "d/y.txt"}, route)

    def test_a_preview_says_the_real_run_sets_another_case_rule(self):
        """AA9: a preview writes no config, so over a source whose rule differs from the
        vault's it says its count may differ; it changes nothing and a matching rule is
        silent.  Deleting the call leaves stderr without the Note."""
        snap.ensure_vault(self.vault, BRANCH)
        for folds, vault_rule, noted in ((False, "true", True), (False, "false", False),
                                         (None, "true", False)):
            with self.subTest(folds=folds, vault_rule=vault_rule):
                _git(self.vault, "config", "core.ignorecase", vault_rule)
                with unittest.mock.patch.object(snap.vault_store, "source_folds_case", return_value=folds):
                    rc, _, err = self.snapshot("--dry-run", *self.EXCLUDE)
                self.assertEqual(rc, 0, err)
                self.assertEqual("Note: A real run sets core.ignorecase" in err, noted, err)
                self.assertEqual("file count may differ" in err, noted, err)
                self.assertEqual(_git(self.vault, "config", "core.ignorecase").stdout.strip(),
                                 vault_rule)

    def test_a_folding_source_is_found_to_fold(self):
        source = self.tmp / "plain"
        source.mkdir()
        (source / "Name.txt").write_bytes(b"x")
        folds = (source / "NAME.TXT").exists()
        self.assertIs(snap.source_folds_case(source), folds)
        (source / "Name.txt").unlink()
        (source / "123").mkdir()
        self.assertIsNone(snap.source_folds_case(source), "no letter to flip: cannot tell")

    def test_a_dated_archive_with_no_letter_near_the_root_is_still_probed(self):
        """fable-G1.1 (review dfd2269): sixty digit-only folders spent the 64-entry limit before
        the first ``IMG_0001.jpg``, the probe said "cannot tell", and a case-sensitive source
        lost one file of every case pair under a vault that folds."""
        source = self.tmp / "archive"
        for year in range(2020, 2025):
            for month in range(1, 13):
                folder = source / str(year) / f"{month:02d}"
                folder.mkdir(parents=True)
                (folder / "IMG_0001.jpg").write_bytes(b"x")
        folds = (source / "2020" / "01" / "img_0001.JPG").exists()
        self.assertIs(snap.source_folds_case(source), folds)

    def test_an_entry_that_vanishes_during_the_probe_does_not_read_as_case_sensitive(self):
        """fable-G1.2 (AA41): a temp file removed between the listing and the lstat made a folding
        source read as case-sensitive; ``core.ignorecase`` then flipped to false and back."""
        source = self.tmp / "live"
        source.mkdir()
        (source / "a-temp.tmp").write_bytes(b"x")
        (source / "keep.txt").write_bytes(b"y")
        quiet = snap.source_folds_case(source)
        real = os.scandir

        class Listing:
            def __init__(self, path):
                self.it = real(path)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.it.close()

            def __iter__(self):
                entries = sorted(self.it, key=lambda e: e.name)
                os.unlink(entries[0].path)       # its writer removes it right after the listing
                return iter(entries)

        with unittest.mock.patch.object(snap.os, "scandir", Listing):
            vanished = snap.source_folds_case(source)
        self.assertEqual(vanished, quiet)

    def test_a_flipped_name_that_cannot_be_read_says_nothing_about_case(self):
        source = self.tmp / "unreadable-flip"
        source.mkdir()
        (source / "Name.txt").write_bytes(b"x")
        real = os.lstat

        def lstat(path, *args, **kwargs):
            if os.fspath(path).endswith("nAME.TXT"):
                raise PermissionError(13, "denied", os.fspath(path))
            return real(path, *args, **kwargs)

        with unittest.mock.patch.object(os, "lstat", lstat):
            self.assertIsNone(snap.source_folds_case(source))

    def test_a_flipped_name_that_is_not_there_is_case_sensitive(self):
        """The one failure that does say so; simulated, since this disk may fold."""
        source = self.tmp / "absent-flip"
        source.mkdir()
        (source / "Name.txt").write_bytes(b"x")
        real = os.lstat

        def lstat(path, *args, **kwargs):
            if os.fspath(path).endswith("nAME.TXT"):
                raise FileNotFoundError(2, "no such file", os.fspath(path))
            return real(path, *args, **kwargs)

        with unittest.mock.patch.object(os, "lstat", lstat):
            self.assertIs(snap.source_folds_case(source), False)

    def test_the_respelling_check_uses_the_long_path_form(self):
        # Review 06cc623 (glm G1.1): a plain stat past 260 characters answers False on
        # a Windows without LongPathsEnabled, which dropped the respelling there.
        seen = []
        real = snap.extended_path

        def recording(path):
            seen.append(path)
            return real(path)
        (self.code / "d").mkdir()
        (self.code / "d" / "new.txt").write_bytes(b"n")
        with unittest.mock.patch.object(snap.payload_restore, "extended_path", recording):
            got = snap.spell_like_index(["D/new.txt"], ["d/x.txt"], self.code)
        self.assertEqual(got, ["d/new.txt"])
        self.assertTrue(any(str(p).endswith("new.txt") for p in seen), seen)

    #: Every plain stat, walk or scan the snapshot parts still make, with why it is not wrapped.
    #: A new call of the kinds below that is neither wrapped in ``extended_path`` nor listed here
    #: fails ``test_no_module_stats_or_opens_a_source_path_in_its_plain_form`` (AA22, fable-G0.5).
    _PLAIN_PATH_CALLS = {
        ("gitrun.py", "for dirpath, _dirnames, filenames in os.walk(path):"): "the vault's own folder",
        ("gitrun.py", "total += os.stat(os.path.join(dirpath, name)).st_size"): "the vault's own folder",
        ("lock.py", 'namespace = os.readlink("/proc/self/ns/pid")'): "Linux only",
        ("vault_store.py", "with os.scandir(folder) as it:"): "the case probe near the source root (depth 64 entries)",
        ("payload_restore.py", "yield from os.walk(root, onerror=onerror)"):
            "AA24: walk_long off Windows, where the path form does not matter",
        ("payload_restore.py", "for dirpath, dirnames, filenames in os.walk(long_root, onerror=told):"):
            "AA24: walk_long itself walks the extended-length form",
        ("payload_manifest.py", "return os.stat(name).st_mtime_ns"): "a probe file the tool just made in the vault",
        ("payload_manifest.py", "return git_util.leads_elsewhere(os.lstat(folder))"): "W735: folder is below Landing.root, which is extended_path()",
        ("payload_manifest.py", "one, other = os.stat(self.root / first)"): "W735: root is extended_path()",
        ("first_run.py", "with os.scandir(stack.pop()) as entries:"): "AA24: an advisory size, not a capture",
        ("restore_run.py", "found = os.stat(self._git)"): "W622: _git is extended_path() already",
        ("restore_run.py", "stop_at([folder for folder, at in above.items() if os.path.lexists(at)"): "W698: at is extended_path(), the line above",
        ("virtualenv.py", "with os.scandir(os.path.join(root, name)) as entries:"): "W700: root is extended_path(), its one caller",
        ("restore_run.py", "return os.path.lexists(where) and"): "W401: where is extended_path(), the line above",
    }

    def test_no_module_stats_or_opens_a_source_path_in_its_plain_form(self):
        """AA22: a plain ``os.lstat(source / rel)`` or ``open(work_tree / path)`` fails past 260
        characters on a Windows without LongPathsEnabled.  Not a list of sites (Z13, AA17 and AA22
        were each the previous round's sibling): (1) any ``lstat``/``stat``/``open`` whose first
        argument starts with ``source`` or ``work_tree`` must go through ``extended_path``, and (2)
        any other ``lstat``/``stat``/``lexists``/``getsize``/``islink``/``walk``/``scandir`` call
        must either do so or be listed in ``_PLAIN_PATH_CALLS`` with the reason (fable-G0.5: the
        first pattern alone missed ``os.lstat(full)`` and ``os.walk(root)``)."""
        named = re.compile(r"\b(?:os\.lstat|os\.stat|open)\(\s*(?:source|work_tree)\b")
        other = re.compile(
            r"\bos\.(?:lstat|stat|readlink|path\.lexists|path\.getsize|path\.islink|walk|scandir)\("
            # Path methods on a name that is a joined source path (review 9fe723f, fable-G0.1:
            # ``root.is_dir()`` of an embedded repository's root was the plain form twice).
            r"|\b(?:root|repo_root)\.(?:is_dir|is_file|exists|is_symlink|iterdir|read_bytes)\("
            r"|\((?:source|work_tree) / (?![\"'])[^)]*\)\.(?:is_dir|is_file|exists|is_symlink)\(")
        parts = pathlib.Path(snap.__file__).resolve().parent
        found, used = [], set()
        for part in sorted(parts.glob("*.py")):
            for number, line in enumerate(part.read_text(encoding="utf-8").splitlines(), 1):
                code = line.split("#", 1)[0].strip()
                if named.search(code):
                    found.append(f"{part.name}:{number}: {code}")
                elif other.search(code) and "extended_path" not in code and not code.startswith(
                        ('"', "'", "``")):
                    key = next((k for k in self._PLAIN_PATH_CALLS if k[0] == part.name and k[1] in code), None)
                    if key is None:
                        found.append(f"{part.name}:{number}: {code}")
                    else:
                        used.add(key)
        self.assertEqual(found, [], "wrap these in extended_path(), or list them with a reason")
        self.assertEqual(sorted(set(self._PLAIN_PATH_CALLS) - used), [],
                         "these listed calls no longer exist: delete them from the list")

    @unittest.skipUnless(os.name == "nt", "extended_path is the identity elsewhere")
    def test_a_directory_past_max_path_inside_an_embedded_repository_is_not_dropped(self):
        """fable-G0.2 (simulated: this machine may have long paths on): a plain ``lstat`` of a
        directory past 260 characters fails without LongPathsEnabled, and the walk read that
        as "vanished" and dropped the folder with exit 0.  ``os.lstat`` is patched to fail
        for a plain path of that length; the extended form must be the one asked."""
        repo = self.tmp / "src-long" / "nested"
        deep = repo / "a" / ("d" * 40)
        deep.mkdir(parents=True)
        (repo / ".git").mkdir()
        (repo / "top.txt").write_bytes(b"1")
        (deep / "lost.bin").write_bytes(b"3")
        limit = len(str(deep))
        real = os.lstat

        def lstat(path, *args, **kwargs):
            text = os.fspath(path)
            if isinstance(text, str) and not text.startswith("\\\\?\\") and len(text) >= limit:
                raise FileNotFoundError(3, "simulated MAX_PATH", text)
            return real(path, *args, **kwargs)

        unreadable: list[str] = []
        with unittest.mock.patch.object(os, "lstat", lstat):
            files = snap._files_of_repository(repo, "nested", unreadable)
        self.assertIn("nested/a/" + "d" * 40 + "/lost.bin", files)
        self.assertEqual(unreadable, [])

    def test_a_fifo_or_socket_in_an_embedded_repository_is_skipped_like_the_main_tree(self):
        # fable-S1-7: git skips such an entry; the walk listed it and update-index failed the whole run.
        repo = self.tmp / "emb"
        (repo / ".git").mkdir(parents=True)
        (repo / "real.txt").write_text("x")
        (repo / "pipe").write_text("stands in for a FIFO on a platform that cannot make one")
        real = os.lstat

        def lstat(path, *args, **kwargs):
            result = real(path, *args, **kwargs)
            if os.fspath(path).endswith("pipe"):
                return os.stat_result((stat.S_IFIFO | 0o600,) + tuple(result)[1:])
            return result

        with unittest.mock.patch.object(os, "lstat", lstat):
            files = snap._files_of_repository(repo, "emb", [])
        self.assertEqual(files, ["emb/real.txt"])

    def test_an_excluded_folder_inside_an_embedded_repository_is_not_walked(self):
        # gemini-S1-2: --exclude is what the unreadable-folder error tells the person to pass.
        repo = self.tmp / "emb2"
        (repo / ".git").mkdir(parents=True)
        (repo / "keep.txt").write_text("k")
        (repo / "locked").mkdir()
        (repo / "locked" / "secret.txt").write_text("s")
        walked: list[str] = []
        real = os.walk

        def spy(top, **kw):
            for entry in real(top, **kw):
                walked.append(os.path.basename(entry[0]))
                yield entry

        with unittest.mock.patch.object(snap.os, "walk", side_effect=spy):
            files = snap._files_of_repository(repo, "emb2", [], ["emb2/locked"])
        self.assertEqual(files, ["emb2/keep.txt"])
        self.assertNotIn("locked", walked)

    def test_a_derived_directory_with_glob_characters_excludes_only_itself(self):
        # fable-S4-2: ``a[1]/build`` as a pattern also matched the tracked ``a1/build/tool.py``.
        pattern = snap.literal_exclude("a[1]/build")
        self.assertTrue(snap.exclude_matches("a[1]/build/out.o", pattern))
        self.assertFalse(snap.exclude_matches("a1/build/tool.py", pattern))
        self.assertEqual(snap.literal_exclude("plain/dir"), "plain/dir")
        self.assertTrue(snap.exclude_matches("w*d/x/y", snap.literal_exclude("w*d/x")))
        self.assertFalse(snap.exclude_matches("wood/x/y", snap.literal_exclude("w*d/x")))

    def test_a_restored_name_ending_in_a_carriage_return_is_hashed_as_an_argument(self):
        # fable-S4-3: --stdin-paths reads lines CRLF-tolerantly, so a name ending in CR was hashed without it.
        listing = b"100644 blob " + b"a" * 40 + b"\ta\r\x00100644 blob " + b"b" * 40 + b"\tb.txt\x00"
        calls: list[list[str]] = []

        def fake(cmd, **kw):
            calls.append(list(cmd))
            if "ls-tree" in cmd:
                return subprocess.CompletedProcess(cmd, 0, listing, b"")
            if "--stdin-paths" in cmd:
                return subprocess.CompletedProcess(cmd, 0, b"b" * 40 + b"\n", b"")
            return subprocess.CompletedProcess(cmd, 0, b"a" * 40 + b"\n", b"")

        with unittest.mock.patch.object(snap.gitrun, "_run", fake):
            result = snap.verify_restore(self.tmp, "HEAD")
        self.assertEqual(result, [])
        argv = [c for c in calls if "hash-object" in c and "--stdin-paths" not in c]
        self.assertEqual(len(argv), 1)
        self.assertEqual(argv[0][-1], "a\r")

    def test_the_payload_skip_matcher_uses_the_long_path_form(self):
        # AA17: the NFC-variant comparison stats both spellings; past 260 characters a
        # plain stat answers False on a Windows without LongPathsEnabled.
        nfd, nfc = "cafe" + chr(0x301) + ".bin", "caf" + chr(0xE9) + ".bin"
        try:
            for name in (nfd, nfc):
                (self.code / name).write_bytes(b"x")
        except (UnicodeEncodeError, OSError):
            self.skipTest("this file system encoding cannot hold the names (the C-locale leg)")
        seen = []
        real = snap.extended_path

        def recording(path):
            seen.append(path)
            return real(path)
        with unittest.mock.patch.object(snap.payload_restore, "extended_path", recording):
            skipped = snap.payload_skip_matcher(self.code, [nfd])
            self.assertTrue(skipped(nfd))          # exact: no stat needed
            skipped(nfc)
        self.assertTrue(any(str(p).endswith(nfc) for p in seen), seen)
        self.assertTrue(any(str(p).endswith(nfd) for p in seen), seen)

    def test_the_payload_skip_matcher_matches_a_case_twin_only_when_it_is_the_same_file(self):
        """fable-G1.1 (AA38): git reports the index spelling (``model.dat``), the payload walk the
        disk's (``Model.dat``); on a folding disk they are one file and the large one stays out of git."""
        (self.code / "Model.dat").write_bytes(b"x" * 10)
        skipped = snap.payload_skip_matcher(self.code, ["Model.dat"])
        folds = (self.code / "model.dat").exists()
        self.assertEqual(skipped("model.dat"), folds)
        if not folds:   # two files on a case-sensitive disk are two: the small one stays in git
            (self.code / "model.dat").write_bytes(b"small")
            self.assertFalse(skipped("model.dat"))

    def test_the_payload_skip_matcher_keeps_a_path_it_cannot_stat(self):
        """Found by the mutation sweep: when the lstat fails the file stays in git (at worst in git and the
        manifest, never in neither), even when the skip list holds a case twin of the name."""
        skipped = snap.payload_skip_matcher(self.code, ["Gone.dat"])
        self.assertFalse(skipped("gone.dat"))

    def test_the_payload_skip_matcher_folds_the_case_of_a_non_ascii_letter_too(self):
        """fable-G1.1 (review 134c8af): ``Über.dat`` renamed to ``über.dat`` is one file on NTFS and
        APFS, and the ASCII-only key never asked ``samestat``, so it went into git and the manifest."""
        try:
            (self.code / "Über.dat").write_bytes(b"x" * 10)
        except UnicodeEncodeError:
            self.skipTest("the filesystem encoding (C locale) cannot name a non-ASCII file")
        skipped = snap.payload_skip_matcher(self.code, ["Über.dat"])
        self.assertEqual(skipped("über.dat"), (self.code / "über.dat").exists())

    def test_a_hard_linked_non_ascii_case_twin_is_skipped_on_any_filesystem(self):
        """gemini-4-hydrogen-2-G10.1: the test above compares two booleans that are both False on a
        case-sensitive disk, so it passed without the fix.  A hard link makes ``über.dat`` the same
        file as ``Über.dat`` wherever links exist."""
        try:
            (self.code / "Über.dat").write_bytes(b"x" * 10)
        except UnicodeEncodeError:
            self.skipTest("the filesystem encoding (C locale) cannot name a non-ASCII file")
        if not (self.code / "über.dat").exists():     # a case-sensitive disk: link the twin
            try:
                os.link(self.code / "Über.dat", self.code / "über.dat")
            except OSError:
                self.skipTest("this volume neither folds case nor hard-links")
        skipped = snap.payload_skip_matcher(self.code, ["Über.dat"])
        self.assertTrue(skipped("über.dat"))

    def test_the_index_spelling_follows_git_and_the_disk(self):
        """The unit under the test above: ASCII letters fold, nothing else does, and a
        respelling the disk does not resolve is not made."""
        self.assertEqual(snap.ignorecase_key("D/Straße.TXT"), "d/straße.txt")
        indexed = ["strasse/a.txt", "STRASSE.txt", "d/x.txt"]
        there = self.tmp / "respelling-target"
        (there / "d").mkdir(parents=True)
        (there / "d" / "new.txt").write_bytes(b"n\n")
        self.assertEqual(
            snap.spell_like_index(["straße/b.txt", "straße.txt", "D/new.txt"], indexed, there),
            ["straße/b.txt", "straße.txt", "d/new.txt"],
        )
        (self.code / "D").mkdir()
        (self.code / "D" / "new.txt").write_bytes(b"n\n")
        expected = "d/new.txt" if (self.code / "d" / "new.txt").exists() else "D/new.txt"
        self.assertEqual(snap.spell_like_index(["D/new.txt"], indexed, self.code), [expected])

    @unittest.skipIf(os.name == "nt", "Windows always takes the filtered route (junction check)")
    def test_the_unfiltered_route_is_unchanged(self):
        """No excludes: ``add -A -f .`` as before, no path list."""
        lists: list[object] = []
        real = snap.git

        def spy(git_dir, work_tree, args, **kw):
            if args[:1] == ["add"]:
                lists.append(args)
            return real(git_dir, work_tree, args, **kw)

        with unittest.mock.patch.object(snap.gitrun, "git", spy):
            rc, _, err = self.snapshot()
        self.assertEqual(rc, 0, err)
        self.assertEqual(lists, [["add", "-A", "-f", "."]])


class LongListStagingTests(_SnapshotFixture):
    """A long path list goes to ``update-index``, which does not match every path
    against the index the way ``add`` does (first run, objects written, scratch
    trees: 121.5 s against 43.0 s for 80,000 files, identical trees)."""

    EXCLUDE = ("--exclude", "node_modules")

    def setUp(self):
        super().setUp()
        for i in range(12):
            (self.code / f"f{i:02d}.txt").write_bytes(f"file {i}\n".encode() * 20)

    def _run(self, vault, threshold, *extra):
        """Run with the route threshold set; return rc, stderr, the staging verbs used."""
        verbs: list[list[str]] = []
        real = snap.git

        def spy(git_dir, work_tree, args, **kw):
            if args[:1] in (["add"], ["update-index"]) and "stdin" in kw and kw["stdin"]:
                if "--pathspec-from-file=-" in args or "--stdin" in args and "--add" in args:
                    verbs.append(list(args))
            return real(git_dir, work_tree, args, **kw)

        with unittest.mock.patch.object(snap.prewrite, "_INDEX_ROUTE_MIN_PATHS", threshold):
            with unittest.mock.patch.object(snap.gitrun, "git", spy):
                rc, _, err = self.run_tool("--source", self.code, "--vault", vault,
                                           *self.EXCLUDE, *extra)
        return rc, err, verbs

    def _tree_id(self, vault):
        return _git(vault, "rev-parse", f"{BRANCH}^{{tree}}").stdout.strip()

    def test_the_threshold_picks_the_command(self):
        few, _ = snap.staging_commands(["README.md", ".gitignore"], self.code)
        self.assertEqual([c[0][0] for c in few], ["add"])
        many, _ = snap.staging_commands(["README.md"] * snap._INDEX_ROUTE_MIN_PATHS, self.code)
        self.assertEqual([c[0] for c in many],
                         [["update-index", "--add", "--remove", "--replace", "-z", "--stdin"]])
        self.assertTrue(many[0][1].endswith("\0"))
        self.assertEqual(many[0][1].count("\0"), snap._INDEX_ROUTE_MIN_PATHS)

    def test_a_short_list_into_a_large_index_takes_the_index_route(self):
        """``add`` matches every listed path against the index, so its cost is paths x
        entries (X9, triage T11): 2,600 paths into 30,000 entries was 3.82 s against 1.74 s."""
        paths = ["README.md"] * 2_600
        small, _ = snap.staging_commands(paths, self.code, index_entries=29_000)
        self.assertEqual([c[0][0] for c in small], ["add"])
        large, _ = snap.staging_commands(paths, self.code, index_entries=30_000)
        self.assertEqual([c[0][0] for c in large], ["update-index"])
        self.assertEqual([c[0][0] for c in snap.staging_commands(paths, self.code)[0]], ["add"],
                         "an unknown index size keeps the path-count rule")

    def test_the_index_entry_count_comes_from_the_header(self):
        with tempfile.TemporaryDirectory() as td:
            git_dir = pathlib.Path(td)
            self.assertEqual(snap.index_entry_count(git_dir), 0, "no index")
            (git_dir / "index").write_bytes(b"DIRC" + (2).to_bytes(4, "big") + (123_456).to_bytes(4, "big"))
            self.assertEqual(snap.index_entry_count(git_dir), 123_456)
            (git_dir / "index").write_bytes(b"JUNK" + bytes(8))
            self.assertEqual(snap.index_entry_count(git_dir), 0, "not an index")
        # A real index agrees with git's own count.
        listed = _git(self.code, "ls-files", "--stage").stdout.count("\n")
        self.assertEqual(snap.index_entry_count(self.code / ".git"), listed)

    def test_a_path_that_vanished_is_dropped_not_fatal_on_either_route(self):
        """The list is made before a pre-write that can take many minutes.  Both
        commands stop the whole run on a missing path (rc 128: ``add`` says the
        pathspec did not match, ``update-index`` that it does not exist), so a
        scratch file deleted in that time cost the run."""
        for threshold in (10 ** 9, 2):
            with self.subTest(threshold=threshold), unittest.mock.patch.object(
                snap.prewrite, "_INDEX_ROUTE_MIN_PATHS", threshold
            ):
                commands, drop_first = snap.staging_commands(
                    ["README.md", "gone.txt", "also/gone.txt"], self.code)
                self.assertEqual([c[1] for c in commands], ["README.md\0"])
                self.assertEqual(drop_first, ["gone.txt", "also/gone.txt"])

    def test_a_path_whose_parent_became_a_file_counts_as_vanished(self):
        (self.code / "now-a-file").write_bytes(b"x\n")
        commands, drop_first = snap.staging_commands(["now-a-file/inner.txt"], self.code)
        self.assertEqual(drop_first, ["now-a-file/inner.txt"])
        self.assertEqual(commands, [], "an empty list must run no command: add stops on it")

    def _vanish_during_staging(self, threshold, tracked):
        """Run twice; the second run's listing names a file that is deleted right after."""
        vault = self.tmp / f"v-vanish-{threshold}-{tracked}"
        (self.code / "f09.txt").write_bytes(b"file 9\n" * 20)   # an earlier subtest deleted it
        (self.code / "fresh.txt").unlink(missing_ok=True)
        self.assertEqual(self._run(vault, threshold)[0], 0)
        (self.code / "f08.txt").write_bytes(b"edited\n")
        (self.code / "fresh.txt").write_bytes(b"fresh\n")
        real = snap.paths_to_stage

        def listed_then_deleted(git_dir, work_tree, kept, *unreadable):
            found = real(git_dir, work_tree, kept, *unreadable)
            os.unlink(self.code / ("f09.txt" if tracked else "fresh.txt"))
            return found + (["f09.txt"] if tracked else [])

        with unittest.mock.patch.object(snap.prewrite, "paths_to_stage", listed_then_deleted):
            rc, err, _ = self._run(vault, threshold)
        self.assertEqual(rc, 0, err)
        return _git(vault, "ls-tree", "-r", "--name-only", BRANCH).stdout.split()

    def test_a_tracked_file_deleted_after_the_listing_leaves_the_snapshot(self):
        for threshold in (10 ** 9, 2):
            with self.subTest(threshold=threshold):
                tree = self._vanish_during_staging(threshold, tracked=True)
                self.assertNotIn("f09.txt", tree)
                self.assertIn("f08.txt", tree)

    def test_a_new_file_deleted_after_the_listing_is_just_not_there(self):
        for threshold in (10 ** 9, 2):
            with self.subTest(threshold=threshold):
                tree = self._vanish_during_staging(threshold, tracked=False)
                self.assertNotIn("fresh.txt", tree)
                self.assertIn("f09.txt", tree)

    def test_every_listed_path_vanishing_runs_no_staging_command(self):
        """``add`` stops on an empty list (``empty string is not a valid pathspec``)."""
        real = snap.paths_to_stage

        def listed_then_deleted(git_dir, work_tree, kept, *unreadable):
            found = real(git_dir, work_tree, kept, *unreadable)
            os.unlink(self.code / "fresh.txt")
            return found

        for threshold in (10 ** 9, 2):
            vault = self.tmp / f"v-all-gone-{threshold}"
            self.assertEqual(self._run(vault, threshold)[0], 0)
            (self.code / "fresh.txt").write_bytes(b"fresh\n")
            with self.subTest(threshold=threshold), unittest.mock.patch.object(
                snap.prewrite, "paths_to_stage", listed_then_deleted
            ):
                rc, err, verbs = self._run(vault, threshold)
            self.assertEqual(rc, 0, err)
            self.assertEqual(verbs, [], "a staging command ran with nothing to stage")

    def test_update_index_is_told_to_remove_what_vanishes_after_the_check(self):
        """The few milliseconds the lstat cannot cover: without ``--remove``
        update-index stops the run on a path that is gone."""
        with unittest.mock.patch.object(snap.prewrite, "_INDEX_ROUTE_MIN_PATHS", 1):
            commands, _drop = snap.staging_commands(["README.md"], self.code)
        self.assertIn("--remove", commands[0][0])

    def test_a_directory_goes_to_add_and_the_files_to_update_index(self):
        """``update-index`` refuses a directory, and leaving it out lost the files of a
        nested repository that took a file's place: the directory takes ``add``, as
        it always did, and runs first."""
        (self.code / "was-a-file").mkdir()
        (self.code / "was-a-file" / "inside.txt").write_bytes(b"x\n")
        with unittest.mock.patch.object(snap.prewrite, "_INDEX_ROUTE_MIN_PATHS", 2):
            commands, drop_first = snap.staging_commands(["README.md", "was-a-file"], self.code)
        self.assertEqual([(c[0][0], c[1]) for c in commands],
                         [("add", "was-a-file\0"), ("update-index", "README.md\0")])
        self.assertEqual(drop_first, [])
        with unittest.mock.patch.object(snap.prewrite, "_INDEX_ROUTE_MIN_PATHS", 10 ** 9):
            commands, _ = snap.staging_commands(["README.md", "was-a-file"], self.code)
        self.assertEqual([(c[0][0], c[1]) for c in commands], [("add", "README.md\0was-a-file\0")])

    def test_a_file_replaced_by_a_directory_with_nothing_to_stage_leaves_the_snapshot(self):
        """The case the route got wrong first: ``update-index`` has nothing to
        replace the old file entry with when the directory is empty, or holds only
        excluded files, so the entry stayed and the snapshot kept a file that no
        longer exists.  ``add`` drops it; both routes must give the same tree."""
        def evolve(vault, threshold, only_excluded):
            self.assertEqual(self._run(vault, threshold)[0], 0)
            (self.code / "f06.txt").unlink()
            (self.code / "f06.txt").mkdir()
            if only_excluded:
                (self.code / "f06.txt" / "node_modules").write_bytes(b"excluded\n")
            (self.code / "f07.txt").write_bytes(b"edited\n")
            rc, err, _ = self._run(vault, threshold)
            self.assertEqual(rc, 0, err)
            return self._tree_id(vault), _git(vault, "ls-tree", "-r", "--name-only", BRANCH).stdout.split()

        for only_excluded in (False, True):
            with self.subTest(only_excluded=only_excluded):
                def restore_files():
                    for i in range(12):
                        path = self.code / f"f{i:02d}.txt"
                        if path.is_dir():
                            shutil.rmtree(path)
                        path.write_bytes(f"file {i}\n".encode() * 20)

                restore_files()
                via_index = evolve(self.tmp / f"vi-{only_excluded}", 2, only_excluded)
                restore_files()
                via_add = evolve(self.tmp / f"va-{only_excluded}", 10 ** 9, only_excluded)
                self.assertEqual(via_index, via_add)
                self.assertNotIn("f06.txt", via_index[1])

    def test_a_long_list_uses_update_index_and_records_the_same_tree(self):
        rc, err, verbs = self._run(self.tmp / "v-index", 3)
        self.assertEqual(rc, 0, err)
        self.assertEqual([v[0] for v in verbs], ["update-index"])
        rc, err, verbs = self._run(self.tmp / "v-add", 10 ** 9)
        self.assertEqual(rc, 0, err)
        self.assertEqual([v[0] for v in verbs], ["add"])
        self.assertEqual(self._tree_id(self.tmp / "v-index"), self._tree_id(self.tmp / "v-add"))

    def test_the_two_routes_agree_across_edits_deletions_and_a_file_for_a_directory(self):
        def evolve(vault, threshold):
            self.assertEqual(self._run(vault, threshold)[0], 0)
            (self.code / "f01.txt").write_bytes(b"edited\n")
            (self.code / "f02.txt").unlink()
            (self.code / "tree").mkdir()
            (self.code / "tree" / "leaf.txt").write_bytes(b"leaf\n")
            self.assertEqual(self._run(vault, threshold)[0], 0)
            shutil.rmtree(self.code / "tree")
            (self.code / "tree").write_bytes(b"now a file\n")   # a file where a directory was
            (self.code / "f03.txt").unlink()
            (self.code / "f03.txt").mkdir()                      # and a directory where a file was
            (self.code / "f03.txt" / "inside.txt").write_bytes(b"inside\n")
            rc, err, _ = self._run(vault, threshold)
            self.assertEqual(rc, 0, err)
            return self._tree_id(vault)

        via_index = evolve(self.tmp / "v-index", 3)
        # Back to the starting tree for the other route.
        shutil.rmtree(self.code / "f03.txt")
        (self.code / "f03.txt").write_bytes(b"file 3\n" * 20)
        (self.code / "f02.txt").write_bytes(b"file 2\n" * 20)
        (self.code / "f01.txt").write_bytes(b"file 1\n" * 20)
        (self.code / "tree").unlink()
        via_add = evolve(self.tmp / "v-add", 10 ** 9)
        self.assertEqual(via_index, via_add)
        tree = _git(self.tmp / "v-index", "ls-tree", "-r", "--name-only", BRANCH).stdout.split()
        self.assertIn("tree", tree)
        self.assertIn("f03.txt/inside.txt", tree)
        self.assertNotIn("tree/leaf.txt", tree)

    def test_a_file_that_changes_under_update_index_is_retried(self):
        real = snap.git
        seen: list[int] = []

        def spy(git_dir, work_tree, args, **kw):
            if args[:2] == ["update-index", "--add"]:
                seen.append(1)
                if len(seen) == 1:
                    raise snap.SnapshotError(
                        "git update-index failed (rc=128)\nerror: short read while indexing "
                        "f04.txt\nfatal: Unable to process path f04.txt")
            return real(git_dir, work_tree, args, **kw)

        with unittest.mock.patch.object(snap.prewrite, "_READ_RETRY_PAUSE_SECONDS", 0.0):
            with unittest.mock.patch.object(snap.prewrite, "_INDEX_ROUTE_MIN_PATHS", 3):
                with unittest.mock.patch.object(snap.gitrun, "git", spy):
                    rc, _, err = self.run_tool("--source", self.code, "--vault", self.vault,
                                               *self.EXCLUDE)
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(seen), 2)
        self.assertIn("f04.txt changed while git was reading it", err)


def _holds_non_utf8_names() -> bool:
    """Can this filesystem hold a name that is not UTF-8?  NTFS cannot and APFS refuses (EILSEQ)."""
    probe = pathlib.Path(tempfile.mkdtemp(prefix="grs-name-probe-"))
    try:
        with open(os.path.join(os.fsencode(probe), b"bad_" + bytes([255]) + b".txt"), "wb") as handle:
            handle.write(b"x")
        return True
    except (OSError, ValueError):
        return False
    finally:
        remove_tree(probe)


def _can_symlink() -> bool:
    probe = pathlib.Path(tempfile.mkdtemp(prefix="grs-symlink-probe-"))
    try:
        os.symlink("target", probe / "link")
        return True
    except (OSError, NotImplementedError):
        return False
    finally:
        remove_tree(probe)


def _nested_repo(path: pathlib.Path, commit: bool = True) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "inner.txt").write_bytes(b"inner\n")
    _git(path, "init", "-q")
    if commit:
        _git(path, "-c", "user.email=a@b", "-c", "user.name=n", "add", ".")
        _git(path, "-c", "user.email=a@b", "-c", "user.name=n", "commit", "-qm", "i")


def _clear(path: pathlib.Path) -> None:
    """Remove a file, link, fifo, socket or directory tree (see ``remove_tree``)."""
    remove_tree(path)


class _RouteComparison(_SnapshotFixture):
    """Fixture, no tests: run a scenario through both staging routes and compare.

    The route for a long list (``update-index``) and the one for a short list
    (``add``) are different commands.  A scenario is ``(setup, mutate)``: the
    base tree plus ``setup`` is snapshotted, ``mutate`` changes it, it is
    snapshotted again, and the recorded tree (modes included) is the result.  The
    comparison is the test, so a scenario both routes get wrong the same way
    still passes -- except that a run must succeed unless the scenario is named in
    ``EXPECTED_FAILURES`` (then both must fail, with the same exit code).
    """

    EXCLUDE = ("--exclude", "node_modules")
    EXPECTED_FAILURES: "dict[str, int]" = {}

    def __init_subclass__(cls, **kwargs):
        """One test per scenario, so the parallel runner can spread them.

        Each scenario is four runs of the tool (two routes, two runs each), and a
        class looped over all of them in one test: ``ExoticReplacementTests`` was a
        single test of ~500 s, the longest unit of the suite once the payload
        classes were split.  The scenario builders use no instance state, so the
        names are known when the class is made.
        """
        super().__init_subclass__(**kwargs)
        if "_scenarios" not in vars(cls):
            return
        for number, name in enumerate(cls._scenarios(None)):  # type: ignore[arg-type]
            slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")

            def test(self, name=name):
                if "unicode" in name and not FS_HOLDS_NON_ASCII:
                    self.skipTest("this process cannot name a file with a non-ASCII letter")
                self._check({name: self._scenarios()[name]})

            test.__name__ = test.__qualname__ = f"test_{number:02d}_{slug}"
            test.__doc__ = f"Both staging routes record the same tree: {name}."
            setattr(cls, test.__name__, test)

    def setUp(self):
        super().setUp()
        for i in range(4):
            (self.code / f"f{i}.txt").write_bytes(f"file {i}\n".encode() * 5)
        (self.code / "d" / "e").mkdir(parents=True)
        (self.code / "d" / "x.txt").write_bytes(b"x\n")
        (self.code / "d" / "e" / "y.txt").write_bytes(b"y\n")
        self._base_names = {p.name for p in self.code.iterdir()}

    def _history(self, vault, threshold, scenario):
        setup, mutate = scenario
        # The same tree every time: whatever an earlier scenario or route left is
        # removed, and the base files are written again.
        for item in list(self.code.iterdir()):
            if item.name not in self._base_names:
                _clear(item)
        for name in ("f0.txt", "f1.txt", "f2.txt", "f3.txt", "d"):
            _clear(self.code / name)
        for i in range(4):
            (self.code / f"f{i}.txt").write_bytes(f"file {i}\n".encode() * 5)
        (self.code / "d" / "e").mkdir(parents=True)
        (self.code / "d" / "x.txt").write_bytes(b"x\n")
        (self.code / "d" / "e" / "y.txt").write_bytes(b"y\n")
        setup(self.code)
        with unittest.mock.patch.object(snap.prewrite, "_INDEX_ROUTE_MIN_PATHS", threshold):
            rc0, _, err0 = self.run_tool("--source", self.code, "--vault", vault,
                                         *self.EXCLUDE, "--no-push")
            mutate(self.code)
            rc1, _, err1 = self.run_tool("--source", self.code, "--vault", vault,
                                         *self.EXCLUDE, "--no-push")
        # The text of a failure names the command that failed, which differs by route.
        listing = _git(vault, "ls-tree", "-r", BRANCH).stdout if rc1 == 0 else "<failed>"
        return rc0, rc1, listing, err1[-300:]

    def _check(self, scenarios):
        # A vault of its own per scenario and route: deleting one is not reliable on
        # Windows (git's object files are read-only), and a vault left behind with
        # history would make the next "first run" something else.
        for number, (name, scenario) in enumerate(scenarios.items()):
            with self.subTest(scenario=name):
                via_add = self._history(self.tmp / f"v-add-{number}", 10 ** 9, scenario)
                via_index = self._history(self.tmp / f"v-index-{number}", 1, scenario)
                self.assertEqual(via_index[:3], via_add[:3], f"add said: {via_add[3]!r}; "
                                 f"update-index said: {via_index[3]!r}")
                expected = self.EXPECTED_FAILURES.get(name)
                self.assertEqual(via_add[1], expected or 0, via_add[3])


class ExoticReplacementTests(_RouteComparison):
    """Whatever happens to a path between two runs, the two staging routes record the same tree.

    A wider set (27 scenarios, run on Windows and Debian) found three bugs in the
    first version of the long-list route (a nested repository that took a file's
    place recorded nothing, an empty directory kept the old file, a vanished path
    stopped the run); these are the replacements worth running every time.
    """

    def _scenarios(self):
        def nothing(code):
            pass

        def swap(old, new_text="flat\n"):
            def mutate(code):
                _clear(code / old)
                (code / old).write_bytes(new_text.encode())
            return mutate

        scenarios = {
            "a parent directory becomes a file": (nothing, swap("d")),
            "a middle directory becomes a file": (nothing, swap("d/e")),
            "a file becomes a directory three levels down": (
                nothing, lambda c: (_clear(c / "f3.txt"), (c / "f3.txt" / "a" / "b").mkdir(parents=True),
                                    (c / "f3.txt" / "a" / "b" / "c.txt").write_bytes(b"c\n"))),
            "a file becomes a directory of one empty directory": (
                nothing, lambda c: (_clear(c / "f3.txt"), (c / "f3.txt" / "a" / "b").mkdir(parents=True))),
            "a file becomes a nested repository with a commit": (
                nothing, lambda c: (_clear(c / "f1.txt"), _nested_repo(c / "f1.txt"))),
            "a nested repository with a commit becomes a file": (
                lambda c: _nested_repo(c / "nr"), swap("nr", "file now\n")),
            "a whole directory is deleted": (nothing, lambda c: _clear(c / "d")),
            "names with spaces, unicode, a dash and brackets": (
                nothing, lambda c: [
                    ((c / n).parent.mkdir(parents=True, exist_ok=True), (c / n).write_bytes(b"n\n"))
                    for n in ("a b.txt", "-dash.txt", "café.txt", "sp ace/in side.txt",
                              "[brackets].txt", "#hash.txt")]),
            "a file becomes empty": (nothing, lambda c: (c / "f2.txt").write_bytes(b"")),
        }
        if _can_symlink():
            def link(target):
                return lambda c: (_clear(c / "f1.txt"), os.symlink(target, c / "f1.txt"))
            scenarios.update({
                "a file becomes a symlink": (nothing, link("f2.txt")),
                "a symlink becomes a file": (lambda c: os.symlink("f2.txt", c / "lnk"), swap("lnk")),
                "a symlink becomes a directory with files": (
                    lambda c: os.symlink("f2.txt", c / "lnk"),
                    lambda c: (_clear(c / "lnk"), (c / "lnk").mkdir(), (c / "lnk" / "a.txt").write_bytes(b"a\n"))),
                "a symlink becomes an empty directory": (
                    lambda c: os.symlink("f2.txt", c / "lnk"),
                    lambda c: (_clear(c / "lnk"), (c / "lnk").mkdir())),
                "a directory becomes a symlink": (
                    nothing, lambda c: (_clear(c / "d"), os.symlink("f2.txt", c / "d"))),
            })
        return scenarios



class SpecialFileAndNameTests(_RouteComparison):
    """The same comparison for what is odd about a file rather than about where it sits.

    Attributes (the source's ``.gitattributes`` applies to the vault's index:
    line endings, ``-text``, ``ident``), a ``.git`` *file* as a submodule leaves
    in a directory, a path over 300 characters, bytes that changed under a restored
    size and time (neither route can see it: both trust git's stat cache, and
    ``--rebuild-index`` is the remedy), names that look like pathspec magic or are
    not UTF-8, and on POSIX a fifo, a socket and a file the user cannot read.
    Run on Windows and Debian by hand first (16 scenarios, no difference).
    """

    #: An unreadable file stops both routes (rc 1); nothing else here may.
    EXPECTED_FAILURES = {"a file the user cannot read": 1}

    def _scenarios(self):
        def nothing(code):
            pass

        def put(code, name, data=b"x\n"):
            path = code / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

        def attributes_first(code):
            put(code, ".gitattributes", b"*.crlf text eol=crlf\n*.bin -text\n*.id ident\n*.lf text eol=lf\n")
            put(code, "a.crlf", b"one\ntwo\n")
            put(code, "b.bin", b"bin\r\nline\r\n")
            put(code, "c.id", b"$Id$\n")
            put(code, "d.lf", b"x\r\ny\r\n")

        def attributes_then(code):
            put(code, "a.crlf", b"one\ntwo\nthree\n")
            put(code, "b.bin", b"bin\r\nline\r\nmore\r\n")
            put(code, "c.id", b"$Id: stale $\n")
            put(code, "d.lf", b"x\r\ny\r\nz\r\n")
            put(code, "new.crlf", b"fresh\n")

        def restored_stamp(code):
            os.utime(code / "f2.txt", (1_000_000_000, 1_000_000_000))

        def same_stamp_other_bytes(code):
            # git compares timestamps in whole seconds (Debian's git has no nanosecond
            # support), so an edit in the same second as the run before it, with the old
            # size and mtime put back, is invisible to git -- but only sometimes, and which
            # route saw it was a coin toss that failed 2 of 15 runs (and 3 CI legs).  Wait
            # out the second: the comparison is then about the routes, deterministically.
            time.sleep(1.1)
            (code / "f2.txt").write_bytes(b"FILE 2\n" * 5)
            os.utime(code / "f2.txt", (1_000_000_000, 1_000_000_000))

        scenarios = {
            "attributes: eol, -text and ident": (attributes_first, attributes_then),
            "an attributes file that appears after the files": (
                lambda c: put(c, "e.crlf", b"a\nb\n"),
                lambda c: (put(c, ".gitattributes", b"*.crlf text eol=crlf\n"),
                           put(c, "e.crlf", b"a\nb\nc\n"))),
            "a directory with a .git file (submodule style)": (
                nothing, lambda c: (put(c, "sub/.git", b"gitdir: ../.git/modules/sub\n"),
                                    put(c, "sub/code.txt"))),
            "a tracked file becomes a directory with a .git file": (
                nothing, lambda c: (_clear(c / "f2.txt"),
                                    put(c, "f2.txt/.git", b"gitdir: ../.git/modules/f2\n"),
                                    put(c, "f2.txt/code.txt"))),
            "a path of more than 300 characters": (
                nothing, lambda c: put(c, "/".join(["d" * 40] * 7) + "/file.txt")),
            "same size and time, different bytes": (restored_stamp, same_stamp_other_bytes),
            "names that look like pathspec magic": (
                nothing, lambda c: [put(c, n) for n in ("!bang.txt", "@at.txt", "~tilde.txt", "%pct.txt")]),
            "two hundred new files at once": (
                nothing, lambda c: [put(c, f"bulk/{i % 20}/n{i}.txt", b"%d\n" % i) for i in range(200)]),
        }
        if os.name != "nt":
            def bad_utf8(code):
                with open(os.path.join(os.fsencode(code), b"bad_\xff.txt"), "wb") as fh:
                    fh.write(b"x\n")

            def socket_file(code):
                import socket
                sock = socket.socket(socket.AF_UNIX)
                try:
                    sock.bind(str(code / "sock"))
                finally:
                    sock.close()

            if _holds_non_utf8_names():          # APFS refuses one: the macOS CI legs errored
                scenarios["a name that is not UTF-8"] = (nothing, bad_utf8)
            scenarios.update({
                "a fifo": (nothing, lambda c: os.mkfifo(c / "pipe")),
                "a unix socket": (nothing, socket_file),
                "names with pathspec magic that only POSIX allows": (
                    nothing, lambda c: [put(c, n) for n in (":(exclude)x.txt", ":!y.txt", ":/top.txt", "a:b.txt")]),
            })
            if hasattr(os, "geteuid") and os.geteuid() != 0:
                scenarios["a file the user cannot read"] = (
                    nothing, lambda c: (put(c, "secret.txt"), os.chmod(c / "secret.txt", 0)))
        return scenarios



class ChangedWhileReadTests(_SnapshotFixture):
    """A file that changed under ``git add`` is tried again before the run is lost.

    Reported on a 222,000-file tree: ``short read while indexing`` on a scratch
    file 22 minutes in, and the whole pass thrown away.
    """

    SHORT = ("git add -A -f . failed (rc=128)\nerror: short read while indexing "
             ".scratch/extend/lane_B.last\nfatal: updating files failed")

    def setUp(self):
        super().setUp()
        patcher = unittest.mock.patch.object(snap.prewrite, "_READ_RETRY_PAUSE_SECONDS", 0.0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _flaky(self, failures: int, message: str):
        calls: list[int] = []

        def run():
            calls.append(1)
            if len(calls) <= failures:
                raise snap.SnapshotError(message)
            return "done"

        return run, calls

    def test_a_file_that_settles_lets_the_run_continue(self):
        run, calls = self._flaky(2, self.SHORT)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(snap.add_retrying(run), "done")
        self.assertEqual(len(calls), 3)
        self.assertIn("staging: .scratch/extend/lane_B.last changed while git was reading it; "
                      "trying again in 0 s (1 of 2)", err.getvalue())
        self.assertIn("(2 of 2)", err.getvalue())

    def test_a_file_that_keeps_changing_fails_with_gits_message(self):
        run, calls = self._flaky(99, self.SHORT)
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(snap.SnapshotError) as caught:
                snap.add_retrying(run)
        self.assertEqual(len(calls), 3)
        self.assertIn("short read while indexing", str(caught.exception))

    def test_the_unnamed_variant_is_retried_too(self):
        run, calls = self._flaky(1, "git add failed\nfatal: unstable object source data for x")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(snap.add_retrying(run), "done")
        self.assertIn("staging: a file changed while git was reading it", err.getvalue())

    def test_any_other_failure_is_not_retried(self):
        run, calls = self._flaky(99, "git add failed\nfatal: Unable to create index.lock")
        with self.assertRaises(snap.SnapshotError):
            snap.add_retrying(run)
        self.assertEqual(len(calls), 1)

    def test_a_run_survives_one_short_read_end_to_end(self):
        real = snap.git
        seen: list[int] = []

        def spy(git_dir, work_tree, args, **kw):
            if args[:2] == ["add", "-A"]:
                seen.append(1)
                if len(seen) == 1:
                    raise snap.SnapshotError(self.SHORT)
            return real(git_dir, work_tree, args, **kw)

        with unittest.mock.patch.object(snap.gitrun, "git", spy):
            rc, _, err = self.snapshot()
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(seen), 2)
        self.assertIn("trying again", err)
        self.assertIn("README.md", self.tree())


class SilentInitFailureTests(unittest.TestCase):
    """``git init`` that exits 1 and says nothing is tried once more (ROADMAP W7).

    Seen once in a full test run on Windows: ``git init failed in <vault> (rc=1)``
    with no stderr, and the same test passed alone and on the next run.
    """

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="grs-init-"))
        self.addCleanup(remove_tree, self.tmp)
        patcher = unittest.mock.patch.object(snap.vault_store, "_INIT_RETRY_SECONDS", 0.0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _fail_first(self, count, stderr=""):
        real = snap._run
        calls = []

        def run(argv, **kw):
            if argv[:2] == ["git", "init"]:
                calls.append(1)
                if len(calls) <= count:
                    return subprocess.CompletedProcess(argv, 1, "", stderr)
            return real(argv, **kw)

        return run, calls

    def test_a_silent_failure_is_tried_again_and_the_run_goes_on(self):
        run, calls = self._fail_first(1)
        with unittest.mock.patch.object(snap.gitrun, "_run", run):
            git_dir = snap.ensure_vault(self.tmp / "vault", BRANCH)
        self.assertTrue(git_dir.is_dir())
        self.assertEqual(len(calls), 2)

    def test_two_silent_failures_say_that_git_printed_nothing(self):
        run, calls = self._fail_first(2)
        with unittest.mock.patch.object(snap.gitrun, "_run", run):
            with self.assertRaises(snap.SnapshotError) as caught:
                snap.ensure_vault(self.tmp / "vault", BRANCH)
        self.assertEqual(len(calls), 2)
        self.assertIn("git printed nothing", str(caught.exception))

    def test_a_failure_with_a_message_is_not_retried(self):
        run, calls = self._fail_first(5, stderr="fatal: cannot mkdir .git: Permission denied")
        with unittest.mock.patch.object(snap.gitrun, "_run", run):
            with self.assertRaises(snap.SnapshotError) as caught:
                snap.ensure_vault(self.tmp / "vault", BRANCH)
        self.assertEqual(len(calls), 1)
        self.assertIn("Permission denied", str(caught.exception))


class LargePayloadProfileTests(unittest.TestCase):
    """A first-run sample decides once whether the vault should skip deflate and
    delta search -- the two costs that made a 20 GB+ raw-data tree time out."""

    def setUp(self):
        # A dry-run verdict puts git settings into this process's environment
        # (so the preview stages at the real run's speed); keep that from
        # leaking into the next test's `git config` reads.
        patcher = unittest.mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _tree(self, td, big_files=0, big_size=0, text_files=0, random_data=True):
        src = pathlib.Path(td) / "src"
        src.mkdir()
        for i in range(big_files):
            data = os.urandom(big_size) if random_data else b"\x00" * big_size
            (src / f"raw{i}.bin").write_bytes(data)
        for i in range(text_files):
            (src / f"t{i}.txt").write_text("line\n" * 200)
        return src

    def test_decision_needs_a_big_tree_a_dominant_payload_and_incompressible_data(self):
        gib = 1024 ** 3
        base = {"total": 4.0 * gib, "payload": 4.0 * gib, "sampled": 1e6, "ratio": 0.99}
        self.assertEqual(snap.decide_profile(base), "raw")
        self.assertEqual(snap.decide_profile({**base, "total": 1.0 * gib, "payload": 1.0 * gib}), "default")
        self.assertEqual(snap.decide_profile({**base, "payload": 1.0 * gib}), "default")
        self.assertEqual(snap.decide_profile({**base, "ratio": 0.4}), "default")
        # Mixed data that shrinks only ~15% still goes raw: deflate costs more
        # one-core time than the bytes it saves cost on the wire (measured on
        # the flood tree, sample ratio 0.85: 45 vs ~190 MiB/s staging).
        self.assertEqual(snap.decide_profile({**base, "ratio": 0.85}), "raw")
        self.assertEqual(snap.decide_profile({**base, "sampled": 0.0, "ratio": 0.0}), "default")

    def test_the_sample_sees_incompressible_and_compressible_payloads(self):
        with tempfile.TemporaryDirectory() as td:
            src = self._tree(td, big_files=3, big_size=2 * 1024 * 1024, text_files=5)
            m = snap.sample_payload(src, [])
        self.assertGreater(m["ratio"], 0.95)
        self.assertEqual(m["payload"], 3 * 2 * 1024 * 1024)
        with tempfile.TemporaryDirectory() as td:
            src = self._tree(td, big_files=3, big_size=2 * 1024 * 1024, random_data=False)
            m = snap.sample_payload(src, [])
        self.assertLess(m["ratio"], 0.1)

    def test_excluded_paths_are_not_sampled_and_git_dirs_are_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            src = self._tree(td, big_files=2, big_size=2 * 1024 * 1024)
            (src / ".git").mkdir()
            (src / ".git" / "pack.bin").write_bytes(os.urandom(2 * 1024 * 1024))
            m = snap.sample_payload(src, ["raw0.bin"])
        self.assertEqual(m["payload"], 1 * 2 * 1024 * 1024)

    def test_applying_the_profile_sets_both_settings_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as td:
            vault = pathlib.Path(td) / "v"
            git_dir = snap.ensure_vault(vault, "main")
            snap.apply_large_payload_profile(vault, git_dir)
            snap.apply_large_payload_profile(vault, git_dir)
            self.assertEqual(snap._config(vault, "core.compression"), "0")
            self.assertEqual(snap._config(vault, "core.bigFileThreshold"), "50m")
            self.assertEqual(snap._config(vault, "snapshot.profile"), "raw")

    def test_choose_profile_is_decided_once_and_respects_a_hand_tuned_vault(self):
        with tempfile.TemporaryDirectory() as td:
            vault = pathlib.Path(td) / "v"
            git_dir = snap.ensure_vault(vault, "main")
            src = self._tree(td, big_files=1, big_size=2 * 1024 * 1024)
            gib = 1024 ** 3
            forced = {"total": 5.0 * gib, "payload": 5.0 * gib, "sampled": 1e6, "ratio": 0.99}
            with unittest.mock.patch.object(snap.profile, "sample_payload", return_value=forced) as sampler, \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                snap.choose_profile(vault, git_dir, src, [], snap._read_local_config_map(vault), write=True)
                self.assertIn("large raw payload detected", out.getvalue())
                self.assertEqual(snap._config(vault, "core.compression"), "0")
                # Second run: decided already, so no new sample.
                snap.choose_profile(vault, git_dir, src, [], snap._read_local_config_map(vault), write=True)
                self.assertEqual(sampler.call_count, 1)

        with tempfile.TemporaryDirectory() as td:
            vault = pathlib.Path(td) / "v"
            git_dir = snap.ensure_vault(vault, "main")
            subprocess.run(["git", "-C", str(vault), "config", "core.compression", "6"], check=True)
            src = self._tree(td)
            with unittest.mock.patch.object(snap.profile, "sample_payload") as sampler:
                snap.choose_profile(vault, git_dir, src, [], snap._read_local_config_map(vault), write=True)
            sampler.assert_not_called()
            self.assertEqual(snap._config(vault, "core.compression"), "6")

    def test_a_dry_run_reports_but_writes_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            vault = pathlib.Path(td) / "v"
            git_dir = snap.ensure_vault(vault, "main")
            src = self._tree(td)
            gib = 1024 ** 3
            forced = {"total": 5.0 * gib, "payload": 5.0 * gib, "sampled": 1e6, "ratio": 0.99}
            with unittest.mock.patch.object(snap.profile, "sample_payload", return_value=forced), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                snap.choose_profile(vault, git_dir, src, [], snap._read_local_config_map(vault), write=False)
            self.assertIn("dry run", out.getvalue())
            # The preview's settings travel in the environment; the question
            # here is what was *written*, so look at the vault's file alone.
            self.assertEqual(os.environ.get("GIT_CONFIG_COUNT"), "2")
            for k in [k for k in os.environ if k.startswith("GIT_CONFIG_")]:
                del os.environ[k]
            self.assertEqual(snap._config(vault, "core.compression"), "")
            self.assertEqual(snap._config(vault, "snapshot.profile"), "")

    def test_a_vault_that_grew_is_sampled_again_once_per_doubling(self):
        gib = 1024 ** 3
        cfg = {"snapshot.profile": ["default"], "snapshot.profilebytes": [str(1 * gib)]}
        self.assertFalse(snap.profile_recheck_due(cfg, int(1.5 * gib)))   # below the floor
        cfg = {"snapshot.profile": ["default"], "snapshot.profilebytes": [str(3 * gib)]}
        self.assertFalse(snap.profile_recheck_due(cfg, 5 * gib))          # not yet doubled
        self.assertTrue(snap.profile_recheck_due(cfg, 6 * gib))           # doubled
        # raw is final, and an undecided vault is the first-run path's business
        self.assertFalse(snap.profile_recheck_due({"snapshot.profile": ["raw"]}, 50 * gib))
        self.assertFalse(snap.profile_recheck_due({}, 50 * gib))

    def test_recheck_replaces_a_default_verdict_with_raw_when_the_sample_says_so(self):
        gib = 1024 ** 3
        with tempfile.TemporaryDirectory() as td:
            vault = pathlib.Path(td) / "v"
            git_dir = snap.ensure_vault(vault, "main")
            subprocess.run(["git", "-C", str(vault), "config", "snapshot.profile", "default"], check=True)
            subprocess.run(["git", "-C", str(vault), "config", "snapshot.profilebytes", str(6 * gib)], check=True)
            src = self._tree(td)
            forced = {"total": 6.0 * gib, "payload": 6.0 * gib, "sampled": 1e6, "ratio": 0.99}
            cfg = snap._read_local_config_map(vault)
            with unittest.mock.patch.object(snap.profile, "sample_payload", return_value=forced), \
                    contextlib.redirect_stdout(io.StringIO()):
                snap.choose_profile(vault, git_dir, src, [], cfg, write=True)             # not doubled: final
                self.assertEqual(snap._config(vault, "core.compression"), "")
                snap.choose_profile(vault, git_dir, src, [], cfg, write=True, recheck=True)
            self.assertEqual(snap._config(vault, "core.compression"), "0")
            self.assertEqual(snap._config(vault, "snapshot.profile"), "raw")

    def test_a_grown_default_vault_goes_raw_before_the_run_stages(self):
        # The regression: the doubling test used to run after staging, so the run
        # that grew the tree deflated all of it and only the next run was fast.
        gib = 1024 ** 3
        with tempfile.TemporaryDirectory() as td:
            vault = pathlib.Path(td) / "v"
            git_dir = snap.ensure_vault(vault, "main")
            subprocess.run(["git", "-C", str(vault), "config", "snapshot.profile", "default"], check=True)
            subprocess.run(["git", "-C", str(vault), "config", "snapshot.profilebytes", str(3 * gib)], check=True)
            src = self._tree(td)
            forced = {"total": 6.0 * gib, "payload": 6.0 * gib, "sampled": 1e6, "ratio": 0.99}
            cfg = snap._read_local_config_map(vault)
            with unittest.mock.patch.object(snap.profile, "_walk_sizes", return_value=[(6 * gib, "big.bin")]), \
                    unittest.mock.patch.object(snap.profile, "sample_payload", return_value=forced), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                snap.choose_profile(vault, git_dir, src, [], cfg, write=True)
            self.assertIn("large raw payload detected", out.getvalue())
            self.assertEqual(snap._config(vault, "core.compression"), "0")
            self.assertEqual(snap._config(vault, "snapshot.profile"), "raw")

    def test_no_object_compression_flag_applies_the_whole_profile(self):
        # The explicit override must give the same result as a detected payload,
        # not just the compression half.
        with tempfile.TemporaryDirectory() as td:
            vault = pathlib.Path(td) / "v"
            git_dir = snap.ensure_vault(vault, "main")
            snap.apply_large_payload_profile(vault, git_dir)
            self.assertEqual(snap._config(vault, "core.bigFileThreshold"), "50m")


class ObjectCompressionTests(unittest.TestCase):
    """--no-object-compression skips deflation for new objects, losslessly."""

    def test_flag_sets_repo_local_config_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as td:
            vault = pathlib.Path(td) / "v"
            git_dir = snap.ensure_vault(vault, "main")
            snap.disable_object_compression(vault, git_dir)
            self.assertEqual(snap._config(vault, "core.compression"), "0")
            # Second call: a no-op that must not error or change the value.
            snap.disable_object_compression(vault, git_dir)
            self.assertEqual(snap._config(vault, "core.compression"), "0")

    def test_new_objects_are_stored_uncompressed(self):
        with tempfile.TemporaryDirectory() as td:
            vault = pathlib.Path(td) / "v"
            git_dir = snap.ensure_vault(vault, "main")
            blob = pathlib.Path(td) / "zeros.bin"
            data = b"\x00" * (256 * 1024)  # maximally compressible on purpose
            for compressed in (True, False):
                if compressed:
                    subprocess.run(
                        ["git", "-C", str(vault), "config", "core.compression", "-1"],
                        check=True, capture_output=True,
                    )
                    payload = data + b"y"  # unique content -> a fresh SHA each pass
                else:
                    snap.disable_object_compression(vault, git_dir)
                    payload = data + b"x"
                blob.write_bytes(payload)
                proc = subprocess.run(
                    ["git", "hash-object", "-w", str(blob)],
                    cwd=str(vault), capture_output=True, text=True, check=True,
                )
                sha = proc.stdout.strip()
                obj_size = (git_dir / "objects" / sha[:2] / sha[2:]).stat().st_size
                if compressed:
                    # Deflated: 256 KiB of zeros collapse to almost nothing.
                    self.assertLess(obj_size, len(data) // 10)
                else:
                    # Level 0 keeps the zlib wrapper around *stored* blocks: no
                    # shrinking (a real compression would be far smaller), and a
                    # round-trip through git must come back byte-identical.
                    self.assertGreater(obj_size, len(payload))
                    got = subprocess.run(
                        ["git", "cat-file", "blob", sha],
                        cwd=str(vault), capture_output=True, check=True,
                    ).stdout
                    self.assertEqual(got, payload)


class SyncedFolderGuardTests(_SnapshotFixture):
    """The tool's own synced-library guard, for source, vault and restore."""

    def run_tool(self, *argv: object) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = snap.main([str(a) for a in argv])
        return rc, out.getvalue(), err.getvalue()

    @staticmethod
    def _lib(auto_sync: bool = True, rule: str | None = None) -> dict:
        """One containing synced library as matched_synced_libraries reports it."""
        return {
            "name": "Documents",
            "worktree": pathlib.Path("C:/synced/Documents"),
            "auto_sync": auto_sync,
            "ignore_rule": rule,
        }

    def test_both_the_source_and_the_vault_are_checked(self):
        checked: list[pathlib.Path] = []
        real = snap.matched_synced_libraries

        def recording(path: pathlib.Path) -> list[dict]:
            checked.append(path)
            return real(path)

        with unittest.mock.patch.object(
            snap.guards, "matched_synced_libraries", side_effect=recording
        ):
            rc, _, err = self.snapshot()
        self.assertEqual(rc, 0, err)
        self.assertIn(self.code.resolve(), checked)
        self.assertIn(self.vault.resolve(), checked)

    def test_a_synced_vault_is_refused(self):
        with unittest.mock.patch.object(
            snap.guards,
            "matched_synced_libraries",
            side_effect=lambda p: [self._lib()] if p == self.vault.resolve() else [],
        ):
            rc, _, err = self.snapshot()
        self.assertEqual(rc, 1)
        self.assertIn("vault is inside a Seafile-synced library", err)
        self.assertIn("--allow-synced", err)

    def test_a_synced_source_is_refused(self):
        with unittest.mock.patch.object(
            snap.guards,
            "matched_synced_libraries",
            side_effect=lambda p: [self._lib()] if p == self.code.resolve() else [],
        ):
            rc, _, err = self.snapshot()
        self.assertEqual(rc, 1)
        self.assertIn("source is inside a Seafile-synced library", err)

    def test_a_source_covered_by_the_library_ignore_file_passes_with_a_note(self):
        # The client never touches a path its own seafile-ignore.txt covers, so
        # the guard lets it through -- but says so on stderr, because removing
        # the rule (or re-enabling auto sync) makes this refuse again.
        with unittest.mock.patch.object(
            snap.guards,
            "matched_synced_libraries",
            side_effect=lambda p: [self._lib(rule="code/")] if p == self.code.resolve() else [],
        ):
            rc, _, err = self.snapshot()
        self.assertEqual(rc, 0, err)
        self.assertIn("will not touch it", err)
        self.assertIn("'code/'", err)

    def test_a_source_in_a_library_with_auto_sync_off_passes_with_a_note(self):
        # A per-library auto-sync disable is persisted in repo.db, so the daemon
        # un-watches that worktree and will not rewrite files under it.
        with unittest.mock.patch.object(
            snap.guards,
            "matched_synced_libraries",
            side_effect=lambda p: [self._lib(auto_sync=False)] if p == self.code.resolve() else [],
        ):
            rc, _, err = self.snapshot()
        self.assertEqual(rc, 0, err)
        self.assertIn("auto sync is disabled", err)

    def test_allow_synced_overrides_the_refusal(self):
        with unittest.mock.patch.object(
            snap.guards,
            "matched_synced_libraries",
            side_effect=lambda p: [self._lib()] if p == self.code.resolve() else [],
        ):
            rc, _, err = self.snapshot("--allow-synced")
        self.assertEqual(rc, 0, err)
        self.assertIn("--allow-synced overrides the synced-folder guard", err)

    def test_a_missing_seafile_client_leaves_the_guard_off_but_the_run_working(self):
        # A "cannot tell" answer must not read as a verified "safe": an
        # unimportable package or an unreadable repo.db returns no libraries so
        # the run still works, but announces the degradation on stderr -- the
        # same reasoning as safety.py's transient-failure warning.  The sys.path
        # insertion the tool does at startup makes the package importable from a
        # bare checkout, so the import branch below is defense in depth, pinned
        # so it cannot silently regress.
        with unittest.mock.patch.dict(
            sys.modules,
            {"git_remote_seafile": None, "git_remote_seafile.safety": None},
        ):
            err = io.StringIO()
            with unittest.mock.patch.object(sys, "stderr", err):
                self.assertEqual(snap.matched_synced_libraries(self.code), [])
            self.assertIn(
                "could not check for Seafile-synced folders", err.getvalue()
            )
        with unittest.mock.patch.object(
            snap.guards, "matched_synced_libraries", return_value=[]
        ):
            rc, _, err = self.snapshot()
        self.assertEqual(rc, 0, err)

    def test_a_synced_restore_destination_is_refused(self):
        self.snapshot("--remote", str(self.remote))
        with unittest.mock.patch.object(
            snap.guards, "matched_synced_libraries", return_value=[self._lib()]
        ):
            rc, _, err = self.restore_to(self.restored)
        self.assertEqual(rc, 1)
        self.assertIn("restore destination is inside a Seafile-synced library", err)
        self.assertFalse(self.restored.exists() and any(self.restored.iterdir()))

    def test_allow_synced_overrides_the_restore_destination_refusal(self):
        self.snapshot("--remote", str(self.remote))
        with unittest.mock.patch.object(
            snap.guards, "matched_synced_libraries", return_value=[self._lib()]
        ):
            rc, _, err = self.restore_to(self.restored, "--allow-synced")
        self.assertEqual(rc, 0, err)
        self.assertIn("--allow-synced overrides the synced-folder guard", err)


def _writes_config(cmd) -> bool:
    """Whether a git command line writes config: ``config`` with a key and a value, or
    with an option that writes.  For the spies below; the tool itself keeps a config
    read only while the config file is unchanged, so it needs no such rule."""
    if snap._git_subcommand(cmd) != "config":
        return False
    args = [str(a) for a in cmd]
    rest = args[args.index("config") + 1:]
    if any(a in ("--unset", "--unset-all", "--add", "--replace-all", "--remove-section",
                 "--rename-section", "--edit", "-e") for a in rest):
        return True
    if any(a in ("--get", "--get-all", "--get-regexp", "--list", "-l") for a in rest):
        return False
    return len([a for a in rest if not a.startswith("-")]) >= 2


class GitCallBudgetTests(_SnapshotFixture):
    """How many git processes a run starts, and that what it keeps sees every change.

    Each git process costs ~60 ms on Windows before git does anything, and on a big
    vault an ``ls-files`` re-reads the whole index: a run on a 21-file tree started
    42, a dozen of them the same config or index reads.  The answers are now kept
    for the run (``_CONFIG_READS``, ``_INDEX_LISTING``, ``_TIP_READS``,
    ``_MANIFEST_TEXT``) and dropped by whatever can change them.
    """

    def _count_git(self, *extra):
        started: list[str] = []
        real = snap.subprocess.Popen.__init__

        def spy(proc, args, *a, **kw):
            if isinstance(args, list) and snap._git_subcommand(args):
                started.append(snap._git_subcommand(args))
            real(proc, args, *a, **kw)

        with unittest.mock.patch.object(snap.subprocess.Popen, "__init__", spy):
            rc, _, err = self.snapshot(*extra)
        self.assertEqual(rc, 0, err)
        return started

    def test_a_run_with_one_change_stays_within_its_budget(self):
        self.snapshot()
        (self.code / "README.md").write_bytes(b"changed\n")
        started = self._count_git()
        # Measured on this fixture: 36 (one is the push's own update-ref), eight of
        # them config reads, one per question (the eighth asks whether git has symlinks,
        # so a link that became a file is released); before the caches 44, a dozen config.
        # The margin is for a call a later feature adds on purpose, which should then
        # raise these numbers.
        self.assertLessEqual(len(started), 45, sorted(started))          # W646, W647: +2 for the look at the names and change times of the disk; round 12: +2 for the default-excludes judge (one git question per candidate folder, here dist and node_modules) and the embedded-repository checks
        self.assertLessEqual(started.count("config"), 8 if os.name == "nt" else 9, sorted(started))          # W647: elsewhere the vault is asked too whether it holds names that differ only in case

    def test_config_reads_see_a_write(self):
        vault = self.vault
        self.snapshot()
        snap.forget_config_reads()
        self.assertEqual(snap._config(vault, "snapshot.testkey"), "")
        snap.git(vault / ".git", vault, ["config", "snapshot.testKey", "one"], cwd=vault)
        self.assertEqual(snap._config(vault, "snapshot.testkey"), "one")
        self.assertEqual(snap._config(vault, "Snapshot.TESTKEY"), "one")
        # A write the tool did not make (the user, a test, another tool) is seen at
        # once: a kept read is good only while the config file is unchanged.
        _git(vault, "config", "snapshot.testkey", "two")
        self.assertEqual(snap._config(vault, "snapshot.testkey"), "two")
        self.assertEqual(snap._read_local_config_map(vault).get("snapshot.testkey"), ["two"])

    def test_config_answers_what_git_config_get_answers(self):
        vault = self.vault
        self.snapshot()
        for args in (("snapshot.multi", "a"), ("--add", "snapshot.multi", "b"),
                     ('remote.My Sub.url', "x"), ("core.valueless", "")):
            _git(vault, "config", *args)
        snap.forget_config_reads()
        for key in ("snapshot.multi", "remote.My Sub.url", "REMOTE.My Sub.URL",
                    "core.autocrlf", "user.name", "snapshot.missing", "core.valueless"):
            with self.subTest(key=key):
                want = subprocess.run(["git", "-C", str(vault), "config", "--get", key],
                                      capture_output=True, text=True).stdout.strip()
                self.assertEqual(snap._config(vault, key), want)

    def test_the_index_listing_sees_a_new_entry(self):
        self.snapshot()
        git_dir = self.vault / ".git"
        before = snap.index_paths(git_dir, self.code)
        (self.code / "brand-new.txt").write_bytes(b"new\n")
        snap.git(git_dir, self.code, ["add", "-f", "brand-new.txt"], cwd=self.code)
        after = snap.index_paths(git_dir, self.code)
        self.assertNotIn("brand-new.txt", before)
        self.assertIn("brand-new.txt", after)

    def test_a_tip_is_read_again_after_a_ref_moves(self):
        self.snapshot()
        git_dir = self.vault / ".git"
        tip = snap.current_tip(git_dir, self.code, BRANCH)
        self.assertIsNotNone(tip)
        snap.git(git_dir, self.code, ["update-ref", "-d", f"refs/heads/{BRANCH}"], cwd=self.code)
        self.assertIsNone(snap.current_tip(git_dir, self.code, BRANCH))

    def test_a_manifest_is_kept_only_for_a_commit_id(self):
        self.snapshot()
        git_dir = self.vault / ".git"
        tip = snap.current_tip(git_dir, self.code, BRANCH)
        snap.load_manifest(git_dir, self.code, tip)
        snap.load_manifest(git_dir, self.code, BRANCH)
        self.assertIn((str(git_dir), tip), snap._MANIFEST_TEXT)
        self.assertNotIn((str(git_dir), BRANCH), snap._MANIFEST_TEXT)


class ConfigPlumbingTests(_SnapshotFixture):
    """The vault's remembered settings: read once, written only when changed."""

    def _config_writes(self):
        """A spy around subprocess.run recording every config *write*.

        It used to count only writes that passed ``--local``, and so missed
        ``ensure_byte_exact`` rewriting ``core.untrackedCache`` on every run: the
        map it compared against is keyed as ``config --list`` prints keys, lower
        case, and ``core.untrackedCache`` never matched.
        """
        calls: list[list[str]] = []
        real_run = snap.subprocess.Popen          # under every way to start a child: a spy on ``run`` alone saw nothing after W499

        def spy(cmd, *args, **kwargs):
            # snapshot.pushed records the tip a push sent, so it changes with every
            # push: a write the run means to make, not a setting rewritten.
            if isinstance(cmd, list) and _writes_config(cmd) and snap._PUSHED_KEY not in cmd:
                calls.append([str(c) for c in cmd])
            return real_run(cmd, *args, **kwargs)

        return calls, spy

    def test_a_settled_run_writes_no_config(self):
        self.snapshot("--remote", str(self.remote))
        (self.code / "README.md").write_bytes(b"changed\n")
        calls, spy = self._config_writes()
        with unittest.mock.patch.object(snap.subprocess, "Popen", side_effect=spy):
            rc, _, err = self.snapshot("--remote", str(self.remote))
        self.assertEqual(rc, 0, err)
        self.assertEqual(calls, [])

    def test_changing_one_setting_writes_only_that_key(self):
        self.snapshot("--remote", str(self.remote), "--branch", BRANCH)
        calls, spy = self._config_writes()
        with unittest.mock.patch.object(snap.subprocess, "Popen", side_effect=spy):
            rc, _, err = self.snapshot(
                "--remote", str(self.remote), "--branch", "other"
            )
        self.assertEqual(rc, 0, err)
        # Same canonicalization as the defaults tests: CI temp dirs alias
        # (/private/var on macOS, RUNNER~1 on Windows), so compare resolved.
        self.assertEqual(
            [[c[0], c[1], *(x.resolve() if isinstance(x, pathlib.PurePath) else x
                            for x in c[2:])] for c in calls],
            [["git", "-C", str(self.vault.resolve()), "config", "--local",
              "snapshot.branch", "other"]],
        )

    def test_shrinking_a_multi_valued_key_drops_the_old_values(self):
        self.snapshot("--exclude", "dist", "--exclude", "node_modules")
        self.assertEqual(
            _git(self.vault, "config", "--local", "--get-all", "snapshot.exclude")
            .stdout.split(),
            ["dist", "node_modules"],
        )
        rc, _, err = self.snapshot("--exclude", "dist")
        self.assertEqual(rc, 0, err)
        self.assertEqual(
            _git(self.vault, "config", "--local", "--get-all", "snapshot.exclude")
            .stdout.split(),
            ["dist"],
        )

    def test_an_exclude_backslash_is_data_not_a_separator(self):
        # _same_config_value normalises separators for snapshot.source only;
        # for every other key a backslash is data, so a\b and a/b are
        # different settings and the rewrite actually happens.
        self.snapshot("--exclude", "a\\b")
        self.assertEqual(
            _git(self.vault, "config", "--local", "--get-all", "snapshot.exclude")
            .stdout.split(),
            ["a\\b"],
        )
        rc, _, err = self.snapshot("--exclude", "a/b")
        self.assertEqual(rc, 0, err)
        self.assertEqual(
            _git(self.vault, "config", "--local", "--get-all", "snapshot.exclude")
            .stdout.split(),
            ["a/b"],
        )

    def test_a_failing_config_write_is_not_silent(self):
        self.snapshot("--remote", str(self.remote))
        real_run = snap.subprocess.Popen

        def failing_write(cmd, *args, **kwargs):
            if "config" in cmd and "--local" in cmd and "--list" not in cmd and "--get-regexp" not in cmd:          # writes only
                at = cmd.index("--local")
                cmd = [*cmd[:at], "--no-such-option", *cmd[at:]]          # git really fails
            return real_run(cmd, *args, **kwargs)

        # A settled run writes nothing, so change a setting to force a write:
        # a silent failure here would leave the vault remembering "snapshot"
        # while this run believed it had recorded "other".
        with unittest.mock.patch.object(
            snap.subprocess, "Popen", side_effect=failing_write
        ):
            rc, _, err = self.snapshot("--remote", str(self.remote), "--branch", "other")
        self.assertEqual(rc, 1)
        self.assertIn("could not update the vault's memory", err)


class SubprocessTimeoutTests(unittest.TestCase):
    """H-24 -- the snapshot tool holds its vault lock for the whole run, so a git
    child that never returns blocks every other local snapshot as well: a
    credential prompt on a scheduled machine, or a server that stalls mid-push."""

    def test_run_converts_a_timeout_into_a_snapshot_error(self):
        with unittest.mock.patch.object(snap.gitrun, "git_timeout", lambda: 1.0), self.assertRaises(snap.SnapshotError) as ctx:
            snap._run([sys.executable, "-c", "import time; time.sleep(30)", "push"])
        self.assertIn("did not finish within", str(ctx.exception))
        self.assertIn("push", str(ctx.exception))


class TypedGitTimeoutTests(unittest.TestCase):
    """ROADMAP W4: a plain git child is bounded by the clock; a typed number moves the bound."""

    def test_the_default_is_the_constant_and_a_typed_number_wins(self):
        with unittest.mock.patch.dict(os.environ):
            os.environ.pop("SEAFILE_SNAPSHOT_GIT_TIMEOUT", None)
            self.assertEqual(snap.git_timeout(), snap.GIT_TIMEOUT)
            os.environ["SEAFILE_SNAPSHOT_GIT_TIMEOUT"] = "1800"
            self.assertEqual(snap.git_timeout(), 1800.0)

    def test_a_bad_value_is_warned_about_once_per_process_not_once_per_git_child(self):
        """fable-G11.2 (review 134c8af): one run printed the warning 23 times."""
        snap._WARNED_SECONDS.clear()
        with unittest.mock.patch.dict(os.environ, {"SEAFILE_SNAPSHOT_GIT_TIMEOUT": "soon"}):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                for _ in range(5):
                    self.assertEqual(snap.git_timeout(), snap.GIT_TIMEOUT)
        self.assertEqual(err.getvalue().count("is not a positive number of seconds"), 1)

    def test_a_bad_value_falls_back_with_a_warning_and_never_fails_the_run(self):
        snap._WARNED_SECONDS.clear()
        for bad in ("soon", "0", "-5", "inf", "-inf", "nan", "1e400"):  # review 8eb416b: inf/nan crashed
            with self.subTest(value=bad), unittest.mock.patch.dict(os.environ, {"SEAFILE_SNAPSHOT_GIT_TIMEOUT": bad}):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(snap.git_timeout(), snap.GIT_TIMEOUT)
                self.assertIn("is not a positive number of seconds", err.getvalue())

    def test_an_absurdly_large_number_is_clamped_to_what_subprocess_accepts(self):
        with unittest.mock.patch.dict(os.environ, {"SEAFILE_SNAPSHOT_GIT_TIMEOUT": "1e30"}):
            self.assertEqual(snap.git_timeout(), snap._MAX_TYPED_SECONDS)
        with unittest.mock.patch.dict(os.environ, {"SEAFILE_SNAPSHOT_STALL_LIMIT": "1e30"}):
            self.assertEqual(snap._stall_limit_from_env(), snap._MAX_TYPED_SECONDS)

    def test_the_child_is_given_the_typed_limit_and_the_error_names_the_override(self):
        with unittest.mock.patch.dict(os.environ, {"SEAFILE_SNAPSHOT_GIT_TIMEOUT": "1.5"}), self.assertRaises(snap.SnapshotError) as ctx:
            snap._run([sys.executable, "-c", "import time; time.sleep(30)"])
        self.assertIn("did not finish within 1.5s", str(ctx.exception))
        self.assertIn("SEAFILE_SNAPSHOT_GIT_TIMEOUT=<seconds>", str(ctx.exception))


class StatusLineTests(unittest.TestCase):
    """Long steps must not read as a hang: while a child marked with ``status=``
    is still running, one line per STATUS_INTERVAL goes to stderr.  The watchdog
    kills on *stalled progress* (no bytes written / streamed for STALL_LIMIT),
    not on wall clock -- a slow-but-real run must survive, a dead disk must not."""

    def test_watchdog_prints_a_status_line_for_slow_commands(self):
        with unittest.mock.patch.object(snap.gitrun, "STATUS_INTERVAL", 0.15):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                proc = snap._run(
                    [sys.executable, "-c", "print('hello'); import time; time.sleep(0.8)"],
                    status="staging the tree",
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
        self.assertEqual(proc.returncode, 0)
        self.assertIn(b"hello", proc.stdout)
        text = err.getvalue()
        self.assertIn("still staging the tree ...", text)

    def test_watchdog_reports_growth_of_the_measured_directory(self):
        # The child writes the data itself while running: measure_dir reports
        # growth since the child *started*, so a pre-existing file would read
        # as zero and prove nothing.
        with tempfile.TemporaryDirectory() as td:
            objects = pathlib.Path(td) / "objects"
            objects.mkdir()
            target = str(objects / "late.bin")
            code = (
                "import time, pathlib; "
                f"pathlib.Path(r'{target}').write_bytes(b'x' * 3000000); "
                "time.sleep(2.5)"          # a busy machine started the child late
            )
            err = io.StringIO()
            with unittest.mock.patch.object(snap.gitrun, "STATUS_INTERVAL", 0.12), \
                    contextlib.redirect_stderr(err):
                snap._run(
                    [sys.executable, "-c", code],
                    status="staging the tree",
                    measure_dir=objects,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
            text = err.getvalue()
        self.assertIn("MiB written to objects", text)

    def _heartbeat_with(self, expect_bytes: int) -> str:
        with tempfile.TemporaryDirectory() as td:
            objects = pathlib.Path(td) / "objects"
            objects.mkdir()
            target = str(objects / "late.bin")
            code = (
                "import time, pathlib; "
                f"pathlib.Path(r'{target}').write_bytes(b'x' * 3000000); "
                "time.sleep(0.6)"
            )
            err = io.StringIO()
            with unittest.mock.patch.object(snap.gitrun, "STATUS_INTERVAL", 0.12), \
                    contextlib.redirect_stderr(err):
                snap._run(
                    [sys.executable, "-c", code],
                    status="staging the tree",
                    measure_dir=objects,
                    expect_bytes=expect_bytes,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
            return err.getvalue()

    def test_the_staging_heartbeat_says_how_much_is_expected_and_how_long_is_left(self):
        text = self._heartbeat_with(30_000_000)
        self.assertIn("MiB written to objects; up to about 28.6 MiB expected, at most ", text)
        self.assertIn(" left)", text)

    def test_the_heartbeat_drops_an_expectation_the_step_has_passed_or_never_had(self):
        for expect in (0, 1_000_000):  # none, and already exceeded by the 3 MB written
            with self.subTest(expect=expect):
                text = self._heartbeat_with(expect)
                self.assertIn("MiB written to objects)", text)
                self.assertNotIn("expected", text)

    def test_check_free_space_hands_back_the_estimate_for_the_heartbeat(self):
        with tempfile.TemporaryDirectory() as td:
            vault = pathlib.Path(td) / "v"
            git_dir = snap.ensure_vault(vault, "main")
            src = pathlib.Path(td) / "src"
            src.mkdir()
            (src / "a.txt").write_bytes(b"x" * 4096)
            need = snap.check_free_space(git_dir, vault, src, [], {})
        self.assertIsInstance(need, int)
        self.assertGreater(need, 0)

    def test_watchdog_kills_a_child_that_makes_no_progress(self):
        with unittest.mock.patch.object(snap.gitrun, "STATUS_INTERVAL", 0.1), \
                unittest.mock.patch.object(snap.gitrun, "STALL_LIMIT", 0.35):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                with self.assertRaises(snap.SnapshotError) as ctx:
                    snap._run(
                        [sys.executable, "-c", "import time; time.sleep(10)"],
                        status="pushing to seafile://code/x-vault",
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
        self.assertIn("made no measurable progress for", str(ctx.exception))
        self.assertIn("was killed (stalled?)", str(ctx.exception))
        self.assertIn("still pushing to seafile://code/x-vault ...", err.getvalue())

    def test_watchdog_survives_while_progress_is_measurable(self):
        # The child keeps writing into the measured directory: with a stall
        # limit far below its total runtime, only progress-awareness lets it
        # finish.  A wall-clock timeout of the old shape would have killed it
        # at ~0.4s; here it runs for well over a second.
        with tempfile.TemporaryDirectory() as td:
            objects = pathlib.Path(td) / "objects"
            objects.mkdir()
            target = str(objects / "stream.bin")
            code = (
                "import time, pathlib\n"
                f"p = pathlib.Path(r'{target}')\n"
                "for i in range(6):\n"
                "    p.write_bytes(b'x' * 1000 * (i + 1))\n"
                "    time.sleep(0.5)\n"
            )
            with unittest.mock.patch.object(snap.gitrun, "STATUS_INTERVAL", 0.1), \
                    unittest.mock.patch.object(snap.gitrun, "STALL_LIMIT", 2.0):
                proc = snap._run(
                    [sys.executable, "-c", code],
                    status="staging the tree",
                    measure_dir=objects,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
        self.assertEqual(proc.returncode, 0)

    def test_heartbeat_only_mode_never_kills(self):
        # stall_limit=None is for steps with no progress signal (the restore
        # verification re-reads every file and writes nothing): the lines keep
        # coming, but however long the step takes it must not be killed.
        err = io.StringIO()
        with unittest.mock.patch.object(snap.gitrun, "STATUS_INTERVAL", 0.15), \
                contextlib.redirect_stderr(err):
            proc = snap._run(
                [sys.executable, "-c", "import time; time.sleep(0.8)"],
                status="verifying restored files",
                stall_limit=None,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("still verifying restored files ...", err.getvalue())

    def test_input_a_slow_reader_has_not_taken_in_the_first_interval_still_arrives(self):
        """W497: on Linux and macOS the rest was never written, and the child waited for it for ever (a CI run was killed after 30 minutes)."""
        payload = b"x" * 2_000_000
        code = "import sys, time\ntime.sleep(0.8)\nprint(len(sys.stdin.buffer.read()))\n"
        for live in (False, True):
            with self.subTest(live_stderr=live), unittest.mock.patch.object(snap.gitrun, "STATUS_INTERVAL", 0.15), \
                    contextlib.redirect_stderr(io.StringIO()):
                # a stall limit, so that a hang is a failure here and not half an hour of CI
                proc = snap._run([sys.executable, "-c", code], status="feeding a slow child", stall_limit=20, input=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE, live_stderr=live)
                self.assertEqual((proc.returncode, proc.stdout.strip()), (0, str(len(payload)).encode()))

    def test_a_child_that_ends_without_reading_its_input_is_not_an_error_of_ours(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            proc = snap._run([sys.executable, "-c", "raise SystemExit(3)"], status="feeding a child that leaves", input=b"x" * 2_000_000, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(proc.returncode, 3)
        self.assertNotIn("Traceback", err.getvalue(), "the thread that writes met the closed pipe")

    def test_input_that_could_not_be_written_to_the_end_is_an_error(self):
        """Review of W497: the child saw a normal end of input, worked on part of it and ended with 0."""
        real = subprocess.Popen

        class Short:
            """A pipe that takes some of the input and then fails for a reason that is not the child's."""

            def __init__(self, pipe):
                self.pipe = pipe

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.pipe.close()

            def write(self, data):
                self.pipe.write(data[:1000])
                raise OSError(errno.ENOMEM, "no memory")

        def popen(*args, **kwargs):
            proc = real(*args, **kwargs)
            proc.stdin = Short(proc.stdin)
            return proc

        for live in (False, True):
            with self.subTest(live_stderr=live), unittest.mock.patch.object(snap.gitrun.subprocess, "Popen", popen), contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaisesRegex(snap.SnapshotError, "could not be written to the end"):
                snap._run([sys.executable, "-c", "import sys; sys.stdin.buffer.read()"], status="feeding", input=b"x" * 5000, stdout=subprocess.PIPE, stderr=subprocess.PIPE, live_stderr=live)

    def test_stdin_and_output_survive_the_poll_timeouts(self):
        # The watchdog polls with communicate(timeout=...) from the calling
        # thread.  Input handed over once must still reach the child, and the
        # output of a child that outlives several intervals must come back whole.
        payload = "x" * 2_000_000
        code = (
            "import sys, time\n"
            "data = sys.stdin.read()\n"
            "time.sleep(0.7)\n"
            "sys.stderr.write('diag')\n"
            "print(len(data))\n"
        )
        err = io.StringIO()
        with unittest.mock.patch.object(snap.gitrun, "STATUS_INTERVAL", 0.15), \
                contextlib.redirect_stderr(err):
            proc = snap._run(
                [sys.executable, "-c", code],
                status="feeding a child",
                stall_limit=60,  # far above what it takes: a hang fails here, not after the runner's 30 minutes
                input=payload,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), str(len(payload)))
        self.assertEqual(proc.stderr, "diag")
        self.assertIn("still feeding a child ...", err.getvalue())

    def test_inherited_stderr_reaches_the_terminal_and_is_not_captured(self):
        # The push mode: stderr is inherited (live_stderr), so there is nothing
        # for the watchdog to capture and CompletedProcess.stderr is None.
        proc = snap._run(
            [sys.executable, "-c", "pass"],
            status="pushing to seafile://code/x-vault",
            stall_limit=None,
            stdout=subprocess.PIPE,
            stderr=None,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIsNone(proc.stderr)

    def test_the_push_step_is_never_stall_killed(self):
        # A push's upload is silent by construction; killing it for silence would
        # kill every slow-but-healthy upload.  push_snapshot must therefore ask
        # for heartbeat-only mode.
        seen = {}

        def fake_git(git_dir, work_tree, args, **kwargs):
            if args and args[0] == "push":
                seen.update(kwargs)
            return subprocess.CompletedProcess(args, 0, "", "")

        with unittest.mock.patch.object(snap.gitrun, "git", fake_git), \
                contextlib.redirect_stdout(io.StringIO()):
            snap.push_snapshot(
                pathlib.Path("v"), pathlib.Path("s"), "seafile://code/x", "snapshot",
                "a" * 40, "b" * 40, None, "msg",
            )
        self.assertIn("stall_limit", seen)
        self.assertIsNone(seen["stall_limit"])
        self.assertTrue(seen.get("live_stderr"))

    def test_stall_limit_can_be_raised_from_the_environment(self):
        snap._WARNED_SECONDS.clear()
        with unittest.mock.patch.dict(os.environ, {"SEAFILE_SNAPSHOT_STALL_LIMIT": "7200"}):
            self.assertEqual(snap._stall_limit_from_env(), 7200.0)
        for junk in ("abc", "0", "-5", "inf", "nan", "1e400"):  # nan silently switched the guard off
            with unittest.mock.patch.dict(os.environ, {"SEAFILE_SNAPSHOT_STALL_LIMIT": junk}):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(snap._stall_limit_from_env(), snap.STALL_LIMIT)
                self.assertIn("SEAFILE_SNAPSHOT_STALL_LIMIT", err.getvalue())
                self.assertIn("is not a positive number", err.getvalue())

    def test_children_inherit_a_helper_timeout_sized_to_the_watchdog(self):
        # The helper's own 300 s wall-clock ceiling is meant for an interactive
        # push; under this tool the no-progress watchdog is the guard, so the
        # ceiling is lifted -- unless the user already chose one.
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["env"] = kwargs.get("env", {})
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with unittest.mock.patch.object(snap.gitrun, "_run", fake_run),                 unittest.mock.patch.object(snap.gitrun, "_owner_set_git_timeout", return_value=False):
            with unittest.mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("SEAFILE_GIT_TIMEOUT", None)
                snap.git(pathlib.Path("v"), None, ["status"], cwd=pathlib.Path("."))
            self.assertEqual(captured["env"]["SEAFILE_GIT_TIMEOUT"], str(int(snap.STALL_LIMIT)))
            # fable-G11.1 (review 134c8af): the typed limit is what the helper is given, not the constant.
            with unittest.mock.patch.dict(os.environ, {"SEAFILE_SNAPSHOT_STALL_LIMIT": "7200"}):
                os.environ.pop("SEAFILE_GIT_TIMEOUT", None)
                snap.git(pathlib.Path("v"), None, ["status"], cwd=pathlib.Path("."))
            self.assertEqual(captured["env"]["SEAFILE_GIT_TIMEOUT"], "7200")
            # fable-G11.1 (AA43): the helper reads the variable before ``seafile.gittimeout``, so
            # injecting one lowered a machine owner's configured ceiling to the watchdog's.
            with unittest.mock.patch.object(snap.gitrun, "_owner_set_git_timeout", return_value=True),                     unittest.mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("SEAFILE_GIT_TIMEOUT", None)
                snap.git(pathlib.Path("v"), None, ["status"], cwd=pathlib.Path("."))
            self.assertNotIn("SEAFILE_GIT_TIMEOUT", captured["env"])
            with unittest.mock.patch.dict(os.environ, {"SEAFILE_GIT_TIMEOUT": "42"}):
                snap.git(pathlib.Path("v"), None, ["status"], cwd=pathlib.Path("."))
            self.assertEqual(captured["env"]["SEAFILE_GIT_TIMEOUT"], "42")


class TheStartTimeMacOsPrints(unittest.TestCase):
    """CI, the first macOS run of 0.12 (W149): ``ps`` prints a date, and the lock record is split on spaces."""

    def test_it_is_one_word_and_asked_in_one_language_and_time_zone(self):
        from git_remote_seafile.snapshot import lock as lock_mod

        asked: "list[dict]" = []

        def ps(command, **kwargs):
            asked.append(kwargs)
            return subprocess.CompletedProcess(command, 0, "Tue Dec 15 02:30:43 2026\n", "")

        with unittest.mock.patch.object(subprocess, "run", ps), unittest.mock.patch.object(lock_mod.sys, "platform", "darwin"), \
                unittest.mock.patch.object(lock_mod.os, "name", "posix"):
            token = lock_mod.process_start_token(1234)
        self.assertEqual(token, "Tue_Dec_15_02:30:43_2026")
        self.assertEqual((asked[0]["env"]["LC_ALL"], asked[0]["env"]["TZ"]), ("C", "UTC0"))


class TheMacOsCommandsOfAScheduledRun(unittest.TestCase):
    """Review of the classes H (W164): what a cron or launchd job's PATH does not name, and what was asked once for every folder."""

    def test_ioreg_and_sysctl_are_found_where_macos_keeps_them(self):
        from git_remote_seafile.snapshot import lock as lock_mod

        with unittest.mock.patch("shutil.which", return_value=None):
            self.assertEqual(lock_mod._tool("ioreg"), "/usr/sbin/ioreg")
            self.assertEqual(lock_mod._tool("sysctl"), "/usr/sbin/sysctl")
        with unittest.mock.patch("shutil.which", return_value="/opt/tools/ioreg"):
            self.assertEqual(lock_mod._tool("ioreg"), "/opt/tools/ioreg")

    def test_mount_is_asked_once_however_many_folders_are_looked_at(self):
        from git_remote_seafile.snapshot import payload_manifest as manifest

        manifest._darwin_mount_output.cache_clear()
        asked: "list[list[str]]" = []

        def mount(command, **kwargs):
            asked.append(command)
            return subprocess.CompletedProcess(command, 0, "//u@h/share on /Volumes/x (smbfs, nodev)\n/dev/disk1 on / (apfs, local)\n", "")

        with unittest.mock.patch.object(manifest.subprocess, "run", mount):
            answers = [manifest._darwin_mount_is_network(path) for path in ("/Volumes/x/a", "/Volumes/x/b", "/Users/me", "/Volumes/x/c/d")]
        manifest._darwin_mount_output.cache_clear()
        self.assertEqual(answers, [True, True, False, True])
        self.assertEqual(len(asked), 1)


class AnUnreadableLockIsNotAnEmptyOne(_SnapshotFixture):
    """Review of the classes D (W165): a lock file that could not be read was "no holder", and after the grace period the next run deleted it."""

    def test_it_is_left_alone(self):
        self.assertEqual(self.snapshot("--dry-run")[0], 0)
        lock = self.vault / ".git" / "seafile-snapshot.lock"
        lock.write_text("", encoding="utf-8")
        old = time.time() - 3600
        os.utime(lock, (old, old))
        with unittest.mock.patch.object(pathlib.Path, "read_text", side_effect=PermissionError("denied")):
            from git_remote_seafile.snapshot import lock as lock_mod
            held = lock_mod.VaultLock(self.vault / ".git")
            self.assertIn("cannot be read", str(held._holder()), "somebody holds it; not nobody")
            self.assertFalse(held._reclaim_if_stale())
        self.assertTrue(lock.exists())


class ASourceThatIsNotThere(_SnapshotFixture):
    def test_an_empty_source_after_a_full_one_is_a_warning(self):
        """W638: a drive that is not connected leaves its empty folder, and every file was recorded as deleted without a word."""
        self.assertEqual(self.snapshot("--no-push")[0], 0)
        kept = self.code.rename(self.code.with_name("elsewhere"))
        self.code.mkdir()
        rc, out, err = self.snapshot("--no-push")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("is empty, so this snapshot records every file as deleted", out + err)
        self.code.rmdir()
        kept.rename(self.code)
        rc, out, err = self.snapshot("--no-push")
        self.assertNotIn("is empty, so", out + err)

    def test_a_file_where_a_folder_belongs_is_called_a_file(self):
        self.vault.write_bytes(b"")
        rc, out, err = self.snapshot("--no-push")
        self.assertNotEqual(rc, 0)
        self.assertIn("the vault is a file, not a folder", out + err)
        self.vault.unlink()
        self.code.rename(self.code.with_name("elsewhere"))
        self.code.write_bytes(b"")
        rc, out, err = self.snapshot("--no-push")
        self.assertIn("source is a file, not a folder", out + err)


class AStandingJobIsQuietTheSecondTime(_SnapshotFixture):
    """Round 8 (Opus/Gemini; the standing-job matrix): a command line a scheduler repeats every night, on a tree that did not change, must not become a failed job.

    Each option set runs twice with ``--exit-warnings``; the second run must exit 0 and say no ``Warning:``.  The first may warn (a typo is news once); what repeats every night is not.  Four
    of the round's own fixes (W148) broke exactly this, and a reviewer found it."""

    OPTION_SETS = (
        ("--no-push",),
        ("--no-push", "--default-excludes"),
        ("--no-push", "--exclude", "*.log"),
        ("--no-push", "--exclude", "never-exists-anywhere"),
        ("--no-push", "--default-excludes", "--exclude", "never-exists-anywhere", "--exclude", "app.log"),
        ("--no-push", "--exclude", "/node_modules", "--exclude", "./dist"),
    )

    def test_the_first_run_warns_of_build_output_and_a_new_kind_warns_again(self):
        rc, out, err = self.snapshot("--no-push")
        self.assertIn("Warning: the snapshot includes reproducible build output", out + err)
        rc, out, err = self.snapshot("--no-push")
        self.assertIn("Note: the snapshot includes reproducible build output", out + err)
        (self.code / "__pycache__").mkdir()
        (self.code / "__pycache__" / "m.pyc").write_bytes(b"x")
        rc, out, err = self.snapshot("--no-push")
        self.assertIn("Warning: the snapshot includes reproducible build output", out + err)

    def test_a_memory_of_the_advice_that_cannot_be_written_is_said(self):
        from unittest import mock
        from git_remote_seafile import git_util
        real = git_util.write_atomic

        def refuse_that_file(path, *args, **kwargs):
            if pathlib.Path(path).name == "seafile-snapshot-advised-junk":
                raise PermissionError("denied")
            return real(path, *args, **kwargs)
        with mock.patch("git_remote_seafile.git_util.write_atomic", refuse_that_file):
            rc, out, err = self.snapshot("--no-push")
        self.assertIn("what was advised about build output could not be remembered", out + err)

    def test_the_second_run_exits_0_and_warns_of_nothing(self):
        for options in self.OPTION_SETS:
            with self.subTest(options=options):
                vault = self.tmp / ("vault-" + "-".join(o.strip("-*./") or "x" for o in options)[:60])
                self.run_tool("--source", self.code, "--vault", vault, *options, "--exit-warnings")
                rc, out, err = self.run_tool("--source", self.code, "--vault", vault, *options, "--exit-warnings")
                self.assertEqual(rc, 0, out + err)
                self.assertNotIn("Warning:", out + err)


class DefaultExcludesNeverDropWhatGitHolds(_SnapshotFixture):
    """Round 8 (Opus 6.2; class K): ``--default-excludes`` is a guess about reproducible output, and a committed file is never output.

    Sources are generated from a seed: committed files and nested repositories (committed files in them) under every recommended name, at depths 0 to 3, inside one another, in a source that is
    a repository or only a folder.  Whatever git holds in any of them must be in the snapshot: saying that a file was left out does not make it saved.  Four earlier finds (W161, W162,
    W172 and the one before) were this one property, found one shape at a time.
    """

    NAMES = ("node_modules", "venv", ".venv", "__pycache__", "dist", "build")

    KINDS = ("committed", "nested", "nested-in-nested", "in-package", "ignored")

    def _make(self, rng: "random.Random", root: pathlib.Path, seed: int) -> "set[str]":
        """Build a source in *root*; return what git holds in it (outer repository and every nested one), as paths below *root*."""
        def repo(folder: pathlib.Path) -> None:
            folder.mkdir(parents=True, exist_ok=True)
            _git(folder, "init", "-q", "-b", "main", ".")
            _git(folder, "config", "user.email", "dev@example.com")
            _git(folder, "config", "user.name", "Dev")

        def put(folder: pathlib.Path, name: str) -> pathlib.Path:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / name).write_bytes(f"{rng.random()}\n".encode())
            return folder / name

        outer_is_repo = (seed // len(self.KINDS)) % 2 == 0          # seeds 0 to 9 give every recommended name every kind of site, in a source that is a repository and in one that is not
        if outer_is_repo:
            repo(root)
        else:
            root.mkdir(parents=True, exist_ok=True)
        put(root, "README.md")
        repos = [root] if outer_is_repo else []
        for i, name in enumerate(self.NAMES + ("x.pyc",)):
            where = root / "/".join(rng.choice("abc") for _ in range(rng.randint(0, 2)))
            site = where / name
            kind = self.KINDS[(i + seed) % len(self.KINDS)]
            if name == "x.pyc":
                put(where, name)
                kind = "committed"
            elif kind == "committed":
                put(site / rng.choice(("m", "m/n")), "keep.py")
            elif kind == "nested":
                repo(site)
                put(site / "src", "app.py")
                repos.append(site)
            elif kind == "in-package":          # a checkout inside the folder the recommended name stands for (a fork cloned into ``node_modules``)
                repo(site / "pkg")
                put(site / "pkg", "index.js")
                repos.append(site / "pkg")
            elif kind == "nested-in-nested":
                repo(site)
                put(site, "lib.py")
                repos.append(site)
                inner = site / "vendor" / "inner"
                repo(inner)
                put(inner / "node_modules" / "pkg", "i.js")
                repos.append(inner)
            else:
                put(site, "junk.js")
                (where / ".gitignore").write_bytes(f"{name}/\n".encode())
        return self._commit_all(root, repos)

    @staticmethod
    def _commit_all(root: pathlib.Path, repos: "list[pathlib.Path]") -> "set[str]":
        """Commit what each repository holds (its own files that are not inside a nested repository of it, which commits them) and return everything git then tracks, below *root*."""
        held: "set[str]" = set()
        for folder in sorted(repos, key=lambda p: len(p.parts), reverse=True):
            inside = [r for r in repos if r != folder and folder in r.parents]
            skip = {str(r.relative_to(folder)).replace(os.sep, "/") for r in inside}
            names = [p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file() and ".git" not in p.relative_to(folder).parts]
            for n in names:
                if any(n == k or n.startswith(k + "/") for k in skip):
                    continue
                if _git(folder, "check-ignore", "-q", n).returncode == 0:
                    continue
                _git(folder, "add", "-f", n) if "node_modules" in n or "build" in n or "dist" in n or "venv" in n or n.endswith(".pyc") or "__pycache__" in n else _git(folder, "add", n)
            _git(folder, "commit", "-qm", "files", "--allow-empty")
            for tracked in _git(folder, "ls-files").stdout.split("\n"):
                if tracked:
                    held.add((folder / tracked).relative_to(root).as_posix())
        return held

    def test_what_git_holds_is_in_the_snapshot(self):
        for seed in range(int(os.environ.get("GRS_PROPERTY_SEEDS", "10"))):          # more with the variable set: a longer search, run when the rules change
            with self.subTest(seed=seed):
                root = self.tmp / f"gen{seed}"
                held = self._make(random.Random(seed), root, seed)
                vault = self.tmp / f"vault{seed}"
                if not (root / ".git").exists():          # a folder that is no repository has no identity to take: the vault is given one, as a person sets it
                    vault.mkdir()
                    _git(vault, "init", "-q", "-b", BRANCH, ".")
                    _git(vault, "config", "user.name", "t")
                    _git(vault, "config", "user.email", "t@example.invalid")
                rc, out, err = self.run_tool("--source", root, "--vault", vault, "--default-excludes", "--no-push")
                tree = set(_git(vault, "ls-tree", "-r", "--name-only", BRANCH).stdout.split()) if (vault / ".git").exists() else set()
                missing = sorted(held - tree)
                self.assertEqual(rc, 0, out + err)
                self.assertEqual(missing, [], f"seed {seed}: git holds files that the snapshot lacks (a recommended exclude is a guess, and a committed file is not output)\n{out}{err}")


class AStatusOfADamagedBranch(_SnapshotFixture):
    """Round 8 (W167 row 7): a branch file with nothing in it was shown as "no snapshots yet"."""

    def test_it_is_said_to_be_damaged(self):
        self.assertEqual(self.snapshot("--no-push")[0], 0)
        (self.vault / ".git" / "refs" / "heads" / BRANCH).write_bytes(b"")          # a ref file cut to nothing by a crash or a sync client
        from git_remote_seafile.snapshot import gitrun
        gitrun._TIP_READS.clear()          # what an earlier run in this process saw: a new process reads the ref again
        rc, out, err = self.run_tool("status", "--source", self.code, "--vault", self.vault)
        self.assertNotIn("has no commits yet", out)
        self.assertIn("Warning: the branch of this vault is damaged, so it cannot be said what was last snapshotted", out + err)


class ALockFileThatIsNotUtf8(_SnapshotFixture):
    """Round 8 (R5-11): a lock file holding bytes that are not UTF-8 raised ``UnicodeDecodeError`` out of the run instead of being read as a lock nobody can name."""

    def test_the_next_run_does_not_crash_on_it(self):
        self.assertEqual(self.snapshot("--dry-run")[0], 0)
        lock = self.vault / ".git" / "seafile-snapshot.lock"
        lock.write_bytes(b"\xff\xfe\x80 not text")
        from git_remote_seafile.snapshot import lock as lock_mod
        held = lock_mod.VaultLock(self.vault / ".git")
        self.assertIsNone(held.holder())
        held._reclaim_if_stale()          # decides, does not raise


class RecycledPidLockTests(_SnapshotFixture):
    """A crashed run's pid, later held by something else, must not block every later run."""

    def _write_lock(self, text: str) -> pathlib.Path:
        self.assertEqual(self.snapshot("--dry-run")[0], 0)  # makes the vault
        lock = self.vault / ".git" / "seafile-snapshot.lock"
        lock.write_text(text, encoding="utf-8")
        return lock

    def test_a_live_pid_with_a_different_start_time_is_a_dead_holder(self):
        token = snap.process_start_token(os.getpid())
        if token is None:
            self.skipTest("no process start time on this platform")
        self._write_lock(f"{socket.gethostname()} {os.getpid()} {token}x")          # the token is opaque: a number on Linux and Windows, a date on macOS
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("reclaiming a stale lock", out)

    def test_a_live_pid_with_the_same_start_time_is_a_live_holder(self):
        token = snap.process_start_token(os.getpid())
        if token is None:
            self.skipTest("no process start time on this platform")
        self._write_lock(f"{socket.gethostname()} {os.getpid()} {token}")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 1)
        self.assertIn("another snapshot is running", err)

    def test_a_lock_written_by_an_older_tool_is_judged_by_the_pid_alone(self):
        self._write_lock(f"{socket.gethostname()} {os.getpid()}")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 1)
        self.assertIn("another snapshot is running", err)


class ModificationTimeTests(_SnapshotFixture):
    """Git stores no timestamps; the snapshot records them and a restore applies them."""

    WHEN = 1_600_000_000  # 2020-09-13, nowhere near "now"

    def _age(self, name: str, seconds: int | None = None) -> int:
        stamp = (seconds or self.WHEN) * 1_000_000_000 + 123_456_700  # 100 ns: NTFS granularity
        os.utime(self.code / name, ns=(stamp, stamp))
        return stamp

    def _with_mtimes(self, value: str = "1") -> None:
        snap.ensure_vault(self.vault, BRANCH)
        _git(self.vault, "config", "snapshot.mtimes", value)

    def test_a_restore_puts_the_recorded_times_back(self):
        want = self._age("README.md")
        self._with_mtimes("1")
        rc, out, err = self.snapshot("--remote", str(self.remote))
        self.assertEqual(rc, 0, out + err)
        self.assertIn(".seafile-payload/mtimes.json", self.tree())
        rc, out, err = self.restore_to(self.restored)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("restored the modification time of", out)
        self.assertEqual((self.restored / "README.md").stat().st_mtime_ns, want)

    def test_a_local_only_snapshot_records_nothing_unless_asked(self):
        self.assertEqual(self.snapshot()[0], 0)
        self.assertNotIn(".seafile-payload/mtimes.json", self.tree())

    def test_touching_a_file_does_not_make_a_new_snapshot(self):
        self._age("README.md")
        self._with_mtimes("1")
        self.assertEqual(self.snapshot()[0], 0)
        before = self.commits()
        self._age("README.md", self.WHEN + 86_400)  # touched, same bytes
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.commits(), before)
        self.assertIn("no changes since the last snapshot", out)

    def test_new_content_records_its_own_time(self):
        self._age("README.md")
        self._with_mtimes("1")
        self.assertEqual(self.snapshot()[0], 0)
        (self.code / "README.md").write_bytes(b"changed\n")
        later = self._age("README.md", self.WHEN + 5 * 86_400)
        self.assertEqual(self.snapshot("--remote", str(self.remote))[0], 0)
        rc, out, err = self.restore_to(self.restored)
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((self.restored / "README.md").stat().st_mtime_ns, later)

    def test_a_reverted_source_does_not_sort_before_an_object_built_from_what_it_replaced(self):
        # s.c: A -> B (s.o rebuilt from B, no snapshot taken) -> A again.  Snapshot 2
        # sees s.c's content equal to snapshot 1's, and the old per-file "first
        # seen" rule gave it its original, older time: before s.o, so a restore
        # made `make` keep an object built from B.
        (self.code / "s.c").write_bytes(b"A\n")
        (self.code / "s.o").write_bytes(b"built from A\n")
        os.utime(self.code / "s.c", ns=(self.WHEN * 10**9,) * 2)
        os.utime(self.code / "s.o", ns=((self.WHEN + 10) * 10**9,) * 2)
        self._with_mtimes("1")
        self.assertEqual(self.snapshot()[0], 0)
        (self.code / "s.c").write_bytes(b"B\n")
        (self.code / "s.o").write_bytes(b"built from B\n")
        os.utime(self.code / "s.o", ns=((self.WHEN + 30) * 10**9,) * 2)
        (self.code / "s.c").write_bytes(b"A\n")  # reverted: identical to snapshot 1's content
        reverted = (self.WHEN + 40) * 10**9
        os.utime(self.code / "s.c", ns=(reverted, reverted))
        self.assertEqual(self.snapshot()[0], 0)
        record = json.loads(_git(self.vault, "show", f"{BRANCH}:.seafile-payload/mtimes.json").stdout)
        self.assertEqual(record["files"]["s.c"], reverted)
        self.assertGreater(record["files"]["s.c"], record["files"]["s.o"])

    def test_a_local_run_keeps_recording_when_the_last_snapshot_did(self):
        self._age("README.md")
        self._with_mtimes("1")
        self.assertEqual(self.snapshot()[0], 0)
        _git(self.vault, "config", "--unset", "snapshot.mtimes")  # nothing remembered, nothing typed
        (self.code / "more.txt").write_bytes(b"more\n")
        rc, out, err = self.snapshot()  # no remote: the default alone would say "off"
        self.assertEqual(rc, 0, out + err)
        self.assertIn(".seafile-payload/mtimes.json", self.tree())

    def test_the_choice_is_remembered_and_can_be_reversed(self):
        self._with_mtimes("1")
        self.assertEqual(self.snapshot()[0], 0)
        (self.code / "more.txt").write_bytes(b"x\n")
        self.assertEqual(self.snapshot()[0], 0)  # remembered
        self.assertIn(".seafile-payload/mtimes.json", self.tree())
        (self.code / "more2.txt").write_bytes(b"y\n")
        self._with_mtimes("0")
        self.assertEqual(self.snapshot()[0], 0)
        self.assertNotIn(".seafile-payload/mtimes.json", self.tree())

    @unittest.skipUnless(os.name == "nt", "extended_path is the identity elsewhere")
    def test_a_recorded_time_past_max_path_is_applied(self):
        """gemini-S2-6 b (review c305b0a; simulated, this machine may have long paths on): a plain ``resolve``
        of a folder past 260 characters raised without LongPathsEnabled and the time was skipped."""
        into = self.tmp / "into-long"
        deep = into / ("a" * 90) / ("b" * 90) / ("c" * 90)
        os.makedirs(snap.extended_path(deep))
        (snap.extended_path(deep) / "f.txt").write_bytes(b"x")
        rel = "/".join(["a" * 90, "b" * 90, "c" * 90, "f.txt"])
        (into / ".seafile-payload").mkdir()
        record = {"format": 1, "files": {rel: 1_500_000_000_000_000_000}}
        (into / ".seafile-payload" / "mtimes.json").write_text(json.dumps(record), encoding="utf-8")
        real = pathlib.Path.resolve

        def resolve(self, *args, **kwargs):
            text = str(self)
            if len(text) > 260 and not text.startswith(chr(92) * 2 + "?"):
                raise OSError(206, "The filename or extension is too long")
            return real(self, *args, **kwargs)

        with unittest.mock.patch.object(pathlib.Path, "resolve", resolve):
            self.assertEqual(snap.apply_recorded_mtimes(into), (1, 0))
        self.assertEqual(os.stat(snap.extended_path(deep / "f.txt")).st_mtime_ns, 1_500_000_000_000_000_000)

    def test_a_hostile_record_cannot_reach_outside_the_restored_tree(self):
        victim = self.tmp / "victim.txt"
        victim.write_bytes(b"keep\n")
        before = victim.stat().st_mtime_ns
        into = self.tmp / "into"
        (into / ".seafile-payload").mkdir(parents=True)
        (into / "ok.txt").write_bytes(b"ok\n")
        record = {
            "format": 1,
            "files": {
                "ok.txt": 1_500_000_000_000_000_000,
                "../victim.txt": 1_500_000_000_000_000_000,
                "/etc/passwd": 1_500_000_000_000_000_000,
                ".git/config": 1_500_000_000_000_000_000,
                "bad.txt": True,
                "neg.txt": -5,
            },
        }
        (into / ".seafile-payload" / "mtimes.json").write_text(json.dumps(record), encoding="utf-8")
        applied, skipped = snap.apply_recorded_mtimes(into)
        self.assertEqual(applied, 1)
        self.assertGreaterEqual(skipped, 4)
        self.assertEqual(victim.stat().st_mtime_ns, before)
        self.assertEqual((into / "ok.txt").stat().st_mtime_ns, 1_500_000_000_000_000_000)

    def test_a_times_entry_is_not_carried_into_dot_git_by_a_committed_link(self):
        # fable-S2-5: ``tool/config`` beside a link ``tool -> .git`` set the time of .git/config.
        into = self.tmp / "into-link"
        (into / ".seafile-payload").mkdir(parents=True)
        (into / ".git").mkdir()
        config = into / ".git" / "config"
        config.write_bytes(b"[core]\n")
        before = config.stat().st_mtime_ns
        try:
            os.symlink(".git", into / "tool", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("this account cannot create a symbolic link")
        record = {"format": 1, "files": {"tool/config": 1_500_000_000_000_000_000}}
        (into / ".seafile-payload" / "mtimes.json").write_text(json.dumps(record), encoding="utf-8")
        self.assertEqual(snap.apply_recorded_mtimes(into), (0, 1))
        self.assertEqual(config.stat().st_mtime_ns, before)

    def test_the_windows_name_check_is_not_asked_of_a_posix_restore(self):
        # gemini-S2-6: a ``:`` or a trailing dot is a legal name off Windows and lost its recorded time.
        into = self.tmp / "into-posix"
        (into / ".seafile-payload").mkdir(parents=True)
        record = {"format": 1, "files": {"a:b.txt": 1_500_000_000_000_000_000}}
        (into / ".seafile-payload" / "mtimes.json").write_text(json.dumps(record), encoding="utf-8")
        # Only this module is told "posix": with ``os.name`` itself changed, ``Path`` of Python 3.10 on Windows refuses to be made
        elsewhere = types.SimpleNamespace(**{**vars(os), "name": "posix"})
        with unittest.mock.patch.object(snap.payload_manifest, "windows_name_problem", side_effect=AssertionError("asked")), \
                unittest.mock.patch.object(snap.mtimes, "os", elsewhere):
            applied, skipped = snap.apply_recorded_mtimes(into)       # no such file here: skipped, not refused
        self.assertEqual((applied, skipped), (0, 1))

    def test_a_record_of_another_format_is_not_applied(self):
        """gemini-4-hydrogen-2-E2: ``mtimes.json`` carried a format and nothing read it."""
        into = self.tmp / "into-format"
        (into / ".seafile-payload").mkdir(parents=True)
        (into / "ok.txt").write_bytes(b"ok\n")
        before = (into / "ok.txt").stat().st_mtime_ns
        record = {"format": 2, "files": {"ok.txt": 1_500_000_000_000_000_000}}
        (into / ".seafile-payload" / "mtimes.json").write_text(json.dumps(record), encoding="utf-8")
        self.assertEqual(snap.apply_recorded_mtimes(into), (0, 1))
        self.assertEqual((into / "ok.txt").stat().st_mtime_ns, before)

    def test_a_snapshot_without_a_record_restores_exactly_as_before(self):
        self._with_mtimes("0")
        self.assertEqual(self.snapshot("--remote", str(self.remote))[0], 0)
        rc, out, err = self.restore_to(self.restored)
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("modification time", out)


class OddNameAndLockFailureTests(_SnapshotFixture):
    """ROADMAP T-5..T-8: names git quotes, an unwritable lock, a dead flag."""

    def test_a_lock_that_cannot_be_written_leaves_nothing_behind(self):
        self.snapshot()
        lock = self.vault / ".git" / "seafile-snapshot.lock"
        with unittest.mock.patch("os.fsync", side_effect=OSError(28, "no space left")):
            with self.assertRaises(snap.SnapshotError) as ctx:
                snap.VaultLock(self.vault / ".git").__enter__()
        self.assertIn("could not record the lock holder", str(ctx.exception))
        # Unlinking an open file fails on Windows, so this also proves the
        # descriptor was closed.
        self.assertFalse(lock.exists())
        rc, _, err = self.snapshot("--dry-run")
        self.assertEqual(rc, 0, err)

    @unittest.skipIf(os.name == "nt", "NTFS cannot hold these names")
    def test_verify_restore_hashes_names_that_start_with_a_quote_or_hold_a_newline(self):
        repo = self.tmp / "oddnames"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main", ".")
        names = ['"quoted.txt', "two\nlines.txt", "-dash.txt", "plain.txt"]
        for name in names:
            (repo / name).write_bytes(b"data " + name.encode() + b"\n")
        _git(repo, "add", "-A", "--", ".")
        _git(repo, "-c", "user.email=e@x", "-c", "user.name=v", "commit", "-qm", "odd")
        self.assertEqual(snap.verify_restore(repo, "HEAD"), [])
        (repo / '"quoted.txt').write_bytes(b"changed\n")
        (repo / "two\nlines.txt").write_bytes(b"changed\n")
        self.assertEqual(
            sorted(snap.verify_restore(repo, "HEAD")), sorted(['"quoted.txt', "two\nlines.txt"])
        )

    @unittest.skipUnless(_holds_non_utf8_names(), "this filesystem cannot hold a non-UTF-8 name")
    def test_a_non_utf8_name_survives_an_exclude_run(self):
        raw = os.fsencode(self.code) + b"/bad_\xff_name.txt"
        try:
            with open(raw, "wb") as fh:
                fh.write(b"latin1\n")
        except OSError:
            self.skipTest("this filesystem refuses non-UTF-8 names")
        rc, out, err = self.snapshot("--no-push", "--exclude", "dist")
        self.assertEqual(rc, 0, out + err)
        names = _git(self.vault, "ls-tree", "-r", "--name-only", "-z", BRANCH).stdout
        self.assertTrue(any(n.startswith("bad_") for n in names.split("\0")))
        self.assertNotIn("dist/bundle.js", names)


class StatusTests(_SnapshotFixture):
    """``--status`` answers "is my backup current?" without staging anything.

    The comparison is deliberately stat-based and says so; these tests pin the
    answer it gives from the records a snapshot writes, and the shapes of the
    report a scheduler (or a person) reads.
    """

    def status(self, *extra: object) -> tuple[int, str, str]:
        return self.run_tool(
            "status", "--source", self.code, "--vault", self.vault, *extra
        )

    def test_a_source_with_no_vault_reports_that_and_the_settings(self):
        rc, out, err = self.status()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("nothing has been snapshotted", out)
        # The tool prints the resolved path: /private/var on macOS, the long
        # form of an 8.3 short name (RUNNER~1) on a Windows runner.
        self.assertIn(f"source        : {self.code.resolve()}", out)
        self.assertIn("payload mode  : off", out)

    def _fingerprint(self) -> dict[str, tuple[int, int, str]]:
        """Every file of the vault and of the source: size, mtime and content hash."""
        seen: dict[str, tuple[int, int, str]] = {}
        for root in (self.vault, self.code):
            for path in sorted(root.rglob("*")):
                if path.is_file():
                    info = path.stat()
                    seen[str(path)] = (info.st_size, info.st_mtime_ns,
                                       hashlib.sha256(path.read_bytes()).hexdigest())
        return seen

    def test_status_and_maintain_write_nothing(self):
        """Both are documented as read-only, and only reviewers' one-off runs held it (T23):
        not the vault's index or config, not a lock file, not the source."""
        snap.ensure_vault(self.vault, BRANCH)
        _git(self.vault, "config", "snapshot.mtimes", "1")
        self.assertEqual(self.snapshot("--no-push")[0], 0)
        (self.code / "later.txt").write_text("a change status should count, not record\n")
        before = self._fingerprint()
        rc, out, err = self.status()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("1 new", out)
        rc, out, err = self.run_tool("maintain", "--source", self.code, "--vault", self.vault)
        self.assertEqual(rc, 0, out + err)
        after = self._fingerprint()
        changed = sorted(p for p in set(before) | set(after) if before.get(p) != after.get(p))
        self.assertEqual(changed, [], "a read-only mode wrote to the vault or the source")

    def test_a_fresh_snapshot_reports_zero_changes(self):
        snap.ensure_vault(self.vault, BRANCH)
        _git(self.vault, "config", "snapshot.mtimes", "1")
        self.assertEqual(self.snapshot("--no-push")[0], 0)
        rc, out, err = self.status()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("last snapshot :", out)
        self.assertIn("changed since: 0 file(s), 0 new, 0 deleted", out)
        self.assertIn("size-and-mtime comparison", out, "the heuristic must be named in the report")
        self.assertIn("lock          : free", out)

    def test_an_unreadable_directory_is_named_not_counted_as_deleted(self):
        """A real run stops on a directory git cannot open; the status that
        forecasts it must not call the files under it deleted and say nothing.
        Fed git's own warning so it runs on every platform."""
        (self.code / "locked").mkdir()
        (self.code / "locked" / "b.txt").write_bytes(b"b\n")
        snap.ensure_vault(self.vault, BRANCH)
        _git(self.vault, "config", "snapshot.mtimes", "1")
        self.assertEqual(self.snapshot("--no-push")[0], 0)
        real_git = snap.git

        def git_with_a_warning(git_dir, work_tree, args, **kw):
            proc = real_git(git_dir, work_tree, args, **kw)
            if args[:1] == ["ls-files"] and "-o" in args and "-z" in args:
                kept = "\0".join(
                    p for p in proc.stdout.split("\0") if p and not p.startswith("locked/")
                ) + "\0"
                return subprocess.CompletedProcess(
                    proc.args, proc.returncode, kept,
                    "warning: could not open directory 'locked/': Permission denied\n",
                )
            return proc

        with unittest.mock.patch.object(snap.gitrun, "git", git_with_a_warning):
            rc, out, err = self.status()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("0 deleted", out)
        self.assertNotIn("deleted: locked", out)
        self.assertIn("unreadable: locked/", out)
        self.assertIn("could not be read", out)
        self.assertIn("a snapshot run stops", out)

    def test_paths_no_run_would_capture_are_not_reported_as_new(self):
        """A run filters out probe debris, the reserved directory and anything
        behind a Windows junction; a status that listed them as new would never
        reach zero.  The junction predicate is injected so this runs everywhere."""
        snap.ensure_vault(self.vault, BRANCH)
        _git(self.vault, "config", "snapshot.mtimes", "1")
        self.assertEqual(self.snapshot("--no-push")[0], 0)
        (self.code / ".grs-clock-probe-1-2").write_bytes(b"x")
        (self.code / ".seafile-payload").mkdir()
        (self.code / ".seafile-payload" / "README.txt").write_bytes(b"x")
        (self.code / "link").mkdir()
        (self.code / "link" / "deep.txt").write_bytes(b"x")

        def behind(path: str, self_too: bool = False) -> bool:
            return path.startswith("link/") or (self_too and path == "link")

        with unittest.mock.patch.object(snap.status, "_status_junction_filter", lambda _src: behind):
            rc, out, err = self.status()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("changed since: 0 file(s), 0 new, 0 deleted", out)
        # Without the junction predicate only that one path is a real "new" file.
        rc, out, err = self.status()
        self.assertIn("1 new", out)
        self.assertIn("new: link/deep.txt", out)

    def test_a_rewrite_that_keeps_the_mtime_but_not_the_size_is_seen(self):
        """The record held an mtime only, so a copy tool that preserves timestamps (or
        a deliberate utime) hid a rewrite of a different length: the report said
        nothing had changed and the next run committed it.  Three reviews found it."""
        snap.ensure_vault(self.vault, BRANCH)
        _git(self.vault, "config", "snapshot.mtimes", "1")
        self.assertEqual(self.snapshot("--no-push")[0], 0)
        record = json.loads(_git(self.vault, "show", f"{BRANCH}:.seafile-payload/mtimes.json").stdout)
        self.assertEqual(record["sizes"]["README.md"], len((self.code / "README.md").read_bytes()))
        self.assertEqual(set(record["sizes"]) - set(record["files"]), set())
        before = (self.code / "README.md").stat()
        (self.code / "README.md").write_bytes(b"a much longer line than before, same mtime\n")
        os.utime(self.code / "README.md", ns=(before.st_atime_ns, before.st_mtime_ns))
        rc, out, err = self.status()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("changed since: 1 file(s), 0 new, 0 deleted", out)
        self.assertIn("changed: README.md", out)

    def test_a_snapshot_recorded_before_sizes_existed_is_compared_by_mtime_alone(self):
        snap.ensure_vault(self.vault, BRANCH)
        _git(self.vault, "config", "snapshot.mtimes", "1")
        self.assertEqual(self.snapshot("--no-push")[0], 0)
        before = (self.code / "README.md").stat()
        (self.code / "README.md").write_bytes(b"a much longer line than before, same mtime\n")
        os.utime(self.code / "README.md", ns=(before.st_atime_ns, before.st_mtime_ns))
        with unittest.mock.patch.object(snap.mtimes, "_recorded_sizes", return_value={}):
            rc, out, err = self.status()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("changed since: 0 file(s), 0 new, 0 deleted", out)
        self.assertIn("mtime alone for an older snapshot", out)

    def test_status_says_whether_the_newest_snapshot_left_this_vault(self):
        """After a ``--no-push`` run the local tip is a snapshot the remote never
        received, and ``--status`` printed its time and "0 changed" as if all were
        well.  The vault records the tip it last pushed; the report compares."""
        snap.ensure_vault(self.vault, BRANCH)
        _git(self.vault, "config", "snapshot.mtimes", "1")
        self.assertEqual(self.snapshot("--remote", str(self.remote))[0], 0)
        rc, out, err = self.status()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("pushed        : yes", out)

        (self.code / "README.md").write_bytes(b"changed and not pushed\n")
        self.assertEqual(self.snapshot("--no-push")[0], 0)
        rc, out, err = self.status()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("pushed        : NO -- 1 snapshot(s) were taken after the last push", out)
        doc = json.loads(self.status("--json")[1])["result"]["status"]
        self.assertIs(doc["pushed"], False)
        self.assertEqual(doc["unpushed"], 1)

        # the next real run pushes it, and the report follows
        self.assertEqual(self.snapshot("--remote", str(self.remote))[0], 0)
        rc, out, err = self.status()
        self.assertIn("pushed        : yes", out)
        doc = json.loads(self.status("--json")[1])["result"]["status"]
        self.assertIs(doc["pushed"], True)
        self.assertEqual(doc["unpushed"], 0)

    def test_a_push_to_another_remote_is_not_reported_as_pushed_to_this_one(self):
        # fable-S3-3: the record named only the branch and the commit, so a re-pointed vault said "yes".
        snap.ensure_vault(self.vault, BRANCH)
        _git(self.vault, "config", "snapshot.mtimes", "1")
        self.assertEqual(self.snapshot("--remote", str(self.remote))[0], 0)
        elsewhere = self.tmp / "elsewhere.git"
        _git(self.tmp, "init", "-q", "--bare", str(elsewhere))
        rc, out, err = self.status("--remote", str(elsewhere))
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("pushed        : yes", out)
        doc = json.loads(self.status("--remote", str(elsewhere), "--json")[1])["result"]["status"]
        self.assertIsNone(doc["pushed"])
        # the remote that was pushed to still reads as pushed, and an old two-field record keeps its meaning
        self.assertIs(json.loads(self.status("--json")[1])["result"]["status"]["pushed"], True)
        tip = snap._read_config_key(self.vault / ".git", "snapshot.pushed").split()[:2]
        _git(self.vault, "config", "snapshot.pushed", " ".join(tip))
        self.assertIs(json.loads(self.status("--remote", str(elsewhere), "--json")[1])["result"]["status"]["pushed"], True)

    def test_a_record_of_another_format_is_not_read_by_status(self):
        # gemini-S2-5: apply_recorded_mtimes refused it; the two readers here did not.
        doc = json.dumps({"format": 2, "files": {"a.txt": 5}, "sizes": {"a.txt": 1}}).encode()
        with unittest.mock.patch.object(snap.gitrun, "read_file", return_value=doc):
            self.assertEqual(snap._recorded_mtimes(self.vault / ".git", self.code, "HEAD"), {})
            self.assertEqual(snap._recorded_sizes(self.vault / ".git", self.code, "HEAD"), {})
            self.assertFalse(snap.has_usable_mtimes(self.vault / ".git", self.code, "HEAD"))
        with unittest.mock.patch.object(snap.gitrun, "read_file", return_value=json.dumps({"format": 1, "files": {}}).encode()):
            self.assertTrue(snap.has_usable_mtimes(self.vault / ".git", self.code, "HEAD"))

    def test_a_record_of_no_files_still_counts_as_a_record(self):
        # gemini-S3-3: a tree of payload-only files has "files": {}, and a new file read as "uncomparable".
        snap.ensure_vault(self.vault, BRANCH)
        _git(self.vault, "config", "snapshot.mtimes", "1")
        self.assertEqual(self.snapshot("--no-push")[0], 0)
        (self.code / "added.txt").write_bytes(b"new\n")
        with unittest.mock.patch.object(snap.mtimes, "_recorded_mtimes", return_value={}):
            rc, out, err = self.status()
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("could not be compared", out)
        self.assertIn("new: added.txt", out)

    def test_status_says_payload_is_off_when_it_is_off(self):
        # gemini-S3-4: "--no-payload" printed "files of 0 or more".
        rc, out, err = self.status("--no-payload")
        self.assertEqual(rc, 0, out + err)
        self.assertRegex(out, r"payload mode\s*: off")
        self.assertNotIn("files of 0", out)

    def test_a_vault_that_never_recorded_a_push_says_so_instead_of_guessing(self):
        self.assertEqual(self.snapshot("--remote", str(self.remote))[0], 0)
        _git(self.vault, "config", "--unset", "snapshot.pushed")
        rc, out, err = self.status()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("pushed        : not recorded", out)
        doc = json.loads(self.status("--json")[1])["result"]["status"]
        self.assertIsNone(doc["pushed"])

    def test_a_vault_with_no_remote_prints_no_pushed_line(self):
        self.assertEqual(self.snapshot("--no-push")[0], 0)
        rc, out, err = self.status()
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("pushed        :", out)

    def test_the_report_says_it_cannot_tell_whether_the_snapshot_was_pushed(self):
        snap.ensure_vault(self.vault, BRANCH)
        _git(self.vault, "config", "snapshot.mtimes", "1")
        self.assertEqual(self.snapshot("--no-push")[0], 0)
        rc, out, err = self.status()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("does not contact the remote", out)
        self.assertIn("not a look at the server", out)
        self.assertIn("for a git-stored one whose snapshot recorded sizes", out)

    def test_changes_are_named_and_counted(self):
        snap.ensure_vault(self.vault, BRANCH)
        _git(self.vault, "config", "snapshot.mtimes", "1")
        self.assertEqual(self.snapshot("--no-push")[0], 0)
        (self.code / "README.md").write_bytes(b"changed\n")
        (self.code / "added.txt").write_bytes(b"new\n")
        (self.code / "app.log").unlink()
        rc, out, err = self.status()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("changed since: 1 file(s), 1 new, 1 deleted", out)
        self.assertIn("changed: README.md", out)
        self.assertIn("new: added.txt", out)
        self.assertIn("deleted: app.log", out)

    def test_a_touched_file_shows_as_changed_and_the_report_says_why(self):
        """A touch (same bytes, new time) is flagged: the heuristic errs loud.

        The run itself treats a byte-identical tree as nothing to do, so the
        report's Note names both directions of the error -- a change that keeps
        size and mtime hides, and a touch shows.
        """
        snap.ensure_vault(self.vault, BRANCH)
        _git(self.vault, "config", "snapshot.mtimes", "1")
        self.assertEqual(self.snapshot("--no-push")[0], 0)
        (self.code / "README.md").write_bytes(b"hello\n")
        import os as _os
        _os.utime(self.code / "README.md", ns=(1, 1))
        rc, out, err = self.status()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("changed: README.md", out)
        self.assertIn("though the next run would find nothing new", out)

    def test_a_held_lock_is_reported(self):
        snap.ensure_vault(self.vault, BRANCH)
        _git(self.vault, "config", "snapshot.mtimes", "1")
        self.assertEqual(self.snapshot("--no-push")[0], 0)
        lock = self.vault / ".git" / "seafile-snapshot.lock"
        lock.write_text(f"{socket.gethostname()} 999999 start\n", encoding="utf-8")
        rc, out, err = self.status()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("lock          : held by", out)

    def test_status_is_json_too(self):
        snap.ensure_vault(self.vault, BRANCH)
        _git(self.vault, "config", "snapshot.mtimes", "1")
        self.assertEqual(self.snapshot("--no-push")[0], 0)
        (self.code / "README.md").write_bytes(b"changed\n")
        rc, out, err = self.status("--json")
        self.assertEqual(rc, 0, out + err)
        doc = json.loads(out)
        self.assertEqual(doc["mode"], "status")
        self.assertEqual(doc["result"]["status"]["changed"], 1)
        self.assertEqual(doc["result"]["status"]["new"], 0)

    def test_json_carries_every_key_even_when_nothing_can_be_compared(self):
        """No vault used to give ``{"snapshots": 0}`` alone, so a scheduler's
        ``.changed == 0`` read null; the counts are null, which never equals 0."""
        rc, out, err = self.status("--json")
        self.assertEqual(rc, 0, out + err)
        status = json.loads(out)["result"]["status"]
        for key in ("tip", "comparable", "changed", "new", "deleted", "unreadable", "uncompared"):
            self.assertIn(key, status)
        self.assertIs(status["comparable"], False)
        self.assertIsNone(status["changed"])
        self.assertEqual(status["snapshots"], 0)

    def test_a_new_repository_with_a_git_file_is_reported_as_its_files_only(self):
        """Review 06cc623 (gemini E3): the status walked embedded repositories with its
        own copy of the capture's walk, which skipped ``.git`` only as a folder -- so a
        submodule's (or separate-git-dir's) ``.git`` pointer file read as new, while no
        snapshot ever captures it."""
        snap.ensure_vault(self.vault, BRANCH)
        _git(self.vault, "config", "snapshot.mtimes", "1")
        self.assertEqual(self.snapshot("--no-push")[0], 0)
        nested = self.code / "sub_new"
        _git(self.tmp, "init", "-q", "--separate-git-dir", str(self.tmp / "sepgit"), str(nested))
        self.assertTrue((nested / ".git").is_file())
        (nested / "a.txt").write_bytes(b"a\n")
        rc, out, err = self.status()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("new: sub_new/a.txt", out)
        self.assertNotIn("sub_new/.git", out)
        self.assertIn("1 new", out)

    def test_status_refuses_the_options_of_a_snapshot_run(self):
        rc, out, err = self.status("--rehash")
        self.assertEqual(rc, snap.EXIT_USAGE, out + err)
        self.assertIn("--rehash does not apply to status", err)
        for flag in ("--no-push", "--dry-run"):
            rc, out, err = self.status(flag)
            self.assertEqual(rc, snap.EXIT_USAGE, out + err)
            self.assertIn(f"{flag} does not apply to status", err)


class RememberedSettingWriteTests(_SnapshotFixture):
    def test_a_payload_setting_that_cannot_be_written_is_an_error_not_silence(self):
        # fable-S3-4: a stale config.lock left --no-payload "remembered" with exit 0.
        self.assertEqual(self.snapshot("--no-push")[0], 0)
        (self.vault / ".git" / "config.lock").write_text("")
        with self.assertRaises(snap.SnapshotError) as caught:
            snap.remember_payload_value(self.vault, "0", dry_run=False)
        self.assertIn("snapshot.payload", str(caught.exception))
        with self.assertRaises(snap.SnapshotError):
            snap.remember_payload_ratio(self.vault, 0.5, dry_run=False)
        with self.assertRaises(snap.SnapshotError):
            snap.remember_tuning(self.vault, {"ratio": 0.5, "upload": 1.0, "single": 1.0}, dry_run=False)


class LinkAndPlacementTests(unittest.TestCase):
    def test_a_windows_link_target_with_backslashes_equals_the_portable_one(self):
        # fable-S4-4
        self.assertTrue(snap.link_text_equal(b"d/t.txt", b"d\\t.txt", windows=True))
        self.assertTrue(snap.link_text_equal(b"../mk/d/t.txt", b"..\\mk\\d\\t.txt", windows=True))
        self.assertTrue(snap.link_text_equal(b"C:/x/y", b"\\\\?\\C:\\x\\y", windows=True))
        self.assertFalse(snap.link_text_equal(b"d/t.txt", b"d\\u.txt", windows=True))
        self.assertFalse(snap.link_text_equal(b"d/t.txt", b"d\\t.txt", windows=False))   # POSIX: a backslash is a name

    def test_a_download_that_verified_is_not_fetched_again_because_it_could_not_be_placed(self):
        # fable-S3-6: three tries on any exception re-downloaded a 50 GiB object three times.
        import tempfile as _tf

        data = b"payload bytes"
        item = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        downloads: list[int] = []

        class Client:
            def download_file_to(self, rid, path, part, max_bytes=None, resume_from=0):
                downloads.append(1)
                pathlib.Path(part).write_bytes(data)
                return True

        with _tf.TemporaryDirectory() as td:
            scratch, dest = pathlib.Path(td), pathlib.Path(td) / "out.bin"
            with unittest.mock.patch.object(snap.payload_restore.fileplace, "place_new", side_effect=PermissionError(13, "refused")):
                why = snap._download_verified(Client(), "rid", ["/p"], dest, item, scratch)
            self.assertIn("could not place", why)
            self.assertEqual(len(downloads), 1)
            downloads.clear()
            self.assertIsNone(snap._download_verified(Client(), "rid", ["/p"], dest, item, scratch))
            self.assertEqual(dest.read_bytes(), data)


if __name__ == "__main__":
    unittest.main()
