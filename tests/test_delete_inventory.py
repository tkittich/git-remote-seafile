"""Every server delete, rename and overwrite of the git remote and the snapshot tool, with what makes it safe (review r43).

A new call site, or one more in a listed function, fails here until it is entered with its pattern and verdict.  A removed one fails too: the list only says what is true.  The blob store has
its own proofs (``blob/proof.py``) and is not listed.

Patterns: ``own`` a name only this actor makes; ``copy`` a server-numbered copy; ``content`` a name that is a hash of the bytes; ``shared`` a name others write; ``folder`` a shared folder.
Verdicts: ``safe``; ``residual`` (narrow, or loses only derived state); ``UNSAFE`` (an old, late or repeated answer or request loses data).  An UNSAFE row is work to do, not permission."""
from __future__ import annotations

import ast
import collections
import pathlib
import unittest

PACKAGE = pathlib.Path(__file__).resolve().parent.parent / "git_remote_seafile"
KINDS = ("delete_entry", "delete_file_checked", "batch_delete_files", "rename_entry", "rename_entry_result")

#: (file, function, call) -> (how many, pattern, verdict, what it removes or overwrites)
INVENTORY: "dict[tuple[str, str, str], tuple[int, str, str, str]]" = {
    ("client.py", "_drop_mkdir_copies", "delete_entry"): (1, "folder", "residual", "a numbered folder a concurrent mkdir made, after listing it empty"),
    ("client.py", "delete_file_checked", "delete_entry"): (1, "shared", "safe", "a wrapper: its callers are in the blob store"),
    ("client.py", "rename_entry", "rename_entry_result"): (1, "shared", "safe", "a wrapper"),
    ("cli.py", "_cmd_set_head", "overwrite"): (1, "shared", "residual", "HEAD, without the lock: the default branch only"),
    ("cli.py", "_doctor", "delete_entry"): (1, "own", "safe", "the doctor's probe file"),
    ("cli.py", "_doctor", "overwrite"): (1, "own", "safe", "the doctor's probe file"),
    ("cli.py", "_doctor_upload_limit", "delete_entry"): (1, "own", "safe", "the doctor's scratch folder"),
    ("diagnose.py", "attempt", "delete_entry"): (1, "own", "safe", "a probe file in the own scratch folder"),
    ("diagnose.py", "attempt", "overwrite"): (1, "own", "safe", "a probe file in the own scratch folder"),
    ("gc.py", "_delete_superseded", "delete_entry"): (2, "content", "residual", "superseded packs: safe against old reads (-k); a late delete after the same bytes were uploaded again is not"),
    ("gc.py", "_send_new_packs", "overwrite"): (2, "content", "residual", "final pack and idx names not seen held, by an unproved listing"),
    ("gc.py", "remove_stored_wrong", "delete_entry"): (1, "content", "residual", "a pack or idx name this run sent, which a listing made now shows at another size (a push also needs its lease)"),
    ("helper.py", "_delete_remote_ref", "delete_entry"): (1, "shared", "UNSAFE", "a ref: a late delete removes a newer value (a value that moved before the request is refused)"),
    ("helper.py", "_drop_empty_folders", "delete_entry"): (1, "folder", "UNSAFE", "folders seen empty by an unproved listing, recursively"),
    ("helper.py", "_prune_empty_ref_parents", "delete_entry"): (1, "folder", "UNSAFE", "a ref's parent folder, recursively: a repeat removes a branch pushed since"),
    ("helper.py", "_publish_ref", "overwrite"): (2, "shared", "residual", "refs (conditional on the head for an existing one) and HEAD: no compare-and-swap of the file exists"),
    ("helper.py", "_upload_push_pack_once", "delete_entry"): (2, "content", "UNSAFE", "final pack names a failed push judges its own by an unproved listing"),
    ("helper.py", "_upload_push_pack_once", "overwrite"): (2, "content", "residual", "final pack and idx names not seen held"),
    ("lfs.py", "_drop_part", "delete_entry"): (1, "own", "safe", "the own temporary"),
    ("lfs.py", "handle_upload", "overwrite"): (2, "content", "residual", "the own temporary; and a damaged object under 1 GiB, overwritten with bytes proven to hash to its name"),
    ("lfs.py", "handle_upload", "rename_entry"): (1, "content", "safe", "temporary onto the object name: a taken name makes a copy"),
    ("lock.py", "_delete_own_tickets", "delete_entry"): (1, "own", "safe", "the own ticket and its copies"),
    ("lock.py", "_delete_tickets", "delete_entry"): (1, "shared", "residual", "unlock: the operator's call; no safety may rest on the lock"),
    ("lock.py", "_refresh_lease", "overwrite"): (1, "own", "residual", "the own ticket; a late renewal brings a reaped one back"),
    ("lock.py", "_scan_tickets", "delete_entry"): (1, "shared", "UNSAFE", "another client's ticket judged expired by its body"),
    ("lock.py", "acquire", "overwrite"): (2, "own", "residual", "the own ticket"),
    ("prune.py", "_drop_quietly", "delete_entry"): (1, "own", "residual", "this run's clock marker, a killed run's old ones, and the idx of a pack already deleted"),
    ("prune.py", "_run", "delete_entry"): (1, "content", "residual", "replaced packs, and set-aside packs a grace period old, after the packs that remain were read back and the refs re-read; a late delete after the same bytes were uploaded again is not safe"),
    ("prune.py", "_run", "overwrite"): (1, "own", "safe", "this run's clock marker"),
    ("prune.py", "_write_record", "overwrite"): (1, "shared", "residual", "the record of what was seen, read back before any delete rests on it"),
    ("snapshot/payload_gc_run.py", "_start_run", "overwrite"): (1, "own", "safe", "this run's file, required to be listed"),
    ("snapshot/payload_gc_run.py", "payload_gc", "delete_entry"): (2, "own", "residual", "a set-aside name listed before the history was read, unused and a grace period old; and run files nothing carries. An upload not yet pushed for two grace periods is not seen (EDGE_CASES P25)"),
    ("snapshot/payload_gc_run.py", "payload_gc", "rename_entry"): (3, "content", "residual", "an unused object aside under this run's id, a used one back, and one of unknown age to a new id: a rename loses no bytes"),
    ("snapshot/payload_gc_run.py", "payload_gc", "overwrite"): (1, "own", "residual", "this run's file, restamped; a lost write shortens the grace period by the run's length (P27)"),
    ("snapshot/payload_guards.py", "_write_json_marker", "overwrite"): (1, "shared", "residual", "small state files, read back"),
    ("snapshot/payload_guards.py", "write_commit_seen", "delete_entry"): (1, "copy", "residual", "merged copies of the commit-seen state"),
    ("snapshot/payload_repair.py", "repair_object", "overwrite"): (1, "content", "residual", "a damaged object under 1 GiB, overwritten with bytes proven to hash to its name; a folder under the name is refused"),
    ("snapshot/payload_restore.py", "take_back_aside", "rename_entry"): (1, "content", "safe", "a set-aside object back onto its name: a taken name makes a copy"),
    ("snapshot/payload_upload.py", "_commit_object", "delete_entry"): (1, "own", "safe", "the own temporary"),
    ("snapshot/payload_upload.py", "_commit_object", "rename_entry"): (1, "content", "safe", "temporary onto the object name: a taken name makes a copy"),
    ("snapshot/payload_upload.py", "one", "delete_entry"): (5, "own", "safe", "the own temporary"),
    ("snapshot/payload_upload.py", "one", "overwrite"): (1, "own", "safe", "the own temporary"),
    ("snapshot/payload_view_run.py", "_place_object", "rename_entry"): (1, "own", "safe", "inside the view being built"),
    ("snapshot/payload_view_run.py", "_replace_and_build", "delete_entry"): (3, "folder", "residual", "a marker, and the old view when its folder id is the one the marker recorded; derived data: a late repeat removes the new one"),
    ("snapshot/payload_view_run.py", "_replace_and_build", "overwrite"): (1, "shared", "residual", "the view's marker, written under the view lock"),
    ("snapshot/placement.py", "probe_link", "delete_entry"): (1, "own", "safe", "own probes"),
    ("snapshot/placement.py", "push", "overwrite"): (1, "own", "safe", "own probes"),
    ("snapshot/placement.py", "sweep_probe_debris", "delete_entry"): (1, "own", "safe", "uniquely named probe debris older than a day"),
}

