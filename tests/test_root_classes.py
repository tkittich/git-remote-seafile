"""What stops each root class of ``ROOT_CLASSES.md`` (specs tree) from coming back.

Most classes were only prose: a find was filed under one afterwards, and nothing held the next change to it.  Every class is listed here with the
tests that fail for a new instance, or with why only a person looks.  ``ENFORCED`` with a ``partly`` note is not the whole class.  The number
with no check at all only goes down.
"""

from __future__ import annotations

import pathlib
import string
import unittest

TESTS = pathlib.Path(__file__).resolve().parent
ROOT = TESTS.parent
CLASSES = [*string.ascii_uppercase, "AA", "AB", "AC", "AD"]
CLASSES.remove("W")          # there is no class W

#: class -> (files whose tests fail for a new instance, what they do not cover; "" when a person is the only check)
ENFORCED: "dict[str, tuple[tuple[str, ...], str]]" = {
    "A": (("tests/test_delete_inventory.py", "tests/test_proof_boundary.py"), "a new delete is listed; whether its proof holds is review"),
    "B": (("tests/test_write_sites.py", "tests/test_client_contract.py"), "every write says how its outcome is known; a 2xx that names nothing is review"),
    "C": ((), "name collisions: tested per case against the stub's numbered copies"),
    "D": (("tests/test_git_failures.py", "tests/test_snapshot_git_questions.py", "tests/test_server_reads.py", "tests/test_local_reads.py", "tests/test_failure_sweep.py"), "git questions, reads of the server and of local files, and the swept requests; an answer of `exists` or `is_file` is review"),
    "E": (("tests/test_local_reads.py",), "each use of this machine's clock has a reason; whether the reason is right is review"),
    "F": (("tests/server_contract.py",), "the listed behaviours only; a new assumption is review"),
    "G": (("tests/test_fence2.py", "tools/upgrade_matrix.py"), "old versions; the web interface and sync clients are review"),
    "H": (("tests/test_gates.py", "tests/test_ratchets.py"), "CI legs run the platforms and `splitlines` on git's output is counted; a new platform rule is review"),
    "I": (("tests/test_quiet_failures.py", "tests/test_client_contract.py", "tests/test_ratchets.py", "tests/test_failure_sweep.py", "tests/test_snapshot_flag_coverage.py"), "catch-all handlers, ignored writes, the swept requests, excludes and payload options that do nothing; a quiet handler of one type elsewhere is review"),
    "J": (("tests/test_push2.py", "tests/test_git_protocol_capture.py"), "every push and fetch flag is run against a plain remote and the helper; a flag nobody listed is review"),
    "K": ((), "the backup holds less than thought: review"),
    "L": ((), "judged from file stats: review"),
    "M": ((), "storage that only grows: review"),
    "N": ((), "a guard with no way out: review"),
    "O": ((), "the case instead of the cause: review"),
    "P": (("tests/test_url.py",), "every spelling of a place is that place or refused; other names (paths, refs) are tested per case"),
    "Q": ((), "outside input: review"),
    "R": ((), "overwrites what the person set: review"),
    "S": (("tests/test_commit_callers.py",), "writers of the log only"),
    "T": ((), "a record nothing clears: review"),
    "U": (("tests/test_sfblob_placement.py",), "placement by the file store"),
    "V": (("tests/test_edge_cases.py",), "a catalogued find names a test that exists; a design sentence is review"),
    "X": ((), "an irreversible step before the check: review"),
    "Y": (("tests/test_newer_is_read_only.py", "tests/test_round3_format.py"), "the known records; a new record is review"),
    "Z": (("tests/test_guard_mutation_rows.py", "tools/guard_mutations.py"), "guards with a row; a fix without one is review"),
    "AA": ((), "a list standing in for a boundary: review"),
    "AB": (("tests/test_default_excludes_round10.py", "tests/test_upgrade_refusals.py"), "the sibling sites already named; a sibling nobody listed is review"),
    "AC": (("tests/test_lockout_note.py",), "the lock-out note over every combination of its facts; another message that depends on several facts is review"),
    "AD": (("tests/test_log_gone.py", "tests/test_gc2.py", "tests/test_round13_retention.py"), "marked repositories, pack and payload retirement, fetched tip identity. New derived facts need review"),
}
#: classes a person is the only check of.  Only down.
ONLY_REVIEW = 11


class EveryClassSaysWhatStopsIt(unittest.TestCase):
    def test_every_class_is_listed(self):
        self.assertEqual(sorted(ENFORCED), sorted(CLASSES))

    def test_every_named_check_exists_and_every_gap_is_said(self):
        for name, (checks, gap) in ENFORCED.items():
            with self.subTest(root_class=name):
                self.assertTrue(gap, "say what is not covered")
                for check in checks:
                    self.assertTrue((ROOT / check).is_file(), check)

    def test_fewer_classes_are_left_to_review(self):
        self.assertEqual(sum(not checks for checks, _gap in ENFORCED.values()), ONLY_REVIEW, "give a class a check, then lower ONLY_REVIEW; never raise it")


if __name__ == "__main__":
    unittest.main()
