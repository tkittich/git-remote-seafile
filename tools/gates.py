#!/usr/bin/env python3
"""Run every pre-commit gate in one command.

Why this exists
===============
AGENTS.md used to list the gates as seven separate commands, and every session
retyped them by hand.  Two things went wrong with that, more than once:

* the list drifted -- one rewrite of AGENTS.md described the same suite as
  "several minutes" and "about 2 minutes" in one section, and nobody could
  tell which was current;
* a command typed into a pipeline (``... | tail``) reports the *pipe's* exit
  status, so a red suite scrolled off the top read as green and the run moved
  on to the commit.

One entry point makes the sequence exist in exactly one place: AGENTS.md and
CONTRIBUTING.md point here, and ``STEPS`` below *is* the list.  Each command is
echoed before it runs, output is streamed rather than captured (the suite's
progress lines are the point of running it), and the first failure stops the
run carrying that step's own exit code.

``--changed`` runs every step but narrows the suite to the test modules the
changed files can reach (``suite_for_changes`` below holds the map).  Shared
code, the stub, the test helpers and any file the map does not know run the
whole suite, so a mistake in the map costs time, not coverage; a change to
documents alone runs no suite (the docs steps check them).  It is for the commits
of a change in progress.  The whole suite still runs before a push, a release,
or a commit that touches shared code -- AGENTS.md "Gates".

Usage::

    python tools/gates.py                           # everything, in order
    python tools/gates.py --changed                 # only the tests the working changes reach
    python tools/gates.py --changed origin/main     # ... the changes since a commit
    python tools/gates.py --quick                   # lint and types, then the overlay core and its models (about a minute)
    python tools/gates.py -k test_snapshot_payload  # -k reaches the suite step
    python tools/gates.py --linux                   # the whole suite on Linux (WSL), on the committed tip; about half an hour
    python tools/gates.py --list                    # print the commands, run nothing
"""

from __future__ import annotations

import argparse
import concurrent.futures
import os
import re
import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent

_PY = sys.executable

#: The gates, in order.  A label names the step in the failure line; the argv
#: is what runs.  Kept as data (not a chain of calls) so ``--list`` and the
#: test suite can read the sequence without executing it.
STEPS: list[tuple[str, list[str]]] = [
    ("ruff", [_PY, "-m", "ruff", "check", "."]),
    ("mypy", [_PY, "-m", "mypy"]),
    ("mypy as CI checks Linux on 3.11",
     [_PY, "-m", "mypy", "--platform", "linux", "--python-version", "3.11", "--cache-dir", ".mypy_cache/linux-3.11"]),
    ("docs guards", [_PY, str(_ROOT / "tools" / "verify_docs_guards.py")]),
    ("docs consistency tests", [_PY, "-m", "unittest", "tests.test_docs_consistency"]),
    ("the test suite",
     [_PY, str(_ROOT / "tools" / "run_tests_parallel.py"), "-j", "0"]),
]


#: ``--quick``: what a commit of overlay work needs between full runs (the names are substrings of a test target).  Left out on purpose: the soak (about two minutes), the snapshot and
#: git-remote tests, the real-server tests.
QUICK_SUITE = ["test_overlay", "test_soak_quick", "test_sfblob_guide", "test_overlay_message_guards", "test_overlay_nfd", "test_appdirs", "test_blob_overlay", "test_blob_runs", "test_dates_property", "test_batch_model", "test_hk_model", "test_pending_model", "test_stale_model", "test_view_model",
               "test_blob_names", "test_blob_recover", "test_entry_points", "test_gates", "test_suite_shape", "test_message_style", "test_message_coverage",
               "test_guard_mutation_rows", "test_newer_is_read_only", "test_proof_boundary", "test_proof_model", "test_ratchets", "test_request_budget", "test_threat_model", "test_format_fuzz",
               "test_manifest_covers_tests",
               # the registers a new function must be listed in: the first full run of round 10 failed eight tests that were each "a register is out of date"
               "test_delete_inventory", "test_write_sites", "test_message_inventory", "test_snapshot_package", "test_upgrade_refusals", "test_root_classes",
               "test_commit_writers", "test_golden_platform_neutral", "test_config_defaults", "test_advised_commands"]


