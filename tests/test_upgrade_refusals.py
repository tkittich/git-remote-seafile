"""Every refusal ``upgrade`` and the take-in can make AFTER they have locked older clients out, and what each one promises (round 8, Opus item 6.1; class X).

The upgrade's ticket locks every older client out, and nothing short of finishing (or deleting the ticket by hand) lifts it.  So a refusal after that point must be one of three kinds, and
each is written down here, by what it is:

* ``before``: the same refusal is made earlier, before the ticket, by the real run and by ``--dry-run`` (a test that shows it is named, and is looked up);
* ``concurrent``: only another machine acting meanwhile can cause it, and the message says the way out;
* ``rerun``: the step is safe to run again, which is the way out the message gives.

This test reads ``upgrade2`` and ``fence2`` with ``ast``, finds every ``raise`` that runs after ``fence2.put_ticket`` (in the function itself and in what it calls), and fails when the set
differs from the table: a new refusal after the ticket is a decision somebody has to make here, in a row, with its way out.  It would have caught W155 and Opus F1 (a refusal the dry run did not make).
"""

from __future__ import annotations

import ast
import importlib
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent / "git_remote_seafile"
ENTRY_POINTS = ("upgrade", "_take_in")

#: ``(function, first words of the message)`` -> ``(kind, who or what it depends on)``.  ``before`` names the test (``module.Class.method``) that shows the refusal is made before the ticket.
_BEFORE = "test_upgrade_unhappy"
_SAME_READ = "read the same way before the ticket (the dry run makes it too); after it only another machine's change can alter it"
TABLE: "dict[tuple[str, str], tuple[str, str]]" = {
    # the judgement of the older versions' locks: one function (``fence2.old_locks``) before the ticket, in the dry run and in the wait
    ("_wait_for_old_clients", "UpgradeError(locks.problem)"): (f"before:{_BEFORE}.ACorruptOldTicket.test_the_dry_run_and_the_real_run_refuse_before_the_ticket+{_BEFORE}.ACorruptOldTicket.test_a_held_ticket_on_a_server_with_no_date_header_is_refused_before_the_ticket", "delete the file the message names in the web interface"),
    ("_read_lock", "cannot be read as a lock ("): (f"before:{_BEFORE}.ACorruptOldTicket.test_a_lock_file_whose_lease_is_not_a_number_is_refused_before_the_ticket", "delete the lock file in the web interface"),
    ("_wait_for_old_clients", ", so it cannot be told whether an older "): ("concurrent", "the lock file was rewritten between the judgement and the write: delete it in the web interface"),
    ("_wait_for_old_clients", "UpgradeError(str(unread))"): ("concurrent", "a lock that was read before the ticket stopped downloading during the wait: run again"),
    ("take_lock_file", "ans.error or SeafileAPIError(ans.reason)"): ("concurrent", "the lock file could not be read during the upgrade: run again"),
    ("_wait_for_old_clients", "an older version has held the repository"): ("concurrent", "an older client keeps its lock for longer than a lease: stop it, run again"),
    # a refusal the dry run and the real run make before the ticket, said again after it only if the repository changed meanwhile
    ("upgrade", "the repository has packfiles and no bran"): (f"before:{_BEFORE}.PacksAndNoRefs.test_it_is_refused_before_anything_is_written_by_the_dry_run_and_the_real_run+{_BEFORE}.AStoppedUpgradeSaysHowItsLockOutIsLifted.test_the_refusal_names_the_ticket", "the message names the ticket file to delete and the backup copy to restore from"),
    # `_survey` is everything read and refused before the ticket; it is reached from the same statement as the steps after it, so its raises are named here as what they are
    ("_survey", "not started:"): (f"before:{_BEFORE}.ACorruptOldTicket.test_the_dry_run_and_the_real_run_refuse_before_the_ticket", "each says what to free or fix; nothing was changed"),
    ("_survey", "not started: the repository has packfile"): (f"before:{_BEFORE}.PacksAndNoRefs.test_it_is_refused_before_anything_is_written_by_the_dry_run_and_the_real_run", "run `doctor`; nothing was changed"),
    ("_ref_text", "_NotACommit(text)"): ("concurrent", "caught in the same function: `_refs_of` says it, below"),
    ("_tree", "/"): ("concurrent", _SAME_READ),
    ("_packs", "/"): ("concurrent", _SAME_READ),
    ("refuse_another", "is another repository or sfblob store, i"): (
        "before:test_first_push_overtaken.ARepositoryThatIsAlreadyInsideAnother.test_one_among_the_branches_is_named_as_what_it_is", _SAME_READ + "; move the folder, run again"),
    ("_refs_of", "does not hold a branch or tag the helper"): ("concurrent", _SAME_READ + "; fix the ref, run again"),
    ("_refs_of", "is a copy Seafile numbered when two writ"): ("concurrent", _SAME_READ + "; keep the right file, delete the other, run again"),
    ("_from_a_stopped_run", "not started:"): (f"before:{_BEFORE}.ACorruptOldTicket.test_the_dry_run_and_the_real_run_refuse_before_the_ticket", "part of `_survey`: free space, run again"),
    ("_whole", "payload2/"): ("concurrent", _SAME_READ + "; run again"),
    ("_from_aside", ":"): ("concurrent", "the disk filled meanwhile: free space, run again"),
    ("_needed_and_lost", "a payload manifest in the history could "): ("concurrent", _SAME_READ + "; `doctor`"),
    ("_names_with_sizes", "UpgradeError(str(exc))"): ("concurrent", "a listing without a size: run again"),
    ("_listed_size", "UpgradeError(str(exc))"): ("concurrent", "a listing without a size: run again"),
    # what ``repolog.commit`` refuses (a pack it names gone, a nested ref, a newer writer, a rolled-back log): caught where the entry is written, so the lock-out note is added
    ("upgrade", "UpgradeError(_said_with(refusal, note))"): ("concurrent", "any refusal or server error after the ticket, said again with the ticket file to delete; run again"),
    ("upgrade", "refusal"): ("concurrent", "a full disk or a file in use on this machine, in words (W624): free it, run again"),
    ("upgrade", "re-raise"): ("concurrent", "the same, when no ticket is there, and for another machine's upgrade going on: the refusal as it was"),
    ("upgrade", "another machine is upgrading this reposi"): ("concurrent", "wait for the other machine"),
    ("upgrade", "; run `git-remote-seafile doctor <url>` "): ("rerun", "an entry whose outcome is unknown: no advice to unlock; `doctor` says whether it landed, the rerun reads it first"),
    ("upgrade", "_AlreadyUpgraded()"): ("concurrent", "not a failure: another machine finished first, said as such"),
    ("_take_in", "_AlreadyTakenIn()"): ("concurrent", "not a failure: another machine finished first, said as such"),
    ("_take_in", "_LogMoved()"): ("concurrent", "a gc took a pack out of the log between the walk and the entry: nothing was written, the message says to run again (round 11, O7)"),
    ("_take_in", "the repository's packfiles changed while"): ("concurrent", "the same refusal, said: run the command again"),
    # steps that are safe to run again, and say so
    ("upgrade", "the backup copy could not be made ("): ("rerun", "the message says older versions stay locked out until the upgrade is run again"),
    ("_take_in", "UpgradeError(str(exc))"): ("rerun", "an entry whose outcome is unknown: the rerun reads it first"),
    ("_copy_packs_under_new_names", "pack file(s) could not be copied to a ne"): ("rerun", "copies again under new names; the originals are untouched, the staging folder is swept later"),
    ("_large_files_listed", ":"): ("concurrent", "asked before the ticket too; damaged meanwhile, it names `repair` and the rerun (test_later_versions.AnOldPushWaitsWhileAnIndexIsDamaged)"),
    ("_copy_and_check", "could not copy the"): ("rerun", "copies only what is not there yet"),
    ("_copy_and_check", "copied"): ("rerun", "copies only what is not there yet"),
    ("_agreed", "UpgradeError(str(exc))"): ("rerun", "nothing is decided from a folder that was not read, or read differently each time"),
    ("_listed", "UpgradeError(str(exc))"): ("rerun", "nothing is decided from a folder that was not read"),
    ("_rename_refs", "the server did not move refs/ aside as a"): ("rerun", "the move is repeated or found done"),
    ("_rename_refs", "the server did not answer the move of re"): ("rerun", "the move is repeated or found done; the note says the branch files may have moved"),
    ("_check_sources", "changed during upgrade. The old refs are"): ("concurrent", "the original refs remain in place for a new survey. Run upgrade again"),
    ("_after_move", "A ref the survey read changed or disappe"): ("rerun", "nothing was written to the log; the survey is read again"),
    ("_rename_refs", "an older version wrote refs/ again while"): ("concurrent", "an older client wrote during the move: run again (the refs are taken in)"),
    ("_needed_by_taken_in", "a payload manifest in the history could "): ("rerun", "nothing was copied or recorded as lost; `doctor`"),
    ("_needed_by_taken_in", "what an older version pushed cannot be t"): ("rerun", "nothing was copied; a newer version finishes it, or its folder is moved out: test_later_versions.AnOlderClientPushedALaterManifest"),
    ("_take_in_old_payload", "could not be listed ("): ("rerun", "nothing was recorded as lost; run again"),
    ("_out_of_use", "the large files that are out of use coul"): ("rerun", "nothing was taken in and nothing was recorded as lost; run again"),
    ("_take_in_payload", "large file(s) could not be copied to a n"): ("rerun", "copies again under new names; the originals are untouched, the staging folder is swept later"),
    ("_take_in_old_payload", "large file(s) could not be copied, so no"): ("rerun", "nothing was taken in or recorded as lost; run again"),
}


