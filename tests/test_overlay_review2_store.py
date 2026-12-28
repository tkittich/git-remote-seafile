"""What the second release review found in the file store besides the delete (W593 to W596): bytes nothing would ever free, a sweep that never got past one folder, a local file
replaced by another place's, and two names Windows keeps apart."""

from __future__ import annotations

import hashlib
import io
import os
import subprocess
import unittest
from unittest.mock import patch

from git_remote_seafile.blob import freshness, names, overlay as ov, overlay_cli, overlay_gc as gc, overlay_hk as hk, overlay_put as op

from _helpers import requires_non_ascii_names
from test_overlay_cli import ADDRESS, _Cli
from test_overlay_gc3a import _Auto


class TheRecordOfAPutThatDied(_Auto):
    """W593: it is the only thing that names the uploaded object, and it went while the object was a tombstone."""

    def _a_run_killed_after_its_rename(self) -> str:
        keep = self.work / "keep.txt"
        keep.write_bytes(b"visible")
        self.writer.put([op.FileSpec("keep.txt", keep, 1)])
        data = b"x" * 5000
        h = hashlib.sha256(data).hexdigest()
        self.stub.files[self.rid][self.blob(h)] = data
        self.stub.birth[(self.rid, self.blob(h))] = self.stub.clock or 1000
        self.writer.write_pending(50, [h], 100)
        self.stub.clock += 100 + ov.DRIFT + 10
        with patch.object(gc, "_settle", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.hk.free()
        self.assertTrue(self.names_in(h)[0].startswith(h + ".gc-"), "setup: a tombstone of a dead run")
        self.stub.clock += hk.GRACE + 100
        return h

    def _until_done(self, h: str) -> None:
        for _ in range(4):
            self.stub.clock += hk.GRACE + 100
            self.hk.free()
        self.assertEqual(self.names_in(h), [], "bytes no record names are bytes no run will ever free")
        self.assertEqual([k for k in self.stub.files[self.rid] if "/pending/" in k], [])

    def test_stays_while_the_next_run_gives_the_object_back(self):
        h = self._a_run_killed_after_its_rename()
        with patch.object(gc, "_read_through", side_effect=freshness.NotFresh("another machine wrote")):
            self.hk.free()
        self._until_done(h)

    def test_goes_once_the_object_is_freed(self):
        self._until_done(self._a_run_killed_after_its_rename())

    def test_stays_when_the_folder_cannot_be_listed(self):
        h = self._a_run_killed_after_its_rename()
        out = gc.Outcome()
        with patch.object(gc, "_sweep_listing", return_value=(None, True)):
            gc._delete_expired_pending(self.hk, self.writer.read_store(), out, int(self.stub.clock), set(), set(), lambda: False)
        self.assertEqual(out.pending_deleted, [], h)


class TheSweepOfNumberedCopies(_Cli):
    def test_gets_past_a_folder_that_takes_all_its_time(self):
        """W594: every run began at the first folder, read one damaged object until its time was up, and said that nothing was due."""
        self.stub.faults["keep_days"] = -1
        self.ok("init", ADDRESS)
        data = {hashlib.sha256(b"object %d" % i).hexdigest(): b"object %d" % i for i in range(12)}
        for i, body in enumerate(data.values()):
            self.write(f"d/{i}", body)
        self.ok("put", "d")
        files = self.stub.files[self.rid]
        bad, late = min(data), max(data)

        def at(h: str) -> str:
            return f"{self.store.root}/blobs/{h[:2]}/{h}"
        files[at(bad)] = b"damaged!"
        files[at(bad) + " (1)"] = data[bad]
        files[at(late) + " (1)"] = data[late]
        real = gc._is_the_object

        def slow(hk_, path, sha):
            self.stub.clock += 50
            return real(hk_, path, sha)
        with patch.object(gc, "_is_the_object", slow):
            for _ in range(40):          # each run begins at a folder of its own
                self.sf("free")
                self.stub.clock += 86400
                if not [k for k in files if k.startswith(at(late)) and k != at(late)]:
                    break
        self.assertEqual([k for k in files if k.startswith(at(late)) and k != at(late)], [], "the plain duplicate in the last folder is freed")
        self.assertTrue(any(files[k] == data[bad] for k in files if k.startswith(at(bad))), "the only whole copy of the damaged object stays")

    def test_gets_past_one_that_holds_the_only_copy_to_one_a_stopped_run_left(self):
        """Folders with a numbered copy always came before those with a set-aside one: the first damaged copy kept the others from ever being decided."""
        self.stub.faults["keep_days"] = -1
        self.ok("init", ADDRESS)
        for i in range(4):
            self.write(f"d/{i}", b"object %d" % i)
        self.ok("put", "d")
        files = self.stub.files[self.rid]
        bad, late = (min(k for k in files if "/blobs/" in k), max(k for k in files if "/blobs/" in k))
        files[bad + " (1)"] = b"damaged!"
        del files[bad]
        left = f"{late}.dup-{'0' * 16}-1"
        files[left] = files[late]
        self.stub.touch(self.rid, bad, left)
        real = gc._is_the_object

        def slow(hk_, path, sha):
            self.stub.clock += 50
            return real(hk_, path, sha)
        with patch.object(gc, "_is_the_object", slow):
            for _ in range(40):
                self.sf("free")
                self.stub.clock += 86400
                if left not in files:
                    break
        self.assertNotIn(left, files)
        self.assertIn(bad + " (1)", files)

    def test_that_left_a_large_copy_does_not_say_its_time_ended(self):
        self.stub.faults["keep_days"] = -1
        self.ok("init", ADDRESS)
        self.write("a.txt", b"one object")
        self.ok("put", "a.txt")
        files = self.stub.files[self.rid]
        only = next(k for k in files if "/blobs/" in k)
        files[only + " (1)"] = files.pop(only)
        self.stub.touch(self.rid, only)
        with patch.object(gc, "COPY_READ_LIMIT", 3):
            out = "".join(map(str, self.sf("free")))
        self.assertIn("is too large to check here", out)
        self.assertNotIn("time ended", out)

    def test_that_ran_out_of_time_says_how_far_it_came(self):
        self.stub.faults["keep_days"] = -1
        self.ok("init", ADDRESS)
        for i in range(12):
            self.write(f"d/{i}", b"object %d" % i)
        self.ok("put", "d")
        files = self.stub.files[self.rid]
        copies = [k + " (1)" for k in files if "/blobs/" in k]
        files.update({k: files[k[:-4]] for k in copies})
        real = gc._witnessed_root

        def slow(hk_, run):
            self.stub.clock += 50
            return real(hk_, run)
        with patch.object(gc, "_witnessed_root", slow):
            out = "".join(map(str, self.sf("free")))
        self.assertRegex(out, r"this run's time ended at folder 1 of \d+")
        self.assertTrue([k for k in copies if k in files], "setup: some are left")
        for _ in range(3):
            self.sf("free")
            self.stub.clock += 86400
        self.assertEqual([k for k in copies if k in files], [])


class AWordThatIsAnotherFileHere(_Cli):
    """W595, the siblings of W580."""

    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        self.write("x.txt", b"home's x")
        self.write("d/in.txt", b"home's d")
        self.ok("put", "x.txt", "d")
        self.mine = self.elsewhere / "x.txt"
        self.mine.write_bytes(b"never stored")
        self.cwd = str(self.elsewhere)

    def test_is_not_replaced_by_get_into_this_folder(self):
        for output in (".", str(self.elsewhere), "x.txt", "./"):
            with self.subTest(output=output):
                code, out, err = self.sf("get", "x.txt", "-o", output, "--overwrite")
                self.assertNotEqual(code, 0, out + err)
                self.assertIn("nothing was changed", out + err)
                self.assertEqual(self.mine.read_bytes(), b"never stored")

    def test_a_folder_of_that_name_is_not_written_into(self):
        (self.elsewhere / "d").mkdir()
        (self.elsewhere / "d/in.txt").write_bytes(b"never stored either")
        self.assertNotEqual(self.sf("get", "d", "-o", ".", "--overwrite")[0], 0)
        self.assertEqual((self.elsewhere / "d/in.txt").read_bytes(), b"never stored either")

    def test_goes_to_another_folder_as_asked(self):
        (self.elsewhere / "sub").mkdir()
        self.ok("get", "x.txt", "-o", "sub", "--overwrite")
        self.assertEqual((self.elsewhere / "sub/x.txt").read_bytes(), b"home's x")
        self.assertEqual(self.mine.read_bytes(), b"never stored")

    def _bytes(self, *argv: str) -> "tuple[int, bytes, str]":
        raw, err = io.BytesIO(), io.StringIO()
        out = io.TextIOWrapper(raw, encoding="utf-8")
        code = overlay_cli.run(list(argv), self.machine, out, err)
        out.flush()
        return code, raw.getvalue(), err.getvalue()

    def test_cat_says_which_file_it_shows(self):
        for argv in (("cat", "x.txt"), ("get", "x.txt", "-o", "-")):
            code, body, err = self._bytes(*argv)
            self.assertEqual((code, body), (0, b"home's x"))
            self.assertIn("this is the stored file x.txt", err)
        self.mine.unlink()
        self.assertEqual(self._bytes("cat", "x.txt"), (0, b"home's x", ""), "no other file here: nothing to say")


class NamesWindowsKeepsApart(_Cli):
    PAIR = ("STRA\u1e9eE.txt", "stra\u00dfe.txt")          # the capital sharp s: Unicode has its lower case, Windows' table has not

    @unittest.skipUnless(os.name == "nt", "asks Windows")
    @requires_non_ascii_names
    def test_are_two_files_to_put_and_to_get(self):
        """W596."""
        self.ok("init", ADDRESS)
        for n in self.PAIR:
            self.write(f"d/{n}", n.encode())
        self.assertEqual(len(os.listdir(self.home / "d")), 2, "setup: the volume keeps both")
        self.ok("put", "d")
        self.ok("get", "d", "-o", str(self.elsewhere))
        self.assertEqual({(self.elsewhere / "d" / n).read_bytes() for n in self.PAIR}, {n.encode() for n in self.PAIR})

    @unittest.skipUnless(os.name == "nt", "asks Windows")
    @requires_non_ascii_names
    def test_are_two_files_when_each_is_named(self):
        """``os.path.normcase`` makes these two one, and the second was not stored and not mentioned."""
        pair = ("\U00010400.txt", "\U00010428.txt")
        self.ok("init", ADDRESS)
        for n in pair:
            self.write(n, n.encode())
        self.assertEqual({n for n in os.listdir(self.home) if n in pair}, set(pair), "setup: the volume keeps both")
        self.ok("put", *pair)
        self.assertLessEqual(set(pair), set(self.writer.read_store().view()))
        self.assertFalse(names.one_path(*pair))
        self.assertTrue(names.one_path("C:\\A\\b", "c:\\a\\B"))

    @unittest.skipUnless(os.name == "nt", "asks Windows")
    def test_are_two_files_in_a_folder_that_keeps_capitals_apart(self):
        """The second was not stored and not mentioned."""
        self.ok("init", ADDRESS)
        folder = self.home / "cs"
        folder.mkdir()
        if subprocess.run(["fsutil", "file", "setCaseSensitiveInfo", str(folder), "enable"], capture_output=True, check=False).returncode:
            self.skipTest("this volume or account cannot")
        self.write("cs/a.txt", b"lower")
        self.write("cs/A.txt", b"upper")
        code, out, err = self.sf("put", "cs/a.txt", "cs/A.txt")
        self.assertEqual(code, 1, out + err)
        self.assertIn("would have one stored name", out + err)
        self.assertEqual(self.writer.read_store().view(), {})
        self.ok("put", "cs/a.txt", "CS/a.txt")
        (folder / "A.txt").unlink()
        os.link(folder / "a.txt", folder / "A.txt")
        self.assertFalse(names.one_path(str(folder / "a.txt"), str(folder / "A.txt")), "two names, whatever they hold")

    @unittest.skipUnless(os.name == "nt", "asks Windows")
    def test_is_asked_of_windows_and_only_a_plain_yes_or_no_counts(self):
        self.assertFalse(names.one_on_windows(*self.PAIR))
        self.assertTrue(names.one_on_windows("d/A.txt", "D/a.TXT"))
        self.assertTrue(names.one_on_windows("caf\u00e9", "CAFE\u0301"), "composed or not is one name")
        self.assertFalse(names.one_on_windows("a", "b"))


if __name__ == "__main__":
    unittest.main()
