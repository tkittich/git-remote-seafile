"""Stages the source into the index of the vault, applies the excludes and writes the snapshot commit."""

from __future__ import annotations

import fnmatch
import os
import re
import sys
import unicodedata
from pathlib import Path
from typing import Any, Callable, NamedTuple

from .. import git_util
from . import common
from . import gitrun
from . import branches
from . import prewrite


#: How many paths to hand to a single ``update-index`` invocation.  A tree can
#: hold far more matches than one command line can carry, and Windows' limit is
#: the smallest of the platforms this runs on.
_INDEX_BATCH = 500


def exclude_matches(path: str, pattern: str) -> bool:
    """Whether ``path`` (a slash-separated index path) matches ``pattern``.

    Deliberately *not* ``git rm``'s pathspec semantics, which are the wrong
    shape here and fail silently.  A literal pathspec is anchored at the tree
    root, so ``--exclude node_modules`` removes the top-level ``node_modules/``
    and leaves ``packages/api/node_modules/`` in the snapshot -- measured on a
    tree holding ``node_modules/x.js``, ``pkg/node_modules/y.js`` and
    ``a/b/node_modules/z.js``, where it removed one of the three.

    The rule used instead is the one people expect:

    * the pattern as a path *prefix* -- ``--exclude packages/web/build``
      excludes everything under it, and matches case-insensitively so one
      command line excludes the same set on every platform;
    * ``fnmatch`` against the whole path, which is what makes a wildcard work
      (``*.pyc`` matches ``a/b/c.pyc``: fnmatch's ``*`` crosses ``/``); or
      * any single path *component* equal to the pattern (case-insensitively),
      which is what makes a bare name mean "a directory by that name, at any
      depth".

    Both sides are compared in Unicode Normalization Form C: a source holding a
    decomposed name (``cafe\\u0301.txt``, the spelling a macOS tool or an HFS+
    volume writes) against the composed pattern a user types does not match
    byte-for-byte, and the file sailed into the snapshot behind the user's back
    (REVIEW.iq3_s E3, reproduced on Linux).  The comparison already ignores
    case; normalisation is the same concession to humans typing patterns.
    """
    anchored = isinstance(pattern, prewrite.AnchoredExclude)
    # Only a typed pattern needs interpretation. Even whitespace and Unicode form
    # can distinguish two real folders, one of which the judge decided to keep.
    if anchored and not isinstance(pattern, prewrite.TypedAnchoredExclude):
        return path == pattern or path.startswith(pattern + "/")
    fold = str.lower
    pattern = pattern.strip().replace("\\", "/").rstrip("/")
    # ``./x`` and ``/x`` are read as ``x``; they matched nothing once, and the file was committed (S1-3).
    while pattern.startswith("./"):
        pattern = pattern[2:]
    pattern = pattern.lstrip("/")
    if not pattern:
        return False
    path = unicodedata.normalize("NFC", path)
    pattern = unicodedata.normalize("NFC", pattern)
    # A pattern naming a directory prefix (--exclude packages/web/build)
    # excludes everything inside it -- the more-precise spelling must exclude
    # at least as much as the bare name it refines (SNAP-03).
    if path == pattern or path.startswith(pattern + "/"):
        return True
    # Folded here, not by ``fnmatch``: its ``normcase`` folds on Windows and nowhere else, so
    # ``*.pyc`` excluded ``FOO.PYC`` on one platform only (review 134c8af, gemini-4-hydrogen-E3).
    if fnmatch.fnmatchcase(fold(path), fold(pattern)):
        return True
    # Wildcard patterns keep their fnmatch shape, so match the prefix form of
    # those too; the component check is exact (and case-sensitive both ways)
    # so a bare name still means "a directory by that name, at any depth".
    if any(ch in pattern for ch in "*?[") and fnmatch.fnmatchcase(fold(path), fold(pattern) + "/*"):
        return True
    parts = [fold(component) for component in path.split("/")]
    pattern_parts = [fold(component) for component in pattern.split("/")]
    # Multi-segment patterns match the path's leading components (the
    # prefix rule, case-insensitively); single-segment ones match any
    # component.
    if anchored or len(pattern_parts) > 1:
        return parts[: len(pattern_parts)] == pattern_parts
    return pattern_parts[0] in parts


#: every pattern that matched something in this run, so that one a person typed which did nothing can be named (``warn_unmatched``).  Cleared by the run.
MATCHED: "set[tuple[str, bool]]" = set()


def matched_key(pattern: str) -> "tuple[str, bool]":
    """What *MATCHED* holds for a pattern: its text and whether the tool found it (anchored to one folder), because ``build`` typed and ``/build`` found are two patterns (round 8, Opus F8)."""
    return str(pattern), isinstance(pattern, prewrite.AnchoredExclude)


def is_left_out(path: str, patterns: "list[str] | tuple[str, ...]") -> bool:
    """Whether any of ``patterns`` leaves ``path`` out.  All are tried, not only up to the first hit: a pattern is judged by whether it did anything."""
    hits = [pattern for pattern in patterns if exclude_matches(path, pattern)]
    MATCHED.update(matched_key(h) for h in hits)
    return bool(hits)


#: what a completed run already warned of, so the next one only notes it.  A file of its own in the vault's ``.git``, not a setting: a ``--no-push`` run writes no setting (round 8, R5-5a).
_NOTED = "seafile-unmatched-excludes"


