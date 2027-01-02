"""Names (git_remote_seafile/blob/names.py; BLOB_NAMES.md, round 23): the four forms of a name, markers and roots, where a stored name may be restored, and the safety checks of ``get``.
The rules of Windows and of POSIX are both tested on any host: ``flavor`` is a parameter and the marker reader is a dict."""

from __future__ import annotations

import os
import pathlib
import random
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _helpers import requires_non_ascii_names  # noqa: E402

from git_remote_seafile.blob import names  # noqa: E402
from git_remote_seafile.blob.names import NamesError  # noqa: E402

WIN_HOME = r"C:\Users\me"
POSIX_HOME = "/home/me"


def markers(table: "dict[str, str]"):
    """A marker reader over a dict of folder -> root name (a folder not in it has no marker)."""
    def read(folder) -> "str | None":
        name = table.get(str(folder))
        return None if name is None else names.marker_text(name)
    return read


def win(path: str, **kw) -> str:
    kw.setdefault("home", WIN_HOME)
    kw.setdefault("read_marker", markers({}))
    return names.name_of(path, flavor="windows", **kw)


def posix(path: str, **kw) -> str:
    kw.setdefault("home", POSIX_HOME)
    kw.setdefault("read_marker", markers({}))
    return names.name_of(path, flavor="posix", **kw)


class TheFourForms(unittest.TestCase):
    def test_a_file_in_home_has_the_same_name_on_every_os(self):                       # S1, S3
        self.assertEqual(win(r"C:\Users\me\docs\a.txt"), "docs/a.txt")
        self.assertEqual(posix("/home/me/docs/a.txt"), "docs/a.txt")
        self.assertEqual(names.name_of("/Users/me/docs/a.txt", flavor="posix", home="/Users/me", read_marker=markers({})), "docs/a.txt")

    def test_home_is_compared_the_way_the_volume_compares(self):
        self.assertEqual(win(r"c:\users\ME\Docs\a.txt"), "Docs/a.txt")                  # case-insensitive on Windows, the spelling of the rest kept
        self.assertEqual(posix("/home/ME/docs"), "+abs/home/ME/docs")                   # exact on POSIX: another folder

    def test_outside_home_is_abs_with_the_drive_lower_cased(self):                      # S2
        self.assertEqual(win(r"E:\work\x.bin"), "+abs/e/work/x.bin")
        self.assertEqual(posix("/srv/data/y"), "+abs/srv/data/y")
        self.assertEqual(win(r"\\NAS\Share\dir\f"), "+abs/unc/nas/share/dir/f")         # S10

    def test_wsl_reads_a_drvfs_mount_as_its_drive(self):                                # S5
        mounts = names.parse_wsl_mounts("C:\\134 /mnt/c 9p rw,aname=drvfs;path=C:\\ 0 0\nE: /mnt/e drvfs rw 0 0\n/dev/sda /mnt/data ext4 rw 0 0\n")
        self.assertEqual(mounts, {"/mnt/c": "c", "/mnt/e": "e"})
        self.assertEqual(posix("/mnt/e/work/x.bin", wsl_mounts=mounts), win(r"E:\work\x.bin"))
        self.assertEqual(posix("/mnt/data/x", wsl_mounts=mounts), "+abs/mnt/data/x")    # a plain Linux mount stays a Linux path

    def test_a_marker_makes_a_root_whatever_the_machine(self):                          # S4
        table = {r"E:\work": "work", "/srv/work": "work"}
        self.assertEqual(win(r"E:\work\photos\a.jpg", read_marker=markers(table)), "+work/photos/a.jpg")
        self.assertEqual(posix("/srv/work/photos/a.jpg", read_marker=markers(table)), "+work/photos/a.jpg")

    def test_the_root_folder_itself_and_the_nearest_marker(self):
        table = {r"E:\work": "work", r"E:\work\sub": "inner"}
        self.assertEqual(win(r"E:\work", read_marker=markers(table)), "+work")
        self.assertEqual(win(r"E:\work\sub\f.txt", read_marker=markers(table)), "+inner/f.txt")
        self.assertEqual(win(r"E:\work\other\f.txt", read_marker=markers(table)), "+work/other/f.txt")

    def test_a_marker_below_home_wins_over_the_bare_name(self):
        self.assertEqual(win(r"C:\Users\me\proj\src\a.c", read_marker=markers({r"C:\Users\me\proj": "proj"})), "+proj/src/a.c")

    def test_a_folder_directly_under_home_cannot_start_with_a_plus(self):
        with self.assertRaises(NamesError) as ctx:
            win(r"C:\Users\me\+notes\a.txt")
        self.assertIn("rename it", ctx.exception.hint)
        self.assertEqual(win(r"C:\Users\me\proj\+notes\a.txt"), "proj/+notes/a.txt")    # only the first component is read

    def test_names_are_nfc_and_must_be_storable(self):
        self.assertEqual(posix("/home/me/cafe\u0301.txt"), "caf\u00e9.txt")
        with self.assertRaises(NamesError):
            posix("/home/me/a\\b")                                                      # a backslash cannot be stored
        with self.assertRaises(NamesError):
            win("docs\\a.txt")                                                          # not absolute

    def test_a_path_with_no_drive_is_refused_on_windows(self):
        with self.assertRaises(NamesError):
            win("\\x\\y")


