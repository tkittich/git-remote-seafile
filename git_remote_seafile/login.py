"""login.py - ``git-remote-seafile login``: trade a password for an API token and keep the token.

Without the Seafile desktop client the only way to authenticate was to fetch a
token by hand (``curl -d username=... /api2/auth-token/``) and write
``~/.git-seafile.json`` yourself.  This does that, once, and never stores the
password: it is read from the terminal, sent once to the server's own token
endpoint, and dropped.
"""

from __future__ import annotations

import getpass
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse, urlsplit

import requests

from .git_util import drop_leftovers
from .report import CommandReport, Usage, shown
from .url import holds_login, is_loopback_host, normalize_netloc, on_this_computer, shown_server

OTP_HEADER = "X-SEAFILE-OTP"
CONFIG_NAME = ".git-seafile.json"
TIMEOUT_SECONDS = 30


class LoginError(Exception):
    """A login that cannot go on; the message is what the user is told."""


def _is_loopback(server: str) -> bool:
    # The host as a URL parser reads it: cutting the port off the netloc at the last
    # colon turned `[::1]` into `:` (review 4f1cdd4, deepseek-v4.1-flash G1.1), so
    # `http://[::1]` was refused while the client treats it as loopback.
    try:
        host = urlparse(server if "://" in server else f"//{server}").hostname or ""
    except ValueError:
        return False
    return is_loopback_host(host)


def normalise_server(raw: str) -> str:
    """``seafile.example.com`` -> ``https://seafile.example.com``; a path is kept."""
    server = raw.strip().rstrip("/")
    if not server:
        raise LoginError("no server was given")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in server):
        raise LoginError("the server address has a space or a control character in it: type the address alone, as the browser shows it")
    if re.match(r"(?i)https?:(?!//)", server) and not re.fullmatch(r"(?i)https?:\d+(?:/.*)?", server):          # one slash: the rest, a password too, was read as a path and printed
        raise LoginError("the server address needs two slashes after 'https:', as in https://seafile.example.com")
    if "://" not in server:
        server = "https://" + server
    if not server.lower().startswith(("https://", "http://")):
        raise LoginError(f"'{shown_server(raw)}' is not an http(s) server address")
    if holds_login(server):
        # A password typed into the address was printed back and saved in the config file
        # beside the line saying the password is not (review dfd2269, fable-B3).  The message
        # does not repeat the address.
        raise LoginError(
            "the server address has a user name or password in it; give the address alone "
            "and use --user NAME (the password is asked for, and never saved)"
        )
    try:
        named = bool(urlsplit(server).hostname) and urlsplit(server).port != 0
    except ValueError:
        named = False
    if not named:
        raise LoginError(f"'{shown_server(raw)}' is not a server address: one looks like https://seafile.example.com")
    host = urlsplit(server).hostname or ""
    if ":" not in host:
        try:
            host.encode("idna")
        except UnicodeError:
            raise LoginError(f"'{shown_server(raw)}' is not a valid server host name") from None
    if server.lower().startswith("http://") and not _is_loopback(server):
        # The password would cross the network readable by anything on the path.
        raise LoginError(
            f"{server} is plain HTTP, and a password sent over it can be read on the way; "
            "use the https:// address"
        )
    return server


def request_token(
    server: str,
    username: str,
    password: str,
    otp: str | None = None,
    *,
    post: Callable[..., Any] | None = None,
) -> Any:
    """POST the credentials to the server's token endpoint and return the response."""
    headers = {OTP_HEADER: otp} if otp else {}
    do_post = post or requests.post
    try:
        # Never follow a redirect: a 307/308 re-sends the body, and the body is the
        # password, to whatever host the answer names -- whose token would then be
        # saved as this server's.
        resp = do_post(
            f"{server}/api2/auth-token/",
            data={"username": username, "password": password},
            headers=headers,
            timeout=TIMEOUT_SECONDS,
            allow_redirects=False,
            proxies={"http": "", "https": ""} if on_this_computer(server) else None,          # an empty one wins over HTTP_PROXY, which would have read the password (W795)
            auth=_no_netrc,          # an auth that changes nothing keeps requests from reading ~/.netrc and adding its password to this request (EDGE_CASES Y18)
        )
    except requests.RequestException as ex:
        raise LoginError(f"cannot reach {server}: {type(ex).__name__}") from None
    status = getattr(resp, "status_code", 0)
    if isinstance(status, int) and 300 <= status < 400:
        try:
            target = shown(urlparse(str(resp.headers.get("Location", ""))).netloc) or "another address"
        except ValueError:
            target = "another address"
        raise LoginError(
            f"{server} redirected the login to {target}; the password was not sent there. "
            "Use the address the server answers on (its https:// address, without a redirect)"
        )
    return resp


