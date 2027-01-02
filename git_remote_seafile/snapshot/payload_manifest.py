"""The manifest, a snapshot's list of its large files: made, checked and read; and the cache of their hashes."""

from __future__ import annotations

from .. import git_util, payload2
from ..client import SeafileAPIError
from ..git_util import delete_scratch, write_atomic
from . import prewrite

import errno
import functools
import hashlib
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import unicodedata
from functools import partial
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from . import common
from . import gitrun
from . import hashing
from .. import climb
from . import payload_guards

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from . import payload_upload


# -- Payload manifests and the per-machine hash cache (see 75_payload.py) ----------

# -- manifests ---------------------------------------------------------------


#: The snapshot id this tool writes into a manifest: derived, never user text.
_SNAPSHOT_ID_RE = re.compile(r"p-[0-9a-f]{16}")


def check_manifest_shape(manifest: Any, where: str = "the payload manifest") -> list[dict[str, Any]]:
    """The manifest's file entries, if it is a manifest this tool understands.

    Structure only (types, hash format, bounds): path *safety* is
    :func:`validate_manifest`'s job.  Anything unreadable raises -- a reader that
    treats "cannot parse" as "references nothing" turns a version skew into
    deleted data.
    """
    from . import payload_upload
    if not isinstance(manifest, dict):
        raise common.SnapshotError(f"{where} is not an object")
    fmt = manifest.get("format")
    if isinstance(fmt, bool) or not isinstance(fmt, int) or fmt < 2:
        raise common.SnapshotError(f"{where} has no usable format")
    if fmt > payload_upload.PAYLOAD_FORMAT:
        raise common.SnapshotError(
            f"{where} is format {fmt}; this tool understands up to {payload_upload.PAYLOAD_FORMAT}. "
            "Upgrade it before restoring or running retention"
        )
    payload_guards.check_min_tool(manifest, where)
    ratio = manifest.get("ratio")
    if ratio is not None and (
        isinstance(ratio, bool) or not isinstance(ratio, (int, float)) or not 0 < ratio <= 1
    ):
        # The field feeds the cross-machine cut-off guard, so a hostile or
        # hand-written value is refused rather than compared.
        raise common.SnapshotError(f"{where} has a bad ratio {ratio!r}")
    files = manifest.get("files")
    if not isinstance(files, list):
        raise common.SnapshotError(f"{where} has no file list")
    ident = manifest.get("snapshot")
    if ident is not None and not (isinstance(ident, str) and _SNAPSHOT_ID_RE.fullmatch(ident)):
        # The field is a name this tool derives, never user text; a value that
        # is not the derived shape is a manifest someone wrote by hand, and it
        # reaches a server-side directory name in payload view.  Refused as
        # unparseable rather than trusted (REVIEW.iq3_s E2).
        raise common.SnapshotError(f"{where} has a snapshot id that is not one this tool writes: {ident!r}")
    for item in files:
        if not isinstance(item, dict):
            raise common.SnapshotError(f"{where} holds an entry that is not an object")
        rel, sha, size, mtime = item.get("path"), item.get("sha256"), item.get("size"), item.get("mtime_ns")
        if not isinstance(rel, str) or not rel:
            raise common.SnapshotError(f"{where} has an entry with no path")
        if not isinstance(sha, str) or not payload_upload._SHA256_RE.fullmatch(sha):
            raise common.SnapshotError(f"{where} has a bad SHA-256 for {rel!r}")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise common.SnapshotError(f"{where} has a bad size for {rel!r}")
        if item.get("mode") not in ("100644", "100755"):
            raise common.SnapshotError(f"{where} has a bad mode for {rel!r}")
        if isinstance(mtime, bool) or not isinstance(mtime, int) or not 0 <= mtime < payload_upload._MAX_MTIME_NS:
            raise common.SnapshotError(f"{where} has a bad mtime for {rel!r}")
    return files


def _require_none(git_dir: Path, revs: "list[str]", said: str) -> None:
    """Returns when none of the commits *revs* holds a payload manifest; raises when git cannot say, or one does, which the caller could not read (*said*: git's reason)."""
    try:
        rev = payload2.unread_manifest(partial(gitrun.answer_in, git_dir), revs)
    except SeafileAPIError as exc:
        raise common.SnapshotError(f"{exc}\n{said.strip()}".strip()) from None
    if rev is not None:
        raise gitrun._damaged(git_dir, rev, payload2.MANIFEST_PATH, said)


def manifests_in(git_dir: Path, work_tree: Path | None, commits: "Iterable[str]", *, cwd: Path) -> list[str]:
    """The object id of the payload manifest of each of *commits* that has one, in their order (the same id again for a commit that changed none of it).

    What a cleanup may delete and whether a push is safe rest on this, so an answer that is neither "a file" nor "none" stops the run: three copies of it each took anything else for "no
    large files"."""
    from . import payload_upload
    asked = [f"{commit}:{payload_upload.PAYLOAD_MANIFEST}" for commit in commits]
    if not asked:
        return []
    answer = gitrun.git(git_dir, work_tree, ["cat-file", "--batch-check"], cwd=cwd, stdin="".join(f"{spec}\n" for spec in asked))
    said = git_util.lines(answer.stdout)
    if len(said) != len(asked):
        raise common.SnapshotError(f"git answered {len(said)} of {len(asked)} questions about the payload manifests in the history; run the command again")
    found: list[str] = []
    none: list[str] = []
    for spec, line in zip(asked, said, strict=False):          # as many as were asked: checked above
        parts = line.split()
        if line == f"{spec} missing":
            none.append(spec.partition(":")[0])
            continue
        if len(parts) != 3 or parts[1] != "blob":
            raise common.SnapshotError(f"the payload manifest of {spec[:12]} is not a file (git said: {line[:120]}); refusing to continue")
        found.append(parts[0])
    if none and answer.stderr.strip():          # git also says "missing", exit 0, for one whose object is there and damaged, and why on its error output (W518)
        _require_none(git_dir, none, answer.stderr)
    return found


