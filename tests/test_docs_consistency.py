"""Doc claims that can be executed, so they cannot quietly drift.

Every inconsistency this project has shipped was a *claim about the code* that
nothing checked:

* a README badge advertising Python 3.8 for a package that needs 3.9;
* a USER_GUIDE section describing an `autogc` feature that had never worked;
* a test count frozen at "49 tests" while the suite grew to 192;
* a DESIGN entry naming a delete endpoint the code had moved away from.

None of those were typos.  Each was a statement about the code that was true
when it was written, after which the code moved and the prose did not.  Prose
cannot be verified in general -- but a specific subset can: the claims that name
something *mechanical*.  A config key, an environment variable, a subcommand, a
default value, a version floor.  Those are cross-referenced here, in both
directions, so a key that exists but is undocumented fails as loudly as a
documented key that does not exist.

What is deliberately **not** here is whether the prose is *true*.  A test can
check that `seafile.autogc` is read by the code, and that its documented default
matches the code's; it cannot check that the paragraph explaining auto-GC is an
honest account of the behaviour.  That part stays a review job, and pretending
otherwise would just relocate the problem.

Extraction is by regex over the source, not by import.  That is a deliberate
trade: it keeps this file independent of the code's structure, but it means a
key assembled at runtime (``get_git_config_bool(f"seafile.{name}")``) would go
unseen.  Nothing does that today; if something starts to, these tests must grow
an AST pass rather than silently passing.
"""

from __future__ import annotations

import fnmatch
import re
import shutil
import subprocess
import unittest
from pathlib import Path

from git_remote_seafile import MINIMUM_PYTHON

_ROOT = Path(__file__).resolve().parent.parent
_SOURCE = _ROOT / "git_remote_seafile"

# The shipped documentation.  PROPOSALS.md is excluded on purpose: it is
# gitignored, so a claim in it never reaches a user and correcting one there
# would not ship either.
_DOC_NAMES = (
    "README.md",
    "USER_GUIDE.md",
    "SNAPSHOT_GUIDE.md",
    "AUTOMATION.md",
    "UPGRADING.md",
    "LIMITATIONS.md",
    "DESIGN.md",
    "ARCHITECTURE.md",
    "SECURITY.md",
    "RUNBOOK.md",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "ROADMAP.md",
    "SNAPSHOT.md",
    "PAYLOAD.md",
    "CODE_OF_CONDUCT.md",
)

# Config keys are written in backticks throughout the docs.  Requiring the
# backticks is what keeps `https://seafile.example.com` and `.git-seafile.json`
# out of the results.
_DOC_CONFIG_KEY = re.compile(r"`(seafile\.[a-z][a-z0-9]*)`")

# A *read* of a config key.  Only literal calls are seen (see the module
# docstring).  The trusted readers count too: `get_trusted_git_config_bool` is
# the system/global-scoped reader safety.py uses for `seafile.skipsafetychecks`,
# and `get_trusted_git_config_int` is the same pattern for
# `seafile.gittimeout`.  Both are documented settings like any other; they just
# refuse to answer to repo-local config.
_CODE_CONFIG_READ = re.compile(r'get_(?:trusted_)?git_config_[a-z]+\("([^"]+)"\s*,\s*([^)]+)\)')

# An environment variable the code actually consults -- not merely one it
# mentions in an error message, which several do.
_CODE_ENV_READ = re.compile(
    r"os\.environ(?:\.get\(|\[)\s*[\"'](SEAFILE_[A-Z0-9_]+)[\"']"
)

_DOC_ENV = re.compile(r"\b(SEAFILE_[A-Z0-9_]+)\b")

# The Seafile sync-exclusion file.  The name belongs to the Seafile *desktop
# client* (its manual: create `seafile-ignore.txt` in the library root), so a
# variant spelling is not a style choice -- it names a file the client will
# never read.
#
# One pattern serves both sides.  Matching *every* occurrence, quoted or not,
# is deliberate: the name also reaches users through the helper's error
# messages (`... add 'seafile-git/' to <path>/seafile-ignore.txt`), and a
# dotted spelling there would misdirect them just as effectively as one in the
# guide.  `[\w.-]` stops at `/`, `<`, `>` and backticks, so
# `<library-root>/seafile-ignore.txt` yields the bare name.
_IGNORE_NAME = re.compile(r"[\w.-]*seafile-ignore\.txt")

# Checked only when present: PROPOSALS.md is gitignored, so it is absent from a
# CI checkout.  It is included because it is the one file that actually carried
# the misspelling -- being unshipped is why nothing noticed.
_OPTIONAL_DRAFTS = ("PROPOSALS.md",)

# Keys that used to be settings and are documented *as retired* (so someone who
# still has one in their config learns what happened).  They are deliberately
# not read as settings by the code, which is what the "documented but never
# read" direction would otherwise reject.
_RETIRED_KEYS = frozenset({"seafile.locklease", "seafile.locktimeout", "seafile.locksettle", "seafile.gcmaxmib", "seafile.autogc"})

# Read by the code for the test suite's benefit only (the settlement window is
# fixed at one second for users).  Documenting it would advertise a way to
# switch off a race guard, which is the thing this variable exists *not* to be.
# The real-server tests' own opt-ins: SEAFILE_TEST_ALLOW_LIBRARY_CREATE lets one test create and delete a
# library, SEAFILE_TEST_BODY_LIMIT_MIB names the proxy limit the push test must get through.
_TEST_ONLY_ENV = frozenset({
    "SEAFILE_TEST_LOCK_SETTLE", "SEAFILE_TEST_LIBRARY",
    "SEAFILE_TEST_ALLOW_LIBRARY_CREATE", "SEAFILE_TEST_BODY_LIMIT_MIB",
    "SEAFILE_TEST_SECOND_TOKEN", "SEAFILE_TEST_SECOND_EMAIL", "SEAFILE_TEST_LARGE",
})

