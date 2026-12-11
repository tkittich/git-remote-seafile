"""Make a repository in the old format (format 1) by hand, as the helper of 0.10 left it: ``refs/<name>`` files, ``HEAD``, packs and indexes in ``objects/pack``.

0.12 writes only format 2, so the tests of ``upgrade`` and of what follows need a repository that an earlier version made.  This writes exactly what that
version wrote (pack names are git's own, a ref file holds the commit id and a newline), without any of its locking.
"""

from __future__ import annotations

import pathlib
import subprocess
import tempfile


def _git(repo: pathlib.Path, *args: str, env: dict, stdin: str = "") -> str:
    done = subprocess.run(["git", *args], cwd=str(repo), env=env, input=stdin, capture_output=True, text=True, check=True)
    return done.stdout.strip()


def push(client, repo_id: str, repo_path: str, source: pathlib.Path, env: dict, refs: "list[str]", head: str = "refs/heads/main") -> None:
    """Add a pack of what *refs* (full ref names of *source*) have that the repository's refs do not, and set those refs."""
    base = repo_path.rstrip("/")
    have = []
    for namespace in ("heads", "tags"):
        for entry in client.list_dir(repo_id, f"{base}/refs/{namespace}"):
            if isinstance(entry, dict) and entry.get("type") != "dir":
                text = client.get_file_text(repo_id, f"{base}/refs/{namespace}/{entry['name']}")
                if text:
                    have.append(text.strip())
    tips = {ref: _git(source, "rev-parse", ref, env=env) for ref in refs}
    revs = [*tips.values(), *[f"^{h}" for h in have]]
    objects = _git(source, "rev-list", "--objects", *revs, env=env)
    if objects:
        with tempfile.TemporaryDirectory(prefix="grs-f1-") as tmp:
            stem = _git(source, "pack-objects", f"{tmp}/p", env=env, stdin=objects + "\n")
            pack = pathlib.Path(tmp) / f"p-{stem}.pack"
            idx = pathlib.Path(tmp) / f"p-{stem}.idx"
            client.upload_file(repo_id, f"{base}/objects/pack", f"pack-{stem}.idx", idx.read_bytes(), replace=True)
            client.upload_file(repo_id, f"{base}/objects/pack", f"pack-{stem}.pack", pack.read_bytes(), replace=True)
    for ref, sha in tips.items():
        client.upload_file(repo_id, f"{base}/{ref.rsplit('/', 1)[0]}", ref.rsplit("/", 1)[1], (sha + "\n").encode(), replace=True)
    if not client.get_file_text(repo_id, f"{base}/HEAD"):
        client.upload_file(repo_id, base, "HEAD", f"ref: {head}\n".encode(), replace=True)
