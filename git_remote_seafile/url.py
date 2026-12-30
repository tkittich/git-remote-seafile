"""url.py - Seafile URL parsing and normalization for git-remote-seafile."""

from __future__ import annotations

import argparse
import ipaddress
import os
import re
from dataclasses import dataclass, replace
from urllib.parse import ParseResult, SplitResult, unquote, urlparse

# One DNS label: alphanumeric, may carry inner hyphens, 1-63 characters.
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"

# A conservative hostname: dot-separated labels whose *final* label is
# alphabetic, which is what a real hostname's TLD always is.  The point is to
# leave version-suffixed names alone -- a library called `notes.v2` or
# `proj.2026` ends in a numeric label, which no public hostname can have, so it
# stays a library.  `fullmatch` rather than `$`: `$` also matches before a
# trailing newline, so `"host.com\n"` would pass a `$`-anchored check.
_HOSTNAME_RE = re.compile(rf"(?:{_LABEL}\.)+[A-Za-z]{{2,63}}")


def _cut_password(host: str, url: str) -> bool:
    """Whether *host* may be ``user:the start of a password``, cut at a "/" in it: the "@" comes later in *url*.
    The user name may be an e-mail address, with an "@" of its own (W676)."""
    host, url = unquote(host), unquote(url)          # the host comes decoded from one caller and not from another
    return "@" in (url.partition(host)[2] if "@" in host else url)


def holds_login(server: str) -> bool:
    """Whether a server's address has a user name or password in it.  A "/", "?" or "#" in the password ends the host for a parser, which then reads the start of it as a port (W692).
    An "@" further on is a folder's name.  One written ``%40`` counts, and any scheme, or none, may stand before it (W773)."""
    rest = server[_schemes(server):]
    first = re.split("[/?#]", rest)[0]          # as typed: a "/" in the password written %2F ends no host
    if "@" in unquote(first):
        return True
    try:
        urlparse(f"//{first}").port  # noqa: B018 - read for its error
    except ValueError:
        return "@" in unquote(rest)
    return False


def _schemes(server: str) -> int:
    """Where what stands before the host ends: a scheme with one slash or more, or several of them."""
    found = re.match(r"(?i)\s*(?:(?:(?:seafile|https?|ftp):/+)+|[a-z][a-z0-9+.-]*:/+|)", server)
    return found.end() if found else 0


def server_without_login(server: str) -> str:
    """A server's address without a user name and password: they are never used, and the address is printed.  **Whoever takes an address from a source does this first** (W772).  One whose
    password holds a "/" is left as it is, for the host cannot be told for certain; it is refused later, and :func:`shown_server` prints it."""
    at = _schemes(server)
    return server[:at] + re.sub(r"(?i)^[^/?#]*(?:@|%40)", "", server[at:])


def shown_server(server: str) -> str:
    """A server's address as a message may print it."""
    server = server_without_login(server)
    return server[:_schemes(server)] + re.split("(?i)@|%40", server)[-1] if holds_login(server) else server


def _perhaps_a_password(url: str) -> ValueError:
    return ValueError(f"Invalid Seafile URL format: what stands before the first '/' is no host name and port (leave a user name and password out of the address): {shown_server(_without_userinfo(url))}")


def _port_or_none(parsed: ParseResult, url: str) -> int | None:
    """Read ``parsed.port`` without letting urllib's raw error escape.

    ``urlparse().port`` raises a bare ``ValueError`` -- "Port could not be cast
    to integer value as 'abc'" -- for a malformed or out-of-range port.  That
    reaches the user with no mention of the URL they typed and nothing to say
    the fault is a *URL* fault, which sends them looking at the server.  Reading
    it here turns it into this tool's own message.
    """
    try:
        return parsed.port
    except ValueError:
        if _cut_password(parsed.netloc, url) or "%40" in parsed.netloc:
            raise _perhaps_a_password(url) from None
        host_part = parsed.netloc.rsplit("@", 1)[-1]          # no password in the message
        raise ValueError(
            f"Invalid Seafile URL format: invalid port in '{host_part}': {_without_userinfo(url)}"
        ) from None


