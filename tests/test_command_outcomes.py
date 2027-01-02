"""What each command says and exits with, for each way a run can end (the golden table before the one-report refactor).

Every scenario runs the real command against the stub server and compares its exit code, standard output and standard error
with ``tests/golden/command_outcomes.json``.  The table was written on the code *before* the refactor
(``DESIGN_COMMAND_REPORT.md`` step 0) and is the proof that moving a command onto the report changed nothing: a difference is
either a bug or a deliberate change, and a deliberate change is a row of ``CHANGES`` below with its reason, never a silent
rewrite of the file.

Rewrite the table (and read the diff) with ``GRS_GOLDEN_WRITE=1``.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import format1  # noqa: E402
from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git, run_helper  # noqa: E402

from git_remote_seafile import repolog, upgrade2  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
GOLDEN = pathlib.Path(__file__).resolve().parent / "golden" / "command_outcomes.json"
REPO = "/rep"
URL = f"seafile://testlib{REPO}"

#: scenario name -> why its table row was changed on purpose by the refactor.  Empty means the refactor changed nothing.
CHANGES: "dict[str, str]" = {}

_MASKS = (
    (re.compile(r"[0-9a-f]{12,}"), "<hex>"),
    (re.compile(r"\b\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:?\d\d)?"), "<time>"),
    (re.compile(r"\b\d+(\.\d+)? ?(seconds|s)\b"), "<n>s"),
    (re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:(?:\\|/(?!/))[^\s'\"]*|(?<![A-Za-z0-9:])/(?:tmp|var|home|private)/[^\s'\"]*"), "<path>"),
    (re.compile(r"\(\d+(\.\d+)? [KMG]?i?B\)"), "(<size>)"),
    # The stub's http.server page differs between Python versions, and the 200-character cut can fall before or
    # after the ")" in its message: mask the whole page, up to the advice that follows it.
    (re.compile(r"(HTTP \d+) <!DOCTYPE[^\n]*?(?=\); set it in)"), r"\1 <error page>"),
    (re.compile(r"pack-[0-9a-f]{6,}"), "pack-<hex>"),
    (re.compile(r"\b\d[\d,]* bytes\b"), "<n> bytes"),
    (re.compile(r"(retired|replaced)-\d+-[0-9a-f]{6,}"), r"\1-<n>-<hex>"),
    (re.compile(r"127\.0\.0\.1:\d+"), "<stub>"),
    (re.compile(r"^Environment: git-remote-seafile [^\n]+", re.MULTILINE), "Environment: <env>"),
)


def _machine_names() -> "list[str]":
    import getpass
    import socket
    found = {socket.gethostname(), socket.gethostname().split(".")[0]}
    try:
        found.add(getpass.getuser())
    except Exception:
        pass
    return sorted((n for n in found if len(n) >= 3), key=len, reverse=True)


def normalise(text: str) -> str:
    text = text.replace("\r\n", "\n")
    for name in _machine_names():
        text = text.replace(name, "<machine>")
    text = re.sub(r"(?<![\d.])0\.\d+\.\d+(rc\d+)?\b", "<version>", text)
    for pattern, shown in _MASKS:
        text = pattern.sub(shown, text)
    return text


_LAUNCHER = """\
import json, os, sys
sys.path.insert(0, {root!r})
trace = []


class Tap:
    def __init__(self, name, real):
        self.name, self.real = name, real

    def write(self, text):
        trace.append((self.name, text))
        return self.real.write(text)

    def __getattr__(self, attr):
        return getattr(self.real, attr)


sys.stdout, sys.stderr = Tap("o", sys.stdout), Tap("e", sys.stderr)
from git_remote_seafile.cli import main
code = 0
try:
    code = main()
except SystemExit as stop:
    code = stop.code
finally:
    sys.stdout, sys.stderr = sys.stdout.real, sys.stderr.real
    with open(os.environ["GRS_TRACE"], "w", encoding="utf-8") as out:
        json.dump(trace, out)
