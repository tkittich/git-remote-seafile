"""client_base.py - the errors and the small pure helpers of the Seafile API client (split out of client.py, unchanged)."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import unquote, urlparse

import requests
from urllib3.util import parse_url as _urllib3_parse_url

from .numbering import is_numbered_copy


def full_hint(status: "int | None") -> str:
    """What Seafile's own "443 Out of quota" means and what helps; empty for other statuses.  The cleanups here write before they delete, so they are no way out of an account that is full (W637)."""
    if status != 443:
        return ""
    return (
        ". The space of the account that owns the library is used up: delete something else of that account in the web interface, or ask the "
        "server's administrator for more, then run this again. A cleanup (gc, sfblob free) needs a little space itself"
    )


def _denied_hint(resp: requests.Response, verb: str) -> str:
    """What a 403 on a folder means, for the end of the error message; :func:`full_hint` for a full account; empty for other statuses.

    A Pro folder permission (read-only, preview, cloud-edit, invisible) refuses with a bare
    ``Permission denied.``, and the message it surfaces in starts with whatever the helper was
    doing at the time -- "Failed to acquire lock: ..." on a push -- which points the reader at
    the lock rather than at the folder's permissions.
    """
    if resp.status_code != 403:
        return full_hint(resp.status_code)
    return (
        f". This account may not {verb} here: check the permissions on the library and on "
        "this folder (a folder permission applies to everything below it)"
    )


#: The folders the helper and the snapshot tool lay out themselves, by name: the
#: repository's lock directory and git layout, the LFS store and the payload store.
#: Only a copy of one of these is removed by ``mkdir_p``.  Every other folder it
#: creates is one a person named -- the repository's own path, a branch namespace
#: (``refs/heads/feature/``), a payload view -- and may sit among their own files,
#: so a copy of it is named and left (the maintainer, after review 4f1cdd4).
#: The file at the root of an ``sfblob`` store.
STORE_MARKER = ".seafile-store"

_LAYOUT_DIR_NAMES = frozenset({
    ".git-lock.d", "refs", "heads", "tags", "objects", "pack", "aside", "lfs", "payload",
    "log", "pack2", "payload2", "lists2", "grs-tmp",          # repository format 2
})

_HEX2 = re.compile(r"[0-9a-f]{2}")

#: Folders of a blob store (``<store>/blobs/<xx>``, ``<store>/pins/<name>``), recognised only when the client says it is
#: working in a store root, so a repository that happens to hold a ``blobs`` or ``pins`` folder is unaffected.
_STORE_LAYOUT = re.compile(r"blobs|pins|blobs/[0-9a-f]{2}|pins/[^/]+|gc|gc/runs|layers|layers/(?:[1-9][0-9]*|0)|deletes|deletes/(?:[1-9][0-9]*|0)|pending|settings|staging|staging/[0-9a-f]+")

#: The folders at the top of a blob store that it reads or empties by itself.
STORE_FOLDERS = frozenset({"blobs", "pins", "gc", "layers", "deletes", "pending", "settings", "staging"})

#: Where a fan-out folder may sit, relative to the repository's own path: ``lfs/xx`` and
#: ``lfs/xx/yy`` (the LFS store), ``payload/objects/xx`` and ``objects/xx``.  A branch
#: namespace such as ``refs/heads/ab/cd`` is not one of them (review dfd2269, gemini C2).
_FAN_OUT = re.compile(r"(?:lfs/[0-9a-f]{2}(?:/[0-9a-f]{2})?|(?:payload/)?objects/[0-9a-f]{2}|payload2/[0-9a-f]{2}|log/[0-9]+)")


def _is_layout_dir(parent: str, name: str, root: str | None = None, store: bool = False) -> bool:
    """True for a folder the helper or the snapshot tool lays out itself.

    The fixed names, and the two-hex fan-out folders under ``lfs/`` (two levels)
    and the payload's ``objects/`` (one).  With *root* (the repository's own path),
    only a folder strictly inside it: a repository a person named ``lfs`` or
    ``db/ca`` is theirs, and a copy of it is named, not removed (review 06cc623:
    opus G3.1, glm G3.1, gemini G3.1a).
    """
    if root is not None:
        path = f"{parent.rstrip('/')}/{name}"
        prefix = ("/" + root.strip("/")).rstrip("/") + "/"          # "/" for a root at the library's top
        if not path.startswith(prefix):
            return False
    if name in _LAYOUT_DIR_NAMES:
        return True
    if root is not None:
        rel = path[len(prefix):]
        if store and _STORE_LAYOUT.fullmatch(rel) is not None:
            return True          # the blob store's own folders, and only under a store root (STORE.md D2, R9)
        return _FAN_OUT.fullmatch(rel) is not None
    above = parent.rstrip("/").rpartition("/")[2]
    return (_HEX2.fullmatch(name) is not None and (
        above in ("lfs", "objects", "payload2") or _HEX2.fullmatch(above) is not None
    )) or (name.isdigit() and above == "log")