_CODE_SUBCOMMAND_EQ = re.compile(r'args\[0\]\s*==\s*"([^"]+)"')
_CODE_SUBCOMMAND_IN = re.compile(r"args\[0\]\s+in\s+\(([^)]+)\)")
# The separator must be spaces or tabs, not `\s`: several docs end a line with
# the bare program name and continue with something unrelated on the next line
# (`git-remote-seafile` / `pip install -e .` in the install instructions, and a
# mermaid `participant` in DESIGN), which a `\s+` would read as a subcommand.
_DOC_SUBCOMMAND = re.compile(r"git-remote-seafile[ \t]+([a-z][a-z-]*)")

# Subcommands that exist for the program's own sake rather than to do something
# to a repository.  They are documented as flags (`--version`), so the
# "implemented must be documented" direction skips them.
_PSEUDO_SUBCOMMANDS = frozenset({"help", "version"})

# `chck-auth` is documented *on purpose*: the user guide uses it as the worked
# example of a typo, to show what the unknown-command error looks like.  It is
# the one documented token that must not be a real subcommand.
_DOCUMENTED_NON_COMMANDS = frozenset({"chck-auth"})

# USER_GUIDE's behavioural-configuration table:
#   | `seafile.autogc` | — | `false` | Compact the remote automatically ... |
_DOC_CONFIG_TABLE_ROW = re.compile(
    r"^\|\s*`(seafile\.[a-z][a-z0-9]*)`\s*\|[^|]*\|\s*`([^`]*)`\s*\|",
    re.MULTILINE,
)


def _read(name: str) -> str:
    return (_ROOT / name).read_text(encoding="utf-8")


def _read_if_present(name: str) -> str | None:
    """Text of *name*, or ``None`` when the file is not in this checkout."""
    path = _ROOT / name
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8")


def _all_docs() -> dict[str, str]:
    return {name: _read(name) for name in _DOC_NAMES}


def _source_text() -> str:
    return "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted(_SOURCE.glob("*.py"))
    )


def _env_source_text() -> str:
    """Source that may read a documented environment variable.

    The package, plus the snapshot tool's modules: ``SEAFILE_SNAPSHOT_STALL_LIMIT``
    is read there, and a variable the *tools* read is as much a documented
    setting as one the helper reads.  (Config keys and subcommands stay
    package-only: the tools define neither.)
    """
    tool_paths = sorted((_SOURCE / "snapshot").glob("*.py"))
    tool_paths.append(_ROOT / "tools" / "seafile_doctor.py")
    tool_text = "\n".join(
        path.read_text(encoding="utf-8") for path in tool_paths if path.is_file()
    )
    return _source_text() + "\n" + tool_text


def _config_keys_read_by_code() -> dict[str, str]:
    """Map every config key the code reads to the default it passes."""
    found: dict[str, str] = {}
    for key, default in _CODE_CONFIG_READ.findall(_source_text()):
        found[key] = _normalise_default(default)
    return found


# A module-level integer constant, e.g. `GIT_TIMEOUT = 300`.  A default passed
# to a config reader by *name* still has to be documented as a value, so the
# name is resolved here rather than demanded in the guide -- the guide should
# say 300, not GIT_TIMEOUT.
_INT_CONSTANT = re.compile(r"^([A-Z][A-Z0-9_]*) = (\d+)$", re.MULTILINE)


def _normalise_default(raw: str) -> str:
    """Reduce a Python default literal to the form the docs use."""
    raw = raw.strip()
    if raw == "True":
        return "true"
    if raw == "False":
        return "false"
    if raw == "None":
        return "none"
    if raw.isidentifier() and raw.isupper():
        resolved = dict(_INT_CONSTANT.findall(_source_text())).get(raw)
        if resolved is not None:
            return resolved
    return raw.strip("\"'").strip()


def _subcommands_implemented() -> set[str]:
    """The dispatch table itself (plus ``help``, handled before dispatch)."""
    from git_remote_seafile import cli

    return set(cli._HANDLERS) | {"help"}


def _subcommands_documented() -> set[str]:
    names: set[str] = set()
    for text in _all_docs().values():
        names |= set(_DOC_SUBCOMMAND.findall(text))
    return names - _DOCUMENTED_NON_COMMANDS


class TestConfigKeys(unittest.TestCase):
    """A config key has to exist in the code and in the docs, or in neither."""

    def test_every_documented_key_is_read_by_the_code(self):
        documented = set()
        for text in _all_docs().values():
            documented |= set(_DOC_CONFIG_KEY.findall(text))

        read = set(_config_keys_read_by_code()) | _RETIRED_KEYS
        self.assertEqual(
            sorted(documented - read),
            [],
            "documented but never read -- the guide promises a setting that "
            "does nothing",
        )

    def test_every_key_the_code_reads_is_documented(self):
        documented = set()
        for text in _all_docs().values():
            documented |= set(_DOC_CONFIG_KEY.findall(text))

        self.assertEqual(
            sorted(set(_config_keys_read_by_code()) - documented),
            [],
            "read by the code but absent from the docs -- a setting users can "
            "only discover by reading the source",
        )

    def test_documented_defaults_match_the_code(self):
        """The autogc drift was a wrong documented default, not a missing key."""
        code_defaults = _config_keys_read_by_code()
        rows = dict(_DOC_CONFIG_TABLE_ROW.findall(_read("USER_GUIDE.md")))

        self.assertTrue(rows, "no rows parsed from the config table in USER_GUIDE")
        for key, documented_default in sorted(rows.items()):
            with self.subTest(key=key):
                self.assertIn(key, code_defaults, "table documents an unread key")
                self.assertEqual(
                    documented_default.strip(),
                    code_defaults[key],
                    f"{key}: the guide says the default is "
                    f"{documented_default!r}, the code uses {code_defaults[key]!r}",
                )


