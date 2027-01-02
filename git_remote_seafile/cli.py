"""cli.py - Entry point for git-remote-seafile."""

from __future__ import annotations

import io
import json
import os
import platform
import select
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote
from .git_util import GitError
from .helper import RemoteHelper
from . import __version__, fence2, repolog, utf8_mode
from .client import LibraryNotFoundError, SeafileAPIError, SeafileAuthError, SeafileClient, SeafilePermanentError, sent_on_without_login
from .safety import (
    SafetyError,
    check_preflight_safety,
    discover_local_synced_libraries,
    get_local_work_tree,
    safe_relative_to,
)
from .diagnose import (
    CONFLICT_WALK_MAX_DIRS,
    find_conflict_copies,
)
from .library_setup import (
    RECOMMENDED_HISTORY_DAYS,
    create_library as make_library,
    history_finding,
    looks_like_library_id,
)
from .report import CommandReport, Usage, local_failure, shown as _shown, stderr_may_close
from .url import SeafileURL, library_address, mask_place, mask_url, parse_seafile_url, shell_quote, with_url, without_password


# (name, usage, summary, options) for every subcommand, in listing order.
# Both the top-level listing and `git-remote-seafile <cmd> --help` render from
# this one table: a flag added to a usage line cannot then go missing from the
# per-command help, or vice versa (D17).  The flags used to be documented
# nowhere -- `--min-packs` and `--force` appeared only in the strings that
# happened to print when the command was called wrongly.
_COMMANDS: tuple[tuple[str, str, str, tuple[tuple[str, str], ...]], ...] = (
    ("doctor", "git-remote-seafile doctor [<seafile://url>] [--create-library] [--set-history DAYS] [--accept-rollback]",
     "Check your login and settings; with a URL, also reading, safety, writing and conflict copies",
     (("--create-library",
       f"Create the library when it does not exist (with {RECOMMENDED_HISTORY_DAYS} days of "
       "history); on a terminal doctor asks instead"),
      ("--set-history DAYS", "Change how many days of history the library keeps (1 to 3650)"),
      ("--accept-rollback", "In a clone that refuses a repository whose log went back to an earlier state: accept it "
                            "(after a library restore you meant to make); run it in the folder the refusal names"))),
    ("login", "git-remote-seafile login [<server>] [--user NAME] [--store credential|file]",
     "Sign in with your username and password and save the API token (no desktop client needed)",
     (("--user NAME", "The account to sign in as (asked for when omitted)"),
      ("--store WHERE", "Where the token goes: git's credential store (the default when git has one), "
                        "or the file ~/.git-seafile.json"))),
    ("gc", "git-remote-seafile gc <seafile://url> [--full]",
     "Tidy a repository in the 0.12 format: delete what is old enough, sweep uploads nobody named, merge small packfiles",
     (("--full", "Also move what no branch or tag reaches into a pack that is kept for a month, then deleted (reads every packfile)"),)),
    ("upgrade", "git-remote-seafile upgrade <seafile://url> [--all] [--dry-run] [--yes] [--no-backup]",
     "Move a repository made by an earlier version to the 0.12 format, in place (older versions then stop working with it)",
     (("--all", "Do it for every repository under the URL (a library with no path is searched whole); file stores are listed"),
      ("--dry-run", "Say whether the upgrade would go through, and what it would warn about; nothing is changed"),
      ("--yes", "Go ahead without asking (needed when not run on a terminal)"),
      ("--no-backup", "Do not copy the folder first (for a quota that cannot hold the copy): then only the library's history can take the upgrade back"))),
    ("repair", "git-remote-seafile repair <seafile://url> [--dry-run]",
     "Restore what a packfile the log names lost, from this clone; nothing is deleted",
     (("--dry-run", "Report what is wrong without uploading anything"),)),
    ("lfs-transfer", "git-remote-seafile lfs-transfer <seafile://url>",
     "Git LFS Custom Transfer Agent", ()),
    ("lfs-setup", "git-remote-seafile lfs-setup [<seafile://url>]",
     "Point Git LFS in this repository at Seafile (the library comes from its seafile:// remote)",
     ()),
    ("set-head", "git-remote-seafile set-head <seafile://url> <branch>",
     "Set default branch (HEAD) on remote", ()),
    ("desktop-url", "git-remote-seafile desktop-url <path>",
     "Generate seafile:// URL from local path", ()),
    ("snapshot", "git-remote-seafile snapshot [SOURCE] [options]",
     "Snapshot a whole tree, ignored files included, into a vault on Seafile "
     "(also installed as git-seafile-snapshot; see its own --help)", ()),
    ("version", "git-remote-seafile version", "Display version", ()),
)

_COMMAND_TABLE: dict[str, tuple[str, str, tuple[tuple[str, str], ...]]] = {
    name: (usage, summary, options) for name, usage, summary, options in _COMMANDS
}

# Two spaces of gutter between the longest usage line and its summary.
_USAGE_WIDTH = max(len(usage) for _, usage, _, _ in _COMMANDS) + 2


def print_help() -> None:
    print("git-remote-seafile - Git remote helper for Seafile")
    print()
    print("Usage as Git Remote Helper:")
    print("  git clone seafile://<server>/<library>/<path>")
    print("  git remote add origin seafile://<library>/<path>")
    print("  git push origin main")
    print("  git fetch origin")
    print()
    print("Commands:")
    for _, usage, summary, _ in _COMMANDS:
        print(f"  {usage:<{_USAGE_WIDTH}}{summary}")
    print()
    print("Run 'git-remote-seafile <command> --help' for command-specific options.")


def print_command_help(command: str) -> None:
    """Help for a single subcommand.

    `git-remote-seafile gc --help` used to fall through to the command itself
    and fail with "Compaction failed: ...", because only a bare `--help` with
    no subcommand was recognised.
    """
    usage, summary, options = _COMMAND_TABLE[command]
    print(f"Usage: {usage}")
    print()
    print(summary)
    if options:
        width = max(len(flag) for flag, _ in options) + 2
        print()
        print("Options:")
        for flag, description in options:
            print(f"  {flag:<{width}}{description}")


def _relative_within(target: Path, root: Path) -> Path | None:
    """*target* relative to *root*, or None when target is not inside root.

    Kept as a named alias because the call sites read better with it; the
    comparison itself lives in ``safety.safe_relative_to`` so that this guard,
    the doctor's ``where`` and the snapshot tool's synced-folder check all
    decide containment the same way.  Two implementations of one guard is how
    one of them ends up stale.
    """
    return safe_relative_to(target, root)


def _url_path(rel: Path) -> str:
    """The path segment of a generated URL, or "" when the library root is meant.

    Two jobs.  The root: ``Path(".")`` renders as ``.``, which the URL grammar
    refuses as a path component, so the root must produce *no* segment and let
    the parser fall back to its ``git-repo`` default.  And encoding: a worktree
    path can contain a space, ``#``, ``?`` or a literal ``%``, any of which
    changes the meaning of the URL it is pasted into -- ``#`` would truncate it
    to a fragment.  Each component is encoded separately and the separators are
    re-joined, so encoding never invents one.
    """
    if rel == Path("."):
        return ""
    return "/" + "/".join(quote(part, safe="") for part in rel.parts)


def _positional_args(args: list[str], *, value_options: tuple[str, ...] = ()) -> list[str]:
    """Arguments that are not options, nor the values those options consume.

    Pass the arguments *after* the subcommand name: `args[0]` is the
    subcommand, so feeding the whole list in returns the subcommand as the
    first operand.

    `unlock --force seafile://host/lib` read "--force" as the URL (D14): the
    flag was looked for anywhere in argv, but the URL was taken blindly from
    `args[1]`.  The same shape broke `gc --min-packs 3 <url>`.
    """
    positional: list[str] = []
    skip_value = False
    for arg in args:
        if skip_value:
            skip_value = False
            continue
        if arg in value_options:
            skip_value = True
            continue
        if arg.startswith("-") and arg != "-":
            continue
        positional.append(arg)
    return positional


