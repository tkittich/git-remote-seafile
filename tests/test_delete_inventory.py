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
    ("client.py", "_upload", "delete_entry"): (1, "own", "residual", "the own landing of a write-once upload stored at a wrong size, before the resend"),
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
    ("gc.py", "_upload_new_packs", "delete_entry"): (1, "content", "residual", "final names this gc sent, after a corrupt upload"),
    ("helper.py", "_delete_remote_ref", "delete_entry"): (1, "shared", "UNSAFE", "a ref: a late delete removes a newer value"),
    ("helper.py", "_drop_empty_folders", "delete_entry"): (1, "folder", "UNSAFE", "folders seen empty by an unproved listing, recursively"),
    ("helper.py", "_prune_empty_ref_parents", "delete_entry"): (1, "folder", "UNSAFE", "a ref's parent folder, recursively: a repeat removes a branch pushed since"),
    ("helper.py", "_publish_ref", "overwrite"): (2, "shared", "residual", "refs and HEAD: no compare-and-swap exists"),
    ("helper.py", "_upload_push_pack_once", "delete_entry"): (2, "content", "UNSAFE", "final pack names a failed push judges its own by an unproved listing"),
    ("helper.py", "_upload_push_pack_once", "overwrite"): (2, "content", "residual", "final pack and idx names not seen held"),
    ("lfs.py", "_drop_part", "delete_entry"): (1, "own", "safe", "the own temporary"),
    ("lfs.py", "_settle_object_name", "delete_entry"): (4, "content", "UNSAFE", "numbered copies, and the object name seen at a wrong size"),
    ("lfs.py", "_settle_object_name", "rename_entry"): (1, "content", "residual", "the own copy onto the object name"),
    ("lfs.py", "handle_upload", "delete_entry"): (1, "own", "safe", "the own temporary after a corrupt upload"),
    ("lfs.py", "handle_upload", "overwrite"): (1, "own", "safe", "the own temporary"),
    ("lfs.py", "handle_upload", "rename_entry"): (1, "content", "safe", "temporary onto the object name: a taken name makes a copy"),
    ("lock.py", "_delete_own_tickets", "delete_entry"): (1, "own", "safe", "the own ticket and its copies"),
    ("lock.py", "_delete_tickets", "delete_entry"): (1, "shared", "residual", "unlock: the operator's call; no safety may rest on the lock"),
    ("lock.py", "_refresh_lease", "overwrite"): (1, "own", "residual", "the own ticket; a late renewal brings a reaped one back"),
    ("lock.py", "_scan_tickets", "delete_entry"): (1, "shared", "UNSAFE", "another client's ticket judged expired by its body"),
    ("lock.py", "acquire", "overwrite"): (2, "own", "residual", "the own ticket"),
    ("snapshot/payload_gc_run.py", "payload_gc", "delete_entry"): (1, "content", "UNSAFE", "a payload object, on marks and refs read without proof"),
    ("snapshot/payload_guards.py", "write_commit_seen", "delete_entry"): (1, "copy", "residual", "merged copies of the commit-seen state"),
    ("snapshot/payload_upload.py", "_commit_object", "delete_entry"): (3, "content", "UNSAFE", "the object name seen at a wrong size or refused"),
    ("snapshot/payload_upload.py", "_commit_object", "rename_entry"): (3, "content", "safe", "temporary or own copy onto the object name"),
    ("snapshot/payload_upload.py", "_sweep", "delete_entry"): (1, "copy", "residual", "numbered copies"),
    ("snapshot/payload_upload.py", "one", "delete_entry"): (5, "own", "safe", "the own temporary"),
    ("snapshot/payload_view_run.py", "_place_object", "rename_entry"): (1, "own", "safe", "inside the view being built"),
    ("snapshot/payload_view_run.py", "payload_view", "delete_entry"): (1, "folder", "residual", "the old view, derived data: a late repeat removes the new one"),
    ("snapshot/placement.py", "probe_link", "delete_entry"): (1, "own", "safe", "own probes"),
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
        self.assertEqual(len(unsafe), 8, unsafe)


if __name__ == "__main__":
    unittest.main()