def noted_unmatched(vault: Path) -> "list[str]":
    try:
        return (vault / ".git" / _NOTED).read_text(encoding="utf-8", errors="surrogateescape").split("\n")
    except OSError:
        return []          # nothing noted yet (or it cannot be read: the pattern is then warned about once more, which is the safe side)


def note_unmatched(vault: Path, typed: "list[tuple[str, str, bool]]") -> None:
    """After a completed run: remember which typed excludes matched nothing this time (one that matches again is news when it next does not)."""
    now = "\n".join(spelled for spelled, pattern, _new in typed if matched_key(pattern) not in MATCHED)
    if now == "\n".join(noted_unmatched(vault)) or not (vault / ".git").is_dir():
        return
    try:
        git_util.write_atomic(vault / ".git" / _NOTED, now.encode("utf-8", "surrogateescape"))
    except OSError as exc:
        print(f"Note: what was said about unmatched excludes could not be remembered ({exc}); the next run says it again")


def warn_unmatched(typed: "list[tuple[str, str, bool]]") -> None:
    """Name each ``--exclude`` of this command line, ``(as typed, as applied, new to this vault)``, that matched nothing: a typo there uploads what was
    meant to stay.  A **Warning** the first time (it counts under ``--exit-warnings``); once the vault remembers the pattern a Note, so that a
    standing command with a defensive exclude is not a failed job for ever."""
    beside = " (a folder another --exclude leaves out is not looked into)" if len(typed) > 1 else ""
    for spelled, pattern, new in typed:
        if matched_key(pattern) not in MATCHED:
            print(f"{'Warning' if new else 'Note'}: --exclude {spelled!r} matched nothing, so it left nothing out; check the spelling{beside}")


def drop_from_index(git_dir: Path, work_tree: Path, paths: list[str]) -> None:
    """Remove *paths* from the vault index, in batches.

    ``update-index --force-remove`` with NUL-separated paths on stdin, rather
    than one ``git rm`` per path: the matching is ours (see
    :func:`exclude_matches`), and batching keeps the argument list short -- a
    tree with a large ``node_modules`` holds far more paths than one command
    line can carry, and Windows' limit is the smallest of the platforms this
    runs on.
    """
    for start in range(0, len(paths), _INDEX_BATCH):
        batch = paths[start : start + _INDEX_BATCH]
        gitrun.git(
            git_dir,
            work_tree,
            ["update-index", "--force-remove", "-z", "--stdin"],
            cwd=work_tree,
            stdin="\0".join(batch) + "\0",
        )


def apply_excludes(git_dir: Path, work_tree: Path, excludes: list[str]) -> list[str]:
    """Drop index paths matching *excludes*; return what was dropped.

    This is the post-staging **safety net**, not the mechanism: staging already
    skips excluded paths (see :func:`stageable_paths`), so a non-empty return
    means a path reached the index that the pre-filter did not account for --
    worth knowing about, and worth not letting into a snapshot.
    """
    if not excludes:
        return []
    listing = gitrun.git(git_dir, work_tree, ["ls-files", "-z"], cwd=work_tree).stdout
    dropped = [
        path
        for path in listing.split("\0")
        if path and is_left_out(path, excludes)
    ]
    if dropped:
        drop_from_index(git_dir, work_tree, dropped)
    return dropped


#: What git prints (and exits 0 after) for a directory it cannot read.  An
#: unreadable *file* is an error and stops the run; an unreadable *directory*
#: is only this warning, and everything under it silently missing from the
#: snapshot is exactly the failure a backup must not have.
#: git cuts the line at 4,096 bytes, so one for a longer path has no end (W770).
_UNREADABLE_DIR = re.compile(r"could not open directory '(.*?)(?:': [^\n']*$|\n(?=warning: )|\Z)", re.M | re.S)


def unreadable_directories(*stderr_texts: "str | None") -> list[str]:
    """Directories git said it could not open, from the stderr of staging commands."""
    found: list[str] = []
    for text in stderr_texts:
        for match in _UNREADABLE_DIR.finditer(text or ""):
            path = match.group(1).rstrip("/\n")
            if path not in found:
                found.append(path)
    return found


def _changed_kind_since(work_tree: Path, entries: "list[str]", nested: "list[str]", retyped: "list[str]", repos: "list[str]", deleted: "set[str]") -> "set[str]":
    """The paths where a stored file became a folder, or a folder a file, after *entries* were listed: the old is dropped and the new is not among them, so neither was in the snapshot and
    nothing was said (W788).  The tree is listed again until this answers the same twice: a folder with nothing in it, or only what git cannot list, looks
    the same and costs one listing."""
    there = {*entries, *nested}
    folders = {path[:at] for path in there if path not in deleted for at, sign in enumerate(path) if sign == "/"}
    found = {path for path in retyped if path not in folders and path not in nested and path not in repos and path not in deleted}
    above = {path[:at] for path in deleted for at, sign in enumerate(path) if sign == "/"} - folders - there
    return found | {path for path in above if prewrite.is_no_folder(work_tree / path)}


class _Look(NamedTuple):
    """What one listing of the source said, for the next one."""
    changed: "set[str]"          # another kind than the listing had
    went: "set[str]"             # gone since the run began
    more_went: bool              # more than at the listing before
    told: bool                   # that no further listing is made for those


