"""Play the scenarios of ``tests/scenarios.py`` on an older tree and on this one; every difference must have been meant.

    python tools/behaviour_diff.py                      # against the last review checkpoint
    python tools/behaviour_diff.py --base <ref>

A fix is tested for the report that led to it, and not for what worked before it: the round 16 fixes stopped a repair that the
checkpoint ran (W303) and renamed a default branch the checkpoint kept (W304).  A difference in an exit code is listed in
``tools/behaviour_accepted.json`` with both outcomes and the reason, or this exits 1.  The list is for one base: empty it when
the base moves.
"""
from __future__ import annotations

import argparse
import importlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
ACCEPTED = ROOT / "tools" / "behaviour_accepted.json"
BASE = "0.12.0rc12"


def play() -> "dict[str, Any]":
    """Every scenario with whatever ``git_remote_seafile`` is first on the path."""
    import git_remote_seafile
    scenarios = importlib.import_module("scenarios")          # tests/ is on the path of the playing process only
    tree = Path(git_remote_seafile.__file__).resolve().parents[1]
    out: "dict[str, Any]" = {}
    cases = [(f"store:{scenarios.case_name(*c)}", lambda c=c: scenarios.play_store(*c)) for c in scenarios.store_cases()]
    cases += [(f"git:{name}", lambda name=name: scenarios.play_git(name, tree)) for name in scenarios.GIT_CASES]
    for name, run in cases:
        try:
            steps = run()
        except Exception as exc:          # a scenario that cannot be set up is an outcome too, and never equal to a played one
            steps = [("could not play", type(exc).__name__)]
        out[name] = None if steps is None else [f"{label}={code}" for label, code in steps]
    out["tree"] = str(tree)
    return out


def played_on(tree: Path, work: Path) -> dict:
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(tree), str(ROOT / "tests")]), PYTHONDONTWRITEBYTECODE="1")
    result = work / (tree.name + ".json")
    subprocess.run([sys.executable, str(Path(__file__).resolve()), "--play", str(result)], env=env, cwd=str(work), check=True)
    out = json.loads(result.read_text(encoding="utf-8"))
    used = Path(out.pop("tree"))
    if used != tree.resolve():
        raise SystemExit(f"behaviour_diff: asked for {tree} and ran {used}: nothing was compared")
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", default=BASE)
    parser.add_argument("--play", metavar="FILE", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.play:
        Path(args.play).write_text(json.dumps(play()), encoding="utf-8")
        return 0
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        work = Path(tmp).resolve()
        base = work / "base"
        archive = subprocess.run(["git", "-C", str(ROOT), "archive", args.base, "git_remote_seafile"], check=True, capture_output=True).stdout
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            if hasattr(tarfile, "data_filter"):
                tar.extractall(base, filter="data")
            else:          # an older Python: the archive is git's own, of this repository
                tar.extractall(base)
        old, new = played_on(base, work), played_on(ROOT, work)
    accepted = json.loads(ACCEPTED.read_text(encoding="utf-8")) if ACCEPTED.exists() else {}
    unmeant = []
    for name in sorted(set(old) | set(new) | set(accepted)):
        was, now, entry = old.get(name), new.get(name), accepted.get(name)
        if was == now:
            if entry:
                unmeant.append(f"{name}: listed as accepted and no longer different: remove it")
        elif not entry or (entry.get("base"), entry.get("new")) != (was, now) or not entry.get("why"):
            unmeant.append(f"{name}\n    {args.base}: {was}\n    this tree: {now}")
    print(f"behaviour_diff: {len(old)} scenarios against {args.base}, {sum(old[n] != new.get(n) for n in old)} differ, {len(unmeant)} not accounted for")
    for line in unmeant:
        print("  " + line)
    return 1 if unmeant else 0


if __name__ == "__main__":
    sys.exit(main())