def _functions() -> "dict[str, dict[str, ast.FunctionDef]]":
    found = {}
    for module in ("upgrade2", "fence2"):
        tree = ast.parse((PACKAGE / f"{module}.py").read_text(encoding="utf-8"))
        found[module] = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    return found


def _calls(node: ast.AST, module: str, known: "dict[str, dict[str, ast.FunctionDef]]") -> "set[tuple[str, str]]":
    out = set()
    for n in ast.walk(node):
        if not isinstance(n, ast.Call):
            continue
        f = n.func
        if isinstance(f, ast.Name) and f.id in known[module]:
            out.add((module, f.id))
        elif isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "fence2" and f.attr in known["fence2"]:
            out.add(("fence2", f.attr))
    return out


def _message(raised: ast.Raise) -> str:
    if raised.exc is None:
        return "re-raise"
    if isinstance(raised.exc, ast.Call) and raised.exc.args:
        for part in ast.walk(raised.exc.args[0]):
            if isinstance(part, ast.Constant) and isinstance(part.value, str) and part.value.strip():
                return " ".join(part.value.split())[:40]
    return ast.unparse(raised.exc)[:40]


def refusals_after_the_ticket() -> "set[tuple[str, str]]":
    known = _functions()
    found: "set[tuple[str, str]]" = set()
    done: "set[tuple[str, str]]" = set()

    def visit(module: str, name: str) -> None:
        if (module, name) in done:
            return
        done.add((module, name))
        for n in ast.walk(known[module][name]):
            if isinstance(n, ast.Raise):
                found.add((name, _message(n)))
        for callee in _calls(known[module][name], module, known):
            visit(*callee)

    for entry in ENTRY_POINTS:
        function = known["upgrade2"][entry]
        ticket = min(n.lineno for n in ast.walk(function) if isinstance(n, ast.Call) and (
            (isinstance(n.func, ast.Attribute) and n.func.attr == "put_ticket") or (isinstance(n.func, ast.Name) and n.func.id == "_lock_out")))          # the one step that puts it
        for statement in ast.walk(function):
            if isinstance(statement, ast.Raise) and statement.lineno > ticket:
                found.add((entry, _message(statement)))
        for statement in function.body:
            if getattr(statement, "end_lineno", 0) and statement.end_lineno > ticket:
                for callee in _calls(statement, "upgrade2", known):
                    if callee[1] not in ("put_ticket",) and callee[1] != entry:
                        visit(*callee)
    return found