def _lower_name(name: str) -> str:
    """*name* in lower case, label by label, as the HTTP requests do it: over the whole name a capital sigma at the end of a label becomes another letter, and so another domain (W757)."""
    return ".".join(label.lower() for label in name.split("."))


def host_of(parsed: "ParseResult | SplitResult") -> str:
    """The host of a parsed address, by :func:`_lower_name`; ``""`` without one.  ``hostname`` lower-cases the whole name."""
    host = (parsed.hostname or "").lower()
    if host.isascii() or ":" in host:          # an IPv6 address, whose zone may hold any letter: never cut at a colon
        return host
    return _lower_name(parsed.netloc.rpartition("@")[2].partition(":")[0])


def is_loopback_host(host: str) -> bool:
    """True for ``localhost`` and for a loopback *address* (127.0.0.0/8, ::1), never for a name.

    A prefix test (``startswith("127.")``) accepts ``127.example.com``, a public
    name, and the plain-HTTP exemptions built on it would then send a password or
    a token across the network without a word.
    """
    name = host.strip().strip("[]").rstrip(".").lower()
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def normalize_netloc(url_or_netloc: str) -> str:
    """Normalize a server URL or bare netloc for consistent comparisons.

    Lowercases the hostname and strips default ports (443 for HTTPS, 80 for
    HTTP), so credential lookups and URL rewriting compare authorities rather
    than spellings: `HTTPS://Host:443` and `https://host` are the same place.

    A malformed port is a clean error, not a raw `ValueError`: this runs on a
    server URL a user typed into `SEAFILE_SERVER`, where "invalid port" is the
    only useful thing to say.
    """
    if not url_or_netloc:
        return ""
    original = url_or_netloc
    if "://" not in url_or_netloc:
        url_or_netloc = f"http://{url_or_netloc}"
    parsed = urlparse(url_or_netloc)
    host = _bracketed(host_of(parsed))
    port = _port_or_none(parsed, original)
    if port and not ((parsed.scheme == "https" and port == 443) or (parsed.scheme == "http" and port == 80)):
        return f"{host}:{port}"
    return host


def _bracketed(host: str) -> str:
    """*host* as it is written in a URL: an IPv6 literal keeps its brackets (``urlparse`` drops them)."""
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def _cut_to_the_last_at(url: str) -> str:
    front, scheme, rest = url.rpartition("://")
    return front + scheme + rest.rpartition("@")[2]


def _place(address: str) -> "SeafileURL | None":
    """The place *address* names, for a comparison with another spelling; ``None`` when it names none."""
    try:
        return replace(parse_seafile_url(address), raw_url="")
    except ValueError:
        return None


def path_as_typed(path: str) -> str:
    """The name of a library or folder as it is written in an address: what the parser reads otherwise is encoded."""
    return re.sub("[%#?;\\x00-\\x1f]", lambda sign: f"%{ord(sign.group()):02X}", path)


def library_address(address: str, server: str) -> str:
    """The address of the library *address* is in: a folder's path goes behind it (W706).  *server* (its host) is written out where the library's name would be read as a server's with a longer path."""
    meant = parse_seafile_url(address)
    bare = "seafile://" + path_as_typed(meant.library_name)
    longer = _place(f"{bare}/a/b")
    if meant.server_url is None and longer is not None and (longer.server_url, longer.library_name) == (None, meant.library_name):
        return bare
    host = "/".join((meant.server_url or server).split("/")[:3])          # a server under a path has no spelling here: the parser would read the path as the library (W712); the login knows it
    return f"seafile://{host}/{path_as_typed(meant.library_name)}"