class TestEnvironmentVariables(unittest.TestCase):
    def test_documented_and_read_agree(self):
        documented = set()
        for text in _all_docs().values():
            documented |= set(_DOC_ENV.findall(text))

        read = set(_CODE_ENV_READ.findall(_env_source_text()))

        with self.subTest(direction="documented but not read"):
            # SEAFILE_TEST_LIBRARY is documented (CONTRIBUTING) and read only by
            # the opt-in real-server tests, not by the package.
            self.assertEqual(sorted(documented - read - _TEST_ONLY_ENV), [])
        with self.subTest(direction="read but not documented"):
            self.assertEqual(sorted(read - documented - _TEST_ONLY_ENV), [])


class TestSubcommands(unittest.TestCase):
    def test_every_documented_subcommand_exists(self):
        """The direction that breaks users: the guide names a command that 404s."""
        from git_remote_seafile.cli import REMOVED_COMMANDS

        # A removed command is still handled: it says what to type now.  The history pages keep its name.
        implemented = _subcommands_implemented() | set(REMOVED_COMMANDS)
        missing = sorted(_subcommands_documented() - implemented)
        self.assertEqual(
            missing,
            [],
            "the docs tell users to run a subcommand the CLI does not handle",
        )

    def test_every_real_subcommand_is_documented(self):
        mentioned = " ".join(_all_docs().values())
        undocumented = sorted(
            name
            for name in _subcommands_implemented() - _PSEUDO_SUBCOMMANDS
            if not re.search(rf"\b{re.escape(name)}\b", mentioned)
        )
        self.assertEqual(undocumented, [], "shipped subcommand that no doc mentions")


class TestIgnoreFileName(unittest.TestCase):
    """The ignore file is `seafile-ignore.txt` -- there is no leading dot.

    Unlike `seafile.*` config keys, this name is not this project's to choose:
    it is the Seafile *desktop client's*, documented as a file created in the
    library root.  The helper reads that same file to decide whether Trap 2 may
    let a push through, so a variant spelling is not cosmetic -- it names a file
    the client never reads, and the guard would then be reasoning about a file
    that does not exist.

    `.seafile-ignore.txt` was the misspelling, and it is not hypothetical: the
    audit found one on this machine --
    `Documents/code/fiction/.seafile-ignore.txt` -- carrying a header claiming
    to be "Seafile sync exclusions for this library".  It was a complete no-op,
    for two independent reasons: the leading dot, and a location in a subfolder
    rather than the library root.  It also appeared in the unshipped
    `PROPOSALS.md`.  Every shipped document had the name right, which is why
    nothing caught either one.
    """

    def _canonical(self) -> str:
        """The one name the code uses, so the docs are checked against code."""
        names = sorted(set(_IGNORE_NAME.findall(_source_text())))
        self.assertEqual(
            names,
            ["seafile-ignore.txt"],
            "the source no longer names exactly one ignore file, or names a "
            "different one; the docs are checked against this list",
        )
        return names[0]

    def _variants(self, text: str, canonical: str) -> set[str]:
        return {found for found in _IGNORE_NAME.findall(text) if found != canonical}

    def test_every_shipped_document_uses_the_code_s_name(self):
        canonical = self._canonical()
        wrong: dict[str, list[str]] = {}
        for name, text in _all_docs().items():
            variants = self._variants(text, canonical)
            if variants:
                wrong[name] = sorted(variants)
        self.assertEqual(
            wrong,
            {},
            "a shipped document spells the Seafile ignore file differently "
            f"from the code ({canonical!r}); the desktop client only reads one "
            "name, and it is not dotted",
        )

    def test_the_unshipped_draft_uses_it_too(self):
        """PROPOSALS.md is the file that got this wrong, so it is checked."""
        canonical = self._canonical()
        checked = []
        for name in _OPTIONAL_DRAFTS:
            text = _read_if_present(name)
            if text is None:
                continue  # gitignored, so absent from a CI checkout
            checked.append(name)
            with self.subTest(draft=name):
                self.assertEqual(
                    sorted(self._variants(text, canonical)),
                    [],
                    f"{name} spells the ignore file differently from the code "
                    f"({canonical!r})",
                )
        if not checked:
            self.skipTest("no optional drafts in this checkout")


