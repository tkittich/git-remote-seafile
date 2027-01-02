"""gitcred.py - the ``git credential`` fallback (specified in CREDENTIAL.md).

A machine with no ``SEAFILE_TOKEN``, no ``~/.git-seafile.json`` and no desktop
client can keep its token in whatever store git already uses (the Windows
Credential Manager, the macOS keychain, libsecret) instead of a plaintext file.

Three rules shape everything here:

* **Never prompt, never hang.**  ``GIT_TERMINAL_PROMPT=0`` stops only git's own
  terminal prompt; an askpass program (an editor's integrated terminal sets one)
  and Git Credential Manager have switches of their own, so all of them are set
  and the child runs in its own process group, which is killed as a whole at the
  limit so a helper's own child cannot outlive the call or hold a pipe.
* **Only ever our own entries.**  The username is always ``seafile-token`` or
  ``seafile-token+<account>``, never empty: with none, a helper returns whatever
  it has for the host, which on a shared host is the user's Git password.  A
  credential that comes back under another username is ignored, and ``reject``
  is only ever sent for an entry we asked for.
* **No secret outside standard input.**  The token travels on the child's
  standard input; the environment switches are not secrets.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from . import children
from .url import host_of

#: The username of every credential this module stores or asks for.
USERNAME = "seafile-token"

#: Seconds before the whole process group is killed.
TIMEOUT = 20.0

#: The switches that close every way git or a helper can ask the user.  None of
#: them is a secret.  ``GCM_ALLOW_WINDOWSAUTH=false`` is the one that stops Git
#: Credential Manager probing the Seafile host (an HTTP HEAD, for Windows
#: integrated authentication) on a lookup that finds nothing; the generic-provider
#: switch alone does not (measured, Windows, GCM 2.9.1).
_QUIET_ENV = {
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_ASKPASS": "",
    "SSH_ASKPASS": "",
    "GCM_INTERACTIVE": "never",
    "GCM_PROVIDER": "generic",
    "GCM_ALLOW_WINDOWSAUTH": "false",
}

_QUIET_ARGS = [
    "-c", "core.askPass=",
    "-c", "credential.interactive=never",
    "-c", "credential.useHttpPath=true",
]

_DEFAULT_PORTS = {"https": 443, "http": 80}
_BAD = re.compile(r"[\x00-\x1f\x7f]")


class CredentialRequestError(ValueError):
    """The server address cannot be turned into a safe credential request."""


@dataclass
class Found:
    """What ``fill`` returned for one of our usernames."""

    token: str
    username: str


@dataclass
class Outcome:
    """The result of a lookup: a credential, or why there is none."""

    found: Found | None = None
    tried: list[str] = field(default_factory=list)
    note: str = ""


def usernames(account: str | None) -> list[str]:
    """The names to try, most specific first."""
    if account:
        return [f"{USERNAME}+{account}", USERNAME]
    return [USERNAME]


def _clean(name: str, value: str) -> str:
    if not value or _BAD.search(value) or any(ch in value for ch in " \t"):
        raise CredentialRequestError(f"the {name} {value!r} is not safe to hand to git credential")
    return value


def _as_the_request_goes(host: str) -> str:
    """The ASCII form of *host* that the HTTP requests use.  Python's own codec makes ``ss`` of the German sharp s, which is another domain: git was asked for the token of that one,
    and it went to this one (W757)."""
    import requests

    return urlsplit(str(requests.Request("GET", f"https://{host}/").prepare().url)).hostname or ""


def build_request(server_url: str, username: str) -> dict[str, str]:
    """The ``key=value`` fields of one credential request, validated.

    The host is lower-cased, converted to ASCII (punycode) and loses a default
    port; the path loses its leading and trailing slashes (a leading slash is
    stored as ``//path`` by git's own ``credential-store`` and then cannot be read
    back); a URL with userinfo is refused, and so is any field with a control
    character, which is how a newline would smuggle in a second field.
    """
    parts = urlsplit(server_url.strip())
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        raise CredentialRequestError("the server address is not an http or https URL")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise CredentialRequestError("the server address carries a user name or password; remove it")
    if _BAD.search(server_url):
        raise CredentialRequestError("the server address has a control character")
    try:
        host = host_of(parts)
        port = parts.port
    except ValueError as ex:
        raise CredentialRequestError("the server address has no valid host name or port") from ex
    if not host:
        raise CredentialRequestError("the server address has no host")
    try:
        host = host.encode("idna").decode("ascii") if host.isascii() else _as_the_request_goes(host)
    except (UnicodeError, ValueError) as ex:
        raise CredentialRequestError(f"the host {host!r} is not a valid name") from ex
    host = _clean("host", host.lower())
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        host = f"{host}:{port}"
    request = {"protocol": scheme, "host": host}
    path = parts.path.strip("/")
    if path:
        request["path"] = _clean("path", path)
    request["username"] = _clean("username", username)
    return request


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env.update(_QUIET_ENV)
    return env


def _run(action: str, fields: dict[str, str], timeout: float) -> tuple[int | None, str]:
    """Run ``git credential <action>`` with ``fields`` on standard input.

    Returns ``(returncode, stdout)``; ``returncode`` is ``None`` when git is
    missing or the limit was hit (the process group is killed).
    """
    payload = "".join(f"{k}={v}\n" for k, v in fields.items()) + "\n"
    kwargs: dict = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    try:
        done = children.run(
            ["git", *_QUIET_ARGS, "credential", action],
            input=payload, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=_env(), timeout=timeout,
            encoding="utf-8", errors="surrogateescape", **kwargs,          # git's own encoding: the machine's could not hold every user name (W591)
        )
    except (OSError, subprocess.TimeoutExpired):
        return None, ""
    return done.returncode, done.stdout or ""


def _parse(out: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in out.replace("\r\n", "\n").split("\n"):
        key, sep, value = line.partition("=")
        if sep:
            fields[key] = value
    return fields


def fill(server_url: str, account: str | None = None, timeout: float = TIMEOUT) -> Outcome:
    """Ask git for our token for ``server_url``.

    Tries ``seafile-token+<account>`` then ``seafile-token``.  An answer whose
    username is not the one sent, or whose path differs from the one sent, is
    ignored: a helper must not be able to hand us someone else's credential.
    """
    outcome = Outcome()
    for name in usernames(account):
        outcome.tried.append(name)
        request = build_request(server_url, name)
        code, out = _run("fill", request, timeout)
        if code is None:
            outcome.note = "git credential did not answer in time (or git is missing)"
            continue
        if code != 0:
            continue
        answer = _parse(out)
        token = answer.get("password", "")
        if not token or answer.get("username", name) != name:
            continue
        if "path" in answer and answer["path"].strip("/") != request.get("path", ""):
            continue
        outcome.found = Found(token=token, username=name)
        return outcome
    return outcome


def approve(server_url: str, username: str, token: str, timeout: float = TIMEOUT) -> bool:
    """Store ``token`` under our name and prove it by reading it back.

    Call only after the token authenticated.  False means it was not stored (R7:
    ``login`` must then leave an existing plaintext ``token`` alone)."""
    request = build_request(server_url, username)
    if not token or _BAD.search(token):          # a line feed would add fields to the request; the token is never echoed
        return False
    request["password"] = token
    code, _ = _run("approve", request, timeout)
    if code != 0:
        return False
    # ``git credential approve`` exits 0 with no helper, with a failing helper and when a
    # store rejects the name (measured, git 2.56 and GCM 2.9.1), so only a lookup proves it.
    lookup = build_request(server_url, username)
    code, out = _run("fill", lookup, timeout)
    if code != 0:
        return False
    answer = _parse(out)
    return answer.get("password") == token and answer.get("username", username) == username


def reject(server_url: str, username: str, timeout: float = TIMEOUT, *, token: str | None = None) -> bool:
    """Erase our stale entry, then check it is gone with one more ``fill``.

    Returns True when a following lookup finds nothing under ``username`` (or
    when a newer token has already replaced *token*).  Only ever called for an
    entry ``fill`` returned, after the server said 401.
    """
    request = build_request(server_url, username)
    if token is not None:
        code, out = _run("fill", request, timeout)
        if code == 0:
            current = _parse(out).get("password", "")
            if current and current != token:
                return True
    reject_req = dict(request)
    if token is not None and not _BAD.search(token):
        reject_req["password"] = token
    _run("reject", reject_req, timeout)
    code, out = _run("fill", request, timeout)
    if code is None:          # git did not answer (missing, or stopped at the limit): nothing says the entry is gone
        return False
    if code != 0:
        return True
    answer = _parse(out)
    current = answer.get("password", "")
    return not current or (token is not None and current != token)


def _strip_outer_quotes(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ("'", '"'):
        return token[1:-1]
    return token


def _split_helper_tokens(value: str) -> "list[str]":
    try:
        tokens = shlex.split(value, posix=False)
    except ValueError:
        tokens = value.strip().split()
    return [_strip_outer_quotes(t) for t in tokens if t]


def _is_cache_helper(value: str) -> bool:
    """Whether a ``credential.*.helper`` value names Git's in-memory cache helper."""
    words = _split_helper_tokens(value)
    if not words:
        return False
    first = words[0]
    if first == "cache":
        return True
    if first.startswith("!"):
        first_cmd = _strip_outer_quotes(first[1:])
        cmd = [w.replace("\\", "/").rsplit("/", 1)[-1].lower() for w in [first_cmd, *words[1:]] if w]
        if any(tok in ("git-credential-cache", "git-credential-cache.exe") for tok in cmd):
            return True
        return any(cmd[i] in ("git", "git.exe") and cmd[i + 1] == "credential-cache" for i in range(len(cmd) - 1))
    base = first.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if base in ("git-credential-cache", "git-credential-cache.exe"):
        return True
    # `git config --get-regexp` strips outer quotes from a single-path value containing spaces
    # (e.g. `"C:/Program Files/.../git-credential-cache.exe"` -> `C:/Program Files/...`).
    whole_base = _strip_outer_quotes(value.strip()).replace("\\", "/").rsplit("/", 1)[-1].lower()
    return whole_base in ("git-credential-cache", "git-credential-cache.exe")