def without_password(typed: str) -> str:
    """An address as this tool keeps and prints it, taken where it is typed or read back: the user name and password in it are never used, and what is not kept is in no
    message, no setting and no reflog (W641).  An address stays as it is when what is left would name another place: ``team@files`` is a library name too."""
    if gits := _gits_prefix(typed):
        return gits + without_password(typed[len(gits):])
    bare = _without_userinfo(typed)
    if not re.search("://|(?i:https?:/)", typed) or bare == typed and "@" not in typed:
        return typed
    meant, left = _place(typed), _place(bare)
    if meant is None:          # no address at all as it was typed: a "/" or "#" in the password
        return bare if left is None or left.server_url else typed
    if meant == left:
        return bare
    if meant.server_url is None:
        return typed
    return f"seafile://{meant.server_url}/{path_as_typed(meant.library_name + meant.repo_path)}"          # ``me:pw@host/lib/path``: without the @, ``host`` alone would be a library


def typed_address(typed: str) -> str:
    """:func:`without_password` for the command line, where ``seafile://user:password@LIBRARY/PATH`` is refused: read as it stands, all before the ``/`` is the library's name, and it would be printed."""
    address = without_password(typed)
    if re.match(r"(?i)seafile://[^/]*:[^/]*@", address):
        raise argparse.ArgumentTypeError("a user name and password do not belong in the address: leave out what is before the @ (`git-remote-seafile login` keeps the account). "
                                         "For a library of that very name, name the server too: seafile://https://SERVER/LIBRARY/PATH")
    return address


def store_address(typed: str) -> str:
    """:func:`typed_address` for ``sfblob``, which takes an address without its ``seafile://`` too (``--remote`` may be one of ssh, and stays)."""
    return typed_address(typed if "://" in typed or "@" not in typed else f"seafile://{typed}")


def mask_url(url: str) -> str:
    """*url* as a message prints it: never with a password in it, and never the address of another place (W667).

    A URL a user typed may embed credentials (`seafile://user:pass@host/...`), and URLs end up echoed: in tips,
    in lock messages, in status lines, in commands to paste.  Where the address cannot be written without its
    user name (``team@files`` is a library), the name stays, and a password there becomes ``***``.
    """
    bare = _without_userinfo(url)
    front, body = (url[:10], url[10:]) if url[:10].lower() == "seafile://" else ("", url)
    if bare == url or not front or body.lower().startswith(("http://", "https://")):          # the server is written out: the same place without the user name
        return bare
    meant = _place(url)
    if meant is None or meant == _place(bare):
        return bare
    if meant.server_url is not None:
        return without_password(url)
    if "@" not in body.partition("/")[0] and ":" in unquote(body.partition("/")[0]) and "%40" in body.partition("/")[0]:
        return f"{front}***@{bare[len(front):]}"
    first, slash, path = body.partition("/")
    user, _, rest = first.rpartition("@") if "@" in first.rstrip("@") else body.rpartition("@")          # else a "/" is in the password
    if _EMAIL_AND_MORE.match(unquote(body)) and "@" in path:
        return f"{front}***@{body.rpartition('@')[2]}"
    if ":" not in unquote(user):
        return url
    return f"{front}***@{rest}{slash}{path}" if "@" in first.rstrip("@") else f"{front}***@{rest}"


def mask_library(name: str) -> str:
    """A library name as a message prints it before the library is known to exist: typed without its server, ``user:password@files`` is all read as the name (W676)."""
    user, at, rest = name.rpartition("@")
    if at and ":" in user:
        return f"***@{rest}"
    return "***" if _EMAIL_AND_MORE.match(name) else name


def mask_place(address: "SeafileURL") -> "tuple[str, str]":
    """The library and the path of *address*, as :func:`mask_library`.  With a "/" in the password and no server written out, ``user:pass`` is read as the library and the rest of it stands in the path."""
    if address.server_url is None and ":" in address.library_name and "@" in address.repo_path:
        return "***", address.repo_path.rpartition("@")[2]
    return mask_library(address.library_name), address.repo_path