def _unknown_option(command: str, rest: list[str]) -> str | None:
    """The first option *rest* gives that *command* does not have, or ``None``.

    The subcommands dropped any ``-option`` they did not know: ``repair <url> --dryrun`` ran the
    real repair and ``gc <url> --tial`` the full pruning compaction (review dfd2269, fable-B6).
    The options are the ones the command's help lists (``_COMMANDS``); the word after a
    value-taking option (``--min-packs N``) is its value, whatever it starts with.
    """
    known: dict[str, bool] = {}
    for flag, _text in _COMMAND_TABLE[command][2]:
        parts = flag.split()
        known[parts[0]] = len(parts) > 1
    skip = False
    for arg in rest:
        if skip:
            skip = False
            continue
        if not arg.startswith("-") or arg == "-" or arg in ("-h", "--help"):
            continue
        name, has_value, _inline = arg.partition("=")
        if name not in known or (has_value and not known[name]):    # "--prune=1" ran a full compaction
            return arg
        if known[name] and not has_value:
            skip = True
    return None




#: the most words (not options) each command takes, checked in one place: ``doctor url1 url2`` looked at url1 only and exited 0.  ``snapshot`` parses its own.
#: ``lfs-transfer`` counts its own: a URL with a space that git-lfs split arrives as several words, and it says what to do about that.
_MOST_WORDS = {"doctor": 1, "login": 1, "gc": 1, "upgrade": 1, "repair": 1, "lfs-setup": 1, "set-head": 2, "desktop-url": 1, "version": 0}


def _extra_word(command: str, rest: list[str]) -> str | None:
    """The first word *rest* gives beyond what *command* takes, or ``None``."""
    valued = tuple(flag.split()[0] for flag, _text in _COMMAND_TABLE[command][2] if len(flag.split()) > 1)
    words = _positional_args(rest, value_options=valued)
    most = _MOST_WORDS.get(command, len(words))
    return words[most] if len(words) > most else None


def _account_email(resp: Any) -> str | None:
    """The account's email from an ``/api2/account/info/`` answer; ``None`` when the body is not an object.

    A 200 carrying a JSON array, a string or no JSON at all is what a captive
    portal or a wrong URL looks like, and used to escape as an AttributeError
    or ValueError traceback from two read-only diagnostics.
    """
    try:
        info = resp.json()
    except ValueError:
        return None
    if not isinstance(info, dict):
        return None
    email = info.get("email")
    # Seafile always names the account.  A 200 object without it is a proxy's or a portal's
    # answer, and must not read as "authenticated".
    return email if isinstance(email, str) and email.strip() else None



def _ensure_library(helper: Any, create: bool, report: CommandReport) -> str | None:
    """Make sure the library exists, creating it when asked; an error message, or None.

    The one place a missing library is not simply reported: a first-time user
    reads "not found" as a dead end, and the web-UI step it sends them to is
    exactly what ``--create-library`` does (with a short history, which the
    README asks for as well).
    """
    try:
        _ = helper.repo_id  # resolving it is what raises for a missing library
        return None
    except SeafilePermanentError as ex:
        name = helper.library_name
        if not isinstance(ex, LibraryNotFoundError) or looks_like_library_id(name):
            return str(ex)
        shown = mask_place(SeafileURL(helper.server_url, name, helper.repo_path, ""))[0]
        if shown != name and not helper.server_url:          # never make a library with a password in its name
            return f"{str(ex).replace(name, shown)}\nHint: a user name and password do not belong in the address: leave out what is before the @. For a library of that very name, name the server too: seafile://https://SERVER/LIBRARY/PATH"
        if not create and sys.stdin is not None and sys.stdin.isatty():
            report.say(f"       {ex}")
            try:
                answer = input(f"Create library '{name}' on {helper.client.server_url} now? [y/N] ")
            except (EOFError, KeyboardInterrupt):
                # Windows reports the NUL device as a terminal; no answer is a no.
                report.say("")
                answer = ""
            create = answer.strip().lower() in ("y", "yes")
        if not create:
            if ex.says_how_to_create:
                return str(ex)
            return f"{ex}\nHint: if '{name}' is not a typo, re-run with --create-library to create it"
        try:
            rid, history_set = make_library(helper.client, name)
        except Exception as create_ex:
            return f"could not create library '{name}': {create_ex}"
        helper.repo_id = rid
        report.verdict(f"created library '{name}'"
                       + (f", keeping {RECOMMENDED_HISTORY_DAYS} days of history" if history_set else ""), ok=True)
        if not history_set:
            report.warn(f"the history of '{name}' could not be set; "
                        "set it in the web UI (Library settings -> History Setting)")
        return None
    except Exception as ex:
        return str(ex)


def _doctor_history(helper: Any, set_history: int | None, report: CommandReport) -> bool:
    """Report (and with ``--set-history`` change) how long the library keeps history; ``False`` when a change that was asked for was not made."""
    done = True
    if set_history is not None:
        try:
            helper.client.set_history_limit(helper.repo_id, set_history)
        except SeafileAPIError as exc:
            report.warn(f"the library's history was not set to {set_history} days ({exc}); "
                        "set it in the web UI (Library settings -> History Setting)")
            done = False
        else:
            report.verdict(f"the library now keeps {set_history} days of history", ok=True)
    level, text = history_finding(helper.client.get_history_limit(helper.repo_id))
    if level == "ok":
        report.verdict(text, ok=True)
    elif level == "warn":
        report.warn(text)
    else:
        report.note(text)
    return done


def _doctor_lfs(report: CommandReport) -> None:
    """Warn when this repository's Git LFS settings point at a library its remote no longer names."""
    from .lfs_setup import address_for_every_remote, also_for_another, asked_by_ssh, away_from_the_agent, broken_lfs_address, hand_set_remote_lfs, hook_without_lfs, lfs_agent_is_set, ours_on_another, read_lfs_config, settings_that_lose, stale_lfs_destination
    try:
        cfg = read_lfs_config()
        broken, stale = broken_lfs_address(), stale_lfs_destination(cfg)
        more = [*settings_that_lose(), hook_without_lfs(), None if stale else away_from_the_agent(cfg), *hand_set_remote_lfs(cfg), *address_for_every_remote(), also_for_another(cfg)] if lfs_agent_is_set() else []
        by_ssh, left = asked_by_ssh() if lfs_agent_is_set() else [], ours_on_another(cfg)
    except RuntimeError as exc:
        report.warn(f"where Git LFS sends large files was not checked: {exc}")
        return
    if broken:
        report.warn(f"Git LFS runs its agent through a shell, which changes the address this repository gives it ({mask_url(broken)}): large files go "
                    "to another place, or cannot be pushed; run 'git-remote-seafile lfs-setup' to write it so that it arrives whole")
    for text in filter(None, more):
        report.warn(text)
    for name in left:
        report.warn(f"{name} is no seafile:// remote, and its large files still go to Seafile, or cannot be pushed: run 'git config --local --unset-all remote.{name}.lfsurl'")
    if by_ssh:
        report.warn(f"Git LFS tries 'ssh seafile' before it uses this program for {', '.join(by_ssh)}, which costs time and tells a computer of that name the library's; "
                    "run 'git-remote-seafile lfs-setup' again to stop that")
    if stale:
        configured, remotes = stale
        report.warn(
            f"Git LFS in this repository sends large files to {mask_url(configured)}, but its "
            f"seafile:// remote is {', '.join(mask_url(r) for r in remotes)}; run "
            "'git-remote-seafile lfs-setup' to point LFS at the right library"
        )