class TestPythonFloor(unittest.TestCase):
    """One constant, six places that restate it.

    The 3.8 badge drifted because the floor lived in prose in four files and in
    a constant in a fifth, and only the constant changed.  Each place is read
    back and compared to `MINIMUM_PYTHON` here, so a future bump is a failing
    test rather than a wrong promise.
    """

    def setUp(self):
        self.floor = f"{MINIMUM_PYTHON[0]}.{MINIMUM_PYTHON[1]}"

    def test_requires_python_matches(self):
        match = re.search(r'(?m)^requires-python\s*=\s*"[>=!~]*([0-9]+\.[0-9]+)"',
                          _read("pyproject.toml"))
        self.assertIsNotNone(match, "no requires-python in pyproject.toml")
        assert match is not None
        self.assertEqual(match.group(1), self.floor)

    def test_readme_badge_matches(self):
        match = re.search(r"badge/python-([0-9]+\.[0-9]+)\+", _read("README.md"))
        self.assertIsNotNone(match, "no python badge in README.md")
        assert match is not None
        self.assertEqual(match.group(1), self.floor)

    def test_user_guide_matches(self):
        match = re.search(r"Python ([0-9]+\.[0-9]+)\+", _read("USER_GUIDE.md"))
        self.assertIsNotNone(match, "no Python floor stated in USER_GUIDE.md")
        assert match is not None
        self.assertEqual(match.group(1), self.floor)

    def test_lowest_classifier_matches(self):
        classifiers = re.findall(
            r"Programming Language :: Python :: ([0-9]+\.[0-9]+)",
            _read("pyproject.toml"),
        )
        self.assertTrue(classifiers, "no version classifiers in pyproject.toml")
        lowest = min(classifiers, key=lambda v: tuple(int(p) for p in v.split(".")))
        self.assertEqual(lowest, self.floor)

    def test_ci_tests_the_floor(self):
        """CI must actually run the oldest supported interpreter."""
        match = re.search(r'python-version:\s*\[([^\]]+)\]', _read(".github/workflows/ci.yml"))
        self.assertIsNotNone(match, "no python-version matrix in ci.yml")
        assert match is not None
        versions = [v.strip().strip("\"'") for v in match.group(1).split(",")]
        lowest = min(versions, key=lambda v: tuple(int(p) for p in v.split(".")))
        self.assertEqual(lowest, self.floor)


class TestBuildBackendFloor(unittest.TestCase):
    """The declared build floor has to cover the pyproject features in use.

    ``license = "Apache-2.0"`` is a PEP 639 SPDX expression, which setuptools
    learned to read in 77.  The declared floor said 61 -- the version that
    wanted the older ``license = {text = "..."}`` table -- and with setuptools
    76.1.0, inside the declared range, the build does not merely warn:

        ValueError: invalid pyproject.toml config: `project.license`.
        configuration error: `project.license` must be valid exactly by one
        definition (2 matches found)

    Nothing caught it because an isolated build installs the *newest* setuptools
    satisfying the floor, and the newest one works.  Only a build that pins its
    own -- ``--no-isolation``, or a distribution building from the sdist -- sees
    it.  Verified by building both ways: 76.1.0 fails, 77.0.1 succeeds and
    emits ``License-Expression: Apache-2.0`` at metadata version 2.4.
    """

    # Where `license` as an SPDX string became readable.  Below this it has to
    # be a table, so the two tests below only hold for the SPDX form.
    SPDX_LICENSE_FLOOR = 77

    _SPDX_LICENSE = re.compile(r'(?m)^license\s*=\s*"[^"]+"\s*$')
    _SETUPTOOLS_FLOOR = re.compile(r'"setuptools>=([0-9]+)')

    def test_the_license_is_declared_as_an_spdx_expression(self):
        self.assertRegex(
            _read("pyproject.toml"), self._SPDX_LICENSE,
            "pyproject no longer declares `license` as a PEP 639 SPDX string. "
            "If that was deliberate, this class goes with it -- but the build "
            "floor may then be lowered too.",
        )

    def test_the_build_floor_can_read_that_license(self):
        match = self._SETUPTOOLS_FLOOR.search(_read("pyproject.toml"))
        self.assertIsNotNone(match, 'no "setuptools>=N" in build-system requires')
        assert match is not None
        floor = int(match.group(1))
        self.assertGreaterEqual(
            floor, self.SPDX_LICENSE_FLOOR,
            f"build-system requires setuptools>={floor}, but a PEP 639 SPDX "
            f"`license` string needs >={self.SPDX_LICENSE_FLOOR}. With 76.1.0 "
            "the build stops at 'invalid pyproject.toml config: "
            "`project.license`'",
        )


