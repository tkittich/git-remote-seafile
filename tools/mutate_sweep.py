"""Mutate every guard of a module of the snapshot tool, in parallel, and list the mutations no test noticed.

    python tools/mutate_sweep.py git_remote_seafile/snapshot/embedded.py --jobs 12 \
        --tests tests.test_snapshot_tool.IncrementalStagingTests tests.test_incremental_property

``tools/mutate_check.py`` does one hand-picked mutation in the working tree.  This generates them: a comparison
turned round, ``and`` / ``or`` swapped, a ``not`` dropped, an ``if`` forced either way, a ``return`` of a constant
flipped, a ``continue`` / ``break`` / call statement removed.  Each runs in its own copy of ``tools/``,
``tests/`` and ``git_remote_seafile/`` (the module is changed there, the named tests run with
``--failfast``), so the working tree is never touched and workers do not collide.

A SURVIVED line is a candidate, not a verdict: many are equivalent (a changed message, a branch that cannot be
told apart).  Read it, write a test that fails on it when it is a real guard, drop it when it is not.
Exit status 0 when every mutation was killed, 1 when some survived.
"""
from __future__ import annotations

import argparse
import ast
import concurrent.futures
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_SWAPS = {ast.Eq: "!=", ast.NotEq: "==", ast.Lt: "<=", ast.LtE: "<", ast.Gt: ">=", ast.GtE: ">",
          ast.In: "not in", ast.NotIn: "in", ast.Is: "is not", ast.IsNot: "is"}


def _offsets(text: str) -> list[int]:
    """Character offset of the start of every line (``ast`` columns are UTF-8 byte offsets)."""
    starts, at = [0], 0
    for line in text.split("\n"):
        at += len(line) + 1
        starts.append(at)
    return starts