def stageable_paths(
    git_dir: Path,
    work_tree: Path,
    nested_out: "list[str] | None" = None,
    warnings_out: "list[str] | None" = None,
    seen: "tuple[_Look, ...]" = (),
    gone_before: "set[str] | None" = None,
) -> list[str]:
    """Every path ``git add -A -f .`` would consider, as the index spells it.

    ``ls-files -c -o`` *without* ``--exclude-standard``: ``-c`` is what is
    already staged and ``-o`` everything untracked **including ignored files**,
    which is exactly the set ``-f`` forces in -- adding ``--exclude-standard``
    would silently drop the ignored files that ``-f`` exists to capture.

    Two adjustments make the list safe to hand back as literal pathspecs (the
    git environment sets ``GIT_LITERAL_PATHSPECS=1``, so these names are never
    read as globs).  A nested repository is reported as ``nested/`` while the
    index records it as ``nested``, so the trailing slash goes.  And
    ``--deleted`` entries are dropped: they are in the index but gone from disk,
    and a pathspec naming a missing file makes ``git add`` fail outright ("did
    not match any files") rather than staging the deletion.

    *gone_before* is what was gone just before: a file that goes away while the tree is listed may have been renamed to where the listing had already been, and was
    then stored under neither name (W801), so the tree is listed again.
    """
    from . import embedded
    given = list(nested_out or [])
    listed = gitrun.git(git_dir, work_tree, ["ls-files", "-z", "-c", *embedded.untracked(git_dir)], cwd=work_tree)
    listing = listed.stdout
    if warnings_out is not None:
        warnings_out.extend(unreadable_directories(listed.stderr))
    deleted = set()
    for path in filter(None, gitrun.git(git_dir, work_tree, ["ls-files", "-z", "--deleted"], cwd=work_tree).stdout.split("\0")):
        said = prewrite.lstat_says(work_tree / path)          # git calls it deleted for any error, and its own look may be the only one that failed (W769)
        if said != "there":
            deleted.add(path.rstrip("/"))
        if said == "unreadable" and warnings_out is not None:
            warnings_out.append(path)
    went = deleted - gone_before if gone_before is not None else set()
    entries = [entry for entry in listing.split("\0") if entry]
    deleted.update(prewrite.behind_a_link(work_tree, entries))
    if nested_out is not None:
        # A trailing slash marks a directory with its own .git.  The caller
        # captures those by walking them; handing them to ``git add`` is what
        # failed for one with no commit.
        nested_out.extend(e.rstrip("/") for e in entries if e.endswith("/"))
        entries = [e for e in entries if not e.endswith("/")]
        retyped, repos, unknown = prewrite.retyped_to_directory(git_dir, work_tree)
        if warnings_out is not None:
            warnings_out.extend(path for path in unknown if path not in deleted)
        changed = _changed_kind_since(work_tree, entries, nested_out, retyped, repos, deleted)
        before = seen[-1] if seen else _Look(set(), set(), False, False)
        more_went, told = bool(went - before.went), before.told
        again = more_went
        if again and sum(look.more_went for look in seen) >= 3:          # a program that deletes all the time must not keep the run from ending
            if not told:
                told = True
                print(f"Note: files kept going away while the source was listed ({', '.join(sorted(went)[:5])}); one that was renamed in that moment is in the next snapshot", flush=True)
            again = False
        if again or changed and changed != before.changed:
            if sum(bool(look.changed) for look in seen) >= 5 and changed:
                raise common.SnapshotError(f"files keep becoming folders, or folders files, while the source is listed: {', '.join(sorted(changed)[:10])}. Nothing was stored; run it again when "
                                           "the program that writes there has ended, or leave them out with --exclude")
            nested_out[:] = given
            return stageable_paths(git_dir, work_tree, nested_out, warnings_out, (*seen, _Look(changed, went, more_went, told)), gone_before)
        if retyped:
            nested_out.extend(repo for repo in repos if repo not in deleted)          # behind a link now: not of this source
            entries = [e for e in entries if e not in set(retyped)]
    return [
        path
        for path in (entry.rstrip("/") for entry in entries)
        if path not in deleted
    ]


def _say_gone(paths: "list[str]") -> None:
    print(f"\nNote: {len(paths)} file(s) were there when the run listed the tree and not when it stored them, and are not in this snapshot under that name (first: {paths[0]}). "
          "If they were renamed or saved again meanwhile, this snapshot or the next one has them.")


def _leave_out_large(paths: "list[str]", is_large: "Callable[[str], bool]", stored_before: "set[str]", skip_changing: bool) -> "set[str]":
    """Those of *paths* that are large files now and were not when the run looked for them, which can be hours earlier: a download that finished meanwhile went into git's history for good, and
    the next run stored it a second time as a large file (W814, PAYLOAD.md R10).  A new one is left to the next snapshot; one that git already has would look deleted, so the run stops."""
    large = {path for path in paths if is_large(path)}
    grown = sorted(large & stored_before)
    if grown and not skip_changing:
        raise common.SnapshotError(f"{len(grown)} file(s) became large files while the run was in progress (first: {grown[0]}); no snapshot was made: run again")
    if large:
        print(f"\nWarning: {len(large)} large file(s) came while the run was in progress, after it had looked for them, and are not in this snapshot: {', '.join(sorted(large)[:5])}"
              + (f" and {len(large) - 5} more" if len(large) > 5 else "") + ". The next snapshot has them.", file=sys.stderr, flush=True)
    return large


