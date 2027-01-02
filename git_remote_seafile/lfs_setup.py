"""lfs_setup.py - ``git-remote-seafile lfs-setup``: point Git LFS at Seafile in this repository.

Git LFS needs four settings and the library name appears in one of them, so a
repository whose remote was renamed or moved kept transferring to the old
library until a large file was pushed.  This derives the destination from the
repository's own ``seafile://`` remote and writes the settings, the same way
every time.
"""

from __future__ import annotations

import os
import re
import unicodedata
import shutil
from dataclasses import dataclass
from pathlib import Path

from .git_util import GitError, run_git
from .report import CommandReport, Usage
from .url import mask_url, parse_seafile_url, without_password

_URL_KEY = re.compile(r"^remote\.(.+)\.(url|pushurl)$")
USAGE = "git-remote-seafile lfs-setup [<seafile://url>]"
AGENT = "lfs.customtransfer.seafile"
_A_SEAFILE_REMOTE = ("seafile://", "seafile::")
_SHELL_READS = re.compile(r"[\x00-\x7f](?<![A-Za-z0-9%+,\-./:@_~\[\]])")
#: The LFS address given to the seafile:// remotes of a repository that has others too.  Git LFS can select an agent for one remote only by that remote's LFS address
#: (``lfs.<url>.standalonetransferagent``), and it has no usable one for a seafile:// URL: it makes ``https://seafile///<library>...`` of it, so the key the guide advised, with the
#: server's own address, never matched and pushes failed (measured with git-lfs 3.8.1).  With an agent selected the address is never asked for anything; ``.invalid`` never resolves (RFC 2606).
SCOPE = "https://seafile.invalid"


def _git(*args: str) -> tuple[str, int]:
    out, _err, code = run_git(list(args))
    return out.decode("utf-8", "replace").strip(), code


def _setting(*args: str) -> str:
    """What ``git config <args>`` gives, empty when it is not set.  One that git could not read is an error: taken for "not set", it was written over (W720)."""
    value, code = _git("config", *args)
    if code not in (0, 1):
        raise RuntimeError(f"git could not read the setting {args[-1]}, so nothing more was changed; make `git config {' '.join(args)}` work, then run it again")
    return value


def repository_remotes() -> list[tuple[str, str]]:
    """``(remote name, url)`` for every fetch and push URL that git itself uses here: a remote may stand in an included file (W670)."""
    out, code = _git("config", "--get-regexp", r"^remote\..*\.(url|pushurl)$")
    if code not in (0, 1):          # "no remotes" would select the agent for every remote, GitHub too
        raise RuntimeError("git could not read this repository's remotes; make `git remote -v` work, then run it again")
    found = []
    for line in out.replace("\r\n", "\n").split("\n"):
        key, _, value = line.partition(" ")
        match = _URL_KEY.match(key)
        if match and value:
            found.append((match.group(1), value.strip()))
    return found


def _set(key: str, value: str) -> bool:
    """Set *key* locally; True when it changed.  An error when git, and so Git LFS, reads another value all the same: large files went there (W762)."""
    current, code = _git("config", "--local", "--get", key)
    changed = code != 0 or current != value
    if changed and _git("config", "--local", key, value)[1] != 0:
        raise RuntimeError(f"git config {key} failed; if the setting stands there more than once, run 'git config --local --unset-all {key}' and lfs-setup again")
    used = _setting("--get", key)
    if used != value:
        raise RuntimeError(f"{_another_wins(key, used)}, then run lfs-setup again")
    return changed


def _shown(value: str, quote: str = "'") -> str:
    """A setting as a message prints it.  The value holds more than an address, so a login in it cannot be cut out safely: it is not shown."""
    return "another value (not shown here, for it may hold a password)" if "@" in value or "%40" in value else f"{quote}{value}{quote}"


def _another_wins(key: str, used: str) -> str:
    return f"{key} is still {_shown(used)} for Git LFS, from a place that wins over .git/config, so large files may go somewhere else: {_unset_elsewhere(key)}"


def settings_that_lose() -> "list[str]":
    """What to say of each setting of the agent in ``.git/config`` that Git LFS does not use, for another one wins (W762)."""
    found = []
    for key in (f"{AGENT}.path", "lfs.standalonetransferagent", f"lfs.{SCOPE}.standalonetransferagent"):
        ours, used = _git("config", "--local", "--get", key)[0], _git("config", "--get", key)[0]
        if ours and used != ours:
            found.append(_another_wins(key, used))
    return found


