"""R3, what every command promises (RESTRUCTURE_0.12.md): ``--dry-run`` changes nothing on the server or in this machine's settings, ``--json`` prints exactly one document whose ``ok`` is
the exit code, with a store in any state.  A new command fails ``test_every_command_is_in_the_table``."""
from __future__ import annotations

import io
import json
import pathlib
import re
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

from git_remote_seafile.blob import freshness, overlay_cli, overlay_hk, overlay_ops, overlay_put, sfblob  # noqa: E402

#: verb -> command lines tried (in a store with files, a deleted file, an undone one, a quarantined object, an unreadable record and an old 0.11 pin)
LINES: "dict[str, list[tuple[str, ...]]]" = {
    "init": [("init", "seafile://lib/other"), ("init", ADDRESS)],
    "migrate": [("migrate",)],
    "free": [("free",)],
    "root": [("root", "pics", "docs"), ("root", "pics", "--remove")],
    "put": [("put", "docs"), ("put", "docs", "--rehash")],
    "get": [("get", "docs", "--overwrite"), ("get", "docs/q.txt", "--overwrite")],
    "delete": [("delete", "docs/a.txt", "--yes")],
    "undo": [("undo", "docs/b.txt")],
    "config": [("config", "wait", "3d"), ("config", "housekeeping", "auto")],
    "status": [("status",), ("status", "--verify"), ("status", "--verify", "--deep"), ("status", "--repair", "--yes"), ("status", "--verify", "--repair", "--yes"), ("status", "--accept-revert")],
    "ls": [("ls",), ("ls", "--deleted"), ("ls", "--history")],
}


