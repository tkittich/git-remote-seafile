"""Every write to the server says how its outcome is known (ROOT_CLASSES.md class B).

A write's reply is not proof: a lost reply, a late arrival, a proxy that answers 200 for a failed upload,
or a rename onto a taken name (answered "success", stored as ``name (1)``) all look like success or like
nothing.  Each write call outside the client is listed here with what verifies it -- or why nothing needs
to.  A new write, or a second one in a listed function, fails this test until somebody classifies it.

Ported from the 0.10 line on 2026-12-12: the table is rebuilt for the 0.12 code (the log, the lists, the
payload under the log; the lock, the prune and the views are gone).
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
    ("git_remote_seafile/backup.py", "copy"): (2, LATER, "the folder of the copy is made and every file in it compared; the marker of a complete copy, added after every file was compared: if it did not land, the copy is not taken as complete and the next run makes another"),
    ("git_remote_seafile/repolog.py", "_set_aside_own"): (2, READ_BACK, "the folder is listed after each rename, up to SETTLE_TRIES times; what cannot be told is said with the name to look at"),
    ("git_remote_seafile/repair2.py", "_store_packs"): (1, READ_BACK, "the pack folder is listed after the move, and every pack of ours must be there with its size"),
    ("git_remote_seafile/repolog.py", "append"): (1, READ_BACK, "the entry is read back by number and must be the writer's own bytes; a lost reply is judged by that read"),
    ("git_remote_seafile/lists2.py", "write_list"): (1, READ_BACK, "the list file is read back and compared before the entry that names it is written"),
    ("git_remote_seafile/push2.py", "upload_pack"): (2, READ_BACK, "the folder is listed fresh and both files must show at their sizes before an entry names the pack"),
    ("git_remote_seafile/servertest.py", "write_once_problem"): (2, READ_BACK, "the first probe is read back as written, and the second upload's effect is judged by reading the name again: the verdict is exactly that read"),
    ("git_remote_seafile/fence2.py", "put_ticket"): (1, LATER, "written only when missing; every later write lists the root again and puts back what is missing"),
    ("git_remote_seafile/fence2.py", "take_lock_file"): (1, READ_BACK, "the bytes are read back before the lock is believed to be ours; anything else means wait"),
    ("git_remote_seafile/fence2.py", "put_back"): (3, LATER, "the marker, the placeholder pack and its index are put back by every write; a miss only lets an older version see the repository empty, and the next write tries again"),
    ("git_remote_seafile/upgrade2.py", "_copy_packs"): (1, READ_BACK, "the target folder is listed and every copied file must be there at its size, or the upgrade stops"),
    ("git_remote_seafile/freshcopy.py", "copy_to_fresh_names"): (2, READ_BACK, "each copy's landing name is checked after the rename and the target folder is listed again at the original's size before a copy is counted; one that is not there is left out, said, and every caller stops"),
    ("git_remote_seafile/upgrade2.py", "_take_in_payload"): (1, READ_BACK, "the target folder is listed and every copied large file must be there at its size, or the upgrade stops"),
    ("git_remote_seafile/cli.py", "_doctor"): (1, READ_BACK, "the probe's bytes are read back and compared, then the probe is removed"),
    ("git_remote_seafile/lfs.py", "handle_upload"): (3, READ_BACK, "_classify lists the object at its size before and after; a repair is judged by the same listing"),
    ("git_remote_seafile/snapshot/payload_upload.py", "_upload_all"): (1, READ_BACK, "hashed on the way out; _stored lists the result at the expected size"),
    ("git_remote_seafile/snapshot/payload_upload.py", "one"): (1, READ_BACK, "the same call, seen again as the inner function"),
    ("git_remote_seafile/snapshot/payload_upload.py", "_commit_object"): (1, READ_BACK, "the rename's result is judged by listing the folder: the name must be a file at the expected size"),
    ("git_remote_seafile/snapshot/payload_guards.py", "_write_json_marker"): (1, READ_BACK, "returns False and warns unless it reads back as written; the verify note is only informational"),
    ("git_remote_seafile/snapshot/payload_repair.py", "repair_object"): (1, READ_BACK, "the object is listed at its size afterwards; used by sfblob's repair of a damaged object"),
    ("git_remote_seafile/snapshot/placement.py", "probe_link"): (1, UNCHECKED, "a speed measurement into probe files that nothing reads; nothing is decided about stored data"),
    ("git_remote_seafile/snapshot/placement.py", "push"): (1, UNCHECKED, "the same call, seen again as the inner function"),
    ("git_remote_seafile/blob/overlay_put.py", "write_record"): (1, READ_BACK, "uploaded write-once, then the folder is listed and the record's listed time is taken from the listing"),
    ("git_remote_seafile/blob/overlay_put.py", "write_named"): (1, READ_BACK, "uploaded write-once, then the folder is listed and the file must show"),
    ("git_remote_seafile/blob/runs.py", "start"): (1, READ_BACK, "the run file's listed time is read back; without it the run stops"),
    ("git_remote_seafile/blob/runs.py", "finish"): (1, READ_BACK, "the done file's listed time is read back"),
    ("git_remote_seafile/blob/pins.py", "write"): (1, READ_BACK, "the pin file is read back and compared with what was written"),
    ("git_remote_seafile/blob/freshness.py", "write_witness"): (1, READ_BACK, "the root listing a run decides from must show the witness file"),
    ("git_remote_seafile/blob/store.py", "lock"): (1, READ_BACK, "the marker is read back and must carry the lock"),
    ("git_remote_seafile/blob/store.py", "_write_marker"): (1, READ_BACK, "the marker is read back: a lost first-put race leaves the winner's marker under the name"),
    ("git_remote_seafile/blob/store.py", "_upload_temporary"): (1, LATER, "an upload under a temporary name that is hashed on the way out; the caller renames it and lists the object at its size, and a miss costs one upload"),
    ("git_remote_seafile/blob/batch_put.py", "_move_into_place"): (1, LATER, "the staged files are listed (and hashed when verifying) before the move; a move that did not land leaves the digest absent for the presence proof every put runs before it records a layer"),
    ("git_remote_seafile/blob/batch_put.py", "move_folder"): (1, LATER, "the same call, seen again as the inner function"),
}


def write_calls() -> dict[tuple[str, str], int]:
    files = [p for p in (_ROOT / "git_remote_seafile").rglob("*.py")
             if not p.name.startswith("client") and p.name != "snapshot_tool.py"]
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