def _pretty(command: list[str]) -> str:
    """The command as a contributor would type it, for the echo line."""
    shown = ["python" if arg == _PY else arg for arg in command]
    root = str(_ROOT)
    prefix = root + os.sep
    return " ".join(arg[len(prefix):] if arg.startswith(prefix) else arg for arg in shown)


#: Package modules whose change reaches everything, the snapshot tool included
#: (it imports the client and the git runner): the whole suite.
_SHARED = {
    "git_remote_seafile/client.py", "git_remote_seafile/git_util.py",
    "git_remote_seafile/url.py", "git_remote_seafile/__init__.py",
    "git_remote_seafile/__main__.py", "tests/e2e_harness.py", "tests/_helpers.py",
    "pyproject.toml",
}
#: Checked by the suite on any code change: message rules, the suite's shape, the
#: generated tool, versions.
_ALWAYS = ["test_message_style", "test_message_coverage", "test_suite_shape",
           "test_snapshot_package", "test_version_consistency",
           # these read the sources as text and import nothing of them, so no import chain would ever choose them
           "test_delete_inventory", "test_write_sites", "test_commit_callers", "test_quiet_failures", "test_cli_commands_say_how_they_write",
           "test_newer_is_read_only", "test_guard_mutation_rows", "test_ratchets", "test_round3_format", "test_edge_cases", "test_proof_boundary",
           "test_root_classes", "test_client_contract", "test_git_failures", "test_snapshot_git_questions", "test_one_reader_of_snapshot_files", "test_failure_sweep",
           "test_advised_commands", "test_message_inventory", "test_config_defaults"]
#: Package modules that everything imports: a change that reaches one of them, through
#: any chain of imports, runs the whole suite.
_SHARED_STEMS = {"client", "git_util", "url", "climb", "winpaths", "filelock", "fileplace", "quota", "excludes", "object_repair"}
#: Every way a file names a package module: ``import git_remote_seafile.x``,
#: ``from git_remote_seafile.x import``, a ``mock.patch("git_remote_seafile.x....")``
#: target, a path, and ``from git_remote_seafile import x, y``.
_PKG_DOTTED = re.compile(r"git_remote_seafile[./](\w+)")
_PKG_FROM = re.compile(r"from git_remote_seafile import (?:\(([^)]*)\)|([\w ,]+))")
_RELATIVE = re.compile(r"^[ \t]*from \.(\w*) import (?:\(([^)]*)\)|([\w ,]+))", re.MULTILINE)
_SNAPSHOT_TESTS = ["test_advice_and_odd_settings", "test_repository_access", "test_snapshot_gaps", "test_snapshot_tool", "test_snapshot_payload", "test_snapshot_runreport",
                   "test_snapshot_climb", "test_snapshot_history_guard", "test_snapshot_package",
                   "test_snapshot_walk_long", "test_snapshot_flag_coverage", "test_snapshot_crashes", "test_snapshot_unused_options", "test_fault_injection_snapshot",
                   "test_snapshot_schedule", "test_snapshot_wrong_address", "test_snapshot_remembered_remote",
                   "test_incremental_property", "test_launcher", "test_local_reads", "test_docs_consistency",
                   # Read the parts or the generated file by path, which no import scan sees
                   # (review 9fe723f, gemini G0.2): the raw-read guard and the env-scrub pin.
                   "test_client", "test_git_util", "test_blob_round6b", "test_write_sites", "test_cli_commands_say_how_they_write", "test_quiet_failures"]