def _exists(dotted: str) -> bool:
    module_name, _, rest = dotted.partition(".")
    try:
        target = importlib.import_module(f"tests.{module_name}")
    except ImportError:
        return False
    for part in rest.split("."):
        target = getattr(target, part, None)
        if target is None:
            return False
    return True


class EveryRefusalAfterTheTicketHasARow(unittest.TestCase):
    def test_the_table_is_the_set_of_refusals(self):
        found = refusals_after_the_ticket()
        self.assertEqual(sorted(found - set(TABLE)), [], "a refusal after the ticket with no row: say what kind it is and what the way out is")
        self.assertEqual(sorted(set(TABLE) - found), [], "a row for a refusal that is no longer after the ticket (or was reworded): remove or update it")

    def test_every_row_says_a_kind_and_a_way_out_and_a_before_row_names_a_real_test(self):
        for key, (kind, how) in TABLE.items():
            with self.subTest(key=key):
                self.assertIn(kind.split(":")[0], ("before", "concurrent", "rerun"))
                self.assertTrue(how.strip(), "the way out, or the test, in words")
                if kind.startswith("before:"):
                    for test in kind[len("before:"):].split("+"):
                        self.assertTrue(_exists(test.strip()), f"{test} does not exist")


if __name__ == "__main__":
    unittest.main()