class TestSdistManifest(unittest.TestCase):
    """The docs have to be *named* in MANIFEST.in to reach the sdist.

    ``README.md`` and ``LICENSE`` come along on their own -- pyproject.toml
    names them in ``readme`` and ``license`` -- but nothing else does.  A built
    sdist contained the package, the tests (only because a stale egg-info
    SOURCES.txt happened to list them) and no user guide, no CHANGELOG, no
    DESIGN and no launcher.  A source distribution that omits its own
    documentation is not a source distribution.

    This reads the manifest rather than building an sdist on purpose: a build
    needs setuptools, CI installs the package with ``pip install -e .`` and
    nothing else, and a test that skips where it matters is worth less than one
    that always runs.  It checks coverage by the manifest's patterns, not that
    a particular tarball was correct -- the tarball was checked by hand.
    """

    def _manifest_lines(self) -> list[list[str]]:
        manifest = _ROOT / "MANIFEST.in"
        self.assertTrue(manifest.is_file(), "MANIFEST.in is missing")
        lines = []
        for raw in manifest.read_text(encoding="utf-8").splitlines():
            stripped = raw.strip()
            if stripped and not stripped.startswith("#"):
                lines.append(stripped.split())
        return lines

    def _is_covered(self, path: str) -> bool:
        """Approximate MANIFEST.in semantics for include/graft/recursive-include."""
        for parts in self._manifest_lines():
            directive = parts[0]
            if directive == "include":
                if any(fnmatch.fnmatch(path, pattern) for pattern in parts[1:]):
                    return True
            elif directive == "graft" and len(parts) >= 2:
                if path.startswith(parts[1].rstrip("/") + "/"):
                    return True
            elif directive == "recursive-include" and len(parts) >= 3:
                # The patterns count: `recursive-include tests *.py` leaves out a
                # .txt the suite reads, and ignoring them said it was in (review
                # 06cc623, gemini G5.2).
                if path.startswith(parts[1].rstrip("/") + "/") and any(
                    fnmatch.fnmatch(path.rsplit("/", 1)[-1], pattern) for pattern in parts[2:]
                ):
                    return True
        return False

    def test_every_tracked_file_the_suite_needs_is_in_the_manifest(self):
        import subprocess

        proc = subprocess.run(["git", "-C", str(_ROOT), "ls-files", "tests"],
                              capture_output=True, text=True)
        if proc.returncode != 0:
            self.skipTest("not a git checkout")
        missing = [p for p in proc.stdout.split() if not self._is_covered(p)]
        self.assertEqual(missing, [], "tracked test files the sdist would leave out")

    def test_every_shipped_document_is_in_the_manifest(self):
        for name in _DOC_NAMES:
            with self.subTest(document=name):
                self.assertTrue(
                    self._is_covered(name),
                    f"{name} is not covered by MANIFEST.in, so it will not be "
                    "in the source distribution",
                )

    def test_every_tool_a_shipped_document_names_is_in_the_manifest(self):
        """SNAPSHOT.md tells a reader to run ``tools/measure_pathspec_cost.py``, and the
        sdist did not hold it (review 4f1cdd4: glm-5.3 G5.1, deepseek-v4.1-flash G5.2).
        Every ``tools/<name>.py`` a shipped document names must reach the sdist."""
        named = set()
        for name in _DOC_NAMES:
            path = _ROOT / name
            if path.is_file():
                named.update(re.findall(r"tools/[A-Za-z0-9_]+\.py", path.read_text(encoding="utf-8")))
        self.assertTrue(named, "the scan found no tool at all, so it scans nothing")
        for tool in sorted(named):
            if not (_ROOT / tool).is_file():
                continue
            with self.subTest(tool=tool):
                self.assertTrue(self._is_covered(tool), f"{tool} is named in a shipped document "
                                "but MANIFEST.in does not include it")

    def test_the_source_checkout_launcher_is_in_the_manifest(self):
        self.assertTrue(
            self._is_covered("bin/git-remote-seafile"),
            "bin/ is not covered by MANIFEST.in",
        )


class TestManifestTargetsAreReal(unittest.TestCase):
    """MANIFEST.in must not name files that will not be there.

    A release is built from a clean checkout, so a path that is gitignored --
    or that only exists in one developer's working tree -- is silently absent
    from the sdist.  ``MANIFEST.in`` naming a missing file is a warning during
    the build, not an error, so nothing goes red.

    That is exactly how ``tools/seafile_doctor.py`` sat ignored while the tools
    beside it shipped, and how ``tests/`` reached the sdist by accident.  Both
    are the same mistake seen from opposite sides: the manifest and the
    repository disagreeing about what exists.
    """

    def _included_paths(self) -> list[str]:
        paths = []
        for raw in _read("MANIFEST.in").splitlines():
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                continue
            parts = stripped.split()
            if parts[0] == "include":
                paths.extend(parts[1:])
            elif parts[0] in ("graft", "recursive-include") and len(parts) > 1:
                paths.append(parts[1].rstrip("/"))
        return paths

    def test_every_named_path_exists(self):
        for rel in self._included_paths():
            with self.subTest(path=rel):
                self.assertTrue(
                    (_ROOT / rel).exists(),
                    f"MANIFEST.in names {rel}, which does not exist -- the "
                    "sdist will silently omit it",
                )

    def test_every_named_file_is_tracked_by_git(self):
        """A gitignored file is absent from a clean checkout, so it cannot ship.

        Skipped only where the question does not apply: an sdist has no git and
        no manifest to disagree with.  CI has both.
        """
        if shutil.which("git") is None:
            self.skipTest("git is not available")
        if not (_ROOT / ".git").exists():
            self.skipTest("not a git checkout (built from an sdist)")

        # Tracked files *and* new files that are not ignored: the question is
        # "would a clean checkout have it", and a file created this minute and
        # not yet `git add`ed will be there once committed.  A gitignored one
        # never will, which is what this exists to catch.
        listed = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
            cwd=str(_ROOT), capture_output=True, text=True,
        ).stdout.split()
        tracked = set(listed)
        for rel in self._included_paths():
            with self.subTest(path=rel):
                if (_ROOT / rel).is_dir():
                    continue  # a grafted directory; its contents are checked above
                self.assertIn(
                    rel, tracked,
                    f"MANIFEST.in ships {rel} but git does not track it, so a "
                    "clean checkout will not have it",
                )