#: Modules whose change reaches the helper process, which the snapshot tests drive.
_HELPER_SIDE = frozenset({"helper", "packs", "gc2", "push2", "remote2", "repolog", "upgrade2", "repair2", "doctor2", "scratch", "lists2", "fence2", "diagnose"})
_TOOL_TESTS = {
    "tools/gates.py": ["test_gates"],
    "tools/run_tests_parallel.py": ["test_runner_discovery", "test_gates", "test_suite_shape"],
    "tools/release_check.py": ["test_release_check"],
    "tools/realserver_ci.py": ["test_realserver_ci"],
    "tools/seafile_doctor.py": ["test_seafile_doctor", "test_doctor_library"],
    "tools/verify_docs_guards.py": [],
    "tools/check_red_before.py": ["test_check_red_before"],
}
_DOC_SUFFIXES = (".md", ".txt")


def _split_names(group: str) -> set[str]:
    """``a, b as c,`` (possibly over several lines) -> ``{"a", "b"}``."""
    names = set()
    for part in group.replace("\n", ",").split(","):
        words = part.split()
        if words:
            names.add(words[0])
    return names


def _names_in(text: str, stems: set[str]) -> set[str]:
    """The package modules *text* names, by any of the spellings above."""
    found = set(_PKG_DOTTED.findall(text))
    for groups in _PKG_FROM.findall(text):
        found.update(_split_names("".join(groups)))
    return found & stems


def _package_graph(root: Path) -> dict[str, set[str]]:
    """Each package module, mapped to the package modules it imports."""
    files = {p.stem: p for p in (root / "git_remote_seafile").glob("*.py")}
    stems = set(files)
    graph: dict[str, set[str]] = {}
    for stem, path in files.items():
        text = path.read_text(encoding="utf-8")
        deps = _names_in(text, stems)
        for module, *names in _RELATIVE.findall(text):
            if module:
                deps.add(module)
            else:
                deps.update(_split_names("".join(names)))
        graph[stem] = (deps & stems) - {stem}
    return graph


def _reached_by(stem: str, graph: dict[str, set[str]]) -> set[str]:
    """*stem* and every package module that imports it, directly or not.

    The entry points are left out: ``__main__`` imports the CLI, and nothing
    imports ``__main__``, so it would only make every CLI change look shared.
    """
    reached = {stem}
    grew = True
    while grew:
        grew = False
        for module, deps in graph.items():
            if module not in reached and module not in ("__main__", "__init__") and deps & reached:
                reached.add(module)
                grew = True
    return reached


def _importers(reached: set[str], root: Path) -> tuple[set[str], bool]:
    """The test modules that name a module in *reached*, and whether the snapshot
    tool or a tool script does."""
    tests = {p.stem for p in (root / "tests").glob("test_*.py")
             if _names_in(p.read_text(encoding="utf-8"), reached)}
    snapshot = any(_names_in(p.read_text(encoding="utf-8"), reached)
                   for p in (root / "git_remote_seafile" / "snapshot").glob("*.py"))
    for tool, mods in _TOOL_TESTS.items():
        script = root / tool
        if script.exists() and _names_in(script.read_text(encoding="utf-8"), reached):
            tests.update(mods)
    return tests, snapshot


_TEST_IMPORT = re.compile(r"^\s*(?:from|import)\s+(test_\w+)", re.MULTILINE)


def _with_test_importers(modules: set[str], root: Path) -> set[str]:
    """*modules* plus every test module that imports one of them, through any chain.

    A test module reaches the package through another test module (``test_e2e_listing_faults``
    subclasses ``test_e2e.E2ETestCase`` and names no package module itself), and the name
    search above cannot see it (AA16).
    """
    imports = {p.stem: set(_TEST_IMPORT.findall(p.read_text(encoding="utf-8")))
               for p in (root / "tests").glob("test_*.py")}
    found = set(modules)
    grew = True
    while grew:
        grew = False
        for stem, deps in imports.items():
            if stem not in found and deps & found:
                found.add(stem)
                grew = True
    return found


