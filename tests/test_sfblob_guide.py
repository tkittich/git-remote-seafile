"""The guide's commands run (round 27 backlog 2; Gemini found about ten false claims in SFBLOB_GUIDE.md, each one line of code to refute).  Run with ``unittest``.

Every line of a fenced block of ``SFBLOB_GUIDE.md`` that starts with ``sfblob`` (section 2 to 6 and 8: the daily commands, ``delete``/``undo``, ``config``, ``status``) is run, in the guide's
order, against the stub, and must exit 0.  ``migrate`` needs a 0.11 store (``test_overlay_migrate`` covers it) and is skipped here, with a count so that a guide with no commands fails.
"""

from __future__ import annotations

import io
import os
import pathlib
import re
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _helpers import repository_documents  # noqa: E402
from test_overlay_hk import _WithAStore  # noqa: E402

from git_remote_seafile.blob import overlay_cli  # noqa: E402

GUIDE = pathlib.Path(__file__).resolve().parents[1] / "SFBLOB_GUIDE.md"
ADDRESS = "seafile://lib/store"
DAY = 86400


def guide_commands() -> "list[str]":
    commands: "list[str]" = []
    inside = False
    for line in GUIDE.read_text(encoding="utf-8").splitlines():
        if line.startswith("```"):
            inside = not inside
            continue
        if inside and line.startswith("sfblob "):
            commands.append(re.sub(r"\s+#.*$", "", line).strip())
    return commands


class TheGuideRuns(_WithAStore):
    def machine(self) -> overlay_cli.Machine:
        home = pathlib.Path(os.path.realpath(self.work / "home"))
        home.mkdir(exist_ok=True)
        return overlay_cli.Machine(home=str(home), config_dir=self.work / "cfg", cwd=lambda: str(home), env={}, label="G",
                                   open_store=lambda address: self.store, now=self.now)

    def test_every_command_of_the_guide_runs(self):
        m = self.machine()
        home = pathlib.Path(m.home)
        for rel, data in (("photos/2019/b.jpg", b"b"), ("photos/a.jpg", b"a one"), ("a.jpg", b"top"), ("notes.txt", b"notes")):
            (home / rel).parent.mkdir(parents=True, exist_ok=True)
            (home / rel).write_bytes(data)
        ran = skipped = 0
        for text in guide_commands():
            argv = text.split()[1:]
            if "migrate" in argv or "migrated" in argv or "upgrade" in argv:
                skipped += 1
                continue
            argv = [ADDRESS if a.startswith("seafile://") else a for a in argv]
            if argv[0] in ("delete", "undo", "status") and "--repair" in argv or argv[0] == "delete":
                argv.append("--yes")
            if argv[0] == "get" and "-o" not in argv:                      # ``get`` never overwrites (the guide says so): the reader's copy is not there
                (home / argv[1]).unlink(missing_ok=True)
            out, err = io.StringIO(), io.StringIO()
            code = overlay_cli.run(argv, m, out, err)
            self.assertEqual(code, 0, f"`{text}` exited {code}\n{out.getvalue()}{err.getvalue()}")
            ran += 1
            if argv[0] == "put" and ran == 2:                            # the first put done: a later one, so that ``get --at 2d`` has an older version to bring back
                self.stub.clock += 3 * DAY
                (home / "photos/a.jpg").write_bytes(b"a two")
                for extra in ("photos/a.jpg", "a.jpg"):                  # the guide's ``get a.jpg`` names a file the guide never puts: the reader has it
                    self.assertEqual(overlay_cli.run(["put", extra], m, io.StringIO(), io.StringIO()), 0)
        self.assertGreater(ran, 12, "the guide's commands were not found")
        self.assertGreater(skipped, 0)


class NoEscapeShowsAsText(unittest.TestCase):
    """Walk-through 2026-12-25, find 14: a patch script wrote a backslash and an n into the guide's prose, where a reader sees them.  Every document, not only this one."""

    def test_no_document_holds_a_typed_escape_outside_code(self):
        root = GUIDE.parent
        found = []
        docs = [p for p in repository_documents(root) if p.parent == root or p.relative_to(root).parts[0] == ".github"]
        self.assertIn(GUIDE, docs)
        for doc in docs:
            fenced = False
            for number, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
                if line.lstrip().startswith("```"):
                    fenced = not fenced
                elif not fenced and re.search(r"\\[nrt](?![A-Za-z])", re.sub(r"(`+).*?\1", "", line)):
                    found.append(f"{doc.name}:{number}")
        self.assertEqual(found, [], "a line break was written as text")


if __name__ == "__main__":
    unittest.main()