def _args_used() -> str:
    """The agent's ``args`` as Git LFS reads them, from whichever file wins (W762)."""
    return _git("config", "--get", f"{AGENT}.args")[0]


def agent_args(url: str) -> str:
    """The ``args`` value that hands the agent *url* as one argument.

    git-lfs runs the agent through a shell (measured with git-lfs 3.8.1), so a space cut the address in two, ``$`` was
    expanded, also inside double quotes, and ``&``, ``(`` or ``'`` ended the command: large files went to another folder, or no push
    worked (T24, W584).  Every character a shell reads is therefore written as ``%XX``, which the address may hold anywhere in its path.
    """
    return f"lfs-transfer {_shell_safe(url)}"


def _shell_safe(url: str) -> str:
    """*url* with every ASCII character but letters, digits and ``%+,-./:@_~[]`` percent-encoded.  Doing it twice changes nothing, so two spellings of one address compare equal by it.
    Brackets hold an IPv6 address, where they must stay; a shell leaves them alone when no file matches, and none has such a name."""
    return _SHELL_READS.sub(lambda m: f"%{ord(m[0]):02X}", url)


def what_the_shell_changes(args: str) -> "str | None":
    """The address in an ``args`` value of an earlier version (or set by hand) that does not reach the agent as it is written, or ``None``."""
    url = url_from_args(args)
    quoted = args.rstrip().endswith('"')
    return url if re.search(r"[$`]" if quoted else r"[$`&;'()<>|*?#{}!\"\s]", url) else None


_WORDS = (re.compile(r"""(?:"[^"]*"|'[^']*'|[^"\s])+"""), re.compile(r"""(?:"[^"]*"|[^"\s])+"""))          # the second for a lone ' in a name (O'Brien)

_SPACE = re.compile(r"\s*")


def _command_of(args: str) -> "tuple[str, str] | None":
    """``(what stands before it, the address)`` of an ``args`` value that names ``lfs-transfer``; ``None`` for one that does not.
    Something stands before it where ``path`` was set by hand to a program that starts this one: ``-m git_remote_seafile`` for a Python (W588).  The word inside quotes is part of an address or a path."""
    args = args.strip()
    for words in _WORDS:
        at = 0
        while word := words.match(args, at):          # word by word, so that no odd value takes long
            if word[0] == "lfs-transfer" and (word.end() == len(args) or args[word.end()].isspace()):
                return args[:at], args[word.end():].lstrip()
            at = _SPACE.match(args, word.end()).end()          # type: ignore[union-attr]
    return None


def url_from_args(args: str) -> str:
    """The URL an ``args`` value written by :func:`agent_args` (or by hand) names."""
    command = _command_of(args)
    rest = (command[1] if command else args).strip()
    if len(rest) >= 2 and rest[0] == rest[-1] == '"':
        rest = rest[1:-1]
    return rest


def _unset(key: str) -> str:
    """How to take the setting *key* out: ``--unset`` reaches this repository's own file only."""
    if _git("config", "--local", "--get", key)[1] == 0:
        return f"run 'git config --unset {key}'"
    return _unset_elsewhere(key)


def _unset_elsewhere(key: str) -> str:
    return f"take it out of the file that 'git config --show-origin --get {key}' names"


def _is_seafile_remote(name: str, remotes: "list[tuple[str, str]]") -> bool:
    """Whether *name* resolves to a Seafile remote (including ``seafile::`` and ``url.<base>.insteadOf``)."""
    urls = [*(u for n, u in remotes if n == name), *_as_git_reads(name)]
    return bool(urls) and any(url.lower().startswith(_A_SEAFILE_REMOTE) for url in urls)


@dataclass(frozen=True)
class LfsConfig:
    """Single resolved view of this repository's remotes and Seafile Git LFS agent settings."""

    remotes: tuple[tuple[str, str], ...]
    seafile_urls: tuple[str, ...]
    ours: tuple[str, ...]
    others: tuple[str, ...]
    mixed: tuple[str, ...]
    global_agent: str
    args: str
    for_all_repositories: bool