class TheMarker(unittest.TestCase):
    def test_hfs_ignorable_dot_and_startup_names_are_risky(self):
        from git_remote_seafile.blob import placement
        self.assertTrue(placement.risky("\u200c.bashrc"))
        self.assertTrue(placement.risky("a/\ufeff.ssh/authorized_keys"))
        self.assertTrue(placement.risky("bi\u200cn/tool"))
        self.assertFalse(placement.risky("docs/report.txt"))

    def test_a_marker_names_one_root_and_nothing_else(self):
        self.assertEqual(names.parse_marker(names.marker_text("work")), "work")
        for bad in ("", "root: work\n", f"{names.MARKER_HEAD}\n", f"{names.MARKER_HEAD}\nroot: a\nroot: b\n", f"{names.MARKER_HEAD}\nroot: abs\n",
                    f"{names.MARKER_HEAD}\nroot: a/b\n", f"{names.MARKER_HEAD}\nroot: ../x\n"):
            with self.assertRaises(NamesError, msg=bad):
                names.parse_marker(bad)

    def test_a_marker_carries_no_store_or_destination(self):
        text = f"{names.MARKER_HEAD}\nroot: work\nstore: other\nlibrary: x\ndestination: C:\\Windows\n"
        self.assertEqual(names.parse_marker(text), "work")
        self.assertEqual(win(r"E:\work\x", read_marker=lambda f: text if str(f) == r"E:\work" else None), "+work/x")

    def test_a_broken_marker_is_an_error_not_a_silent_new_name(self):
        with self.assertRaises(NamesError):
            win(r"E:\work\x", read_marker=lambda f: "garbage" if str(f) == r"E:\work" else None)