#: An e-mail address, a ":" and more: a login whose password holds a "/", which ended the library's name for the parser.
_EMAIL_AND_MORE = re.compile(r"[^@\s/]+@[^@\s/:]+\.[^@\s/:]+:[^\s/]")


def _gits_prefix(url: str) -> str:
    """What stands before an address of ours that has git's ``seafile::``, a prefix twice or one cut short; ``""`` for ``seafile://https://``, which is an ordinary spelling."""
    found = re.match(r"(?i)(?:\s*seafile:(?://|:)?\s*)+(?=https?:/|seafile:)", url)
    return found.group() if found and found.group().lower() != "seafile://" else ""


def _without_userinfo(url: str) -> str:
    """*url* without what stands before the ``@``; it may be another place then (``team@files`` is a library name).

    ``seafile://https://host/...`` is a common spelling, so the ``seafile://`` prefix is taken off before
    parsing and put back: urlparse then sees the *inner* scheme's authority, which is where a password is.
    So is git's own ``seafile::`` before an address (W760).
    """
    if gits := _gits_prefix(url):
        return gits + _without_userinfo(url[len(gits):])
    prefix = ""
    body = url
    if url[:10].lower() == "seafile://":
        prefix = url[:10]
        body = url[10:]
    typed = re.match(r"(?i)https?:/*|[a-z][a-z0-9+.-]*://|", body)          # with one slash or three too
    scheme = typed.group() if typed else ""
    first, slash, path = body[len(scheme):].partition("/")
    login, at, host = re.sub("(?i)%40", "%40", first).rpartition("%40")
    if at and ":" in unquote(login) and "@" not in host:          # the "@" is written %40, and what stands before it is a login all the same
        return f"{prefix}{scheme}{host}{slash}{path}"
    if "@" not in body:
        return shown_server(url) if "http" in scheme.lower() and holds_login(body) else url          # ``https://me:pass/word%40host``
    if scheme.endswith(":///"):          # ``https:///me:password@host``
        return _cut_to_the_last_at(url)
    try:
        parsed = urlparse(body if "://" in body else f"//{body}")
    except ValueError:          # a "[" that opens no IPv6 address
        return _cut_to_the_last_at(url)
    said = parsed.netloc.rpartition("@")[2]
    said = said.partition("]")[2] if said.startswith("[") else said
    if ":" in said and not said.partition(":")[2].isdigit() and "@" in body.partition(parsed.netloc)[2]:
        return _cut_to_the_last_at(url)          # "user:pass/word@host": a "/", "?" or "#" in the password ends the host for the parser (W641); the user may be an e-mail address (W676)
    if not parsed.username and not parsed.password:
        return url      # ``:secret@host`` has an empty user name and a password to redact
    host = _bracketed(host_of(parsed))
    netloc = host
    try:
        port = parsed.port
    except ValueError:
        # This runs on the *error* path -- a URL is masked precisely when it is
        # about to be echoed -- so it must never raise.  A malformed port is
        # dropped rather than reported: the redaction is what matters here, and
        # the parser is about to tell whoever typed it.
        port = None
    if port and not ((parsed.scheme == "https" and port == 443) or (parsed.scheme == "http" and port == 80)):
        netloc = f"{netloc}:{port}"
    rest = parsed.path or ""
    if parsed.params:          # left out, the address was another folder's
        rest = f"{rest};{parsed.params}"
    if parsed.query:
        rest = f"{rest}?{parsed.query}"
    if parsed.fragment:
        rest = f"{rest}#{parsed.fragment}"
    scheme = f"{parsed.scheme}://" if parsed.scheme else ""
    return f"{prefix}{scheme}{netloc}{rest}"