def _doctor_settings(report: CommandReport) -> None:
    """Say which settings differ from their defaults, and what a push has learned about the server."""
    from .settings_report import effective_settings, format_learned_caps, format_report, learned_pack_caps

    changed = [row for row in effective_settings() if row[2] != "default"]
    if changed:
        report.say("Settings that are not at their default:")
        report.say(format_report(changed))
    else:
        report.verdict("every setting is at its default", ok=True)
    learned = format_learned_caps(learned_pack_caps())
    if learned:
        report.say(learned)


def _readable_refs(helper: Any) -> str:
    """Read the remote's refs as a fetch would, and say what is there."""
    import contextlib

    protocol = io.StringIO()
    # cmd_list writes the wire protocol (and enforces the empty-repository guard): captured, then counted.
    with contextlib.redirect_stdout(protocol):
        helper.cmd_list()
    names = [line.partition(" ")[2] for line in protocol.getvalue().split("\n")
             if line.strip() and not line.startswith((":", "@"))]
    branches = sum(1 for name in names if name.startswith("refs/heads/"))
    tags = sum(1 for name in names if name.startswith("refs/tags/"))
    head = next((line[1:].split(" ", 1)[0] for line in protocol.getvalue().split("\n") if line.startswith("@")), "")
    return f"can read: {branches} branch(es), {tags} tag(s)" + (f"; default branch {head}" if head else "")


def _mention_backup(helper: RemoteHelper, report: CommandReport) -> None:
    """A copy an upgrade left costs quota until somebody deletes it: ``doctor`` names it."""
    from . import backup

    try:
        for copied, complete in backup.copies(helper.client, helper.repo_id, helper.repo_path):
            if backup.used(helper.client, helper.repo_id, copied):
                report.note(f"the copy from before the upgrade at '{copied.strip('/')}' was written to since it was made: it is a repository of its own now, so do not delete it. "
                            "What is pushed there does not come here; if an older version uses it, 'git-remote-seafile upgrade' with its address converts it.")
                continue
            size = backup.total(backup.tree(helper.client, helper.repo_id, copied))
            what = "the copy from before the upgrade is still" if complete else "a partial copy that a stopped upgrade left is"
            report.note(f"{what} at '{copied.strip('/')}' ({size:,} bytes of the quota): delete it when you are satisfied (not if you went back and an older version now uses that folder).")
    except SeafileAPIError as ex:
        report.warn(f"the copy from before the upgrade could not be looked for ({ex}).")


def _doctor_format_2(helper: RemoteHelper, report: CommandReport) -> "bool | None":
    """Print the checks of a repository in format 2.  ``None`` when it is not in format 2, else whether one of them failed."""
    from . import doctor2

    found = doctor2.check(helper.client, helper.repo_id, helper.repo_path)
    if found is None:
        return None
    _mention_backup(helper, report)
    failed = False
    for level, text in found:
        if level == "ok":
            report.verdict(text, ok=True)
        elif level == "warn":
            report.warn(text)
        else:
            report.verdict(text, ok=False)
            failed = True
    return failed


