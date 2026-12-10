"""Every write to the server says how its outcome is known (ROOT_CLASSES.md class B).

A write's reply is not proof: a lost reply, a late arrival, a proxy that answers 200 for a failed upload,
or a rename onto a taken name (answered "success", stored as ``name (1)``) all look like success or like
nothing.  Each write call outside the client is listed here with what verifies it -- or why nothing needs
to.  A new write, or a second one in a listed function, fails this test until somebody classifies it.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_WRITES = ("upload_file", "update_file", "rename_entry", "copy_entries", "move_entries")

READ_BACK = "read back"          # the content or the listing is read again and must show it
LATER = "judged later"           # not checked here; the next step or the next run reads the state and a miss costs no data
UNCHECKED = "unchecked"          # nothing reads it again; the reason says why that is harmless

# (file, function): (number of write calls, kind, reason)
REVIEWED: dict[tuple[str, str], tuple[int, str, str]] = {
    ("git_remote_seafile/cli.py", "_doctor"): (1, READ_BACK, "the probe's bytes are compared"),
    ("git_remote_seafile/cli.py", "_cmd_set_head"): (1, READ_BACK, "HEAD must read as written or the command fails"),
    ("git_remote_seafile/diagnose.py", "upload_attempt"): (1, READ_BACK, "the stored size is listed"),
    ("git_remote_seafile/diagnose.py", "attempt"): (1, READ_BACK, "the same call, seen again as the inner function"),
    ("git_remote_seafile/gc.py", "_upload_new_packs"): (2, READ_BACK, "every caller lists and checks the new packs before any delete"),
    ("git_remote_seafile/helper.py", "_upload_push_pack_once"): (2, READ_BACK, "_verify_packs_landed lists every pack"),
    ("git_remote_seafile/helper.py", "_publish_ref"): (3, READ_BACK, "the ref is read back; the first HEAD of a new repository is best effort and set-head repairs it"),
    ("git_remote_seafile/lfs.py", "handle_upload"): (3, READ_BACK, "_classify lists the object at its size"),
    ("git_remote_seafile/lock.py", "acquire"): (2, LATER, "the queue is scanned after the ticket; a holding mark that did not land leaves the older ordering"),
    ("git_remote_seafile/lock.py", "_refresh_lease"): (1, LATER, "every fenced step reads its own ticket first"),
    ("git_remote_seafile/prune.py", "_run"): (1, READ_BACK, "the marker's time is read from the listing, or the run refuses"),
    ("git_remote_seafile/prune.py", "_write_record"): (1, READ_BACK, "the record must read as written, or nothing is deleted on its strength"),
    ("tools/_snapshot/72_payload_guards.py", "_write_json_marker"): (1, READ_BACK, "returns False and warns unless it reads as written; a delete run saves the ref tips this way before it moves anything"),
    ("tools/_snapshot/75_payload.py", "_commit_object"): (1, READ_BACK, "the folder is listed after the rename"),
    ("tools/_snapshot/75_payload.py", "_upload_all"): (1, READ_BACK, "hashed on the way out; _commit_object lists the result"),
    ("tools/_snapshot/75_payload.py", "one"): (1, READ_BACK, "the same call, seen again as the inner function"),
    ("tools/_snapshot/76_payload_gc.py", "_start_run"): (1, READ_BACK, "the run file must be listed"),
    ("tools/_snapshot/76_payload_gc.py", "payload_gc"): (4, UNCHECKED, "a refused set-aside stops the run and a missed rename is seen by the next run; a restamp that is lost is NOT seen: the grace period then counts from the start of the run, shorter by its length"),
    ("tools/_snapshot/77_payload_restore.py", "take_back_aside"): (1, READ_BACK, "the objects are listed afterwards"),
    ("tools/_snapshot/79_payload_view.py", "_place_object"): (2, UNCHECKED, "a view is a throwaway copy, the objects stay where they are; a refusal stops the build, but a name another writer took in the folder is not noticed (the copy lands as 'name (1)')"),
    ("tools/_snapshot/79_payload_view.py", "_replace_and_build"): (1, UNCHECKED, "a marker that did not land only makes --payload-view-replace refuse"),
    ("tools/_snapshot/81_placement.py", "probe_link"): (1, UNCHECKED, "a speed measurement; nothing is decided about stored data"),
    ("tools/_snapshot/81_placement.py", "push"): (1, UNCHECKED, "the same call, seen again as the inner function"),
    ("tools/_snapshot/83_payload_repair.py", "_repair_object"): (1, READ_BACK, "the object is listed at its size"),
}


def write_calls() -> dict[tuple[str, str], int]:
    files = [p for p in (_ROOT / "git_remote_seafile").glob("*.py")
             if p.name not in ("client.py", "snapshot_tool.py")]
    files += list((_ROOT / "tools" / "_snapshot").glob("*.py"))
    found: dict[tuple[str, str], int] = {}
    for path in files:
        for fn in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(fn):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr in _WRITES):
                    key = (path.relative_to(_ROOT).as_posix(), fn.name)
                    found[key] = found.get(key, 0) + 1
    return found


class EveryWriteSaysHowItsOutcomeIsKnown(unittest.TestCase):
    def test_no_write_is_unclassified(self):
        found = write_calls()
        self.assertEqual(sorted(set(found) - set(REVIEWED)), [],
                         "a new write: read its outcome back, or add it to REVIEWED with why nothing needs to")

    def test_a_listed_function_gained_or_lost_no_write(self):
        found = write_calls()
        changed = {key: (found.get(key, 0), n) for key, (n, _kind, _why) in REVIEWED.items() if found.get(key, 0) != n}
        self.assertEqual(changed, {}, "(found, reviewed) write counts differ: classify again and update REVIEWED")

    def test_every_entry_has_a_kind_and_a_reason(self):
        for key, (_n, kind, why) in REVIEWED.items():
            with self.subTest(key):
                self.assertIn(kind, (READ_BACK, LATER, UNCHECKED))
                self.assertGreater(len(why), 20)


if __name__ == "__main__":
    unittest.main()
