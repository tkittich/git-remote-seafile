"""The settings a vault remembers between runs, and the remote and source found from them."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import TypedDict

from .. import git_util
from ..url import shell_quote, without_password
from . import common
from . import gitrun
from . import guards
from . import payload_guards
from . import vault_store
from . import remote_ops


def write_vault_setting(vault: Path, key: str, value: str) -> None:
    """Write one remembered setting; a failed write is an error, not a silent divergence.

    SNAPSHOT.md promises this for every remembered setting.  The payload writers used to ignore the return
    code, so a stale ``config.lock`` left ``--no-payload`` "remembered" with exit 0 and the next bare run
    moved large files back into git (review c305b0a, fable-S3-4).
    """
    proc = gitrun._run(
        ["git", "-C", str(vault), "config", key, value], env=git_util.c_messages_env(),          # `lock_hint` reads git's words (W675)
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        raise common.SnapshotError(
            f"could not update the vault's memory ({key}, rc={proc.returncode})\n{(proc.stderr or '').strip()}{gitrun.lock_hint(proc.stderr or '')}"
        )


def _read_config_key(git_dir: Path, key: str) -> str:
    """A single value out of the *vault's own* config, or ''.

    Kept for one-off reads and for tests; the snapshot path itself reads every
    key it needs in a single call via :func:`_read_local_config_map`.
    """
    proc = gitrun._run(
        ["git", "--git-dir", str(git_dir), "config", "--local", "--get", key],
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    return proc.stdout.strip()


def _read_local_config_map(repo: Path) -> dict[str, list[str]]:
    """Every key in a repository's *own* config, in a single git call.

    A run consults five keys in :func:`remembered_settings` and two more in
    :func:`ensure_identity`, and every ``git config`` is a separate process --
    about 125 ms on Windows, nearly all of it process start-up.  One
    ``--local --null --list`` answers them all at once.

    ``--null`` is what makes the output unambiguous: a value may itself contain
    a newline, so each pair is NUL-*terminated* rather than newline-separated.
    ``--local`` keeps the global, system and command-scope values out, which is
    the question every caller here is actually asking -- what does *this*
    repository remember?  ``-C`` rather than ``--git-dir`` because a source
    repository may use a ``.git`` *file* (a submodule or a linked worktree),
    which ``--git-dir`` cannot open.
    """
    signature = gitrun.config_file_signature(repo)
    kept = gitrun._CONFIG_READS.get(("local", str(repo)))
    if kept is not None and signature is not None and kept[0] == signature:
        return {k: list(v) for k, v in kept[1].items()}
    said = gitrun.ask_repository(repo, ["config", "--local", "--null", "--list"])
    if said is None:
        return {}
    found: dict[str, list[str]] = {}
    for entry in said.split("\0"):
        if not entry:
            continue
        key, sep, value = entry.partition("\n")
        if sep:
            found.setdefault(key, []).append(value)
    if signature is not None:
        gitrun._CONFIG_READS[("local", str(repo))] = (signature, {k: list(v) for k, v in found.items()})
    return found


#: Sentinel for :func:`remember_settings`: "this setting was suppressed for
#: *this* run -- leave whatever the vault remembers alone".  Distinct from
#: ``None``, which means "the setting is empty; clear it".
_UNSET = object()


def _same_config_value(stored: str, desired: str) -> bool:
    """Whether two spellings of the path-valued ``snapshot.source`` agree.

    git stores config values verbatim -- backslashes and all -- so a value
    written by this tool round-trips exactly.  The normalisation covers the
    other writers: a value typed into the config file by hand (or by a shell
    whose path mangling rewrites separators) may spell the same directory with
    ``/`` where this tool wrote ``\\``.  Only ``snapshot.source`` holds a
    filesystem path; for every other key a backslash is data, so they are
    compared literally (see :func:`remember_settings`).
    """
    return stored.replace("\\", "/") == desired.replace("\\", "/")


class _Remembered(TypedDict, total=False):
    """What a vault remembers, keyed exactly as :func:`remember_settings` writes it.

    ``total=False`` because a vault remembers only what it has been told: a
    fresh vault has written nothing, and a key stays absent until a run sets it.
    A ``TypedDict`` rather than ``dict[str, object]`` so that the resolution
    chain reads ``str | None`` / ``list[str] | None`` out of ``.get`` instead of
    ``object``, which is what the defaults are actually made of.
    """

    remote: str
    code_remote: str
    branch: str
    exclude: list[str]
    default_excludes: bool
    exclude_anchor: bool


def has_snapshots(git_dir: Path) -> bool:
    """Whether the vault has a branch, loose or packed."""
    return git_util.is_there(git_dir / "packed-refs") or any(path.is_file() for path in (git_dir / "refs" / "heads").rglob("*"))


def refuse_another_repository(vault: Path) -> None:
    """Refuse a git repository that no snapshot run made: ``<source>-vault`` can be the name of a clone of the person's own.  Its index was replaced by the source's files, what was staged in it
    was pruned, and the next ``git commit`` there recorded every file as deleted (W717).  A clone of a vault is one, and so is what a first run left that was stopped before its commit."""
    git_dir = vault / ".git"
    if not git_util.is_there(git_dir):
        return
    if git_dir.is_dir():
        config = _read_local_config_map(vault)
        if any(key.startswith("snapshot.") for key in config):
            return
        branches = git_util.lines(gitrun.git(git_dir, None, ["for-each-ref", "--format=%(refname)"], cwd=vault).stdout)
        if not branches and (config.get("core.quotepath") or not git_util.is_there(git_dir / "index") or [entry.name for entry in vault.iterdir()] == [".git"]):
            return          # the last: a --dry-run of an older version staged and wrote no setting; a vault's folder has no files of its own
        if any(re.fullmatch(rf"refs/(?:heads|remotes/[^/]+)/{re.escape(common.DEFAULT_BRANCH)}", name) for name in branches):
            return
        if branches and gitrun.git(git_dir, None, ["log", "--max-count=1", "--format=%H", *payload_guards.MADE_BY_A_RUN, "--all", "--"], cwd=vault).stdout.strip():
            return
    raise common.SnapshotError(f"{vault} is a git repository of your own and not a vault: no snapshot run made it. Nothing was changed. Name another folder for the vault with --vault")


def options_to_repeat(vault: Path) -> str:
    """What a new vault in the place of *vault* would not know, as a sentence: the folder is the only place that remembers it (W654)."""
    config = _read_local_config_map(vault)
    flags = [f"--exclude {shell_quote(value)}" for value in config.get("snapshot.exclude", []) if value]
    flags += ["--default-excludes"] if config.get("snapshot.defaultexcludes") == ["true"] else []
    flags += ["--no-payload"] if config.get("snapshot.payload") == ["0"] else []
    flags += [f"--code-remote {shell_quote(value)}" for value in config.get("snapshot.coderemote", []) if value]
    known = f" This one remembers: {' '.join(flags)}." if flags else ""
    return f"A new vault knows none of the settings: give every --exclude and other option again on its first run, or it uploads what they kept out.{known}"


def remembered_settings(vault: Path, source: Path) -> _Remembered:
    """What the vault remembers from its previous run, if anything.

    The vault is the bottom of the resolution chain, and it is also where every
    resolved choice is *written* at the end of a run -- so ``seafile_snapshot.py
    --source C:/code/app`` once, then ``seafile_snapshot.py`` with no arguments
    at all from any directory, does the same thing again.

    A vault belongs to exactly one source directory, so a mismatch here is a
    mistake worth stopping for rather than silently snapshotting the wrong tree
    into it.  Passing ``--vault`` and ``--source`` together *is* that mismatch,
    so the refusal names both and the flag that fixes it.
    """
    refuse_another_repository(vault)
    git_dir = vault / ".git"
    if not git_dir.is_dir():
        return {}

    config = _read_local_config_map(vault)

    def first(key: str) -> str:
        values = config.get(key)
        return values[0] if values else ""

    remembered_source = first("snapshot.source")
    if remembered_source:
        resolved = vault_store.expand_path(Path(remembered_source))
        if resolved != source.resolve():
            raise common.SnapshotError(
                f"this vault belongs to a different source directory:\n"
                f"  vault    : {vault}\n"
                f"  remembers: {resolved}\n"
                f"  this run : {source.resolve()}\n"
                f"A vault holds one linear chain of snapshots of one tree; "
                f"snapshotting a second tree into it would mix the two.\n"
                f"Point --source at the remembered directory, or give this tree "
                f"its own --vault."
            )

    elif not config.get("core.quotepath") and not any(key.startswith("remote.") for key in config) and has_snapshots(git_dir):
        # every run writes that key before its snapshot, so the file was emptied or replaced; a `git clone`, which another machine may start its vault from, names its remote
        raise common.SnapshotError(
            f"the settings of the vault {vault} are gone: it holds snapshots, and {git_dir / 'config'} remembers nothing, not what --exclude kept out of the backup. Nothing was changed. "
            f"Put that file back from a copy if there is one. If not, run: git -C {shell_quote(str(vault))} config snapshot.source {shell_quote(str(source.resolve()))} "
            "and then this command once with every --exclude and other option this backup had"
        )

    remembered: _Remembered = {}
    remote = first("snapshot.remote")
    if remote:
        remembered["remote"] = without_password(remote)
    code_remote = first("snapshot.coderemote")
    if code_remote:
        remembered["code_remote"] = code_remote
    branch = first("snapshot.branch")
    if branch:
        remembered["branch"] = branch
    excludes = [v for v in config.get("snapshot.exclude", []) if v]
    if excludes:
        remembered["exclude"] = excludes
    if first("snapshot.excludeanchor") == "true":
        remembered["exclude_anchor"] = True
    if first("snapshot.defaultexcludes") == "true":
        remembered["default_excludes"] = True
    return remembered


def remember_source_only(vault: Path, source: Path, vault_config: "dict[str, list[str]] | None") -> None:
    """Record which tree this vault holds, when it does not say yet (a ``--no-push`` run).

    A local-only run changes no remembered *choice*, but the source is the vault's identity, not
    a preference: left unrecorded, a vault that has only ever run with ``--no-push`` accepted a
    second tree on the same chain as a snapshot that deleted every file of the first (review
    134c8af, fable-E4).
    """
    if (vault_config or {}).get("snapshot.source"):
        return
    proc = gitrun._run(
        ["git", "-C", str(vault), "config", "--local", "snapshot.source", str(source)],
        text=True, encoding="utf-8", errors="surrogateescape", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        raise common.SnapshotError(
            f"could not record the vault's source (rc={proc.returncode}): {proc.stderr.strip()}"
        )


def _vault_remembers(vault: Path, source: Path) -> bool:
    """Whether ``vault`` already exists and records exactly ``source`` as its tree."""
    if not (vault / ".git").is_dir():
        return False
    stored = _read_local_config_map(vault).get("snapshot.source") or []
    return bool(stored) and _same_config_value(stored[0], str(source))


def _vault_memory(vault: Path) -> "tuple[str, str] | None":
    """``(remote, branch)`` as *vault* remembers them; ``None`` when it is no vault or never pushed."""
    if not (vault / ".git").is_dir():
        return None
    config = _read_local_config_map(vault)
    remote = (config.get("snapshot.remote") or [""])[0]
    if not remote or not config.get("snapshot.source"):
        return None
    return without_password(remote), (config.get("snapshot.branch") or [""])[0]


def remote_of_the_vault_here(named: "Path | None") -> "tuple[Path, str, str] | None":
    """``(vault, remote, branch)`` for a command that reads a remote and was given none: from the vault *named*, else from the
    one the current directory is, or belongs to as a source (a folder of the repository counts, as for a snapshot run)."""
    if named is not None:
        vaults = [vault_store.expand_path(named)]
    else:
        here = vault_store.expand_path(Path.cwd())
        folders = [here]
        root = repo_toplevel(here)
        if root is not None and root != here:
            folders.append(root)
        vaults = []
        for folder in folders:
            vaults.append(folder)
            beside = guards.default_vault_for(folder) if folder.name else None
            if beside is not None and _vault_remembers(beside, folder):          # a folder of that name may be another tree's
                vaults.append(beside)
    for vault in vaults:
        memory = _vault_memory(vault)
        if memory is not None:
            return vault, *memory
    return None


def _set_config(vault: Path, key: str, *args: str, ok_rc: tuple[int, ...] = (0,)) -> None:
    proc = gitrun._run(
        ["git", "-C", str(vault), "config", "--local", *args], env=git_util.c_messages_env(),
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.returncode not in ok_rc:
        # A silent failure here would leave the vault remembering a
        # previous run's settings while this run believes it has updated
        # them -- exactly the divergence the next bare run then trusts.
        raise common.SnapshotError(
            f"could not update the vault's memory ({key}, "
            f"rc={proc.returncode})\n{proc.stderr.strip()}{gitrun.lock_hint(proc.stderr)}"
        )


def remember_new_excludes(vault: Path, exclude: "list[str]", vault_config: "dict[str, list[str]]", *, derived: "list[str] | None", default_excludes: bool,
                          exclude_anchor: bool) -> None:
    """Add what this run leaves out to what the vault remembers, before the source is walked or the server asked.  The other settings wait for a complete run; an exclude that a failed or stopped run
    forgot was no longer there for the next one, a scheduled job with nothing typed, and it uploaded the private files for good (W699).  *vault_config* is kept in step."""
    stored = vault_config.setdefault("snapshot.exclude", [])
    new = [value for value in _typed_excludes(exclude, derived) if value not in stored]
    for key, wanted in (("snapshot.excludeanchor", bool(new) and exclude_anchor), ("snapshot.defaultexcludes", default_excludes)):          # the first says how the patterns are read
        if wanted and vault_config.get(key) != ["true"]:
            _set_config(vault, key, key, "true")
            vault_config[key] = ["true"]
    for value in new:
        _set_config(vault, "snapshot.exclude", "--add", "snapshot.exclude", value)
        stored.append(value)


def say_excludes_forgotten(exclude: "list[str]", vault_config: "dict[str, list[str]]", *, derived: "list[str] | None") -> None:
    """The excludes a person types take the place of the remembered ones.  Said before anything is stored: ``--exclude log.txt`` typed one day uploaded, for good and without a word, what
    ``--exclude private`` had kept off the server until then (W813)."""
    def key(value: str) -> str:
        return value.strip().replace("\\", "/").rstrip("/").lower()

    now = {key(value) for value in _typed_excludes(exclude, derived)}
    gone = [value for value in vault_config.get("snapshot.exclude", []) if value and key(value) not in now]
    if now and gone:
        print(f"Warning: the --exclude typed now takes the place of the ones this vault remembered, so this snapshot holds what only these left out: {', '.join(gone)}. "
              "To leave that out too, type every exclude each time you change them", file=sys.stderr, flush=True)


def refuse_excludes_added_since(vault: Path, known: "tuple[frozenset[str], bool]", exclude: "list[str]", *, derived: "list[str] | None", default_excludes: bool) -> None:
    """Stop when another run made the vault remember an exclude after this one read what it remembers: this run looked at the source without it, would upload for good what it keeps off the
    server, and then took it out of the vault's memory (W787).  Asked under the lock, before anything is stored."""
    now = _read_local_config_map(vault)
    came = [value for value in now.get("snapshot.exclude", []) if value and value not in known[0] and value not in _typed_excludes(exclude, derived)]
    if now.get("snapshot.defaultexcludes") == ["true"] and not known[1] and not default_excludes:
        came.append("--default-excludes")
    if came:
        raise common.SnapshotError(f"while this run looked at the source, another one made the vault remember more to leave out ({', '.join(came[:5])}). Nothing was stored; run it again")