def _blob_tests(root: Path) -> list[str]:
    return sorted(p.stem for pattern in ("test_blob*.py", "test_sfblob*.py", "test_overlay*.py") for p in (root / "tests").glob(pattern))


_BLOB_UP_IMPORT = re.compile(r"^[ \t]*from \.\.(\w*) import (?:\(([^)]*)\)|([\w ,]+))", re.MULTILINE)


def _blob_imports(root: Path) -> set[str]:
    """The top-level package modules the blob package imports (``from ..units import ...``): an edit of one of them can break
    the blob store, and the import graph does not scan ``blob/`` (review R8 Opus P11)."""
    found: set[str] = set()
    for path in (root / "git_remote_seafile" / "blob").glob("*.py"):
        for module, *names in _BLOB_UP_IMPORT.findall(path.read_text(encoding="utf-8")):
            if module:
                found.add(module)
            else:
                found.update(_split_names("".join(names)))
    return found


def _tests_naming(stem: str, root: Path) -> set[str]:
    """The test modules whose text names the tool script *stem* (``tools/<stem>`` or an import of it)."""
    found = set()
    for test in (root / "tests").glob("test_*.py"):
        text = test.read_text(encoding="utf-8", errors="replace")
        if f"tools/{stem}" in text or f'"{stem}.py"' in text or re.search(rf"^\s*(?:import|from) {re.escape(stem)}\b", text, re.M):
            found.add(test.stem)
    return found


def _blob_used_by_snapshot(root: Path) -> set[str]:
    """The blob modules the snapshot tool reaches: those it imports, and what they import from the same package (W325: an edit
    of ``blob/store.py`` ran no restore test, though restore places its files with it)."""
    package = root / "git_remote_seafile"
    wanted: list[str] = []
    for path in sorted((package / "snapshot").glob("*.py")):
        wanted += re.findall(r"from \.\.blob import (\w+)", path.read_text(encoding="utf-8"))
    found: set[str] = set()
    while wanted:
        stem = wanted.pop()
        source = package / "blob" / f"{stem}.py"
        if stem in found or not source.exists():
            continue
        found.add(stem)
        text = source.read_text(encoding="utf-8")
        for names in re.findall(r"^\s*from \. import ([\w ,]+)", text, re.MULTILINE):
            wanted += [part.split()[0] for part in names.split(",") if part.strip()]
        wanted += re.findall(r"^\s*from \.(\w+) import", text, re.MULTILINE)
    return found