def _needs_otp(resp: Any) -> bool:
    return resp.status_code == 400 and str(resp.headers.get("X-Seafile-OTP", "")).lower() == "required"


def _no_netrc(request: Any) -> Any:
    return request


def _no_surrogates(value: str, label: str) -> str:
    """Refuse surrogate characters (from non-UTF-8 terminal input) before sending or saving."""
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
        raise LoginError(f"the {label} contains characters that are not valid UTF-8")
    return value


def obtain_token(
    server: str,
    username: str,
    password: str,
    *,
    ask: Callable[[str], str],
    post: Callable[..., Any] | None = None,
) -> str:
    """The API token for these credentials, asking for a two-factor code if the server wants one."""
    resp = request_token(server, username, password, post=post)
    asked_otp = _needs_otp(resp)
    if asked_otp:
        otp = _no_surrogates(ask("Two-factor code: ").strip(), "two-factor code")
        resp = request_token(server, username, password, otp, post=post)
    if resp.status_code == 200:
        try:
            token = resp.json().get("token")
        except (ValueError, AttributeError):
            token = None
        if isinstance(token, str) and token:
            return token
        raise LoginError(
            f"{server} answered with HTTP 200 but no token; check the server address "
            "(a proxy or login page?)"
        )
    if resp.status_code == 400:
        raise LoginError(
            f"{server} refused that username or password"
            + (" or two-factor code" if asked_otp else "")
        )
    if resp.status_code == 404:
        raise LoginError(f"{server} has no Seafile API at /api2/auth-token/; check the server address")
    raise LoginError(f"{server} answered the login with HTTP {resp.status_code}")


def _held(config_path: Path) -> "dict[str, Any]":
    """What the credentials file holds; ``LoginError`` for one that cannot be read: writing over it dropped the account it held without a word (review r61)."""
    try:
        loaded = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:          # not ``is_file``: it is "no" for a folder that cannot be asked too, and the accounts in the file were written over (W636)
        return {}
    except (OSError, ValueError) as ex:
        raise LoginError(f"{config_path} is not valid JSON, or cannot be read ({ex}); nothing was changed. Fix or remove it, "
                         "then sign in again") from None
    if not isinstance(loaded, dict):
        raise LoginError(f"{config_path} does not hold settings (a JSON object); nothing was changed. Fix or remove it, then sign in again")
    return loaded


def _same_server(held: str, server: str) -> bool:
    """Whether the address a settings file holds is *server*.  One that nobody can read, mended by hand, is another: it ended the login after the password was given (W692)."""
    try:
        return normalize_netloc(held) == normalize_netloc(server)
    except ValueError:
        return False