def _is_seafile_copy_of(name: str, candidate: str) -> bool:
    """True when *candidate* is how Seafile names a second ``mkdir`` of *name*.

    The number goes before the last extension: ``.git-lock.d`` -> ``.git-lock (1).d``
    (measured, Pro 13.0.29), ``pack`` -> ``pack (1)``, ``.seafile-store`` -> `` (1).seafile-store``
    (``numbering``).  The shape that appends the number is accepted too, so a deployment that
    appends it is caught.
    """
    return is_numbered_copy(name, candidate) or re.fullmatch(re.escape(name) + r" \(\d+\)", candidate) is not None


def _inside_scope(url: str, scope: str) -> bool:
    """True when *url* is *scope* or under it, read the way a server reads a path.

    A string prefix is not enough: ``requests`` normalises a relative ``Location`` but not an
    absolute one, so ``https://host/seafile/../other/x`` starts with the scope and is routed to
    another application by a front end that resolves dot segments (fable-C1).  The path is
    percent-decoded first and refused when it holds a dot segment, an encoded slash or a
    ``;`` parameter, however they are spelled.
    """
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url)                  # never urlparse: it moves the last segment's ";..." out of the path
        base = urlsplit(scope)
    except ValueError:
        return False
    if parts.scheme != base.scheme or _transfer_authority(url) != _transfer_authority(scope):
        return False
    raw = parts.path
    decoded = raw
    for _ in range(3):                       # a doubly encoded dot segment
        decoded = unquote(decoded)
    if ";" in decoded or "\\" in decoded or any(seg in ("..", ".") for seg in decoded.split("/")):
        return False
    if "%2f" in raw.lower() or "%5c" in raw.lower():
        return False
    prefix = base.path.rstrip("/")
    return decoded == prefix or decoded.startswith(prefix + "/")


def _transfer_authority(url: str) -> tuple[str, int | None] | None:
    """``(host, port)`` of *url* as the HTTP stack will connect to it, or ``None``.

    Whether the account token rides along is decided by comparing this with the
    API server's.  It must be the parser the *connection* uses: ``urlparse`` and
    urllib3 read ``http://other\\@api-host/x`` differently (the first sees host
    ``api-host``, the second connects to ``other``), and a check made with one
    parser on a request sent by the other hands the token to ``other``.  The
    port is dropped when it is the scheme's default, so ``https://h`` and
    ``https://h:443`` -- and a proxy's mistaken ``http://h`` -- are one place.
    ``None`` (unparseable) never equals anything, so it never gets the token.
    """
    try:
        parsed = _urllib3_parse_url(url if "://" in url else f"http://{url}")
    except Exception:
        return None
    host = (parsed.host or "").lower()
    if not host:
        return None
    port = parsed.port
    if port in (80, 443):
        port = None
    return host, port


def _link_authority_is_sane(url: str) -> bool:
    """False for a transfer link whose authority cannot be read the same way twice.

    A real file-server link is ``scheme://host[:port]/path``.  Backslashes,
    userinfo and control characters in the authority exist only to make two
    parsers disagree, so a link carrying them is refused rather than
    interpreted.
    """
    if "://" not in url:
        return True  # relative: completed against the server
    authority = url.split("://", 1)[1]
    for stop in ("/", "?", "#"):
        authority = authority.split(stop, 1)[0]
    return not any(ch in authority for ch in ("\\", "@")) and all(
        32 < ord(ch) < 127 for ch in authority
    )