def suite_for_changes(paths: list[str], root: Path = _ROOT) -> list[str] | None:
    """The test modules the changed *paths* can reach; ``None`` means the whole suite.

    Conservative by construction: a path the map does not know is ``None``, and so
    is shared code.  Documents alone reach only the tests that read them: a guide's commands are run, so a changed
    guide is tried again here and not only by a full gate; ``[]`` means nothing reads what changed.
    A package module is followed through the imports, not a hand-kept list: every
    test module, snapshot part or tool script that names it -- or names a module
    that imports it -- is reached (review 06cc623: the list missed eight).
    """
    graph: dict[str, set[str]] | None = None
    modules: set[str] = set()
    code = False
    for raw in paths:
        path = raw.replace("\\", "/")
        name = path.rsplit("/", 1)[-1]
        if path in _SHARED:
            return None
        if path.endswith(_DOC_SUFFIXES) and not path.startswith(("tests/", "tools/", "git_remote_seafile/")):
            if "/" not in path and path.endswith(".md"):
                modules.add("test_guide_commands")
                if path == "EDGE_CASES.md":
                    modules.add("test_edge_cases")
            continue
        code = True
        if path.startswith("git_remote_seafile/") and path.endswith(".py"):
            stem = name[:-3]
            if path.startswith("git_remote_seafile/blob/"):
                # The blob store is a sub-package: its stems ("cli", "refs") collide with top-level modules in the import graph,
                # which mapped an edit of blob/cli.py to the *helper's* tests and none of the blob ones (review R7 Gemini P4).
                modules.update(_blob_tests(root))
                modules.update({"test_entry_points", "test_docs_consistency"})
                if stem in _blob_used_by_snapshot(root):
                    modules.update(_SNAPSHOT_TESTS)
                continue
            if path.startswith("git_remote_seafile/snapshot/"):
                modules.update(_SNAPSHOT_TESTS)
                modules.update(_blob_tests(root))          # the blob store imports snapshot code (payload_upload and others)
                continue
            if graph is None:
                graph = _package_graph(root)
            if stem not in graph:
                return None
            reached = _reached_by(stem, graph)
            if reached & _SHARED_STEMS:
                return None
            if reached & _blob_imports(root):
                modules.update(_blob_tests(root))
            tests, snapshot = _importers(reached, root)
            # The end-to-end runs drive the helper as a process, so they import
            # nothing by name and still reach every helper-side module.
            modules.update(_with_test_importers(tests | {"test_e2e", "test_e2e_pack_split"}, root))
            # The snapshot tests push, clone and run the strict-refs fetch of ``--payload-gc``
            # through the helper process too (review 134c8af, fable-G5.1).
            if reached & _HELPER_SIDE:
                modules.update({"test_snapshot_tool", "test_snapshot_payload"})
            if snapshot:
                modules.update(_SNAPSHOT_TESTS)
        elif path == "tools/seafile_snapshot.py":
            modules.update(_SNAPSHOT_TESTS)
        elif path in _TOOL_TESTS:
            modules.update(_TOOL_TESTS[path])
        elif path.startswith("tools/") and path.endswith(".py"):
            # Any other tool script: the tests that name it, and none when no test does (a model, a probe, a benchmark).  It used to
            # fall through to "unknown, run everything": a one-line fix to a model file ran 1,129 tests.
            modules.update(_tests_naming(name[:-3], root))
        elif path.startswith("tests/test_") and path.endswith(".py"):
            # Its importers too: a base class edited here is run by the modules that subclass
            # it (fable-G0.6: test_e2e.py is the base of four others).
            modules.update(_with_test_importers({name[:-3]}, root))
        elif path.startswith(".github/"):
            modules.update({"test_release_workflow", "test_ci_report_failures",
                            "test_realserver_ci", "test_realserver_latest_workflow", "test_ci_locale_legs",
                            "test_docs_consistency"})
        elif path == "MANIFEST.in":
            modules.add("test_docs_consistency")
        else:
            return None
    if code:
        modules.update(_ALWAYS)
    return sorted(m for m in modules if (root / "tests" / f"{m}.py").exists())


def changed_paths(base: str, root: Path = _ROOT) -> list[str] | None:
    """Files changed against *base*, staged or not, plus untracked ones; ``None`` if
    git cannot say (then the caller runs everything)."""
    out: list[str] = []
    for args in (["diff", "--name-only", base, "--"],
                 ["ls-files", "--others", "--exclude-standard"]):
        try:
            proc = subprocess.run(["git", *args], cwd=str(root), capture_output=True,
                                  text=True)
        except OSError:
            return None
        if proc.returncode != 0:
            return None
        out.extend(line.strip() for line in proc.stdout.splitlines() if line.strip())
    return sorted(set(out))