def shell_quote(word: str) -> str:
    """*word* as one word of a command that a message prints, for the shells people paste it into: bare when it is plain, in double quotes (read by ``cmd`` too) unless something in
    it is read inside those."""
    if re.fullmatch(r"[\w:/.@+~,=\[\]-]+", word):          # no backslash: Git Bash takes it out of a bare word
        return word
    if os.name != "nt":
        return "'" + word.replace("'", "'\\''") + "'" if re.search(r"[$`\"!\\]", word) else f'"{word}"'
    if word.endswith("\\"):          # it would take the closing quote with it
        word += "\\"
    return "'" + re.sub("(['\u2018-\u201b])", r"\1\1", word) + "'" if re.search('[$`"\u201c-\u201e]', word) else f'"{word}"'


_ADVISED = re.compile(r"(git-remote-seafile [a-z][a-z-]* )<url>")


def with_url(text: str, url: str) -> str:
    """*text* with the address filled in where it advises a command of this tool: ``upgrade <url>`` becomes ``upgrade seafile://...``.

    A message is written where the address is not known (the log, a pack, a list), and the command that prints it knows
    it.  Only this tool's own commands are filled in: the ``<url>`` of ``git remote set-url`` is another address."""
    if not url:
        return text
    shown = shell_quote(mask_url(url))
    return _ADVISED.sub(lambda match: match.group(1) + shown, text)


def _looks_like_host(segment: str) -> bool:
    """Heuristic: does this URL segment name a server rather than a library?

    Two signals are treated as instructions rather than hints: a port
    ("host:8443") and userinfo ("user@host").  Both are always honoured.

    A dot is only a hint.  It counts when the name has the shape of a real
    hostname -- dot-separated labels ending in an *alphabetic* label.  That
    keeps version-suffixed library names usable: `notes.v2` and `proj.2026` end
    in a numeric label, which no hostname does, so they stay libraries even with
    a sub-path after them.

    The heuristic cannot decide every case, and does not pretend to.  A
    two-label name with an alphabetic suffix -- `my.lib`, `seafile.local` -- is
    genuinely ambiguous, and is read as a server.  The explicit-scheme form is
    how to say otherwise: `seafile://https://<server>/my.lib/<path>` names the
    server outright, which is what makes `my.lib` a library there.

    Only the bare form consults this, and only when a library *and* a path
    follow, so a two-segment URL never reaches it.
    """
    if segment in (".", ".."):
        return False
    host_part = segment.split("@")[-1].split(":")[0]
    if host_part in (".", "..") or not host_part:
        return False
    if ":" in segment or "@" in segment:
        return True
    return _HOSTNAME_RE.fullmatch(host_part) is not None


def _path_components(raw: str, url: str) -> list[str]:
    """Unquote *raw*, split it on ``/``, and validate every component.

    Unquoting happens **before** splitting.  The other order -- split, then
    unquote each part -- leaves an encoded separator intact, so
    ``a%2F..%2F..%2Fb`` survives as the single component ``a/../../b`` and slips
    past a ``.``/``..`` check that only ever sees whole components.  Unquoting
    first makes ``%2F`` a real separator, and every component it produces is then
    held to the same rule.

    A component that is ``.``, ``..`` or carries a NUL is refused.  The first
    two traverse; a NUL cannot appear in a git path at all, so accepting one
    only defers the failure to a layer that cannot explain it.
    """
    components = [p for p in unquote(raw).strip("/").split("/") if p]
    for part in components:
        if part in (".", ".."):
            raise ValueError(
                f"Invalid Seafile URL format: path segments cannot contain '.' or '..': {_without_userinfo(url)}"
            )
        if "\x00" in part:
            raise ValueError(
                f"Invalid Seafile URL format: path segments cannot contain a NUL byte: {_without_userinfo(url)}"
            )
        if "\\" in part:
            # A backslash is a separator on Windows and a letter elsewhere, so
            # one URL would name two paths; the safety checks compare the
            # forward-slash form, and a component holding a backslash slipped
            # past the working-tree collision guard.
            raise ValueError(
                f"Invalid Seafile URL format: path segments cannot contain a backslash: {_without_userinfo(url)}"
            )
    return components


