"""Every place that can make a folder in the library says what happens when somebody deleted that folder (W615, W611; class of F40).

The library's trash does not list a deleted folder once one of its name exists again, and every upload makes the folder it goes into.  So a write that is right in a whole
repository can take the plain way back away in a harmed one.  Each function that uploads or makes a folder is listed here with why that cannot happen, or which guard comes
first.  A new one fails this test until somebody answers; ``tests/damage_sweep.py`` deletes every folder under every command and looks whether the answers are true.
"""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_MAKES = ("upload_file", "update_file", "mkdir_p", "mkdir_many")

GUARDED = "guarded"          # something before it stops when the folder is gone and held what is still named
OWN = "own"                  # a folder this run names and nobody else uses, or a copy that must not exist yet
NOTHING = "nothing named"    # what the folder holds is not needed to read what is stored
LIMIT = "limit"              # it can happen, and EDGE_CASES.md says so

SITES: "dict[tuple[str, str], tuple[str, str]]" = {
    ("backup.py", "copy"): (OWN, "a copy goes into a folder that must not be there or holds a copy of its own"),
    ("blob/batch_put.py", "upload"): (OWN, "the staging folder of this put"),
    ("blob/batch_put.py", "_move_into_place"): (GUARDED, "overlay_put._refuse_to_make_a_deleted_folder ran before the batch"),
    ("blob/overlay_put.py", "_upload_large"): (GUARDED, "overlay_put._refuse_to_make_a_deleted_folder ran before the uploads"),
    ("blob/overlay_put.py", "write_record"): (GUARDED, "pending/ holds leases only; layers/: a layer that is gone is missed by the ones after it and by what this machine saw; deletes/ and settings/ are the limit W614"),
    ("blob/overlay_put.py", "write_named"): (NOTHING, "gc/runs: records of housekeeping runs"),
    ("blob/freshness.py", "write_witness"): (NOTHING, "gc/: witness files a run writes and removes"),
    ("blob/pins.py", "write"): (NOTHING, "a pin only holds the housekeeping back; the objects are elsewhere"),
    ("blob/runs.py", "start"): (NOTHING, "gc/: records of housekeeping runs"),
    ("blob/runs.py", "finish"): (NOTHING, "gc/: records of housekeeping runs"),
    ("blob/store.py", "_replace_marker"): (GUARDED, "writes over the marker it has just read in that folder"),
    ("blob/store.py", "_write_marker"): (GUARDED, "a store whose marker is gone is refused; init asks for a folder that is empty or new"),
    ("blob/store.py", "_upload_temporary"): (GUARDED, "an object of a put: overlay_put._refuse_to_make_a_deleted_folder ran before it"),
    ("fence2.py", "take_lock_file"): (NOTHING, "the lock file older versions obey, in the repository's own folder, which the log was just read from"),
    ("fence2.py", "put_ticket"): (NOTHING, ".git-lock.d: tickets of older versions"),
    ("fence2.py", "put_back"): (GUARDED, "objects/ is not made while the log names packs; objects/pack alone and refs/heads hold nothing the log needs (W617)"),
    ("freshcopy.py", "copy_to_fresh_names"): (GUARDED, "a stage of its own; the target is payload2/ or objects/pack2, and the upgrade that copies there looked for both before its lock"),
    ("lfs.py", "handle_upload"): (LIMIT, "nothing lists what lfs/ held (W617)"),
    ("listing.py", "make_again"): (GUARDED, "the person has made the folder gone-for-good, which says that the deleted ones will not come back"),
    ("lists2.py", "write_list"): (GUARDED, "every command that writes a list has read the ones the log names from the same folder; repair refuses when it is gone"),
    ("push2.py", "upload_pack"): (GUARDED, "repolog.require_nothing_gone: every packfile the log names is there; repair makes the folder on purpose, with all the refs need"),
    ("push2.py", "_server_tested"): (LIMIT, "the first push: a deleted repository looks like a new address to a machine that never saw it (W618)"),
    ("repair2.py", "_store_packs"): (GUARDED, "repair refuses when the folder is gone and this clone cannot give every ref back whole"),
    ("repolog.py", "append"): (GUARDED, "a head was read first: with no log and signs of one it is refused, and a machine that saw a newer entry refuses; the newest gone, on another machine: W618"),
    ("servertest.py", "_write_once_probe"): (GUARDED, "doctor gives the nearest folder that is there; a first push gives the folder it has just made"),
    ("servertest.py", "_store_probe"): (GUARDED, "doctor gives the nearest folder that is there; a first push gives the folder it has just made"),
    ("snapshot/payload_guards.py", "_write_json_marker"): (NOTHING, "payload/: notes about the last check; large files are in payload2/"),
    ("snapshot/payload_repair.py", "repair_object"): (GUARDED, "writes over a damaged object it has just listed in that folder"),
    ("snapshot/payload_upload.py", "_upload_all"): (GUARDED, "payload2.deleted_folder is asked before the first upload"),
    ("snapshot/payload_upload.py", "one"): (GUARDED, "the same uploads, seen again as the inner function"),
    ("snapshot/placement.py", "probe_link"): (OWN, "a folder of its own for the speed test, removed afterwards"),
    ("snapshot/placement.py", "push"): (OWN, "the same, seen again as the inner function"),
    ("upgrade2.py", "_copy_and_check"): (GUARDED, "objects/pack2: the first upgrade makes it; taking in an old write looked for every packfile before the lock"),
}


def sites() -> "set[tuple[str, str]]":
    package = _ROOT / "git_remote_seafile"
    found = set()
    for path in package.rglob("*.py"):
        if path.name.startswith("client"):          # they are what is called
            continue
        for fn in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(isinstance(n, ast.Attribute) and n.attr in _MAKES for n in ast.walk(fn)):
                found.add((path.relative_to(package).as_posix(), fn.name))
    return found


class EveryFolderMadeSaysWhatIfItWasDeleted(unittest.TestCase):
    def test_no_place_is_unanswered(self):
        self.assertEqual(sorted(sites() - set(SITES)), [], "this can make a folder again that somebody deleted, and hide it from the library's trash: put a guard before it, and say which in SITES")

    def test_none_is_listed_that_is_gone(self):
        self.assertEqual(sorted(set(SITES) - sites()), [])

    def test_a_limit_names_its_row(self):
        rows = (_ROOT / "EDGE_CASES.md").read_text(encoding="utf-8")
        for site, (kind, why) in SITES.items():
            with self.subTest(site):
                self.assertIn(kind, (GUARDED, OWN, NOTHING, LIMIT))
                if kind == LIMIT:
                    self.assertRegex(why, r"\(W\d+\)")
                for row in re.findall(r"W\d+", why):
                    self.assertIn(f"| {row} |", rows)


if __name__ == "__main__":
    unittest.main()
