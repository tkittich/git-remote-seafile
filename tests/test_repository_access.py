"""Where a repository is opened, and which modules may look at its storage folders (2026-12-26: "is it stored?" was answered in many places, several by a stand-in)."""

from __future__ import annotations

import ast
import pathlib
import re
import unittest

PACKAGE = pathlib.Path(__file__).resolve().parent.parent / "git_remote_seafile"
FOLDERS = ("PACK_FOLDER", "objects/pack2", "payload2.FOLDER", "lists2.FOLDER", "payload2.object_path", "/payload2/", '"payload2"', "/lists2/", '"lists2"')
#: module -> why it names a storage folder.  A new module is not here: ask ``repolog.something_named_is_gone`` (or ``Repository.missing``) before saying anything is stored.
NAMES_A_FOLDER = {
    "doctor2.py": "reports sizes", "helper.py": "asks what an old-format remote holds",
    "remote2.py": "names the pack folder", "push2.py": "uploads packs; ``repolog.commit`` asks for them",
    "gc2.py": "deletes; gated by ``require_nothing_gone``", "repair2.py": "mends what is missing", "repolog.py": "the check itself",
    "upgrade2.py": "copies into the new layout and checks each copy", "snapshot/payload_cli.py": "counts what is stored, for information",
    "snapshot/payload_gc_run.py": "retention: judges what nothing uses", "snapshot/payload_upload.py": "uploads large files and asks for them",
    "snapshot/placement.py": "times a small upload",
    "client_base.py": "which folders belong to a repository", "lists2.py": "writes and reads the lists", "payload2.py": "the large-file store itself",
    "snapshot/payload_restore.py": "says where it restores from", "upgrade_all.py": "which folders belong to a repository",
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
    "blob/store.py": (1, "handed on as None"),
    "doctor2.py": (1, "raises"),
    "freshcopy.py": (2, "nothing is taken as arrived or removed"),
    "gc2.py": (2, "nothing is swept"),
    "helper.py": (1, "words the message of a refusal"),
    "listing.py": (3, "the doors themselves: each asks the parent"),
    "repair2.py": (3, "asks the parent, then raises; before the rename of the pack folder, None goes on, and the listing after it decides"),
    "upgrade2.py": (1, "refuses"),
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


#: module -> (calls, why a ``None`` or an empty answer there cannot be read as "not there").  Everyone else asks ``listing.file_of``.
RAW_READS = {
    "blob/batch_put.py": (1, "nothing is taken as staged"), "blob/overlay_gc.py": (1, "an unread done body is unread, never empty"),
    "blob/overlay_hk.py": (2, "nothing is pruned"), "blob/overlay_put.py": (2, "the two listings are judged by the proof; a copy that does not read back is tried no further"),
    "blob/pins.py": (2, "read back after a write, and pin files judged by their listing"), "blob/store.py": (1, "handed on as None"),
    "cli.py": (1, "a probe that does not read back fails"), "lists2.py": (1, "read back after a write"), "packs.py": (1, "a listed pack that does not download fails the fetch after one re-list; repair asks the folder before calling it gone"),
    "refs.py": (1, "a listed ref that reads empty is said unreadable"), "repolog.py": (5, "an entry that does not read at its listed size is judged by the log reader; the writer's own entry that does not read back is not set aside; an entry set aside that does not come is said as not judged"),
    "servertest.py": (3, "asks what the server does with a missing file"), "snapshot/payload_guards.py": (1, "a marker that does not read back was not written"),
}


class AFileIsAbsentOnlyWhenItsFolderSaysSo(unittest.TestCase):
    def test_every_raw_read_is_accounted_for(self):
        found = {}
        for path in PACKAGE.rglob("*.py"):
            name = path.relative_to(PACKAGE).as_posix()
            calls = sum(isinstance(n, ast.Call) and getattr(n.func, "attr", "") in ("get_file_bytes", "get_file_text", "list_dir_listing")
                        for n in ast.walk(ast.parse(path.read_text(encoding="utf-8"))))
            if calls and name not in ("client.py", "client_dirs.py", "listing.py"):
                found[name] = calls
        self.assertEqual(found, {name: n for name, (n, _why) in RAW_READS.items()}, "use listing.file_of, or say here why None is safe")


def _unjudged(tree):
    """Lines where the output of a ``check=False`` git call is used and its exit code is not."""
    def unchecked(node):
        return (isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) == "git"
                and any(k.arg == "check" and getattr(k.value, "value", None) is False for k in node.keywords))
    bad = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr == "stdout" and unchecked(n.value)]
    for fn in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)):
        names = {t.id for n in ast.walk(fn) if isinstance(n, ast.Assign) and unchecked(n.value) for t in n.targets if isinstance(t, ast.Name)}
        used = {(n.value.id, n.attr): n.lineno for n in ast.walk(fn) if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)}
        bad += [used[(v, "stdout")] for v in names if (v, "stdout") in used and (v, "returncode") not in used]
    return sorted(bad)


class AFailedGitCommandIsNotAnEmptyAnswer(unittest.TestCase):
    def test_no_output_is_used_without_the_exit_code(self):
        found = {p.name: lines for p in PACKAGE.rglob("*.py") if (lines := _unjudged(ast.parse(p.read_text(encoding="utf-8"))))}
        self.assertEqual(found, {}, "let it raise (no check=False), or judge the exit code; settings: gitrun.config_said")

    def test_the_rule_sees_both_spellings(self):
        self.assertEqual(_unjudged(ast.parse("def f():\n    a = git(d, check=False).stdout\n    p = gitrun.git(d, check=False)\n    return p.stdout\n")), [2, 4])


class NoTwoWritersShareATemporaryFile(unittest.TestCase):
    def test_no_module_names_a_temporary_file_the_same_every_time(self):
        found = [f"{path.name}: {hit}" for path in PACKAGE.rglob("*.py") for hit in re.findall(r"""(?:\+ *|with_name\()["'][^"'{}]*\.tmp["']|/ *["'][^"'{}]*\.tmp["']""",
                                                                                              path.read_text(encoding="utf-8"))]
        self.assertEqual(found, [], "git_util.write_atomic, or a name with the process id in it")


if __name__ == "__main__":
    unittest.main()
