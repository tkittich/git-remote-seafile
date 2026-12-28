"""``tools/mutate_check.py`` with several edits (round 18, D51): every file put back, a miss is exit 2, a killed mutation is exit 0 and a survivor is exit 1."""

from __future__ import annotations

import importlib.util
import pathlib
import shutil
import sys
import tempfile
import unittest
from unittest import mock

_SPEC = importlib.util.spec_from_file_location("mutate_check", pathlib.Path(__file__).resolve().parent.parent / "tools" / "mutate_check.py")
mc = importlib.util.module_from_spec(_SPEC)
sys.modules["mutate_check"] = mc
_SPEC.loader.exec_module(mc)


class SeveralEdits(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory(dir=mc.ROOT / "tests")
        self.addCleanup(self.dir.cleanup)
        d = pathlib.Path(self.dir.name)
        (d / "__init__.py").write_text("")
        self.a, self.b = d / "mod_a.py", d / "mod_b.py"
        self.a.write_text("VALUE = 1\n")
        self.b.write_text("LIMIT = 10\n")
        (d / "test_probe.py").write_text("import unittest\nfrom . import mod_a, mod_b\n\n\nclass T(unittest.TestCase):\n    def test_both(self):\n"
                                         "        self.assertEqual((mod_a.VALUE, mod_b.LIMIT), (1, 10))\n")
        self.target = f"tests.{d.name}.test_probe"

    def run_main(self, *edits):
        argv = []
        for name, old, new in edits:
            argv += ["--edit", str(name), old, new]
        return mc.main([*argv, self.target])

    def test_two_edits_in_two_files_kill_the_test_and_both_files_come_back(self):
        before = (self.a.read_bytes(), self.b.read_bytes())
        self.assertEqual(self.run_main((self.a, "VALUE = 1", "VALUE = 2"), (self.b, "LIMIT = 10", "LIMIT = 11")), 0)
        self.assertEqual((self.a.read_bytes(), self.b.read_bytes()), before)

    def test_an_edit_that_changes_nothing_the_test_sees_survives(self):
        self.assertEqual(self.run_main((self.a, "VALUE = 1", "VALUE = 1  # same")), 1)

    def test_an_old_text_that_is_not_there_once_is_exit_2_and_nothing_is_written(self):
        before = (self.a.read_bytes(), self.b.read_bytes())
        self.assertEqual(self.run_main((self.a, "VALUE = 1", "VALUE = 2"), (self.b, "no such text", "x")), 2)
        self.assertEqual((self.a.read_bytes(), self.b.read_bytes()), before)

    def test_the_single_edit_form_still_works(self):
        self.assertEqual(mc.main([str(self.a), "--old", "VALUE = 1", "--new", "VALUE = 3", self.target]), 0)
        self.assertEqual(self.a.read_text(), "VALUE = 1\n")


class TheCorpusEdits(unittest.TestCase):
    """``EDITS`` of ``tools/pending_model.py``: the corpus rows whose rule is removed by a text edit of shipped code.  An edit that no longer applies is a mutation that rotted."""

    def setUp(self) -> None:
        spec = importlib.util.spec_from_file_location("pending_model", mc.ROOT / "tools" / "pending_model.py")
        self.pm = importlib.util.module_from_spec(spec)
        sys.modules.setdefault("pending_model", self.pm)
        spec.loader.exec_module(self.pm)

    def test_every_edit_still_applies_exactly_once(self):
        for rule, (edits, tests) in self.pm.EDITS.items():
            with self.subTest(rule):
                self.assertTrue(tests)
                current: "dict[str, str]" = {}
                for name, old, new in edits:
                    text = current.setdefault(name, (mc.ROOT / name).read_text(encoding="utf-8"))
                    self.assertEqual(text.count(old), 1, f"{rule}: {old!r} in {name}")
                    current[name] = text.replace(old, new)
                    self.assertIn(rule, self.pm.RULES)

    def test_every_edit_is_killed_by_its_tests(self):
        """Round 19 (Gemini): only the renewal row was ever run, and two of the four shipped rows survived their own tests."""
        tmp = tempfile.TemporaryDirectory(prefix="grs-corpus-", ignore_cleanup_errors=True)          # a copy: the suite runs other tests of these files at the same time (two failed for it on 2026-12-29)
        self.addCleanup(tmp.cleanup)
        for folder in ("git_remote_seafile", "tests", "tools"):
            shutil.copytree(mc.ROOT / folder, pathlib.Path(tmp.name) / folder, ignore=shutil.ignore_patterns("__pycache__", "tmp*"))          # tmp*: what another test makes and removes meanwhile
        patcher = mock.patch.object(mc, "ROOT", pathlib.Path(tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        for rule, (edits, tests) in self.pm.EDITS.items():
            with self.subTest(rule):
                argv = [arg for e in edits for arg in ("--edit", *e)] + tests
                self.assertEqual(mc.main(argv), 0, f"{rule}: the tests must go red when the rule is removed")


if __name__ == "__main__":
    unittest.main()