def _typed_excludes(exclude: "list[str]", derived: "list[str] | None") -> "list[str]":
    """Only what a person typed, each once: what ``--default-excludes`` expanded to is worked out again on every run."""
    return list(dict.fromkeys(getattr(e, "typed", e) for e in exclude if e not in set(derived or ())))          # by the words: "/private" compares equal to "private" as a pattern (W721)


def remember_settings(
    vault: Path,
    source: Path,
    *,
    remote: object,
    code_remote: object,
    exclude: list[str],
    branch: str,
    vault_config: dict[str, list[str]] | None = None,
    derived: "list[str] | None" = None,
    default_excludes: bool = False,
    exclude_anchor: bool = False,
) -> None:
    """Persist the resolved choices into the vault's own config.

    Written with ``git config --local``, so it lives and travels with the vault
    and nothing is put in the user's global config.

    ``remote`` and ``code_remote`` accept three kinds of value: a string (the
    setting to remember), ``None`` (the setting is empty for this run -- clear
    what was remembered), or :data:`_UNSET` (the setting was *suppressed* for
    this run, e.g. by ``--no-push`` -- leave what the vault remembers alone, so
    a one-off local run does not unhook a scheduled job from its remote).

    *vault_config* is what this run read before the lock, never a new read: only what it held is taken away, so what another run adds meanwhile stays (W787).

    Only a value that actually *changed* is written, and a value that is being
    cleared is ``--unset-all``'d.  Re-writing every key on every run would be
    correct but wasteful: each ``git config`` is its own process, and a routine
    run has nothing new to say.  The five-and-more writes a first run makes
    collapse to none once the vault is settled -- measured on this machine, the
    config plumbing was a little over half of a run's subprocess calls.

    A single-valued key is set with a plain ``git config <key> <value>``, which
    replaces whatever was there; only a key that is being *emptied* needs the
    explicit ``--unset-all``.
    """
    settings: list[tuple[str, list[str], bool]] = [
        # (key, values this run, compare path-normalised)
        ("snapshot.source", [str(source)], True),
        ("snapshot.remote", [remote] if isinstance(remote, str) and remote else [], False),
        (
            "snapshot.coderemote",
            [code_remote] if isinstance(code_remote, str) and code_remote else [],
            False,
        ),
        ("snapshot.branch", [branch], False),
        # Repeated --exclude flags would otherwise persist the same pattern
        # twice; the stored list is what --default-excludes and the printed
        # report read back, so keep it a set of unique values in first-seen
        # order (SNAP-12).
        # Only what a person typed: what --default-excludes expanded to is worked out
        # again on every run, and the choice itself is the next key.
        ("snapshot.exclude", _typed_excludes(exclude, derived), False),
        ("snapshot.defaultexcludes", ["true"] if default_excludes else [], False),
    ]
    if exclude_anchor:             # never cleared by a run: only a person removes it
        settings.append(("snapshot.excludeanchor", ["true"], False))
    suppressed = {key for key, value in (("snapshot.remote", remote),
                                         ("snapshot.coderemote", code_remote))
                  if value is _UNSET}

    if vault_config is None:
        vault_config = _read_local_config_map(vault)

    def unchanged(stored: list[str], values: list[str], path_key: bool) -> bool:
        if len(stored) != len(values):
            return False
        if path_key:
            return all(
                _same_config_value(a, b) for a, b in zip(stored, values, strict=True)
            )
        return all(a == b for a, b in zip(stored, values, strict=True))

    # What a run adds is written before what it takes away, over all the keys: a run that is stopped in between leaves a vault that
    # remembers more than before, never less.  A list rewritten by clearing it first lost its excludes to a kill, and the next bare
    # run uploaded what they had kept off the server, for good (W573).
    removals: "list[tuple[str, ...]]" = []
    for key, values, path_key in settings:
        if key in suppressed:
            continue
        stored = vault_config.get(key, [])
        if unchanged(stored, values, path_key):
            continue
        if not values:
            # `--unset-all` exits 5 when the key is absent; that is not an error.
            removals.append((key, "--unset-all", key))
        elif len(values) == 1 and len(stored) <= 1:
            # A single value over a single (or absent) key: a plain set replaces
            # it.  This is the common shape, and one call instead of two.
            _set_config(vault, key, key, values[0])
        else:
            # Either several values now, or a multi-valued key being rewritten
            # -- git refuses to overwrite multiple values with one.
            for value in values:
                if value not in stored:
                    _set_config(vault, key, "--add", key, value)
            removals += [(key, "--unset-all", key, f"^{_as_pattern(old)}$") for old in dict.fromkeys(stored) if old not in values]
    for key, *args in removals:
        _set_config(vault, key, *args, ok_rc=(0, 5))