def _effective_seafile_push_urls(remotes: "list[tuple[str, str]]") -> "tuple[str, ...]":
    """Effective push URLs for remotes configured with a literal ``seafile://`` address."""
    found: set[str] = set()
    for name, raw in remotes:
        if not raw.lower().startswith("seafile://"):
            continue
        out, code = _git("remote", "get-url", "--push", "--all", name)
        pushed = [line.strip() for line in out.replace("\r\n", "\n").split("\n") if line.strip()] if code == 0 else []
        seafile_pushed = [u for u in pushed if u.lower().startswith("seafile://")]
        found.update(seafile_pushed or [raw])
    return tuple(sorted(found))


def read_lfs_config(*, include_settings: bool = True) -> LfsConfig:
    """Resolve remotes (including ``seafile::`` and ``url.<base>.insteadOf``) and agent settings once for ``lfs-setup`` and ``doctor``."""
    remotes = repository_remotes()
    seafile_urls = _effective_seafile_push_urls(remotes)
    ours_list = sorted({n for n, _u in remotes if _is_seafile_remote(n, remotes)})
    ours = tuple(ours_list)
    ours_set = set(ours_list)
    others = tuple(sorted({n for n, _u in remotes if n not in ours_set}))
    mixed = tuple(sorted({n for n in ours_list if not all(a.lower().startswith(_A_SEAFILE_REMOTE) for a in _as_git_reads(n))}))
    global_agent = _setting("--get", "lfs.standalonetransferagent") if include_settings else ""
    args = _args_used() if include_settings else ""
    for_all = _for_all_repositories() if include_settings else False
    return LfsConfig(
        remotes=tuple(remotes),
        seafile_urls=seafile_urls,
        ours=ours,
        others=others,
        mixed=mixed,
        global_agent=global_agent,
        args=args,
        for_all_repositories=for_all,
    )


def ours_on_another(cfg: "LfsConfig | None" = None) -> "list[str]":
    """The remotes that keep the label of :func:`_select_for` though they are no ``seafile://`` ones (any more): their large files went to Seafile, or could not be pushed (W797)."""
    remotes = list(cfg.remotes) if cfg is not None else repository_remotes()
    ours_set = set(cfg.ours) if cfg is not None else {name for name, _u in remotes if _is_seafile_remote(name, remotes)}
    labelled = {name for name, _url in remotes if _git("config", "--local", "--get", f"remote.{name}.lfsurl")[0] == SCOPE}
    return sorted(name for name in labelled if name not in ours_set)


def _as_git_reads(name: str) -> "list[str]":
    """The addresses of the remote *name* after ``url.<base>.insteadOf``."""
    asked = (_git("remote", "get-url", *more, "--all", name) for more in ((), ("--push",)))
    return [line for out, code in asked if code == 0 for line in out.replace("\r\n", "\n").split("\n") if line]


def hook_without_lfs() -> "str | None":
    """What to say when this repository's pre-push hook is not the one of Git LFS: that hook is what uploads the large files, so a push left them in this clone only,
    and nothing said so (W761).  ``None`` when it is, and when there is no hook and no file is tracked yet: Git LFS puts its own there with ``git lfs track``."""
    shown, code = _git("rev-parse", "--git-path", "hooks/pre-push")          # it follows core.hooksPath
    if code != 0 or not shown:
        return None
    hook = Path(shown)
    try:
        said = hook.read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        if _git("grep", "-qE", "^[[:space:]]*[^#[:space:]].*filter=lfs", "--", ":(top,glob)**/.gitattributes")[1] != 0:
            return None
        return (f"there is no hook {shown}, and that hook is what uploads large files: a push leaves them in this clone only and does not say so. "
                "'git lfs install --local' puts it there, unless core.hooksPath says otherwise; then 'git lfs push --all <remote>' uploads what is missing")
    except OSError as ex:
        return f"the hook {shown} could not be read ({ex.strerror}), so whether a push uploads large files is not known"
    calls = re.search(rb"(?m)^(?![ \t]*#).*git[- ]lfs", said) is not None
    if calls and (os.name == "nt" or os.access(hook, os.X_OK)):
        return None
    why = "is not executable, so git does not run it" if calls else "does not name Git LFS"
    return (f"the hook {shown} {why}, and that hook is what uploads large files: unless something it starts runs 'git lfs pre-push', a push leaves them in this clone only and does not say so. "
            "'git lfs update --manual' shows the lines to add to it; then 'git lfs push --all <remote>' uploads what is missing")


