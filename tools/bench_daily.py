#!/usr/bin/env python3
"""Benchmark daily-workflow latency and HTTP request counts against SeafileStub.

Runs four common operations on an in-process stub so silent speed or
request-count regressions are easy to spot before a release:

1. ``git push`` (no-op, already up to date)
2. ``git-remote-seafile doctor <url>``
3. incremental ``git seafile-snapshot`` (unchanged small tree)
4. ``sfblob ls`` + ``sfblob get`` (small store)
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
from typing import Callable

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git, run_helper  # noqa: E402


def _measure(stub: SeafileStub, name: str, fn: Callable[[], None]) -> dict[str, object]:
    before_reqs = stub.requests
    t0 = time.perf_counter()
    fn()
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    return {"op": name, "ms": elapsed_ms, "requests": stub.requests - before_reqs}


def _run_py(target: list[str], cwd: pathlib.Path, env: dict[str, str]) -> None:
    proc = subprocess.run(
        [sys.executable, *target],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"{target} failed ({proc.returncode}):\n{proc.stdout}\n{proc.stderr}")


def run_benchmark() -> list[dict[str, object]]:
    stub = SeafileStub().start()
    stub.faults.update(listing_ids=1, replace_copies=1, history_settable=1)
    try:
        with tempfile.TemporaryDirectory(prefix="grs-bench-daily-", ignore_cleanup_errors=True) as tmp_dir:
            work = pathlib.Path(os.path.realpath(tmp_dir))
            env = make_helper_env(work / "bin", stub.base_url, ROOT)
            home = work / "home"
            home.mkdir(exist_ok=True)
            env["GIT_REMOTE_SEAFILE_HOME"] = str(home / ".grs-home")
            gitconfig = work / ".gitconfig"
            gitconfig.write_bytes(b"[user]\n\tname = Bench\n\temail = bench@example.com\n[init]\n\tdefaultBranch = main\n")
            env["GIT_CONFIG_GLOBAL"] = str(gitconfig)

            # 1 & 2 setup: git repo pushed once to format-2 remote
            git_url = "seafile://testlib/bench-git"
            repo_dir = init_repo(work / "repo", env)
            commit_file(repo_dir, "README.md", "hello\n", "init", env)
            run_git(["remote", "add", "origin", git_url], repo_dir, env)
            run_git(["push", "-u", "origin", "main"], repo_dir, env)

            # 3 setup: snapshot taken once on a small tree
            snap_script = str(ROOT / "tools" / "seafile_snapshot.py")
            snap_src = work / "snap-src"
            snap_src.mkdir()
            for idx in range(5):
                (snap_src / f"file-{idx}.txt").write_bytes(f"payload-{idx}\n".encode())
            snap_vault = work / "snap-vault"
            snap_url = "seafile://testlib/bench-snap"
            _run_py([snap_script, str(snap_src), "--vault", str(snap_vault), "--remote", snap_url], work, env)

            # 4 setup: sfblob store initialized and populated with 5 small files
            blob_url = "seafile://testlib/bench-blob"
            blob_in = work / "blob-in"
            blob_in.mkdir()
            for idx in range(5):
                (blob_in / f"item-{idx}.txt").write_bytes(f"blob-{idx}\n".encode())
            _run_py(["-m", "git_remote_seafile.blob.overlay_cli", "init", blob_url, "--store", "bench"], work, env)
            _run_py(["-m", "git_remote_seafile.blob.overlay_cli", "root", "src", str(blob_in), "--store", "bench"], blob_in, env)
            _run_py(["-m", "git_remote_seafile.blob.overlay_cli", "put", str(blob_in), "--store", "bench"], blob_in, env)

            blob_out = work / "blob-out"
            results = [
                _measure(stub, "git push (no-op)", lambda: run_git(["push", "origin", "main"], repo_dir, env)),
                _measure(stub, "doctor", lambda: run_helper(["doctor", git_url], work, env)),
                _measure(
                    stub,
                    "snapshot (no-op)",
                    lambda: _run_py(
                        [snap_script, str(snap_src), "--vault", str(snap_vault), "--remote", snap_url],
                        work,
                        env,
                    ),
                ),
                _measure(
                    stub,
                    "sfblob ls + get",
                    lambda: (
                        _run_py(["-m", "git_remote_seafile.blob.overlay_cli", "ls", "--store", "bench"], work, env),
                        _run_py(["-m", "git_remote_seafile.blob.overlay_cli", "get", "+src/item-0.txt", "-o", str(blob_out), "--store", "bench"], work, env),
                    ),
                ),
            ]
            return results
    finally:
        stub.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark daily workflows against SeafileStub.")
    parser.add_argument("--json", action="store_true", help="Print results as JSON.")
    args = parser.parse_args(argv)
    results = run_benchmark()
    if args.json:
        print(json.dumps(results, indent=2))
        return 0
    total_ms = sum(float(str(r["ms"])) for r in results)
    total_reqs = sum(int(str(r["requests"])) for r in results)
    print(f"{'Operation':<22} {'Time (ms)':>10} {'Requests':>10}")
    print("-" * 44)
    for row in results:
        print(f"{str(row['op']):<22} {float(str(row['ms'])):>10.1f} {int(str(row['requests'])):>10d}")
    print("-" * 44)
    print(f"{'Total':<22} {total_ms:>10.1f} {total_reqs:>10d}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
