"""Where a repository is opened, and which modules may look at its storage folders (2026-12-26: "is it stored?" was answered in many places, several by a stand-in)."""

from __future__ import annotations

import ast
import pathlib
import unittest

PACKAGE = pathlib.Path(__file__).resolve().parent.parent / "git_remote_seafile"
FOLDERS = ("PACK_FOLDER", "objects/pack2", "payload2.FOLDER", "lists2.FOLDER")
#: module -> why it names a storage folder.  A new module is not here: ask ``repolog.something_named_is_gone`` (or ``Repository.missing``) before saying anything is stored.
NAMES_A_FOLDER = {
    "doctor2.py": "reports sizes", "helper.py": "asks what an old-format remote holds",
    "remote2.py": "names the pack folder", "push2.py": "uploads packs; ``repolog.commit`` asks for them",
    "gc2.py": "deletes; gated by ``require_nothing_gone``", "repair2.py": "mends what is missing", "repolog.py": "the check itself",
    "upgrade2.py": "copies into the new layout and checks each copy", "snapshot/payload_cli.py": "counts what is stored, for information",
    "snapshot/payload_gc_run.py": "retention: judges what nothing uses", "snapshot/payload_upload.py": "uploads large files and asks for them",
    "snapshot/placement.py": "times a small upload",
}


class OneWayInAndKnownLookers(unittest.TestCase):
    def test_the_snapshot_tool_opens_a_repository_in_one_place(self):
        found = {path.name: path.read_text(encoding="utf-8").count(".get_repo_id(") for path in (PACKAGE / "snapshot").glob("*.py")}
        self.assertEqual({name: n for name, n in found.items() if n}, {"payload_upload.py": 1}, "call payload_upload.open_repository")

    def test_no_new_module_looks_into_the_storage_folders(self):
        found = {path.relative_to(PACKAGE).as_posix() for path in PACKAGE.rglob("*.py") if any(word in path.read_text(encoding="utf-8") for word in FOLDERS)}
        self.assertEqual(sorted(found - set(NAMES_A_FOLDER)), [], "see NAMES_A_FOLDER")
        self.assertEqual(sorted(set(NAMES_A_FOLDER) - found), [], "no longer names one: take it off the list")


#: module -> (calls, what ``None`` means there).  ``list_dir_checked`` answers ``None`` for one "not found", which is "cannot tell" (class D): ``list_dir`` asks the parent first.
UNCHECKED_LISTINGS = {
    "blob/cli_setup.py": (2, "then asks the parent itself"),
    "blob/store.py": (1, "handed on as None"),
    "doctor2.py": (1, "raises"),
    "freshcopy.py": (2, "nothing is taken as arrived or removed"),
    "gc2.py": (2, "nothing is swept"),
    "helper.py": (1, "words the message of a refusal"),
    "listing.py": (2, "the door itself: asks the parent"),
    "repair2.py": (1, "raises"),
    "upgrade2.py": (2, "refuses"),
}


class OneNotFoundIsNotAbsent(unittest.TestCase):
    def test_every_unchecked_listing_is_accounted_for(self):
        found = {}
        for path in PACKAGE.rglob("*.py"):
            calls = sum(isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "list_dir_checked" for n in ast.walk(ast.parse(path.read_text(encoding="utf-8"))))
            name = path.relative_to(PACKAGE).as_posix()
            if calls and name != "client_dirs.py":
                found[name] = calls
        self.assertEqual(found, {name: n for name, (n, _why) in UNCHECKED_LISTINGS.items()}, "use list_dir, or say here what None means")


#: (module, function) -> what had asked whether the files are there before the vault records that the remote holds the snapshot (``status`` believes the record).
RECORDS_SUCCESS = {
    ("snapshot/remote_ops.py", "push_snapshot"): "a push that succeeded was checked by the helper; one whose answer was lost, by require_whole",
    ("snapshot/cli.py", "run_command"): "nothing to push: require_whole, and every large file of this run was asked for before the commit",
}


class OnlyACheckedPushIsRecorded(unittest.TestCase):
    def test_every_place_that_records_success_is_accounted_for(self):
        found = set()
        for path in (PACKAGE / "snapshot").glob("*.py"):
            for function in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(function, ast.FunctionDef) and any(
                        isinstance(n, ast.Call) and getattr(n.func, "attr", getattr(n.func, "id", "")) == "remember_pushed_tip" for n in ast.walk(function)):
                    found.add((f"snapshot/{path.name}", function.name))
        self.assertEqual(found, set(RECORDS_SUCCESS), "say here what asked for the files first")


if __name__ == "__main__":
    unittest.main()
