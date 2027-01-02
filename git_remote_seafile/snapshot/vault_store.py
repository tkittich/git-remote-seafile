"""Makes the vault repository and keeps its git settings right: the committer, exact bytes, and how the source folds case."""

from __future__ import annotations

import os
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

from .. import git_util
from . import common
from . import gitrun


def expand_path(path: Path) -> Path:
    """``path`` with ``~`` and ``~user`` expanded and resolved; an unknown user is a message, not a RuntimeError."""
    try:
        resolved = path.expanduser().resolve()
    except RuntimeError as exc:
        raise common.SnapshotError(f"cannot expand {path}: {exc}") from exc
    if os.name != "nt":
        return resolved
    typed = os.path.join(os.getcwd(), path.expanduser())
    if odd := git_util.opened_as_another(typed.removeprefix("\\\\?\\")):          # the neighbour's files went into the snapshot (W792)
        raise common.SnapshotError(f"{odd}: Windows cannot open a name that ends in a dot or a blank, and opens the one without it instead. Rename it where it was made (WSL or Linux)")
    # A source typed with the extended-length prefix stayed prefixed: the walks yield plain paths, and
    # ``relpath`` of a plain path from a prefixed root raised ValueError (a traceback; fable-G0.4).  Every
    # stat adds the prefix itself (``extended_path``), so the plain form is the one to carry.
    text, bs = str(resolved), chr(92)
    if text.startswith(bs * 2 + "?" + bs + "UNC" + bs):
        return Path(bs + text[7:])
    if text.startswith(bs * 2 + "?" + bs):
        return Path(text[4:])
    return resolved


def resolve_paths(source: Path, vault: Path) -> tuple[Path, Path]:
    source = expand_path(source)
    vault = expand_path(vault)

    if not source.is_dir():
        raise common.SnapshotError(f"source is a file, not a folder: {source}" if source.is_file() else f"source directory does not exist: {source}")
    if vault == source:
        raise common.SnapshotError("vault and source must be different directories")
    if source in vault.parents:
        raise common.SnapshotError(
            f"vault must live outside the source directory, or the snapshot "
            f"would swallow itself:\n  vault:  {vault}\n  source: {source}"
        )
    if vault in source.parents:
        raise common.SnapshotError(
            f"source must not live inside the vault:\n"
            f"  source: {source}\n  vault:  {vault}"
        )
    return source, vault


#: How long to wait before the one retry of a `git init` that failed silently.
_INIT_RETRY_SECONDS = 1.0