def _as_pattern(value: str) -> str:
    """*value* as the extended regular expression that ``git config`` matches values with, meaning itself."""
    return re.sub(r"[][\\.*^$+?{}()|]", r"\\\g<0>", value)


def source_seafile_remote(source: Path) -> str | None:
    """The one ``seafile://`` remote the source repository pushes to, if any.

    Deriving the vault's destination from the code remote is the most useful
    default available, because the two are almost always siblings -- the code
    library and its snapshot library, side by side.  It is only used when the
    *source* has exactly one such remote; two is ambiguous, and guessing wrong
    puts a whole-tree backup somewhere the user did not choose.
    """
    found: list[str] = []
    for _name, url in remote_ops.source_remote_urls(source):
        url = without_password(url)
        if url.lower().startswith("seafile://") and url not in found:
            found.append(url)
    if len(found) == 1:
        return found[0]
    return None


def derive_vault_remote(source: Path) -> str | None:
    """The natural Seafile destination for the vault of ``source``.

    ``seafile://code/myproject`` -> ``seafile://code/myproject-vault``: the same
    library and path, suffixed, so the backup sits beside the thing it backs up
    and is recognisably related to it.
    """
    # `git -C <subdir> config --local` finds the enclosing repository's remotes,
    # so a subfolder of /code/app would derive app-vault -- the vault of the
    # WHOLE tree -- adopt its chain as the base and push a snapshot of the
    # subfolder on top of it (seen: a 6807-file "deletion" diff).  The remote
    # names the repository's root, so only the root may derive from it.
    if not (source / ".git").exists():
        return None
    code = source_seafile_remote(source)
    if not code:
        return None
    return f"{code.rstrip('/') or code}-vault"