_LINK_IN_ERROR = re.compile(r"url: \S+")
#: An address that could not be understood, which is nearly always a proxy's, with its password: all of it goes, for a password that is not percent-encoded can hold ``/``, ``#``, ``?``, ``@`` or
#: a blank, and an address without its host has no ``@`` (W753).  Elsewhere, a name and a password before a host.
_LOGIN_IN_ADDRESS = re.compile(r"(?s)(?<=Failed to parse: ).*|(?<=SOCKS version from ).*|(?<=://)\S*@")


def link_secrets(url: str) -> "tuple[str, ...]":
    """The parts of a transfer link that give access: its path and query, as sent and decoded, and each long part of them alone, for a server's error page can repeat the token in
    any of these forms (W753).  The longest first, so that none is cut by another."""
    parsed = urlparse(url)
    whole = {f"{parsed.path}?{parsed.query}" if parsed.query else "", parsed.path if len(parsed.path) > 1 else "", parsed.query}
    whole |= {unquote(part) for part in whole}
    return tuple(sorted({*whole, *(piece for part in whole for piece in re.split(r"[/?&=]", part) if len(piece) >= 16)} - {""}, key=lambda part: (-len(part), part)))


def address_for_message(url: str) -> str:
    """What a message may say of the address of a request: a path of the API, else the origin only, for the path of a transfer link is its token (W751)."""
    asked = urlparse(url)
    if re.search(r"/api(?:2|/v2\.1)/", asked.path) and "/seafhttp/" not in asked.path:
        return asked.path
    return f"{asked.scheme}://{asked.netloc}" if asked.netloc else "a request"


def status_of(exc: "BaseException | None") -> "int | None":
    """The HTTP status *exc* carries, or ``None``: for an error of any type (one that wraps a server's refusal hands the status on)."""
    status = getattr(exc, "http_status", None)
    return status if isinstance(status, int) else None


def _connection_failed(ex: BaseException) -> bool:
    """Whether a failed request ended without an answer (dropped, refused, timed out, a body cut short), and not over the request itself."""
    return isinstance(ex, (SeafileConnectionError, requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError))


def _upload_error(failure: "BaseException | None") -> "type[SeafileAPIError]":
    """The type of the error that ends an upload whose last attempt ended in *failure* (``None``: in an answer): a lost connection stays one."""
    return SeafileConnectionError if failure is not None and _connection_failed(failure) else SeafileAPIError


def _never_sent(ex: BaseException) -> bool:
    """Whether *ex* proves the request never left this machine: the connection was refused, did not resolve or timed out while connecting.

    Any other failure of a request that carries a body (a reset, a read timeout, a body cut short) may have come after the server
    applied it, and a write that must not replace is then not sent again blind (``SeafileClient._landed_after_lost_answer``).
    """
    if isinstance(ex, requests.exceptions.ConnectTimeout):
        return True
    from urllib3.exceptions import ConnectTimeoutError, NewConnectionError
    seen = 0
    cause: object = ex.args[0] if ex.args else None
    while cause is not None and seen < 4:          # requests wraps urllib3's MaxRetryError, which holds the reason
        if isinstance(cause, (NewConnectionError, ConnectTimeoutError)):
            return True
        cause = getattr(cause, "reason", None)
        seen += 1
    return False


def _scrub_transfer_error(ex: BaseException, url: str) -> str:
    """The text of a request error without the transfer link it names.

    ``requests`` puts the request path in its messages (``Max retries exceeded
    with url: /seafhttp/files/<token>/...``), and the path of a download or
    upload link carries a short-lived bearer token.  ``_error_origin`` keeps it
    out of the messages this module writes; this keeps it out of the ones
    ``requests`` writes.
    """
    # The link named after "url:" first: replacing the path first left "url: <transfer" for the
    # pattern to match and a stray "link>" behind it (gemini-4-hydrogen-G0.2).
    text = _LINK_IN_ERROR.sub("url: <transfer link>", str(ex))
    for secret in link_secrets(url):
        text = text.replace(secret, "<transfer link>")
    origin = "/".join(url.split("/")[:3])
    text, logins = _LOGIN_IN_ADDRESS.subn(lambda m: m[0] if origin and re.match(re.escape(origin) + r"(?![^/\s])", m[0]) else "<removed>@" if m[0].endswith("@") else "<removed>", text)
    if "<removed>" in text and logins:          # the server's own address never holds one
        text += " (this is the address of a proxy: look at HTTPS_PROXY, HTTP_PROXY and ALL_PROXY, where a special character in the password must be percent-encoded)"
    return text