def _doctor_env_header(report: CommandReport) -> None:
    """Print a copy-pasteable, secret-free environment summary at the top of doctor."""
    git_ver = "unknown"
    try:
        proc = subprocess.run(
            ["git", "--version"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5, check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            git_ver = proc.stdout.strip().removeprefix("git version ")
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        sys_info = f"{platform.system()} {platform.machine()}".strip()
    except (OSError, subprocess.SubprocessError):
        sys_info = sys.platform
    report.say(f"Environment: git-remote-seafile {__version__}, Python {platform.python_version()}, Git {git_ver}, {sys_info}")


def _doctor(url: str | None, report: CommandReport, *, create_library: bool = False, set_history: int | None = None) -> int:
    """Run every first-use check in order and say what to do next.

    Stops at the first failing step: each step needs the one before it.  With no
    URL only the login is checked.  The write probe creates and removes one
    small file inside the repository path (creating the path, which the first
    push would do anyway), so a green run means a push can write there.
    """
    def ok(msg: str) -> None:
        report.verdict(msg, ok=True)

    def fail(msg: str) -> int:
        report.verdict(msg, ok=False)
        return report.finish()

    try:
        client = SeafileClient()
        resp = client.session.get(f"{client.server_url}/api2/account/info/", timeout=client.timeout)
    except Exception as ex:
        _doctor_env_header(report)
        return fail(f"no usable login: {ex}")
    _doctor_env_header(report)
    if resp.status_code not in (200, 401, 403):          # busy, or down: that says nothing about the token
        return fail(f"{client.server_url} could not answer who is logged in (HTTP {resp.status_code}): the server is busy or not working just now; try again later")
    if resp.status_code != 200 and (elsewhere := sent_on_without_login(resp)):
        return fail(elsewhere)
    if resp.status_code != 200:
        return fail(f"{client.server_url} rejected the token (HTTP {resp.status_code}); run 'git-remote-seafile login' to sign in again")
    email = _account_email(resp)
    if email is None:
        return fail(
            f"{client.server_url} answered the account request with HTTP 200 but not a "
            "Seafile account object; check the server URL (a proxy or login page?)"
        )
    ok(f"logged in to {client.server_url} as {_shown(email)}")
    if not url:
        _doctor_settings(report)
        report.say("Next: git-remote-seafile doctor <seafile://library/path> to check a destination.")
        return report.finish()

    try:
        helper = RemoteHelper("doctor", url)
    except Exception as ex:
        return fail(f"cannot resolve {mask_url(url)}: {ex}")
    library, path = mask_place(parse_seafile_url(url))
    ok(
        f"{mask_url(url)} is read as: server {helper.client.server_url}, "
        f"library '{_shown(library)}', path '{_shown(path)}'"
    )
    if helper.path_defaulted:
        report.say(f"       (no path was given; '{helper.repo_path}' is the default)")

    problem = _ensure_library(helper, create_library, report)
    if problem:
        return fail(problem)

    from . import repolog
    try:
        newest = repolog.read_head(helper.client, helper.repo_id, helper.repo_path)
    except repolog.LogError as ex:
        newest = None
        report.note(f"the repository's log cannot be read yet ({ex})")
    except SeafileAPIError as ex:          # listed and then gone, or a connection that dropped: a traceback until W535
        return fail(f"cannot read the repository: {ex}")
    if newest is not None and (tail_problem := repolog.ambiguous_tail(newest)):
        return fail(tail_problem)
    if newest is not None and newest.state.write > repolog.WRITE_SUPPORTED:          # nothing below this may write (no probe, no history change)
        return fail(f"this repository was written by a newer git-remote-seafile (it asks writers for version {newest.state.write}): this one can only read it; upgrade to change or check it")

    try:
        wt = get_local_work_tree()
        warnings = check_preflight_safety(
            helper.client, helper.library_name, helper.repo_path,
            local_worktree=wt, push_mode=True, synced_libs=discover_local_synced_libraries(),
        )
    except SafetyError as safe_err:
        return fail("safety check blocked this destination:" + chr(10) + f"{safe_err}")
    except Exception as ex:
        return fail(f"safety check could not run: {ex}")
    for warning in warnings:
        report.child_line(warning)          # it carries its own level
    ok("safety checks passed")

    try:
        format_2 = _doctor_format_2(helper, report)
    except Exception as ex:
        return fail(f"cannot read the repository: {ex}")
    old_format = False
    if format_2 is None:
        try:
            readable = _readable_refs(helper)
            if helper.nothing_here:          # "can read: 0 branch(es)" read as a repository that is there
                report.note(helper.nothing_here)
            else:
                ok(readable)
        except Exception as ex:
            return fail(f"cannot read the repository: {ex}")
        old_format = _doctor_old_format(helper, url, report)
    elif format_2:
        return report.finish()

    from . import doctor2, servertest
    from .listing import folder_is_there
    try:
        at = helper.repo_path          # tried in the nearest folder that is there: one deleted by mistake must not be made again, or the library's trash no longer lists it
        while at.strip("/") and not folder_is_there(helper.client, helper.repo_id, at):
            at = at.rstrip("/").rpartition("/")[0] or "/"
        problem = doctor2.store_here(helper.client, helper.repo_id, helper.repo_path)
        if problem and set_history is not None:          # the library's history is the store's too, and `sfblob free` sends people here
            if not _doctor_history(helper, set_history, report):
                report.no()
            report.note(problem)
            return report.finish()
        if problem:
            return fail(problem)
        problem = servertest.store_problem(helper.client, helper.repo_id, at)
    except Exception as ex:
        return fail(f"cannot write to {at}: {ex}")
    if problem:
        return fail(problem)
    ok(f"can write and delete in {at}" + (f" ({helper.repo_path} is not there; the first push makes it)" if at != helper.repo_path else ""))
    try:
        problem = servertest.write_once_problem(helper.client, helper.repo_id, at)
    except Exception as ex:
        return fail(f"cannot test how the server keeps names in {at}: {ex}")
    if problem:
        return fail(problem)
    ok("the server keeps the first file under a name when told not to overwrite it (the repository log's rule)")
    history_done = _doctor_history(helper, set_history, report)
    _doctor_lfs(report)

    try:
        copies, capped = find_conflict_copies(helper.client, helper.repo_id, helper.repo_path)
    except Exception as ex:
        return fail(f"cannot list {helper.repo_path} to look for conflict copies: {ex}")
    copies = [c for c in copies if not fence2.is_marker(c)]          # the fence's own marker is a conflict-copy name on purpose
    if copies:
        blocking = [c for c in copies if "/refs/" in c]
        shown = chr(10).join(f"       {c}" for c in copies[:20])
        more = f"{chr(10)}       ... and {len(copies) - 20} more" if len(copies) > 20 else ""
        report.verdict(
            f"{len(copies)} Seafile conflict copy(ies) under {helper.repo_path}"
            + (f", {len(blocking)} of them under refs/ (gc refuses to run until they are resolved)"
               if blocking else "")
            + chr(10) + shown + more,
            ok=False,
        )
        report.say("Hint: keep the file that holds the right content, delete the others (RUNBOOK.md, "
                   "section 4), then run doctor again")
        return report.finish()
    if capped:
        # Not [ ok ]: the walk did not finish, so "none found" is not "none".
        report.warn(f"stopped after listing {CONFLICT_WALK_MAX_DIRS} directories under "
                    f"{helper.repo_path} and found no conflict copy; the rest was not looked at "
                    "(gc walks refs/ without that limit and refuses on a copy there)")
    else:
        ok(f"no Seafile conflict copies under {helper.repo_path}")

    report.say(_next_step(helper, url, old_format))
    if not history_done:          # a history change that was asked for and not made is not a success
        report.no()
    return report.finish()


def _doctor_old_format(helper: RemoteHelper, url: str, report: CommandReport) -> bool:
    """Say that a repository with no log is in the old format (a push to it is refused until ``upgrade``), as a warning; ``True`` when it is.

    "No log" is also a new repository, so the folder is looked at: an old repository is one with packs or refs in it (``upgrade2.describe``).
    Round 11, Opus O3: doctor read "no log" as "new" and advised a push that was refused, without a word of ``upgrade``.
    """
    from . import upgrade2
    try:
        state, _lines = upgrade2.describe(helper.client, helper.repo_id, helper.repo_path)
    except (upgrade2.UpgradeError, SeafileAPIError, repolog.LogError) as ex:
        report.warn(f"cannot tell whether this repository is in the old format ({ex})")
        return False
    if state != "old":
        return False
    said = _OLD_FORMAT.format(url=shell_quote(mask_url(url)))
    report.warn(said[0].upper() + said[1:] + "; until then a push to it is refused")
    return True


def _next_step(helper: "RemoteHelper", url: str, old_format: bool = False) -> str:
    """What to type after a good `doctor <url>`: upgrade an old repository, clone one that exists, add the remote and push when it is new."""
    place = shell_quote(mask_url(url))
    if old_format:
        return f"Next: update every machine that uses it, then: git-remote-seafile upgrade {place}"
    try:
        head = repolog.read_head(helper.client, helper.repo_id, helper.repo_path)
        existing = head is not None
        broken = list(getattr(getattr(head, "state", None), "broken", ()) or ()) if getattr(head, "seq", -1) >= 0 else []
    except Exception as ex:
        return (f"Note: the repository's state could not be read to say what to type next ({ex})\n"
                f"Next: git remote add origin {place}   and then: git push -u origin <branch>")
    if broken:          # a plain clone and a fetch of every ref fail on a ref whose objects are missing (round 12, P2-6): say so, and the two ways in
        return (f"Next: {len(broken)} ref(s) are recorded as missing objects ({', '.join(broken[:3])}), so a plain 'git clone' fails; clone one good branch with "
                f"'git clone --single-branch -b <branch> {place}', then run 'git-remote-seafile repair {place}' in that clone")
    if head is not None and head.state.indexes:          # a snapshot vault: a clone leaves out the large files
        return f"Next: git seafile-snapshot restore --remote {place} --into <new folder>   (a 'git clone' leaves out the large files)"
    if existing:
        return f"Next: git clone {place}   (or, in a clone you have: git remote add origin {place})"
    return f"Next: git remote add origin {place}   and then: git push -u origin <branch>"


# --------------------------------------------------------------------------
# Subcommands
#
# One convention for all of them (E2):
#
#   stdout  what the command is *for*: its result or report, including the
#           verdict of a report command ("[FAIL]", "[BLOCKED ...]", LOCKED).
#   stderr  everything that is not the result: usage errors, failures that kept
#           the command from producing a result, warnings.
#   exit    0 done / nothing to do;  1 the command ran and the answer is "no"
#           or it failed;  2 the command line itself was wrong.
#
# Each command is a function taking the arguments *after* its name.
# --------------------------------------------------------------------------


#: Options that were taken away: (command, option) -> what happens now.  A script that still passes one is told.
REMOVED_OPTIONS = {
    ("gc", "--allow-non-owner"): "run gc as the library's owner, who sees every ref",
    ("gc", "--prune"): "use gc --full: it moves what no branch or tag reaches aside and deletes it a month later",
    ("gc", "--tail"): "plain gc merges small packfiles by itself",
    ("gc", "--min-packs"): "plain gc merges small packfiles by itself (set seafile.gcthreshold to change when)",
    ("gc", "--grace-days"): "retired files are kept a day or a month by rule, not by option",
    ("gc", "--allow-low-disk"): "gc checks the room it needs and stops with a note when there is not enough: point TMPDIR (TEMP on Windows) at a larger volume",
    ("repair", "--allow-low-disk"): "repair checks the room it needs by itself",
    ("lfs-setup", "--all-remotes"): "set it yourself if you mean every remote: git config lfs.standalonetransferagent seafile",
    ("doctor", "--upload-limit"): "a push whose upload the server refuses splits its packs by itself and remembers the size",
    ("doctor", "--max-mib"): "a push whose upload the server refuses splits its packs by itself and remembers the size",
}


#: Commands that are part of another now: name -> what to type.
REMOVED_COMMANDS = {
    "check-auth": "git-remote-seafile doctor",
    "config": "git-remote-seafile doctor",
    "test": "git-remote-seafile doctor <seafile://url>",
    "check-safety": "git-remote-seafile doctor <seafile://url>",
    "lock-status": "git-remote-seafile doctor <seafile://url>   (there is no lock in the 0.12 format: pushes are ordered by the log, and doctor shows the state)",
    "unlock": "git-remote-seafile doctor <seafile://url>   (there is no lock in the 0.12 format, so there is nothing to unlock)",
}


def _removed_option(command: str, rest: list[str]) -> str | None:
    for arg in rest:
        flag = arg.split("=", 1)[0]
        if (command, flag) in REMOVED_OPTIONS:
            return f"{flag} was removed in 0.12: {REMOVED_OPTIONS[(command, flag)]}"
    return None


def _usage(command: str) -> int:
    return CommandReport().usage(Usage("", _COMMAND_TABLE[command][0]))


def _error(message: str) -> int:
    report = CommandReport()
    report.error(message, prefix=False)
    return report.finish()


def _refuse(message: str) -> int:
    """A command line that is wrong, said as an ``Error:`` (exit 2)."""
    report = CommandReport()
    return report.usage(Usage(message))


def _verify_upgrade(helper: Any, url: str, report: CommandReport) -> bool:
    """What ``doctor`` checks of the converted repository, said at once, and what to do next; ``False`` when something is wrong."""
    from . import doctor2
    try:
        found = doctor2.check(helper.client, helper.repo_id, helper.repo_path)
    except Exception as ex:          # noqa: BLE001 - the upgrade is done; only the look after it failed
        report.warn(f"the upgrade is done, but the repository could not be checked afterwards ({ex}); run 'git-remote-seafile doctor {url}'")
        report.no()
        return False          # exit 0 reads as verified to a script (W391)
    if found is None:
        report.verdict(f"the repository has no log after the upgrade: run 'git-remote-seafile doctor {url}'", ok=False)
        return False
    late = [f[1] for f in found if f.about == doctor2.STRAYS]          # an old client's push during the upgrade: run it again
    for text in late:
        report.warn(text)
    bad = [text for level, text in found if level == "FAIL" and text not in late]
    for text in bad:
        report.verdict(text, ok=False)
    for level, text in found:
        if level == "warn":
            report.warn(text)
    if not bad:
        report.verdict("checked: the log, its lists and every packfile it names are there", ok=True)
        if any(f.about == doctor2.BROKEN_REFS for f in found):          # a plain fetch and clone fail on such a ref (round 12, P2-6)
            report.say("Next: check that every machine that uses it is on 0.12; a ref recorded as broken makes a plain 'git fetch' or 'git clone' fail: fetch or clone one good branch by name, "
                       "then run 'git-remote-seafile repair <url>' in that clone; for a snapshot vault, 'git seafile-snapshot status'.")
        else:
            report.say("Next: check that every machine that uses it is on 0.12, then 'git fetch' in a clone; for a snapshot vault, 'git seafile-snapshot status'.")
    return not bad


def _upgrade_all(url: str, rest: list[str], report: CommandReport) -> int:
    from . import upgrade_all

    checking = "--dry-run" in rest
    if not checking and "--yes" not in rest and not (sys.stdin is not None and sys.stdin.isatty()):
        report.error("this changes every repository of the library for every machine that uses them: run it on a terminal, or add --yes", prefix=False)
        return report.finish()

    def confirm(question: str) -> bool:
        if "--yes" in rest:
            return True
        try:
            return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
        except EOFError:
            return False

    try:
        helper = RemoteHelper("upgrade", url)
        start = "" if helper.path_defaulted else helper.repo_path
        failed = upgrade_all.run(helper.client, helper.repo_id, mask_url(library_address(url, helper.client.server_url)), start, say=report.routed, confirm=confirm, dry_run=checking,          # the list is what was asked for, so it goes to stdout
                                 no_backup="--no-backup" in rest)
    except Exception as ex:          # noqa: BLE001 - whatever stops the search or the run is said, with the exit code
        report.error(str(ex), prefix=False)
        return report.finish()
    if failed:
        report.no()          # every repository that was not converted is named in the run's own lines
    return report.finish()


def _cmd_upgrade(rest: list[str]) -> int:
    from . import upgrade2

    positional = _positional_args(rest)
    if len(positional) != 1:          # one URL: a second word is a mistake, not something to ignore
        return _usage("upgrade")
    report = CommandReport(routes={"note": "err", "warn": "err"})          # the answer is stdout; progress, notes and warnings are said on stderr, as before the report took them over (round 10, R10-9)
    if "--all" in rest:
        return _upgrade_all(positional[0], rest, report)
    report.url = positional[0]
    try:
        helper = RemoteHelper("upgrade", positional[0])
        state, lines = upgrade2.describe(helper.client, helper.repo_id, helper.repo_path)
        if state == "empty":
            upgrade2.require_folder(helper.client, helper.repo_id, helper.repo_path.rstrip("/"))
    except Exception as ex:
        report.error(f"Could not look at {mask_url(positional[0])}: {ex}", prefix=False)
        return report.finish()
    report.say("\n".join(lines))
    if state in ("upgraded", "empty"):
        return report.finish()
    checking = "--dry-run" in rest
    if "--yes" not in rest and not checking:
        if not (sys.stdin is not None and sys.stdin.isatty()):
            report.error("this changes the repository for every machine that uses it: run it on a terminal, or add --yes", prefix=False)
            return report.finish()
        try:
            answer = input("Go ahead? [y/N] ")
        except EOFError:          # a terminal that is not one (a pipe, NUL): nobody to ask
            report.error("this changes the repository for every machine that uses it: run it on a terminal, or add --yes", prefix=False)
            return report.finish()
        if answer.strip().lower() not in ("y", "yes"):
            report.say("Nothing was changed.")
            report.no()
            return report.finish()
    try:
        def confirm(question: str) -> bool:
            if "--yes" in rest:
                return True
            try:
                return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
            except EOFError:
                return False

        report.say(upgrade2.upgrade(helper.client, helper.repo_id, helper.repo_path, say=lambda line: report.routed(line, plain="note"), confirm=confirm, no_backup="--no-backup" in rest, check_only=checking))
        if not checking and not _verify_upgrade(helper, mask_url(positional[0]), report):
            return report.finish()
    except (upgrade2.UpgradeError, SeafileAPIError, repolog.LogError, GitError) as ex:
        report.error(str(ex), prefix=False)
        return report.finish()
    return report.finish()


def _accept_rollback(url: "str | None", report: CommandReport) -> int:
    from . import remote2

    assert url is not None
    try:
        report.say(remote2.accept_rollback(RemoteHelper("doctor", url)))
    except repolog.PartlyDone as ex:
        report.error(str(ex), prefix=False)
        return report.finish()
    except Exception as ex:
        report.error(f"Could not accept the log: {ex}", prefix=False)
        return report.finish()
    return report.finish()


def _cmd_doctor(rest: list[str]) -> int:
    report = CommandReport()
    positional = _positional_args(rest, value_options=("--set-history",))
    set_history: int | None = None
    for index, arg in enumerate(rest):
        raw = (rest[index + 1] if index + 1 < len(rest) else "") if arg == "--set-history"             else arg.split("=", 1)[1] if arg.startswith("--set-history=") else None
        if raw is None:
            continue
        try:
            set_history = int(raw)
        except ValueError:
            set_history = 0
        if not 1 <= set_history <= 3650:
            return report.usage(Usage(f"--set-history needs a whole number of days from 1 to 3650, got '{raw}'"))
    url = positional[0] if positional else None
    report.url = url or ""
    if url is None and (set_history is not None or "--create-library" in rest or "--accept-rollback" in rest):
        return report.usage(Usage("--create-library, --set-history and --accept-rollback need a <seafile://url> to act on"))
    if "--accept-rollback" in rest:
        if set_history is not None or "--create-library" in rest:
            return report.usage(Usage("--accept-rollback is run on its own; --create-library and --set-history are ignored beside it, so they are refused: run them in a separate command"))
        return _accept_rollback(url, report)
    return _doctor(url, report, create_library="--create-library" in rest, set_history=set_history)












def _repair_format_2(helper: RemoteHelper, dry_run: bool, report: CommandReport) -> int:
    from . import git_util, repair2
    from .upgrade2 import UpgradeError

    from .config import RemoteConfig, remote_name_for_url

    try:
        risk = None if dry_run else helper.client.hidden_history_risk(helper.repo_id, noun="folders")
        if risk:
            report.error(f"repair writes the log from what this clone holds, and {risk}; run it as the library's owner", prefix=False)
            return report.finish()
        config = RemoteConfig.load(remote_name_for_url(helper.raw_url))
        told = repair2.repair(helper.client, helper.repo_id, helper.repo_path, dry_run=dry_run, max_pack_bytes=config.max_pack_bytes, say=report.say)
    except (UpgradeError, SeafileAPIError, repolog.LogError, git_util.GitError) as ex:          # a repository a newer version wrote, a floor that rose, a library put back, a corrupt object in this clone: said, never a traceback
        report.error(str(ex), prefix=False)
        return report.finish()
    report.say(told)
    if not told.succeeded:          # read from how the run ended, not from the words it printed
        report.no()
    return report.finish()




def _agent_cannot_start(why: str) -> int:
    """Said on stderr, which Git LFS shows only with ``GIT_TRACE=1``, and as the answer to its first message: without one the person saw ``EOF`` and nothing else (W812)."""
    code = _error(why)
    if sys.stdin is not None and not sys.stdin.isatty() and _stdin_ready(getattr(sys.stdin, "buffer", sys.stdin)) and '"init"' in sys.stdin.readline():
        sys.stdout.write(json.dumps({"error": {"code": 32, "message": why}}) + "\n")
        sys.stdout.flush()
    return code


def _cmd_lfs_transfer(rest: list[str]) -> int:
    positional = _positional_args(rest)
    if not positional:
        return _usage("lfs-transfer")
    if len(positional) > 1:
        # git-lfs splits the configured args on whitespace: a URL with a space, written
        # unquoted by lfs-setup before 0.9.23, arrives in pieces, and taking the first
        # piece stored large files in the wrong place (triage T24).
        return _agent_cannot_start(
            "lfs-transfer was given more than one URL (" + " ".join(map(mask_url, positional)) + "); a space in "
            "the URL was probably split by git-lfs. Run 'git-remote-seafile lfs-setup' again, "
            "which writes it so that it stays whole"
        )
    agent = None
    try:
        helper = RemoteHelper("lfs", positional[0])
        from .lfs import LFSTransferAgent
        git_dir = None
        try:
            from .git_util import get_git_dir
            git_dir = get_git_dir()
        except Exception:
            pass
        if git_dir is None:
            # git-lfs moves a downloaded file into .git/lfs/objects, which fails across drives when
            # the file was staged in the system temp folder: look for the repository's own folder.
            for candidate in (os.environ.get("GIT_DIR"), ".git"):
                if candidate and Path(candidate).is_dir():
                    git_dir = Path(candidate).resolve()
                    break
        if git_dir is None:
            sys.stderr.write(
                "Warning: lfs-transfer found no git folder, so downloads are staged in the system "
                "temp folder; if git-lfs then fails to move them into place (another drive), run it "
                "from inside the repository.\n"
            )
        agent = LFSTransferAgent(helper.client, helper.repo_id, helper.repo_path, git_dir=git_dir)
        agent.run()
        return 0
    except Exception as ex:
        if agent is None:
            return _agent_cannot_start(f"LFS transfer error: {ex}")
        return _error(f"LFS transfer error: {ex}")








def _gc_format_2(helper: RemoteHelper, report: CommandReport, full_run: bool = False) -> int:
    """``gc`` of a repository in format 2: forget what is old enough, sweep unnamed uploads, merge small packs."""
    from . import gc2
    from .config import RemoteConfig, remote_name_for_url

    try:
        config = RemoteConfig.load(remote_name_for_url(helper.raw_url))
        risk = helper.client.hidden_history_risk(helper.repo_id, noun="folders")          # None for the owner, and on Community Edition
        if risk:
            report.note(f"{risk}; this run deletes no folder.")
        level, text = history_finding(helper.client.get_history_limit(helper.repo_id))          # design 3.9: said before anything is deleted
        if level == "warn":
            report.warn(text)
        elif level == "ok":
            report.note(f"{text}: what gc deletes can be put back from the library's trash until then")
        else:
            report.note(text)
        done = gc2.gc(helper.client, helper.repo_id, helper.repo_path, say=report.say, threshold=config.gc_threshold,
                      freeze_bytes=config.freeze_bytes, max_pack_bytes=config.max_pack_bytes, full_run=full_run, folders=not risk)
    except Exception as ex:
        report.error(f"gc failed: {ex}", prefix=False)
        return report.finish()
    report.say(gc2.summary(done))
    if done.notes:          # partial failures: said in the summary line, and the answer is "no"
        report.no()
    return report.finish()


_OLD_FORMAT = ("this repository is in the old format, which this version only reads: run 'git-remote-seafile upgrade {url}' once "
               "(update every machine that uses it first)")


def _in_format_2(url: str, what: str, report: CommandReport) -> "RemoteHelper | None":
    """The helper for a repository in format 2, or ``None`` after saying why *what* cannot be done."""
    report.url = url
    try:
        helper = RemoteHelper(what, url)
        head = repolog.read_head(helper.client, helper.repo_id, helper.repo_path)
    except Exception as ex:
        report.error(f"Could not look at {mask_url(url)}: {ex}", prefix=False)
        return None
    if head is None:
        try:
            from . import doctor2, upgrade2
            if problem := doctor2.store_here(helper.client, helper.repo_id, helper.repo_path):
                report.error(problem, prefix=False)
                return None
            state, lines = upgrade2.describe(helper.client, helper.repo_id, helper.repo_path)
        except Exception as ex:
            report.error(f"Could not look at {mask_url(url)}: {ex}", prefix=False)
            return None
        if state == "empty":
            report.error(f"there is nothing at {mask_url(url)} yet: the first push makes the repository, and then {what} has something to work on", prefix=False)
            return None
        if state == "old":
            report.error(_OLD_FORMAT.format(url=shell_quote(mask_url(url))), prefix=False)
            return None
        # "upgraded" or "strays": another machine wrote the log since it was looked for above, and the look below judges it
    try:          # not of a log with a damaged newest entry: `repair` is what mends that
        if head is None or not repolog.ambiguous_tail(head):
            from . import remote2
            remote2.read_log(helper)
    except (repolog.LogError, SeafileAPIError, OSError) as ex:
        report.error(f"{what} did nothing: {ex}", prefix=False)
        return None
    return helper


def _cmd_gc(rest: list[str]) -> int:
    positional = _positional_args(rest)
    if len(positional) != 1:          # one URL: a second word is a mistake, not something to ignore
        return _usage("gc")
    report = CommandReport()
    helper = _in_format_2(positional[0], "gc", report)
    return report.finish() if helper is None else _gc_format_2(helper, report, "--full" in rest)


def _cmd_repair(rest: list[str]) -> int:
    positional = _positional_args(rest)
    if len(positional) != 1:          # one URL: a second word is a mistake, not something to ignore
        return _usage("repair")
    report = CommandReport()
    helper = _in_format_2(positional[0], "repair", report)
    return report.finish() if helper is None else _repair_format_2(helper, "--dry-run" in rest, report)


def _cmd_set_head(rest: list[str]) -> int:
    positional = _positional_args(rest)
    if len(positional) != 2:
        return _usage("set-head")
    url, branch = positional[0], positional[1]
    report = CommandReport()
    helper = _in_format_2(url, "set-head", report)
    if helper is None:
        return report.finish()
    target = branch if branch.startswith("refs/heads/") else f"refs/heads/{branch}"
    old: list[str] = []

    def change(state: "repolog.State | None") -> "repolog.State":
        state = repolog.still_there(state)
        if target not in state.refs:
            raise ValueError(f"branch '{target}' does not exist on remote {mask_url(url)}")
        old.append(state.head)
        return repolog.replace_state(state, head=target)

    try:
        repolog.commit(helper.client, helper.repo_id, helper.repo_path, change,
                       started_from=repolog.start_of(repolog.read_head(helper.client, helper.repo_id, helper.repo_path)))
    except ValueError as ex:
        report.error(str(ex), prefix=False)
        return report.finish()
    except Exception as ex:
        report.error(f"Failed to set HEAD: {ex}", prefix=False)
        return report.finish()
    report.say(f"Updated remote HEAD on {mask_url(url)} to {target} (was {old[-1] if old else 'unset'})")
    return report.finish()


def _cmd_desktop_url(rest: list[str]) -> int:
    positional = _positional_args(rest)
    if len(positional) != 1:          # one URL: a second word is a mistake, not something to ignore
        return _usage("desktop-url")
    report = CommandReport(routes={"note": "err"})          # the URL is the result (stdout); what is not the result is said on stderr
    target_path = Path(positional[0]).resolve()
    try:
        client = SeafileClient(require_credentials=False)
    except SeafileAuthError as auth_err:
        # Only the server URL is needed here: this command builds a URL and
        # makes no authenticated request.  Requiring a token made it fail for
        # users who have the desktop client installed but no reachable
        # credentials, which is exactly the audience for this command.
        report.error(f"Cannot determine the Seafile server: {auth_err}", prefix=False)
        return report.finish()

    try:
        synced_libs = discover_local_synced_libraries()
        for lib in synced_libs:
            rel = _relative_within(target_path, lib["worktree"])
            if rel is None:
                continue
            if rel == Path("."):
                # The URL grammar has no spelling for "the library itself": a URL ending at the
                # library id is read as that library's default folder (git-repo), a different
                # place from the one the user pointed at.  The URL is still printed (it is what
                # the command has always said); the note says what it names.
                report.note(
                    f"'{target_path}' is the top folder of its library. A seafile:// URL "
                    "cannot name that; this one means the library's default folder /git-repo. "
                    "Point at a folder inside the library to name another."
                )
            # The *repo id*, not the worktree folder name: a synced folder is
            # named by the user and need not match the library's name on the
            # server (and two libraries can share one).  get_repo_id resolves an
            # id before it tries any name, so the URL works whatever the folder
            # is called.
            server_url = (lib.get("server_url") or client.server_url or "").rstrip("/")
            if server_url and not lib.get("server_url"):
                # The desktop client recorded no server for this library, so the address is the one
                # this tool would use for any command (the most recently used account): with two
                # accounts on different servers it can be the wrong one.
                report.note(
                    f"the library records no server address; using {server_url} (the account this "
                    "tool uses by default). Check it is the server of this library."
                )
            if not server_url:
                report.error(
                    f"Matched '{target_path}' to library '{lib['repo_id']}', but no "
                    f"server URL is known for it. Set SEAFILE_SERVER and retry.", prefix=False,
                )
                return report.finish()
            # Always state the scheme.  A bare first segment is read as a
            # *library* unless it happens to look like a host, so the
            # scheme-less spelling the command used to emit was the one form the
            # URL grammar could misread.
            scheme, sep, rest_url = server_url.partition("://")
            if not sep:
                scheme, rest_url = "https", server_url
            host, slash, context = rest_url.partition("/")
            if slash and context:
                # A server under a path has no spelling in a seafile:// URL
                # (the first segment after the host would be read as the
                # library), so the short form is printed and the server named
                # where it can be set.
                report.note(
                    f"this server is served under /{context}; a seafile:// URL cannot "
                    f"carry that, so set SEAFILE_SERVER={scheme.lower()}://{rest_url} "
                    "(or let the desktop client's account supply it)"
                )
                report.say(f"seafile://{quote(lib['repo_id'], safe='')}{_url_path(rel)}")
                return report.finish()
            report.say(f"seafile://{scheme.lower()}://{rest_url}/{quote(lib['repo_id'], safe='')}{_url_path(rel)}")
            return report.finish()
        report.error(f"Could not match '{target_path}' to any local Seafile library worktree.", prefix=False)
        return report.finish()
    except Exception as ex:
        report.error(f"Error resolving path: {ex}", prefix=False)
        return report.finish()


def _cmd_snapshot(rest: list[str]) -> int:
    # Imported here: the snapshot tool is large and a `git push` never needs it.
    from .snapshot.cli import main as snapshot_main
    try:
        return int(snapshot_main(rest))
    except _Terminated:
        raise  # main() reports it
    except SystemExit as exc:  # argparse: --help, or a usage error
        return int(exc.code) if isinstance(exc.code, int) else (0 if exc.code is None else 2)


def _cmd_login(rest: list[str]) -> int:
    from .login import run_login
    known = ""
    try:
        known = SeafileClient(require_credentials=False).server_url
    except Exception:
        pass
    return run_login(rest, known_server=known)


def _cmd_lfs_setup(rest: list[str]) -> int:
    from .lfs_setup import run_lfs_setup
    return run_lfs_setup(rest)


def _cmd_version(rest: list[str]) -> int:
    from . import __version__
    report = CommandReport()
    report.say(f"git-remote-seafile {__version__}")
    return report.finish()


_HANDLERS = {
    "doctor": _cmd_doctor,
    "login": _cmd_login,
    "gc": _cmd_gc,
    "repair": _cmd_repair,
    "upgrade": _cmd_upgrade,
    "lfs-transfer": _cmd_lfs_transfer,
    "lfs-setup": _cmd_lfs_setup,
    "set-head": _cmd_set_head,
    "desktop-url": _cmd_desktop_url,
    "snapshot": _cmd_snapshot,
    "version": _cmd_version,
}


def _run_helper(args: list[str]) -> int:
    """The remote-helper invocation: ``<remote-name> <url>`` or just ``<url>``.

    Both forms carry the seafile:// URL, so an invocation with no such URL is
    not a helper call at all -- it is a mistyped subcommand.  Without this check
    a typo like `chck-auth` was passed to the helper as the *remote URL* and
    surfaced as a baffling "library not found" or auth error.
    """
    if not any(arg.lower().startswith("seafile://") for arg in args):
        if len(args) == 2 and _a_program_is_talking():          # git, which reads what is printed here: the help read as an empty repository, and `git clone seafile::LIBRARY/PATH` ended well
            front, colons, rest = args[1].partition("::")
            shown = f"{front}::{mask_url(rest)}" if colons else mask_url(front)
            sys.stderr.write(f"Error: git-remote-seafile: '{shown}' is no address of ours: write seafile://LIBRARY/PATH, with one colon and two slashes\n")
            return 1
        return _unknown_command(args[0])
    remote_name = args[0]
    url = args[1] if len(args) > 1 else args[0]
    try:
        helper = RemoteHelper(remote_name, url)
        helper.run()
        return 0
    except Exception as ex:
        sys.stderr.write(f"Error: git-remote-seafile fatal error: {with_url(str(ex), url) or type(ex).__name__}\n")
        return 1


def _unknown_command(word: str) -> int:
    sys.stderr.write(f"Error: git-remote-seafile: unknown command '{mask_url(word)}'\n\n")
    print_help()
    return 2


def _stdin_ready(raw: Any, timeout: float = 0.2) -> bool:
    """True when *raw* has data or EOF without blocking (avoids hanging on open silent pipes)."""
    try:
        fd = raw.fileno()
    except (AttributeError, OSError, ValueError):
        return True
    if sys.platform != "win32":
        return bool(select.select([fd], [], [], timeout)[0])
    import ctypes
    import msvcrt

    kernel32 = ctypes.windll.kernel32
    handle = ctypes.c_void_p(msvcrt.get_osfhandle(fd))
    if kernel32.GetFileType(handle) != 3:  # FILE_TYPE_PIPE
        return True
    avail = ctypes.c_uint32()
    deadline = time.monotonic() + timeout
    while True:
        if not kernel32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(avail), None):
            return True
        if avail.value > 0:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.005)