def _select_for(names: "list[str]") -> "tuple[bool, list[str]]":
    """Select the agent for the remotes *names* and no other.  ``(changed, warnings)``; an LFS address set by hand is kept and named."""
    changed, warnings = _set(f"lfs.{SCOPE}.standalonetransferagent", "seafile"), []
    for name in names:
        by_hand = {}          # as git-lfs reads them: from an included file or the account's settings too (W678)
        for key in (f"remote.{name}.lfsurl", f"remote.{name}.lfspushurl"):
            own = _setting("--get", key)
            if own and own != SCOPE:
                by_hand[key] = own
        for key, own in by_hand.items():
            what = "the large files" if key.endswith(".lfsurl") else "pushed large files"
            warnings.append(f"{key} is {mask_url(own)}, so {what} of '{name}' go there and not to Seafile; if that is not meant, {_unset(key)} and run lfs-setup again")
        if f"remote.{name}.lfsurl" in by_hand:          # one for pushes only leaves the downloads to us
            continue
        changed = _set(f"remote.{name}.lfsurl", SCOPE) or changed
    return changed, warnings + address_for_every_remote()


def _agent_for(address: str) -> str:
    """The transfer agent Git LFS uses for an LFS *address*: git answers for a URL only, and for ``git@host:path`` or a folder it is the one for every remote (W821)."""
    agent, code = _git("config", "--get-urlmatch", "lfs.standalonetransferagent", address)
    return _git("config", "--get", "lfs.standalonetransferagent")[0] if code == 128 else agent


def address_for_every_remote() -> "list[str]":
    """What to say of an LFS address that wins over a remote's own, also one that a commit brought in ``.lfsconfig`` after lfs-setup ran (W811)."""
    warnings = []
    if _for_all_repositories():
        return []
    top, _ = _git("rev-parse", "--show-toplevel")
    for key in ("lfs.url", "lfs.pushurl"):
        value = (
            _git("config", "--get", key)[0]
            or (_git("config", "--file", f"{top}/.lfsconfig", "--get", key)[0] if top else "")
            or _git("config", "--blob", "HEAD:.lfsconfig", "--get", key)[0]
        )
        if value and not _agent_for(value):          # an agent selected for every remote, or for that address, wins over it
            warnings.append(f"{key} is {mask_url(value)} (git's settings or .lfsconfig), and Git LFS uses it for every remote, so large files go there and not to Seafile; "
                            "to send those of every remote to Seafile instead, run 'git config lfs.standalonetransferagent seafile'")
    return warnings


def hand_set_remote_lfs(cfg: "LfsConfig | None" = None) -> "list[str]":
    """Warn when a seafile:// remote has a hand-set remote.<name>.lfsurl or lfspushurl pointing elsewhere."""
    if _for_all_repositories():
        return []
    if cfg is not None:
        ours = list(cfg.ours)
    else:
        remotes = repository_remotes()
        ours = sorted({name for name, _u in remotes if _is_seafile_remote(name, remotes)})
    warnings: list[str] = []
    for name in ours:
        for key in (f"remote.{name}.lfsurl", f"remote.{name}.lfspushurl"):
            own = _setting("--get", key)
            if own and own != SCOPE:
                what = "the large files" if key.endswith(".lfsurl") else "pushed large files"
                warnings.append(f"{key} is {mask_url(own)}, so {what} of '{name}' go there and not to Seafile; if that is not meant, {_unset(key)} and run lfs-setup again")
    return warnings