def no_remote_warning(source: Path) -> str:
    """What a run that has nowhere to push says, as a ``Warning:``.

    A backup that stays on the machine it protects is not one, and a scheduled
    job that exited 0 with one quiet line looked healthy for as long as nobody
    read its output.  As a ``Warning:`` it counts for ``--exit-warnings``.
    """
    several = len({u for _n, u in remote_ops.source_remote_urls(source) if u.lower().startswith("seafile://")}) > 1
    why = (
        "the source has several seafile:// remotes, so none was chosen"
        if several
        else "none was given or remembered, and the source has no seafile:// remote to derive one from"
    )
    return (
        f"Warning: no remote to push to ({why}), so this snapshot exists only on this "
        f"machine. Run once with --remote seafile://<library>/{source.name}-vault; the "
        "vault remembers it for later runs."
    )


def repo_toplevel(path: Path) -> Path | None:
    """The root of the git work tree that contains ``path``, or None.

    ``rev-parse --show-toplevel`` rather than looking for ``.git`` upwards: a
    linked worktree and a submodule keep ``.git`` as a file, and for a submodule
    the answer must be the submodule's own root, not the outer repository's.
    """
    if ".git" in path.parts:          # inside a repository's own folder there is no work tree to name
        return None
    top = (gitrun.ask_repository(path, ["rev-parse", "--show-toplevel"], of_the_work_tree=True) or "").strip()
    if not top:
        return None
    return Path(top).resolve()