def _git_is_talking(args: list[str]) -> bool:
    """True when ``<name> <seafile url>`` has git's first word waiting on stdin, which is not a terminal.  Peeking does
    not consume the byte stream: the helper still reads ``capabilities`` itself."""
    if len(args) != 2 or not args[1].lower().startswith("seafile://"):
        return False
    try:
        stdin = sys.stdin
        if stdin is None or stdin.isatty():
            return False
        raw: Any = stdin.buffer
        if not _stdin_ready(raw):
            return False
        return bool(raw.peek(12)[:12].startswith(b"capabilities"))
    except Exception:
        return False


_PROTOCOL_WORDS = (b"capabilities", b"list", b"option", b"fetch", b"push", b"import", b"export", b"connect", b"stateless-connect")


def _a_program_is_talking() -> bool:
    """True when a word of the helper protocol, or the start of one, waits on stdin: another program than git may send ``list`` first, or a word in pieces."""
    try:
        stdin = sys.stdin
        if stdin is None or stdin.isatty():
            return False
        raw: Any = stdin.buffer
        if not _stdin_ready(raw):
            return False
        head = bytes(raw.peek(12)[:12]).split(b"\n")[0].split(b" ")[0]
    except Exception:
        return False
    return bool(head) and any(word.startswith(head) for word in _PROTOCOL_WORDS)