def _not_stored(work_tree: Path, kept: "set[str]", indexed: "list[str]", folded: bool) -> "tuple[list[str], list[str]]":
    """The paths this run decided to store that are not in the index: those the disk does not say are gone, and those that are.

    The net under every step between the first listing and the index: a folder whose rights went away for a moment was in the first and not in the second, and its files were left out with
    exit 0 (W769)."""
    def key(path: str) -> str:
        path = unicodedata.normalize("NFC", path) if sys.platform == "darwin" else path          # one file there, whichever way it is spelled
        return prewrite.ignorecase_key(path) if folded else path

    there = {key(path) for path in indexed}
    missing = [path for path in sorted(kept) if key(path) not in there]
    gone = [path for path in missing if prewrite.lstat_says(work_tree / path) == "gone"]
    left = set(gone)
    return [path for path in missing if path not in left], gone


def _store_what_was_missed(git_dir: Path, work_tree: Path, kept: "set[str]", indexed: "list[str]", folded: bool) -> "list[str]":
    """Give what :func:`_not_stored` finds a second try, for a lock file or a journal comes and goes.  Returns the paths that cannot be read; one that can and is not stored ends the run."""
    from . import payload_restore
    missed, gone = _not_stored(work_tree, kept, indexed, folded)
    if gone:          # new in this run, so git's list of deleted files does not know it: it may have been renamed to where the listing had been (W801)
        _say_gone(gone)
    files = [path for path in missed if os.path.isfile(payload_restore.extended_path(work_tree / path)) and not os.path.islink(payload_restore.extended_path(work_tree / path))]
    if files:
        gitrun.git(git_dir, work_tree, ["update-index", "--add", "--remove", "-z", "--stdin"], cwd=work_tree, stdin="\0".join(files) + "\0", check=False)
        missed, _gone = _not_stored(work_tree, set(missed), gitrun.git(git_dir, work_tree, ["ls-files", "-z"], cwd=work_tree).stdout.split("\0"), folded)
    changed = [path for path in missed if prewrite.lstat_says(work_tree / path) == "there" and os.access(payload_restore.extended_path(work_tree / path), os.R_OK, **({"follow_symlinks": False} if os.access in os.supports_follow_symlinks else {}))]
    if changed:
        raise common.SnapshotError(f"{len(changed)} path(s) changed while the run was in progress (a file that became a folder or a link, or one that came and went), so they are not in the snapshot: "
                                   f"{', '.join(changed[:10])}. Run it again")
    return missed