class TestLintIsWired(unittest.TestCase):
    """A lint job only helps if it exists, runs the configured rules, and is pinned.

    Three ways it can quietly stop protecting anything, each worth a check:

    * the job is deleted, and the unused imports and shadowed test methods come
      back with nothing left to notice them;
    * the rules move into the workflow, so a local ``ruff check .`` and CI stop
      agreeing about what is being checked;
    * the version is unpinned, so a ruff release reddens a green branch with a
      failure that says nothing about what changed in this repository.
    """

    _CI = ".github/workflows/ci.yml"

    def test_ci_has_a_lint_job(self):
        self.assertRegex(
            _read(self._CI), r"(?m)^  lint:",
            "ci.yml has no top-level `lint` job",
        )

    def test_the_job_actually_runs_ruff(self):
        self.assertIn(
            "ruff check", _read(self._CI),
            "the lint job does not invoke ruff",
        )

    def test_the_ruff_version_is_pinned(self):
        self.assertIsNotNone(
            re.search(r"pip install ruff==\S+", _read(self._CI)),
            "ruff is installed unpinned, so a new ruff release can fail CI "
            "without anything in this repository having changed",
        )

    def test_the_rules_live_in_pyproject_so_local_and_ci_agree(self):
        pyproject = _read("pyproject.toml")
        self.assertIn("[tool.ruff", pyproject, "no [tool.ruff] section")
        self.assertRegex(
            pyproject, r"(?m)^select\s*=\s*\[",
            "[tool.ruff.lint] declares no `select`, so CI would run ruff's "
            "defaults rather than the intended rule set",
        )

    def test_the_lint_job_runs_the_doc_guards(self):
        """B4 — the guards ran only inside the test suite.

        That made them invisible to a documentation-only change: a doc edit that
        contradicts the code was caught by whichever job happened to run the
        tests, and by nothing else.  They are regex checks over ten documents,
        so they cost well under a second.
        """
        self.assertIn(
            "tests.test_docs_consistency", _read(self._CI),
            "no CI job runs the doc guards, so a documentation edit that "
            "contradicts the code is only caught by a full test run",
        )

    def test_the_lint_job_runs_the_guard_drift_scenarios(self):
        """A guard that passes vacuously is worse than no guard.

        ``tools/verify_docs_guards.py`` injects each kind of drift and asserts
        the guard catches it.  It was wired into nothing at all, so the guards
        could have decayed into vacuous passes with every job still green.
        """
        self.assertIn(
            "tools/verify_docs_guards.py", _read(self._CI),
            "the drift scenarios that prove the guards work are not run by CI",
        )


#: Tests that went with the lock, the old compaction and the old push (0.12 deleted them with the code).  CHANGELOG, ROADMAP and the lock chapters of DESIGN
#: record history and still name them; a name added here is a removal, and only a removal.
REMOVED_IN_0_12 = {
    "test_a_lease_lost_while_the_ref_was_written_is_not_reported_ok", "test_cmd_push_non_fast_forward_rejected",
    "test_cmd_push_tag_creation_and_deletion", "test_gc", "test_a_conflict_copy_of_a_released_holders_ticket_holds_the_lock_for_one_lease",
    "test_a_shallow_clone_is_refused_and_uploads_nothing", "test_lock", "test_pack_split",
    "test_a_held_pack_at_another_size_is_uploaded_over_not_trusted", "test_e2e_stale_clone_pack", "test_e2e_unreadable_advertised_ref",
}


class TestSpecTablesNameRealTests(unittest.TestCase):
    """A requirement row that names a test must name one that exists.

    AGENTS.md has always said so and nothing checked it: PAYLOAD.md's R7 and R8
    named tests that had been renamed, so "how it is checked" pointed at
    nothing while every guard stayed green.
    """

    def test_every_test_a_document_names_exists(self):
        defined: set[str] = set()
        for path in (_ROOT / "tests").glob("*.py"):
            defined |= set(re.findall(r"def (test_\w+)\(", path.read_text(encoding="utf-8")))
        modules = {path.stem for path in (_ROOT / "tests").glob("*.py")}
        missing: list[str] = []
        for name in _DOC_NAMES:
            text = _read(name)
            for test in sorted(set(re.findall(r"`(test_\w+)`", text))):
                if test not in defined and test not in modules and test not in REMOVED_IN_0_12:
                    missing.append(f"{name}: {test}")
        self.assertEqual(missing, [], "documents name tests that do not exist")


class TestDocumentationIndex(unittest.TestCase):
    def test_linked_documents_exist(self):
        """A rename that misses the index leaves a dead link, not an error."""
        linked = set(re.findall(r"\]\(([A-Za-z_][A-Za-z0-9_]*\.md)\)", _read("README.md")))
        self.assertTrue(linked, "no local document links found in README.md")
        for name in sorted(linked):
            with self.subTest(document=name):
                self.assertTrue(
                    (_ROOT / name).is_file(),
                    f"README.md links to {name}, which does not exist",
                )


class TestTypingMarker(unittest.TestCase):
    """PEP 561 (ROADMAP S16): the package ships its typing marker.

    The file must exist, be tracked, be named by MANIFEST.in (the sdist), and
    be declared as package data (the wheel) -- any missed half and a
    downstream type checker reads the package as untyped.
    """

    def test_the_marker_ships_everywhere_it_must(self):
        root = Path(__file__).resolve().parent.parent
        marker = root / "git_remote_seafile" / "py.typed"
        self.assertTrue(marker.is_file(), "py.typed is missing from the package")
        manifest = (root / "MANIFEST.in").read_text(encoding="utf-8")
        self.assertIn("git_remote_seafile/py.typed", manifest)
        pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('git_remote_seafile = ["py.typed"]', pyproject)