def found() -> "collections.Counter[tuple[str, str, str]]":
    out: "collections.Counter[tuple[str, str, str]]" = collections.Counter()
    for path in sorted(PACKAGE.rglob("*.py")):
        rel = path.relative_to(PACKAGE).as_posix()
        if rel.startswith("blob/"):
            continue

        def walk(node: ast.AST, function: str, rel: str = rel) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                function = node.name
            if isinstance(node, ast.Attribute) and node.attr in KINDS:
                out[(rel, function, node.attr)] += 1
            if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "upload_file" and any(
                    k.arg == "replace" and not (isinstance(k.value, ast.Constant) and k.value.value is False) for k in node.keywords):
                out[(rel, function, "overwrite")] += 1
            if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "update_file":
                out[(rel, function, "overwrite")] += 1
            for child in ast.iter_child_nodes(node):
                walk(child, function)

        walk(ast.parse(path.read_text(encoding="utf-8")), "<module>")
    return out


class EveryDeleteIsListed(unittest.TestCase):
    def test_the_code_and_the_list_agree(self):
        self.assertEqual(dict(found()), {key: row[0] for key, row in INVENTORY.items()},
                         "a server delete, rename or overwrite changed: enter it with its pattern and verdict, after a design review (AGENTS.md)")

    def test_the_unsafe_rows_only_become_fewer(self):
        unsafe = sorted(key for key, row in INVENTORY.items() if row[2] == "UNSAFE")
        self.assertEqual(len(unsafe), 5, unsafe)


if __name__ == "__main__":
    unittest.main()