def also_for_another(cfg: "LfsConfig | None" = None) -> "str | None":
    """What to say when the agent is selected for every remote and one is no ``seafile://`` one: taking out that remote's own label (:func:`ours_on_another`) stops nothing then (W810)."""
    global_agent = cfg.global_agent if cfg is not None else _git("config", "--get", "lfs.standalonetransferagent")[0]
    for_all = cfg.for_all_repositories if cfg is not None else _for_all_repositories()
    if global_agent != "seafile" or for_all:
        return None
    if cfg is not None:
        remotes = list(cfg.remotes)
        others = sorted({*cfg.others, *cfg.mixed})
        ours_set = set(cfg.ours)
    else:
        remotes = repository_remotes()
        others = sorted({name for name, _url in remotes if not all(url.lower().startswith(_A_SEAFILE_REMOTE) for url in _as_git_reads(name))})          # also one with a second address, to push to
        ours_set = {name for name, _u in remotes if _is_seafile_remote(name, remotes)}
    if others and set(others) <= ours_set:          # lfs-setup would select it again (W820)
        return (f"a remote with a seafile:// URL has another address too, {', '.join(others)}: its large files go to Seafile only, and a clone from the other address cannot get them. "
                "To keep them apart, give each address a remote of its own and run lfs-setup again")
    return (f"lfs.standalonetransferagent is 'seafile', which is for every remote, so the large files of {', '.join(others)} go to Seafile too, and a clone from there cannot get them. "
            f"If that is not meant, {_unset('lfs.standalonetransferagent')}, and lfs-setup again if there is a seafile:// remote") if others else None


def _compared(address: str) -> str:
    """*address* for a comparison with another: the settings hold it with or without the login git's configuration may still have in it (W711)."""
    return _shell_safe(without_password(address)).rstrip("/")


def stale_lfs_destination(cfg: "LfsConfig | None" = None) -> tuple[str, list[str]] | None:
    """``(configured, remotes)`` when this repository's LFS agent names a place none of its Seafile remotes does.

    The library is spelled twice -- in the remote and in ``lfs.customtransfer.seafile.args`` -- so a
    remote that was renamed or moved leaves large files going to the old library, and the first sign
    is a failed push of a large file.  ``None`` outside a repository, with no agent configured, with
    no ``seafile://`` remote to compare against, or when they agree.
    """
    _dir, code = _git("rev-parse", "--git-dir")
    if code != 0:
        return None
    args = cfg.args if cfg is not None else _args_used()
    for_all = cfg.for_all_repositories if cfg is not None else _for_all_repositories()
    if _command_of(args) is None or for_all:
        return None
    configured = url_from_args(args)
    remotes = list(cfg.seafile_urls) if cfg is not None else list(_effective_seafile_push_urls(repository_remotes()))
    if not remotes or _compared(configured) in map(_compared, remotes):
        return None
    return configured, remotes


def _for_all_repositories() -> bool:
    """One library for the large files of all of the account's repositories, in the account's settings: the person's own choice."""
    return _git("config", "--show-scope", "--get", f"{AGENT}.args")[0].startswith(("global", "system"))


def other_places(remotes: "list[tuple[str, str]]", url: str) -> "str | None":
    """What to say of the ``seafile://`` remotes that are not where the agent stores: a push to one leaves its large files at *url*, and nothing said so (W796)."""
    def key(address: str) -> "tuple[str | None, str, str]":
        try:
            place = parse_seafile_url(without_password(address))
        except ValueError:
            return None, address, ""
        return place.server_url, unicodedata.normalize("NFC", place.library_name), unicodedata.normalize("NFC", place.repo_path.strip("/"))
    here = key(url)
    away = sorted({f"{name} ({mask_url(u)})" for name, u in remotes if u.lower().startswith("seafile://") for there in [key(u)]
                   if there[1:] != here[1:] or None not in (there[0], here[0]) and there[0] != here[0]})
    if not away:
        return None
    return (f"Git LFS has one Seafile place in a repository, {mask_url(url)}: a push to {', '.join(away)} puts its large files there too and not beside the other files, "
            f"so a clone of that remote needs {mask_url(url)} as well. Keep both, or make a full second copy from a clone of its own, set up for that remote")


def away_from_the_agent(cfg: "LfsConfig | None" = None) -> "str | None":
    """:func:`other_places` for the agent this repository is set up with."""
    if cfg is not None:
        return None if cfg.for_all_repositories else other_places(list(cfg.remotes), url_from_args(cfg.args))
    return None if _for_all_repositories() else other_places(repository_remotes(), url_from_args(_args_used()))


def asked_by_ssh() -> "list[str]":
    """The ``seafile://`` remotes for which Git LFS first starts ``ssh``: without an LFS address of its own such a remote is taken for one of ssh, to a computer called ``seafile`` (W797)."""
    if _git("config", "--get", "lfs.sshtransfer")[0].lower() == "never" or _for_all_repositories():
        return []
    return sorted({name for name, url in repository_remotes() if re.match(r"(?i)seafile://(?!https?:)", url) and not _git("config", "--get", f"remote.{name}.lfsurl")[0]})