class Commands(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        for name in ("a", "b", "q"):
            self.write(f"docs/{name}.txt", f"content of {name}".encode())
        self.ok("put", "docs")
        self.stub.clock += 5
        self.ok("delete", "docs/b.txt", "--yes")
        self.write("docs/c.txt", b"never stored")
        # q's object sits in housekeeping's quarantine, and one record is unreadable: what --verify and --repair would mend
        import hashlib
        sha = hashlib.sha256(b"content of q").hexdigest()
        self.store.client.rename_entry_result(self.store.repo_id, f"{self.store.root}/blobs/{sha[:2]}/{sha}", f"{sha}.gc-deadbeef")
        self.store.client.upload_file(self.store.repo_id, f"{self.store.root}/settings", "e" * 64, b"not a record", replace=True)
        self.store.cache.clear()

    def state(self) -> "tuple":
        server = tuple(sorted((k, bytes(v)) for k, v in self.stub.files.get(self.rid, {}).items()))
        local = tuple(sorted((str(p.relative_to(self.work)), p.read_bytes()) for p in self.cfg.rglob("*") if p.is_file()))
        return server, local

    def test_every_command_is_in_the_table(self):
        self.assertEqual(set(LINES), set(overlay_cli.COMMANDS))

    def test_a_dry_run_changes_nothing(self):
        changed: "list[str]" = []
        for lines in LINES.values():
            for line in lines:
                before = self.state()
                self.sf(*line, "--dry-run")
                after = self.state()
                if after != before:
                    gone = {k for k, _ in before[0]} - {k for k, _ in after[0]}
                    new = {k for k, _ in after[0]} - {k for k, _ in before[0]}
                    changed.append(f"{' '.join(line)}: server -{[k[-24:] for k in gone]} +{[k[-24:] for k in new]} local changed={before[1] != after[1]}")
        self.assertEqual(changed, [], "; ".join(changed))

    def test_json_is_one_document_that_agrees_with_the_exit_code(self):
        wrong: "list[str]" = []
        for lines in LINES.values():
            for line in lines:
                for extra in (("--dry-run",), ()):
                    code, out, _err = self.sf(*line, *extra, "--json")
                    try:
                        document = json.loads(out)
                    except ValueError:
                        wrong.append(f"{' '.join(line + extra)}: exit {code}, not one document: {out[:80]!r}")
                        continue
                    if document.get("ok") is not (code == 0):
                        wrong.append(f"{' '.join(line + extra)}: exit {code}, ok {document.get('ok')}")
        self.assertEqual(wrong, [], "; ".join(wrong))

    def test_a_dry_run_verify_says_what_a_real_one_would_bring_back(self):
        _code, out, err = self.sf("status", "--verify", "--dry-run")
        self.assertIn("a run without --dry-run brings back", out + err)

    def test_repairing_one_store_does_not_clear_another_stores_problem(self):
        self.ok("init", "seafile://lib/zz-second")                          # sorted after the first: the order that hid it
        import hashlib
        sha = hashlib.sha256(b"content of a").hexdigest()
        del self.stub.files[self.rid][f"{self.store.root}/blobs/{sha[:2]}/{sha}"]
        code, out, _err = self.sf("status", "--verify", "--repair", "--yes", "--json")
        self.assertEqual((code, json.loads(out)["ok"]), (1, False), out)

    def test_sfblob_store_may_be_an_address_as_0_11_reads_it(self):
        self.machine.env["SFBLOB_STORE"] = ADDRESS
        self.ok("ls")
        self.machine.env["SFBLOB_STORE"] = "seafile://lib/nowhere"
        code, _out, err = self.sf("ls")
        self.assertEqual(code, 1)
        self.assertIn("sfblob init seafile://lib/nowhere", err)

    def test_a_delete_that_could_not_be_proved_is_not_called_deleted(self):
        self.stub.clock += 5
        with mock.patch.object(overlay_ops, "proved_read", side_effect=freshness.NotFresh("a replica lags")):
            code, out, _err = self.sf("delete", "docs/a.txt", "--yes")
        self.assertEqual(code, 1, out)
        self.assertIn("NOT confirmed: the delete of", out)

    def test_a_put_whose_outcome_nobody_knows_is_exit_3(self):
        self.write("docs/new.txt", b"new bytes")
        with mock.patch.object(overlay_put.OverlayWriter, "put", return_value=overlay_put.PutResult("unknown", why="the answer was lost")):
            code, _out, err = self.sf("put", "docs/new.txt")
        self.assertEqual(code, 3, err)
        self.assertIn("run the same command again", err)

    def test_ctrl_c_in_free_is_130(self):
        self.ok("config", "housekeeping", "auto")
        with mock.patch.object(overlay_hk.Housekeeper, "report", side_effect=KeyboardInterrupt):
            code, out, err = self.sf("free")
        self.assertEqual(code, 130, (out, err))

    def test_progress_lines_stay_out_of_a_pipe(self):
        pipe, terminal = io.StringIO(), io.StringIO()
        terminal.isatty = lambda: True                                          # type: ignore[method-assign]
        for err, said in ((pipe, ""), (terminal, "put: reading (5 s)\n")):
            overlay_cli.Printer(False, io.StringIO(), err).progress("put: reading (5 s)")
            self.assertEqual(err.getvalue(), said)

    def test_a_machine_0_11_set_up_is_told_its_store(self):
        empty = overlay_cli.Machine(home=str(self.home), config_dir=self.work / "none", cwd=lambda: self.cwd, env={"SFBLOB_STORE": ADDRESS}, label="m2", open_store=lambda a: self.store, now=self.now)
        code, out, _err = self.sf("status", machine=empty)
        self.assertEqual(code, 0)
        self.assertIn(f"commands use {ADDRESS}", out)

    def test_undo_at_a_layer_whose_file_was_deleted_by_path_says_how(self):
        code, _out, err = self.sf("undo", "--at", "abcdef012345")
        self.assertEqual(code, 1)
        self.assertIn("a file deleted by its path is undone by its path", err)


class TheFacade(unittest.TestCase):
    def test_every_name_the_tools_use_is_still_on_overlay_cli(self):
        """The Docker probes are not run by the gates: a name that moved out of the facade would break them unseen (it did, in the split of 2026-12-03)."""
        used: "set[str]" = set()
        for p in (pathlib.Path(__file__).resolve().parent.parent / "tools").glob("*.py"):
            used |= set(re.findall(r"\boverlay_cli\.([A-Za-z_]\w*)", p.read_text(encoding="utf-8")))
        self.assertEqual(sorted(n for n in used - {"py"} if not hasattr(overlay_cli, n)), [])


class OptionsBeforeTheCommand(unittest.TestCase):
    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err), mock.patch.object(sfblob.cli, "main", return_value=7) as old, \
                mock.patch.object(sfblob.overlay_cli, "main", return_value=8) as new:
            code = sfblob.main(list(argv))
        return code, err.getvalue(), old.call_count, new.call_count

    def test_a_new_command_is_not_run_and_the_line_to_type_is_shown(self):
        code, err, old, new = self.run_main("--json", "status")
        self.assertEqual((code, old, new), (2, 0, 0))
        self.assertIn("sfblob status --json", err)
        self.assertIn("options go after the command", err)

    def test_a_command_only_0_11_has_keeps_its_order(self):
        code, _err, old, new = self.run_main("--json", "path", "sha256:ab")
        self.assertEqual((code, old, new), (7, 1, 0))


if __name__ == "__main__":
    unittest.main()
