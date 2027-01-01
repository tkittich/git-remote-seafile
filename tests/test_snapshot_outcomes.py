"""What the snapshot tool says and exits with, for each way a run can end (the golden table of step 0 of the report refactor).

The same idea as ``test_command_outcomes.py``, for ``git-seafile-snapshot``: each scenario runs the real tool against the stub server
and compares its exit code, standard output and standard error (and, with ``--json``, the document) with
``tests/golden/snapshot_outcomes.json``.  Rewrite the table with ``GRS_GOLDEN_WRITE=1`` and read the diff.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_command_outcomes import normalise  # noqa: E402
from test_snapshot_runreport import _ReportFixture  # noqa: E402

GOLDEN = pathlib.Path(__file__).resolve().parent / "golden" / "snapshot_outcomes.json"

#: scenario name -> why the refactor changed it on purpose
CHANGES: "dict[str, str]" = {}

_WRITTEN: "dict[str, dict]" = {}


def _table() -> "dict[str, dict]":
    return json.loads(GOLDEN.read_text(encoding="utf-8")) if GOLDEN.exists() else {}


def _steady_progress(text: str) -> str:
    """Parallel hashing and uploading finish in any order: the ``[i/n]`` counters go, and a run of such lines is sorted."""
    import re
    out: "list[str]" = []
    run: "list[str]" = []
    for line in text.split("\n"):
        if re.match(r"(hashing|uploading) \[\d+/\d+\] ", line):
            run.append(re.sub(r"\[\d+/\d+\] ", "", line))
            continue
        out += sorted(run)
        run = []
        out.append(line)
    return "\n".join(out + sorted(run))


class SnapshotOutcomes(_ReportFixture):
    maxDiff = None          # a table that differs on another platform shows the whole difference in CI's log

    def setUp(self):
        super().setUp()
        # A file just written has ctime == mtime on Linux and macOS, so the run says the volume keeps no change
        # time; Windows never does.  Old mtimes make the table the same everywhere.
        self.old_payload_files()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        if os.environ.get("GRS_GOLDEN_WRITE") == "1" and _WRITTEN:
            GOLDEN.parent.mkdir(exist_ok=True)
            GOLDEN.write_text(json.dumps({**_table(), **_WRITTEN}, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")

    def check(self, result: "tuple[int, str, str]") -> None:
        name = self.id().rsplit(".", 1)[-1]
        rc, out, err = result
        seen = {"rc": rc, "stdout": self._shown(out), "stderr": self._shown(err)}
        if os.environ.get("GRS_GOLDEN_WRITE") == "1":
            _WRITTEN[name] = seen
            return
        table = _table()
        self.assertIn(name, table, "no golden row: write the table with GRS_GOLDEN_WRITE=1 and read the diff")
        if CHANGES.get(name):
            self.assertNotEqual(seen, table[name], f"{name} is listed in CHANGES but did not change: remove the row")
            return
        self.assertEqual(seen, table[name])

    def _shown(self, text: str) -> str:
        text = normalise(text)
        # The folder by every name the platform gives it: macOS answers /private/var/... for /var/... (a link), Windows a short or long form.
        for folder in {self.case, self.case.resolve()}:
            text = text.replace(str(folder), "<case>").replace(folder.as_posix(), "<case>")
        import re
        text = re.sub(r'"seconds": [\d.]+', '"seconds": <n>', text)
        text = re.sub(r"\b\d+(\.\d+)? ?(MiB|KiB|GiB|B)/s\b", "<rate>", text)
        # A heartbeat of a push that takes a while: whether it comes, and between which lines of git's own, is a matter of timing (macOS put it before git's lines, Windows after)
        text = re.sub(r"(?m)^still pushing to \S+ \.\.\. <n>s\n", "", text)
        return _steady_progress(text)

    # -- a snapshot ---------------------------------------------------------------------

    def test_snapshot_clean(self):
        self.check(self.snapshot())

    def test_snapshot_again_with_nothing_new(self):
        self.snapshot()
        self.check(self.snapshot())

    def test_snapshot_dry_run(self):
        self.check(self.snapshot("--dry-run"))

    def test_snapshot_with_a_credentials_looking_file(self):
        self.with_secret()
        self.check(self.snapshot())

    def test_snapshot_with_a_warning_and_exit_warnings(self):
        self.with_secret()
        self.check(self.snapshot("--exit-warnings"))

    def test_snapshot_clean_and_exit_warnings(self):
        self.check(self.snapshot("--exit-warnings"))

    def test_snapshot_json_clean(self):
        self.check(self.snapshot("--json"))

    def test_snapshot_json_with_a_warning(self):
        self.with_secret()
        self.check(self.snapshot("--json"))

    def test_snapshot_json_with_a_warning_and_exit_warnings(self):
        self.with_secret()
        self.check(self.snapshot("--json", "--exit-warnings"))

    def test_snapshot_flags_that_cannot_be_combined(self):
        self.check(self.snapshot("--json", "--no-push", "--remote", self.remote))

    # -- the other modes ----------------------------------------------------------------

    def test_status_after_a_snapshot(self):
        self.snapshot()
        self.check(self.run_tool("status", "--source", self.src, "--vault", self.vault, "--remote", self.remote))

    def test_status_json_after_a_snapshot(self):
        self.snapshot()
        self.check(self.run_tool("status", "--source", self.src, "--vault", self.vault, "--remote", self.remote, "--json"))

    def test_payload_verify_after_a_snapshot(self):
        self.snapshot()
        self.check(self.run_tool("payload", "verify", "all", "--remote", self.remote))

    def test_payload_verify_json_after_a_snapshot(self):
        self.snapshot()
        self.check(self.run_tool("payload", "verify", "all", "--remote", self.remote, "--json"))

    def test_restore_into_a_folder_that_is_not_empty(self):
        self.snapshot()
        into = self.case / "occupied"
        into.mkdir()
        (into / "x").write_bytes(b"x")
        self.check(self.run_tool("restore", "--remote", self.remote, "--into", into))

    def test_restore_into_a_folder_that_is_not_empty_json(self):
        self.snapshot()
        into = self.case / "occupied"
        into.mkdir()
        (into / "x").write_bytes(b"x")
        self.check(self.run_tool("restore", "--remote", self.remote, "--into", into, "--json"))

    def test_restore_of_a_snapshot(self):
        self.snapshot()
        rc, out, err, _into = self.restore("restored")
        self.check((rc, out, err))

    def test_payload_gc_after_a_snapshot(self):
        self.snapshot()
        self.check(self.gc())


class MaintainAndDispatchOutcomeTests(_ReportFixture):
    """P0.1 black-box coverage for ``maintain`` and ``git-remote-seafile snapshot`` dispatch without touching platform-neutral golden rows."""

    def test_maintain_json_after_a_snapshot(self):
        self.assertEqual(self.snapshot()[0], 0)
        rc, out, err = self.run_tool("maintain", "--source", self.src, "--vault", self.vault, "--json")
        self.assertEqual(rc, 0, out + err)
        doc = json.loads(out)
        self.assertEqual((doc["schema"], doc["status"], doc["exit_code"], doc["mode"]), (1, "ok", 0, "maintain"))

    def test_maintain_full_repack_json_after_a_snapshot(self):
        self.assertEqual(self.snapshot()[0], 0)
        rc, out, err = self.run_tool("maintain", "--source", self.src, "--vault", self.vault, "--full-repack", "--json")
        self.assertEqual(rc, 0, out + err)
        doc = json.loads(out)
        self.assertEqual((doc["schema"], doc["status"], doc["exit_code"], doc["mode"]), (1, "ok", 0, "maintain"))

    def test_cli_snapshot_dispatch_and_help(self):
        import subprocess
        root = pathlib.Path(__file__).resolve().parents[1]
        env = dict(self.env, PYTHONPATH=str(root))
        help_run = subprocess.run([sys.executable, "-m", "git_remote_seafile", "snapshot", "--help"],
                                  cwd=str(self.case), env=env, capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(help_run.returncode, 0, help_run.stdout + help_run.stderr)
        self.assertIn("maintain", help_run.stdout)
        self.assertIn("drill", help_run.stdout)
        self.assertEqual(self.snapshot()[0], 0)
        status_run = subprocess.run(
            [sys.executable, "-m", "git_remote_seafile", "snapshot", "status", "--source", str(self.src), "--vault", str(self.vault), "--remote", self.remote, "--json"],
            cwd=str(self.case), env=env, capture_output=True, text=True, timeout=60, check=False,
        )
        self.assertEqual(status_run.returncode, 0, status_run.stdout + status_run.stderr)
        doc = json.loads(status_run.stdout)
        self.assertEqual((doc["schema"], doc["status"], doc["mode"]), (1, "ok", "status"))


if __name__ == "__main__":
    unittest.main()