class TestChangelogLinks(unittest.TestCase):
    """Every released section needs its reference link, or the heading is dead text.

    v0.8.1 shipped with 29 sections and 28 links: the ``[0.8.1]:`` definition was
    never added, so the newest version heading rendered as a literal ``[0.8.1]``
    in square brackets instead of a compare link.  The release process already
    requires the section *and* its link -- nothing checked the second half, and
    the failure is invisible in a terminal, where the heading looks fine either
    way.

    Deliberately one-directional.  A section with no link is always a defect; a
    link with no section is not (the ``[0.1.0]`` link points at a tag whose
    section predates nothing, and a link may legitimately outlive a section
    merge).  Only the direction that breaks a reader is asserted.
    """

    _SECTION = re.compile(r"(?m)^##\s+\[([0-9]+\.[0-9]+\.[0-9]+)\]\s+-\s+")
    _LINK = re.compile(r"(?m)^\[([0-9]+\.[0-9]+\.[0-9]+)\]:\s+\S+")

    def test_every_section_has_a_reference_link(self):
        text = _read("CHANGELOG.md")
        sections = self._SECTION.findall(text)
        self.assertTrue(sections, "no version sections parsed from CHANGELOG.md")

        linked = set(self._LINK.findall(text))
        missing = [version for version in sections if version not in linked]
        self.assertEqual(
            missing,
            [],
            "a CHANGELOG section has no matching `[x.y.z]:` reference link, so "
            "its heading renders as literal bracket text rather than a link",
        )


class TestSnapshotNarrativeHasNotRegressed(unittest.TestCase):
    """The shipped-tool claims this cycle had to correct, pinned as absent.

    These are prose, not mechanical tokens, so they sit outside the guards'
    usual scope -- but each one shipped as a doc/code contradiction that four
    reviews had to find by hand.  A needle here is cheap regression cover.

    * per-machine ``snapshot-<host>`` chains: the code ships ONE shared
      ``refs/heads/snapshot`` chain; the hostname rides in the commit message.
    * the synced-library guard: implemented in v0.8.0, refuses the run.
    * nested repositories: detected and WARNED about; their contents are not
      captured (the CHANGELOG/release notes once claimed otherwise).
    * the shared-remote check: implemented, not "still to be written".
    """

    #: substrings that must never reappear in any shipped document
    FORBIDDEN = (
        "Per-machine chains are kept separate",
        "Per-machine chains live under",
        "the snapshot tool simply does not call it yet",
        "(detectable, not yet detected)",
        "the check that would make it an *error* is still to be written",
        "Nested repositories are captured.",
        "added with `--cacheinfo`, so a doubly-nested tree snapshots whole",
    )

    def test_no_shipped_doc_still_carries_the_corrected_claims(self):
        offenders = []
        for name in _DOC_NAMES:
            text = _read(name)
            for needle in self.FORBIDDEN:
                if needle in text:
                    offenders.append(f"{name}: {needle!r}")
        self.assertEqual(offenders, [], chr(10).join(offenders))


class TestDesignIsASpecNotAChangelog(unittest.TestCase):
    """DESIGN.md drifted into a release-by-release narrative and had to be rebuilt.

    By v0.8.4 the document's second half was nine subsections titled
    ``(v0.5.0)`` through ``(v0.8.0)``, each listing fixes under their review
    identifiers, with later entries silently superseding earlier ones.  A reader
    could not answer "what does the protocol guarantee *today*?" without
    replaying history, and the same material was already in CHANGELOG.md in more
    detail.  The rebuild split each mixed subsection into the invariant (which
    belongs in a spec) and the narrative (which does not), and added the
    normative sections the document had never had.

    Nothing mechanical prevents the drift from returning.  The guards in this
    file check *tokens* -- config keys, env vars, subcommands -- not structure,
    so a future release could add ``(v1.1)`` headings back one at a time and
    every one of them would stay green.  These two tests pin the shape instead:
    the normative sections must be present, and no heading may name a release.

    Deliberately matched on section *titles* rather than numbers, so a
    deliberate renumbering is not a test failure -- but removing or renaming a
    normative section is.
    """

    #: The sections that make the document a specification.
    REQUIRED_TITLES = (
        "Invariants",
        "Protocol",
        "Failure Model",
        "Security & Threat Model",
        "Non-Goals",
    )

    #: A heading that describes a *release* rather than the system, e.g.
    #: `### 7.5 High-Throughput Transfer & Scalability (v0.5.0)`.
    _RELEASE_HEADING = re.compile(r"(?m)^#{2,4} .*\(v[0-9]+\.[0-9]+\.[0-9]+")

    def _level_two_headings(self) -> list[str]:
        return re.findall(r"(?m)^## (.+)$", _read("DESIGN.md"))

    def test_the_normative_sections_are_present(self):
        headings = self._level_two_headings()
        self.assertTrue(headings, "no level-2 headings parsed from DESIGN.md")
        missing = [
            title
            for title in self.REQUIRED_TITLES
            if not any(h.rstrip().endswith(title) for h in headings)
        ]
        self.assertEqual(
            missing,
            [],
            "DESIGN.md has lost a normative section. It is a specification, not "
            "a release log: keep the invariants/protocol/failure-model/"
            "security/non-goals shape, and put per-release history in "
            "CHANGELOG.md, where it already is.",
        )

    def test_no_heading_names_a_release(self):
        found = self._RELEASE_HEADING.findall(_read("DESIGN.md"))
        self.assertEqual(
            found,
            [],
            "a DESIGN.md heading names a release. That is how the document "
            "became a changelog: version-stamped headings accumulate, later "
            "ones supersede earlier ones, and no reader can tell which "
            "statements are still true. Describe the system, not the release "
            "that changed it.",
        )


