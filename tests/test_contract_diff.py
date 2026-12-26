"""``tools/contract_diff.py`` shows who takes a new error, on the shapes of the two defects it was written for."""

from __future__ import annotations

import importlib.util
import pathlib
import unittest

_SPEC = importlib.util.spec_from_file_location("contract_diff", pathlib.Path(__file__).resolve().parent.parent / "tools" / "contract_diff.py")
assert _SPEC is not None and _SPEC.loader is not None
contract_diff = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(contract_diff)

READS = "class CannotTell(Exception):\n    pass\n\n\ndef file_of(path):\n    {body}\n\n\ndef read_list(name):\n    return file_of(name)\n"
DOCTOR = "def judge(names):\n    try:\n        return read_list(names)\n    except {kind}:\n        return 'damaged: run repair'\n"


class WhoTakesANewError(unittest.TestCase):
    def report(self, before: str, after: str, kind: str = "Exception") -> str:
        doctor = DOCTOR.format(kind=kind)
        return "\n".join(contract_diff.compare({"r.py": READS.format(body=before), "d.py": doctor}, {"r.py": READS.format(body=after), "d.py": doctor}))

    def test_a_broad_handler_two_calls_up_is_named(self):
        """W491: the shared read got an error for "cannot tell", and ``doctor`` called it damage."""
        said = self.report("return None", "raise CannotTell(path)")
        self.assertIn("file_of: now can raise CannotTell", said)
        self.assertIn("d.py:4 in judge (except Exception) takes CannotTell from read_list  <-- broader than the new error", said)

    def test_a_handler_of_that_very_error_is_not_called_broad(self):
        self.assertNotIn("<-- broader", self.report("return None", "raise CannotTell(path)", kind="CannotTell"))

    def test_a_handler_of_another_error_does_not_take_it(self):
        said = self.report("return None", "raise CannotTell(path)", kind="OSError")
        self.assertNotIn("handler", said)
        self.assertIn("reaches: judge", said)

    def test_a_new_none_is_said(self):
        self.assertIn("can answer None", self.report("return b''", "return None"))

    def test_a_call_that_brings_an_error_is_said(self):
        """W490: ``repair`` asked its pack folder through a listing that refuses."""
        shared = "class Gone(Exception):\n    pass\n\n\ndef listed(p):\n    raise Gone(p)\n\n\ndef plain(p):\n    return []\n\n\ndef present(p):\n    return {}(p)\n\n\ndef repair(p):\n    return present(p)\n"
        said = "\n".join(contract_diff.compare({"a.py": shared.format("plain")}, {"a.py": shared.format("listed")}))
        self.assertIn("present: now can raise Gone", said)
        self.assertIn("reaches: repair", said)

    def test_nothing_changed_is_nothing_said(self):
        self.assertEqual(self.report("return None", "return None"), "")


if __name__ == "__main__":
    unittest.main()