def ensure_vault(vault: Path, branch: str) -> Path:
    """Create the vault repository if it does not exist yet."""
    git_dir = vault / ".git"
    if git_dir.is_dir():
        return git_dir

    if vault.is_file():
        raise common.SnapshotError(f"the vault is a file, not a folder: {vault}. Move that file elsewhere, or name another folder with --vault")
    vault.mkdir(parents=True, exist_ok=True)
    for attempt in (1, 2):
        proc = gitrun._run(
            ["git", "init", "-q", str(vault)],
            text=True,
            encoding="utf-8",
            errors="surrogateescape",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        detail = (proc.stderr or proc.stdout).strip()
        # `git init` is safe to repeat.  Once, under the load of a full test run
        # on Windows, it exited 1 and printed nothing (ROADMAP W7); with nothing
        # said there is nothing to act on, so it is tried again after a pause.
        if proc.returncode == 0 or detail or attempt == 2:
            break
        time.sleep(_INIT_RETRY_SECONDS)
    if proc.returncode != 0:
        raise common.SnapshotError(
            f"git init failed in {vault} (rc={proc.returncode})\n"
            + (detail or "git printed nothing, even on a second try; another process (a virus "
               "scanner, a sync client) may be holding the directory. Run again.")
        )
    # Name the branch with `symbolic-ref`, not `git init -b`.  `-b` is Git 2.28
    # and this tool is documented to run on Git 2.20 (USER_GUIDE section 5); the
    # initial branch is only an unborn-HEAD symref, so pointing it is the same
    # operation on every version, and it keeps the documented floor honest
    # instead of raising it to match an implementation detail.  For the same
    # reason `init.defaultBranch` (also 2.28) cannot be the mechanism here.
    proc = gitrun._run(
        ["git", "-C", str(vault), "symbolic-ref", "HEAD", f"refs/heads/{branch}"],
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        raise common.SnapshotError(
            f"could not name the vault's initial branch {branch!r} "
            f"(rc={proc.returncode})\n{(proc.stderr or proc.stdout).strip()}"
        )
    return git_dir


def _config_key(key: str) -> str:
    """*key* as ``git config --list`` prints it: section and name lower case, a
    subsection as written."""
    section, dot, rest = key.partition(".")
    middle, dot2, name = rest.rpartition(".")
    if not dot:
        return key.lower()
    return f"{section.lower()}.{middle}.{name.lower()}" if dot2 else f"{section.lower()}.{rest.lower()}"


def _config(path: Path, key: str) -> str:
    """Read a git config value, with the usual global/system fallbacks.

    The last value of *key* across every scope, as ``git config --get`` answers --
    from one ``--null --list`` per directory, kept until a git call may write config
    (``_CONFIG_READS``).  A listing that fails falls back to asking for the key.
    """
    signature = gitrun.config_file_signature(path)
    cache_key = ("all", str(path))
    kept = gitrun._CONFIG_READS.get(cache_key)
    values = kept[1] if kept is not None and signature is not None and kept[0] == signature else None
    if values is None:
        listing = gitrun._run(
            ["git", "-C", str(path), "config", "--null", "--list"],
            text=True, encoding="utf-8", errors="surrogateescape",
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        if listing.returncode == 0:
            values = {}
            for entry in listing.stdout.split("\0"):
                if entry:
                    name, _sep, value = entry.partition("\n")
                    values[name] = value
            if signature is not None:
                gitrun._CONFIG_READS[cache_key] = (signature, values)
    if values is not None:
        return str(values.get(_config_key(key), "")).strip()
    proc = gitrun._run(
        ["git", "-C", str(path), "config", "--get", key],
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.returncode not in (0, 1) and path.is_dir() and gitrun.repository_at(path):          # read as unset, a vault that keeps large files in git would switch
        raise common.SnapshotError(f"git could not read the setting {key} of {path}: {(proc.stderr or '').strip()}")
    return str(proc.stdout).strip()


def ensure_identity(
    vault: Path,
    source: Path,
    vault_config: dict[str, list[str]] | None = None,
    write_identity: bool = True,
) -> None:
    """Give the vault a committer identity, inheriting the source repo's.

    A vault created by ``git init`` has none of its own, so it falls back to the
    global identity.  When that is missing too, ``commit-tree`` dies with a bare
    "Author identity unknown" -- so resolve it up front and prefer the source
    repository's own identity, which is whose code this is.

    Only the repositories' *own* config is consulted when deciding whether to
    inherit.  ``_config`` cannot be used for that decision: it reads through to
    the global file, so it reports an identity for a vault that has none, and
    the source repository is then never consulted.  That was a real bug -- the
    inheritance worked only in the test, which cleared the global config.

    Both configs are read in one call each (see :func:`_read_local_config_map`),
    and a value that is already correct is not rewritten -- the common case
    after the first run is that there is nothing to do.  Pass ``vault_config``
    (a map already read for this vault) to avoid a second read of it.
    """
    from . import run_settings
    if vault_config is None:
        vault_config = run_settings._read_local_config_map(vault)
    source_config = run_settings._read_local_config_map(source)
    for key in ("user.name", "user.email"):
        have = vault_config.get(key) or []
        if have and have[0]:
            continue
        inherited = (source_config.get(key) or [""])[0]
        if not inherited:
            # No local identity anywhere.  A global one is fine -- git resolves
            # it at commit time -- but if there is none either, fail here with
            # an actionable message rather than inside commit-tree.
            if _config(vault, key):
                continue
            raise common.SnapshotError(
                f"no git identity is configured for the vault.\n"
                f"Set one and retry:\n"
                f"  git -C \"{vault}\" config user.name  \"Your Name\"\n"
                f"  git -C \"{vault}\" config user.email \"you@example.com\""
            )
        if not write_identity:
            # A --dry-run validates the identity is resolvable without
            # writing any: a preview must not mutate the vault, but
            # surfacing a missing identity early is part of the preview.
            continue
        proc = gitrun._run(
            ["git", "-C", str(vault), "config", key, inherited],
            text=True,
            encoding="utf-8",
            errors="surrogateescape",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if proc.returncode != 0:
            raise common.SnapshotError(
                f"could not set {key} on the vault (rc={proc.returncode})\n"
                f"{(proc.stderr or proc.stdout).strip()}"
            )


BYTE_EXACT_MARKER = "* -text -filter -ident -working-tree-encoding"

BYTE_EXACT_ATTRIBUTES = (
    "# Written by seafile_snapshot.py.  The vault exists to hold byte-exact\n"
    "# copies of the source tree, so every path is marked non-text and\n"
    "# filter-free.  info/attributes has the highest precedence in Git's\n"
    "# attribute chain, so this outranks any .gitattributes in the source tree.\n"
    "#\n"
    "#   -text    end-of-line conversion, on add and on checkout.\n"
    "#   -filter  clean/smudge filters -- Git LFS above all.  Without this, a\n"
    "#            source 'filter=lfs' attribute makes `git add` store a ~130\n"
    "#            byte pointer instead of the file, and the real bytes are\n"
    "#            uploaded nowhere, because the vault has no LFS remote.\n"
    "#            Silent data loss in a tool whose job is a full backup.\n"
    "#   -ident   $Id$ keyword expansion.\n"
    "#   -working-tree-encoding\n"
    "#            a source '*.txt working-tree-encoding=UTF-16LE' makes `git add`\n"
    "#            store the file re-encoded as UTF-8, and a restore then differs\n"
    "#            from the original.\n"
    "* -text -filter -ident -working-tree-encoding\n"
)


def ensure_byte_exact(
    vault: Path,
    git_dir: Path,
    vault_config: dict[str, list[str]] | None = None,
) -> None:
    """Stop git from rewriting line endings inside the vault.

    Git for Windows ships ``core.autocrlf=true`` in its *system* config, so a
    freshly initialised vault converts LF to CRLF on checkout even though
    ``git config --global core.autocrlf`` reports nothing.  The stored blob is
    correct; the *restored* file is not -- and a backup whose restore differs
    from the original is not a backup.

    Both levers are pulled: the config, and an ``info/attributes`` override that
    outranks any ``.gitattributes`` in the source tree.

    The config values are only written when they are not already correct,
    so a vault that has been snapshotted before costs no *writes* here (one
    config read -- see :func:`_read_local_config_map`).  Reading the *local*
    config is what makes that safe: a global ``core.autocrlf`` is irrelevant,
    because the vault has to pin its own.
    """
    from . import run_settings
    if vault_config is None:
        vault_config = run_settings._read_local_config_map(vault)
    # core.longpaths is not a line-ending lever: Git for Windows refuses a path
    # over 260 characters unless it is set, and a deep source tree (or a restore
    # into a deep destination) would otherwise fail for a reason unrelated to
    # the data.  Harmless where the limit does not exist.
    # core.quotepath=false ensures international / UTF-8 filenames (e.g. Thai,
    # CJK, accented Latin) are displayed cleanly in git status and diff output
    # rather than C-quoted with octal escapes (\340\270...).
    # core.fsmonitor/core.untrackedCache: the vault inherits the *global*
    # config, and a global fsmonitor=true left a detached fsmonitor--daemon
    # watching the source tree after the tool exited (measured on Windows) --
    # the source is meant to be only ever read.  Both watchers are pinned off
    # for the vault's own commands; a user who wants them for their own git
    # still has them everywhere else.
    for key, wanted in (("core.autocrlf", "false"), ("core.safecrlf", "false"),
                        ("core.longpaths", "true"), ("core.quotepath", "false"),
                        ("core.fsmonitor", "false"), ("core.untrackedCache", "false")):
        # The map's keys are as `config --list` prints them, lower case: looking up
        # `core.untrackedCache` as written never matched, and every run rewrote it.
        have = (vault_config.get(_config_key(key)) or [""])[0]
        if have == wanted:
            continue
        gitrun.git(git_dir, vault, ["config", key, wanted], cwd=vault)

    # ``ls-files -v`` lowers the letter of an "assume unchanged" entry: git would never look at that
    # file again, whatever the configuration says now.
    listed = gitrun.git(git_dir, vault, ["ls-files", "-v", "-z"], cwd=vault).stdout
    marked = [line[2:] for line in listed.split("\0") if line[:1].islower()]
    if marked:
        gitrun.git(git_dir, vault, ["update-index", "--no-assume-unchanged", "-z", "--stdin"], cwd=vault,
            stdin="\0".join(marked) + "\0")

    attributes = git_dir / "info" / "attributes"
    attributes.parent.mkdir(parents=True, exist_ok=True)
    try:
        existing = attributes.read_bytes()          # as bytes: a person's own rules may be in any encoding, and they are kept
    except FileNotFoundError:
        existing = b""
    except OSError as exc:          # never written over unread
        raise common.SnapshotError(f"{attributes} cannot be read ({exc.strerror}), and the rules in it are to be kept: make it readable, then run again") from exc
    # Checked on the marker line, not on "-text": a vault created by an earlier
    # version carries only "* -text", and appending is safe because a later line
    # overrides an earlier one within the same attributes file.
    if BYTE_EXACT_MARKER.encode("utf-8") not in existing:
        git_util.write_atomic(attributes, existing + BYTE_EXACT_ATTRIBUTES.encode("utf-8"))          # half of it would hold the marker and not the rules (W629)


#: Set once a vault's index is known to have been staged byte for byte.
INDEX_CHECKED_KEY = "snapshot.indexchecked"


def _stored_with_another_size(git_dir: Path, source: Path) -> "tuple[list[str], bool]":
    """The staged files whose stored bytes are not as many as the file on the disk: a converted line ending, a git-lfs pointer, or simply a file that changed since (staging reads that one
    anyway).  Sizes only, so no file is opened: dropping the whole index instead made a large vault read for longer than the stall limit allows, and one locked file stop every run.
    The second answer is whether every file could be looked at."""
    from . import payload_restore

    staged: "dict[str, str]" = {}
    for record in gitrun.git(git_dir, source, ["ls-files", "-s", "-z"], cwd=source).stdout.split("\0"):
        head, tab, path = record.partition("\t")
        if tab and head[:6] in ("100644", "100755"):          # a symlink or a submodule is never converted
            staged[path] = head.split()[1]
    if not staged:
        return [], True
    specs = "".join(f"{sha}\n" for sha in sorted(set(staged.values())))
    stored: "dict[str, int]" = {}
    for line in gitrun.git(git_dir, source, ["cat-file", "--batch-check"], cwd=source, stdin=specs).stdout.split("\n"):
        words = line.split()
        if len(words) == 3:          # "<sha> missing" is for the staging and the commit to say
            stored[words[0]] = int(words[2])
    found, all_seen = [], True
    for path, sha in staged.items():
        try:
            size = os.lstat(payload_restore.extended_path(source / path)).st_size
        except (FileNotFoundError, NotADirectoryError, ValueError):          # deleted meanwhile, or the tool's own record, which no file on the disk holds
            continue
        except OSError:          # a folder that cannot be entered now: nothing is known of this file, so the check is not done yet
            all_seen = False
            continue
        if stored.get(sha, size) != size:
            found.append(path)
    return found, all_seen


def drop_index(git_dir: Path) -> None:
    """Take the vault's index away; nothing may read it first, for a damaged one is a reason to ask for this."""
    index = git_dir / "index"
    if index.exists():
        index.unlink()
        print("rebuilding the vault index: every git-stored file is re-read")


def rebuild_index_if_asked_or_due(vault: Path, git_dir: Path, source: Path, vault_config: "dict[str, list[str]]", *, asked: bool) -> None:
    """With ``--rebuild-index``, drop the vault's index, so that staging reads every file again: an edit that left the stat cache's fields untouched (a memory-mapped writer, a volume with
    no change time) is caught by the bytes.

    Once for a vault from before 0.12, forget only the files staged with other bytes than the disk holds: a preview that was a vault's first run staged before the vault was made
    byte-exact, and every run since kept what it staged (W369).
    """
    from . import stage

    if asked:
        drop_index(git_dir)
    index = git_dir / "index"
    if vault_config.get(INDEX_CHECKED_KEY):
        return
    again, all_seen = _stored_with_another_size(git_dir, source) if index.exists() else ([], True)
    if again:
        stage.drop_from_index(git_dir, source, again)
        print(f"reading {len(again)} file(s) again, once: they changed, or a `--dry-run` before the vault's first snapshot stored them converted")
    if all_seen:
        gitrun.git(git_dir, vault, ["config", INDEX_CHECKED_KEY, "true"], cwd=vault)


#: Off only in tests that set ``core.ignorecase`` by hand to run the folding code on a
#: case-sensitive disk; a real run always lets the source decide.
_SOURCE_CASE_PROBE = True


def _ascii_swapcase(name: str) -> str:
    return "".join(c.swapcase() if c.isascii() else c for c in name)


def source_folds_case(source: Path, limit: int = 64, max_folders: int = 2000) -> bool | None:
    """Whether the filesystem holding *source* treats ``a`` and ``A`` as one name.

    git sets ``core.ignorecase`` by probing the folder it initialises -- the vault --
    and the tool then staged the *source* by that answer.  A case-sensitive source
    (a folder WSL created under ``/mnt/c``, or one with Windows' per-directory flag)
    beside a vault on ordinary NTFS recorded one of ``d/x.txt`` and ``D/x.txt`` and
    exited 0 (review 06cc623, opus G1.1 and gemini G1.1).  So the source is asked: an
    entry whose name holds an ASCII letter is looked up with that letter's case
    flipped.  Two listed spellings, or a flipped name that does not resolve to the
    same file, mean case-sensitive.  ``None`` when no entry near the root has a
    letter to flip (then the vault's own answer stands).

    *limit* bounds the entries tried that have a letter to flip; names without one (a dated
    archive's ``2020/01``) are only queued, bounded by *max_folders* listings.  Counting them
    spent the whole limit before the first ``IMG_0001.jpg`` at depth three, the probe said
    nothing, the vault kept ``core.ignorecase=true`` and one file of every case pair was left
    out with exit 0 (review dfd2269, fable-G1.1).
    """
    from . import payload_restore
    folders = [source]
    seen = 0
    listed = 0
    while folders and seen < limit and listed < max_folders:
        listed += 1
        folder = folders.pop(0)
        try:
            with os.scandir(folder) as it:
                entries = list(it)
        except OSError:
            continue
        names = {entry.name for entry in entries}
        for entry in entries:
            flipped = _ascii_swapcase(entry.name)
            if flipped == entry.name:
                if entry.is_dir(follow_symlinks=False) and entry.name != ".git":
                    folders.append(Path(entry.path))
                continue
            seen += 1
            if flipped in names:
                return False
            # Only "the flipped name is not there" says case-sensitive.  Any other failure -- the
            # probed entry itself vanishing from a live source, a permission error, a name too
            # long for a Windows without long paths -- says nothing about case, so the next entry
            # is tried; the old catch-all set ``core.ignorecase=false`` on a folding source and
            # flipped it back on the next quiet run (review 9fe723f, fable-G1.2).
            try:
                mine = os.lstat(payload_restore.extended_path(Path(entry.path)))
            except OSError:
                continue
            try:
                theirs = os.lstat(payload_restore.extended_path(folder / flipped))
            except FileNotFoundError:
                return False
            except OSError:
                continue
            return os.path.samestat(mine, theirs)
    return None


def folder_with_case_pair(source: Path, excludes: "list[str] | tuple[str, ...]" = ()) -> "tuple[str, str, str] | None":
    """``(folder, name, other name)`` of the first folder under *source* that lists two names differing only in case.

    The probe above answers for the first folder it can ask.  On Windows and macOS one source can
    mix the two kinds (a folder WSL made, or one with the per-directory flag), and under
    ``core.ignorecase`` git records one file of such a pair and says nothing (EDGE_CASES P19,
    reproduced).  Names only, no file is read.  Compared as git compares them.
    """
    from . import payload_restore, prewrite, stage
    root = str(source)
    unlisted = prewrite.stop_if_unlisted(source, excludes)
    for dirpath, dirnames, filenames in payload_restore.walk_long(root, onerror=unlisted):
        rel = payload_restore.below(dirpath, root).replace(os.sep, "/")
        rel = "" if rel == "." else rel + "/"
        names: dict[str, str] = {}
        keep: list[str] = []
        # Excludes are asked about folders (to leave them unentered) and about a pair that was found,
        # not about every file: matching each name against each pattern doubled the walk.
        def left_out(name: str, here: str = rel) -> bool:
            return stage.is_left_out(here + name, excludes)

        for name, is_dir in [(d, True) for d in dirnames] + [(f, False) for f in filenames]:
            if name == ".git" or (is_dir and left_out(name)):
                continue
            # git precomposes names on macOS before it compares them.
            key = prewrite.ignorecase_key(name if name.isascii() else unicodedata.normalize("NFC", name))
            if key not in names:
                names[key] = name
            elif left_out(names[key]):
                names[key] = name
            elif not left_out(name):
                return rel.rstrip("/") or ".", names[key], name
            if is_dir:
                try:     # a junction is not followed, as git does not follow it
                    if git_util.leads_elsewhere(os.lstat(payload_restore.extended_path(Path(dirpath, name)))):
                        continue
                except OSError as exc:
                    unlisted(OSError(exc.errno, exc.strerror, os.path.join(dirpath, name)))
                    continue
                keep.append(name)
        dirnames[:] = keep
    return None


def _source_case_rule(source: Path, vault_config: dict[str, list[str]],
                      excludes: "list[str] | tuple[str, ...]") -> "tuple[bool | None, tuple[str, str, str] | None]":
    """``(does the source fold case, a pair found just now)``.

    Once a pair has been seen the vault stays case-sensitive: with one of the two deleted
    later, a vault that folded again would keep the deleted name in every snapshot.
    """
    if vault_config.get("snapshot.casepairs") == ["true"]:
        return False, None
    folds = source_folds_case(source)
    if folds is False:
        return False, None
    pair = folder_with_case_pair(source, excludes)
    return (False, pair) if pair else (folds, None)


def _case_pair_note(pair: "tuple[str, str, str]", preview: bool = False) -> str:
    folder, first, second = pair
    from . import prewrite
    if prewrite.ignorecase_key(first) != prewrite.ignorecase_key(second):          # a letter with its accent, stored in two ways
        return (f"Note: the folder {folder!r} holds two files called {first!r}, which differ only in how the accents are stored. Both are recorded. "
                "A macOS folder cannot hold both, so restore on Windows or Linux.")
    then = ("A real run records both, and the vault then keeps names apart by case. " if preview else
            "Both are recorded, and this vault keeps names apart by case from now on. ")
    return (f"Note: the folder {folder!r} holds both {first!r} and {second!r}, names that differ only "
            "in case. " + then +
            "An ordinary Windows or macOS folder cannot hold both, so restore into a case-sensitive one.")


def _config_bool(values: "list[str] | None") -> bool:
    """git's reading of a setting: the last value wins, ``true``, ``yes``, ``on`` and ``1`` are true in any case, and unset is false."""
    last = (values or [""])[-1].strip().lower()
    return last in ("true", "yes", "on", "1")


def note_case_rule_unapplied(vault: Path, source: Path,
                             vault_config: dict[str, list[str]] | None = None,
                             excludes: "list[str] | tuple[str, ...]" = ()) -> None:
    """A preview writes no config, so it cannot apply the source's case rule (AA9).

    Over a case-sensitive source and a fresh case-insensitive vault the real run sets
    ``core.ignorecase`` to false and records both ``d/x.txt`` and ``D/x.txt``; the
    preview stages by the vault's own answer and would count one.  Say so.
    """
    from . import run_settings
    if not _SOURCE_CASE_PROBE:
        return
    if vault_config is None:
        vault_config = run_settings._read_local_config_map(vault)
    folds, pair = _source_case_rule(source, vault_config, excludes)
    if pair:
        print(_case_pair_note(pair, preview=True), file=sys.stderr, flush=True)
    if folds is None:
        return
    wanted = "true" if folds else "false"
    # Unset is git's "false": a fresh vault on a case-sensitive volume has no key at all.
    if _config_bool(vault_config.get("core.ignorecase")) != folds:
        print("Note: A real run sets core.ignorecase to " + wanted + " for this source; "
              "the preview does not, so its file count may differ from the real run's.",
              file=sys.stderr, flush=True)


def say_if_modes_are_lost(vault_config: "dict[str, list[str]]") -> None:
    """A vault on a volume without permission bits (``/mnt/c``, exFAT) has ``core.filemode=false``: every script then restored without its execute bit, and nothing said so (W403)."""
    value = vault_config.get("core.filemode")
    if os.name != "nt" and value and not _config_bool(value):
        print("Warning: the volume the vault is on keeps no execute permission (git set core.filemode=false), so scripts in this snapshot restore as not executable. "
              "Keep the vault on a volume that does (--vault), or set 'git config core.filemode true' in it if that volume does after all.", file=sys.stderr, flush=True)


def ensure_case_rule(vault: Path, git_dir: Path, source: Path,
                     vault_config: dict[str, list[str]] | None = None,
                     excludes: "list[str] | tuple[str, ...]" = ()) -> None:
    """Set the vault's ``core.ignorecase`` to how the *source* folds names."""
    from . import run_settings
    if not _SOURCE_CASE_PROBE:
        return
    if vault_config is None:
        vault_config = run_settings._read_local_config_map(vault)
    folds, pair = _source_case_rule(source, vault_config, excludes)
    if pair:
        gitrun.git(git_dir, vault, ["config", "snapshot.casepairs", "true"], cwd=vault)
        vault_config["snapshot.casepairs"] = ["true"]
        print(_case_pair_note(pair), file=sys.stderr, flush=True)
    if folds is None:
        return
    wanted = "true" if folds else "false"
    current = vault_config.get("core.ignorecase")
    if not current or _config_bool(current) != folds:          # an unset key is written too, as before: the vault then says it
        gitrun.git(git_dir, vault, ["config", "core.ignorecase", wanted], cwd=vault)
