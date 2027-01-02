"""The Docker drills: the real-server suite and the overlay probes against throwaway CE and Pro containers, both editions at once.

``python tools/drills.py``                 everything, CE and Pro side by side
``python tools/drills.py --full --matrix``  for a release: the long forms, and every release upgraded (``tools/upgrade_matrix.py``) beside them
``python tools/drills.py ce``              one edition
``python tools/drills.py --changed BASE``  only what the files changed since BASE can reach (a release still runs everything)
``python tools/drills.py pro --step probe_race``  one step alone
``python tools/drills.py --list``          print what would run, start nothing

Each edition's steps are split over two servers, the suite on one and the probes on the other, and ``--matrix`` adds a third: up to six servers, CE and Pro, each on its own loopback
address and in its own compose project, so they share nothing.  At most twelve things drive them at once: four drill groups and two matrix runs of four workers.  Each container is made new, has its request limit removed and its web workers raised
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
PROBES = ("probe_auto", "probe_b1", "probe_leftover", "probe_migrate", "probe_trash", "probe_zip_read", "probe_batch_put", "probe_race", "upgrade_drill", "recovery_drill")
EDITIONS = ("ce", "pro")
#: server name to compose project and address: ``ce`` and ``pro`` take the suite, ``-b`` the probes, ``-m`` the upgrade matrix
SERVERS = {"ce": ("grs-realserver", "127.0.0.1"), "pro": ("grs-realserver-pro", "127.0.0.2"), "ce-b": ("grs-realserver-b", "127.0.0.3"),
           "pro-b": ("grs-realserver-pro-b", "127.0.0.4"), "ce-m": ("grs-realserver-m", "127.0.0.5"), "pro-m": ("grs-realserver-pro-m", "127.0.0.6")}
MATRIX = "upgrade_matrix"
STEP_SECONDS = 4500
MATRIX_SECONDS = 10000                                    # the matrix on CE took 83 minutes with the drills beside it
PROBE_WORKERS = int(os.environ.get("GRS_DRILL_PROBE_WORKERS", "3"))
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


def groups(editions: "list[str]", steps: "list[str]", matrix: bool = False) -> "list[tuple[str, list[str]]]":
    """(server, its steps) for every server to start.  An edition with both the suite and probes gets two; with one kind only, one."""
    plan: "list[tuple[str, list[str]]]" = []
    for edition in editions:
        suite = [s for s in steps if s in (SUITE, BLOB_SUITE)]
        probes = [s for s in steps if s not in suite]
        if suite:
            plan.append((edition, suite))
        if probes:
            plan.append((f"{edition}-b" if suite else edition, probes))
        if matrix:
            plan.append((f"{edition}-m", [MATRIX]))
    return plan


def environment(server: str, out: Path, base: "dict[str, str] | None" = None, full: bool = False) -> "dict[str, str]":
    project, host = SERVERS[server]
    env = dict(os.environ if base is None else base)
    for name in [n for n in env if n.startswith(("SEAFILE_", "GRS_"))]:      # no stored login, no pointer at a real server
        del env[name]
    home = out / f"home-{server}"
    home.mkdir(parents=True, exist_ok=True)
    env.update(GIT_REMOTE_SEAFILE_HOME=str(home), PYTHONPATH=str(ROOT), PYTHONIOENCODING="utf-8", NO_PROXY=",".join(address for _project, address in SERVERS.values()),
               GRS_CI_SEAFILE_SERVER=f"http://{host}", GRS_CI_PUBLISH=f"{host}:80:80", GRS_CI_HOST=host, COMPOSE_PROJECT_NAME=project)
    if not full:
        env[SKIP_LARGE] = "1"
    if server.startswith("pro"):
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


def run_server(server: str, steps: "list[str]", out: Path, full: bool = False) -> "list[str]":
    """Start *server*, run *steps* on it one after another, delete it; the names of the steps that failed."""
    project, _host = SERVERS[server]
    env = environment(server, out, full=full)
    logs = out / server
    logs.mkdir(parents=True, exist_ok=True)
    compose = [_docker(), "compose", "-f", ".github/seafile-ci.yml", "-p", project]
    failed: "list[str]" = []
    failed_lock = threading.Lock()

    def step(name: str, cmd: "list[str]", step_env: "dict[str, str] | None" = None) -> bool:
        start = time.monotonic()
        with open(logs / f"{name}.log", "wb") as log:
            try:
                code: "int | str" = subprocess.run(cmd, cwd=ROOT, env=step_env or env, stdout=log, stderr=subprocess.STDOUT, timeout=MATRIX_SECONDS if name == MATRIX else STEP_SECONDS).returncode
            except subprocess.TimeoutExpired:
                code = "timeout"
        say(f"{server} {name}: {'ok' if code == 0 else f'FAILED ({code})'} {time.monotonic() - start:.0f}s")
        if code != 0:
            with failed_lock:
                failed.append(name)
        return code == 0

    try:
        subprocess.run([*compose, "down", "-v"], cwd=ROOT, env=env, capture_output=True, timeout=600)
        ready = (step("up", [*compose, "up", "-d"])
                 and step("wait", [sys.executable, "-c", "import sys, time; sys.path.insert(0, 'tools'); import realserver_ci as r; d = time.monotonic() + r.READINESS_BUDGET_SECONDS; "
                                                         "r.wait_for_seahub(d); r.wait_for_admin(d)"])
                 and step("raise-limits", [sys.executable, "tools/ci_unthrottle.py", f"{project}-seafile-1"]))
        if ready:
            if len(steps) == 1:
                step(steps[0], command(steps[0], full))
            else:
                def run_probe(name: str) -> bool:
                    home = out / f"home-{server}-{name}"
                    home.mkdir(parents=True, exist_ok=True)
                    probe_env = dict(env, GIT_REMOTE_SEAFILE_HOME=str(home))
                    return step(name, command(name, full), probe_env)

                with ThreadPoolExecutor(max_workers=min(PROBE_WORKERS, len(steps))) as probe_pool:
                    list(probe_pool.map(run_probe, steps))
    finally:
        subprocess.run([*compose, "down", "-v"], cwd=ROOT, env=env, capture_output=True, timeout=600)
    return failed


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(prog="drills.py", description=__doc__.splitlines()[0])
    parser.add_argument("editions", nargs="*", choices=[*EDITIONS, []], help="default: both, side by side")
    parser.add_argument("--matrix", action="store_true", help="also upgrade from every release, on a server of its own for each edition")
    parser.add_argument("--changed", metavar="BASE", help="only what the changes since BASE can reach")
    parser.add_argument("--list", action="store_true", help="print what would run")
    parser.add_argument("--step", action="append", choices=[SUITE, BLOB_SUITE, *PROBES], help="run only this step (repeatable)")
    parser.add_argument("--out", help="folder for the logs")
    parser.add_argument("--full", action="store_true", help="for a release: three race rounds and the large-listing tests too")
    args = parser.parse_args(argv)
    editions = list(dict.fromkeys(args.editions)) or list(EDITIONS)
    steps = args.step or (select(changed_files(args.changed)) if args.changed else [SUITE, *PROBES])
    plan = groups(editions, steps, args.matrix)
    say(f"editions: {', '.join(editions)}; steps: {', '.join([*steps, *([MATRIX] if args.matrix else [])]) or 'none (nothing changed reaches a server)'}")
    if args.list or not plan:
        return 0
    out = Path(args.out) if args.out else Path(tempfile.mkdtemp(prefix="grs-drills-"))
    out.mkdir(parents=True, exist_ok=True)
    say(f"logs: {out}")
    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=len(plan)) as pool:
        failures = list(pool.map(lambda group: run_server(group[0], group[1], out, args.full), plan))
    results = {e: [f for (server, _steps), failed in zip(plan, failures, strict=True) if server.split("-")[0] == e for f in failed] for e in editions}
    say(f"total {time.monotonic() - start:.0f}s")
    for edition, failed in results.items():
        say(f"{edition}: {'ALL OK' if not failed else 'FAILED: ' + ', '.join(failed)}")
    return 1 if any(results.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
