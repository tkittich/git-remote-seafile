"""Every place that lists a folder and reads "not there" as "empty", with what that means there (round 8, the found / absent / unknown reads; class D).

``client.list_dir`` answers ``[]`` for a folder that does not exist; ``list_dir_checked`` answers ``None``, and a listing that failed raises (that is "unknown", and it never reaches either).  A site
that reads absent as empty is a decision, and each is written down here with its reason, by function:

* ``nothing``: a folder that is not there has nothing to act on (a sweep, a take-in, a walk, a copy).  It is never read as "so something is gone".
* ``not held``: the folder is asked whether it holds a thing; absent means it does not, and the caller then makes it, refuses, or reports it missing: never "so it is safe".
* ``made``: a folder this code makes first (or has just made); a listing of it is only to see what is in it.

A new site is a new row: the set of sites is checked against the table by function, so adding a listing means choosing which of the three it is, and a site whose answer would decide something
else (a deletion of what is "absent from the listing", a "complete") uses ``list_dir_checked`` and says what a missing folder means (``PROTOCOL.md``, class D).
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent / "git_remote_seafile"
REASONS = ("nothing", "not held", "made")

SITES: "dict[tuple[str, str], tuple[int, str]]" = {
    ('backup.py', '_listing'): (1, 'nothing'),
    ('blob/store.py', '_list'): (1, 'nothing'),
    ('client.py', '_chunk_verdict'): (1, 'not held'),
    ('client.py', '_upload_chunked'): (1, 'not held'),
    ('client.py', 'is_listed_file'): (2, 'not held'),
    ('diagnose.py', 'find_conflict_copies'): (1, 'nothing'),
    ('doctor2.py', 'check'): (1, 'not held'),
    ('fence2.py', '_names'): (1, 'nothing'),
    ('fence2.py', 'take_lock_file'): (1, 'not held'),
    ('gc2.py', '_delete_batches'): (1, 'nothing'),
    ('gc2.py', '_entry_times'): (1, 'nothing'),
    ('gc2.py', '_sweep_adopt_folders'): (1, 'nothing'),
    ('gc2.py', '_sweep_large_files'): (3, 'nothing'),
    ('gc2.py', 'present'): (1, 'not held'),
    ('gc2.py', 'sweep'): (1, 'nothing'),
    ('helper.py', '_pack_hash_width'): (1, 'nothing'),
    ('helper.py', '_remote_hash_width'): (1, 'nothing'),
    ('helper.py', '_remote_packs'): (1, 'not held'),
    ('helper.py', 'cmd_list'): (1, 'nothing'),
    ('lfs.py', '_classify'): (1, 'not held'),
    ('lfs.py', '_drop_part'): (1, 'nothing'),
    ('packs.py', 'check_remote_has_packs'): (1, 'not held'),
    ('payload2.py', 'copy_under_new_names'): (2, 'made'),
    ('payload2.py', 'held'): (1, 'not held'),
    ('push2.py', '_packs_hold'): (1, 'not held'),
    ('push2.py', 'upload_pack'): (1, 'not held'),
    ('refs.py', '_listing'): (2, 'nothing'),
    ('refs.py', 'iter_refs'): (2, 'nothing'),
    ('repair2.py', '_from_retired'): (1, 'not held'),
    ('repair2.py', '_present'): (1, 'not held'),
    ('repair2.py', '_rebuild_indexes'): (1, 'nothing'),
    ('servertest.py', 'write_once_problem'): (1, 'nothing'),
    ('snapshot/payload_cli.py', 'payload_store_line'): (2, 'nothing'),
    ('snapshot/payload_gc_run.py', '_refs_the_helper_cannot_see'): (1, 'nothing'),
    ('snapshot/payload_gc_run.py', 'history_fetch_space_problem'): (1, 'nothing'),
    ('snapshot/payload_gc_run.py', 'payload_gc'): (1, 'nothing'),
    ('snapshot/payload_repair.py', 'repair_object'): (3, 'not held'),
    ('snapshot/payload_upload.py', '_commit_object'): (1, 'not held'),
    ('snapshot/payload_upload.py', '_stored'): (1, 'not held'),
    ('snapshot/payload_upload.py', '_unlisted_paths'): (1, 'not held'),
    ('snapshot/placement.py', 'probe_link'): (2, 'made'),
    ('snapshot/placement.py', 'sweep_probe_debris'): (1, 'nothing'),
    ('upgrade2.py', '_just_pushed'): (1, 'nothing'),
    ('upgrade2.py', '_names'): (1, 'nothing'),
    ('upgrade2.py', '_names_with_sizes'): (1, 'not held'),
    ('upgrade2.py', '_old_payload_sizes'): (2, 'nothing'),
    ('upgrade2.py', '_packs'): (1, 'nothing'),
    ('upgrade2.py', '_take_in_old_payload'): (2, 'nothing'),
    ('upgrade2.py', '_take_in_payload'): (2, 'nothing'),
    ('upgrade_all.py', 'find'): (2, 'nothing'),
}


def _sites() -> "dict[tuple[str, str], int]":
    found: "dict[tuple[str, str], int]" = {}
    for path in sorted(PACKAGE.rglob("*.py")):
        if path.name == "client_dirs.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        rel = path.relative_to(PACKAGE).as_posix()

        def visit(node: ast.AST, function: "str | None", rel: str = rel) -> None:
            for child in ast.iter_child_nodes(node):
                inside = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else function
                if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute) and child.func.attr == "list_dir":
                    key = (rel, function or "<module>")
                    found[key] = found.get(key, 0) + 1
                visit(child, inside, rel)
        visit(tree, None, rel)
    return found


class EveryListingThatReadsAbsentAsEmptyIsADecision(unittest.TestCase):
    def test_the_sites_are_the_rows(self):
        found = _sites()
        self.assertEqual(sorted(set(found) - set(SITES)), [], "a new listing that reads a missing folder as empty: add a row (nothing / not held / made), or use list_dir_checked")
        self.assertEqual(sorted(set(SITES) - set(found)), [], "a row for a listing that is gone or moved")
        for key, count in found.items():
            with self.subTest(site=key):
                self.assertEqual(count, SITES[key][0])
                self.assertIn(SITES[key][1], REASONS)


if __name__ == "__main__":
    unittest.main()
