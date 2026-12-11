"""The safety rules of the 0.12 overlay, each removed in turn: some quick overlay test must go RED.

    python tools/mutations_overlay.py            # every row (about 45 seconds a row)
    python tools/mutations_overlay.py 2 7        # only those numbered

Round 33 found a rule (the witness of the batch confirm) that could be removed with every test green.  Add a row for every rule a data-safety argument rests on.  Each row runs in a copy of the tree
(``git_remote_seafile``, ``tests``, ``tools`` and the documents), so the working tree is never touched.  Exit status 1 for a survivor or a stale row.  Run before every release candidate.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
B = "git_remote_seafile/blob/"
M = [   # (what the rule is, file, text that occurs once, its removal)
    ("a listed permanent record must be read", B + "overlay_put.py", '                if rel.startswith("pending/"):\n', "                if True:\n"),
    ("a store 0.11 may write is never freed from", B + "overlay_hk.py", "        if not self.store.locked:", "        if False:"),
    ("migrate names what another record holds", B + "overlay_migrate.py", "    every = not store.locked if every is None else every", "    every = False"),
    ("an unfinished migration does not lock", B + "cli_setup.py", "    if not failed and not store.locked:", "    if not store.locked:"),
    ("unpin leaves the folder", B + "pins.py", "        for entry in files:\n", "        store.client.delete_entry(store.repo_id, folder)\n        for entry in []:\n"),
    ("a later record is judged before its spelling", B + "format_v1.py", "        _refuse_later(obj)                                                    #", "        #"),
    ("a wait is a number", B + "format_v1.py", 'if o["name"] == "wait" and not _bounded(o["value"], MAX_WAIT):', "if False:"),
    ("the newest setting is by sequence", B + "overlay.py", 'key=lambda x: (x.obj["seq"], x.mtime, x.id)', "key=lambda x: (x.mtime, x.id)"),
    ("a lost connection a handler reworded is still exit 3", B + "overlay_cli.py", "        if not r.diagnosed and lost_connection(r):", "        if False:"),
    ("a lost connection is not an answer about the library", "git_remote_seafile/client.py", "        except SeafileConnectionError:\n            if lost_raises:\n                raise\n", "        except SeafileConnectionError:\n"),
    ("a dry run's client sends nothing that writes", "git_remote_seafile/client_base.py", '        raise WriteRefused(', '        return\n        raise WriteRefused('),
    ("a dry run's verify rescues nothing", B + "cli_status.py", "            if dry_run:                                       # a rescue", "            if False:                                         # a rescue"),
    ("the re-read's root is newer than every rename", B + "overlay_gc.py", '    if witness not in freshness._child(hk.store, gc, "runs", "gc/runs").names():', "    if False:"),
    ("the re-read is witnessed after the tombstones were seen", B + "overlay_gc.py", "    if wanted_all:\n        witness = _settle_witness(hk, run)", "    if False:\n        witness = _settle_witness(hk, run)"),
    ("a vanished pending file stops the re-read", B + "overlay_gc.py", '                elif top == "pending":                            #', '                elif False:                            #'),
    ("the pins come from the re-read root", B + "overlay_gc.py", "hk.pins_held(root) ", "hk.pins_held(report.root) "),
    ("the record folders come from one root", B + "overlay_gc.py", '        listing = freshness._child(store, root, top, f"the {top} folder")', '        listing = freshness._child(store, writer.fresh_root(), top, f"the {top} folder")'),
    ("every rename has a name of its own", B + "recover.py", 'return f"{sha}.gc-{run}{send:02x}"', 'return f"{sha}.gc-{run}00"'),
    ("a run that began after the decision is no orphan", B + "overlay_gc.py", "                known = known | alive", "                pass"),
    ("a cut download is a failed read", B + "overlay_put.py", "if isinstance(size, int) and len(data) != size:", "if False:"),
    ("repair reads again before it deletes", B + "cli_status.py", "        why = _still_unreadable(writer, x)", '        why = ""'),
    ("a busy folder is asked again, not guessed", B + "overlay_gc.py", "                    last = exc\n                    continue\n", "                    last = exc\n"),
    ("batch confirm is witnessed", B + "overlay_put.py", "after = self.witness(pending)", "after = self.fresh_root()"),
    ("a 0.11 pin blocks freeing", B + "overlay_hk.py", "        if pinned:\n", "        if False:\n"),
    ("a pin seen at the re-read gives back", B + "overlay_gc.py", 'everything = verdict == "refuse" or bool(pinned)', 'everything = verdict == "refuse"'),
    ("a refused re-read gives back", B + "overlay_gc.py", 'everything = verdict == "refuse" or bool(pinned)', "everything = bool(pinned)"),
    ("already-there waits for puts in flight", B + "cli_put.py", "_already_there(view0, plan, known, st0.reading()[1]) and not _put_in_flight(store, st0)", "_already_there(view0, plan, known)"),
    ("the collector needs its run's witness", B + "overlay_gc.py", '        raise freshness.NotFresh("the run file written by this run', '        return root\n        raise freshness.NotFresh("the run file written by this run'),
    ("only the right bytes are renamed back", B + "overlay_gc.py", "if not _is_the_object(hk, path, sha):", "if False:"),
    ("a recent restore blocks freeing", B + "overlay_hk.py", "report.blocked = True                                   # a library restore", "report.blocked = False                                  # a library restore"),
    ("a duplicate tombstone needs the same file id", B + "overlay_gc.py", 'and entry.get("id") and twin.get("id") == entry.get("id"))', ")"),
    ("delete looks at every layer", B + "overlay_ops.py", "if before - later:", "if before and not later:"),
    ("a late layer starts again", B + "overlay_put.py", "if layer.listed > expires:                       # listed late", "if False:                       # listed late"),
    ("a listing must be the folder its parent named", B + "freshness.py", "    if listing.oid != wanted:\n", "    if False:\n"),
    ("the run file is proved before deciding", B + "overlay_hk.py", 'if not any(c.rpartition("/")[2] in runs.names() for c in run_file.copies):', "if False:"),
    ("the pending file is proved before use", B + "overlay_put.py", 'if not any(c.rpartition("/")[2] in names for c in w.copies):', "if False:"),
    # rounds 40 and 41: the copied-store guard and folder times
    ("a late parent refuses", B + "overlay.py", "if any(x.id in named for x in lates):", "if False:"),
    ("an origin listed after a deadline refuses", B + "overlay.py", 'if born is not None and any(born >= x.obj["expires"]', 'if False and any(born >= x.obj["expires"]'),
    ("replaced late layers are not counted", B + "overlay.py", "late = sum(1 for x in lates if x.id not in known)", "late = len(lates)"),
    ("a folder never hides a file", B + "overlay.py", "            if node[0] is not None:\n                return\n", "            node[0] = None\n"),
    ("the newest recorded folder time wins over none", B + "overlay.py", "        if mtime_ns:\n            node[2] = mtime_ns", "        node[2] = mtime_ns"),
    ("a folder time alone is a change", B + "cli_put.py", "if any(folders.get(_nfc(f)) != t for f, t in plan.folders.items()):", "if False:"),
    ("a get sets only folders it changed", B + "cli_read.py", "if not mtime_ns or target not in self.changed:", "if not mtime_ns:"),
]


#: the test files a row is judged by, and the local note of which one caught it
SUITES = ("test_overlay", "test_batch", "test_client_boundary", "test_proof")
HINTS = ROOT / ".mutation-hints.json"


def _run(copy: Path, filters: "list[str]") -> "subprocess.CompletedProcess[str]":
    return subprocess.run([sys.executable, str(copy / "tools" / "run_tests_parallel.py"), "-j", "12", *filters], cwd=copy,
                          env={**os.environ, "GRS_MUTATED_COPY": "1"}, capture_output=True, text=True, timeout=900)


def main(argv: "list[str]") -> int:
    only = {int(a) for a in argv}
    problems: "list[str]" = []
    hints: "dict[str, str]" = json.loads(HINTS.read_text(encoding="utf-8")) if HINTS.is_file() else {}
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "tree"
        shutil.copytree(ROOT, copy, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.egg-info", ".*_cache"))
        for n, (what, rel, old, new) in enumerate(M):
            if only and n not in only:
                continue
            path = copy / rel
            source = path.read_bytes().decode("utf-8")
            flat = source.replace("\r\n", "\n")
            if flat.count(old) != 1:
                print(f"{n:2d} STALE ({flat.count(old)} matches): {what}", flush=True)
                problems.append(f"{n} stale")
                continue
            path.write_bytes(flat.replace(old, new).encode("utf-8"))
            try:
                red = False
                if what in hints:                                       # what caught this row last time, alone: seconds instead of the whole set
                    red = _run(copy, ["-k", hints[what]]).returncode != 0
                if not red:
                    r = _run(copy, [a for k in SUITES for a in ("-k", k)])
                    red = r.returncode != 0
                    caught = re.search(r"^  (test_\w+)\.", r.stdout, re.M)
                    if red and caught:
                        hints[what] = caught.group(1)
                        HINTS.write_text(json.dumps(hints, indent=0, sort_keys=True), encoding="utf-8")
                print(f"{n:2d} {'RED' if red else 'GREEN <-- survived'}: {what}", flush=True)
                if not red:
                    problems.append(f"{n} survived")
            finally:
                path.write_bytes(source.encode("utf-8"))
    print("problems:", problems or "none")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