def _refuse_one_slash(parts: "list[str]") -> None:
    """``https:/server/...``: what follows may be a login, so it is not repeated."""
    if parts and parts[0].lower() in ("http:", "https:"):
        raise ValueError(f"Invalid Seafile URL format: write {parts[0].lower()}// with two slashes before the server's name")


def _server_url_from_bare_host(segment: str) -> str:
    """Build a server URL from a bare ``host[:port]`` segment.

    A segment carrying ``?``, ``#``, a backslash or whitespace is not a host and
    is refused: it would be reported (by ``doctor`` and in errors) as a server
    name that is not the one a request goes to.

    The bare form carries no scheme, so one must be chosen.  A port, when given,
    is an explicit instruction and is honoured -- including the scheme it
    implies, so ``host:80`` stays plain HTTP rather than being forced onto HTTPS
    with its port silently dropped (which redirected the request to :443).  Only
    a portless host falls back to the documented HTTPS default.

    A bracketed IPv6 literal (``[::1]``, ``[2001:db8::1]:8443``) is parsed as
    one address: the brackets are what make its colons unambiguous.  An
    *unbracketed* colon-bearing segment is refused with the spelling that
    works -- guessing would produce a nonsense authority that fails far from
    where the URL was written.
    """
    shown = segment.rsplit("@", 1)[-1]          # a password typed before the @ is in no message (round 12, P1-7: the family of mask_url)
    if any(ch in segment for ch in "?# \t\\"):
        raise ValueError(
            f"Invalid Seafile URL format: '{shown}' is not a host name "
            "(it contains a '?', '#', backslash or whitespace)"
        )
    host = segment.split("@")[-1]
    if host.startswith("["):
        close = host.find("]")
        if close == -1:
            raise ValueError(
                f"Invalid Seafile URL format: unterminated '[' in host '{shown}'"
            )
        v6 = host[1:close]
        if not v6:
            raise ValueError(f"Invalid Seafile URL format: empty IPv6 address in '{shown}'")
        rest = host[close + 1 :]
        if not rest:
            return f"https://[{v6.lower()}]"
        if not rest.startswith(":") or not rest[1:].isdigit() or not (
            0 < int(rest[1:]) < 65536
        ):
            raise ValueError(
                f"Invalid Seafile URL format: invalid port '{rest}' in host '{shown}'"
            )
        port = int(rest[1:])
        scheme = "http" if port == 80 else "https"
        if port == (80 if scheme == "http" else 443):
            return f"{scheme}://[{v6.lower()}]"
        return f"{scheme}://[{v6.lower()}]:{port}"

    if ":" not in host:
        return f"https://{_lower_name(host)}"

    hostname, _, port_s = host.rpartition(":")
    if not hostname:
        raise ValueError(f"Invalid Seafile URL format: missing host in '{shown}'")
    if ":" in hostname:
        raise ValueError(
            f"Invalid Seafile URL format: '{shown}' looks like an unbracketed "
            f"IPv6 address. Write it with brackets -- "
            f"seafile://[{host}]/<library>/<path> -- or with an explicit scheme: "
            f"seafile://https://[{host}]/<library>/<path>"
        )
    if not port_s.isdigit() or not (0 < int(port_s) < 65536):
        raise ValueError(
            f"Invalid Seafile URL format: invalid port '{port_s}' in host '{shown}'"
        )
    port = int(port_s)
    # :80 is HTTP, everything else is assumed HTTPS (the tool's default).
    scheme = "http" if port == 80 else "https"
    if port == (80 if scheme == "http" else 443):
        return f"{scheme}://{_lower_name(hostname)}"
    return f"{scheme}://{_lower_name(hostname)}:{port}"


@dataclass(frozen=True)
class SeafileURL:
    """Parsed representation of a seafile:// URL."""

    server_url: str | None
    library_name: str
    repo_path: str
    raw_url: str
    #: True when the URL named only a library and the path fell back to ``git-repo``.
    path_defaulted: bool = False