def _scope_matches(scope: str, server_url: str) -> bool:
    from urllib.parse import urlparse
    target = server_url.strip().rstrip("/").lower()
    parsed = urlparse(target)
    host = parsed.netloc.lower()
    base = f"{parsed.scheme.lower()}://{host}" if parsed.scheme and host else target
    s = scope.strip().rstrip("/").lower()
    if not s or s.endswith("://") or s.endswith(":"):
        return False
    return s in (target, base, host) or target.startswith(s + "/")


def forgets_by_itself(server_url: str | None = None) -> bool:
    """True when git's credential helper keeps a token only in memory (``cache``: 15 minutes by default)."""
    try:
        proc = subprocess.run(
            ["git", "config", "--get-regexp", r"^credential(\..+)?\.helper$"],
            capture_output=True, encoding="utf-8", errors="surrogateescape",
            timeout=TIMEOUT, env=_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    helpers_by_key: dict[str, list[str]] = {}
    for line in proc.stdout.replace("\r\n", "\n").split("\n"):
        parts = line.split(None, 1)
        if not parts:
            continue
        key = parts[0].lower()
        if server_url is not None and key != "credential.helper":
            scope = key.removeprefix("credential.").removesuffix(".helper")
            if not _scope_matches(scope, server_url):
                continue
        val = parts[1].strip() if len(parts) == 2 else ""
        if not val:
            if server_url is not None:
                helpers_by_key.clear()
            else:
                helpers_by_key.pop(key, None)
        else:
            helpers_by_key.setdefault(key, []).append(val)
    return any(_is_cache_helper(v) for values in helpers_by_key.values() for v in values)


def have_git() -> bool:
    try:
        return subprocess.run(
            ["git", "--version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


__all__ = [
    "CredentialRequestError", "Found", "Outcome", "USERNAME", "approve", "build_request", "fill",
    "have_git", "reject", "usernames",
]
