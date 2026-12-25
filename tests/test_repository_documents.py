"""A check of the documents looks at what the repository holds: not at a person's own ignored notes, and never at nothing."""

from __future__ import annotations

import pathlib
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _helpers import repository_documents  # noqa: E402


class TheDocumentsOfTheRepository(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = pathlib.Path(folder.name)
        for name in ("README.md", "new.md", "REVIEW.x.md", ".github/notes/v1.md", "archive/old.md"):
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text("x\n", encoding="utf-8")
        (self.root / ".gitignore").write_text("REVIEW*.md\narchive/\n", encoding="utf-8")

    def names(self) -> "list[str]":
        return [p.relative_to(self.root).as_posix() for p in repository_documents(self.root)]

    def test_an_ignored_note_is_left_out_and_a_file_not_yet_added_is_in(self):
        subprocess.run(["git", "init", "-q", str(self.root)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.root), "add", "README.md", ".github"], check=True, capture_output=True)
        self.assertEqual(self.names(), [".github/notes/v1.md", "README.md", "new.md"])

    def test_without_git_every_document_is_looked_at(self):
        every = [".github/notes/v1.md", "README.md", "REVIEW.x.md", "archive/old.md", "new.md"]
        with unittest.mock.patch.object(subprocess, "run", side_effect=FileNotFoundError("git")):
            self.assertEqual(self.names(), every)
        with unittest.mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 128, b"", b"not a repository")):
            self.assertEqual(self.names(), every)

    def test_an_answer_that_lacks_the_readme_is_not_believed(self):
        """A source archive unpacked inside another repository that ignores it: git lists nothing, and a check of nothing passes."""
        with unittest.mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"", b"")):
            self.assertIn("README.md", self.names())


if __name__ == "__main__":
    unittest.main()