def manifest_items(git_dir: Path, work_tree: Path | None, manifests: "Iterable[str]", *, cwd: Path, refusal: str) -> "Iterator[dict[str, Any]]":
    """The entries of every one of *manifests* (object ids, each read once).  One that makes no sense raises, and *refusal* says what is not done because of it."""
    for oid in dict.fromkeys(manifests):
        try:
            data = json.loads(gitrun.git(git_dir, work_tree, ["cat-file", "blob", oid], cwd=cwd).stdout)
        except (ValueError, RecursionError):
            raise common.SnapshotError(f"a payload manifest in the history ({oid[:12]}) is unreadable; {refusal}") from None
        yield from check_manifest_shape(data, f"the payload manifest {oid[:12]}")


def sizes_named(items: "Iterable[dict[str, Any]]", owners: "dict[str, str] | None" = None) -> "dict[str, set[int]]":
    """``{hash: every size the manifests give it}``, and in *owners* a path of each.  More than one: earlier versions gave a file that changed during the run the size of before (W672)."""
    sizes: dict[str, set[int]] = {}
    for item in items:
        sizes.setdefault(item["sha256"], set()).add(item["size"])
        if owners is not None:
            owners.setdefault(item["sha256"], item["path"])
    return sizes


def load_manifest(git_dir: Path, work_tree: Path, rev: str | None) -> dict[str, Any] | None:
    """The manifest recorded in snapshot ``rev``, or ``None`` when it has none.

    A manifest that is there but unusable raises: it came from a remote, and
    carrying on as though the vault had never used payload mode is exactly how
    large files would end up in git.
    """
    from . import payload_upload
    if not rev:
        return None
    # A commit id names one manifest for ever, so its text is kept (a run read it
    # twice); a ref name moves and is read each time.  The text, not the parsed
    # object, so a caller that changes what it got cannot change the next answer.
    key = (str(git_dir), rev)
    immutable = len(rev) in (40, 64) and all(c in "0123456789abcdef" for c in rev)
    if immutable and key in gitrun._MANIFEST_TEXT:
        text = gitrun._MANIFEST_TEXT[key]
    else:
        text = gitrun.read_file(git_dir, rev, payload_upload.PAYLOAD_MANIFEST)
        if immutable:          # a commit that holds none holds none for ever
            gitrun._MANIFEST_TEXT[key] = text
    if text is None:
        return None
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        raise common.SnapshotError(
            f"the payload manifest in {rev[:12]} is not valid JSON; refusing to continue"
        ) from None
    check_manifest_shape(data, f"the payload manifest in {rev[:12]}")
    typed_data: dict[str, Any] = data
    return typed_data


#: Code points HFS+ ignores in a name (the set git's own ``.git`` check strips):
#: ``.git<U+200C>`` is ``.git`` there.
_HFS_IGNORABLE = dict.fromkeys(
    [*range(0x200C, 0x2010), *range(0x202A, 0x202F), *range(0x206A, 0x2070), 0xFEFF]
)


def _component_is_git(part: str) -> bool:
    # An NTFS stream suffix is stripped first: Windows resolves
    # `.git::$INDEX_ALLOCATION/x` and `.git:$I30:x` to the real `.git`, and
    # those spellings passed this test as strings (REVIEW.sonnet-5.5 D10).
    # Everything before the first colon is what the filesystem reads.
    part = part.split(":", 1)[0]
    folded = part.translate(_HFS_IGNORABLE).rstrip(". ").casefold()
    # ``GIT~1`` is NTFS's short name for ``.git``; a name that merely starts ``git~`` (``git~notes.zip``)
    # is nobody's alias.  Refusing it refused the whole manifest at restore while capture had taken
    # the file without a word: a snapshot that succeeded and could not be restored (review 853a7a2,
    # sonnet E1).
    return folded == ".git" or re.fullmatch(r"git~[0-9]+", folded) is not None


def looks_like_git(rel: str) -> bool:
    """A name git takes for its own folder without being spelled ``.git``: ``.GIT``, ``git~1``.  A restore refuses a
    manifest that reaches one, so capture must not take it (W344)."""
    return any(part != ".git" and _component_is_git(part) for part in rel.split("/"))


def say_reserved_by_git(paths: list[str]) -> None:
    if paths:
        print(
            f"\nWarning: {len(paths)} file(s) are under a name git keeps for its own folder (.GIT, git~1) and were not "
            "captured:\n  " + "\n  ".join(paths[:10]) + (f"\n  ... and {len(paths) - 10} more" if len(paths) > 10 else "")
            + "\nRename the folder to include them, or --exclude them to stop this warning."
        )


def not_text(name: str) -> bool:
    """A Windows name that is not valid text (half a surrogate pair, as a cut emoji leaves).  git for Windows cannot
    open it and says nothing, and nothing can record it.  Elsewhere such a str stands for a name's raw bytes."""
    if os.name != "nt" or name.isascii():
        return False
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