#: ``--linux`` runs this in the WSL distribution: a clone of the committed tip in a temporary folder, the whole suite with
#: 12 workers, the folder removed.  Nothing talks to a server (the address is a closed port).  Tests that need a tool the
#: distribution lacks (``git-lfs``) skip, and the run says so.  Then the modules that use non-ASCII letters run again under the
#: C locale with no UTF-8 mode, as one CI leg does (test_ci_locale_legs holds the two to the same variables).
_LINUX_SCRIPT = r"""
set -u
src="$1"; sha="$2"
d=$(mktemp -d /tmp/grs-linux.XXXXXX)
trap 'rm -rf "$d"' EXIT
git -c safe.directory='*' clone -q "$src" "$d/r" && cd "$d/r" && git checkout -q "$sha" || exit 2
export PYTHONPATH="$d/r" SEAFILE_SERVER=http://127.0.0.1:9 SEAFILE_TOKEN=x
git --version; python3 --version
python3 tools/run_tests_parallel.py -j 12 </dev/null || exit 1
# CI's ASCII-only leg, over the modules that use a letter outside ASCII: the only ones it can treat differently.
set --
for f in $(grep -lP '[^\x00-\x7F]|\\u[0-9a-fA-F]{4}|\\x[c-f][0-9a-f]' tests/test_*.py); do set -- "$@" -k "$(basename "$f" .py)."; done
echo "the C locale, no UTF-8 mode:"
LANG=C LC_ALL=C PYTHONUTF8=0 PYTHONCOERCECLOCALE=0 python3 tools/run_tests_parallel.py -j 12 "$@" </dev/null
"""


def _wsl_path(distro: str, path: Path) -> str:
    done = subprocess.run(["wsl.exe", "-d", distro, "--", "wslpath", "-a", path.as_posix()],
                          capture_output=True, text=True)
    if done.returncode != 0 or not done.stdout.strip():
        raise SystemExit(f"gates: --linux: WSL distribution {distro!r} did not answer ({done.stderr.strip() or done.stdout.strip()}); "
                         "set GRS_WSL_DISTRO to the name `wsl -l` shows")
    return done.stdout.strip()


