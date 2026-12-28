"""A small part of the damage sweep (``tests/damage_sweep.py``, which harms every stored file and folder under every command).

Here: the sweep does find a command that passes what is lost and one that makes a deleted folder again, every accepted case still is one, and ``doctor`` sees the large files.
"""

from __future__ import annotations

import pathlib
import re
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import damage_sweep  # noqa: E402
import failure_sweep  # noqa: E402
from damage_sweep import CHECKS, Command, WRITES  # noqa: E402


def says_all_is_well(world) -> int:
    world.said = "[ ok ]"
    return 0


def writes_without_looking(world) -> int:
    client, rid = failure_sweep._client(world)
    client.upload_file(rid, "/store/blobs/aa", "x", b"x", replace=False)
    world.said = "stored"
    return 0


class TheDamageSweep(unittest.TestCase):
    def test_it_finds_a_check_that_passes_and_a_folder_made_again(self):
        with patch.dict(damage_sweep.STORE, {"blind": Command(CHECKS, says_all_is_well), "eager": Command(WRITES, writes_without_looking)}):
            count, found = damage_sweep.sweep("store", "blind", only=lambda harm, path: harm == "folder" and path == "/store/blobs")
            self.assertEqual(count, 1)
            self.assertRegex("\n".join(found), r"^store/blind folder /store/blobs: SILENT")
            _, found = damage_sweep.sweep("store", "eager", only=lambda harm, path: harm == "folder" and path == "/store/blobs")
            self.assertRegex("\n".join(found), r"^store/eager folder /store/blobs: REMADE")

    def test_a_put_and_a_check_after_each_deleted_folder(self):
        for name in ("put_stranger", "verify"):
            with self.subTest(name):
                count, found = damage_sweep.sweep("store", name, only=lambda harm, path: harm == "folder")
                self.assertGreater(count, 5)
                self.assertEqual(found, [])

    def test_an_accepted_case_names_a_command_and_says_why(self):
        for known, why in damage_sweep.KNOWN.items():
            with self.subTest(known):
                self.assertGreater(len(why), 30)
                kinds, _, rest = known.partition("/")
                names = re.match(r"\(?([\w|]+)\)?|\\w\+", rest)
                self.assertIsNotNone(names)
                for kind in kinds.strip("()").split("|"):
                    self.assertIn(kind, damage_sweep.KINDS)


class DoctorLooksForTheLargeFiles(unittest.TestCase):
    """``doctor`` called a backup healthy whose large files were all gone: it looked for the packfiles only (the damage sweep, 2026-12-28)."""

    @classmethod
    def setUpClass(cls):
        cls.world = damage_sweep.World()
        cls.addClassCleanup(cls.world.close)
        cls.world.stub.explicit_dirs = True
        damage_sweep._vault_build(cls.world)

    def _doctor(self) -> "tuple[int, str]":
        return damage_sweep.VAULT["doctor"].run(self.world), self.world.said

    def test_gone_or_empty_is_a_failure_that_names_one(self):
        code, said = self._doctor()
        self.assertEqual(code, 0, said)
        self.assertIn("every large file the log lists is there (names only", said)
        path = next(p for p in damage_sweep._files(self.world) if "/payload2/" in p)
        for harm, at, count in (("folder", "/sweep/payload2", 2), ("folder", path.rpartition("/")[0], 1), ("delete", path, 1), ("empty", path, 1)):
            with self.subTest(harm=harm, at=at):
                was = damage_sweep.do_harm(self.world, harm, at)
                code, said = self._doctor()
                self.assertNotEqual(code, 0)
                self.assertIn(f"[FAIL] {count} large file(s) that snapshots name are not on the server", said)
                self.assertRegex(said, r"for example payload2/[0-9a-f]{2}/[0-9a-f]{64}-")
                damage_sweep.undo_harm(self.world, harm, was)
        self.assertEqual(self._doctor()[0], 0)


if __name__ == "__main__":
    unittest.main()