#: What a text file the tool reads from a library (ref, HEAD, lock ticket, a
#: small state file) may be.  Generous for the largest of those, and far below
#: what a hostile library could plant to exhaust memory.
MAX_TEXT_FILE_BYTES = 16 * 1024 * 1024


class SeafileAuthError(Exception):
    pass


class SeafileAPIError(Exception):
    """A request the server refused, answered wrongly or did not answer.

    A caller decides by ``http_status`` or by the type, never by the words: they quote the server, a path and a library's name, any of which can hold "404" (``tests/test_error_text_sites.py``).
    """

    #: the HTTP status the server answered with, where there was an answer
    http_status: "int | None" = None
    #: True only when the write certainly never left this machine (the connection was refused or timed out while connecting, or the link to send it to was refused): it may then be sent again blind
    never_sent: bool = False

    def __init__(self, *args: Any, http_status: "int | None" = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.http_status = http_status


class NotAFileError(SeafileAPIError):
    """A name that was to be deleted as a file holds a folder: nothing is deleted (``DELETE`` through ``/file/`` removes a folder's whole tree)."""


class UploadCorruptedError(SeafileAPIError):
    """The server stored a chunk of an upload one byte too long (its multipart parser, measured on CE 13.0).

    The temporary cannot be repaired or restarted under the same name (the server keeps the partial by name and
    answers ``400 Upload offset is invalid`` to a restart), so the *caller*, which chose the name, starts the object
    again under a new one.
    """


class RefusedWrite(SeafileAPIError):
    """Nothing was written: doing so would have destroyed or shadowed something else."""


class SeafileConnectionError(SeafileAPIError, requests.RequestException):
    """The connection dropped, timed out or was refused before the server answered.

    Both a ``SeafileAPIError`` (so every ``except SeafileAPIError`` sees it) and a
    ``requests.RequestException`` (so the handlers written for that keep working).
    """


class WrongSizeError(SeafileAPIError):
    """The body that came is not of the size it should have: cut short, or longer than the file."""


class ListedButUnreadableError(SeafileAPIError):
    """A file its folder lists could not be read (a 404 or an empty body from the file host)."""


class WriteRefused(SeafileAPIError):
    """A request that writes was about to be sent by a client told to send none (``--dry-run``): a defect in the command, stopped before it reached the server."""


def _refuse_write(client_session: Any, method: str, url: str) -> None:
    """Every request that could change something on the server passes here.  ``zip-task`` is a POST that only reads (it packs files for a download)."""
    if getattr(client_session, "writes_refused", False) and method.upper() not in ("GET", "HEAD", "OPTIONS") and "/zip-task/" not in url:
        raise WriteRefused(f"a dry run tried to {method.upper()} {address_for_message(url)}: nothing was sent; please report this")


class SeafilePermanentError(SeafileAPIError):
    """An API failure that asking again cannot change.

    A missing library, a refused token and an encrypted library are the same
    on the second try; retrying them only prints a Warning: that makes a plain
    mistake look like a flaky server.  Subclass of :class:`SeafileAPIError`, so
    every existing handler keeps working.
    """


class LibraryNotFoundError(SeafilePermanentError):
    """No library of that name or id is visible to this account.  *says_how_to_create*: the message already names ``--create-library``."""

    def __init__(self, *args: Any, says_how_to_create: bool = False, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.says_how_to_create = says_how_to_create


class AmbiguousLibraryError(SeafileAPIError):
    """Several libraries have the name and none of them is the one this account owns."""


class TransferAborted(Exception):
    """Raised by a progress callback to stop the transfer it observes.

    The streaming upload swallows ordinary callback errors (a monitoring
    hiccup must not kill a multi-gigabyte push), so a caller that *means* to
    abort -- the helper, when the lock lease is provably lost and the rest of
    the upload is doomed -- raises this instead, and the two swallow sites let
    it through.
    """


class UploadSourceChangedError(Exception):
    """The bytes a chunk was sent with were not the same on every attempt: the file changed while uploading.

    Deliberately **not** a ``SeafileAPIError``: ``_upload`` retries those, and this must reach the caller,
    which routes it to "changed while uploading" and not to "the server failed" (RESUME.md D1 8(d)).
    """