def linux_command(root: Path = _ROOT, distro: str | None = None) -> list[str]:
    """The command that runs the suite on Linux through WSL, for the commit *root* is at."""
    import tempfile
    distro = distro or os.environ.get("GRS_WSL_DISTRO", "Debian")
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True).stdout.strip()
    # A worktree's own folder cannot be cloned from Linux (its .git file holds a Windows path): its repository can.
    common = Path(subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=root,
                                 capture_output=True, text=True, check=True).stdout.strip())
    # The script goes through a file: wsl.exe mangles quotes and line ends of an argument.
    script = Path(tempfile.gettempdir()) / "grs-gates-linux.sh"
    script.write_bytes(_LINUX_SCRIPT.replace("\r\n", "\n").encode("utf-8"))
    return ["wsl.exe", "-d", distro, "--", "bash", _wsl_path(distro, script), _wsl_path(distro, common), sha]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run every pre-commit gate, stopping at the first failure."
    )
    parser.add_argument(
        "-k", dest="filter", default=None, metavar="SUBSTRING",
        help="passed through to the suite step only, as in run_tests_parallel.py (it "
             "matches test targets -- classes, or methods with --granularity test there)",
    )
    parser.add_argument(
        "--list", action="store_true",
        help="print the commands this would run, and exit",
    )
    parser.add_argument(
        "--changed", nargs="?", const="HEAD", default=None, metavar="BASE",
        help="run the suite only for the test modules the changes since BASE "
             "(default: HEAD, i.e. the working changes) can reach; shared code runs it all",
    )
    parser.add_argument(
        "--quick", action="store_true",
        help="the checks before a commit of overlay work: every lint and docs step, then only the overlay modules and the models "
             "(QUICK_SUITE); the whole suite still runs before a push or a release",
    )
    parser.add_argument(
        "--linux", action="store_true",
        help="only the whole suite, on Linux, in WSL (distribution GRS_WSL_DISTRO, default Debian), on the committed tip: "
             "run it before a push to CI, because the Windows steps cannot show what differs on Linux or macOS",
    )
    args = parser.parse_args(argv)
    if args.linux and (args.quick or args.filter or args.changed is not None):
        parser.error("--linux runs the whole suite: it cannot be combined with --quick, -k or --changed")
    if args.quick and (args.filter or args.changed is not None):
        parser.error("--quick cannot be combined with -k or --changed")
    if args.filter and args.changed is not None:
        # Each narrows the suite its own way; quietly keeping one would run a suite
        # the contributor did not ask for.
        parser.error("-k and --changed cannot be combined: pick one way to narrow the suite")

    steps = list(STEPS)
    if args.linux:
        if not sys.platform.startswith("win"):
            parser.error("--linux is for a Windows host with WSL; on Linux run the suite itself")
        status = subprocess.run(["git", "status", "--porcelain"], cwd=_ROOT, capture_output=True, text=True).stdout
        if status.strip() and not args.list:
            print("gates: --linux runs the committed tip; these uncommitted changes are not in it:\n" + status, flush=True)
        steps = [("the test suite on Linux (WSL)", ["<wsl clone of the tip>"] if args.list else linux_command())]
    elif args.quick:
        label, command = steps[-1]
        for module in QUICK_SUITE:
            command = command + ["-k", module]
        steps[-1] = (label + " (quick)", command)
    elif args.filter:
        label, command = steps[-1]
        steps[-1] = (label, command + ["-k", args.filter])
    elif args.changed is not None:
        paths = changed_paths(args.changed)
        modules = None if paths is None else suite_for_changes(paths)
        label, command = steps[-1]
        if modules is None:
            print("gates: --changed: shared or unmapped code changed, so the whole suite runs",
                  flush=True)
        elif not modules:
            print("gates: --changed: nothing a test reads changed; the docs steps check the rest, no suite",
                  flush=True)
            steps = steps[:-1]
        else:
            print(f"gates: --changed: the suite runs {len(modules)} module(s): "
                  + ", ".join(modules), flush=True)
            for module in modules:
                command = command + ["-k", f"{module}."]
            steps[-1] = (label, command)

    if args.list:
        for label, command in steps:
            print(f"{_pretty(command)}   # {label}")
        return 0

    # The steps read pyproject.toml and relative paths against the repository
    # root, so the driver behaves the same wherever it was invoked from.
    os.chdir(_ROOT)

    try:
        has_suite = len(steps) > 1 and not args.linux and "run_tests_parallel.py" in " ".join(steps[-1][1])
        pre_steps = steps[:-1] if has_suite else (steps if len(steps) > 1 and not args.linux else [])
        if pre_steps:
            def _run_captured(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                return subprocess.run(cmd, cwd=str(_ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")

            for index, (_label, command) in enumerate(pre_steps, 1):
                print(f"gates: [{index}/{len(steps)}] {_pretty(command)}", flush=True)
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(pre_steps)) as pool:
                procs = list(pool.map(lambda item: _run_captured(item[1]), pre_steps))
            for index, ((label, _command), proc) in enumerate(zip(pre_steps, procs, strict=True), 1):
                if proc.stdout:
                    print(proc.stdout, end="" if proc.stdout.endswith("\n") else "\n", flush=True)
                if proc.returncode != 0:
                    print(
                        f"gates: stopped at step {index} of {len(steps)} -- {label} "
                        f"(exit {proc.returncode}); check output above.",
                        file=sys.stderr,
                    )
                    return proc.returncode
        remaining = [steps[-1]] if pre_steps and has_suite else ([] if pre_steps else steps)
        start_index = len(pre_steps) + 1 if pre_steps else 1
        for index, (label, command) in enumerate(remaining, start_index):
            print(f"gates: [{index}/{len(steps)}] {_pretty(command)}", flush=True)
            code = subprocess.run(command, cwd=str(_ROOT)).returncode
            if code != 0:
                print(
                    f"gates: stopped at step {index} of {len(steps)} -- {label} "
                    f"(exit {code}); the steps above it were green.",
                    file=sys.stderr,
                )
                return code
    except KeyboardInterrupt:
        # Same contract as run_tests_parallel.py: an interrupted run is 130,
        # not a traceback.
        return 130

    print("gates: all green")
    return 0


if __name__ == "__main__":
    sys.exit(main())
