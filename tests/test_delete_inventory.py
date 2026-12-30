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
KINDS = ("delete_entry", "delete_empty_folder", "delete_file_checked", "batch_delete_files", "rename_entry", "rename_entry_result", "rename_dir",
         "move_entries", "copy_entries", "upload_parts", "set_history_limit", "remove_leftover")

#: (file, function, call) -> (how many, pattern, verdict, what it removes or overwrites)
INVENTORY: "dict[tuple[str, str, str], tuple[int, str, str, str]]" = {
    ("backup.py", "copy", "copy_entries"): (1, "own", "safe", "a folder copied to a name nothing has, before upgrade changes anything; every file and size is compared afterwards and nothing is removed or overwritten"),
    ("repair2.py", "_store_packs", "move_entries"): (1, "own", "safe", "this run's folder of new packs to the place of a pack folder that is gone; a taken name is numbered, and the listing after it decides whether it arrived"),
    ("repair2.py", "_store_packs", "remove_leftover"): (2, "own", "safe", "the staging folder under its random name, and the numbered folder it became: only one that holds exactly the packs this run wrote; no entry names them"),
    ("blob/recover.py", "_take_the_name", "rename_entry_result"): (1, "content", "residual", "a damaged object set aside as ``.dup-``, only after a whole copy was read and hashed and a fresh listing still shows both; ``free`` deletes it once it has read the object (W512)"),
    ("repolog.py", "_set_aside_own", "rename_entry"): (2, "own", "residual", "this writer's own newest entry, only when the entry it was built on is gone and nothing stands above it; read and listed again afterwards, and put back when it was not that (W511)"),
    ("blob/batch_put.py", "move_folder", "move_entries"): (1, "content", "safe", "staged objects onto their names: a taken name makes a copy"),
    ("blob/batch_put.py", "upload", "remove_leftover"): (1, "own", "safe", "the own staging folder"),
    ("blob/batch_put.py", "upload", "upload_parts"): (1, "own", "safe", "into the own staging folder"),
    ("blob/cli_status.py", "_delete_by_name", "delete_file_checked"): (1, "shared", "residual", "a damaged record, read again first, on the operator's yes"),
    ("blob/overlay_gc.py", "_sort_copies", "rename_entry_result"): (2, "content", "safe", "a copy that hashes right back onto its name, or any copy beside a listed original set aside under a name of its own: a rename loses no bytes"),
    ("blob/overlay_gc.py", "_decide_dup", "delete_file_checked"): (1, "own", "safe", "a <sha>.dup-<run>-<k> name no one reuses, once <sha> is listed with the same file id or hashes right"),
    ("blob/overlay_gc.py", "_decide_dup", "rename_entry_result"): (1, "content", "safe", "a dup that hashes right onto the name that is gone: a rename loses no bytes"),
    ("blob/overlay_gc.py", "_delete_expired_pending", "delete_file_checked"): (1, "shared", "residual", "another put's pending file, long expired by the server's clock, with none of its objects still due"),
    ("blob/overlay_gc.py", "_delete_own", "batch_delete_files"): (1, "own", "residual", "this run's tombstones, from a proved listing and a keep set read after them"),
    ("blob/overlay_gc.py", "_sweep_staging", "delete_entry"): (1, "folder", "residual", "a staging folder named as a put names it, whose pending file is absent under the same root"),
    ("blob/overlay_gc.py", "quarantine", "rename_entry_result"): (1, "content", "safe", "a dead run's tombstone to this run's name: a rename loses no bytes"),
    ("blob/overlay_gc.py", "rename_one", "rename_entry_result"): (1, "content", "safe", "an unused object aside as a tombstone: a rename loses no bytes"),
    ("blob/overlay_hk.py", "_prune", "delete_file_checked"): (1, "shared", "residual", "run files of old runs that left no tombstone"),
    ("blob/overlay_hk.py", "_remove_closed", "delete_file_checked"): (1, "shared", "residual", "files of dead runs whose every tombstone this run adopted and listed in its done file"),
    ("blob/overlay_put.py", "delete_copies", "remove_leftover"): (1, "own", "safe", "the own record's copies"),
    ("blob/overlay_put.py", "write_record", "remove_leftover"): (1, "own", "safe", "the own record, cut short"),
    ("blob/pins.py", "remove", "delete_entry"): (1, "shared", "safe", "unpin: the pin files listed, each under a random name no later pin reuses"),
    ("blob/recover.py", "rename_back", "rename_entry_result"): (1, "content", "safe", "a tombstone back onto its name: a taken name makes a copy"),
    ("blob/recover.py", "_revert_one", "remove_leftover"): (1, "shared", "residual", "a tombstone this run brought back from the trash, read whole and found wrong"),
    ("blob/recover.py", "_revert_one", "revert"): (1, "shared", "residual", "a tombstone restored from the library's trash under its old name"),
    ("blob/store.py", "_drop", "remove_leftover"): (1, "own", "safe", "the own temporary"),
    ("blob/store.py", "_upload_temporary", "overwrite"): (1, "own", "safe", "the own temporary"),
    ("blob/store.py", "_replace_marker", "overwrite"): (1, "shared", "residual", "the store's marker, read back"),
    ("client_files.py", "delete_file_checked", "delete_entry"): (1, "shared", "safe", "a wrapper: its callers are listed"),
    ("client_files.py", "remove_leftover", "delete_entry"): (1, "own", "safe", "a wrapper: its callers are listed, and each names a file or folder of its own"),
    ("client_files.py", "remove_leftover", "delete_file_checked"): (1, "own", "safe", "a wrapper: its callers are listed"),
    ("client_files.py", "rename_entry", "rename_entry_result"): (1, "shared", "safe", "a wrapper"),
    ("cli.py", "_doctor_history", "set_history_limit"): (1, "shared", "residual", "the library's history length, when the operator passes --set-history: a shorter one shortens every recovery"),
    ("servertest.py", "_store_probe", "delete_entry"): (1, "own", "safe", "the doctor's probe file"),
    ("servertest.py", "_store_probe", "overwrite"): (1, "own", "safe", "the doctor's probe file"),
    ("client_files.py", "copy_entries", "copy_entries"): (1, "content", "safe", "itself, fifty names a request: what each caller asks for is that caller's row"),
    ("client_files.py", "move_entries", "move_entries"): (1, "content", "safe", "itself, fifty names a request: what each caller asks for is that caller's row"),
    ("fence2.py", "take_lock_file", "overwrite"): (1, "shared", "residual", "a lock file of an old version whose lease has run out by the server's clock, replaced by the fence's and read back; an old push that takes it in between is found as a stray"),
    ("gc2.py", "_delete_batches", "batch_delete_files"): (1, "own", "safe", "names of a retired list that an entry read back as ours no longer names, a fresh listing showing each as a file, a folder at a time; what is gone is decided by a listing after, never by the answer"),
    ("gc2.py", "_delete", "delete_entry"): (1, "folder", "residual", "a refs.pre2- folder (the allowlist) named by a hash-checked retired list that an entry read back as ours no longer names; the name is never used again, so a late or repeated delete removes nothing newer (3.6)"),
    ("gc2.py", "_delete", "delete_file_checked"): (1, "own", "safe", "an old pack or index (the allowlist) named by a hash-checked retired list that an entry read back as ours no longer names, or an unnamed upload below the floor (3.6); a folder under the name is refused"),
    ("upgrade2.py", "_rename_refs", "rename_dir"): (1, "folder", "residual", "refs/ moved aside under a name nobody has used, after the lock ticket and the wait for older versions: nothing is removed, a late write by an older version lands in the moved folder and is read from there (3.5)"),
    ("upgrade2.py", "_copy_and_check", "copy_entries"): (1, "own", "safe", "the old packs with their indexes, and a vault's large files, copied into objects/pack2 and payload2 under names used once (3.4, 3.5); nothing is removed or overwritten, a rerun copies only what is not there at its size"),
    ("freshcopy.py", "copy_to_fresh_names", "copy_entries"): (1, "own", "safe", "a server-side copy of an existing file into a staging folder this run made; the original is not touched (a name once written is never used again: design 3.8, round 10 R10-1)"),
    ("freshcopy.py", "copy_to_fresh_names", "rename_entry_result"): (1, "own", "safe", "renames the copy in this run's staging folder to a name nobody has used (the caller's: sha or stem, this entry's number, random); the landing name is checked"),
    ("freshcopy.py", "copy_to_fresh_names", "move_entries"): (1, "own", "safe", "moves the freshly named copies into their folder; a fresh listing must show each at the original's size before it is counted"),
    ("freshcopy.py", "remove_stage", "remove_leftover"): (1, "own", "safe", "the staging folder this run made, deleted only when a fresh listing shows it empty"),
    ("lfs.py", "_drop_part", "remove_leftover"): (1, "own", "safe", "the own temporary"),
    ("lfs.py", "handle_upload", "overwrite"): (2, "content", "residual", "the own temporary; and a damaged object under 1 GiB, overwritten with bytes proven to hash to its name"),
    ("lfs.py", "handle_upload", "rename_entry"): (1, "content", "safe", "temporary onto the object name: a taken name makes a copy"),
    ("library_setup.py", "create_library", "set_history_limit"): (1, "own", "safe", "a library this call has just created"),
    ("snapshot/payload_guards.py", "_write_json_marker", "overwrite"): (1, "shared", "residual", "small state files, read back"),
    ("snapshot/payload_repair.py", "repair_object", "overwrite"): (1, "content", "residual", "a damaged object under 1 GiB, overwritten with bytes proven to hash to its name; a folder under the name is refused"),
    ("snapshot/payload_upload.py", "_commit_object", "remove_leftover"): (1, "own", "safe", "the own temporary"),
    ("snapshot/payload_upload.py", "_commit_object", "rename_entry"): (1, "content", "safe", "temporary onto the object name: a taken name makes a copy"),
    ("snapshot/payload_upload.py", "one", "remove_leftover"): (5, "own", "safe", "the own temporary"),
    ("gc2.py", "_delete_empty_folder", "delete_empty_folder"): (1, "folder", "residual", "a staging folder that did not finish, emptied by _sweep_temporaries; the one delete of an empty folder, below"),
    ("listing.py", "make_again", "delete_empty_folder"): (1, "folder", "residual", "the folder gone-for-good, which the person made empty to answer a refusal; one that holds something stops the run"),
    ("client_dirs.py", "_drop_mkdir_copies", "delete_empty_folder"): (1, "folder", "residual", "a numbered folder a concurrent mkdir made; one that holds something is named and stays"),
    ("client_files.py", "delete_empty_folder", "delete_entry"): (1, "folder", "residual", "a leftover staging folder (gc), a numbered copy a concurrent mkdir made, the folder gone-for-good: only when the server's id for it says that it holds nothing (W754, W758). A file put there between that listing and the delete goes with it, to the trash"),
    ("gc2.py", "forget", "_delete"): (2, "own", "safe", "(1) a name of a retired list that an entry read back as ours has stopped naming as live, and no index or remaining entry names; (2) the list file itself, after its names. A failed delete of either is said"),
    ("gc2.py", "sweep", "_delete"): (1, "own", "safe", "(1) an unnamed pack whose start is below the floor (an upload no entry can name any more, 3.6.6); (2) a numbered copy of an old-name pack (round 12, P2-11): no entry or list ever names a numbered name"),
    ("gc2.py", "_sweep_lost_entries", "_delete"): (1, "own", "safe", "``<entry> (n)`` in the log folder, the copy a lost race left (round 12, P1-10): the plain entry it copies is listed beside it, and no reader opens a numbered name"),
    ("gc2.py", "_sweep_temporaries", "_delete"): (1, "own", "safe", "a file beside the staging folders whose start is below the floor. The files of such a folder go through _delete_batches, by the names that were judged (W754), for no entry can name one and the name is never used again. Kept while a packfile (W746) or a large file (W749) in it may be the last whole copy, or when it cannot be looked into"),
    ("gc2.py", "_sweep_large_files", "_delete"): (2, "own", "safe", "(1) an unnamed large-file upload whose start is below the floor; (2) an unnamed index list file below the floor"),
    ("servertest.py", "_write_once_probe", "remove_leftover"): (1, "own", "safe", "the probe's own uniquely named files (a name with a random part), listed first; nothing else is touched"),
    ("snapshot/placement.py", "probe_link", "remove_leftover"): (1, "own", "safe", "own probes"),
    ("snapshot/placement.py", "push", "overwrite"): (1, "own", "safe", "own probes"),
    ("snapshot/placement.py", "sweep_probe_debris", "remove_leftover"): (1, "own", "safe", "uniquely named probe debris older than a day"),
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
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_delete" and rel == "gc2.py":
                out[(rel, function, "_delete")] += 1          # every caller of the one delete wrapper of gc2 is its own row (second review round: a new criterion must not slip in)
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


#: Every function that deletes for a cleanup, or takes something out of use so that a later one deletes it, and whether it is given the check to run before each delete (``before``) or asks
#: ``fence2.require_nothing_waiting`` itself (``asks``).  What an older version wrote and nobody took in may need any of it (upgrade review 2026-12-25, 2).
DELETERS = {
    ("gc2.py", "_delete"): "before", ("gc2.py", "_delete_batches"): "before", ("gc2.py", "_delete_empty_folder"): "before", ("gc2.py", "_recheck.check"): "asks", ("gc2.py", "forget"): "asks", ("gc2.py", "full"): "asks", ("gc2.py", "gc"): "asks",
    ("gc2.py", "full.change"): "asks", ("gc2.py", "merge_small"): "asks", ("gc2.py", "merge_small.change"): "asks", ("gc2.py", "sweep"): "asks", ("gc2.py", "_sweep_large_files"): "before",
    ("gc2.py", "_sweep_lost_entries"): "before", ("gc2.py", "_sweep_temporaries"): "before",
    ("snapshot/payload_gc_run.py", "payload_gc"): "asks", ("snapshot/payload_gc_run.py", "payload_gc.change"): "asks",
    ("upgrade2.py", "upgrade"): "takes it in", ("upgrade2.py", "_take_in.change"): "takes it in",
}


def _own_calls(function: ast.AST) -> "list[ast.Call]":
    """The calls of *function*, those of a function inside it left out."""
    out, todo = [], list(ast.iter_child_nodes(function))
    while todo:
        node = todo.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        out += [node] if isinstance(node, ast.Call) else []
        todo += ast.iter_child_nodes(node)
    return out


def _name(call: ast.Call) -> str:
    return getattr(call.func, "id", "") or getattr(call.func, "attr", "")


def deleters() -> "dict[tuple[str, str], str]":
    """``{(file, function): how it asks}`` of every function that puts a name on a *removed* or *replaced* list, or deletes in ``gc2``; ``"NOT ASKED"`` when it does not."""
    out: "dict[tuple[str, str], str]" = {}
    for path in sorted(PACKAGE.rglob("*.py")):
        rel = path.relative_to(PACKAGE).as_posix()

        def walk(node: ast.AST, name: str, rel: str = rel) -> None:
            for child in ast.iter_child_nodes(node):
                inner = name
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    inner = f"{name}.{child.name}".lstrip(".")
                    calls = _own_calls(child)
                    retires = any(_name(c) == "retired" and any(isinstance(a, ast.Constant) and a.value in ("removed", "replaced") for a in c.args) for c in calls)
                    wraps = [c for c in calls if rel == "gc2.py" and _name(c) in ("_delete", "_delete_batches")]
                    sends = [c for c in calls if rel == "gc2.py" and _name(c) in KINDS]
                    asks = any(_name(c) == "require_nothing_waiting" for c in calls)
                    if retires or wraps or sends or asks and rel != "fence2.py":
                        given = any(_name(c) == "before" for c in calls) if sends else bool(wraps) and all(any(k.arg == "before" for k in c.keywords) for c in wraps)
                        out[(rel, inner)] = "asks" if asks else "takes it in" if rel == "upgrade2.py" else "before" if given else "NOT ASKED"
                walk(child, inner)

        walk(ast.parse(path.read_text(encoding="utf-8")), "")
    return out


class EveryDeleterAsksWhatIsWaiting(unittest.TestCase):
    def test_the_code_and_the_list_agree(self):
        self.assertEqual(deleters(), DELETERS, "a deleter changed: it asks fence2.require_nothing_waiting at its start and again before each delete")


class EveryDeleteIsListed(unittest.TestCase):
    def test_the_code_and_the_list_agree(self):
        self.assertEqual(dict(found()), {key: row[0] for key, row in INVENTORY.items()},
                         "a server delete, rename or overwrite changed: enter it with its pattern and verdict, after a design review (AGENTS.md)")

    def test_the_unsafe_rows_only_become_fewer(self):
        unsafe = sorted(key for key, row in INVENTORY.items() if row[2] == "UNSAFE")
        self.assertEqual(unsafe, [], "an UNSAFE delete is work to do before a release")


if __name__ == "__main__":
    unittest.main()