def mutants(text: str) -> list[tuple[int, str, int, int, str]]:
    """``(line, description, start, end, replacement)`` for every mutation, offsets into ``text``."""
    tree = ast.parse(text)
    starts = _offsets(text)
    lines = text.split("\n")

    def pos(line: Any, col: Any) -> int:
        return starts[line - 1] + len(lines[line - 1].encode("utf-8")[:col].decode("utf-8", "ignore"))

    def span(node: Any) -> tuple[int, int]:
        return pos(node.lineno, node.col_offset), pos(node.end_lineno, node.end_col_offset)

    found: list[tuple[int, str, int, int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in _SWAPS:
            left_end = pos(node.left.end_lineno, node.left.end_col_offset)
            right_start = pos(node.comparators[0].lineno, node.comparators[0].col_offset)
            found.append((node.lineno, f"{type(node.ops[0]).__name__} -> {_SWAPS[type(node.ops[0])]}",
                          left_end, right_start, f" {_SWAPS[type(node.ops[0])]} "))
        elif isinstance(node, ast.BoolOp):
            for left, right in zip(node.values, node.values[1:], strict=False):
                word = "or" if isinstance(node.op, ast.And) else "and"
                found.append((left.lineno, f"{type(node.op).__name__} -> {word}",
                              pos(left.end_lineno, left.end_col_offset), pos(right.lineno, right.col_offset),
                              f" {word} "))
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            start, end = span(node)
            inner_start, _ = span(node.operand)
            found.append((node.lineno, "not dropped", start, inner_start, ""))
        elif isinstance(node, (ast.If, ast.While)):
            start, end = span(node.test)
            for forced in ("False", "True"):
                found.append((node.lineno, f"condition -> {forced}", start, end, forced))
        elif isinstance(node, ast.Return) and isinstance(node.value, ast.Constant) and node.value.value in (True, False):
            start, end = span(node.value)
            found.append((node.lineno, f"return {node.value.value} -> {not node.value.value}", start, end,
                          str(not node.value.value)))
        elif isinstance(node, (ast.Continue, ast.Break)):
            start, end = span(node)
            found.append((node.lineno, f"{type(node).__name__.lower()} -> pass", start, end, "pass"))
        elif (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
              and getattr(node.value.func, "id", "") != "print"):      # a message is not a guard
            start, end = span(node)
            found.append((node.lineno, "call statement removed", start, end, "pass"))
    return sorted(set(found))


_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def changed_lines_from_diff(diff_text: str) -> dict[str, set[int]]:
    """Map each modified ``git_remote_seafile/.../*.py`` path to its added/changed line numbers."""
    found: dict[str, set[int]] = {}
    current: str | None = None
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            path = line[6:].strip()
            current = path if path.startswith("git_remote_seafile/") and path.endswith(".py") else None
        elif line.startswith("+++ "):
            current = None
        elif current is not None and line.startswith("@@ "):
            match = _HUNK_RE.match(line)
            if match:
                start = int(match.group(1))
                count = 1 if match.group(2) is None else int(match.group(2))
                if count > 0:
                    found.setdefault(current, set()).update(range(start, start + count))
    return found


def _changed_lines(ref: str) -> dict[str, set[int]]:
    proc = subprocess.run(
        ["git", "diff", "-U0", ref, "--", "git_remote_seafile"],
        cwd=ROOT, check=True, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    return changed_lines_from_diff(proc.stdout)


def _run_one(item: tuple[int, tuple[int, str, int, int, str]], part: str, original_text: str, tests: list[str],
             pool_dirs: "queue.Queue[Path]", timeout: float, then: "list[str] | None" = None) -> tuple[int, str, str, str]:
    index, (line, what, start, end, replacement) = item
    _ = index
    copy = pool_dirs.get()
    target = copy / part
    shown = original_text[start:end].strip().replace("\n", " ")[:50]
    outcome = "SURVIVED"
    try:
        target.write_text(original_text[:start] + replacement + original_text[end:], encoding="utf-8", newline="")
        ran = subprocess.run([sys.executable, "-B", "-m", "unittest", "--failfast", *tests], cwd=copy,
                             stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
        if ran.returncode != 0:
            outcome = "killed"
        elif then:      # a cheap first pass, the slow wider set only for what it missed
            again = subprocess.run([sys.executable, "-B", "-m", "unittest", "--failfast", *then], cwd=copy,
                                   stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
            if again.returncode != 0:
                outcome = "killed"
    except subprocess.TimeoutExpired:
        outcome = "killed"          # a hang is noticed too
    finally:
        target.write_text(original_text, encoding="utf-8", newline="")
        pool_dirs.put(copy)
    return line, what, shown, outcome


def _stage_copy(copy: Path) -> None:
    for folder in ("tools", "tests", "git_remote_seafile", ".github"):
        src = ROOT / folder
        if src.exists():
            shutil.copytree(src, copy / folder, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for item in ROOT.iterdir():
        if item.is_file() and (item.name in ("pyproject.toml", "MANIFEST.in") or item.suffix == ".md"):
            shutil.copy2(item, copy / item.name)


def _check_baseline(copy: Path, tests: list[str], timeout: float, then: "list[str] | None" = None) -> None:
    for batch in (tests, *( [then] if then else [] )):
        try:
            ran = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "--failfast", *batch],
                cwd=copy, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"baseline timed out for {batch}") from exc
        if ran.returncode != 0:
            raise RuntimeError(f"baseline failed for {batch} (rc={ran.returncode}):\n{ran.stdout}\n{ran.stderr}")


def _sweep_part(part: str, original_text: str, todo: list[tuple[int, str, int, int, str]], tests: list[str],
                jobs: int, timeout: float, then: "list[str] | None" = None) -> tuple[int, int]:
    survivors = broken = 0
    began = time.monotonic()
    n_workers = max(1, min(jobs, len(todo)))
    with tempfile.TemporaryDirectory(prefix="grs-mutants-", ignore_cleanup_errors=True) as raw:
        work = Path(raw)
        pool_dirs: "queue.Queue[Path]" = queue.Queue()
        first_copy: Path | None = None
        for wid in range(n_workers):
            copy = work / f"w{wid}"
            copy.mkdir(parents=True, exist_ok=True)
            _stage_copy(copy)
            if first_copy is None:
                first_copy = copy
            pool_dirs.put(copy)
        assert first_copy is not None
        _check_baseline(first_copy, tests, timeout, then)
        with concurrent.futures.ThreadPoolExecutor(n_workers) as pool:
            futures = [pool.submit(_run_one, (i, m), part, original_text, tests, pool_dirs, timeout, then) for i, m in enumerate(todo)]
            for done, future in enumerate(concurrent.futures.as_completed(futures), 1):
                line, what, shown, outcome = future.result()
                if outcome == "SURVIVED":
                    survivors += 1
                    print(f"SURVIVED {part}:{line}: {what}: {shown!r}", flush=True)
                elif outcome == "BROKEN":
                    broken += 1
                if done % 20 == 0:
                    print(f"  ... {done}/{len(todo)} after {time.monotonic() - began:.0f} s", flush=True)
    return survivors, broken


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("part", nargs="?", help="a module of the snapshot tool, e.g. git_remote_seafile/snapshot/embedded.py")
    parser.add_argument("--tests", nargs="+", help="unittest targets that should notice")
    parser.add_argument("--then", nargs="+", help="a wider, slower set run only for a mutation the first set missed")
    parser.add_argument("--changed", nargs="?", const="HEAD", default=None, metavar="REF",
                        help="mutate only lines changed since REF (default: HEAD) across git_remote_seafile/")
    parser.add_argument("--jobs", type=int, default=8)
    parser.add_argument("--lines", help="only mutations on these lines, A-B")
    parser.add_argument("--timeout", type=float, default=900)
    args = parser.parse_args(argv)

    if args.changed is not None:
        by_file = _changed_lines(args.changed)
        if not by_file:
            print(f"no changed Python lines under git_remote_seafile/ since {args.changed}")
            return 0
        sys.path.insert(0, str(ROOT / "tools"))
        import gates
        total_survivors = 0
        for part, line_set in sorted(by_file.items()):
            text = (ROOT / part).read_text(encoding="utf-8")
            todo = [m for m in mutants(text) if m[0] in line_set]
            if not todo:
                continue
            if args.tests:
                tests = list(args.tests)
            else:
                reached = gates.suite_for_changes([part])
                if reached is None:
                    print(f"skip {part}: shared module reaches the whole suite; pass --tests to sweep it")
                    continue
                tests = [f"tests.{m}" for m in reached]
            print(f"{len(todo)} mutations of {part} (changed lines), {args.jobs} at a time", flush=True)
            survivors, _broken = _sweep_part(part, text, todo, tests, args.jobs, args.timeout, args.then)
            print(f"{part}: {len(todo) - survivors} killed, {survivors} survived")
            total_survivors += survivors
        return 1 if total_survivors else 0

    if not args.part or not args.tests:
        parser.error("part and --tests are required unless --changed is given")

    part = Path(args.part).as_posix()
    text = (ROOT / part).read_text(encoding="utf-8")
    todo = mutants(text)
    if args.lines:
        low, _, high = args.lines.partition("-")
        todo = [m for m in todo if int(low) <= m[0] <= int(high or low)]
    print(f"{len(todo)} mutations of {part}, {args.jobs} at a time", flush=True)
    survivors, broken = _sweep_part(part, text, todo, args.tests, args.jobs, args.timeout, args.then)
    print(f"{len(todo)} mutations: {len(todo) - survivors - broken} killed, {survivors} survived, {broken} did not build")
    return 1 if survivors else 0


if __name__ == "__main__":
    sys.exit(main())
