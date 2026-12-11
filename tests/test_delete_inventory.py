"""Every server delete, rename, move and overwrite in the package, with what makes it safe (review r43; the blob store since the review of the 0.12 port).

A new call site, or one more in a listed function, fails here until it is entered with its pattern and verdict.  A removed one fails too: the list only says what is true.  For the blob store's housekeeping the proof itself is in ``blob/proof.py``; the row says which kind it rests on.

Patterns: ``own`` a name only this actor makes; ``copy`` a server-numbered copy; ``content`` a name that is a hash of the bytes; ``shared`` a name others write; ``folder`` a shared folder.
Verdicts: ``safe``; ``residual`` (narrow, or loses only derived state); ``UNSAFE`` (an old, late or repeated answer or request loses data).  An UNSAFE row is work to do, not permission."""
from __future__ import annotations

import ast
import collections
import pathlib
import unittest

PACKAGE = pathlib.Path(__file__).resolve().parent.parent / "git_remote_seafile"
KINDS = ("delete_entry", "delete_file_checked", "batch_delete_files", "rename_entry", "rename_entry_result",
         "move_entries", "copy_entries", "upload_parts", "set_history_limit")

#: (file, function, call) -> (how many, pattern, verdict, what it removes or overwrites)
INVENTORY: "dict[tuple[str, str, str], tuple[int, str, str, str]]" = {
    ("blob/batch_put.py", "drop_copies", "delete_file_checked"): (1, "copy", "residual", "a numbered copy with the object's own file id, by the confirm listing: an object set aside since leaves the tombstone"),
    ("blob/batch_put.py", "move_folder", "move_entries"): (1, "content", "safe", "staged objects onto their names: a taken name makes a copy"),
    ("blob/batch_put.py", "upload", "delete_entry"): (1, "own", "safe", "the own staging folder"),
    ("blob/batch_put.py", "upload", "upload_parts"): (1, "own", "safe", "into the own staging folder"),
    ("blob/cli_status.py", "_delete_by_name", "delete_file_checked"): (1, "shared", "residual", "a damaged record, read again first, on the operator's yes"),
    ("blob/overlay_gc.py", "_collect_copies", "rename_entry_result"): (1, "content", "safe", "a copy that hashes right back onto its name: a taken name makes a copy"),
    ("blob/overlay_gc.py", "_delete_expired_pending", "delete_file_checked"): (1, "shared", "residual", "another put's pending file, long expired by the server's clock, with none of its objects still due"),
    ("blob/overlay_gc.py", "_delete_own", "batch_delete_files"): (1, "own", "residual", "this run's tombstones, from a proved listing and a keep set read after them"),
    ("blob/overlay_gc.py", "_sweep_staging", "delete_entry"): (1, "folder", "residual", "a staging folder whose pending file is absent under the same root"),
    ("blob/overlay_gc.py", "quarantine", "rename_entry_result"): (1, "content", "safe", "a dead run's tombstone to this run's name: a rename loses no bytes"),
    ("blob/overlay_gc.py", "rename_one", "rename_entry_result"): (1, "content", "safe", "an unused object aside as a tombstone: a rename loses no bytes"),
    ("blob/overlay_hk.py", "_prune", "delete_file_checked"): (1, "shared", "residual", "run files of old runs that left no tombstone"),
    ("blob/overlay_hk.py", "_remove_closed", "delete_file_checked"): (1, "shared", "residual", "files of dead runs whose every tombstone this run adopted and listed in its done file"),
    ("blob/overlay_payload.py", "copy_objects", "copy_entries"): (1, "content", "safe", "vault objects into the store: a taken name makes a copy"),
    ("blob/overlay_put.py", "delete_copies", "delete_file_checked"): (1, "own", "safe", "the own record's copies"),
    ("blob/overlay_put.py", "write_record", "delete_file_checked"): (1, "own", "safe", "the own record, cut short"),
    ("blob/pins.py", "remove", "delete_entry"): (1, "shared", "safe", "unpin: the pin files listed, each under a random name no later pin reuses"),
    ("blob/recover.py", "_delete_duplicate", "delete_file_checked"): (1, "copy", "residual", "a tombstone with the object's own file id, by a listing: the object removed since leaves no second copy"),
    ("blob/recover.py", "_rename_back", "delete_file_checked"): (1, "copy", "residual", "a numbered copy with the file id now under the object's name"),
    ("blob/recover.py", "_rename_back", "rename_entry_result"): (1, "content", "safe", "a tombstone back onto its name: a taken name makes a copy"),
    ("blob/recover.py", "_revert_one", "delete_file_checked"): (1, "shared", "residual", "a tombstone this run brought back from the trash, read whole and found wrong"),
    ("blob/recover.py", "_revert_one", "revert"): (1, "shared", "residual", "a tombstone restored from the library's trash under its old name"),
    ("blob/store.py", "_drop", "delete_entry"): (1, "own", "safe", "the own temporary"),
    ("blob/store.py", "_upload_temporary", "overwrite"): (1, "own", "safe", "the own temporary"),
    ("blob/store.py", "lock", "overwrite"): (1, "shared", "residual", "the store's marker, read back"),
    ("client.py", "_drop_mkdir_copies", "delete_entry"): (1, "folder", "residual", "a numbered folder a concurrent mkdir made, after listing it empty"),
    ("client.py", "delete_file_checked", "delete_entry"): (1, "shared", "safe", "a wrapper: its callers are listed"),
    ("client.py", "rename_entry", "rename_entry_result"): (1, "shared", "safe", "a wrapper"),
    ("cli.py", "_doctor_history", "set_history_limit"): (1, "shared", "residual", "the library's history length, when the operator passes --set-history: a shorter one shortens every recovery"),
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
    ("library_setup.py", "create_library", "set_history_limit"): (1, "own", "safe", "a library this call has just created"),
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
    ("snapshot/payload_view_run.py", "_place_object", "copy_entries"): (1, "own", "safe", "into the view being built"),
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
            if isinstance(node, ast.JoinedStr) and any(
                    isinstance(part, ast.Constant) and "/file/revert/" in str(part.value) for part in node.values):
                out[(rel, function, "revert")] += 1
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