def build_snapshot(
    git_dir: Path,
    work_tree: Path,
    parent: str | None,
    excludes: list[str],
    message: str,
    make_commit: bool = True,
    skip_paths: "frozenset[str] | None" = None,
    manifest: "dict[str, Any] | None" = None,
    embedded_report: "list[tuple[str, int]] | None" = None,
    record_mtimes: bool = False,
    staging_bytes: int = 0,
    skip_changing: bool = False,
    is_large: "Callable[[str], bool] | None" = None,
) -> tuple[str, str | None, list[str]]:
    """Stage the tree into the vault index and write a commit object.

    ``staging_bytes`` is the estimate of what staging will add to the object
    store; it only lets the heartbeat say how much is expected.

    Excluded paths are filtered out **before** staging.  ``git add -A -f .``
    reads, hashes and writes a loose object for every file in the tree and only
    then lets :func:`apply_excludes` drop the matching entries, so excluded bulk
    -- a 2 GB ``node_modules``, say -- is read, compressed and left in the
    object store on every run; and because the excluded paths never reach the
    index, the stat cache cannot help, so each run re-reads them (B2).  The file
    list is enumerated instead and the survivors handed to git, so an excluded
    path is never opened.  With no exclusions there is nothing to filter and the
    plain ``add`` is used unchanged.

    Returns ``(tree, commit, excluded)``, where ``commit`` is ``None`` when the
    tree is identical to ``parent`` -- an unchanged run should not pile up empty
    commits -- or when ``make_commit`` is false: a preview stops at the tree,
    because a commit would need an identity the preview has deliberately not
    written, and every report the preview prints is derived from the tree
    alone.  ``parent`` is passed in rather than read from the branch, because
    the caller may have just re-based on the remote tip.  The branch is *not*
    moved here: that is the caller's job, so a dry run can stop one step short.

    An embedded repository is captured as its files (:func:`inline_embedded_repositories`);
    each one is appended to ``embedded_report``.

    *is_large*: the rule for large files, asked again of every file git is about to be given (:func:`_leave_out_large`).
    """
    from . import embedded, payload_guards, mtimes, payload_manifest
    prewrite.release_links_that_became_files(git_dir, work_tree)
    reserved = payload_manifest.say_reserved_folder_files(work_tree)
    # A clock probe a killed run left at the root must not be captured.
    probe_debris = any(payload_manifest.is_clock_probe_debris(p.name) for p in work_tree.glob(payload_manifest._PROBE_PREFIX + "*"))
    # Windows: git follows a junction and the walks that decide payload and
    # embedded-repository capture do not, so the three would disagree about
    # what the tree is.  Paths behind a junction are left out and reported; that
    # needs the candidate list, hence the filtered route on Windows.
    behind_junction = embedded._junction_filter(work_tree) if os.name == "nt" else None
    seen = embedded.look_over(work_tree, lambda path: is_left_out(path, excludes), prewrite.stop_if_unlisted(work_tree, excludes))
    embedded.hide_junctions(git_dir, seen.junctions)
    drop_from_index(git_dir, work_tree, embedded.follow_the_disk(git_dir, work_tree))
    folders_not_text = embedded.say_names_that_are_not_text(seen.not_text)
    stored_before = set(index_paths(git_dir, work_tree)) if is_large or any(seen.repositories) else set()
    nested_before = embedded.nested_files(work_tree, seen.repositories, stored_before, excludes, skip_paths)          # before git lists the rest: a file that moves between the two is in one of the lists
    filtered = bool(is_large or excludes or skip_paths or reserved or probe_debris or behind_junction)
    excluded: list[str] = []
    unreadable, gone_before = prewrite.unstattable_entries(git_dir, work_tree)
    prewritten = False
    # After a pre-write the final add writes no object, so growth cannot show it
    # is alive; its limit follows the time the write pass took.
    stall: "float | None | gitrun._UnsetStall" = gitrun._UNSET_STALL
    # What the final add is still expected to write.  After a pre-write that is nothing:
    # the heartbeat extrapolates from growth, and growth near zero against the whole
    # tree's size read "at most 11h27m left" on a run that finished in two minutes.
    add_expects = staging_bytes
    if not filtered:
        wrote, spent = prewrite.prewrite_objects(git_dir, work_tree, expect_bytes=staging_bytes)
        prewritten = bool(wrote)
        if prewritten:
            stall = prewrite.stall_limit_after_prewrite(spent)
            add_expects = 0
        try:
            added = prewrite.add_retrying(lambda: gitrun.git(
                git_dir,
                work_tree,
                ["add", "-A", "-f", "."],
                cwd=work_tree,
                status="staging the tree",
                measure_dir=git_dir / "objects",
                expect_bytes=add_expects,
                stall_limit=stall,
            ))
            unreadable.extend(unreadable_directories(added.stderr))
        except common.SnapshotError as exc:
            # A directory with its own .git and no commit cannot be recorded
            # as a commit id; the filtered route captures its files instead.
            # So it does for a name git refuses (W402) and for a file that is a pipe now, which it names.
            if not any(reason in str(exc) for reason in ("does not have a commit checked out", "invalid path", "can only add regular files")):
                raise
            filtered = True
    folded = (filtered or manifest is not None) and gitrun.config_said(git_dir, work_tree, ["--bool", "core.ignorecase"], cwd=work_tree).strip() == "true"          # nothing else asks
    if filtered:
        nested: list[str] = []
        unaddressable: "set[str]" = set()
        candidates = stageable_paths(
            git_dir, work_tree, nested_out=nested,
            warnings_out=unreadable, gone_before=gone_before,
        )
        if behind_junction is not None:
            dropped = [p for p in candidates if behind_junction(p)] + [
                d for d in nested if behind_junction(d, True)
            ]
            if dropped:
                gone = set(dropped)
                candidates = [p for p in candidates if p not in gone]
                nested = [p for p in nested if p not in gone]
            embedded.say_junctions([p for p in dict.fromkeys([*seen.junctions, *dropped]) if not is_left_out(p, excludes)])
        if os.name == "nt":
            before = set(unreadable)
            candidates, nested = embedded.leave_out_unaddressable(candidates, nested, unreadable)
            unaddressable = before - set(unreadable)
        from . import payload_restore
        # git refuses these names, and a ``.gitmodules`` that is a link: left in, ``git add`` stopped every run (W402)
        refused = [path for path in candidates if payload_manifest.looks_like_git(path)
                   or path.rsplit("/", 1)[-1].lower() == ".gitmodules" and os.path.islink(payload_restore.extended_path(work_tree / path))]
        if refused:
            payload_manifest.say_reserved_by_git(refused)
            candidates = [path for path in candidates if path not in set(refused)]
        excluded = [path for path in candidates if is_left_out(path, excludes)]
        excluded_set = set(excluded)
        # Payload files are not excluded in the user's sense -- they are
        # recorded in the manifest and live on the server -- so they are
        # kept out of the index without being reported as excluded.
        # The two sides' Unicode forms are compared only for one file (macOS):
        # see payload_skip_matcher.
        skipped = embedded.payload_skip_matcher(work_tree, skip_paths)
        kept = [
            path for path in candidates
            if path not in excluded_set
            and not skipped(path)
            and not payload_manifest.is_reserved_folder(path)
            and not payload_manifest.is_clock_probe_debris(path)
        ]
        kept_set = set(kept)
        # Only the new and modified paths go to `add` (see paths_to_stage): the
        # rest of `kept` is already in the index, and listing it all made a run
        # on 222,000 files spend 22 minutes matching paths.
        listed_again: list[str] = []
        to_stage = prewrite.paths_to_stage(git_dir, work_tree, kept, listed_again) if kept else []
        unreadable.extend(folder for folder in listed_again if folder not in unaddressable)          # one of those is named already
        if is_large:
            large = _leave_out_large(to_stage, is_large, stored_before, skip_changing)
            to_stage, kept_set = [path for path in to_stage if path not in large], kept_set - large
        special = {path for path in to_stage if embedded._is_special_file(str(work_tree / path))}
        if special:          # it was a file when it was stored: git named it in its list still, and could not add it, in this run and every later one (W649)
            print(f"\nWarning: {len(special)} path(s) are a named pipe, a socket or a device now and are not in the snapshot: {', '.join(sorted(special)[:10])}")
            to_stage, kept_set = [path for path in to_stage if path not in special], kept_set - special
        if kept:
            print(
                f"staging: {len(to_stage)} of {len(kept)} path(s) are new or changed; "
                "the rest are already in the vault index",
                file=sys.stderr,
            )
        if to_stage and not prewritten:
            wrote, spent = prewrite.prewrite_objects(
                git_dir, work_tree, only=set(to_stage), expect_bytes=staging_bytes
            )
            if wrote:
                stall = prewrite.stall_limit_after_prewrite(spent)
                add_expects = 0
        if to_stage:
            # Respelled only for ``update-index`` (see staging_commands); the index is listed
            # only when that route is taken on a vault that folds case.
            commands, drop_first = prewrite.staging_commands(
                to_stage, work_tree, prewrite.index_entry_count(git_dir),
                spell=(lambda listed: prewrite.spell_like_index(listed, index_paths(git_dir, work_tree), work_tree))
                if folded else None,
            )
            if drop_first:
                kept_set -= set(drop_first)
                drop_from_index(git_dir, work_tree, drop_first)
                _say_gone(drop_first)
            for stage_args, stage_stdin in commands:
                def stage_once(a: list[str] = stage_args, i: str = stage_stdin) -> Any:
                    return gitrun.git(
                        git_dir,
                        work_tree,
                        a,
                        cwd=work_tree,
                        stdin=i,
                        status="staging the tree",
                        measure_dir=git_dir / "objects",
                        expect_bytes=add_expects,
                        stall_limit=stall,
                    )

                try:
                    added = prewrite.add_retrying(stage_once)
                    unreadable.extend(unreadable_directories(added.stderr))
                except common.SnapshotError as exc:
                    if "does not have a commit checked out" not in str(exc):
                        raise
                    raise common.SnapshotError(
                        "a directory in the source is a git repository with no commit, which git "
                        "refuses to add; --exclude the directory.\n" + str(exc)
                    ) from None
        # `git add` stages no deletion through a pathspec, and this index
        # persists between runs, so anything it still holds that is not in
        # `kept` -- a file deleted from the source, or one an exclude now
        # covers -- has to be dropped explicitly.
        indexed = gitrun.git(git_dir, work_tree, ["ls-files", "-z"], cwd=work_tree).stdout
        # Where git ignores case (Windows, macOS: core.ignorecase) the index keeps the
        # spelling it first met, so a new file in a directory renamed `d` -> `D` is
        # indexed as `d/new.txt` while the listing says `D/new.txt`.  Compared as
        # written, the file just staged was "stale" and was dropped, on every run.
        # The comparison is git's own (ASCII letters only, `ignorecase_key`):
        # `casefold` kept an indexed `STRASSE.txt` for a disk that holds only the
        # sharp-s spelling, a different file there.
        kept_known = {prewrite.ignorecase_key(p) for p in kept_set} if folded else kept_set
        stale = [
            path for path in indexed.split("\0")
            if path and (prewrite.ignorecase_key(path) if folded else path) not in kept_known
        ]
        stale += [p for p in embedded.case_twins(work_tree, kept) if p not in set(stale)]  # only ever one file twice
        if stale:
            drop_from_index(git_dir, work_tree, stale)
        unreadable.extend(_store_what_was_missed(git_dir, work_tree, kept_set, indexed.split("\0"), folded))
        # The pre-filter above is the mechanism; this is the net under it, so a
        # path that reached the index anyway is reported rather than shipped.
        missed = apply_excludes(git_dir, work_tree, excludes)
        if missed:
            excluded = sorted(set(excluded) | set(missed))
        extra_dirs = [
            d for d in nested
            if not is_left_out(d, excludes)
        ]
        left = [d for d in nested if d not in extra_dirs]
        if left:          # a nested repository an exclude covers was filtered here and named nowhere (review of the classes K)
            print(f"Note: {len(left)} nested repositor{'y' if len(left) == 1 else 'ies'} left out by an exclude, files and all: {', '.join(left[:5])}"
                  + (f" and {len(left) - 5} more" if len(left) > 5 else ""))
    else:
        extra_dirs = []
        embedded.drop_twin_spellings(git_dir, work_tree)

    # Embedded repositories: their files (the default), or their commit id.
    # Decided from the *directories* that hold a .git, not from gitlinks in the
    # index: from the second run on the index already holds the files, so a
    # gitlink-based test saw nothing and silently ignored the flag.  The walk
    # appends to ``unreadable``: git cannot warn about a directory inside a
    # repository it refuses to enter, so its stderr guard is blind there.
    embedded.handle_embedded_repositories(
        git_dir, work_tree, excludes, skip_paths,
        extra_dirs=extra_dirs, report=embedded_report,
        unreadable=unreadable, repositories=seen.repositories, before=nested_before,
        large=(lambda paths: _leave_out_large(paths, is_large, stored_before, skip_changing)) if is_large else None,
        folded=gitrun.config_said(git_dir, work_tree, ["--bool", "core.ignorecase"], cwd=work_tree).strip() == "true" if nested_before else False,
    )

    unreadable = [
        d for d in dict.fromkeys(unreadable)
        if not is_left_out(d, excludes) and not (folders_not_text and prewrite.lstat_says(work_tree / d) == "gone")
    ]
    if unreadable:
        raise common.SnapshotError(
            f"{len(unreadable)} path(s) could not be "
            "read, so what they are, or hold, "
            "is not in the snapshot:\n  "
            + "\n  ".join(unreadable[:10])
            + (f"\n  ... and {len(unreadable) - 10} more" if len(unreadable) > 10 else "")
            + "\nMake them readable, or leave them out on purpose with --exclude."
        )

    if record_mtimes:
        mtimes.record_mtimes_in_index(git_dir, work_tree, parent)

    if manifest is not None:
        payload_manifest.refuse_a_source_that_changed_shape(git_dir, work_tree, manifest, skip_paths or frozenset(), skip_changing, folded)
        payload_manifest.add_manifest_to_index(git_dir, work_tree, manifest)
    tree = gitrun.git(git_dir, work_tree, ["write-tree"], cwd=work_tree).stdout.strip()

    if not make_commit:
        return tree, None, excluded

    if parent:
        parent_tree = gitrun.git(
            git_dir, work_tree, ["rev-parse", f"{parent}^{{tree}}"], cwd=work_tree
        ).stdout.strip()
        if parent_tree == tree:
            return tree, None, excluded

    return tree, branches.commit_tree(git_dir, work_tree, tree, parent, payload_guards.with_tool_trailer(message)), excluded


