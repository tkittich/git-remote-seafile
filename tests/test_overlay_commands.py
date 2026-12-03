"""R3, what every command promises (RESTRUCTURE_0.12.md): ``--dry-run`` changes nothing on the server or in this machine's settings, ``--json`` prints exactly one document whose ``ok`` is
the exit code, with a store in any state.  A new command fails ``test_every_command_is_in_the_table``."""
from __future__ import annotations

import json
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

from git_remote_seafile.blob import overlay_cli  # noqa: E402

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
        self.store.client.upload_file(self.store.repo_id, f"{self.store.root}/settings", "e" * 64, b"not a record")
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


if __name__ == "__main__":
    unittest.main()