sys.exit(code)
"""


def interleaving(trace: "list[list[str]]") -> str:
    """Which stream each line went to, in order, as runs: ``o3e1o2`` is three stdout lines, one stderr line, two stdout lines.

    Read from the program's own writes, so it is the order the code asked for (a flushed ``say`` and an unflushed ``print`` look
    the same here; the report's flush rule has a test of its own).
    """
    runs: "list[list]" = []
    partial = {"o": "", "e": ""}
    for stream, text in trace:
        partial[stream] += normalise(text).replace("\r\n", "\n")
        while "\n" in partial[stream]:
            partial[stream] = partial[stream].split("\n", 1)[1]
            if runs and runs[-1][0] == stream:
                runs[-1][1] += 1
            else:
                runs.append([stream, 1])
    for stream, rest in partial.items():
        if rest:
            runs.append([stream, 1])
    return "".join(f"{stream}{n}" for stream, n in runs)


def _table() -> "dict[str, dict]":
    return json.loads(GOLDEN.read_text(encoding="utf-8")) if GOLDEN.exists() else {}


_WRITTEN: "dict[str, dict]" = {}


class Outcomes(unittest.TestCase):
    maxDiff = None          # a table that differs on another platform shows the whole difference in CI's log

    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls._tmp = tempfile.TemporaryDirectory(prefix="grs-outcomes-")
        cls.work = pathlib.Path(cls._tmp.name)
        cls.env = make_helper_env(cls.work / "bin", cls.stub.base_url, REPO_ROOT)

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()
        cls._tmp.cleanup()
        if os.environ.get("GRS_GOLDEN_WRITE") == "1" and _WRITTEN:
            GOLDEN.parent.mkdir(exist_ok=True)
            merged = {**_table(), **_WRITTEN}
            GOLDEN.write_text(json.dumps(merged, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")

    def setUp(self):
        self.stub.reset()
        self.client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        self.rid = self.client.get_repo_id("testlib")
        self.files = self.stub.files.setdefault(self.rid, {})
        self.tag = self.id().rsplit(".", 1)[-1]
        self.src = init_repo(self.work / f"src-{self.tag}", self.env)

    # -- helpers ----------------------------------------------------------------------

    def lfs_switched_on(self) -> None:
        """What ``git lfs install`` writes, in this repository: the record must not depend on what the machine's own configuration holds."""
        for name, value in (("process", "git-lfs filter-process"), ("clean", "git-lfs clean -- %f"), ("smudge", "git-lfs smudge -- %f")):
            run_git(["config", f"filter.lfs.{name}", value], self.src, self.env)

    def make_format_2(self) -> None:
        commit_file(self.src, "a.txt", "one\n", "first", self.env)
        run_git(["remote", "add", "origin", URL], self.src, self.env)
        format1.push(self.client, self.rid, REPO, self.src, self.env, ["refs/heads/main"])
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        format1.push(self.client, self.rid, REPO, self.src, self.env, ["refs/heads/main"])
        upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None)

    def make_format_1(self) -> None:
        commit_file(self.src, "a.txt", "one\n", "first", self.env)
        run_git(["remote", "add", "origin", URL], self.src, self.env)
        format1.push(self.client, self.rid, REPO, self.src, self.env, ["refs/heads/main"])

    def head(self):
        found = repolog.read_head(self.client, self.rid, REPO)
        assert found is not None
        return found

    def lose_the_newest_pack(self) -> str:
        pack = self.head().state.packs[-1].name
        del self.files[f"{REPO}/objects/pack2/{pack}"]
        return pack

    def merge_and_lose_retired_lists(self) -> None:
        from git_remote_seafile import gc2
        gc2.merge_small(self.client, self.rid, REPO, gc2.Report(), threshold=1, freeze_bytes=10**12, max_pack_bytes=None, say=lambda t: None)
        for item in self.head().state.retired:
            del self.files[f"{REPO}/lists2/{item.name}"]
        self.stub.dirs.setdefault(self.rid, set()).add(f"{REPO}/lists2")          # as Seafile: a folder stays when its last file goes

    def run_command(self, *args: str, cwd: "pathlib.Path | None" = None) -> None:
        """Run ``git-remote-seafile *args`` and compare (or record) its code, stdout and stderr under this test's name."""
        launcher = self.work / "_grs_traced.py"
        launcher.write_text(_LAUNCHER.format(root=str(REPO_ROOT)), encoding="utf-8")
        trace_file = self.work / f"trace-{self.tag}.json"
        env = dict(self.env, GRS_TRACE=str(trace_file))
        done = subprocess.run([sys.executable, str(launcher), *args], cwd=str(cwd or self.src), env=env, capture_output=True, text=True,
                              input="", encoding="utf-8", errors="replace", timeout=120)          # a pipe, never a terminal: a script's stdin
        seen = {"args": normalise(" ".join("<url>" if a == URL else a for a in args)), "rc": done.returncode,
                "stdout": normalise(done.stdout), "stderr": normalise(done.stderr),
                "order": interleaving(json.loads(trace_file.read_text(encoding="utf-8")))}
        if os.environ.get("GRS_GOLDEN_WRITE") == "1":
            _WRITTEN[self.tag] = seen
            return
        table = _table()
        self.assertIn(self.tag, table, "no golden row: write the table with GRS_GOLDEN_WRITE=1 and read the diff")
        want = table[self.tag]
        why = CHANGES.get(self.tag)
        if why:
            self.assertNotEqual(seen, want, f"{self.tag} is listed in CHANGES ({why}) but did not change: remove the row")
            return
        self.assertEqual(seen, want)

    # -- upgrade ------------------------------------------------------------------------

    def test_upgrade_of_an_old_format_repository(self):
        self.make_format_1()
        self.run_command("upgrade", URL, "--yes")

    def test_upgrade_dry_run_of_an_old_format_repository(self):
        self.make_format_1()
        self.run_command("upgrade", URL, "--dry-run")

    def test_upgrade_of_a_repository_already_in_format_2(self):
        self.make_format_2()
        self.run_command("upgrade", URL, "--yes")

    def test_upgrade_without_yes_and_no_terminal(self):
        self.make_format_1()
        self.run_command("upgrade", URL)

    def test_upgrade_of_a_folder_that_is_not_there(self):
        self.run_command("upgrade", "seafile://testlib/emtpy", "--yes")

    def test_upgrade_with_packfiles_and_no_branch(self):
        self.make_format_1()
        for name in [n for n in self.files if n.startswith(f"{REPO}/refs/")]:
            del self.files[name]
        self.run_command("upgrade", URL, "--yes")

    def test_upgrade_with_no_url(self):
        self.run_command("upgrade")

    def test_upgrade_all_dry_run(self):
        self.make_format_1()
        self.run_command("upgrade", "seafile://testlib", "--all", "--dry-run")

    def test_upgrade_all(self):
        self.make_format_1()
        self.run_command("upgrade", "seafile://testlib", "--all", "--yes")

    def test_upgrade_all_with_a_repository_it_cannot_judge(self):
        from git_remote_seafile import fence2
        self.make_format_1()
        self.files[f"{REPO}/{fence2.TICKET_FOLDER}/oldclient.json"] = b"not a ticket"
        self.run_command("upgrade", "seafile://testlib", "--all", "--yes")

    # -- doctor -------------------------------------------------------------------------

    def test_doctor_of_a_healthy_repository(self):
        self.make_format_2()
        self.run_command("doctor", URL)

    def test_doctor_of_an_old_format_repository(self):
        self.make_format_1()
        self.run_command("doctor", URL)

    def test_doctor_with_a_pack_gone(self):
        self.make_format_2()
        self.lose_the_newest_pack()
        self.run_command("doctor", URL)

    def test_doctor_with_no_url(self):
        self.run_command("doctor")

    def test_doctor_with_a_conflict_copy(self):
        self.make_format_2()
        self.files[f"{REPO}/refs/heads/main (1)"] = b"x"
        self.run_command("doctor", URL)

    def test_doctor_accept_rollback_of_a_repository_that_did_not_roll_back(self):
        self.make_format_2()
        self.run_command("doctor", URL, "--accept-rollback")

    def test_upgrade_all_without_yes_and_no_terminal(self):
        self.make_format_1()
        self.run_command("upgrade", "seafile://testlib", "--all")

    def test_lfs_setup_with_two_seafile_remotes(self):
        run_git(["remote", "add", "one", URL], self.src, self.env)
        run_git(["remote", "add", "two", "seafile://testlib/other"], self.src, self.env)
        self.run_command("lfs-setup")

    def test_doctor_of_a_library_that_is_not_there(self):
        self.run_command("doctor", "seafile://no-such-library/rep")

    def test_doctor_of_nothing(self):
        self.run_command("doctor", "seafile://testlib/nothing-here")

    def test_doctor_with_a_bad_history_number(self):
        self.run_command("doctor", URL, "--set-history", "x")

    def test_doctor_with_a_history_the_server_refuses(self):
        self.make_format_2()
        self.run_command("doctor", URL, "--set-history", "30")

    def test_doctor_accept_rollback_with_no_url(self):
        self.run_command("doctor", "--accept-rollback")

    def test_doctor_accept_rollback_beside_another_action(self):
        self.run_command("doctor", URL, "--accept-rollback", "--create-library")

    # -- the small commands ---------------------------------------------------------------

    def test_version(self):
        self.run_command("version")

    def test_a_mistyped_command(self):
        self.run_command("chck-auth")

    def test_set_head_with_no_branch(self):
        self.run_command("set-head", URL)

    def test_set_head_to_a_branch_that_exists(self):
        self.make_format_2()
        self.run_command("set-head", URL, "main")

    def test_set_head_to_a_branch_that_is_not_there(self):
        self.make_format_2()
        self.run_command("set-head", URL, "nope")

    def test_login_with_no_terminal(self):
        self.run_command("login")

    def test_login_with_a_store_it_does_not_know(self):
        self.run_command("login", "--store", "nowhere")

    def test_login_with_two_servers(self):
        self.run_command("login", "http://a.example", "http://b.example")

    def test_login_with_a_user_and_no_name(self):
        self.run_command("login", "--user")

    @unittest.skipUnless(shutil.which("git-lfs"), "no git-lfs on this machine: the command adds a line saying so")
    def test_lfs_setup_twice_has_nothing_to_change(self):
        self.make_format_2()
        self.lfs_switched_on()
        run_helper(["lfs-setup", URL], self.src, self.env)
        self.run_command("lfs-setup", URL)

    def test_lfs_setup_outside_a_repository(self):
        outside = self.work / f"outside-{self.tag}"
        outside.mkdir()
        self.run_command("lfs-setup", URL, cwd=outside)

    def test_lfs_setup_with_a_url_that_is_not_seafile(self):
        self.run_command("lfs-setup", "https://example.org/x")

    def test_lfs_setup_in_a_repository_with_no_seafile_remote(self):
        self.run_command("lfs-setup")

    def test_lfs_setup_with_a_double_quote_in_the_url(self):
        self.run_command("lfs-setup", 'seafile://testlib/a"b')

    def test_lfs_setup_with_an_option_it_does_not_take(self):
        self.run_command("lfs-setup", "--all-remotes")

    def test_desktop_url_of_a_folder_no_library_holds(self):
        self.run_command("desktop-url", str(self.work))

    def test_desktop_url_with_no_path(self):
        self.run_command("desktop-url")

    @unittest.skipUnless(shutil.which("git-lfs"), "no git-lfs on this machine: the command adds a line saying so")
    def test_lfs_setup_in_a_repository(self):
        self.make_format_2()
        self.lfs_switched_on()
        self.run_command("lfs-setup", URL)

    def test_lfs_transfer_with_a_url_split_in_two(self):
        self.run_command("lfs-transfer", "seafile://testlib/a", "b")

    def test_lfs_transfer_with_no_url(self):
        self.run_command("lfs-transfer")

    # -- gc -----------------------------------------------------------------------------

    def test_gc_of_a_healthy_repository(self):
        self.make_format_2()
        self.run_command("gc", URL)

    def test_gc_full_of_a_healthy_repository(self):
        self.make_format_2()
        self.run_command("gc", URL, "--full")

    def test_gc_with_a_pack_gone(self):
        self.make_format_2()
        self.lose_the_newest_pack()
        self.run_command("gc", URL)

    def test_gc_with_a_retired_list_gone(self):
        self.make_format_2()
        self.merge_and_lose_retired_lists()
        self.run_command("gc", URL)

    def test_gc_of_an_old_format_repository(self):
        self.make_format_1()
        self.run_command("gc", URL)

    def test_gc_of_nothing(self):
        self.run_command("gc", "seafile://testlib/nothing-here")

    def test_gc_with_no_url(self):
        self.run_command("gc")

    def test_gc_with_two_words(self):
        self.run_command("gc", URL, "extra")

    # -- repair -------------------------------------------------------------------------

    def test_repair_of_a_healthy_repository(self):
        self.make_format_2()
        self.run_command("repair", URL)

    def test_repair_dry_run_of_a_healthy_repository(self):
        self.make_format_2()
        self.run_command("repair", URL, "--dry-run")

    def test_repair_dry_run_with_a_pack_gone(self):
        self.make_format_2()
        self.lose_the_newest_pack()
        self.run_command("repair", URL, "--dry-run")

    def test_repair_with_a_pack_gone_from_a_clone_that_has_it(self):
        self.make_format_2()
        self.lose_the_newest_pack()
        self.run_command("repair", URL)

    def forget_the_originals(self) -> None:
        """What a ``gc`` a month after the upgrade does: until then ``repair`` finds the objects there and needs no clone (W709)."""
        placeholders = {n.rsplit(".", 1)[0] for n, data in self.files.items() if n.startswith(f"{REPO}/objects/pack/") and ("da39a3" in n or not data)}
        for name in [n for n in self.files if n.startswith(f"{REPO}/objects/pack/") and n.rsplit(".", 1)[0] not in placeholders]:
            del self.files[name]

    def test_repair_with_a_pack_gone_from_a_clone_that_lacks_it(self):
        self.make_format_2()
        self.forget_the_originals()
        self.lose_the_newest_pack()
        outside = self.work / f"outside-{self.tag}"
        outside.mkdir()
        self.run_command("repair", URL, cwd=outside)

    def test_repair_with_a_pack_gone_and_a_clone_without_the_objects(self):
        self.make_format_2()
        self.forget_the_originals()
        self.lose_the_newest_pack()
        other = init_repo(self.work / f"empty-{self.tag}", self.env)
        self.run_command("repair", URL, cwd=other)

    def test_repair_from_a_shallow_clone(self):
        import subprocess
        self.make_format_2()
        self.forget_the_originals()
        self.lose_the_newest_pack()
        shallow = self.work / f"shallow-{self.tag}"
        subprocess.run(["git", "clone", "-q", "--depth", "1", self.src.as_uri(), str(shallow)], check=True, capture_output=True)
        run_git(["remote", "add", "seafile", URL], shallow, self.env)
        self.run_command("repair", URL, cwd=shallow)

    def test_repair_with_a_damaged_pack_of_the_right_length(self):
        self.make_format_2()
        path = f"{REPO}/objects/pack2/{self.head().state.packs[-1].name}"
        self.files[path] = b"x" * len(self.files[path])
        self.run_command("repair", URL)

    def test_repair_with_a_retired_list_gone_dry_run(self):
        self.make_format_2()
        self.merge_and_lose_retired_lists()
        self.run_command("repair", URL, "--dry-run")

    def test_repair_with_a_retired_list_gone(self):
        self.make_format_2()
        self.merge_and_lose_retired_lists()
        self.run_command("repair", URL)

    def test_repair_of_an_old_format_repository(self):
        self.make_format_1()
        self.run_command("repair", URL)

    def test_repair_of_nothing(self):
        self.run_command("repair", "seafile://testlib/nothing-here")

    def test_repair_with_no_url(self):
        self.run_command("repair")


if __name__ == "__main__":
    unittest.main()