class TestProseNumbersMatchTheirConstants(unittest.TestCase):
    """A number the specs state in words is read back from the constant that decides it.

    ROADMAP Z35 (gemini H2.8, deepseek H2.10): the clock-skew bound was a day in the
    prose and an hour in the code for a release, and nothing noticed.  Each check names
    the sentence it reads, so a reworded sentence fails here and gets the check updated
    rather than going unwatched.
    """

    @staticmethod
    def _flat(name: str) -> str:
        return " ".join(_read(name).split())

    @staticmethod
    def _mib(size: int) -> str:
        mib, rest = divmod(size, 1024 * 1024)
        assert rest == 0, f"{size} is not a whole number of MiB; teach this test the new unit"
        return f"{mib} MiB"

    def test_the_pack_split_numbers_in_design_md(self):
        from git_remote_seafile.diagnose import RESET_MEANS_LIMIT_BYTES, SPLIT_FLOOR_BYTES
        from git_remote_seafile.helper import MAX_PACK_SPLITS

        text = self._flat("DESIGN.md")
        self.assertIn(f"for a body of {self._mib(RESET_MEANS_LIMIT_BYTES)} or more", text)
        self.assertIn(f"never below {self._mib(SPLIT_FLOOR_BYTES)}", text)
        times = {6: "six"}.get(MAX_PACK_SPLITS)
        self.assertIsNotNone(times, f"{MAX_PACK_SPLITS} splits: teach this test the word")
        self.assertIn(f"at most {times} times", text)


class TestNoMessageNamesARemovedCommand(unittest.TestCase):
    """Class-wide search (2026-12-12): the upgrade's own messages told a person to run `unlock --force` and `lock-status`, which 0.12 removed.
    A message in the code may name a removed command or option only in the three places that explain a removal."""

    _REMOVED = ("git-remote-seafile unlock", "unlock <url>", "unlock --force", "lock-status", "gc --tail", "gc --prune", "--grace-days",
                "--allow-non-owner", "--allow-shared-remote", "SKIP_SAFETY_CHECKS", "--payload-no-vault")
    #: where a removal is explained to the person (cli.py's refusal table, safety.py's notice, the snapshot tool's refusal table)
    _EXPLAINS = {"cli.py", "safety.py", "snapshot/cli_args.py"}

    def test_no_message_sends_a_person_to_a_removed_command(self):
        found = []
        root = _ROOT / "git_remote_seafile"
        for path in sorted(root.rglob("*.py")):
            rel = path.relative_to(root).as_posix()
            if rel in self._EXPLAINS:
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if line.strip().startswith("#"):
                    continue
                if any(old in line for old in self._REMOVED):
                    found.append(f"{rel}:{number}: {line.strip()[:100]}")
        self.assertEqual(found, [], "a message names a command or option that 0.12 removed: say what to do instead")


if __name__ == "__main__":
    unittest.main()



class TestDocumentedOptionsExist(unittest.TestCase):
    """A shipped guide that names an option the code no longer has sends a person to an error (2026-12-12: the README still named
    ``--payload-vault``, cut in 0.12).  Every ``--option`` in backticks must appear in the package source; ``--no-X`` counts when
    ``--X`` does (a generated negation).  What is named on purpose as absent or as another program's is listed here, with the reason."""

    _GUIDES = ("README.md", "USER_GUIDE.md", "SNAPSHOT_GUIDE.md", "SNAPSHOT.md", "PAYLOAD.md", "RUNBOOK.md", "AUTOMATION.md", "SFBLOB_GUIDE.md",
               "LIMITATIONS.md")
    _NOT_OURS = {
        "--keep-snapshots": "PAYLOAD.md: 'there is no --keep-snapshots yet'",
        "--insecure": "SECURITY.md: a pip/curl option named as a warning",
        "--no-deps": "SECURITY.md: pip's option",
    }

    def test_every_option_a_guide_names_is_in_the_code(self):
        source = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in (_ROOT / "git_remote_seafile").rglob("*.py"))
        missing = []
        for name in self._GUIDES:
            path = _ROOT / name
            if not path.is_file():
                continue
            for option in sorted(set(re.findall(r"`(--[a-z][a-z0-9-]+)", path.read_text(encoding="utf-8")))):
                if option in source or option in self._NOT_OURS:
                    continue
                if option.startswith("--no-") and "--" + option[5:] in source:
                    continue
                missing.append(f"{name}: {option}")
        self.assertEqual(missing, [], "guides name options the code does not have (cut or renamed?)")


class TestNoGuideSendsAPersonToARemovedCommand(unittest.TestCase):
    """A shipped guide may name a removed option only to say it is gone (UPGRADING, CHANGELOG, EDGE_CASES are not guides)."""

    _GUIDES = ("README.md", "USER_GUIDE.md", "SNAPSHOT_GUIDE.md", "SFBLOB_GUIDE.md", "RUNBOOK.md", "AUTOMATION.md", "LIMITATIONS.md")
    _REMOVED = ("gc --tail", "<url> --tail", "gc --prune", "--grace-days", "--payload-grace-days", "unlock --force <", "git-remote-seafile lock-status")

    def test_no_guide_tells_a_person_to_run_a_removed_command(self):
        found = []
        for name in self._GUIDES:
            path = _ROOT / name
            if not path.is_file():
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if any(old in line for old in self._REMOVED) and "gone" not in line and "removed" not in line and "no longer" not in line:
                    found.append(f"{name}:{number}: {line.strip()[:100]}")
        self.assertEqual(found, [], "a guide names a command or option that 0.12 removed (say it is gone, or delete the sentence)")
