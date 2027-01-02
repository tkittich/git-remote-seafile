"""Where the token and the server come from: environment, config file, git credential store, the desktop client's accounts.

Part of ``SeafileClient`` (``client.py``): this is a mixin of it, moved out without a change to any method.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from pathlib import Path
import sys
from typing import Any, TYPE_CHECKING
from urllib.parse import urlparse
from . import gitcred
from .url import holds_login, is_loopback_host, normalize_netloc, server_without_login, shown_server
from .sqlite_read import open_live_sqlite_ro
from .client_base import ListedButUnreadableError, MAX_TEXT_FILE_BYTES, NotAFileError, RefusedWrite, SeafileAPIError, SeafileAuthError, SeafileConnectionError, SeafilePermanentError, TransferAborted, UploadCorruptedError, UploadSourceChangedError, WriteRefused, _FAN_OUT, _HEX2, _LAYOUT_DIR_NAMES, _LINK_IN_ERROR, _STORE_LAYOUT, _denied_hint, _inside_scope, _is_layout_dir, _is_seafile_copy_of, _link_authority_is_sane, _refuse_write, _scrub_transfer_error, _transfer_authority  # noqa: F401

from .client_host import ClientHost

if TYPE_CHECKING:
    from types import ModuleType

def _client() -> "ModuleType":
    """The ``client`` module, looked up when needed: it imports this one, and tests patch names on it."""
    from . import client

    return client

#: ``(server, user, token hash)`` already approved by this process: a worker thread makes a client of its own, and each one used to run two git processes for the same answer
_APPROVED: "set[tuple[str, str, str]]" = set()
_APPROVED_LOCK = threading.Lock()

_SAID_UNUSED: "list[bool]" = []
_SAID_PASSED_OVER: "list[tuple[str, str]]" = []


class _CredentialsMixin(ClientHost):
    """Where the token and the server come from: environment, config file, git credential store, the desktop client's accounts."""

    def _adopt_token(self, token: str | None, source: str) -> None:
        """Take a token, warning if it is about to travel in the clear.

        A Seafile token is a bearer credential: sent over plain HTTP, anything
        on the network path can read it and use it.  The scheme is the user's
        choice in the URL, so this warns rather than refuses -- but it warns on
        every adoption, because the alternative is a credential silently
        leaving the machine readable.

        Loopback is exempt.  A Seafile desktop client on `http://localhost` is
        not on a network path, and warning on every `git push` for those users
        would train them to ignore the message.
        """
        self._require_usable_server()
        self.token = token
        self._token_source = source
        if not token or not self.server_url.lower().startswith("http://"):
            return
        host = (urlparse(self.server_url).hostname or "").lower()
        if is_loopback_host(host):
            return
        sys.stderr.write(
            f"Warning: {source} is being sent to {shown_server(self.server_url)} over plain HTTP, "
            "where anything on the network path can read it. Use https:// instead.\n"
        )
        sys.stderr.flush()

    def _refuse_an_unclear_login(self) -> None:
        if holds_login(server_without_login(str(self.server_url or ""))):
            raise SeafileAuthError("the server's address has a user name and password in it, or an \"@\" that may end one, and it cannot be told where the server's name begins: "
                                   "write it without them, as in https://seafile.example.com (they are never used)")

    def _require_usable_server(self) -> None:
        """Refuse a server that is no address, or one whose login cannot be told from its host, before a token is looked for or sent (W692, W779)."""
        self.server_url = server_without_login(str(self.server_url).strip().rstrip("/"))          # a user name and password there are never used, and it is printed
        self._refuse_an_unclear_login()
        try:
            server = urlparse(self.server_url)
            known = server.scheme in ("http", "https") and bool(server.hostname)
        except ValueError:
            known = False
        if not known:
            raise SeafileAuthError(f"'{shown_server(self.server_url)}' is not the address of a Seafile server: one looks like https://seafile.example.com")

    def _require_usable_login(self) -> None:
        """Refuse a server that is no address and a token that no header can carry, before anything is asked.

        The library behind the requests names a header it cannot send in its error, value and all: a token
        file that ended in a line break printed the token.  And an address without its ``https://`` read as
        a network fault, which sent the person looking for one."""
        self._require_usable_server()
        if self.token:
            self.token = str(self.token).strip()
            if not re.fullmatch("[!-~]+", self.token):
                raise SeafileAuthError(f"{self._token_source or 'the token'} holds a character that is in no token (a space, a line break or a letter with an accent): "
                                       "copy it again, or run 'git-remote-seafile login'")

    def _note_plaintext_token(self, config_path: Path) -> None:
        """Say once that a token kept in the config file is deprecated in favour of git's credential store.

        A ``Notice:``, not a ``Warning:``: the token still works and a job run with ``--exit-warnings``
        must not start failing for it.  Deprecation policy: announced in 0.11, the file token is kept
        working until a later release says otherwise.
        """
        sys.stderr.write(
            f"Notice: the token in {config_path} is stored as plain text, which is deprecated. "
            "Run 'git-remote-seafile login --store credential' to keep it in git's credential store "
            "instead; the file token still works in 0.12.\n"
        )
        sys.stderr.flush()

    def _load_credentials(self, require_token: bool = True) -> None:
        """Find a server and token: environment, then config file, then the
        Seafile desktop client's accounts.db.

        ``require_token=False`` accepts a server URL on its own.  With the
        default (``True``) the search keeps looking until it finds a server
        *and* a token, and raises if it cannot.  Each source is its own method;
        the first to adopt wins.
        """
        if self._credentials_from_env(require_token):
            return
        if require_token and os.environ.get("SEAFILE_TOKEN") and not (os.environ.get("SEAFILE_SERVER") or "").strip() and not _SAID_UNUSED:
            _SAID_UNUSED.append(True)          # once: a snapshot makes a client for each upload at a time
            sys.stderr.write("Note: SEAFILE_TOKEN is set without SEAFILE_SERVER, so it is not used: a token is only sent to the server it names. The saved login is used instead, if there is one.\n")
        config_path = Path.home() / ".git-seafile.json"
        found, cfg_server, cfg_token = self._credentials_from_config_file(config_path, require_token)
        if found:
            return
        self._refuse_an_unclear_login()          # an address without its ``https://`` may still be completed by the sources below
        # A file that says "credential_store": "git" for this server asks git first, so the desktop
        # client's account for the same server cannot outrank what `login --store credential` wrote.
        asked_git = self._config_wants_git
        if asked_git and self._credentials_from_git(require_token):
            return
        if self._credentials_from_accounts_db(require_token):
            return
        if not asked_git and self._credentials_from_git(require_token):          # not twice: each is a `git credential fill`
            return
        if not self.server_url or (require_token and not self.token):
            raise SeafileAuthError(
                self._missing_credentials_message(require_token, config_path, cfg_server, cfg_token)
            )

    def _credentials_from_env(self, require_token: bool) -> bool:
        """SEAFILE_SERVER / SEAFILE_TOKEN.  True when adopted.

        A token is only ever sent to the server it was *declared* for.  A bare
        SEAFILE_TOKEN used to be adopted for whatever server the URL happened to
        name -- so `git clone seafile://somewhere.example/lib/path`, a command a
        user is far more likely to have been handed than to have written,
        silently posted the user's Seafile token to that host.  That is a
        confused deputy: the URL is attacker-chosen, the credential is not.
        Scoping it costs an explicit SEAFILE_SERVER, and the failure message
        names the omission rather than reporting "no credentials".
        """
        env_server = server_without_login((os.environ.get("SEAFILE_SERVER") or "").strip())
        env_token = os.environ.get("SEAFILE_TOKEN")
        if env_server and (env_token or not require_token):
            if self._may_replace_server_url(env_server):
                self.server_url = env_server.rstrip("/")
                self._adopt_token(env_token, "SEAFILE_TOKEN")
                return True
        elif env_server and not self.server_url:          # it says which server: a saved login for another one was used, and the push went there without a word (W668)
            self.server_url = env_server.rstrip("/")
        return False

    def _may_replace_server_url(self, source_server: str) -> bool:
        """True when a server named by a credential source may stand in for ``self.server_url``.

        The same host and port, and never a step from ``https`` down to ``http``: the netloc
        comparison ignores the scheme, so an ``http://`` entry in ``SEAFILE_SERVER``, the config
        file or accounts.db replaced an explicit ``https://`` URL and the token went out in the
        clear (gemini-4-hydrogen-C1).
        """
        if not self.server_url:
            return True
        if normalize_netloc(source_server) != normalize_netloc(self.server_url):
            return False
        return not (
            self.server_url.lower().startswith("https://") and source_server.lower().startswith("http://")
        )

    def _credentials_from_config_file(
        self, config_path: Path, require_token: bool
    ) -> tuple[bool, str | None, str | None]:
        """``~/.git-seafile.json``.  Returns ``(adopted, server, token)``.

        The server and token are returned even when not adopted, so the failure
        message can name a token that arrived without a server beside it rather
        than treating the whole file as absent.
        """
        cfg_server: str | None = None
        cfg_token: str | None = None
        if not config_path.is_file():
            return False, None, None
        if os.name != "nt":
            try:
                mode = config_path.stat().st_mode
                if mode & 0o077:
                    sys.stderr.write(
                        f"Warning: {config_path} is accessible by others (mode {oct(mode & 0o777)}). "
                        f"Permissions should be set to 0600 (chmod 600 {config_path}) to protect credentials.\n"
                    )
            except Exception:
                pass
        try:
            cfg = json.loads(config_path.read_text(encoding="utf-8-sig"))          # Windows PowerShell writes a mark first
            cfg_server = server_without_login(str(cfg.get("server") or "").strip()) or None          # before anything reads it: a parser's error repeats it (W780)
            cfg_token = cfg.get("token")
            cfg_user = str(cfg.get("username") or cfg.get("user") or "")
            # The account name belongs to the server the file names (CREDENTIAL.md D2): a file
            # written for server A must not make a lookup for server B ask under A's account.
            if cfg_user and not self.username and (not cfg_server or self._may_replace_server_url(cfg_server)):
                self.username = cfg_user
            if cfg_server and (cfg_token or not require_token):
                if self._may_replace_server_url(cfg_server):
                    self.server_url = cfg_server.rstrip("/")
                    self._adopt_token(cfg_token, f"the token in {config_path}")
                    if cfg_token:
                        self._note_plaintext_token(config_path)
                    return True, cfg_server, cfg_token
            elif cfg_server and not cfg_token and cfg.get("credential_store") == "git":
                # `login --store credential` wrote this: the host is known, the token is in git's store.
                if self._may_replace_server_url(cfg_server):
                    self.server_url = cfg_server.rstrip("/")
                    self._config_wants_git = True
        except Exception as ex:
            # Not fatal -- accounts.db may still authenticate -- but silence
            # here means a user who mistyped a token in this file gets a bare
            # 401 with no hint that their config was rejected.
            sys.stderr.write(
                f"Warning: {config_path} could not be used ({ex}); "
                f"continuing with other credential sources.\n"
            )
            sys.stderr.flush()
        return False, cfg_server, cfg_token

    def _credentials_from_git(self, require_token: bool) -> bool:
        """The last source: ``git credential fill`` (CREDENTIAL.md).

        Only when a server is known (a git answer names no server of its own: the
        host and path of the request are the server, and git matched them) and a
        token is wanted.  Never prompts (see :mod:`gitcred`); any failure is a
        silent "nothing found" with a note for the error message.
        """
        self._git_credential_note = ""
        if not (self.server_url and require_token and not self.token):
            return False
        try:
            outcome = gitcred.fill(self.server_url, self.username)
        except gitcred.CredentialRequestError as ex:
            self._git_credential_note = f"git credential helper not asked: {ex}"
            return False
        if outcome.found is None:
            tried = ", ".join(outcome.tried)
            self._git_credential_note = f"git credential helper had nothing under {tried}" + (
                f" ({outcome.note})" if outcome.note else ""
            )
            return False
        self._adopt_token(outcome.found.token, "the token from the git credential helper")
        self._git_credential_username = outcome.found.username
        self._say_what_was_passed_over(f"the login of {outcome.found.username} in git's credential store")
        return True

    def _git_credential_worked(self) -> None:
        """Tell git's store the token it gave us authenticated (``approve``, once per client).

        Only for a token that came from git under our own name (R5): a token from the
        environment or a file is not git's to store."""
        if self._git_credential_username is None or self._git_credential_confirmed or not self.token:
            return
        self._git_credential_confirmed = True
        key = (self.server_url, self._git_credential_username, hashlib.sha256(self.token.encode("utf-8")).hexdigest())
        with _APPROVED_LOCK:
            if key in _APPROVED:                                    # one approve (two git processes) for the process, not for every client a worker thread makes
                return
            _APPROVED.add(key)
        try:
            gitcred.approve(self.server_url, self._git_credential_username, self.token)
        except gitcred.CredentialRequestError:
            pass

    def _git_credential_failed(self) -> None:
        """The server answered ``401`` for a token git gave us: erase that entry (``reject``).

        Never for any other source, and never for a ``403`` (a valid token without permission)."""
        username = self._git_credential_username
        if username is None:
            return
        self._git_credential_username = None
        try:
            if not gitcred.reject(self.server_url, username, token=getattr(self, "token", None)):
                sys.stderr.write(
                    f"Warning: could not erase the stale credential '{username}' from git's store; "
                    "remove it with your credential manager.\n"
                )
        except gitcred.CredentialRequestError:
            pass

    def _account_row(self, con: Any) -> tuple[str | None, str | None, str | None] | None:
        """The ``(url, token, username)`` row to use from an open accounts.db.

        With a server URL known, the most recently visited account on that
        server; without one, the most recently visited account.  Where the settings
        name the account, only that one: a push as somebody else went into their
        library of the same name (W587).  Older clients' schema has no ``username``
        column, so a failing three-column query falls back to two.  ``LookupError``
        means neither query ran.
        """
        target = normalize_netloc(self.server_url) if self.server_url else None
        for cols in ("url, token, username", "url, token"):
            try:
                rows = con.execute(f"SELECT {cols} FROM Accounts ORDER BY lastVisited DESC").fetchall()
                there = [(*r, None)[:3] for r in rows if not target or (r[0] and normalize_netloc(r[0]) == target)]
            except Exception:
                continue
            named = [r for r in there if not self.username or str(r[2] or "").casefold() == self.username.casefold()]
            if there and not named:
                others = ", ".join(sorted({str(r[2] or "an account it does not name") for r in there}))
                self._accounts_db_note = (f"the Seafile client on this machine is signed in there as {others}, not as {self.username}, the account "
                                          "the settings name, so its login was not used")
            return named[0] if named else None
        raise LookupError("accounts.db could not be queried")

    def _credentials_from_accounts_db(self, require_token: bool) -> bool:
        """The desktop client's accounts.db (Windows, Linux, macOS, seaf-cli)."""
        for db_path in _client().get_candidate_db_paths("accounts.db"):
            row = None
            with open_live_sqlite_ro(db_path) as con:
                try:
                    if con is None:
                        if not os.path.lexists(db_path):
                            continue
                        raise LookupError("accounts.db could not be copied")
                    row = self._account_row(con)
                except LookupError:
                    self._accounts_db_note = self._accounts_db_unread = f"{db_path} could not be read (the Seafile client may be writing it: try again)"          # W395
                    continue
            if row and row[0] and (row[1] or not require_token):
                # The account's URL is the one the desktop client works with,
                # path included when the server sits under one; the URL on the
                # command line can only name host and port.  Same authority, so
                # the token's scope is unchanged -- only the path is learned.
                if self._may_replace_server_url(row[0]):
                    self.server_url = server_without_login(str(row[0])).rstrip("/")
                self._adopt_token(row[1], "the token in the Seafile client's accounts.db")
                if row[2] and not self.username:
                    self.username = str(row[2])
                self._say_what_was_passed_over(f"the login of {row[2] or 'an account it does not name'} in {db_path}")
                return True
        return False

    def _say_what_was_passed_over(self, used: str) -> None:
        """An accounts.db that could not be read, and the login *used* instead: it may be another person's, whose library of the same name the push goes to (W763)."""
        unread = getattr(self, "_accounts_db_unread", "")
        if unread and (unread, used) not in _SAID_PASSED_OVER:
            _SAID_PASSED_OVER.append((unread, used))          # once: a snapshot makes a client for each upload at a time
            sys.stderr.write(f"Warning: {unread}; {used} is used instead.\n")
            sys.stderr.flush()

    def _missing_credentials_message(
        self,
        require_token: bool,
        config_path: Path,
        cfg_server: str | None,
        cfg_token: str | None,
    ) -> str:
        """Why no credentials were found, naming every source that looked usable.

        A skipped token that is not mentioned reads as "no credentials exist",
        and the user goes hunting for one that is already set.
        """
        if self.server_url:
            env_server = shown_server((os.environ.get("SEAFILE_SERVER") or "").strip())
            env_token = os.environ.get("SEAFILE_TOKEN")
            skipped: list[str] = []
            if env_token and not env_server:
                skipped.append(
                    "SEAFILE_TOKEN was set without SEAFILE_SERVER, so it was not used: "
                    "a token is only sent to the server it names, and a URL may name "
                    "any server. Set SEAFILE_SERVER to the server the token belongs to"
                )
            elif env_server and env_token and normalize_netloc(env_server) != normalize_netloc(self.server_url):
                skipped.append(
                    f"SEAFILE_SERVER names {normalize_netloc(env_server)}, so "
                    "SEAFILE_SERVER/SEAFILE_TOKEN were not used for this server; "
                    "they are only sent to the server they name"
                )
            elif env_server and not env_token and normalize_netloc(env_server) == normalize_netloc(self.server_url):
                skipped.append("SEAFILE_SERVER names this server, and no login is saved for exactly this address: set SEAFILE_TOKEN too, or unset SEAFILE_SERVER to use a saved login for another server")
            if cfg_token and not cfg_server:
                skipped.append(
                    f"{config_path} holds a token but no \"server\", so the token was "
                    "not used: a token is only sent to the server it names"
                )
            if getattr(self, "_accounts_db_note", ""):
                skipped.append(self._accounts_db_note)
            if getattr(self, "_git_credential_note", ""):
                skipped.append(self._git_credential_note)
            detail = " (" + "; ".join(skipped) + ")" if skipped else ""
            return (
                f"Could not find Seafile credentials for '{shown_server(self.server_url)}'{detail}. "
                "Set SEAFILE_TOKEN or configure ~/.git-seafile.json "
                "(or run 'git-remote-seafile login')"
            )
        if require_token:
            unread = getattr(self, "_accounts_db_unread", "")
            return (
                f"Could not find Seafile credentials{f' ({unread})' if unread else ''}. Set SEAFILE_SERVER and SEAFILE_TOKEN "
                "or configure ~/.git-seafile.json (or run 'git-remote-seafile login')"
            )
        return (
            "Could not determine the Seafile server URL. Set SEAFILE_SERVER or "
            "configure ~/.git-seafile.json"
        )