def is_reserved_folder(rel: str) -> bool:
    """Whether *rel* is, or is under, the folder this tool keeps its records in, by any spelling a restore takes for it.  One answer for capture and restore: capture compared the
    name exactly and restore did not, so a ``.SEAFILE-PAYLOAD`` was snapshotted and then refused the whole restore (W375)."""
    from . import payload_upload
    return rel.split("/")[0].translate(_HFS_IGNORABLE).rstrip(". ").casefold() == payload_upload.PAYLOAD_RESERVED_DIR


def say_reserved_folder_files(work_tree: Path) -> bool:
    """Whether the source holds such a folder; warn of every file in it that this tool did not put there, since none is captured (W376)."""
    from . import payload_restore, payload_upload
    folders = [p for p in work_tree.iterdir() if is_reserved_folder(p.name)]
    own = {payload_upload.PAYLOAD_MANIFEST, payload_upload.PAYLOAD_README, f"{payload_upload.PAYLOAD_RESERVED_DIR}/mtimes.json"}
    lost: list[str] = []

    def unlisted(exc: OSError) -> None:
        lost.append(payload_restore.below(os.fspath(exc.filename or work_tree), str(work_tree)).replace(os.sep, "/") + "/ (it cannot be listed)")

    for folder in folders:
        for dirpath, _dirs, names in payload_restore.walk_long(str(folder), onerror=unlisted):
            under = payload_restore.below(dirpath, str(work_tree)).replace(os.sep, "/")
            lost += [f"{under}/{name}" for name in names if f"{under}/{name}" not in own]
        if not folder.is_dir():
            lost.append(folder.name)
    if lost:
        print(
            f"\nWarning: {len(lost)} file(s) are in {payload_upload.PAYLOAD_RESERVED_DIR}, the folder this tool keeps its own records in, and were not captured:\n  "
            + "\n  ".join(sorted(lost)[:10]) + (f"\n  ... and {len(lost) - 10} more" if len(lost) > 10 else "")
            + "\nMove them elsewhere to have them captured."
        )
    return bool(folders)


def path_security_problem(rel: str) -> str | None:
    """Why *rel* may never be written by a restore, or ``None``.

    These are refusals of the whole manifest: a path that leaves the destination,
    or reaches ``.git`` (a ``core.fsmonitor`` or a hook there runs code on the
    next ``git status``) or the reserved payload directory.
    """
    from . import payload_upload
    if "\0" in rel:
        return "contains a NUL"
    parts = rel.split("/")
    if os.name == "nt":
        parts = [piece for part in parts for piece in part.split("\\")]
    for part in parts:
        if part in ("", ".", ".."):
            return "is absolute or has an empty, '.' or '..' component"
        if _component_is_git(part):
            return "reaches .git"
    if is_reserved_folder(parts[0]):
        return f"is inside the reserved {payload_upload.PAYLOAD_RESERVED_DIR} directory"
    return None


def windows_name_problem(rel: str) -> str | None:
    """Why Windows cannot hold *rel* under that name, or ``None``.

    Legal on Linux, so not a security refusal: a restore on Windows skips and
    reports these, and a restore anywhere else is not affected.
    """
    from . import payload_upload
    for part in rel.split("/"):
        if re.search(r'[<>:"|?*\\\x00-\x1f]', part):
            return "has a character Windows forbids"
        if part != part.rstrip(". "):
            return "ends with a dot or a space (Windows would drop it)"
        if payload_upload._WIN_RESERVED.match(part):
            return "is a reserved device name"
    return None


class Landing:
    """Whether a path of a restored tree stays where its words say.  A committed link (``tool -> .git``) makes a path with no ".git" in it an executable hook.

    Every folder on the way is asked whether it is a link, and one that is refuses the path: git stores nothing below a link, so an honest snapshot has such an entry only where ``Data`` and ``data`` became one name.  Where a link leads
    is not asked: Windows follows a chain of links at a long path that does not exist yet only in part, and what came back looked harmless (W735)."""

    def __init__(self, into: Path) -> None:
        from . import payload_restore, payload_upload
        self.root = payload_restore.extended_path(into)
        self.guarded = (".git", payload_upload.PAYLOAD_RESERVED_DIR)
        self.known: "dict[tuple[str, ...], str]" = {(): ""}

    def problem(self, rel: str) -> "str | None":
        """Why nothing may be written at *rel* (``path_security_problem`` has passed it), or ``None``."""
        parts = Path(rel).parts
        if found := next((name for name in self.guarded if self._one_folder(parts[0], name)), None):          # by another case (macOS) or a short name
            return f"reaches {found}"
        for end in range(1, len(parts)):
            folder = parts[:end]
            if folder not in self.known:
                self.known[folder] = "goes through a link" if self._is_link(self.root.joinpath(*folder)) else ""
            if self.known[folder]:
                return f"{self.known[folder]} ({'/'.join(folder)})"
        return None

    @staticmethod
    def _is_link(folder: Path) -> bool:
        try:
            return git_util.leads_elsewhere(os.lstat(folder))
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError as exc:          # 123, EINVAL, ENAMETOOLONG: no such name can be here; anything else is not known to be harmless
            return getattr(exc, "winerror", None) != 123 and exc.errno not in (errno.EINVAL, errno.ENAMETOOLONG)

    def _one_folder(self, first: str, name: str) -> bool:
        """Whether the disk holds one folder under both names; the disk is asked, not the spelling."""
        key = (first, "", name)
        if key not in self.known:
            try:
                one, other = os.stat(self.root / first), os.stat(self.root / name)
                self.known[key] = "one" if one.st_ino != 0 and os.path.samestat(one, other) else ""
            except OSError:
                self.known[key] = ""
        return bool(self.known[key])


