"""The Docker drills: the real-server suite and the overlay probes against throwaway CE and Pro containers, both editions at once.

``python tools/drills.py``                 everything, CE and Pro side by side
``python tools/drills.py ce``              one edition
``python tools/drills.py --changed BASE``  only what the files changed since BASE can reach (a release still runs everything)
``python tools/drills.py pro --step probe_race``  one step alone
``python tools/drills.py --list``          print what would run, start nothing

CE answers on 127.0.0.1 and Pro on 127.0.0.2, each in its own compose project, so they share nothing.  Each container is made new, has its request limit removed and its web workers raised
(``tools/ci_unthrottle.py``) before anything is timed, and is deleted at the end.  No stored login is passed on.  Logs go to ``--out`` (a new temporary folder by default).
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import gates  # noqa: E402

SUITE = "suite"
BLOB_SUITE = "suite-blob"                                 # the suite's blob classes alone
BLOB_CLASSES = ("tests.test_realserver.BlobStoreRealServerTests",)
PROBES = ("probe_auto", "probe_b1", "probe_leftover", "probe_migrate", "probe_trash", "probe_zip_read", "probe_batch_put", "probe_race", "upgrade_drill")
EDITIONS = {"ce": ("grs-realserver", "127.0.0.1"), "pro": ("grs-realserver-pro", "127.0.0.2")}
STEP_SECONDS = 4500
#: the race probe's rounds (about 11 minutes each): one by default, three with ``--full``; every round must tombstone something while puts run
PROBE_ARGS = {"probe_race": ("100", "1")}
FULL_PROBE_ARGS = {"probe_race": ("100", "3")}
#: without ``--full`` the suite leaves out the two large-listing tests: 13 of its 18 minutes, and they measure the server, which our changes do not move (CI still runs them)
SKIP_LARGE = "GRS_CI_SKIP_LARGE_LISTING"

#: a change here changes the drills themselves: everything runs
_HARNESS = {".github/seafile-ci.yml", ".github/workflows/realserver.yml", "tools/drills.py", "tools/realserver_ci.py", "tools/ci_unthrottle.py", "tests/test_realserver.py", "pyproject.toml"}


def select(paths: "list[str]", root: Path = ROOT) -> "list[str]":
    """The steps the changed *paths* can reach, in running order.  A package file nobody can place runs everything."""
    everything = [SUITE, *PROBES]
    chosen: "set[str]" = set()
    for raw in paths:
        path = raw.replace("\\", "/")
        stem = path.rsplit("/", 1)[-1].removesuffix(".py")
        if path in _HARNESS:
            return everything
        if path.startswith("git_remote_seafile/blob/"):
            chosen.update((BLOB_SUITE, *PROBES))
        elif path.startswith("git_remote_seafile/") and path.endswith(".py"):
            chosen.add(SUITE)                             # git, LFS, snapshot and the shared client: the whole suite
            if path.startswith("git_remote_seafile/snapshot/") or stem in gates._blob_imports(root) or stem == "__init__":
                chosen.update(PROBES)
            elif stem.startswith(("upgrade", "backup", "helper", "repolog")):
                chosen.add("upgrade_drill")
        elif path.startswith("git_remote_seafile/"):
            return everything
        elif path.startswith("tools/") and stem in PROBES:
            chosen.add(stem)
    if SUITE in chosen:
        chosen.discard(BLOB_SUITE)
    return [s for s in (SUITE, BLOB_SUITE, *PROBES) if s in chosen]


def changed_files(base: str, root: Path = ROOT) -> "list[str]":
    """Committed since *base*, uncommitted, and new files."""
    def git(*args: str) -> "list[str]":
        return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout.splitlines()
    return sorted(set(git("diff", "--name-only", base)) | set(git("ls-files", "--others", "--exclude-standard")))


def pro_image(root: Path = ROOT) -> str:
    """The pinned Pro image, read from the workflow so that there is one pin."""
    found = re.search(r"'(seafileltd/seafile-pro-mc:[^']+@sha256:[0-9a-f]{64})'", (root / ".github/workflows/realserver.yml").read_text(encoding="utf-8"))
    if not found:
        raise SystemExit("no pinned Pro image in .github/workflows/realserver.yml")
    return found.group(1)


def environment(edition: str, out: Path, base: "dict[str, str] | None" = None, full: bool = False) -> "dict[str, str]":
    project, host = EDITIONS[edition]
    env = dict(os.environ if base is None else base)
    for name in [n for n in env if n.startswith(("SEAFILE_", "GRS_"))]:      # no stored login, no pointer at a real server
        del env[name]
    home = out / f"home-{edition}"
    home.mkdir(parents=True, exist_ok=True)
    env.update(GIT_REMOTE_SEAFILE_HOME=str(home), PYTHONPATH=str(ROOT), PYTHONIOENCODING="utf-8", NO_PROXY="127.0.0.1,127.0.0.2",
               GRS_CI_SEAFILE_SERVER=f"http://{host}", GRS_CI_PUBLISH=f"{host}:80:80", GRS_CI_HOST=host, COMPOSE_PROJECT_NAME=project)
    if not full:
        env[SKIP_LARGE] = "1"
    if edition == "pro":
        env["SEAFILE_IMAGE"] = pro_image()
    return env


def command(step: str, full: bool = False) -> "list[str]":
    if step in (SUITE, BLOB_SUITE):
        only = [a for c in BLOB_CLASSES for a in ("--only", c)] if step == BLOB_SUITE else []
        return [sys.executable, "tools/realserver_ci.py", "--durations", "15", *only]
    return [sys.executable, f"tools/{step}.py", *(FULL_PROBE_ARGS if full else PROBE_ARGS).get(step, ())]


def _docker() -> str:
    return shutil.which("docker") or os.path.expandvars(r"%LOCALAPPDATA%\Programs\DockerDesktop\resources\bin\docker.exe")


_print = threading.Lock()


def say(text: str) -> None:
    with _print:
        print(text, flush=True)


def run_edition(edition: str, steps: "list[str]", out: Path, full: bool = False) -> "list[str]":
    """The names of the steps that failed."""
    project, _host = EDITIONS[edition]
    env = environment(edition, out, full=full)
    logs = out / edition
    logs.mkdir(parents=True, exist_ok=True)
    compose = [_docker(), "compose", "-f", ".github/seafile-ci.yml", "-p", project]
    failed: "list[str]" = []

    def step(name: str, cmd: "list[str]") -> bool:
        start = time.monotonic()
        with open(logs / f"{name}.log", "wb") as log:
            try:
                code: "int | str" = subprocess.run(cmd, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, timeout=STEP_SECONDS).returncode
            except subprocess.TimeoutExpired:
                code = "timeout"
        say(f"{edition} {name}: {'ok' if code == 0 else f'FAILED ({code})'} {time.monotonic() - start:.0f}s")
        if code != 0:
            failed.append(name)
        return code == 0

    try:
        subprocess.run([*compose, "down", "-v"], cwd=ROOT, env=env, capture_output=True, timeout=600)
        ready = (step("up", [*compose, "up", "-d"])
                 and step("wait", [sys.executable, "-c", "import sys, time; sys.path.insert(0, 'tools'); import realserver_ci as r; d = time.monotonic() + r.READINESS_BUDGET_SECONDS; "
                                                         "r.wait_for_seahub(d); r.wait_for_admin(d)"])
                 and step("raise-limits", [sys.executable, "tools/ci_unthrottle.py", f"{project}-seafile-1"]))
        if ready:
            for name in steps:
                step(name, command(name, full))
    finally:
        subprocess.run([*compose, "down", "-v"], cwd=ROOT, env=env, capture_output=True, timeout=600)
    return failed


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(prog="drills.py", description=__doc__.splitlines()[0])
    parser.add_argument("editions", nargs="*", choices=[*EDITIONS, []], help="default: both, side by side")
    parser.add_argument("--changed", metavar="BASE", help="only what the changes since BASE can reach")
    parser.add_argument("--list", action="store_true", help="print what would run")
    parser.add_argument("--step", action="append", choices=[SUITE, BLOB_SUITE, *PROBES], help="run only this step (repeatable)")
    parser.add_argument("--out", help="folder for the logs")
    parser.add_argument("--full", action="store_true", help="for a release: three race rounds and the large-listing tests too")
    args = parser.parse_args(argv)
    editions = list(dict.fromkeys(args.editions)) or list(EDITIONS)
    steps = args.step or (select(changed_files(args.changed)) if args.changed else [SUITE, *PROBES])
    say(f"editions: {', '.join(editions)}; steps: {', '.join(steps) or 'none (nothing changed reaches a server)'}")
    if args.list or not steps:
        return 0
    out = Path(args.out) if args.out else Path(tempfile.mkdtemp(prefix="grs-drills-"))
    out.mkdir(parents=True, exist_ok=True)
    say(f"logs: {out}")
    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=len(editions)) as pool:
        results = dict(zip(editions, pool.map(lambda e: run_edition(e, steps, out, args.full), editions), strict=True))
    say(f"total {time.monotonic() - start:.0f}s")
    for edition, failed in results.items():
        say(f"{edition}: {'ALL OK' if not failed else 'FAILED: ' + ', '.join(failed)}")
    return 1 if any(results.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