class TheRoots(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = pathlib.Path(self.tmp.name)
        self.reg = names.Roots(self.dir / "cfg" / "roots.json")

    def folder(self, name: str) -> str:
        p = self.dir / name
        p.mkdir()
        return str(p)

    def test_sfblob_root_writes_the_marker_and_records_the_folder(self):
        f = self.folder("work")
        names.make_root(f, "work", self.reg)
        self.assertEqual(names.parse_marker((pathlib.Path(f) / names.MARKER).read_text(encoding="utf-8")), "work")
        self.assertEqual(self.reg.load(), {"work": os.path.realpath(f)})
        self.assertEqual(names.name_of(os.path.realpath(f + "/photos/a.jpg"), flavor="windows" if os.name == "nt" else "posix", home=str(self.dir / "nohome")), "+work/photos/a.jpg")

    def test_the_same_root_again_is_fine_and_another_folder_with_the_name_is_refused_leaving_nothing(self):
        a, b = self.folder("a"), self.folder("b")
        names.make_root(a, "work", self.reg)
        names.make_root(a, "work", self.reg)
        with self.assertRaises(NamesError) as ctx:
            names.make_root(b, "work", self.reg)
        self.assertIn("sfblob root", ctx.exception.hint)
        self.assertFalse((pathlib.Path(b) / names.MARKER).exists(), "a refusal leaves no marker behind")

    def test_a_folder_that_already_has_another_root_is_refused(self):
        a = self.folder("a")
        names.make_root(a, "one", self.reg)
        with self.assertRaises(NamesError):
            names.make_root(a, "two", self.reg)

    def test_built_in_names_and_missing_folders_are_refused(self):
        a = self.folder("a")
        for bad in ("abs", "", "a b", "+x"):
            with self.assertRaises(NamesError, msg=bad):
                names.make_root(a, bad, self.reg)
        with self.assertRaises(NamesError):
            names.make_root(str(self.dir / "nope"), "ok", self.reg)

    def test_remove_and_a_missing_or_broken_list(self):
        a = self.folder("a")
        names.make_root(a, "work", self.reg)
        self.reg.remove("work")
        self.assertEqual(self.reg.load(), {})
        self.reg.path.write_text("not json", encoding="utf-8")
        with self.assertRaises(NamesError):          # read as empty, the next save dropped every root in it
            self.reg.load()


class TheRestoreRules(unittest.TestCase):
    def test_a_bare_name_restores_into_home_and_a_known_root_into_its_folder(self):
        self.assertEqual(str(names.own_place("docs/a.txt", flavor="posix", home="/home/me")), "/home/me/docs/a.txt")
        self.assertEqual(str(names.own_place("docs/a.txt", flavor="windows", home=WIN_HOME)), r"C:\Users\me\docs\a.txt")
        self.assertEqual(str(names.own_place("+work/photos/a.jpg", flavor="posix", home="/home/me", roots={"work": "/srv/work"})), "/srv/work/photos/a.jpg")

    def test_everything_else_needs_a_destination_from_the_person(self):                 # S7
        for name in ("+abs/e/work/x.bin", "+work/x"):
            self.assertIsNone(names.own_place(name, flavor="posix", home="/home/bob", roots={}), name)

    def test_a_dash_o_keeps_the_leaf_never_the_chain(self):
        rel = names.relative_to_leaf
        self.assertEqual(rel("+abs/e/work/photos/a.jpg", "+abs/e/work/photos"), ["photos", "a.jpg"])
        self.assertEqual(rel("+abs/e/work/x.bin", "+abs/e/work/x.bin"), ["x.bin"])
        self.assertEqual(rel("+abs/e/work/photos/a.jpg", "+abs/e/work/photos", contents=True), ["a.jpg"])
        self.assertEqual(rel("+work/photos/a.jpg", "+work"), ["photos", "a.jpg"], "a whole root goes straight into DIR: the place is never kept")
        self.assertEqual(rel("docs/a.txt", "docs"), ["docs", "a.txt"])
        self.assertEqual(rel("+abs/unc/nas/share/d/f", "+abs/unc/nas/share/d"), ["d", "f"])
        with self.assertRaises(NamesError):
            rel("docs/a.txt", "other")

    def test_a_windows_get_checks_every_component(self):                                # S9, S11
        for bad in ("d:", "a:b", "CON", "con.txt", "NUL.tar.gz", "x.", "x ", "a<b", 'a"b', "a|b", "a?b", "a*b", "a\\b", "..", ".", "", "\x01x", "x" * 256):
            self.assertIsNotNone(names.check_component(bad, "windows"), repr(bad))
        for good in ("a.txt", "COM", "console", "x.y", ".hidden", "caf\u00e9", "a b", "x" * 255):
            self.assertIsNone(names.check_component(good, "windows"), repr(good))

    def test_a_posix_get_allows_what_windows_does_not_and_still_refuses_the_dangerous(self):
        for good in ("a:b", "CON", "x.", "a<b"):
            self.assertIsNone(names.check_component(good, "posix"), repr(good))
        for bad in ("", ".", "..", "a\x00b", "a/b"):
            self.assertIsNotNone(names.check_component(bad, "posix"), repr(bad))

    def test_a_stored_d_colon_cannot_escape_the_destination(self):
        """Opus, round 23: ``PureWindowsPath(r'C:\\Users\\me\\restore') / 'd:' / 'windows' / 'x'`` is ``d:windows\\x``."""
        escaped = names.PureWindowsPath(r"C:\Users\me\restore") / "d:" / "windows" / "x"
        self.assertFalse(escaped.is_relative_to(r"C:\Users\me\restore"))                # the problem is real
        with self.assertRaises(NamesError):
            names.restore_path(["d:", "windows", "x"], r"C:\Users\me\restore", "windows")
        with self.assertRaises(NamesError):
            names.restore_path(["a:b"], r"C:\Users\me\restore", "windows")              # an alternate data stream
        with self.assertRaises(NamesError):
            names.restore_path(["..", "x"], "/home/me/r", "posix")
        self.assertEqual(str(names.restore_path(["photos", "a.jpg"], r"D:\back", "windows")), r"D:\back\photos\a.jpg")

    def test_a_link_that_leaves_the_destination_is_caught_at_write_time(self):
        with tempfile.TemporaryDirectory() as t:
            dest, other = pathlib.Path(t, "dest"), pathlib.Path(t, "other")
            dest.mkdir()
            other.mkdir()
            names.ensure_contained(str(dest), str(dest / "a" / "b"))
            try:
                os.symlink(other, dest / "link", target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks need privileges here")
            with self.assertRaises(NamesError):
                names.ensure_contained(str(dest), str(dest / "link" / "x"))


class TheForms(unittest.TestCase):
    """Property: no two paths give one name, and a name's form is told by its first component alone (BLOB_NAMES.md section 1)."""

    PARTS = ["docs", "work", "x", "photos", "+notes", "a b", "E", "e", "proj", "caf\u00e9", "sub"]

    def trees(self, flavor: str, rnd: random.Random):
        roots = ["E:\\work", "C:\\Users\\me\\proj", "D:\\data"] if flavor == "windows" else ["/srv/work", "/home/me/proj", "/data"]
        base = ["C:\\Users\\me", "E:\\work", "E:\\", "D:\\data", "D:\\"] if flavor == "windows" else ["/home/me", "/srv/work", "/srv", "/data", "/mnt/e"]
        sep = "\\" if flavor == "windows" else "/"
        out = set()
        for _ in range(400):
            parts = [rnd.choice(self.PARTS) for _ in range(rnd.randint(0, 3))]
            b = rnd.choice(base)
            out.add(b.rstrip(sep) + sep + sep.join(parts) if parts else b)
        return roots, sorted(out)

    def test_names_are_injective_and_forms_are_disjoint(self):
        for flavor, home, fn in (("windows", WIN_HOME, win), ("posix", POSIX_HOME, posix)):
            rnd = random.Random(23)
            roots, paths = self.trees(flavor, rnd)
            table = dict.fromkeys(roots, "work")
            table[roots[1]] = "proj"
            table[roots[2]] = "data"
            seen: "dict[str, str]" = {}
            for p in paths:
                try:
                    name = fn(p, read_marker=markers(table))
                except NamesError:
                    continue                                                           # a refused path has no name
                first = name.split("/")[0]
                in_form = first.startswith("+")
                if not in_form:
                    self.assertTrue(p.lower().startswith(home.lower()) and not any(p.lower().startswith(r.lower()) for r in roots), (flavor, p, name))
                key = name.casefold() if flavor == "windows" and not in_form else name
                if key in seen and seen[key].casefold() != p.casefold():
                    self.fail(f"two paths give one name: {seen[key]} and {p} -> {name} ({flavor})")
                seen[key] = p

    def test_a_home_name_never_starts_with_a_plus_and_every_other_form_does(self):
        for p, want_plus in ((r"C:\Users\me\a", False), (r"E:\w", True), (r"C:\Users\me\proj\a", True)):
            name = win(p, read_marker=markers({r"C:\Users\me\proj": "proj"}))
            self.assertEqual(name.startswith("+"), want_plus, name)

    def test_put_then_get_gives_the_file_back_to_the_same_place(self):                 # S1, S2, S12
        table = {"/srv/work": "work"}
        for path, roots, expect in (("/home/me/docs/a.txt", {}, "/home/me/docs/a.txt"), ("/srv/work/photos/a.jpg", {"work": "/srv/work"}, "/srv/work/photos/a.jpg")):
            name = posix(path, read_marker=markers(table))
            self.assertEqual(str(names.own_place(name, flavor="posix", home=POSIX_HOME, roots=roots)), expect)
        # outside home and without a root the person types the path: the destination is the path itself, and the name only picked what was stored
        self.assertIsNone(names.own_place(posix("/srv/data/y"), flavor="posix", home=POSIX_HOME))



class TheRound24Edges(unittest.TestCase):
    """Gemini, round 24 (N1 to N6)."""

    def test_extended_length_windows_paths_are_the_same_path(self):                                   # N1
        self.assertEqual(win("\\\\?\\C:\\Users\\me\\docs\\a.txt"), "docs/a.txt")
        self.assertEqual(win("\\\\?\\E:\\work\\x.bin"), "+abs/e/work/x.bin")
        self.assertEqual(win("\\\\?\\UNC\\nas\\share\\dir\\f"), "+abs/unc/nas/share/dir/f")
        self.assertEqual(win("\\\\?\\E:\\work\\x", read_marker=markers({"E:\\work": "work"})), "+work/x")

    def test_a_marker_that_is_a_folder_or_not_utf8_is_an_error_never_no_marker(self):                 # N2
        with tempfile.TemporaryDirectory() as t:
            d = pathlib.Path(t)
            (d / names.MARKER).mkdir()
            with self.assertRaises(NamesError) as ctx:
                names.default_reader(d)
            self.assertIn("is a folder where a root marker file belongs", str(ctx.exception))
            with self.assertRaises(NamesError):
                names.write_marker(str(d), "work")
            e = d / "enc"
            e.mkdir()
            (e / names.MARKER).write_bytes("# sfblob root v1\nroot: work\n".encode("utf-16"))
            with self.assertRaises(NamesError) as ctx:
                names.default_reader(e)
            self.assertIn("not a UTF-8 text file", str(ctx.exception))
            self.assertIsNone(names.default_reader(d / "nothing-here"))
            f = d / "file.txt"
            f.write_text("x")
            self.assertIsNone(names.default_reader(f), "a file has no marker inside it")

    def test_wsl2_drvfs_lines_and_whole_drives_only(self):                                              # N3
        mounts = names.parse_wsl_mounts("drvfs /mnt/c 9p rw,aname=drvfs;path=C:\\134;uid=1000 0 0\n"
                                        "C:\\134Users\\134me\\134work /mnt/work 9p rw,aname=drvfs 0 0\n"
                                        "drvfs /mnt/sub 9p rw,aname=drvfs;path=C:\\134Users 0 0\n"
                                        "E: /mnt/e drvfs rw 0 0\n")
        self.assertEqual(mounts, {"/mnt/c": "c", "/mnt/e": "e"})
        self.assertEqual(posix("/mnt/work/a.txt", wsl_mounts=mounts), "+abs/mnt/work/a.txt", "a subpath mount is not a drive")

    def test_device_names_with_a_space_and_names_longer_than_the_limits(self):                           # N4
        self.assertIsNotNone(names.check_component("CON .txt", "windows"))
        self.assertIsNotNone(names.check_component("com\u00b9", "windows"))
        self.assertIsNotNone(names.check_component("\u4e2d" * 100, "posix"), "300 UTF-8 bytes")
        self.assertIsNone(names.check_component("\u4e2d" * 100, "windows"), "100 UTF-16 units")
        self.assertIsNotNone(names.check_component("x" * 256, "windows"))

    def test_a_refused_root_leaves_the_registry_as_it_was_and_a_deleted_folder_frees_its_name(self):    # N6
        with tempfile.TemporaryDirectory() as t:
            d = pathlib.Path(t)
            reg = names.Roots(d / "cfg" / "roots.json")
            a, b = d / "a", d / "b"
            a.mkdir()
            b.mkdir()
            names.make_root(str(a), "one", reg)
            with self.assertRaises(NamesError):
                names.make_root(str(a), "two", reg)
            self.assertEqual(sorted(reg.load()), ["one"], "the refused name was never recorded")
            import shutil
            shutil.rmtree(a)
            names.make_root(str(b), "one", reg)                                                          # the old folder is gone: the name is free
            self.assertEqual(reg.load()["one"], os.path.realpath(b))


class TheRound25Edges(unittest.TestCase):
    """Gemini and DeepSeek, round 25 (N2, N3)."""

    def test_the_extended_unc_prefix_is_found_in_any_case(self):
        self.assertEqual(win("\\\\?\\unc\\nas\\share\\dir\\f"), "+abs/unc/nas/share/dir/f")

    def test_a_file_at_the_top_of_a_posix_root_keeps_its_leaf_for_get_dash_o(self):
        name = posix("/foo.txt")
        self.assertEqual(name, "+abs/foo.txt")
        self.assertEqual(names.relative_to_leaf(name, name), ["foo.txt"])
        self.assertEqual(names.anchor_length(["+abs", "foo.txt"]), 1)

    def test_a_posix_top_level_folder_that_a_windows_drive_would_share_a_name_with_is_refused(self):
        for bad in ("/e/work/x", "/unc/h/s/x"):
            with self.assertRaises(NamesError) as ctx:
                posix(bad)
            self.assertIn("sfblob root NAME FOLDER", ctx.exception.hint)
        self.assertEqual(posix("/srv/data/y"), "+abs/srv/data/y")
        self.assertEqual(posix("/mnt/e/work/x", wsl_mounts={"/mnt/e": "e"}), "+abs/e/work/x", "a WSL drive mount is meant to read as its drive")


if __name__ == "__main__":
    unittest.main()


class TheRound27Edges(unittest.TestCase):
    @requires_non_ascii_names
    def test_a_posix_file_called_like_a_drive_is_refused_and_a_non_ascii_folder_is_not(self):
        """Round 27 (Gemini C3): ``/e`` (a file) shared its stored name ``+abs/e`` with the drive E: and was accepted; ``/é/a.txt`` was refused as if it were a drive."""
        for bad in ("/e", "/e/a.txt", "/unc", "/unc/h/s/a"):
            with self.assertRaises(NamesError, msg=bad):
                names.name_of(bad, flavor="posix", home="/home/x")
        self.assertEqual(names.name_of("/é/a.txt", flavor="posix", home="/home/x"), "+abs/é/a.txt")