def validate_manifest(manifest: Any, into: Path) -> list[dict[str, Any]]:
    """The manifest's file entries, or ``SnapshotError`` if any is unsafe.

    A restore writes wherever a manifest entry says, and a manifest arrives from
    a remote that anyone with write access to the library could have altered.
    """
    files = check_manifest_shape(manifest)
    landing = Landing(into)
    for item in files:
        rel = item["path"]
        problem = path_security_problem(rel)
        if problem is not None:
            raise common.SnapshotError(f"the payload manifest names a path that {problem}: {rel!r}")
        if os.name == "nt" and ":" in rel:
            continue      # never written there (windows_name_problem), and "Q: x" would be a drive
        problem = landing.problem(rel)
        if problem is not None:
            raise common.SnapshotError(f"the payload manifest names a path that {problem}: {rel!r}")
    return files


def manifest_bytes(manifest: dict[str, Any]) -> bytes:
    # One line, ASCII, no trailing newline: nothing between here and the object
    # store (text-mode pipes, filters) has a newline to translate.
    return json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("ascii")


# What someone finds when they clone a vault with plain git: the large files are
# not in it, and nothing else says where they are.  Recorded beside the manifest.
PAYLOAD_README_TEXT = (
    "This snapshot keeps its large files outside git.\n"
    "\n"
    "manifest.json lists each of them (path, size, SHA-256); the bytes are stored on\n"
    "the Seafile server by hash alongside the remote repository.\n"
    "A plain `git clone` or `git checkout` therefore does not contain them.\n"
    "\n"
    "To get the complete tree back, verified file by file:\n"
    "\n"
    "    git seafile-snapshot restore --remote <the vault's seafile:// URL> --into <dir>\n"
    "\n"
    "Do not edit or delete this directory; a restore and the payload tools read it.\n"
)


def _meeting(staged: "dict[str, bool]", key: "Callable[[str], str]") -> "Callable[..., bool]":
    """Whether a path is one of *staged* (path -> a repository kept as its commit id), a folder of one, or (*below*) lies under one that is no repository, names compared by *key*."""
    files: "dict[str, bool]" = {key(path): nested for path, nested in staged.items()}
    folders: "set[str]" = set()
    for path in files:
        while (path := path.rpartition("/")[0]) and path not in folders:
            folders.add(path)

    def meets(path: str, below: bool = True) -> bool:
        path = key(path)
        return path in files or path in folders or below and any(files.get(path[:at]) is False for at, sign in enumerate(path) if sign == "/")
    return meets


def _spelled_so(work_tree: Path, path: str) -> bool:
    """Whether the disk lists every part of *path* in this spelling: then it is no other name of a staged file, whatever the letters."""
    from . import payload_restore
    here = work_tree
    try:
        for part in path.split("/"):
            if unicodedata.normalize("NFC", part) not in {unicodedata.normalize("NFC", name) for name in os.listdir(payload_restore.extended_path(here))}:
                return False
            here /= part
    except OSError:
        return False
    return True


def refuse_a_source_that_changed_shape(
    git_dir: Path, work_tree: Path, manifest: "dict[str, Any]", large: "frozenset[str]", dropped_on_purpose: bool, folded: bool = False
) -> None:
    """Stop when the large files, read first, and the small ones, staged after every upload, tell of two different sources (W679).

    A folder replaced by a link in between gave a snapshot with the link *and* the large file behind it, which no restore could write; and a large file that was
    absent while the large ones were read and is back now is in neither list.  Both lists have the disk's spelling; *folded*: git ignores case here, and ``sub`` replaced by a link ``SUB`` is one name (W686); git folds A to Z alone, so for the other letters the disk is asked (W697)."""
    from . import payload_restore
    listed = gitrun.git(git_dir, work_tree, ["ls-files", "-s", "-z"], cwd=work_tree).stdout.split("\0")
    staged = {path: meta.startswith("160000") for meta, _, path in (entry.partition("\t") for entry in listed if entry)}
    here = {item["path"] for item in manifest["files"]}
    meets = _meeting(staged, prewrite.ignorecase_key if folded else str)
    moved = [path for path in sorted(here) if meets(path)]
    if folded:
        nearly = _meeting(staged, prewrite.volume_key)
        moved += [path for path in sorted(here) if nearly(path) and not meets(path) and not _spelled_so(work_tree, path)]
    if not dropped_on_purpose:          # ``--payload-skip-changing`` has said which it left out
        moved += [path for path in sorted(large - here) if not meets(path, below=False) and not os.path.isdir(payload_restore.extended_path(work_tree / path)) and prewrite.lstat_says(work_tree / path) != "gone"]
    if moved:
        raise common.SnapshotError(f"{len(moved)} large file(s), or a folder they are in, were being replaced while the run read the tree (first: {moved[0]}); no snapshot was made: run again")


def add_manifest_to_index(
    git_dir: Path, work_tree: Path, manifest: dict[str, Any]
) -> None:
    """Record the manifest, and a note on reading it, in the vault index."""
    from . import payload_upload
    # The note has newlines, which a text-mode pipe would translate on Windows and
    # so give the same tree a different blob on each platform; hand git a file.
    note = git_dir / f"payload-readme.{os.getpid()}.{os.urandom(4).hex()}.tmp"          # two runs must not share it: one removes it
    note.write_bytes(PAYLOAD_README_TEXT.encode("ascii"))
    try:
        readme = gitrun.git(
            git_dir, work_tree, ["hash-object", "-w", "--no-filters", str(note)],
            cwd=work_tree,
        ).stdout.strip()
    finally:
        delete_scratch(note)
    blob = gitrun.git(
        git_dir, work_tree, ["hash-object", "-w", "--no-filters", "--stdin"],
        cwd=work_tree, stdin=manifest_bytes(manifest).decode("ascii"),
    ).stdout.strip()
    for path, sha in ((payload_upload.PAYLOAD_MANIFEST, blob), (payload_upload.PAYLOAD_README, readme)):
        gitrun.git(
            git_dir, work_tree,
            ["update-index", "--add", "--cacheinfo", f"100644,{sha},{path}"],
            cwd=work_tree,
        )