def lfs_agent_is_set() -> bool:
    """Whether Git LFS is told of this program in the repository we are in."""
    return _git("rev-parse", "--git-dir")[1] == 0 and _command_of(_args_used()) is not None


def broken_lfs_address() -> "str | None":
    """The address this repository's LFS agent is given in a form the shell changes (see :func:`what_the_shell_changes`)."""
    args = _args_used()
    return what_the_shell_changes(args) if _command_of(args) else None


def run_lfs_setup(rest: list[str]) -> int:
    report = CommandReport()
    positional = [a for a in rest if not a.startswith("-")]
    unknown = [a for a in rest if a.startswith("-")]
    if unknown or len(positional) > 1:
        return report.usage(Usage("", USAGE))
    _git_dir, code = _git("rev-parse", "--git-dir")
    if code != 0:
        report.error("lfs-setup configures the repository you are in, and this is not a git repository.")
        return report.finish()

    try:
        cfg = read_lfs_config(include_settings=False)
        remotes = list(cfg.remotes)
    except RuntimeError as ex:
        report.error(f"{ex}")
        return report.finish()
    seafile_urls = list(cfg.seafile_urls)
    if positional:
        url = positional[0]
        if not url.lower().startswith("seafile://"):
            return report.usage(Usage(f"'{mask_url(url)}' is not a seafile:// URL."))
    elif len(seafile_urls) == 1:
        url = seafile_urls[0]
    elif not seafile_urls:
        report.error(
            "this repository has no seafile:// remote to take the library from; "
            "pass the URL: git-remote-seafile lfs-setup seafile://<library>/<path>"
        )
        return report.finish()
    else:
        report.error(
            "this repository has several seafile:// remotes (" + ", ".join(map(mask_url, seafile_urls))
            + "); say which one holds the large files: git-remote-seafile lfs-setup <url>"
        )
        return report.finish()

    try:
        parse_seafile_url(url)          # what the agent would refuse is not written for it: it was, password and all (W809)
    except ValueError as exc:
        return report.usage(Usage(str(exc)))
    url = without_password(url)          # one taken from a remote holds it still, and git-lfs would put it on a command line (W705)
    if '"' in url:
        # No Seafile name holds one, and a value that ends with one is read as a quoted value of an earlier version.
        return report.usage(Usage(f"the URL {mask_url(url)} contains a double quote, which git-lfs "
                                  "cannot be handed intact."))

    previous = before = ""
    try:
        previous = _setting("--local", "--get", f"{AGENT}.args")
        # A path set by hand (an install that is not on PATH) is kept, and so is what its arguments start with.
        own_path = _setting("--local", "--get", f"{AGENT}.path")
        if own_path and own_path != "git-remote-seafile":
            report.note(f"keeping {AGENT}.path = {own_path}")
            command = _command_of(previous)
            if previous and command is None:
                report.error(f"{AGENT}.path is {own_path}, set by hand, and {AGENT}.args is {_shown(previous)}, which does not say where the address goes. "
                             f"Nothing was changed. Either end the arguments with 'lfs-transfer {_shell_safe(url)}', or let lfs-setup write both: "
                             f"run 'git config --local --remove-section {AGENT}' and lfs-setup again")
                return report.finish()
            before = command[0] if command else ""
            if before:
                report.note(f"keeping what {AGENT}.args starts with: {_shown(before.strip(), '')}")
        own_direction = _setting("--local", "--get", f"{AGENT}.direction")          # a direction set by hand is kept, as the path is (round 8, W167 row 9)
        if own_direction and own_direction != "both":
            report.note(f"keeping {AGENT}.direction = {own_direction}")
        for name in ours_on_another():
            if _git("config", "--local", "--unset-all", f"remote.{name}.lfsurl")[1] != 0:
                raise RuntimeError(f"git could not take out remote.{name}.lfsurl; run 'git config --local --unset-all remote.{name}.lfsurl' and lfs-setup again")
            report.note(f"{name} is no seafile:// remote now, so the setting that sent its large files to Seafile (remote.{name}.lfsurl) was taken out.")
        changed = [
            _set(f"{AGENT}.path", own_path or "git-remote-seafile"),
            _set(f"{AGENT}.args", before + agent_args(url)),
            _set(f"{AGENT}.direction", own_direction or "both"),
        ]
        ours = list(cfg.ours)
        others = sorted({f"{n} ({mask_url(u)})" for n, u in remotes if n not in ours})
        mixed_set = set(cfg.mixed)
        mixed = sorted({f"{n} ({mask_url(u)})" for n, u in remotes if n in mixed_set})
        everywhere = _setting("--get", "lfs.standalonetransferagent")
        warnings: "list[str]" = []
        if not others:
            if everywhere and everywhere != "seafile":
                report.note(f"lfs.standalonetransferagent was {everywhere}; it is now seafile.")
            changed.append(_set("lfs.standalonetransferagent", "seafile"))
            changed.append(_select_for(ours)[0])          # not for the selection: without an address of its own Git LFS starts `ssh seafile` for such a remote (W797)
        elif ours:
            scoped, warnings = _select_for(ours)
            changed.append(scoped)
    except (RuntimeError, GitError) as ex:
        report.error(f"{ex}")
        return report.finish()

    old = url_from_args(previous)
    if previous and what_the_shell_changes(previous):
        report.warn(f"the address was written so that the shell Git LFS uses changed it: large files pushed before now may be missing from {mask_url(url)}, "
                    "or be in a folder with a shorter name. Run 'git lfs push --all <remote>' in a clone that has them")
    elif previous and _shell_safe(without_password(old)) != _shell_safe(url):
        report.note(f"the LFS destination was {mask_url(old)}; it is now {mask_url(url)}.")
    report.say(
        f"Git LFS in this repository now stores large files in {mask_url(url)}."
        if any(changed) else
        f"Git LFS in this repository already stores large files in {mask_url(url)}; nothing to change."
    )
    for text in warnings if others and everywhere != "seafile" else []:          # an agent selected for every remote wins over all of these
        report.warn(text)
    if away := other_places(remotes, url):
        report.warn(away)
    if mixed:
        report.warn(f"a remote with a seafile:// URL has another address too, {', '.join(mixed)}. Git LFS has one destination for a remote: its large files go to Seafile only, and a clone from "
                    "the other address could not resolve them. To keep them apart, give each address a remote of its own and run lfs-setup again")
    if others and everywhere == "seafile":
        report.warn(
            "lfs.standalonetransferagent is 'seafile' here, which is for every remote, and this repository also has "
            + ", ".join(others)
            + ", so their large files go to Seafile too (a clone from there could not resolve them); "
            + (f"to keep them apart, {_unset('lfs.standalonetransferagent')} (User Guide, section 11.1)."
               if ours else f"to stop that, {_unset('lfs.standalonetransferagent')}.")
        )
    elif others and ours:
        report.say(f"This is for the remote(s) {', '.join(ours)} only: the large files of {', '.join(others)} go where they went before.")
    elif others:
        report.warn(
            "nothing is sent to Seafile yet: Git LFS was not told to use the agent, because this repository has no seafile:// remote and has "
            + ", ".join(others)
            + ". Add the seafile:// remote and run lfs-setup again, or, if Seafile is to hold the large files of every remote, run "
            "'git config lfs.standalonetransferagent seafile' (User Guide, section 11.1)."
        )
    if shutil.which("git-remote-seafile") is None:
        report.warn(
            "git-remote-seafile is not on your PATH, so Git LFS cannot start the transfer "
            "agent; install it with 'uv tool install' or 'pipx install' (README, Quick Start)."
        )
    _ver, lfs_code = _git("lfs", "version")
    if lfs_code != 0:
        report.warn("Git LFS itself is not installed; get it from https://git-lfs.com, then 'git lfs install'.")
    elif not _git("config", "--get", "filter.lfs.process")[0]:          # without it `git lfs track` succeeds and the file goes into git whole
        report.warn("Git LFS is installed but not switched on for your account, so tracked files would go into git whole; run 'git lfs install' once.")
    if hook := hook_without_lfs():
        report.warn(hook)
    report.say("Next: git lfs track \"*.bin\"   (use your own patterns), then git add .gitattributes")
    return report.finish()
