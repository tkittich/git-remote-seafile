"""Delete a guard, watch its test: the one-line mutation check, done the same way every time.

    python tools/mutate_check.py git_remote_seafile/snapshot/gitrun.py \
        --old "if not (value > 0)" --new "if value <= 0" \
        tests.test_snapshot_tool.TypedGitTimeoutTests

The file is changed (``--old`` must occur exactly once), the named tests run, and the file is put
back byte for byte whatever happens.  Exit status: 0 KILLED (a test failed, the guard is tested),
1 SURVIVED (every test passed: say so in the commit or the review, it is a finding), 2 the
mutation could not be applied or the tests could not run.

It exists because three reviewers of the 0.9.25 round hand-rolled this, one first mutation was
wrong (AGENTS.md, "A guard test must go red when its guard is deleted").  It works on the working
tree, so run it on a tree whose changes are committed or backed up: a crash of the machine in
the middle leaves the mutation on disk, and ``git diff`` shows it.

A rule that the writer and the reader (or the fast and the slow route) enforce together is removed
by **several edits at once** (round 18, Gemini; the trail corpus's ``mutations`` are structured the
same way): ``--edit FILE OLD NEW`` is repeatable, each ``OLD`` must occur exactly once in its file
(after the earlier edits of that file), and every file is put back whatever happens.

    python tools/mutate_check.py --edit a.py "if x" "if True" --edit b.py "y >= 1" "y >= 0" tests.test_x
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("file", nargs="?", help="the file to mutate (with --old and --new); omit it and use --edit for several edits")
    parser.add_argument("--old", help="text that occurs exactly once in the file")
    parser.add_argument("--new", help="what replaces it (may be empty)")
    parser.add_argument("--edit", nargs=3, action="append", default=[], metavar=("FILE", "OLD", "NEW"), help="one edit of a several-edit mutation (repeatable)")
    parser.add_argument("tests", nargs="*", help="unittest targets, e.g. tests.test_x.Class.test_y")
    args = parser.parse_intermixed_args(argv)          # before 3.13, parse_args refuses a test name that follows --old/--new

    edits: "list[tuple[str, str, str]]" = [(e[0], e[1], e[2]) for e in args.edit]
    tests = list(args.tests)
    if args.file is not None and args.old is None and args.new is None and edits:
        tests.insert(0, args.file)                    # with --edit the first positional is a test target, not a file
    elif args.file is not None:
        if args.old is None or args.new is None:
            print("mutate_check: --old and --new are required with a file", file=sys.stderr)
            return 2
        edits.insert(0, (args.file, args.old, args.new))
    if not edits or not tests:
        print("mutate_check: give a file with --old and --new (or --edit FILE OLD NEW) and the tests to run", file=sys.stderr)
        return 2

    originals: "dict[Path, bytes]" = {}
    current: "dict[Path, str]" = {}
    for name, old, new in edits:
        target = (ROOT / name).resolve() if not Path(name).is_absolute() else Path(name)
        if target not in originals:
            originals[target] = target.read_bytes()
            current[target] = originals[target].decode("utf-8")
        if current[target].count(old) != 1:
            print(f"mutate_check: --old occurs {current[target].count(old)} times in {name}, need exactly 1", file=sys.stderr)
            return 2
        current[target] = current[target].replace(old, new)
    try:
        for target, text in current.items():
            written = target.stat().st_mtime
            target.write_bytes(text.encode("utf-8"))
            os.utime(target, (written + 100, written + 100))          # W623: a time of its own, or Python runs the compiled copy of the file as it was
        proc = subprocess.run([sys.executable, "-B", "-m", "unittest", *tests], cwd=ROOT, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},          # W623: a compiled copy outlives the mutation
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        tail = "\n".join(proc.stdout.strip().splitlines()[-12:])
    finally:
        for target, data in originals.items():
            target.write_bytes(data)
    if "no tests ran" in tail.lower() or "_FailedTest" in proc.stdout or "Ran 0 tests" in proc.stdout:
        print(tail)
        print("mutate_check: the tests did not run as named; this says nothing about the guard", file=sys.stderr)
        return 2
    if proc.returncode != 0:
        print(tail)
        print("KILLED: a test failed with the guard removed")
        return 0
    print(tail)
    print("SURVIVED: every named test passed with the guard removed")
    return 1


if __name__ == "__main__":
    sys.exit(main())