def parse_seafile_url(url: str) -> SeafileURL:
    """Parse a seafile:// URL into a structured SeafileURL dataclass.  Accepted forms:

      seafile://<library>/<path>                  server from credentials
      seafile://<library>/<sub>/<path>            ditto, nested path
      seafile://<host>/<library>/<path>           server from the first segment
      seafile://https://<host>/<library>/<path>   server stated explicitly

    The third form is the only ambiguous one, so it is kept deliberately
    narrow: the first segment is read as a host only when a library *and* a
    path follow it, and only when it has the shape of a real hostname --
    dot-separated labels ending in an alphabetic one. A two-segment URL is
    therefore always <library>/<path>, and a version-suffixed library
    (`notes.v2`, `proj.2026`) stays a library, because a numeric final label is
    not something a hostname can have.

    Some names read either way (`my.lib`) and are taken as servers, unless::

        seafile://my.lib/team/repo                  -> server my.lib
        seafile://https://server.example/my.lib/team/repo
                                                    -> library my.lib
    """
    # Schemes are case-insensitive per RFC 3986 and git passes user-typed URLs
    # through verbatim, so SEAFILE://... must match the prefix too; a
    # case-sensitive compare would let it fall into the bare-path branch below
    # and be silently mis-parsed (e.g. "SEAFILE:" looking host-like).
    stripped = url[10:] if url[:10].lower() == "seafile://" else url
    server_url = None

    # Scheme comparison is case-insensitive per RFC 3986; urlparse normalizes the
    # scheme to lowercase while leaving host/path casing untouched.
    if stripped.lower().startswith(("http://", "https://")):
        parsed = urlparse(stripped)
        if parsed.fragment or parsed.query or parsed.params:
            # urlparse cuts the path at '#', '?' and ';', so ``.../code/project#2`` named ``/project`` while the bare form names ``/project#2`` (review of classes P, W154)
            raise ValueError(f"Invalid Seafile URL format: a '#', '?' or ';' in the path is not part of a place here; write it as %23, %3F or %3B: {_without_userinfo(url)}")
        scheme = parsed.scheme
        host = host_of(parsed)
        if not host or host in (".", "..") or "%40" in host:          # an encoded "@": a login
            raise _perhaps_a_password(url) if "%40" in host else ValueError(f"Invalid Seafile URL format: invalid host '{host}': {_without_userinfo(url)}")
        port = _port_or_none(parsed, url)
        shown = _bracketed(host)
        if port and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)):
            server_url = f"{scheme}://{shown}:{port}"
        else:
            server_url = f"{scheme}://{shown}"
        path_parts = _path_components(parsed.path, url)
    else:
        parts = _path_components(stripped, url)
        _refuse_one_slash(parts)
        if len(parts) >= 3 and _looks_like_host(parts[0]):
            try:
                server_url = _server_url_from_bare_host(parts[0])
            except ValueError as ex:
                raise (_perhaps_a_password(url) if _cut_password(parts[0], url) else ex) from None
            path_parts = parts[1:]
        else:
            path_parts = parts

    if not path_parts:
        raise ValueError(f"Invalid Seafile URL format: {_without_userinfo(url)}")

    # A lone hostname-shaped segment is a server with no library named.
    if server_url is None and len(path_parts) == 1 and _looks_like_host(path_parts[0]):
        host = path_parts[0].rpartition("@")[2]
        raise ValueError(
            f"'{_without_userinfo(url)}' names a server but no library. Write "
            f"seafile://{host}/<library>/<path>, or "
            f"seafile://https://{host}/<library>/<path> to be explicit."
        )

    library_name = path_parts[0]
    path_defaulted = len(path_parts) == 1
    repo_path = "/" + "/".join(path_parts[1:]) if not path_defaulted else "/git-repo"
    return SeafileURL(
        server_url=server_url,
        library_name=library_name,
        repo_path=repo_path, raw_url=url,
        path_defaulted=path_defaulted,
    )