def describe_tree(git_dir: Path, work_tree: Path, tree: str) -> tuple[int, int]:
    """Return ``(file_count, total_bytes)`` for a tree."""
    listing = gitrun.git(
        git_dir, work_tree, ["ls-tree", "-r", "-l", "--full-tree", tree], cwd=work_tree
    ).stdout
    count = 0
    total = 0
    for line in git_util.lines(listing):
        if not line.strip():
            continue
        count += 1
        meta = line.split("\t", 1)[0].split()
        if len(meta) >= 4 and meta[3].isdigit():
            total += int(meta[3])
    return count, total


def find_gitlinks(git_dir: Path, work_tree: Path, tree: str) -> list[str]:
    """Paths recorded as gitlinks -- embedded repositories whose contents are absent.

    ``git add`` records a directory that contains its own ``.git`` as a single
    reference to that repository's commit, and the commit is *not* copied.  A
    restore therefore produces a broken directory rather than the files, which
    is silent data loss in something sold as a full backup.
    """
    # ``-z``: without it a non-ASCII path comes back C-quoted under the default core.quotepath.
    listing = gitrun.git(git_dir, work_tree, ["ls-tree", "-r", "-z", tree], cwd=work_tree).stdout
    return [
        entry.split("\t", 1)[1]
        for entry in listing.split("\0")
        if entry.startswith("160000 commit ")
    ]


