"""lfs_setup.py - ``git-remote-seafile lfs-setup``: point Git LFS at Seafile in this repository.

Git LFS needs four settings and the library name appears in one of them, so a
repository whose remote was renamed or moved kept transferring to the old
library until a large file was pushed.  This derives the destination from the
repository's own ``seafile://`` remote and writes the settings, the same way
every time.
"""

from __future__ import annotations

import re
import shutil

from .git_util import run_git
from .report import CommandReport, Usage
from .url import mask_url

_URL_KEY = re.compile(r"^remote\.(.+)\.(url|pushurl)$")
USAGE = "git-remote-seafile lfs-setup [<seafile://url>]"
AGENT = "lfs.customtransfer.seafile"


def _git(*args: str) -> tuple[str, int]:
    out, _err, code = run_git(list(args))
    return out.decode("utf-8", "replace").strip(), code


def repository_remotes() -> list[tuple[str, str]]:
    """``(remote name, url)`` for every fetch and push URL in this repository's own config."""
    out, code = _git("config", "--local", "--get-regexp", r"^remote\..*\.(url|pushurl)$")
    if code != 0:
        return []
    found = []
    for line in out.splitlines():
        key, _, value = line.partition(" ")
        match = _URL_KEY.match(key)
        if match and value:
            found.append((match.group(1), value.strip()))
    return found


def _set(key: str, value: str) -> bool:
    """Set *key* locally; True when it changed."""
    current, code = _git("config", "--local", "--get", key)
    if code == 0 and current == value:
        return False
    _out, code = _git("config", "--local", key, value)
    if code != 0:
        raise RuntimeError(f"git config {key} failed")
    return True


def agent_args(url: str) -> str:
    """The ``args`` value that hands git-lfs *url* as one argument.

    git-lfs splits ``lfs.customtransfer.<name>.args`` on whitespace and honours double
    quotes (measured with git-lfs 3.8.1: ``lfs-transfer seafile://lib/a b`` reached the
    agent as three arguments, ``lfs-transfer "seafile://lib/a b"`` as two).  A library
    name with a space -- "My Library" -- was cut at the space (triage T24).
    """
    return f'lfs-transfer "{url}"' if any(c.isspace() for c in url) else f"lfs-transfer {url}"


def url_from_args(args: str) -> str:
    """The URL an ``args`` value written by :func:`agent_args` (or by hand) names."""
    rest = args[len("lfs-transfer "):].strip() if args.startswith("lfs-transfer ") else args.strip()
    if len(rest) >= 2 and rest[0] == rest[-1] == '"':
        rest = rest[1:-1]
    return rest


def stale_lfs_destination() -> tuple[str, list[str]] | None:
    """``(configured, remotes)`` when this repository's LFS agent names a place none of its Seafile remotes does.

    The library is spelled twice -- in the remote and in ``lfs.customtransfer.seafile.args`` -- so a
    remote that was renamed or moved leaves large files going to the old library, and the first sign
    is a failed push of a large file.  ``None`` outside a repository, with no agent configured, with
    no ``seafile://`` remote to compare against, or when they agree.
    """
    _dir, code = _git("rev-parse", "--git-dir")
    if code != 0:
        return None
    args, code = _git("config", "--local", "--get", f"{AGENT}.args")
    if code != 0 or not args.startswith("lfs-transfer "):
        return None
    configured = url_from_args(args)
    remotes = sorted({url for _n, url in repository_remotes() if url.lower().startswith("seafile://")})
    if not remotes or configured.rstrip("/") in {r.rstrip("/") for r in remotes}:
        return None
    return configured, remotes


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

    remotes = repository_remotes()
    seafile_urls = sorted({url for _n, url in remotes if url.lower().startswith("seafile://")})
    if positional:
        url = positional[0]
        if not url.lower().startswith("seafile://"):
            return report.usage(Usage(f"'{url}' is not a seafile:// URL."))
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

    if '"' in url:
        # Quoting is how a space survives git-lfs's splitting; a quote inside the URL
        # would end it early, so it is refused rather than written broken.
        return report.usage(Usage(f"the URL {mask_url(url)} contains a double quote, which git-lfs "
                                  "cannot be handed intact."))

    previous, _ = _git("config", "--local", "--get", f"{AGENT}.args")
    try:
        # A path set by hand (an install that is not on PATH) is kept.
        own_path, _ = _git("config", "--local", "--get", f"{AGENT}.path")
        if own_path and own_path != "git-remote-seafile":
            report.note(f"keeping {AGENT}.path = {own_path}")
        own_direction, _ = _git("config", "--local", "--get", f"{AGENT}.direction")          # a direction set by hand is kept, as the path is (round 8, W167 row 9)
        if own_direction and own_direction != "both":
            report.note(f"keeping {AGENT}.direction = {own_direction}")
        changed = [
            _set(f"{AGENT}.path", own_path or "git-remote-seafile"),
            _set(f"{AGENT}.args", agent_args(url)),
            _set(f"{AGENT}.direction", own_direction or "both"),
        ]
        others = sorted({f"{n} ({mask_url(u)})" for n, u in remotes if not u.lower().startswith("seafile://")})
        select = not others
        if select:
            agent, _ = _git("config", "--local", "--get", "lfs.standalonetransferagent")
            if agent and agent != "seafile":
                report.note(f"lfs.standalonetransferagent was {agent}; it is now seafile.")
            changed.append(_set("lfs.standalonetransferagent", "seafile"))
    except RuntimeError as ex:
        report.error(f"{ex}")
        return report.finish()

    old = url_from_args(previous)
    if previous and old != url:
        report.note(f"the LFS destination was {mask_url(old)}; it is now {mask_url(url)}.")
    report.say(
        f"Git LFS in this repository now stores large files in {mask_url(url)}."
        if any(changed) else
        f"Git LFS in this repository already stores large files in {mask_url(url)}; nothing to change."
    )
    if not select:
        already, _ = _git("config", "--local", "--get", "lfs.standalonetransferagent")
        if already == "seafile":
            report.warn(
                "lfs.standalonetransferagent is already 'seafile' here, and this repository also has "
                + ", ".join(others)
                + ", so their large files go to Seafile too (a clone from there could not resolve them); "
                "scope the agent to a server instead (User Guide, section 11.1)."
            )
        else:
            report.warn(
                "lfs.standalonetransferagent was not set, because this repository also has "
                + ", ".join(others)
                + ", and setting it would send their large files to Seafile too (a clone from there "
                "could not resolve them). If Seafile is the only LFS destination, run "
                "'git config lfs.standalonetransferagent seafile'; otherwise scope the agent to a server "
                "(User Guide, section 11.1)."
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
    report.say("Next: git lfs track \"*.bin\"   (use your own patterns), then git add .gitattributes")
    return report.finish()