# -- the per-machine hash cache ------------------------------------------------
#
# Kept in the vault's own git dir and never read from a remote: a hash that came
# from a manifest anyone with write access could have written is not a hash this
# machine computed.  An entry is keyed by path and is only trusted while size,
# mtime *and inode* are unchanged -- a rename keeps size and mtime, and tiles
# extracted from one archive share both, so (size, mtime) alone would hand a
# renumbered file the hash of its predecessor.


def _machine_id() -> str:
    """A stable per-installation identifier for the hash cache's provenance.

    The cache is documented as per-machine (PAYLOAD D6), but the file lives in
    the vault, which two machines can share (a source on a NAS with the vault
    beside it): an entry's validity depends on the writing machine's clock and
    its probe of the share clock, so a reader on another machine cannot vouch
    for it (REVIEW.iq3_s D5).
    """
    import uuid

    return f"{socket.gethostname()}/{hex(uuid.getnode())}"


def load_machine_hash_cache(git_dir: Path) -> tuple[dict[str, dict[str, int | str]], str | None]:
    """The hash cache entries and the machine that wrote them.

    ``(entries, None)`` for a cache without a stamp (an older tool wrote it;
    its entries are adopted, as before), ``(entries, this machine)`` when the
    stamp matches, and ``({}, other machine)`` when it does not -- a reader
    cannot vouch for another machine's clock, so every file is hashed again.
    """
    from . import payload_upload
    try:
        data = json.loads((git_dir / payload_upload._CACHE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}, None
    if not isinstance(data, dict):
        return {}, None
    if "entries" in data and isinstance(data["entries"], dict):
        machine = data.get("machine")
        if not isinstance(machine, str):
            return data["entries"], None
        return (data["entries"] if machine == _machine_id() else {}), machine
    return data, None


def load_hash_cache(git_dir: Path) -> dict[str, dict[str, int | str]]:
    """The hash cache entries, whatever machine wrote them (legacy reader)."""
    entries, _machine = load_machine_hash_cache(git_dir)
    return entries


def save_hash_cache(git_dir: Path, cache: dict[str, dict[str, int | str]]) -> None:
    from . import payload_upload
    document = json.dumps({"machine": _machine_id(), "entries": cache},
                          separators=(",", ":"))
    try:
        write_atomic(git_dir / payload_upload._CACHE_NAME, document.encode("utf-8"))
    except OSError:
        pass  # a cache that cannot be written only costs a rehash


#: Filesystem types whose clock is another machine's.
_NETWORK_FS_TYPES = frozenset(
    {"nfs", "nfs4", "cifs", "smb3", "smbfs", "afpfs", "webdav", "9p", "davfs", "fuse.sshfs",
     "fuse.rclone", "macfuse", "osxfuse", "vboxsf", "vmhgfs", "fuse.vmhgfs-fuse", "virtiofs", "prl_fs", "fuse.prl_fsd", "ceph", "fuse.ceph", "glusterfs", "fuse.glusterfs",
     "lustre", "gpfs", "fuse.s3fs", "fuse.gcsfuse"}
)
#: A share whose clock is *ahead* by less than this is treated as in step: its
#: files then look newer than they are, which only costs a rehash.
_CLOCK_SKEW_NOISE_NS = 5_000_000_000
#: A share *behind* by more than this is applied.  Ignoring it is the unsafe
#: side (an edit looks older than it is), and the racy window is 2 s, so a
#: floor wider than a small fraction of it let a 4 s skew through.
_CLOCK_BEHIND_NOISE_NS = 250_000_000


_DARWIN_MOUNT_LINE = re.compile(r"^(?P<src>.+?) on (?P<mp>/.*) \((?P<opts>[^)]*)\)\s*$")


@functools.lru_cache(maxsize=1)
def _darwin_mount_output() -> str:
    """What ``mount`` prints, asked once per process: the hash cache asked for every folder, and each ask was a new process (a tree of thousands of folders on macOS)."""
    return subprocess.run([shutil.which("mount") or "/sbin/mount"], capture_output=True, text=True, timeout=5, check=False).stdout


def _darwin_mount_is_network(resolved: str, mount_output: str | None = None) -> bool:
    """Whether the longest mount point containing *resolved* is a network filesystem.

    macOS has no ``/proc``; ``mount`` prints ``//user@host/share on /Volumes/x
    (smbfs, nodev, ...)``, the filesystem type being the first option.
    """
    if mount_output is None:
        try:
            mount_output = _darwin_mount_output()
        except (OSError, subprocess.SubprocessError):
            return False
    best, kind = "", ""
    for line in mount_output.splitlines():
        m = _DARWIN_MOUNT_LINE.match(line)
        if not m:
            continue
        mount = m.group("mp")
        inside = resolved == mount or resolved.startswith(mount.rstrip("/") + "/")
        if inside and len(mount) >= len(best):
            best, kind = mount, m.group("opts").split(",")[0].strip()
    return kind in _NETWORK_FS_TYPES


def _is_network_fs(path: Path) -> bool:
    """Whether ``path`` lives on a filesystem another machine's clock stamps."""
    text = str(path)
    if os.name == "nt":
        extended = chr(92) * 2 + "?" + chr(92)
        if text.upper().startswith(extended + "UNC" + chr(92)):          # the long form of a share (round 32)
            return True
        if text.startswith(chr(92) * 2) and not text.startswith(extended):
            return True
        try:
            import ctypes

            anchor = Path(text).anchor
            dll = "windll"  # a name, not an attribute: ctypes has none off Windows
            kernel32 = getattr(ctypes, dll).kernel32
            return bool(anchor) and kernel32.GetDriveTypeW(anchor) == 4
        except (OSError, AttributeError, ValueError):
            return False
    if sys.platform == "darwin":
        return _darwin_mount_is_network(os.path.realpath(text))
    try:
        best, kind = "", ""
        resolved = os.path.realpath(text)
        for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="surrogateescape").splitlines():
            head, _sep, tail = line.partition(" - ")
            fields = head.split()
            if len(fields) < 5 or not tail:
                continue
            mount = fields[4].replace("\\040", " ")
            inside = resolved == mount or resolved.startswith(mount.rstrip("/") + "/")
            if inside and len(mount) >= len(best):
                best, kind = mount, tail.split()[0]
        return kind in _NETWORK_FS_TYPES
    except (OSError, ValueError):
        return False