def _is_git_invoking_the_helper(args: list[str]) -> bool:
    """True when ``<subcommand-name> <seafile url>`` is git talking, not a person.

    Both shapes are ``name url``, so argv cannot tell them apart.  Git, and only
    git, runs a helper with ``GIT_DIR`` set and the protocol waiting on stdin.
    """
    return bool(os.environ.get("GIT_DIR")) and _git_is_talking(args)


class _Terminated(SystemExit):
    """The exit a termination signal asks for, told apart so that it can be reported."""


def _unwind_on_termination() -> None:
    """Turn SIGTERM (and Ctrl-Break on Windows) into an exit that unwinds.

    A bare SIGTERM ends the process without running ``finally`` blocks, so the
    lock ticket of a push cut off by a CI timeout or a ``kill`` stayed on the
    server for a full lease -- for every other machine; the dead-PID shortcut
    only helps the same one.  Raising ``SystemExit`` instead lets
    ``RemoteLock.__exit__`` delete the ticket.  Not installable off the main
    thread, and a console without the signal simply keeps its default.
    """
    def handler(signum: int, frame: Any) -> None:
        raise _Terminated(128 + signum)

    for name in ("SIGTERM", "SIGBREAK", "SIGHUP"):
        number = getattr(signal, name, None)
        if number is None:
            continue
        try:
            signal.signal(number, handler)
        except (ValueError, OSError):
            pass