def save_credentials(
    config_path: Path, server: str, token: str | None, username: str, *, credential_store: str | None = None
) -> str | None:
    """Write the server and token to *config_path*, owner-only; return a note if one replaced another server.

    Other keys in an existing file are kept.  The file is replaced atomically so
    an interruption cannot leave half a token.  With ``credential_store="git"`` the
    token lives in git's credential store (CREDENTIAL.md R7): *token* is ``None``,
    any ``token`` key left by an earlier plaintext login is removed (it would
    outrank the store), and the file says where to look.
    """
    existing, note = _held(config_path), None
    left = Path(os.path.realpath(config_path)) if config_path.is_symlink() else None          # a settings folder that is shared or backed up
    behind = left if left is not None and credential_store and existing.get("token") else None          # no token is written, and the old one must go where it is (W778)
    old = existing.get("server")
    if isinstance(old, str) and old and not _same_server(old, server):
        note = f"the file held an account for {shown_server(old)}; it now holds {server} (one account per file)"
    if credential_store:
        existing.pop("token", None)
        existing.update({"server": server, "username": username, "credential_store": credential_store})
    else:
        existing.pop("credential_store", None)          # a file token replaces a git-credential one: leaving both would keep a note that no token is in the file
        existing.update({"server": server, "token": token, "username": username})
    if behind is not None:
        try:
            _write_settings(behind, existing)
            return note
        except OSError:
            pass          # a folder that cannot be written: said below
    if left is not None and _held(left).get("token"):
        told = f"{config_path} was a link and is a file of its own now; {left} still holds the token of an earlier login"
        note = f"{note}. {told}" if note else told
    _write_settings(config_path, existing)
    return note


def _write_settings(config_path: Path, settings: "dict[str, Any]") -> None:
    drop_leftovers(config_path.parent, re.compile(r"\.git-seafile-[0-9a-z_]{8}\.tmp"))          # it holds a token
    fd, tmp_name = tempfile.mkstemp(prefix=".git-seafile-", suffix=".tmp", dir=str(config_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(settings, handle, indent=2)
            handle.write("\n")
        if os.name != "nt":
            os.chmod(tmp_name, 0o600)
        for attempt in range(5 if os.name == "nt" else 1):
            try:
                os.replace(tmp_name, config_path)
                break
            except PermissionError:
                if attempt == 4 or os.name != "nt":
                    raise
                time.sleep(0.05)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _store_in_git(path: Path, server: str, token: str, username: str, *, required: bool, report: CommandReport) -> "int | None":
    """Keep the token in git's credential store (CREDENTIAL.md R7): approve, prove by read-back, then drop the plaintext.

    ``None`` when git did not keep it and *required* is false: nothing was changed, and the caller writes the file.
    """
    from . import gitcred

    name = f"{gitcred.USERNAME}+{username}"
    try:
        stored = gitcred.have_git() and gitcred.approve(server, name, token)
    except gitcred.CredentialRequestError as ex:
        if not required:
            return None
        report.error(f"{ex}; nothing was saved.")
        return report.finish()
    if not stored:
        if not required:
            return None
        # `git credential approve` exits 0 with no helper or a failing one, so only the read-back says.
        report.error(
            "git's credential store did not keep the token (no credential.helper configured, "
            "or the helper refused it); nothing was changed. Fix the helper, or log in without "
            "--store credential."
        )
        return report.finish()
    try:
        note = save_credentials(path, server, None, username, credential_store="git")
    except (LoginError, OSError) as ex:
        report.error(f"the token is in git's credential store as '{name}', but {path} could not be written, so it is not used yet: {ex}")
        return report.finish()
    if note:
        report.note(f"{note}.")
    report.say(
        f"Logged in to {server} as {username}; the token is in git's credential store as '{name}', "
        f"and {path} holds no token (the password is not saved)."
    )
    report.say("For scripts: a scheduled job that runs without your desktop session may not reach it; "
               "`login --store file` writes the token to the file instead.")
    report.say("Next: git-remote-seafile doctor <seafile://library/path> to check a destination.")
    return report.finish()


def _why_the_file(path: Path, server: str) -> "str | None":
    """Why the default keeps the token in the file: moving it would break something that works now."""
    from . import gitcred

    try:
        held = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        held = None
    if isinstance(held, dict) and held.get("token") and isinstance(held.get("server"), str) \
            and _same_server(held["server"], server):
        return "the file already holds a token for this server, and something may be relying on it"
    if gitcred.have_git() and gitcred.forgets_by_itself(server):
        return "git's credential helper is `cache`, which forgets the token after a while"
    return None


def _has_console() -> bool:
    """Windows answers ``isatty`` yes for ``NUL``, and ``getpass`` then waits on a console nobody types into."""
    if sys.platform != "win32":
        return True
    import ctypes
    import msvcrt

    mode = ctypes.c_uint32()
    return bool(ctypes.windll.kernel32.GetConsoleMode(ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdin.fileno())), ctypes.byref(mode)))