#: The probe file's name prefix.  A run killed between creating and removing it
#: leaves one behind, and the next snapshot would capture it as content.
_PROBE_PREFIX = ".grs-clock-probe-"
#: Debris older than this is removed by the next probe (generous: a clock that
#: is hours off must not make a live probe look stale).
_PROBE_DEBRIS_AGE_S = 6 * 3600


#: The exact shape of a probe's name: ``<prefix><pid>-<time_ns>``.  A prefix alone also matched a
#: person's own ``.grs-clock-probe-notes`` at the source root, which was then left out of every
#: snapshot and, on a share, deleted by the next probe once six hours old (review dfd2269, fable-E2).
_CLOCK_PROBE_NAME = re.compile(re.escape(_PROBE_PREFIX) + r"\d+-\d+")


def is_clock_probe_debris(rel: str) -> bool:
    """True for a probe file at the source root, which never belongs in a snapshot."""
    return "/" not in rel and _CLOCK_PROBE_NAME.fullmatch(rel) is not None


def _probe_fs_clock(directory: Path) -> int | None:
    """The filesystem's own "now", from a file created and removed at once; ``None`` if it cannot be."""
    try:
        for stale in directory.glob(_PROBE_PREFIX + "*"):
            if _CLOCK_PROBE_NAME.fullmatch(stale.name) is None:
                continue
            try:
                if abs(time.time() - stale.stat().st_mtime) > _PROBE_DEBRIS_AGE_S:
                    stale.unlink()
            except OSError:
                pass
    except OSError:
        pass
    name = directory / f"{_PROBE_PREFIX}{os.getpid()}-{time.time_ns()}"
    try:
        fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError:
        return None
    try:
        os.close(fd)
        return os.stat(name).st_mtime_ns
    except OSError:
        return None
    finally:
        try:
            os.unlink(name)
        except OSError:
            pass


#: The racy window used where the clock cannot be trusted to be this machine's:
#: a share that cannot be probed, or a different device under the source.  A
#: file edited within this long of being hashed is hashed again (a cost), so a
#: clock that is off by less than this cannot hide an edit (a risk).
_UNPROBED_WINDOW_NS = 3600 * 1_000_000_000


def fs_clock_probe(
    source: Path,
    *,
    is_network: Any = _is_network_fs,
    probe: Any = _probe_fs_clock,
    note: Any = print,
) -> tuple[int, bool]:
    """``(offset_ns, unprobed)``: the source filesystem's clock minus this machine's.

    ``unprobed`` is True on a network share whose clock could not be measured
    (no write access): the machine-clock rule is then the one thing known to be
    wrong there, so the caller widens the racy window instead of using it.

    The racy rule (D6) needs "now" in the clock that stamps the files.  On a
    local disk that is this machine's; on a share it is the server's, and a
    server running an hour behind makes every freshly edited file look old
    enough to trust -- a same-size edit within one timestamp granule then keeps
    its stale hash.  A probe file measures the difference; it is made only on a
    network filesystem, so a local source tree is never written to.
    """
    if not is_network(source):
        return 0, False
    before = time.time_ns()
    stamp = probe(source)
    if stamp is None:
        note("Note: the source is on a network share and its clock could not be measured "
             "(no write access); a file is trusted from the hash cache only when it is more "
             "than an hour older than its hash, and --rehash re-checks everything")
        return 0, True
    offset = int(stamp) - before
    return (0 if -_CLOCK_BEHIND_NOISE_NS < offset < _CLOCK_SKEW_NOISE_NS else offset), False


def manifest_snapshot_id(entries: list[dict[str, Any]]) -> str:
    """The derived id of a file list: path, size, mode and hash, never a time or user text."""
    ident = hashlib.sha256()
    for item in entries:
        ident.update(f"{item['path']}\0{item['size']}\0{item['mode']}\0{item['sha256']}\n".encode("utf-8", "surrogateescape"))
    return "p-" + ident.hexdigest()[:16]