def main() -> int:
    """Run the command; Ctrl-C ends it with a line and exit 130, not a traceback.

    SIGTERM already unwinds (``_unwind_on_termination``); an interrupt left ``cli.main`` as a
    traceback (review dfd2269, fable-B8).  The ``finally`` blocks, a lock release among them, run
    before this catches it.
    """
    try:
        with stderr_may_close():
            return _main()
    except KeyboardInterrupt:
        sys.stderr.write("\nError: interrupted: the run was stopped before it finished.\n")
        return 130
    except OSError as ex:
        sys.stderr.write(f"\nError: {local_failure(ex)}\n")
        return 1
    except GitError as ex:          # git had no time or no memory in a command that has no words of its own for it (W720)
        sys.stderr.write(f"\nError: {ex}\n")
        return 1
    except _Terminated as stop:
        # Raised so that `finally` blocks run (the lock is released); without
        # this line a push cut off by a timeout ends with no output at all.
        sys.stderr.write(f"\nError: stopped by a termination signal (exit status {stop.code}).\n")
        raise


def _main() -> int:
    utf8_mode.restart_if_needed(refuse=sys.argv[1:2] == ["snapshot"])
    _unwind_on_termination()
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(newline="\n", encoding="utf-8")
        except Exception:
            pass
    if hasattr(sys.stdin, "reconfigure"):
        try:
            sys.stdin.reconfigure(encoding="utf-8")
        except Exception:
            pass
    if hasattr(sys.stderr, "reconfigure"):
        # A library name or path with non-ASCII characters on a legacy Windows
        # code page would otherwise raise UnicodeEncodeError from a diagnostic
        # write -- in the middle of a push.  ``replace`` keeps the message
        # readable and, above all, keeps it from becoming the failure.
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    args = sys.argv[1:]
    if not args or args[0] in ("-h", "--help", "help"):
        print_help()
        return 0
    if args[0] in ("-v", "--version"):
        return _cmd_version([])

    command = args[0]
    if (command in _HANDLERS or command in REMOVED_COMMANDS) and _is_git_invoking_the_helper(args):
        # A remote *named* like a subcommand (`gc`, `test`, `unlock`) is run by
        # git as `git-remote-seafile <that name> <url>`; without this,
        # `git fetch gc` ran a full compaction.
        return _run_helper(args)
    if command in REMOVED_COMMANDS:
        return _refuse(f"{command} was removed in 0.12; type: {REMOVED_COMMANDS[command]}")
    if command in _HANDLERS:
        if command not in ("snapshot", "login"):          # which clean theirs; here once for all, so no command prints or stores a password typed in the address (W705)
            args = [command, *map(without_password, args[1:])]
        # `snapshot` has a full help of its own; every other command is rendered
        # from the table above.
        if command != "snapshot" and any(arg in ("-h", "--help") for arg in args[1:]):
            print_command_help(command)
            return 0
        removed = _removed_option(command, args[1:])
        if removed is not None:
            return _refuse(removed)
        if command != "snapshot" and command in _COMMAND_TABLE:
            unknown = _unknown_option(command, args[1:])
            if unknown is not None:
                return _refuse(
                    f"no such option '{unknown}' for the {command} command; "
                    f"see: git-remote-seafile {command} --help"
                )
            extra = _extra_word(command, args[1:])
            if extra is not None:
                return _refuse(f"the {command} command takes no '{mask_url(extra)}'; see: git-remote-seafile {command} --help")
        return _HANDLERS[command](args[1:])

    # A misspelt command before an address has the shape of git's own call, and ended 0 without a word (walk-through of
    # 2026-12-25, finding 15).  Not by GIT_DIR: ``git ls-remote <address>`` outside a repository sets none.
    if len(args) > 1 and not command.lower().startswith("seafile://") and (len(args) != 2 or not _a_program_is_talking()):
        return _unknown_command(command)
    return _run_helper(args)


if __name__ == "__main__":
    sys.exit(main())