#: Names that mean "this file is a credential".  Matched against the basename,
#: except for the ones containing a slash, which are matched against the path.
SECRET_PATTERNS = (
    ".env",
    ".env.*",
    "*.env",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "id_rsa*",
    "id_dsa*",
    "id_ecdsa*",
    "id_ed25519*",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    "credentials",
    "credentials.json",
    "secrets.*",
    "*.secret",
    ".aws/credentials",
    ".ssh/*",
)


def find_secrets(paths: list[str]) -> list[str]:
    """Return the captured paths that look like credentials.

    The tool backs up ``.env`` and private keys quite happily -- that is what a
    *full* backup means.  But Git history is permanent, so the moment before the
    first push is the last moment the user can still choose a different remote.
    Saying so costs one line; not saying so is how secrets end up in a library
    someone else can read.

    A pattern with a slash (``.ssh/*``) names a location, not a filename, so it
    is matched against the whole path -- but anchored at any depth, not just
    the tree root: ``deploy/.ssh/known_hosts`` must be caught as readily as a
    top-level ``.ssh`` directory.

    Files of installed packages (``site-packages``, ``node_modules``) are not the
    user's credentials: certifi's ``cacert.pem`` is a public CA bundle, and a
    warning that cries wolf on every virtualenv teaches people to ignore it.
    """
    found: list[str] = []
    for path in paths:
        parts = path.split("/")
        if "site-packages" in parts[:-1] or "node_modules" in parts[:-1]:
            continue
        name = parts[-1]
        for pattern in SECRET_PATTERNS:
            if "/" in pattern:
                if fnmatch.fnmatchcase(path.lower(), pattern.lower()) or fnmatch.fnmatchcase(
                    path.lower(), f"*/{pattern}".lower()
                ):
                    found.append(path)
                    break
            elif fnmatch.fnmatchcase(name.lower(), pattern.lower()):
                found.append(path)
                break
    return found


#: The last ``index_paths`` answer, by the index file it was read from.  A run asked
#: for it three times over an index that had not changed (three ``ls-files`` of the
#: whole index, seconds each on a 222,910-file vault).  git replaces the index by
#: renaming a new file into place, so a write changes its identity and size or time.
_INDEX_LISTING: "dict[tuple, list[str]]" = {}


def index_paths(git_dir: Path, work_tree: Path) -> list[str]:
    """Every path staged in the vault's index."""
    try:
        info = (git_dir / "index").stat()
        key: "tuple | None" = (str(git_dir), str(work_tree), info.st_ino, info.st_size,
                               info.st_mtime_ns)
    except OSError:
        key = None
    if key is not None and key in _INDEX_LISTING:
        return list(_INDEX_LISTING[key])
    listing = gitrun.git(git_dir, work_tree, ["ls-files", "-z"], cwd=work_tree).stdout
    paths = [path for path in listing.split("\0") if path]
    if key is not None:
        _INDEX_LISTING.clear()
        _INDEX_LISTING[key] = list(paths)
    return paths