def _ask_credentials(
    server_arg: str | None,
    user_arg: str | None,
    known_server: str | None,
    ask: Callable[[str], str],
    ask_secret: Callable[[str], str],
    post: Callable[..., Any] | None,
) -> tuple[str, str, str]:
    default = known_server or ""
    raw = _no_surrogates(server_arg or ask(f"Seafile server{f' [{default}]' if default else ''}: ").strip() or default, "server address")
    server = normalise_server(raw)
    username = _no_surrogates(user_arg or ask("Username (your email): ").strip(), "username")
    if not username:
        raise LoginError("no username was given")
    password = _no_surrogates(ask_secret("Password: "), "password")
    if not password:
        raise LoginError("no password was given")
    return server, username, obtain_token(server, username, password, ask=ask, post=post)


def run_login(
    args: list[str],
    *,
    ask: Callable[[str], str] = input,
    ask_secret: Callable[[str], str] = getpass.getpass,
    post: Callable[..., Any] | None = None,
    config_path: Path | None = None,
    known_server: str | None = None,
    interactive: bool | None = None,
) -> int:
    """``login [<server>] [--user NAME] [--store credential|file]``.  Returns the exit code."""
    server_arg: str | None = None
    user_arg: str | None = None
    store: str | None = None
    usage = "git-remote-seafile login [<server>] [--user NAME] [--store credential|file]"
    report = CommandReport(routes={"note": "err"})          # what is not the result is said on stderr
    it = iter(args)
    for arg in it:
        if arg == "--user":
            user_arg = next(it, None)
            if not user_arg:
                return report.usage(Usage("", usage))
        elif arg == "--store":
            store = next(it, None)
            if store not in ("credential", "file"):
                return report.usage(Usage("", usage))
        elif arg.startswith("-") or server_arg is not None:
            return report.usage(Usage("", usage))
        else:
            server_arg = arg
    if interactive is None:
        interactive = sys.stdin is not None and sys.stdin.isatty() and _has_console()
    if not interactive:
        report.error(
            "login asks for your password, which needs a terminal. For a script or CI set "
            "SEAFILE_SERVER and SEAFILE_TOKEN instead (User Guide section 6)."
        )
        return report.finish()
    path = config_path or Path.home() / CONFIG_NAME
    try:
        _held(path)          # judged before a password is asked for and a token stored (W590)
        server, username, token = _ask_credentials(server_arg, user_arg, known_server, ask, ask_secret, post)
    except LoginError as ex:
        report.error(f"{ex}")
        return report.finish()
    except UnicodeError as ex:
        report.error(f"the input could not be decoded as UTF-8 ({ex})")
        return report.finish()
    except (EOFError, KeyboardInterrupt):
        sys.stderr.write("\n")
        report.error("login cancelled; nothing was saved.")
        return report.finish()
    if store is None and (why := _why_the_file(path, server)):
        report.note(f"{why}, so the token goes into {path} (`--store credential` chooses git's store).")
    elif store != "file":
        done = _store_in_git(path, server, token, username, required=store == "credential", report=report)
        if done is not None:
            return done
        report.note(f"git has no credential store that kept the token, so it goes into {path}.")
    try:
        note = save_credentials(path, server, token, username)
    except LoginError as ex:
        report.error(f"{ex}")
        return report.finish()
    except OSError as ex:
        report.error(f"the token could not be saved to {path}: {ex}")
        return report.finish()
    if note:
        report.note(f"{note}.")
    report.say(f"Logged in to {server} as {username}; the token is saved in {path} (the password is not).")
    report.say("Next: git-remote-seafile doctor <seafile://library/path> to check a destination.")
    return report.finish()