def build_manifest(
    candidates: dict[str, payload_upload.Candidate],
    source: Path,
    cache: dict[str, dict[str, int | str]],
    min_size: int,
    *,
    quiet: bool = False,
    rule: str = "size",
    ratio: float | None = None,
    clock_offset_ns: int = 0,
    racy_window_ns: int | None = None,
    root_dev: int | None = None,
    checkpoint: Callable[[dict[str, dict[str, int | str]]], None] | None = None,
) -> tuple[dict[str, Any], dict[str, dict[str, int | str]]]:
    """Hash every payload file; return ``(manifest, updated cache)``.

    ``checkpoint`` receives the cache so far about once a minute, so a pass that
    is killed (not merely interrupted) keeps what it hashed: a 131 GiB tree takes
    minutes to hash and the result is only useful as a whole.

    ``clock_offset_ns`` is the source filesystem's clock minus this machine's
    (:func:`fs_clock_probe`).  The racy rule compares a file's mtime with the
    moment it was hashed, and an mtime is written by the *filesystem's* clock, so
    the moment is recorded in that clock's domain.  ``racy_window_ns`` is how much
    older than its hash a file must be to be trusted; a file on a device other
    than ``root_dev`` (a mount under the source) gets the wide window, because
    its clock was not probed.  The cache key also holds the device and the
    inode change time, so an in-place edit that puts the old mtime back (which
    still moves ``ctime``) is a new file, not a trusted one.
    """
    from . import payload_restore
    from . import payload_upload
    from . import remote_ops
    entries: list[dict[str, Any]] = []
    fresh: dict[str, dict[str, int | str]] = {}
    total = len(candidates)
    stale = 0
    # Files whose filesystem reports no change time distinct from the mtime
    # (the FAT family; any volume that answers the query with the mtime).
    coarse: set[str] = set()      # counted once per file: ``vouched`` runs twice for each

    def vouched(rel: str) -> tuple[dict[str, int | str], bool]:
        """The cache entry for *rel* and whether it may stand in for a fresh hash."""
        size, mtime_ns, _mode, ino, *rest = candidates[rel]
        dev = rest[0] if rest else None
        ctime_ns = rest[1] if len(rest) > 1 else None
        old = cache.get(rel)
        if not isinstance(old, dict):
            old = {}    # a cache that was edited or damaged: hash afresh (review c305b0a, fable-S2-6)
        hashed_at = old.get("at")
        window = payload_upload._RACY_WINDOW_NS if racy_window_ns is None else racy_window_ns
        if root_dev is not None and dev is not None and dev != root_dev:
            window = max(window, _UNPROBED_WINDOW_NS)
        if mtime_ns % 1_000_000_000 == 0:
            # A whole second is a coarse clock (FAT's two seconds, HFS+'s one):
            # an edit can share the stamp of the one that was hashed, so the
            # margin doubles rather than the entry being distrusted forever,
            # which re-read the whole tree on every run of such a volume.
            window *= 2
        # Windows' FAT driver reports a change time of 0 rather than the mtime
        # (review 06cc623, gemini E2): no change time either way.
        if ctime_ns is not None and payload_guards.change_time_is_not_its_own(ctime_ns, mtime_ns):
            # The filesystem has no change time of its own: the FAT family
            # keeps one timestamp in the directory entry, and a volume or API
            # that reports the modification time back as the change time does
            # the same.  A same-size in-place rewrite with the mtime put back
            # then leaves *every* field of the key unchanged and the cache
            # vouches for the old hash (measured on vfat, REVIEW.iq3_s D2).
            # Treat it like an unprobed share: the one-hour margin, so a
            # scheduled run in steady state re-hashes nothing but an edit
            # inside the hour cannot hide.
            window = max(window, _UNPROBED_WINDOW_NS)
            # On ext4 a file that was only written has two equal times as well, and the note called that disk FAT (W651).  The FAT family counts in steps of
            # 10 ms at the finest.  A share that repeats a finer time cannot be told from ext4: it has the margin, without the note.
            if ctime_ns <= 0 or mtime_ns % 10_000_000 == 0:
                coarse.add(rel)
        trusted = (
            old.get("size") == size
            and old.get("mtime_ns") == mtime_ns
            and old.get("ino") == ino
            and isinstance(old.get("sha256"), str)
            and isinstance(hashed_at, int)
            and mtime_ns < hashed_at - window
            # A timestamp taken in this machine's clock says nothing about a
            # skewed share's, so it cannot vouch for a file there.
            and (not clock_offset_ns or old.get("fs") is True)
            # ctime and device are new to the key: an entry written before them
            # adopts the current values (below); one that has them must match.
            and (ctime_ns is None or old.get("ctime") in (None, ctime_ns))
            and (dev is None or old.get("dev") in (None, dev))
        )
        return old, trusted

    # What will really be read, so the progress line's rate and estimate describe
    # the hashing and not the files the cache vouches for.
    to_hash = 0 if quiet else sum(
        candidates[rel][0] for rel in candidates if not vouched(rel)[1]
    )
    hashed = [0]
    started_at = time.monotonic()
    pulse = [started_at, started_at]       # when the last progress line / checkpoint went out
    order = sorted(candidates)
    position = {rel: n for n, rel in enumerate(order, 1)}
    meter = climb._ByteMeter()
    cancel = threading.Event()
    lock = threading.Lock()
    todo: list[str] = []
    modes: dict[str, str] = {}          # as they were when the bytes were read, not at the walk before it
    gone: list[str] = []          # not there when they were to be read
    renumbered = 0
    for rel in order:
        size_now, mtime_now, _mode, ino_now, *rest = candidates[rel]
        dev = rest[0] if rest else None
        ctime_ns = rest[1] if len(rest) > 1 else None
        old, trusted = vouched(rel)
        if trusted:
            fresh[rel] = dict(old)
            if ctime_ns is not None:
                fresh[rel]["ctime"] = ctime_ns
            if dev is not None:
                fresh[rel]["dev"] = dev
        else:
            had_hash = isinstance(old.get("sha256"), str)
            stale += had_hash
            # Size and stamp unchanged, the inode not: a volume that renumbers its files
            # (FAT and exFAT on a remount, a replug or a trimmed cache, measured; any copy
            # to another disk) makes every cached hash look new (ROADMAP Z43).
            renumbered += (had_hash and old.get("size") == size_now
                           and old.get("mtime_ns") == mtime_now
                           and old.get("ino") is not None and old.get("ino") != ino_now)
            todo.append(rel)

    def hash_one(rel: str) -> None:
        if not quiet:
            with lock:
                print(f"hashing [{position[rel]}/{total}] {rel} ({remote_ops.human_bytes(candidates[rel][0])})", flush=True)
        started = time.time_ns() + clock_offset_ns
        try:
            # Looked at again, and the size is that of the bytes read: the walk may be hours old, and it saw a copy that was still growing.  Its size beside this hash was a
            # snapshot that no restore could complete (W672).
            st = os.lstat(payload_restore.extended_path(source / rel))
            if not stat.S_ISREG(st.st_mode):
                raise FileNotFoundError
            ctime_ns = payload_guards.change_time_ns(source / rel, st)          # before the read: Windows is asked again for it, and a change after the read must not stand beside this hash
            digest, size = payload_upload.hash_and_size(source / rel, meter, cancel)
        except (FileNotFoundError, NotADirectoryError):
            with lock:
                gone.append(rel)
            return
        except OSError as exc:
            raise common.SnapshotError(f"{rel} cannot be looked at ({exc}); run again") from None
        except common.SnapshotError:
            if prewrite.lstat_says(source / rel) != "gone":
                raise
            with lock:
                gone.append(rel)
            return
        entry: dict[str, int | str] = {
            "size": size, "mtime_ns": payload_upload.payload_mtime(st.st_mtime_ns), "ino": st.st_ino, "sha256": digest, "at": started, "dev": st.st_dev,
        }
        if ctime_ns is not None:
            entry["ctime"] = ctime_ns
        if clock_offset_ns:
            entry["fs"] = True
        with lock:
            fresh[rel] = entry
            modes[rel] = payload_upload.payload_mode(st.st_mode)
            hashed[0] += size
            now = time.monotonic()
            if not quiet and now - pulse[0] >= payload_upload._PULSE_SECONDS:
                pulse[0] = now
                print(payload_upload._progress_line(hashed[0], to_hash, now - started_at, "hashed"), flush=True)
            if checkpoint is not None and now - pulse[1] >= payload_upload._CHECKPOINT_SECONDS:
                pulse[1] = now
                checkpoint({**cache, **fresh})

    hashing.run_hashing(
        todo, {rel: candidates[rel][0] for rel in todo}, hash_one, meter, cancel, quiet=quiet
    )
    # A program that saves by deleting and writing again makes a file absent for a moment.  Staging leaves every candidate to this pass, so one
    # that is back would be in neither place, and the snapshot would lack a file the source has (W574).
    back = sorted(rel for rel in gone if prewrite.lstat_says(source / rel) != "gone")
    if back:
        if checkpoint is not None:
            checkpoint({**cache, **fresh})
        raise common.SnapshotError(f"{len(back)} large file(s) were being replaced while the run read the tree (first: {back[0]}); no snapshot was made: run again")
    for rel in sorted(gone):
        print(f"Note: {rel} was deleted while the run read the tree; it is not in this snapshot", flush=True)
    for rel in (r for r in order if r in fresh):
        entries.append(
            {"path": rel, "size": fresh[rel]["size"], "mode": modes.get(rel, candidates[rel][2]), "sha256": fresh[rel]["sha256"],
             "mtime_ns": fresh[rel]["mtime_ns"]}
        )
    if coarse and not quiet:
        print(
            f"Note: {len(coarse)} file(s) are on a filesystem with no change time of its own "
            "(FAT/exFAT, or a volume that answers with the modification time); a cached hash "
            "for them is trusted only after an hour, and --rehash re-checks everything",
            flush=True,
        )
    if stale and not quiet:
        print(
            f"Note: {stale} file(s) were hashed again because their size, timestamp or inode "
            "changed since the last run (or are too recent to trust); a copy tool that resets "
            "timestamps does this to every file",
            flush=True,
        )
    if renumbered and not quiet:
        print(
            f"Note: {renumbered} file(s) were hashed again only because their inode number "
            "changed (size and modification time are the same). FAT and exFAT volumes renumber "
            "inodes when remounted or when the system trims its cache, and a copy to another "
            "disk changes them too; the contents are not in doubt, they were only read again",
            flush=True,
        )
    manifest = {
        "format": payload_upload.PAYLOAD_FORMAT,
        "snapshot": manifest_snapshot_id(entries),
        "min_size": min_size,
        "min_git_remote_seafile": payload_guards.PAYLOAD_MIN_TOOL,
        "rule": rule,
        "files": entries,
    }
    if rule == "auto" and ratio is not None:
        # Which cut-off produced this snapshot, recorded beside the rule it
        # belongs to: two machines whose cut-offs differ move files in the
        # 4-64 MiB band between git and the payload on alternate runs, and
        # the fresh-vault guard can only see the difference if it is here
        # (ROADMAP T6).  check_manifest_shape validates it.
        manifest["ratio"] = ratio
    return manifest, fresh