def source_tracked_paths(source: Path, excludes: "list[str] | None" = None) -> list[str]:
    """Paths the source's own git repository tracks (a plain folder: those of the repositories under it).

    Read-only (``ls-files`` writes nothing).  Used so that a *recommended*
    exclude never drops source the user has committed: ``build`` also names
    ``tools/build/make.py``.
    """
    from . import embedded
    if not gitrun.repository_at(source):
        return embedded.embedded_tracked_paths_walk(source, excludes=excludes)
    said = gitrun.ask_repository(source, ["ls-files", "-z"], of_the_work_tree=True) or ""
    # The walk too: the outer repository lists neither what it ignores nor what is below an untracked folder, and a repository there has
    # committed files of its own (a source that is a subfolder of a repository was asked through git alone, and they were excluded).
    return list(dict.fromkeys([p for p in said.split("\0") if p] + embedded.embedded_tracked_paths(source) + embedded.embedded_tracked_paths_walk(source, excludes=excludes)))


def excluded_summary(excluded: list[str], excludes: "list[str] | tuple[str, ...]" = (),
                     limit: int = 30) -> str:
    """What an exclude left out, by name: a count, then each excluded directory with its files.

    A count alone let ``--default-excludes`` drop a never-committed ``src/build``
    without the person ever seeing the name.  Each path is credited to the
    shallowest directory an exclude pattern matches (so ``node_modules`` is one line,
    not one per package), to the glob when a file matched one (``*.pyc``), and
    otherwise to its own directory.
    """
    def label(path: str) -> str:
        parts = path.split("/")
        for n in range(1, len(parts) + 1):
            prefix = "/".join(parts[:n])
            for pattern in excludes:
                if exclude_matches(prefix, pattern):
                    if n == len(parts) and any(ch in pattern for ch in "*?["):
                        return pattern
                    return prefix
        return "/".join(parts[:-1]) or path

    counts: dict[str, int] = {}
    for path in excluded:
        name = label(path)
        counts[name] = counts.get(name, 0) + 1
    lines = [f"excluded: {len(excluded)} path(s) left out:"]
    for name in sorted(counts)[:limit]:
        lines.append(f"  {name}  ({counts[name]} file(s))")
    if len(counts) > limit:
        lines.append(f"  ... and {len(counts) - limit} more")
    return chr(10).join(lines)


#: what this vault was already told about reproducible output it holds, so a standing job hears it once (a Warning) and then as a Note (round 8, the standing-job matrix)
_ADVISED = "seafile-snapshot-advised-junk"


def suggest_excludes(
    git_dir: Path, work_tree: Path, excluded: list[str], remember: bool = True
) -> list[str]:
    """Name reproducible junk that was captured, and how to leave it out.

    Deliberately a *suggestion* and not a default.  A snapshot is a backup; the
    one failure that cannot be forgiven is a backup that quietly omitted the file
    that mattered.  ``node_modules`` is reproducible and ``.env`` is not, and the
    tool cannot tell them apart -- so it captures everything, and points at what
    is merely bulky.

    Returns the patterns found (for testing); prints the advice.
    """
    from . import first_run
    listing = gitrun.git(
        git_dir, work_tree, ["ls-files", "-z"], cwd=work_tree
    ).stdout
    paths = [p for p in listing.split("\0") if p]
    found: list[str] = []
    # The advice names what the run's own judge (``first_run.why_kept``) would leave out and nothing else: a folder the run just kept is never advised, and a bare name is never advised
    # (it would drop a file of that name and every other folder of it).  Round 12, P3-2.
    names = first_run._DEFAULT_NAMES
    tracked = source_tracked_paths(work_tree)
    candidates: list[str] = []
    for path in paths:
        parts = path.split("/")
        for n in range(1, len(parts)):
            if parts[n - 1].lower() in names or (parts[n - 1] != "" and parts[-1] == "pyvenv.cfg" and n == len(parts) - 1):
                rel = "/".join(parts[:n])
                if rel not in candidates:
                    candidates.append(rel)
                break
    for rel in sorted(candidates):
        if not is_left_out(rel, excluded) and first_run.why_kept(work_tree, rel, tracked) is None:
            found.append(rel)
    if "*.pyc" not in excluded and any(p.lower().endswith(".pyc") for p in paths) \
            and not first_run.tracked_why(tracked, "*.pyc") and not first_run.folders_named_like(work_tree, "*.pyc"):
        found.append("*.pyc")
    if not found:
        return []
    flags = " ".join(f"--exclude {p!r}" for p in found)
    told = git_dir / _ADVISED
    try:
        before = set(told.read_text(encoding="utf-8", errors="surrogateescape").split("\n"))
    except OSError:          # unread, the advice is given once more
        before = set()
    label = "Warning" if set(found) - before else "Note"          # said before, and chosen again by running on: not a failed job every night
    if remember and git_dir.is_dir() and before != set(found):
        try:
            git_util.write_atomic(told, "\n".join(found).encode("utf-8", "surrogateescape"))
        except OSError as exc:
            print(f"Note: what was advised about build output could not be remembered ({exc}); the next run says it again")
    print(
        f"\n{label}: the snapshot includes reproducible build output that is "
        f"usually not worth\nbacking up.  Leave it out next time with "
        f"--default-excludes, or explicitly:\n  {flags}"
    )
    return found
