"""client.py - Seafile Web API v2.1 client for git-remote-seafile."""

from __future__ import annotations

from collections import Counter
import difflib
import hashlib
import io
import math
import os
import secrets
from pathlib import Path
import re
import sys
import threading
import time
from collections.abc import Iterator
from typing import Any, Callable, Protocol
import uuid
from urllib.parse import quote, urlparse, urlunparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.exceptions import InvalidHeader
from urllib3.util.retry import Retry

from . import still
from .git_util import get_git_config_bool
from .numbering import is_numbered_copy
from .report import shown
from .url import mask_library, on_this_computer
from .seafile_paths import get_candidate_db_paths  # noqa: F401  (the accounts reader in client_credentials looks it up here, so tests can patch it on this module)
from .client_credentials import _CredentialsMixin
from .client_dirs import _DirectoryMixin
from .client_files import _FileOpsMixin


from .client_base import (  # noqa: F401  (re-exported: the rest of the package imports these from .client)
    full_hint,
    _denied_hint,
    _LAYOUT_DIR_NAMES,
    _HEX2,
    _STORE_LAYOUT,
    _FAN_OUT,
    _is_layout_dir,
    _is_seafile_copy_of,
    _inside_scope,
    _transfer_authority,
    _link_authority_is_sane,
    _LINK_IN_ERROR,
    _scrub_transfer_error,
    address_for_message,
    link_secrets,
    MAX_TEXT_FILE_BYTES,
    SeafileAuthError,
    SeafileAPIError,
    NotAFileError,
    UploadCorruptedError,
    RefusedWrite,
    _never_sent,
    SeafileConnectionError,
    ListedButUnreadableError,
    WrongSizeError,
    WriteRefused,
    _refuse_write,
    SeafilePermanentError,
    LibraryNotFoundError,
    AmbiguousLibraryError,
    _connection_failed,
    _upload_error,
    status_of,
    TransferAborted,
    UploadSourceChangedError,
)



class HashingReader:
    """A read-only file object that hashes the bytes handed to the uploader (RESUME.md D1 step 2).

    Only a *forward-contiguous* first read is hashed, so the digest is that of the bytes the server received,
    in order.  A chunked upload also drives the attempt protocol: ``begin_attempt`` restores the running hash to
    the copy taken at the last accepted boundary, and ``accept`` -- called when the server is known to hold the
    chunk -- requires that **every attempt which read the whole span read the same bytes** (the server may have
    kept the first attempt although the second is the one that was answered).  The digest then describes what
    the server holds.  A reader that is rewound some other way keeps the old ``rewound`` flag.
    """

    def __init__(self, fh: Any, size: int, meter: Any = None) -> None:
        self._fh = fh
        self._size = size
        self._meter = meter
        self._hash = hashlib.sha256()
        self._hashed = 0
        #: True once any byte was read a second time outside the attempt protocol.
        self.rewound = False
        self._boundary: "tuple[int, Any]" = (0, self._hash.copy())
        self._span_end: "int | None" = None
        self._pending_end = 0
        self._attempts: list[Any] = []

    def read(self, size: int = -1) -> bytes:
        at = self._fh.tell()
        data = self._fh.read(size)
        if data and self._meter is not None:
            self._meter.add(len(data))
        if data and at < self._hashed:
            self.rewound = True
        if data and at == self._hashed:
            self._hash.update(data)
            self._hashed += len(data)
        return bytes(data)

    def seek(self, offset: int, whence: int = 0) -> int:
        return int(self._fh.seek(offset, whence))

    def tell(self) -> int:
        return int(self._fh.tell())

    @property
    def complete(self) -> bool:
        return self._hashed == self._size

    def hexdigest(self) -> str:
        return self._hash.hexdigest()

    def _close_attempt(self) -> None:
        if self._span_end is not None and self._hashed == self._span_end:
            self._attempts.append(self._hash.copy())
        self._span_end = None

    def begin_attempt(self, offset: int, length: int) -> None:
        """A send of ``[offset, offset+length)`` is about to start (the first, or a retry)."""
        self._close_attempt()
        at, saved = self._boundary
        if at != offset:
            self.rewound = True      # not a position this reader can restore: the caller re-reads, as before
            return
        self._hash = saved.copy()
        self._hashed = at
        self._span_end = self._pending_end = offset + length

    def accept(self) -> None:
        """The server holds the span: every attempt that read all of it must have read the same bytes."""
        self._close_attempt()
        attempts, self._attempts = self._attempts, []
        if len({h.hexdigest() for h in attempts}) != 1:
            # none read the whole span, or two read different bytes: the digest cannot vouch for what is stored
            raise UploadSourceChangedError("the file changed while it was being uploaded")
        end = self._pending_end
        self._boundary = (end, attempts[0].copy())    # the boundary moves to the end of the accepted span
        self._hash = attempts[0].copy()
        self._hashed = end


def _force_file_host_enabled() -> bool:
    """Should returned download/upload links be forced onto the API server?

    Off by default.  Rewriting the host fixes a reverse proxy that reports an
    unreachable internal host, but it also breaks split/clustered deployments,
    where the file server genuinely lives elsewhere and the rewritten URL 404s.
    Since the returned host is the server's own answer, it is trusted unless the
    user says otherwise.

    ``SEAFILE_FORCE_FILE_HOST`` accepts an explicit off as well, so it can
    override a ``seafile.forcefilehost`` that is set to true.
    """
    env_val = os.environ.get("SEAFILE_FORCE_FILE_HOST", "").strip().lower()
    if env_val in ("1", "true", "yes", "on"):
        return True
    if env_val in ("0", "false", "no", "off"):
        return False
    return get_git_config_bool("seafile.forcefilehost", False)


def _sanitize_header_param(val: str) -> str:
    """Sanitize parameter values in Content-Disposition headers to prevent header injection."""
    cleaned = str(val).replace("\r", "").replace("\n", "")
    return cleaned.replace("\\", "\\\\").replace('"', '\\"')


def _with_ret_json(url: str) -> str:
    """The upload link with ``ret-json=1``: the reply then names each stored file and its size, which the client checks."""
    return url + ("&" if "?" in url else "?") + "ret-json=1"


def _is_our_landing(landed: str, filename: str) -> bool:
    """Whether *landed*, the name an upload reply gives, is the file this upload wrote: ``name`` or ``name (N)`` (numbered before the last dot: ``numbering``)."""
    return bool(landed) and (landed == filename or is_numbered_copy(filename, landed))


#: The upload endpoint refuses a body whose last network read is only the final CRLF; a body this residue modulo this number can
#: end that way (see StreamingMultipartFile).
REFUSED_BODY_MODULUS = 512
REFUSED_BODY_RESIDUE = 2


def _new_boundary() -> str:
    """A boundary of a length of its own each time, so that a retry, or the same command run again, ends the server's network reads elsewhere (W368)."""
    return f"----GRSBoundary{uuid.uuid4().hex[:16 + secrets.randbelow(17)]}"


def _length_is_unsafe(total: int, boundary: str) -> bool:
    """Whether a body of *total* bytes can end a server read where its upload parser goes wrong: 2 past (only the final CRLF arrives: a 400), or ``len(boundary) + 7`` past
    (between the CR and the LF before the closing boundary: the file is stored one byte long)."""
    return total % REFUSED_BODY_MODULUS in (REFUSED_BODY_RESIDUE, len(boundary) + 7)


def _multipart_parts(fields: "dict[str, str]", parts: "list[tuple[str, bytes]]") -> "tuple[str, bytes]":
    """``(content type, body)`` of one POST with several ``file`` parts, **framed so its length is never one the server refuses** (the rule of :class:`StreamingMultipartFile`: the boundary is
    lengthened until the body is not 2 past a multiple of 512)."""
    base = _new_boundary()
    body = b""
    for pad in range(16):
        boundary = base + "0" * pad
        chunks: "list[bytes]" = []
        for name, value in fields.items():
            if "\r" in value or "\n" in value or boundary in value:
                raise ValueError(f"multipart field {name!r} contains a line break or the boundary")
            chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{_sanitize_header_param(name)}"\r\n\r\n{value}\r\n'.encode("utf-8"))
        for filename, data in parts:
            head = f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{_sanitize_header_param(filename)}"\r\nContent-Type: application/octet-stream\r\n\r\n'
            chunks += [head.encode("utf-8"), data, b"\r\n"]
        chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(chunks)
        if not _length_is_unsafe(len(body), boundary):
            break
    return f"multipart/form-data; boundary={boundary}", body


class StreamingMultipartFile:
    """Streams multipart/form-data with Content-Length without buffering file contents in memory.

    Exposes read(size), seek(offset, whence), and __len__ so that `requests` sets
    Content-Length and streams chunks over the socket.
    """

    def __init__(
        self,
        fields: dict[str, str],
        file_field: str,
        filename: str,
        file_obj: Any,
        file_size: int,
        boundary: str | None = None,
        progress_callback: Any = None,
        boundary_pad: int = 0,
        base_boundary: str | None = None,
    ):
        base_boundary = boundary or base_boundary or _new_boundary()
        self.boundary = base_boundary
        self.file_obj = file_obj
        self.file_size = file_size
        self.filename = filename  # named in read()'s short-source error
        self.progress_callback = progress_callback
        self._uploaded_file_bytes = 0
        try:
            self._file_start_pos = self.file_obj.tell() if hasattr(self.file_obj, "tell") else 0
        except Exception:
            self._file_start_pos = 0

        # The server's upload parser answers ``400 Bad request.`` when the very last read of the body is the 2-byte CRLF that
        # follows the closing boundary (upload-file.c: the closing line is consumed without its CRLF, and the CRLF then
        # reads as a blank header line).  Where reads end is the network's doing; behind the usual nginx they are 4096
        # bytes, so a body of 4096 * k + 2 bytes fails every time and for any content (measured on CE 13.0: of 4,200
        # consecutive body lengths only those failed; sending the last byte alone is fine).  A retry with the same length
        # fails again, so the boundary is lengthened until the body is not 2 past a multiple of 512 (which covers every read
        # size that is a multiple of 512; about 1 upload in 512 is lengthened, by a few bytes).  A boundary the caller chose
        # is kept: it is then the caller's to get right.
        for pad in range(boundary_pad, boundary_pad + 16):
            self.boundary = base_boundary if boundary is not None else base_boundary + "0" * pad
            self.header, self.footer = self._frame(fields, file_field, filename)
            self.total_len = len(self.header) + file_size + len(self.footer)
            if boundary is not None or not _length_is_unsafe(self.total_len, self.boundary):
                break
        self.pad_used = pad          # a retry starts above it: the same length would repeat the same read splits
        self._pos = 0

    def _frame(self, fields: dict[str, str], file_field: str, filename: str) -> "tuple[bytes, bytes]":
        prefix = []
        for name, val in fields.items():
            # A field *value* sits between the header block and the next
            # boundary unescaped.  The boundary is random, so a value cannot
            # realistically forge one, but a CR/LF would still let it start a
            # header of its own -- refuse rather than send a form the server
            # reads differently from what was meant.
            if "\r" in val or "\n" in val or self.boundary in val:
                raise ValueError(f"multipart field {name!r} contains a line break or the boundary")
            safe_name = _sanitize_header_param(name)
            prefix.append(
                f"--{self.boundary}\r\n"
                f'Content-Disposition: form-data; name="{safe_name}"\r\n\r\n'
                f"{val}\r\n".encode("utf-8")
            )
        safe_field = _sanitize_header_param(file_field)
        safe_filename = _sanitize_header_param(filename)
        prefix.append(
            f"--{self.boundary}\r\n"
            f'Content-Disposition: form-data; name="{safe_field}"; filename="{safe_filename}"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8")
        )
        return b"".join(prefix), f"\r\n--{self.boundary}--\r\n".encode("utf-8")

    @property
    def content_type(self) -> str:
        return f"multipart/form-data; boundary={self.boundary}"

    def __len__(self) -> int:
        return self.total_len

    def read(self, size: int = -1) -> bytes:
        if size == -1 or size is None:
            size = self.total_len - self._pos
        if size <= 0 or self._pos >= self.total_len:
            return b""

        chunks: list[bytes] = []
        needed = size

        # 1. Header prefix
        if self._pos < len(self.header):
            avail = len(self.header) - self._pos
            take = min(needed, avail)
            chunks.append(self.header[self._pos : self._pos + take])
            self._pos += take
            needed -= take

        # 2. File body
        file_start = len(self.header)
        file_end = file_start + self.file_size
        if needed > 0 and file_start <= self._pos < file_end:
            rel_pos = self._pos - file_start
            if hasattr(self.file_obj, "seek"):
                self.file_obj.seek(self._file_start_pos + rel_pos)
            take = min(needed, file_end - self._pos)
            chunk = self.file_obj.read(take)
            if not chunk and needed > 0:
                # The source ended before the size we measured from it (a file
                # truncated mid-upload, or a mis-measured stream).  Returning
                # b"" from here reads as EOF to urllib3, which sends the
                # declared Content-Length with a *shorter* body and no error
                # anywhere -- the server then hangs on the shortfall or
                # rejects a corrupt multipart.  Fail the upload instead.
                raise SeafileAPIError(
                    f"upload source for '{self.filename}' ended after "
                    f"{self._uploaded_file_bytes} of {self.file_size} bytes; "
                    "the file changed size while it was being uploaded"
                )
            chunks.append(chunk)
            self._pos += len(chunk)
            needed -= len(chunk)
            file_transferred = min(self.file_size, max(0, self._pos - file_start))
            self._uploaded_file_bytes = file_transferred
            if self.progress_callback:
                try:
                    self.progress_callback(file_transferred, self.file_size)
                except TransferAborted:
                    raise
                except Exception:
                    pass

        # 3. Footer suffix
        if needed > 0 and self._pos >= file_end:
            foot_pos = self._pos - file_end
            avail = len(self.footer) - foot_pos
            take = min(needed, avail)
            chunks.append(self.footer[foot_pos : foot_pos + take])
            self._pos += take

        return b"".join(chunks)

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            self._pos = offset
        elif whence == 1:
            self._pos += offset
        elif whence == 2:
            self._pos = self.total_len + offset
        else:
            raise ValueError(f"Invalid whence: {whence}")
        return self._pos

    def tell(self) -> int:
        return self._pos


#: A file at least this large is uploaded in ``Content-Range`` chunks rather than
#: as one request.  Measured against a real server: a single request of 2 GiB is
#: reset while 1.75 GiB is accepted, but the same server assembled a 5 GiB file
#: from 256 MiB chunks and served it back byte-identical.  Below the threshold
#: the one-request form stays, because it is what every server version has done.
CHUNKED_UPLOAD_MIN_BYTES = 1024 * 1024 * 1024

#: Size of one chunk of a chunked upload.
UPLOAD_CHUNK_BYTES = 128 * 1024 * 1024

#: How long to wait for the server's *reply* to an upload.  The 30 s request
#: timeout suits a directory listing; after the last byte of a large upload the
#: server still has to assemble and commit the file, and that phase grows with
#: the size.  The connect timeout stays short.
UPLOAD_READ_TIMEOUT_SECONDS = 600

#: How long the client waits for the server to put a file together after its last chunk, while the server says it holds the whole of it
#: (see ``_chunk_verdict``).  No fixed rate is assumed: the only measurement is a fast local disk (``tools/probe_assembly.py``, CE 13.0.29 in a
#: container: 1.5 to 2.3 s per GiB, about 450 to 650 MiB/s), and a server on a slow disk, a network share or object storage may be far
#: slower.  So the wait **adapts to the server in front of it**: ``ASSEMBLY_SAFETY_FACTOR`` times the time the slowest of this upload's own
#: chunks implies for the whole file (a chunk is a disk write and a transfer: a slow server shows it), never less than
#: ``ASSEMBLY_WAIT_FLOOR_SECONDS`` and never more than ``ASSEMBLY_WAIT_CEILING_SECONDS``; with no chunk timed (a one-chunk file), half an hour.
#: The wait costs time only when the last chunk's reply was lost.
ASSEMBLY_WAIT_SECONDS = 1800
ASSEMBLY_SAFETY_FACTOR = 4.0
ASSEMBLY_WAIT_FLOOR_SECONDS = 300
ASSEMBLY_WAIT_CEILING_SECONDS = 6 * 3600
#: The most a git push waits for that (``client.assembly_wait_cap``): a person is at the terminal, and a push that gives up is run again.
PUSH_ASSEMBLY_WAIT_SECONDS = 900


def assembly_wait_seconds(total: int, observed_bytes_per_second: "float | None") -> float:
    """How long to wait while the server holds the whole file and has not listed it (see ``ASSEMBLY_WAIT_SECONDS``)."""
    if observed_bytes_per_second is None or observed_bytes_per_second <= 0:
        return float(ASSEMBLY_WAIT_SECONDS)
    scaled = ASSEMBLY_SAFETY_FACTOR * total / observed_bytes_per_second
    return float(min(max(scaled, ASSEMBLY_WAIT_FLOOR_SECONDS), ASSEMBLY_WAIT_CEILING_SECONDS))

#: Attempts per chunk (the first plus retries) before the upload is abandoned.
UPLOAD_CHUNK_ATTEMPTS = 3
#: How many times a caller starts an object again under a new temporary name after the server stored a chunk wrongly.
UPLOAD_RESTARTS = 2
#: Fresh upload links one upload may ask for after a failed chunk (a link lives an hour; 8 covers a week-long upload).
UPLOAD_LINK_REFRESHES = 8
#: A link older than this is replaced before the next chunk is sent.  The server's default lifetime is 3600 s and an
#: expired link does not always answer ``403``: **a large body sent to one is not read, and the request hangs until
#: the transfer times out** (measured on CE 13.0 with the lifetime set to 60 s), so waiting for the refusal costs a
#: whole timeout per chunk.  A server set to a shorter lifetime is caught by the failure path instead.
UPLOAD_LINK_MAX_AGE = 2700.0


def _leave_the_request_alone(request: Any) -> Any:
    """An ``auth`` that changes nothing: its being set keeps requests from reading ``.netrc``."""
    return request


class UploadFraming:
    """The framings of one upload's attempts: one boundary base, each attempt padded above the last, so no two are the same length and none repeats the read splits of a refused one
    (W368, W416).  The base is drawn per upload, so the same command run again differs too."""

    def __init__(self) -> None:
        self.base = _new_boundary()
        self.floor = 0

    def multipart(self, **kwargs: Any) -> StreamingMultipartFile:
        mp = StreamingMultipartFile(base_boundary=self.base, boundary_pad=self.floor, **kwargs)
        self.floor = mp.pad_used + 1
        return mp


class _Session(requests.Session):
    """A session whose requests a person at a terminal is told about when they take long (``still``)."""

    def send(self, request: Any, **kwargs: Any) -> requests.Response:
        if on_this_computer(str(request.url)):
            kwargs["proxies"] = {}
        with still.request(request.body):
            return super().send(request, **kwargs)


class HiddenFromMember(str):
    """:meth:`SeafileClient.hidden_history_risk` for a library that a named person owns: that person sees all of it and can run the command."""


#: the methods that write nothing
_READS = frozenset(("GET", "HEAD", "OPTIONS"))


def _refuse_a_page(method: str, answer: requests.Response) -> None:
    """Seafile answers a write with JSON or nothing.  A web page with a status that says "done" is a proxy's or a sign-in page, and the write never reached Seafile (W589)."""
    body = getattr(answer, "content", b"")
    if 200 <= answer.status_code < 300 and isinstance(body, bytes) and body[:200].lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"<"):
        raise SeafileAPIError(f"{method.upper()} {address_for_message(str(answer.url or ''))} was answered with a web page and not by Seafile (HTTP {answer.status_code}), so it cannot be told as done: "
                              "a proxy or a sign-in page stands in front of the server", http_status=answer.status_code)


class _ScopedSession(_Session):
    """A session whose ``Authorization`` header never leaves the Seafile server's URL.

    ``requests`` drops the header on a redirect to another host, scheme or port, but
    keeps it on the same host: a server at ``https://host/seafile`` that redirects
    (an SSO middleware, an open redirect) to ``https://host/other-app`` handed that
    app the account token (review 06cc623, gemini C1).  *scope* is the server URL;
    a redirect outside it goes on without the header.
    """

    def __init__(self, scope: Callable[[], str]) -> None:
        super().__init__()
        self.scope = scope   # read at redirect time: the server URL may be loaded later

    def request(self, method: str, url: str, *args: Any, **kwargs: Any) -> requests.Response:  # type: ignore[override]
        """Every API call: a dropped connection or timeout surfaces as ``SeafileConnectionError``.

        A handler written ``except SeafileAPIError`` used to miss the raw ``requests``
        exception (fable H2.5: ``cmd_list``'s retry, the lease renewal, the cleanups).
        The error is both a ``SeafileAPIError`` and a ``RequestException``, so a handler
        written for either keeps working; its text names the method and path, never the
        query (a link's token) or the headers.
        """
        _refuse_write(self, method, str(url))
        try:
            answer = super().request(method, url, *args, **kwargs)
            if str(method).upper() not in _READS and not kwargs.get("stream"):
                _refuse_a_page(str(method), answer)
            return answer
        except SeafileConnectionError:
            raise
        except requests.RequestException as ex:
            from urllib.parse import urlsplit
            # The cause stays (a certificate, DNS or refused-connection reason is what lets
            # someone act on it, fable2-B1); only the url's path and query are scrubbed.
            raise SeafileConnectionError(
                f"{type(ex).__name__} during {str(method).upper()} {urlsplit(str(url)).path}: "
                f"{_scrub_transfer_error(ex, str(url))}"
            ) from None

    def resolve_redirects(self, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("yield_requests"):          # a caller that reads the redirect itself (``allow_redirects=False``): requests only prepares ``Response.next``, which nobody here uses
            return iter(())
        return super().resolve_redirects(*args, **kwargs)

    def rebuild_method(self, prepared_request: Any, response: Any) -> None:
        """A redirected write is an error (W585): turned into a GET, or sent as it is (307, 308) to a sign-in page, its 200 read as "done" though nothing was written (W589).

        Only the same request at the same server is followed: ``http`` to ``https``, or a slash at the end."""
        from urllib.parse import urlsplit
        asked = prepared_request.method
        super().rebuild_method(prepared_request, response)
        came, to = urlsplit(str(response.url or "")), urlsplit(str(prepared_request.url or ""))
        same = (to.hostname, to.path.rstrip("/")) == (came.hostname, came.path.rstrip("/"))
        if prepared_request.method != asked or (asked not in _READS and not same):
            raise SeafileAPIError(
                f"the server answered {asked} {urlsplit(str(response.url or '')).path} with a redirect to {to.scheme}://{to.hostname}{to.path} "
                f"(HTTP {response.status_code}), so nothing was written: check the server's address (http or https), or whether the sign-in has expired",
                http_status=response.status_code)

    def rebuild_auth(self, prepared_request: Any, response: Any) -> None:
        super().rebuild_auth(prepared_request, response)
        url = str(prepared_request.url or "")
        scope = self.scope().rstrip("/")
        if not scope or not _inside_scope(url, scope):
            prepared_request.headers.pop("Authorization", None)


def sent_on_without_login(resp: requests.Response) -> str:
    """What to say when the server sent the request on to another address, which asked for a login: the token never goes there, so the answer says nothing about it (W677).  Else empty."""
    history = getattr(resp, "history", None)
    if not isinstance(history, list) or not history or resp.request.headers.get("Authorization"):
        return ""
    from urllib.parse import urlsplit
    asked, answered = urlsplit(str(history[0].url or "")), urlsplit(str(resp.url or ""))
    return (f"{asked.scheme}://{asked.netloc} sent the request on to {answered.scheme}://{answered.netloc}{answered.path}, and the saved login is not sent there. "
            "The login itself was not refused and is kept: if the server has moved, use its new address and log in there; else try again later")


#: The longest one retry sleeps for a server's ``Retry-After`` (fable-C1).  urllib3 honours the
#: header for 429, 500 and 503 with no bound of its own the client sets (one ``list_dir`` against
#: ``Retry-After: 4`` took 12 s, a ``delete_entry`` 24 s), and the thread that sleeps is the one
#: that renews the push lease.  Measured on the CE container (AA23): a throttle answered 10 s the
#: first time and 1 s after; a cap below 10 s would retry three times inside the first window.
#: Sent on every transfer-link download.  ``Content-Length`` is the encoded length and ``requests``
#: counts decoded bytes, so a file host or proxy that gzipped a body made every complete download
#: read as "Truncated" (review 9fe723f, fable-C1); the bytes of a pack or object are the bytes.
_IDENTITY_ENCODING = {"Accept-Encoding": "identity"}

RETRY_AFTER_CAP_SECONDS = 10.0
_RETRY_AFTER_NOTED = False


_THROTTLE_ANSWERS = 0


def throttle_answers() -> int:
    """How many HTTP 429 answers this process has seen (AA23).

    A caller that runs requests in parallel reads it before and after a batch: a rise means the
    server's per-user request rate was crossed and the next batch should use fewer workers.
    """
    return _THROTTLE_ANSWERS


#: At most this many of one kind of server write (mkdir, batch move, rename) at once; the count below it is found at run time.  Eight was slower than four on CE and Pro 13.0.29.
SERVER_WRITE_CEILING = 4


def _server_writes(items: "list[Any]", work: "Callable[[Any], Any]", ceiling: int = SERVER_WRITE_CEILING) -> "list[Any]":
    """*work* over *items*, adaptively (``climb.run_ramped``); ``SFBLOB_WORKERS=N`` runs exactly N (``1``: one by one)."""
    from . import climb
    count, typed = climb.env_workers("SFBLOB_WORKERS", os.environ.get("SFBLOB_WORKERS", ""), ceiling)
    return climb.run_ramped(items, work, ceiling=count, forced=typed, pushback=throttle_answers)


#: Reads may go wider than writes; the search stays where the server stops rewarding it, and a 429 halves it.
SERVER_READ_CEILING = 8


def _server_reads(items: "list[Any]", work: "Callable[[Any], Any]") -> "list[Any]":
    """*work* over *items* (requests that change nothing), adaptively; ``SFBLOB_WORKERS=N`` runs exactly N."""
    return _server_writes(items, work, SERVER_READ_CEILING)


#: When (``time.monotonic()``) the whole process may send again after a 429 told some thread to wait: every thread of a worker pool then waits together instead of each one learning the same
#: lesson on its own (round 3, B(i)).  Never longer than ``RETRY_AFTER_CAP_SECONDS`` from the answer.
_COOLDOWN_UNTIL = 0.0
_COOLDOWN_LOCK = threading.Lock()


def _start_cooldown(wait: float) -> None:
    global _COOLDOWN_UNTIL
    with _COOLDOWN_LOCK:
        _COOLDOWN_UNTIL = max(_COOLDOWN_UNTIL, time.monotonic() + min(max(wait, 0.0), RETRY_AFTER_CAP_SECONDS))


def _wait_cooldown() -> None:
    """Sleep until the shared cooldown is over (no sleep when none is running)."""
    while True:
        with _COOLDOWN_LOCK:
            left = _COOLDOWN_UNTIL - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(left, RETRY_AFTER_CAP_SECONDS))


class _CappedRetry(Retry):
    """``Retry`` that never sleeps longer than ``RETRY_AFTER_CAP_SECONDS`` for ``Retry-After``."""

    def is_retry(self, method: str, status_code: int, has_retry_after: bool = False) -> bool:
        global _THROTTLE_ANSWERS
        if status_code == 429:
            _THROTTLE_ANSWERS += 1   # a GIL-atomic enough counter: only its rise is read
        return super().is_retry(method, status_code, has_retry_after)

    def parse_retry_after(self, retry_after: str) -> float:
        try:
            return float(super().parse_retry_after(retry_after))
        except (ValueError, InvalidHeader):
            try:
                seconds = float(retry_after.strip())
            except ValueError:
                raise InvalidHeader(f"Invalid Retry-After header: {retry_after}") from None
            if not math.isfinite(seconds) or seconds < 0:
                raise InvalidHeader(f"Invalid Retry-After header: {retry_after}") from None
            return seconds

    def get_retry_after(self, response: Any) -> float | None:
        global _RETRY_AFTER_NOTED
        wait = super().get_retry_after(response)
        if wait is None:
            return None
        if wait > RETRY_AFTER_CAP_SECONDS:
            wait = RETRY_AFTER_CAP_SECONDS
        _start_cooldown(wait)
        if wait > 0 and not _RETRY_AFTER_NOTED:
            _RETRY_AFTER_NOTED = True
            sys.stderr.write(
                "Note: the server asked this client to slow down (Retry-After); each request "
                f"waits at most {RETRY_AFTER_CAP_SECONDS:g} s and is tried again.\n"
            )
            sys.stderr.flush()
        return wait


#: How long a request that cannot change anything (GET, HEAD, OPTIONS) keeps waiting out a 429 after the session's own three retries are spent.  Seahub allows an account 3,000 requests a minute
#: across every endpoint and a cold read costs about two requests a record, so a big cold look can be throttled for longer than three waits of at most ``RETRY_AFTER_CAP_SECONDS``: a command
#: that failed there (``Failed to get download link ... HTTP 429``) now waits it out, up to this long in all (round 27; 2026-12-02 probes).
THROTTLE_PATIENCE_SECONDS = 60.0


class _PatientAdapter(HTTPAdapter):
    """``HTTPAdapter`` that goes on waiting out a 429 for a request that changes nothing, for ``THROTTLE_PATIENCE_SECONDS`` beyond the retries urllib3 makes."""

    #: A request path whose 500 is an answer, not a hiccup: the session's three retries of a GET 500 cost 28 requests and about 12 s for one missing name in a zip task of 80 (round 29).
    ONE_TRY_PATHS = ("/zip-task/",)

    #: Set by ``SeafileClient.wait_out_throttles``.  Off by default: a person is waiting at `git push`, and a minute's silent patience reads as a hang (round 33).
    patient = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._once = HTTPAdapter(max_retries=0, pool_connections=64, pool_maxsize=64)

    def _raw_send(self, request: Any, *args: Any, **kwargs: Any) -> Any:
        if any(part in str(request.url) for part in self.ONE_TRY_PATHS):
            return self._once.send(request, *args, **kwargs)
        return super().send(request, *args, **kwargs)

    def send(self, request: Any, *args: Any, **kwargs: Any) -> Any:
        global _THROTTLE_ANSWERS
        _wait_cooldown()
        response = self._raw_send(request, *args, **kwargs)
        if not self.patient or request.method not in ("GET", "HEAD", "OPTIONS"):
            return response
        deadline = time.monotonic() + THROTTLE_PATIENCE_SECONDS
        while response.status_code == 429 and time.monotonic() < deadline:
            _THROTTLE_ANSWERS += 1
            try:
                wait = float(response.headers.get("Retry-After", ""))
            except ValueError:
                wait = 1.0
            if wait != wait:
                wait = 1.0
            response.close()
            _start_cooldown(wait)
            _wait_cooldown()
            response = self._raw_send(request, *args, **kwargs)
        return response


class ReadOnlyClient(Protocol):
    """Read-only server query surface for planning phases (Class X: no write/delete/rename methods)."""

    server_url: str
    timeout: int

    def get_repo_id(self, name_or_id: str) -> str: ...
    def list_dir(self, repo_id: str, path: str = "/", *, fresh: bool = False) -> list[dict[str, Any]]: ...
    def list_dir_checked(self, repo_id: str, path: str = "/", *, fresh: bool = False) -> list[dict[str, Any]] | None: ...
    def get_file_bytes(self, repo_id: str, path: str, *, fresh: bool = False) -> bytes | None: ...
    def get_file_text(self, repo_id: str, path: str, *, fresh: bool = False) -> str | None: ...
    def download_file_to(self, repo_id: str, path: str, dest: Path, *, progress: Any = None, expected_size: int | None = None, expected_sha256: str | None = None) -> int: ...


class SeafileClient(_CredentialsMixin, _DirectoryMixin, _FileOpsMixin):
    """Lightweight HTTP client for Seafile Web API v2.1."""

    #: Ask for one upload link per folder and reuse it (a caller that sends many small files into one folder).
    reuse_upload_links = False
    #: seconds a lost last reply may be waited out at most (``None``: as long as the server may need)
    assembly_wait_cap: "float | None" = None

    def __init__(
        self,
        server_url: str | None = None,
        token: str | None = None,
        timeout: int = 30,
        require_credentials: bool = True,
        username: str | None = None,
    ):
        self.server_url = (server_url or "").rstrip("/")
        self.token = token
        self.username = username
        self._git_credential_note = ""
        self._config_wants_git = False
        self._token_source = ""          # where the token was found
        self._git_credential_username: str | None = None  # set only when the token came from git's store
        self._git_credential_confirmed = False
        self.timeout = timeout
        self._force_file_host: bool | None = None  # resolved lazily; see below
        self._server_time_offset: float | None = None
        self._server_time_offsets: list[float] = []
        self._warned_no_server_time: bool = False
        # One Session is shared by every thread (ref listing, uploads).  That is
        # safe only while the read paths leave it alone: nothing after __init__
        # changes its headers, cookies or adapters, and the one shared mutation,
        # the Date hook's offset list, is a GIL-atomic append/pop.  Keep it so,
        # or give each worker thread its own session.
        self.session: requests.Session = _ScopedSession(lambda: self.server_url)
        # File transfers go through a session as well, so they get connection
        # reuse, the `verify`/proxy settings and the retry adapter.  This second
        # one carries no Authorization header: download and upload links embed
        # their own short-lived token, and a clustered deployment may serve them
        # from a different host, where the account token has no business going.
        self._file_session = _Session()
        # A ``.netrc`` entry for the host would make requests replace the Token header with Basic
        # auth, and send the netrc password on the file session that is meant to carry no
        # credential; the answer was "HTTP 401 ... refresh your token" for a good token (review
        # dfd2269, fable-C1).  An explicit auth object is what stops requests from consulting it.
        self.session.auth = _leave_the_request_alone
        self._file_session.auth = _leave_the_request_alone
        self._mount_retries(self.session)
        self._mount_retries(self._file_session)
        self.session.hooks["response"].append(self._record_server_date_header)
        self._repos_cache: dict[str, str] = {}  # name_or_id -> id
        self._encrypted_repo_ids: set[str] = set()
        self._known_dirs: set[tuple[str, str]] = set()  # (repo_id, clean_path)
        #: The repository path whose inside the caller lays out (the helper and the
        #: LFS agent set it); ``None`` judges a folder by its name alone.
        self.layout_root: str | None = None
        #: True when ``layout_root`` is a blob store's root (the blob command sets it).
        self.store_layout = False

        # `require_credentials=False` is for commands that need to know which
        # server they are talking about but never authenticate -- `desktop-url`
        # only builds a URL from it.  Such a command still needs the server;
        # demanding a token as well made it fail for users who have the desktop
        # client installed but no reachable token.
        if not self.server_url or (require_credentials and not self.token):
            self._load_credentials(require_token=require_credentials)
        self._require_usable_login()

        if self.token:
            self.session.headers.update({"Authorization": f"Token {self.token}"})

    def close(self) -> None:
        """Release both sessions' connection pools.

        A one-shot CLI run lets process exit do this; the doctor, the test
        suite and any tool that builds several clients in one process do not,
        and every unclosed session pins its sockets until the cyclic
        collector gets to them.
        """
        self.session.close()
        self._file_session.close()

    def __enter__(self) -> "SeafileClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _record_server_date_header(self, resp: requests.Response, *args: Any, **kwargs: Any) -> None:
        date_hdr = resp.headers.get("Date") if hasattr(resp, "headers") else None
        if date_hdr:
            try:
                import re
                from datetime import timezone
                from email.utils import parsedate_to_datetime
                # Extract first standard RFC 2822 GMT date if multiple headers were combined
                m = re.search(r"[A-Za-z]{3},\s+\d{1,2}\s+[A-Za-z]{3}\s+\d{4}\s+\d{2}:\d{2}:\d{2}\s+GMT", date_hdr)
                raw_hdr = m.group(0) if m else date_hdr
                dt = parsedate_to_datetime(raw_hdr)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                server_ts = dt.timestamp()
                offset = server_ts - time.monotonic()          # not this machine's time of day: set right (or wrong) in the middle of a run, it moved "the server's time" with it, and `gc` judges ages by that
                self._server_time_offsets.append(offset)
                if len(self._server_time_offsets) > 7:
                    self._server_time_offsets.pop(0)
                sorted_offsets = sorted(self._server_time_offsets)
                self._server_time_offset = sorted_offsets[len(sorted_offsets) // 2]
            except Exception:
                pass

    @property
    def server_time_measured(self) -> bool:
        """True once a ``Date`` header has been seen, so ``get_server_time`` is the server's clock."""
        return self._server_time_offset is not None

    def get_server_time(self) -> float:
        """Estimated server timestamp, from the offset learned off ``Date`` headers.

        The offset is the median of the last few observations, so it is stable
        across a burst of requests.  When no ``Date`` header has been seen at
        all -- the first call, or a server that omits it -- this falls back to
        the *local* clock, which the protocol does not vouch for.  That is worth
        saying once on stderr: the lock derives ticket ordering from this value,
        and a queue that came out mis-ordered is otherwise unexplainable.
        """
        if self._server_time_offset is not None:
            return time.monotonic() + self._server_time_offset
        if not self._warned_no_server_time:
            self._warned_no_server_time = True
            sys.stderr.write(
                "Warning: no server Date header seen yet; using the local clock for "
                "lock ordering.\n"
            )
            sys.stderr.flush()
        return time.time()

    @staticmethod
    def _mount_retries(session: requests.Session) -> None:
        """Retry transient failures instead of aborting a whole transfer.

        A dropped connection or a 502 part-way through a packfile download used
        to fail the fetch outright, on a link that was usually fine a second
        later.  Only methods that change nothing are re-sent once the request may
        have reached the server (GET, HEAD, OPTIONS): an upload, a delete or a
        rename sent twice does work we cannot undo.

        ``raise_on_status=False`` matters: without it, exhausting the retries on
        a 500 raises a urllib3 error instead of returning the response, which
        would change what the callers' status-code handling sees.
        """
        retry = _CappedRetry(
            total=3,
            connect=3,
            read=3,
            backoff_factor=0.3,
            status_forcelist=(429, 500, 502, 503, 504),
            raise_on_status=False,
            # Only a request that changes nothing is sent again after it may have reached the
            # server.  urllib3's default also re-sends DELETE and PUT (fable2-B2: one cleanup
            # delete went out four times and removed a ref another client had written meanwhile),
            # and an SSL error after the request went out counts as "other", retried for every
            # method (fable2-C2: a ref write with ``attempts=1`` arrived four times).  A refused
            # connection (nothing sent) is still retried for every method, by ``connect``.
            allowed_methods=frozenset({"GET", "HEAD", "OPTIONS"}),
            other=0,
        )
        adapter = _PatientAdapter(max_retries=retry, pool_connections=64, pool_maxsize=64)
        session.mount("http://", adapter)
        session.mount("https://", adapter)

    def wait_out_throttles(self) -> None:
        """Go on waiting out a 429 on requests that change nothing (``THROTTLE_PATIENCE_SECONDS``): for the blob commands, which hold no lock a wait could lose."""
        for session in (self.session, self._file_session):
            for adapter in session.adapters.values():
                if isinstance(adapter, _PatientAdapter):
                    adapter.patient = True

    def _transfer_session(self, url: str) -> requests.Session:
        """Pick the session to send a file transfer through.

        Both sessions share pooling, TLS/proxy settings and the retry adapter;
        they differ only in whether the Seafile account token rides along.
        """
        if _transfer_authority(url) == _transfer_authority(self.server_url):
            # The account token goes only to a link that is inside the server's own scope: an
            # API answer that came out of another application on the same host names a link
            # there, and the first request to it would carry the token (fable-C2).
            if _inside_scope(url, (self.server_url or "").rstrip("/")):
                return self.session
        return self._file_session

    @property
    def force_file_host(self) -> bool:
        """Whether returned link hosts should be forced onto the API server.

        Resolved on first use and cached, deliberately: reading the setting
        shells out to ``git config``, and constructing a client must not require
        a working ``git`` or even a sane ``PATH`` -- a cleared environment is
        exactly what the credential tests use, and a missing binary there turned
        client construction into a ``FileNotFoundError``.
        """
        if self._force_file_host is None:
            self._force_file_host = _force_file_host_enabled()
        return self._force_file_host

    @force_file_host.setter
    def force_file_host(self, value: bool) -> None:
        self._force_file_host = value

    #: Where this server's file server answers (its ``FILE_SERVER_ROOT``), learnt from the transfer links it hands out; ``None`` until one has been seen.
    _file_root: "str | None" = None
    _file_root_asked = False
    _file_root_lock = threading.Lock()               # zip downloads run several at once: one asks, the others wait for what it learnt (round 32)

    def _learn_file_root(self, url: str) -> str:
        parts = urlparse(url)
        if parts.scheme not in ("http", "https") or any(c in url for c in " <>\"\n"):          # a proxy's page is not a link
            return url
        for mark in ("/files/", "/upload-api/", "/upload-aj/"):
            at = parts.path.rfind(mark)                  # the last one: a sub-path may itself hold ``/files/``
            if at >= 0:
                self._file_root = f"{parts.scheme}://{parts.netloc}{parts.path[:at]}"
                break
        return url

    def _adjust_url(self, raw_url: str) -> str:
        return self._learn_file_root(self._reachable_url(raw_url))

    def _reachable_url(self, raw_url: str) -> str:
        """Return an absolute, reachable URL for a returned download/upload link.

        Three jobs live here, and they are not the same job:

        * Completing a *relative* link (``/seafhttp/files/...``) against the
          server.  That is completion, not rewriting, and it is always done --
          `requests` cannot fetch a bare path.
        * Correcting the *scheme* when the link names the very same authority as
          the server.  A reverse proxy that answers the API over https will
          often report the file endpoint as plain http; that is the same
          host:port with a scheme the proxy got wrong, not a second server.
          This must be fixed unconditionally, because a redirected POST is
          re-issued by `requests` as a *GET*, and the upload endpoint answers
          that with HTTP 400 -- which killed every push at lock acquisition.
          Only ever upgraded, never downgraded.
        * Forcing an *absolute* link's host onto the server.  That fixes a proxy
          reporting an internal host, but it also breaks split/clustered
          deployments, where the file server genuinely lives elsewhere and the
          rewritten URL 404s.  It stays opt-in (``seafile.forcefilehost`` /
          ``SEAFILE_FORCE_FILE_HOST``).

        The authority comparison goes through :func:`_transfer_authority` -- the
        same parser the token decision uses -- so two spellings of one server
        (``HTTP://Host:443`` vs ``https://host``) are the same place *and* the
        two decisions cannot disagree.  They used to: the token compared
        ``http://host:443`` to ``https://host`` as equal (443 folded away) while
        the upgrade compared them as different (443 kept), so a link the proxy
        mis-spelled with the port was fetched in cleartext *with* the account
        token attached -- the one place the "token only to the host it names,
        over the scheme it was configured for" rule was not the rule the code
        applied (REVIEW.iq3_s C1, reproduced).  A genuinely different endpoint
        still compares different: a file server on ``host:8082`` is not
        ``host``, and ``host:8082`` over http stays ``host:8082``.
        """
        if not _link_authority_is_sane(raw_url):
            raise SeafileAPIError(
                "the server returned a transfer link with an unreadable host "
                f"({self._error_origin(raw_url)}); refusing to send anything to it"
            )
        srv = urlparse(self.server_url)
        tgt = urlparse(raw_url)

        if not tgt.netloc or self.force_file_host:
            path = tgt.path
            # A server served under a path (``https://host/seafile``) completes
            # a relative link under that path too: the proxy only routes the
            # prefixed form.  A link that already carries the prefix is left.
            prefix = srv.path.rstrip("/")
            if prefix and not (path == prefix or path.startswith(prefix + "/")):
                path = prefix + (path if path.startswith("/") else "/" + path)
            return urlunparse(
                (srv.scheme, srv.netloc, path, tgt.params, tgt.query, tgt.fragment)
            )

        if (
            _transfer_authority(raw_url) == _transfer_authority(self.server_url)
            and tgt.scheme == "http"
            and srv.scheme == "https"
        ):
            return urlunparse(
                ("https", tgt.netloc, tgt.path, tgt.params, tgt.query, tgt.fragment)
            )

        return raw_url

    def _json_body(self, resp: Any, what: str) -> Any:
        """``resp.json()``, with a body that is not JSON (an SSO login page answered 200) named.

        ``requests`` raises its own ``JSONDecodeError``, which is no ``SeafileAPIError``: the
        listing's retry and the cleanups missed it and the person read "Expecting value: line 1
        column 1" (review 134c8af, fable-C4).
        """
        try:
            return resp.json()
        except ValueError:
            raise SeafileAPIError(
                f"The server answered 200 for {what} but the body is not JSON (a login page or a "
                f"proxy's error page?): {self._said(getattr(resp, 'text', ''))}"
            ) from None

    def _login_refused(self, what: str, resp: requests.Response) -> SeafilePermanentError:
        if elsewhere := sent_on_without_login(resp):
            return SeafilePermanentError(f"{what}: HTTP {resp.status_code}. {elsewhere}", http_status=resp.status_code)
        hint = ("check or refresh your token with 'git-remote-seafile doctor' "
                "or log in again with 'git-remote-seafile login' (or the Seafile desktop client).")
        if self._token_source == "SEAFILE_TOKEN":          # it comes before a login, so a new login changed nothing (W643)
            hint = "the token is the one in the environment variable SEAFILE_TOKEN, which comes before a saved login: change it, or unset it to use the login."
        return SeafilePermanentError(f"{what}: HTTP {resp.status_code} ({self._said(resp.text) or 'Unauthorized'}).\nHint: {hint}", http_status=resp.status_code)

    def _json_or_none(self, path: str, *, lost_raises: bool = False) -> Any:
        """``GET <server><path>`` as JSON, or ``None`` for any failure (a question
        with a safe default, never a reason to stop on its own).  With *lost_raises* a lost connection is not an answer: it raises ``SeafileConnectionError``, so that the command
        ends with "run it again" and not with whatever the default would have said."""
        try:
            resp = self.session.get(f"{self.server_url}{path}", timeout=self.timeout)
            if resp.status_code == 401 and lost_raises:          # read as "cannot tell", it was told as a folder permission, with the advice to make another store (W643)
                raise self._login_refused("The server refused the login", resp)
            return resp.json() if resp.status_code == 200 else None
        except SeafileConnectionError:
            if lost_raises:
                raise
            return None
        except (requests.RequestException, ValueError):
            return None

    def hidden_history_risk(self, repo_id: str, noun: str = "refs", *, lost_raises: bool = False) -> str | None:
        """Why this account may not see the library's whole history; ``None`` when it does.

        On Seafile Professional a folder permission can hide part of a library from
        an account that is not its owner: an ``invisible`` folder is left out of its
        parent's listing (measured on Pro 13.0.29, ROADMAP B2).  A ref under such a
        folder reads as absent, and a ``gc`` or ``--payload-delete`` run by that
        account would delete what only that ref reaches.  Community Edition has no
        folder permissions, and the owner is never restricted by them.  On Pro, an
        account or owner the server does not report is a risk too: cannot tell is
        not "safe".  *noun* is what the warning says is hidden ("refs" for a Git remote, "pins" for the blob store).
        """
        # Only an answer that names the edition settles it: a server-info that failed
        # or came back without a feature list is "cannot tell", which on this path is a
        # risk, not CE -- a proxy blocking that one URL switched the guard off (review
        # 06cc623, deepseek G2.2 and glm G2.2).  Asked twice, since a refusal costs a
        # rerun on CE.
        info = self._json_or_none("/api2/server-info/", lost_raises=lost_raises)
        if not isinstance(info, dict) or not isinstance(info.get("features"), list):
            info = self._json_or_none("/api2/server-info/", lost_raises=lost_raises)
        features = info.get("features") if isinstance(info, dict) else None
        if not isinstance(features, list):
            return ("the server did not say which edition it runs (/api2/server-info/ gave no "
                    "feature list), and on Seafile Professional a folder permission can hide "
                    f"{noun} from an account that is not the owner")
        if "seafile-pro" not in features:
            return None
        account = self._json_or_none("/api2/account/info/", lost_raises=lost_raises)
        library = self._json_or_none(f"/api2/repos/{repo_id}/", lost_raises=lost_raises)
        email = account.get("email") if isinstance(account, dict) else None
        owner = library.get("owner") if isinstance(library, dict) else None
        # For its owner the library's info answers ``"owner": "self"``, not the email (measured on Pro
        # 13.0.29: the first version compared emails and refused the owner).
        if owner == "self" or (isinstance(email, str) and email and email == owner):
            return None
        # ``/api2/repos/<id>/`` answers ``"share"`` to *every* account that is not the owner, so
        # it cannot say who does own the library or that a group does (measured on Pro 13.0.29,
        # ROADMAP Z22).  The v2.1 detail names the owner: a real email, or ``<id>@seafile_group``
        # for a group (department) library, the same to a member and to the admin who made it.
        detail = self._json_or_none(f"/api/v2.1/repos/{repo_id}/", lost_raises=lost_raises)
        named = detail.get("owner_email") if isinstance(detail, dict) else None
        if isinstance(named, str) and named:
            owner = named
            # The detail can name this very account (the first check saw only ``share``): refusing
            # the owner is the failure Z22's first version had (review 8eb416b, gemini G2.1).
            if isinstance(email, str) and email and email == owner:
                return None
        if isinstance(owner, str) and is_group_owner(owner):
            return (f"this library is owned by a group ({owner}), so no account is its owner, "
                    f"and on Seafile Professional a folder permission can hide {noun} from any "
                    "member")
        if not (isinstance(email, str) and email and isinstance(owner, str) and owner):
            return ("the server did not say which account owns this library, and on Seafile "
                    f"Professional a folder permission can hide {noun} from an account that is not "
                    "the owner")
        return HiddenFromMember(f"this account ({email}) is not the library's owner ({owner}), and on Seafile "
                                f"Professional a folder permission can hide {noun} from it (an 'invisible' folder "
                                "is left out of its listing)")

    def get_repo_id(self, name_or_id: str) -> str:
        """Resolve a library name or id to its repo UUID.

        Refuses an encrypted library: the web API serves its files only after a
        per-library password has been supplied, which this tool has no way to
        take, so every later call would fail with a status code that does not
        say why.
        """
        rid = self._resolve_repo_id(name_or_id)
        if rid in self._encrypted_repo_ids:
            raise SeafilePermanentError(
                f"Seafile library '{name_or_id}' is encrypted. Encrypted libraries are not "
                "supported: the server will not serve their files over the web API without "
                "the library password. Use an unencrypted library for the remote."
            )
        return rid

    def _resolve_repo_id(self, name_or_id: str) -> str:
        if name_or_id in self._repos_cache:
            return self._repos_cache[name_or_id]

        url = f"{self.server_url}/api2/repos/"
        resp = self.session.get(url, timeout=self.timeout)
        if resp.status_code == 200:
            self._git_credential_worked()
        if resp.status_code != 200:
            if resp.status_code == 401 and not sent_on_without_login(resp):
                self._git_credential_failed()
            if resp.status_code in (401, 403):
                raise self._login_refused("Failed to list repos", resp)
            raise SeafileAPIError(f"Failed to list repos: HTTP {resp.status_code} {self._said(resp.text)}", http_status=resp.status_code)

        repos = self._json_body(resp, "the library list")
        if not isinstance(repos, list):
            raise SeafileAPIError(f"Unexpected response from {url}: {self._said(resp.text)}")
        # An element that is not an object cannot be a library; a hostile or
        # broken answer used to escape as AttributeError from `.get` below,
        # shown to the user as "'str' object has no attribute 'get'"
        # (REVIEW.sonnet-5.5 C5, reproduced).
        # One library may be listed more than once, for example when it is shared with two groups of the account.
        once: "dict[str, dict[str, Any]]" = {}
        for n, repo in enumerate(repos):
            if isinstance(repo, dict):
                once.setdefault(str(repo.get("id") or n), repo)
        repos = list(once.values())

        # Check for direct ID match first (UUIDs are globally unique)
        for repo in repos:
            rid = repo.get("id", "")
            if rid:
                self._repos_cache[rid] = rid
                if repo.get("encrypted") is True:
                    self._encrypted_repo_ids.add(rid)
                if rid == name_or_id:
                    return str(rid)

        # Collect matches by name
        matches = [r for r in repos if r.get("name") == name_or_id]

        # Cache unambiguous unique names to accelerate subsequent lookups
        name_counts = Counter(r.get("name", "") for r in repos if r.get("name"))
        for r in repos:
            rname = r.get("name", "")
            rid = r.get("id", "")
            if rname and rid and name_counts[rname] == 1:
                self._repos_cache[rname] = rid

        if not matches:
            # Reaching here means name_or_id is not cached (a hit at the top of
            # this method returns immediately), so there is no stale entry to
            # revalidate; the pop is defensive only.  The typo suggestion lives
            # here, at the one place the miss is detected, because every caller
            # -- RemoteHelper.__init__ included -- sees this message.  Building
            # it from the listing we already fetched avoids a second request.
            self._repos_cache.pop(name_or_id, None)
            names = [r.get("name") for r in repos if r.get("name")]
            shown = mask_library(name_or_id)          # ``user:password@files``, an address typed without its server
            suggestions = difflib.get_close_matches(name_or_id, names, n=3, cutoff=0.5)
            hint = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
            available = f" Available libraries: {', '.join(sorted(names))}." if names else ""
            # No close match usually means the library was never made: nothing
            # creates one on first push, and the listing alone does not say so.
            create = (
                "" if suggestions
                else " If it belongs to somebody else, ask them to share it with this account. "
                     "If it does not exist yet, create it in the Seafile web UI, or run "
                     "'git-remote-seafile doctor <seafile://url> --create-library'."
            )
            raise LibraryNotFoundError(
                f"Seafile library not found: '{shown}'.{hint}{available}{create}", says_how_to_create=bool(create)
            )

        if len(matches) == 1:
            rid = str(matches[0].get("id", ""))
            self._repos_cache[name_or_id] = rid
            return rid

        # Disambiguate duplicate library names: owned libraries take precedence over shared/group libraries.
        # In Seafile Web API v2.1, owned libraries report type "repo" (or "mine"), while shared
        # and group libraries report "srepo" or "grepo". When available, owner matching username
        # also identifies owned libraries.
        owned = [
            r for r in matches
            if r.get("type") in ("repo", "mine")
            or (getattr(self, "username", None) and r.get("owner") == getattr(self, "username", None))
        ]
        if len(owned) == 1:
            rid = str(owned[0].get("id", ""))
            sys.stderr.write(
                f"Warning: multiple Seafile libraries match '{name_or_id}'. "
                f"Selecting owned library {rid} over shared. "
                f"To avoid ambiguity, use the repository UUID: seafile://{rid}/...\n"
            )
            self._repos_cache[name_or_id] = rid
            return rid

        # Ambiguous tie: multiple owned libraries or multiple shared libraries with no owned library
        matching_ids = [r.get("id", "") for r in matches if r.get("id")]
        raise AmbiguousLibraryError(
            f"Multiple Seafile libraries match '{name_or_id}' ({', '.join(matching_ids)}). "
            f"Please specify the library UUID in the remote URL (seafile://<uuid>/...)."
        )

    def _ask_now(self, url: str) -> requests.Response:
        """A GET that a cache keyed on the URL cannot answer from before a write: a one-off ``_`` and ``Cache-Control: no-cache``.  Every listing and file read, because the git
        helper decides from them (who holds the lock, what a ref says); Seafile ignores the parameter.  Not a proof: a cache that ignores the nonce still answers."""
        return self.session.get(f"{url}&_={os.urandom(8).hex()}", timeout=self.timeout, headers={"Cache-Control": "no-cache"})

    def _said(self, text: object, *secrets: str) -> str:
        """A server's reply made safe to put in a message: one line, printable, short, no secrets.

        Replies went into messages whole: a proxy's HTML error page flooded the line, and a
        hostile or broken server could put terminal escape sequences (clear screen, set the
        title) on the person's terminal.  Whitespace is folded, any other control character
        becomes ``?``, the result is cut at 200 characters, and the account token and any
        string in *secrets* (a transfer link's path and query, which are bearer tokens) are
        replaced if the server echoed them back.
        """
        raw = text.decode("utf-8", "replace") if isinstance(text, (bytes, bytearray)) else str(text or "")
        for secret in (self.token, *secrets):
            if secret and len(secret) >= 8:
                raw = raw.replace(secret, "<removed>")
        clean = "".join(ch if ch.isprintable() else (" " if ch.isspace() else "?") for ch in raw)
        return " ".join(clean.split())[:200]

    @staticmethod
    def _body_sample(resp: requests.Response) -> bytes:
        """Up to 1 KiB of a response body, without reading a streamed one to its end."""
        try:
            if getattr(resp, "_content_consumed", False):
                return bytes(resp.content[:1024])
            return bytes(resp.raw.read(1024, decode_content=True))
        except Exception:
            return b""

    def _file_is_under_a_missing_folder(self, repo_id: str, clean_path: str, resp: requests.Response) -> bool:
        """True when a failed file read only means that the file's folder does not exist.

        Seafile Professional 13.0.29 answers a file read under a missing folder with 403 (one
        level missing) or a 500 page (two or more), where Community Edition answers 404
        (issue 6, measured on both; the owner and a shared user alike, under every
        sub-folder permission).  The first push to a new path reads ``HEAD`` and the ref
        files before any folder exists, so it stopped on the first of them.

        The 403 body is the same for "no permission" and "no folder", so the file read
        cannot say which.  The directory listing can: a missing folder lists as 404 for
        anyone, and a folder that exists lists as 200, or 403 to a person who may not see it.
        Only a clean 404 for the file's own folder counts.  Anything else -- another status
        on the file (a proxy's 502 says nothing about folders), a listing that fails, a
        file at the top of the library -- leaves the original error, so a real permission
        problem or a flaky server is never read as "no such file": a ref wrongly read as
        absent is a ref a push may overwrite.
        """
        if resp.status_code not in (403, 500):
            return False
        folder = clean_path.rpartition("/")[0]
        if not folder:
            return False
        try:
            return not self.dir_exists(repo_id, folder)
        except (SeafileAPIError, requests.RequestException):
            return False

    def _download_link_error(self, clean_path: str, resp: requests.Response) -> SeafileAPIError:
        """The error for a file read the server answered with something other than 200 or 404.

        The message carries what the server said, and for a 403 where the folder is known
        to exist (or is unknown) it names the permissions, because a bare ``HTTP 403``
        reads as a permission problem and the person needs to know where to look.
        """
        said = self._said(resp.text)
        message = f"Failed to get download link for {clean_path}: HTTP {resp.status_code}"
        if said:
            message += f" {said}"
        if resp.status_code == 403:
            message += (
                ". This account may not read here: check the permissions on the library and "
                "on this folder. If they allow it, run 'git-remote-seafile doctor <url>' and "
                "send its output to the issue tracker"
            )
        return SeafileAPIError(message, http_status=resp.status_code)

    def get_file_text(self, repo_id: str, file_path: str) -> str | None:
        """Download file and return as string, or None if not found.

        ``None`` means only that the download said so: for a state file whose
        absence decides something, use :func:`read_listed_text`.
        """
        data = self.get_file_bytes(repo_id, file_path, max_bytes=MAX_TEXT_FILE_BYTES)
        if data is None:
            return None
        return data.decode("utf-8", errors="replace").strip()

    def get_file_bytes(
        self, repo_id: str, file_path: str, max_bytes: int | None = None
    ) -> bytes | None:
        """Download file content, or None if 404.

        With ``max_bytes`` a body the server *declares* larger than that is
        refused before it is read: refs, HEAD and lock tickets are a few dozen
        bytes, and a planted 200 MiB one was otherwise buffered whole.
        """
        clean_path = "/" + file_path.strip("/")
        resp = self._ask_now(f"{self.server_url}/api2/repos/{repo_id}/file/?p={quote(clean_path, safe='/')}")
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            if self._file_is_under_a_missing_folder(repo_id, clean_path, resp):
                return None
            raise self._download_link_error(clean_path, resp)

        dl_url = resp.text.strip().strip('"')
        dl_url = self._adjust_url(dl_url)
        file_resp = self._xfer("get", dl_url, timeout=self.timeout, stream=max_bytes is not None,
                                 headers=_IDENTITY_ENCODING)
        try:
            if file_resp.status_code == 404:
                return None
            if file_resp.status_code != 200:
                said = self._said(self._body_sample(file_resp), *link_secrets(dl_url))
                raise SeafileAPIError(
                    f"Failed to download {clean_path}: HTTP {file_resp.status_code} "
                    f"(GET {self._error_origin(dl_url)})" + (f" {said}" if said else ""),
                    http_status=file_resp.status_code,
                )
            if max_bytes is not None:     # the streamed read counts bytes; a whole body is just decoded
                self._refuse_encoded_body(file_resp, clean_path, dl_url)
                try:
                    declared = int(file_resp.headers.get("Content-Length", ""))
                except (TypeError, ValueError):
                    declared = None
                if declared is not None and declared > max_bytes:
                    raise SeafileAPIError(
                        f"{clean_path} is {declared} bytes, more than the {max_bytes} this "
                        "file may hold; refusing to read it"
                    )
            if max_bytes is None:
                return file_resp.content
            # The declared length is the server's word.  A chunked body has
            # none, and a lying one is the server's to tell: bound what is
            # actually read, one byte past the cap being proof enough.
            body = bytearray()
            for chunk in self._stream_chunks(file_resp, dl_url, 65536):
                body.extend(chunk)
                if len(body) > max_bytes:
                    raise SeafileAPIError(
                        f"{clean_path} is larger than the {max_bytes} bytes this "
                        "file may hold; refusing to read it"
                    )
            if declared is not None and len(body) != declared:          # urllib3 before 2 hands over a body cut short without saying so (round 12, P1-12); every caller then hashed or sized it, but not every caller must
                raise SeafileAPIError(f"{clean_path}: the server declared {declared} bytes and {len(body)} arrived (the connection was cut): run the command again")
            return bytes(body)
        finally:
            if max_bytes is not None:
                try:
                    file_resp.close()
                except Exception:
                    pass

    def _refuse_encoded_body(self, resp: requests.Response, clean_path: str, url: str) -> None:
        """A transfer body that arrives compressed is refused, by name, not read as "truncated".

        ``Accept-Encoding: identity`` is sent, so this is a file host or proxy ignoring it.
        ``Content-Length`` would then be the encoded size while the cap and the byte count see
        decoded bytes: every complete download read as truncated, and a small body could expand
        past the cap before it was counted (review 9fe723f, fable-C1).
        """
        raw = resp.headers.get("Content-Encoding", "")
        encoding = raw.strip().lower() if isinstance(raw, str) else ""
        if encoding and encoding != "identity":
            raise SeafileAPIError(
                f"Failed to download {clean_path}: the file host answered with Content-Encoding: "
                f"{self._said(encoding)} although identity was asked for (GET "
                f"{self._error_origin(url)}); a proxy in front of it is compressing the body. "
                "Exempt the file host's /seafhttp path from compression."
            )

    def _stream_chunks(self, resp: requests.Response, url: str, chunk_size: int) -> Iterator[bytes]:
        """``resp.iter_content`` with a body that dies mid-stream raised as ``SeafileConnectionError``.

        ``Session.request`` wraps the call, but a streamed body is read afterwards, so a
        connection reset or a chunked body cut short raised a bare ``ChunkedEncodingError`` that
        ``except SeafileAPIError`` (``cmd_list``'s retry, the pack download) never saw
        (fable2-C1).  The text names the method and the link's origin, never its token.
        """
        try:
            got = 0
            with still.doing(lambda _seconds: f"receiving from the server, {got / 1048576:.1f} MiB of this file so far"):
                for chunk in resp.iter_content(chunk_size=chunk_size):
                    got += len(chunk)
                    yield chunk
        except SeafileConnectionError:
            raise
        except requests.RequestException as ex:
            raise SeafileConnectionError(
                f"{type(ex).__name__} during GET {self._error_origin(url)} (the body): "
                f"{_scrub_transfer_error(ex, url)}"
            ) from None

    def _landed_after_lost_answer(self, repo_id: str, parent: str, filename: str, expected_size: "int | None") -> bool:
        """After an upload that must not replace could have reached the server and its answer was lost or was a 5xx: did it land?

        ``True``: the name is there at the size sent, so the upload is done and sending it again would add a numbered copy.
        ``False``: nothing of that name is there, so sending it again is safe.  Anything else (the name there at another size, a numbered
        copy, a listing that fails) cannot be told apart from a file somebody else wrote, and raises: **"cannot tell" is never "absent"**
        (round 11, Opus O1: a resend after a lost answer left a numbered fence marker that failed ``doctor`` for good).
        """
        for entry in self.list_dir(repo_id, parent, fresh=True):          # one "not found" for a folder that is there must not send it again
            name = entry.get("name")
            if not isinstance(name, str):
                continue
            if name == filename:
                if expected_size is not None and entry.get("type") != "dir" and entry.get("size") == expected_size:
                    return True
                raise SeafileAPIError(
                    f"Failed to upload {filename} to {parent}: the answer was lost and the name now holds {entry.get('size')!r} bytes "
                    f"(sent {expected_size!r}): it cannot be told whether this upload or another wrote it, so it is not sent again"
                )
            if is_numbered_copy(filename, name):
                raise SeafileAPIError(
                    f"Failed to upload {filename} to {parent}: the answer was lost and the server holds {name!r}: the upload may have "
                    "landed twice; it is not sent again"
                )
        return False

    def _xfer(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        """One request to a transfer link, with its failures stripped of the link.

        The exception ``requests`` raises names the full request path, token
        included, and callers print exceptions.  ``from None`` also keeps the
        original out of an uncaught traceback.
        """
        # An upload is never re-sent to wherever a 3xx points: requests would POST the
        # whole pack, payload object or ref there, past ``force_file_host`` and the
        # scheme check every transfer link goes through (review 06cc623, gemini C1).
        if method != "get":
            kwargs.setdefault("allow_redirects", False)
        try:
            _refuse_write(self.session, method, url)          # a transfer link's session may not be ``self.session``: the same rule
            resp = getattr(self._transfer_session(url), method)(url, **kwargs)
        except requests.RequestException as ex:
            # A dropped connection is a SeafileConnectionError here as everywhere (AA27); the
            # transfer paths raised the base class and missed every handler of it
            # (gemini-4-hydrogen-G0.2).
            kind = (
                SeafileConnectionError
                if _connection_failed(ex)
                else SeafileAPIError
            )
            failure = kind(
                f"{type(ex).__name__} during {method.upper()} {self._error_origin(url)}: "
                f"{_scrub_transfer_error(ex, url)}"
            )
            failure.never_sent = _never_sent(ex)
            raise failure from None
        if method != "get" and 300 <= resp.status_code < 400:
            target = resp.headers.get("Location", "")
            raise SeafileAPIError(
                f"{method.upper()} {self._error_origin(url)} answered HTTP {resp.status_code}, "
                f"a redirect to {self._error_origin(target) if target else 'nowhere'}; an "
                "upload is not re-sent elsewhere. Check the server's SERVICE_URL / FILE_SERVER_ROOT",
                http_status=resp.status_code,
            )
        resp_typed: requests.Response = resp
        return resp_typed

    @staticmethod
    def _error_origin(url: str) -> str:
        """``scheme://netloc`` of a transfer URL, for error messages.

        The path of a download/upload link carries its own short-lived bearer
        token, so -- exactly as the upload error below already does -- only the
        origin is named: enough to see a wrong scheme or host, not enough to
        reuse the token that ended up in a CI log or a pasted issue.
        """
        try:
            origin = urlparse(url)
            return shown(f"{origin.scheme}://{origin.netloc}")
        except ValueError:
            return shown(url)

    def head_commit_id(self, repo_id: str) -> str:
        """The library's newest commit now: what :meth:`update_file` compares against."""
        resp = self._ask_now(f"{self.server_url}/api2/repos/{repo_id}/?")
        if resp.status_code != 200:
            raise SeafileAPIError(
                f"Failed to read the library's head commit: HTTP {resp.status_code} {self._said(resp.text)}"
                + _denied_hint(resp, "see"),
                http_status=resp.status_code,
            )
        data = self._json_body(resp, "the library information")
        head = data.get("head_commit_id") if isinstance(data, dict) else None
        if not isinstance(head, str) or not head:
            raise SeafileAPIError("The server's library information names no head commit")
        return head

    def update_file(self, repo_id: str, path: str, content: bytes, *, head: str, read_timeout: float) -> None:
        """Replace an existing file only if it still holds what it held at commit *head*.

        The one conditional write the server has (``update-api?head=``; measured on CE 13.0.29 with
        the C and the Go file server, and on Pro).  If the file changed since *head*, theirs stays at
        the name and ours is stored beside it as a conflict copy, **and the answer is 200 all the
        same**: the caller must read the file back.  A file deleted since *head* is created again.
        """
        clean_path = "/" + path.strip("/")
        parent, _, filename = clean_path.rpartition("/")
        resp = self.session.get(
            f"{self.server_url}/api2/repos/{repo_id}/update-link/?p={quote(parent or '/', safe='/')}",
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            raise RefusedWrite(          # nothing was sent
                f"Failed to get update link for {parent or '/'}: HTTP {resp.status_code} "
                f"{self._said(resp.text)}" + _denied_hint(resp, "write"),
                http_status=resp.status_code,
            )
        link = self._adjust_url(resp.text.strip().strip('"'))
        url = f"{link}{'&' if '?' in link else '?'}head={quote(head, safe='')}"
        attempt, throttled = 0, 0
        framing = UploadFraming()
        while attempt < 2:
            mp = framing.multipart(
                fields={"target_file": clean_path}, file_field="file", filename=filename,
                file_obj=io.BytesIO(content), file_size=len(content),
            )
            sent = self._xfer(
                "post", url, data=mp, headers={"Content-Type": mp.content_type, "Content-Length": str(len(mp))},
                timeout=self._upload_timeout(read_timeout),
            )
            if sent.status_code == 429 and throttled < 3:          # refused before acting: waited out, as ``upload_file`` does, and not counted as an attempt (round 12, P5-9)
                throttled += 1
                wait = self._retry_after_seconds(sent)
                _start_cooldown(wait)
                still.pause(min(max(wait, 0.0), RETRY_AFTER_CAP_SECONDS), still.SLOW_DOWN)
                continue
            attempt += 1
            if sent.status_code != 400:          # 400: nothing was written; framed differently once more
                break
        if sent.status_code != 200:
            refused = RefusedWrite if sent.status_code < 500 else SeafileAPIError          # 441: not there at *head*
            raise refused(
                f"Failed to update {clean_path}: HTTP {sent.status_code} (POST {self._error_origin(link)}) "
                f"{self._said(sent.text, *link_secrets(link))}",
                http_status=sent.status_code,
            )

    def upload_file(
        self,
        repo_id: str,
        parent_dir: str,
        filename: str,
        content: Any,
        progress_callback: Any = None,
        *,
        replace: bool,
        attempts: int | None = None,
        read_timeout: float | None = None,
    ) -> None:
        """Upload file content to a parent directory.

        ``attempts`` and ``read_timeout`` override the defaults (three attempts
        for a rewindable payload, ``UPLOAD_READ_TIMEOUT_SECONDS``): a caller
        writing a ref wants one attempt and a short wait, because a resend after
        a timeout may land after somebody else's write.

        ``content`` may be ``bytes``, an open binary file object, or a path.
        A file object or path is *streamed* to the server rather than read into
        memory first -- that is what makes the multi-gigabyte LFS objects the
        docs advertise possible, and because a file object supports seek/tell,
        ``requests`` still sends a Content-Length instead of chunked encoding.
        Passing ``bytes`` stays supported for small payloads (packfiles, refs).

        A bare ``str`` is *content* (encoded UTF-8), never a filename -- pass a
        ``pathlib.Path`` to upload a file from disk.  A path spelled as ``str``
        would otherwise be uploaded as a file whose body is its own name.
        """
        # Passed on only when set, so the default call keeps its old shape.
        options: dict[str, Any] = {}
        if attempts is not None:
            options["attempts"] = attempts
        if read_timeout is not None:
            options["read_timeout"] = read_timeout
        if isinstance(content, os.PathLike):
            with open(content, "rb") as fh:
                self._upload(
                    repo_id, parent_dir, filename, fh, replace, progress_callback, **options
                )
            return
        if isinstance(content, str):
            content = content.encode("utf-8")
        self._upload(
            repo_id, parent_dir, filename, content, replace, progress_callback, **options
        )

    def _upload(
        self,
        repo_id: str,
        parent_dir: str,
        filename: str,
        payload: Any,
        replace: bool,
        progress_callback: Any = None,
        *,
        attempts: int | None = None,
        read_timeout: float | None = None,
    ) -> None:
        clean_parent = ("/" + parent_dir.strip("/")).rstrip("/") or "/"
        self.mkdir_p(repo_id, clean_parent)

        # 1. Get upload link.  An upload token is reusable (read from the server's source), so a caller that sends
        # many small files into one folder (the blob store) asks for it once per folder and reuses it until it is
        # older than UPLOAD_LINK_MAX_AGE; a refused or failed upload asks again (*force*).
        link_cache: "dict[tuple[str, str], tuple[str, float]]" = self.__dict__.setdefault("_upload_links", {})

        def _get_upload_url(force: bool = False) -> str:
            key = (repo_id, clean_parent)
            if self.reuse_upload_links and not force:
                hit = link_cache.get(key)
                if hit is not None and time.monotonic() - hit[1] < UPLOAD_LINK_MAX_AGE:
                    return hit[0]
            link_url = f"{self.server_url}/api2/repos/{repo_id}/upload-link/?p={quote(clean_parent, safe='/')}"
            # A 429 is waited out beyond the session's own three retries: asking for a link changes nothing, and a burst of
            # uploads from several threads can be throttled for longer than those retries wait (Pro 13.0.29, 0.11.0 CI).
            resp = self._send_waiting_out_a_throttle(lambda: self.session.get(link_url, timeout=self.timeout))
            if resp.status_code != 200:
                no_link = SeafileAPIError(
                    f"Failed to get upload link for {clean_parent}: HTTP {resp.status_code} "
                    f"{self._said(resp.text)}" + _denied_hint(resp, "write"),
                    http_status=resp.status_code,
                )
                no_link.never_sent = True
                raise no_link
            fresh = self._adjust_url(resp.text.strip().strip('"'))
            if self.reuse_upload_links:
                link_cache[key] = (fresh, time.monotonic())
            return fresh

        upload_url = _get_upload_url()

        # 2. Post file.
        # If payload is a file object with .read and .seek, stream it via StreamingMultipartFile
        # so requests streams chunks directly without buffering the whole file in RAM.
        if hasattr(payload, "read") and hasattr(payload, "seek"):
            cur = payload.tell()
            payload.seek(0, 2)
            file_size = payload.tell() - cur
            payload.seek(cur)

            if file_size >= CHUNKED_UPLOAD_MIN_BYTES:
                self._upload_chunked(
                    repo_id, clean_parent, filename, payload, file_size, replace,
                    upload_url, progress_callback, refresh_url=lambda: _get_upload_url(True),
                )
                return

        is_rewindable = (hasattr(payload, "read") and hasattr(payload, "seek")) or isinstance(
            payload, (bytes, bytearray)
        )
        max_attempts = (
            attempts if attempts is not None
            else UPLOAD_CHUNK_ATTEMPTS if is_rewindable else 1
        )
        upload_timeout = self._upload_timeout(read_timeout)
        start_cur = payload.tell() if hasattr(payload, "tell") else 0
        expected_size: int | None = (
            file_size if (hasattr(payload, "read") and hasattr(payload, "seek"))
            else len(payload) if isinstance(payload, (bytes, bytearray)) else None
        )

        up_resp = None
        last_error = ""
        failure: "BaseException | None" = None          # what ended the last attempt, when it was an error and not an answer
        fresh_link_retry = 1
        framing = UploadFraming()
        wrong_last = False          # the last attempt was answered 200 with a stored size other than the one sent
        attempt = -1
        throttled = 0
        while attempt + 1 < max_attempts:          # a 429 gives one more turn (below), up to three times
            attempt += 1
            wrong_last = False
            failure = None
            if attempt:
                time.sleep(0.3 * attempt)
                try:
                    upload_url = _get_upload_url(True)
                except Exception as ex:
                    last_error, failure = f"Failed to refresh upload link: {ex}", ex
                    continue
            if hasattr(payload, "seek"):
                payload.seek(start_cur)
            begin_attempt = getattr(payload, "begin_attempt", None)
            if begin_attempt is not None and hasattr(payload, "read") and hasattr(payload, "seek"):
                begin_attempt(start_cur, file_size)     # one digest per attempt, as for a chunk (RESUME.md D1 step 2)
            else:
                begin_attempt = None

            try:
                if hasattr(payload, "read") and hasattr(payload, "seek"):
                    mp = framing.multipart(
                        fields={"parent_dir": clean_parent, "replace": "1" if replace else "0"},
                        file_field="file",
                        filename=filename,
                        file_obj=payload,
                        file_size=file_size,
                        progress_callback=progress_callback,
                    )
                    headers = {
                        "Content-Type": mp.content_type,
                        "Content-Length": str(len(mp)),
                    }
                    up_resp = self._xfer(
                        "post", _with_ret_json(upload_url), data=mp, headers=headers, timeout=upload_timeout
                    )
                elif isinstance(payload, (bytes, bytearray)):          # also without a progress callback: one framing, one length rule
                    bio = io.BytesIO(payload)
                    mp = framing.multipart(
                        fields={"parent_dir": clean_parent, "replace": "1" if replace else "0"},
                        file_field="file",
                        filename=filename,
                        file_obj=bio,
                        file_size=len(payload),
                        progress_callback=progress_callback,
                    )
                    headers = {
                        "Content-Type": mp.content_type,
                        "Content-Length": str(len(mp)),
                    }
                    up_resp = self._xfer(
                        "post", _with_ret_json(upload_url), data=mp, headers=headers, timeout=upload_timeout
                    )
                else:
                    files = {"file": (filename, payload)}
                    data = {"parent_dir": clean_parent, "replace": "1" if replace else "0"}
                    up_resp = self._xfer(
                        "post", _with_ret_json(upload_url), files=files, data=data, timeout=upload_timeout
                    )
                    if progress_callback:
                        try:
                            payload_len = len(payload) if hasattr(payload, "__len__") else 0
                            progress_callback(payload_len, payload_len)
                        except TransferAborted:
                            raise
                        except Exception:
                            pass
            except (WriteRefused, RefusedWrite):
                raise          # nothing was sent, and asking again cannot change it
            except SeafileAPIError as ex:
                last_error, failure = str(ex), ex
                if not replace and not ex.never_sent and self._landed_after_lost_answer(repo_id, clean_parent, filename, expected_size):
                    if begin_attempt is not None:
                        payload.accept()
                    return          # the request reached the server and only its answer was lost
                continue

            if up_resp is not None:
                if up_resp.status_code in (200, 201):
                    if not self._says_what_it_stored(up_resp):
                        last_error = f"HTTP {up_resp.status_code}, but the reply names no stored file (a proxy or a sign-in page may have answered)"
                        up_resp = None
                        if not replace:
                            break          # it may have landed: sending it again would add a numbered copy
                        continue
                    wrong = self._wrong_stored_size(up_resp, expected_size)
                    if wrong is not None:
                        # The server's upload parser can store a body one byte longer than it was sent, and answer 200
                        # (measured on CE 13.0, same bug as the 400 in StreamingMultipartFile: it depends on where the
                        # network ends a read); its reply names the size it stored, so a wrong one is caught here and
                        # the retry is framed differently.
                        _landed, got = wrong          # never deleted: a reply does not prove which file is ours
                        wrong_last = True
                        last_error = f"the server stored {got} bytes of {filename}, not {expected_size}"
                        up_resp = None
                        if not replace:
                            break          # sending it again would only add a numbered copy
                        continue
                    if begin_attempt is not None:
                        payload.accept()    # every attempt that read the whole file must have read the same bytes
                    return
                last_error = (
                    f"HTTP {up_resp.status_code} "
                    f"(POST {self._error_origin(upload_url)}) "
                    f"{self._said(up_resp.text, *link_secrets(upload_url))}"
                )
                if up_resp.status_code == 403 and fresh_link_retry and attempt + 1 < max_attempts:
                    # A refused upload is tried once more on a new link: a reused link may have expired (a 403 for a
                    # small body; a large one hangs instead).  A 400 is retried below, framed with a longer boundary.
                    fresh_link_retry -= 1
                    continue
                if up_resp.status_code == 400 and attempt + 1 < max_attempts:
                    continue          # the next attempt is framed with a different length (see StreamingMultipartFile)
                if up_resp.status_code == 429 and throttled < 3:
                    # A 429 refuses before acting, so sending again is safe whatever *replace* says; the sibling requests wait it out, and an upload that did not (round 12, P1-6) failed
                    # at once and, for a log entry, was then called "may or may not have been made".
                    throttled += 1
                    max_attempts += 1
                    wait = self._retry_after_seconds(up_resp)
                    _start_cooldown(wait)
                    still.pause(min(max(wait, 0.0), RETRY_AFTER_CAP_SECONDS), still.SLOW_DOWN)
                    up_resp = None
                    continue
                if up_resp.status_code < 500:
                    break
                if not replace and self._landed_after_lost_answer(repo_id, clean_parent, filename, expected_size):
                    if begin_attempt is not None:
                        payload.accept()
                    return          # a gateway answered 5xx for a write the server had applied

        if up_resp is None or up_resp.status_code not in (200, 201):
            if up_resp is not None:
                # Name the endpoint that was actually hit.  A wrong scheme or host
                # here is the difference between a working push and an opaque
                # "HTTP 400", and the origin is enough to see it -- the path is
                # deliberately omitted because it carries the upload token.
                raise SeafileAPIError(
                    f"Failed to upload {filename} to {clean_parent}: "
                    f"HTTP {up_resp.status_code} "
                    f"(POST {self._error_origin(upload_url)}) "
                    f"{self._said(up_resp.text, *link_secrets(upload_url))}{full_hint(up_resp.status_code)}",
                    http_status=up_resp.status_code,
                )
            if wrong_last:
                # Not a transport failure: the server answered 200 and holds other bytes under the name.  A caller that
                # uploaded straight onto a final name must remove it; one that chose a temporary name starts again.
                raise UploadCorruptedError(
                    f"Failed to upload {filename} to {clean_parent}: {last_error} "
                    f"(POST {self._error_origin(upload_url)})"
                )
            raise _upload_error(failure)(
                f"Failed to upload {filename} to {clean_parent}: {last_error} "
                f"(POST {self._error_origin(upload_url)})",
                http_status=status_of(failure),
            )

    @staticmethod
    def _says_what_it_stored(resp: Any) -> bool:
        """Whether an upload reply (``ret-json=1``) is the server's list of what it stored; a 200 alone proves nothing."""
        try:
            entries = resp.json()
        except ValueError:          # not JSON
            return False
        return isinstance(entries, list) and any(isinstance(entry, dict) and isinstance(entry.get("size"), int) for entry in entries)

    @staticmethod
    def _wrong_stored_size(resp: Any, expected: "int | None") -> "tuple[str, int] | None":
        """``(landed name, stored size)`` when the upload reply (``ret-json=1``) names a size other than *expected*."""
        if expected is None:
            return None
        try:
            entries = resp.json()
        except Exception:
            return None
        if not isinstance(entries, list):
            return None
        for entry in entries:
            if isinstance(entry, dict):
                size = entry.get("size")
                if isinstance(size, int) and not isinstance(size, bool) and size != expected:
                    return str(entry.get("name", "")), size
        return None

    def _upload_timeout(self, read_timeout: float | None = None) -> tuple[float, float]:
        """``(connect, read)`` for an upload request; see the module constant.

        An explicit *read_timeout* is taken as given (a ref write is meant to be
        shorter than the 30 s request timeout, not floored to it).
        """
        if read_timeout is not None:
            return (self.timeout, read_timeout)
        return (self.timeout, max(self.timeout, UPLOAD_READ_TIMEOUT_SECONDS))

    def _upload_chunked(
        self,
        repo_id: str,
        parent_dir: str,
        filename: str,
        fh: Any,
        file_size: int,
        replace: bool,
        upload_url: str,
        progress_callback: Any = None,
        refresh_url: "Callable[[], str] | None" = None,
    ) -> None:
        """Upload *fh* as ``Content-Range`` chunks and prove the result is whole.

        An upload link **expires an hour after it was issued, mid-upload included** (the server looks the token up on
        every chunk and never extends it; read from its source and measured on CE 13.0).  An expired link answers
        ``403 Access token not found`` to a small body, but a large one is **not read and the request hangs** until
        the transfer times out.  The partial is kept by path, not by token, so a fresh link continues it.  With
        *refresh_url* the client replaces a link older than ``UPLOAD_LINK_MAX_AGE`` before sending the next chunk, and
        after a chunk failed by timeout, reset or ``403``, before sending it again.
        The probe has said a chunk is not held before it is sent again.

        The server assembles the chunks under *filename* and the file appears
        when the last one lands.  A server (or proxy) that ignores
        ``Content-Range`` would instead *replace* the file with each chunk in
        turn, ending with only the last piece -- so the size is checked against
        the listing before this returns True, and a mismatch is an error rather
        than a quietly truncated pack.
        """
        start0 = fh.tell()
        url = upload_url + ("&" if "?" in upload_url else "?") + "ret-json=1"
        session = self._transfer_session(upload_url)
        safe_name = _sanitize_header_param(filename)
        offset = 0
        refreshes = 0
        slowest_chunk_rate: "float | None" = None          # bytes a second of the slowest chunk the server answered: its own speed
        issued = time.monotonic()

        def renew() -> None:
            nonlocal upload_url, url, session, issued
            try:
                fresh = refresh_url() if refresh_url is not None else upload_url
            except SeafileAPIError:
                return          # no new link now: the old one is tried again, and the attempt budget decides
            upload_url = fresh
            url = upload_url + ("&" if "?" in upload_url else "?") + "ret-json=1"
            session = self._transfer_session(upload_url)
            issued = time.monotonic()

        while offset < file_size:
            length = min(UPLOAD_CHUNK_BYTES, file_size - offset)
            last_error, answered = "", None
            failure: "BaseException | None" = None
            if refresh_url is not None and time.monotonic() - issued > UPLOAD_LINK_MAX_AGE:
                renew()
            framing = UploadFraming()
            attempts, _attempt, throttled = UPLOAD_CHUNK_ATTEMPTS, -1, 0
            while _attempt + 1 < attempts:
                _attempt += 1
                fh.seek(start0 + offset)
                begin_attempt = getattr(fh, "begin_attempt", None)
                if begin_attempt is not None:
                    begin_attempt(start0 + offset, length)    # one digest per attempt (RESUME.md D1 step 2)

                def chunk_progress(done: int, total: int, _base: int = offset) -> None:
                    if progress_callback is not None:
                        try:
                            progress_callback(_base + done, file_size)
                        except TransferAborted:
                            raise
                        except Exception:
                            pass

                mp = framing.multipart(
                    fields={"parent_dir": parent_dir, "replace": "1" if replace else "0"},
                    file_field="file",
                    filename=filename,
                    file_obj=fh,
                    file_size=length,
                    progress_callback=chunk_progress,
                )
                headers = {
                    "Content-Type": mp.content_type,
                    "Content-Length": str(len(mp)),
                    "Content-Range": f"bytes {offset}-{offset + length - 1}/{file_size}",
                    "Content-Disposition": f'attachment; filename="{safe_name}"',
                }
                resp, failure = None, None
                posted_at = time.monotonic()
                try:
                    # No redirect is followed: a chunk is not re-sent where a 3xx points (as in _xfer), and
                    # the 3xx falls to the status check below as the failure it is (review dfd2269,
                    # gemini-4-hydrogen-2-C3).
                    resp = session.post(
                        url, data=mp, headers=headers, timeout=self._upload_timeout(),
                        allow_redirects=False,
                    )
                except requests.RequestException as ex:
                    last_error, failure = f"{type(ex).__name__}: {_scrub_transfer_error(ex, upload_url)}", ex
                answered = None if resp is None else resp.status_code
                if resp is not None:
                    if resp.status_code == 200:
                        last_error = ""
                        if offset + length < file_size:          # the last reply includes the assembly: not a measure of the chunks
                            rate = length / max(time.monotonic() - posted_at, 0.001)
                            slowest_chunk_rate = rate if slowest_chunk_rate is None else min(slowest_chunk_rate, rate)
                        if begin_attempt is not None:
                            fh.accept()
                        if offset + length < file_size:
                            # A chunk's reply carries no size, and the server can store a chunk one byte too long and still
                            # answer 200: ask how much it holds now (one request per chunk) and stop at once, not at the end.
                            held = self.uploaded_bytes(repo_id, parent_dir, filename)
                            if held is not None and held > offset + length:
                                raise UploadCorruptedError(
                                    f"Failed to upload {filename} to {parent_dir}: after the chunk ending at byte "
                                    f"{offset + length} of {file_size} the server holds {held} bytes (it stored the chunk "
                                    f"one byte too long); the upload must start again under a new name "
                                    f"(POST {self._error_origin(upload_url)})"
                                )
                        break
                    last_error = f"HTTP {resp.status_code} {self._said(resp.text, *link_secrets(upload_url))}"
                    if resp.status_code == 429 and throttled < 3:
                        # A 429 refuses before acting: the chunk is sent again after the wait, as ``_upload`` does, and the turn does not count against the attempts (round 12, P5-9)
                        throttled += 1
                        attempts += 1
                        wait = self._retry_after_seconds(resp)
                        _start_cooldown(wait)
                        still.pause(min(max(wait, 0.0), RETRY_AFTER_CAP_SECONDS), still.SLOW_DOWN)
                        continue
                # The chunk failed or went unanswered, and the server may hold it all the same: a resend of a
                # chunk it holds answers 400 (measured on CE 13.0.29, RESUME.md section 1).  Ask before any
                # resend, and act on the answer, never on a guess.
                offset_refused = resp is not None and resp.status_code == 400 and "offset" in (resp.text or "").lower()
                verdict = self._chunk_verdict(repo_id, parent_dir, filename, offset, length, file_size,
                                              offset_refused=offset_refused, observed_bytes_per_second=slowest_chunk_rate)
                if verdict == "stored":
                    last_error = ""
                    if begin_attempt is not None:
                        fh.accept()
                    break
                if verdict == "corrupt":
                    raise UploadCorruptedError(
                        f"Failed to upload {filename} to {parent_dir}: the server holds more than the chunk ending at byte "
                        f"{offset + length} of {file_size} (it stored the chunk one byte too long); the upload must start again "
                        f"under a new name (POST {self._error_origin(upload_url)})"
                    )
                if verdict == "unknown":
                    raise _upload_error(failure)(
                        f"Failed to upload {filename} to {parent_dir}: chunk bytes "
                        f"{offset}-{offset + length - 1} of {file_size}: {last_error}; and the server could not say "
                        "whether it holds the chunk, so it was not sent again (the half-sent temporary is left "
                        f"for the collector) (POST {self._error_origin(upload_url)})",
                        http_status=answered,
                    )
                if (refresh_url is not None and verdict == "absent" and refreshes < UPLOAD_LINK_REFRESHES
                        and (resp is None or resp.status_code == 403)):
                    refreshes += 1
                    renew()          # the link expired (a large body to one is not read: a timeout, or a 403)
                    continue
                if resp is not None and resp.status_code == 400 and verdict == "absent" and _attempt + 1 < attempts:
                    continue          # refused and nothing stored (the body-length case): framed with a longer boundary
                if resp is not None and resp.status_code < 500:
                    break
            if last_error:
                raise _upload_error(failure)(
                    f"Failed to upload {filename} to {parent_dir}: chunk bytes "
                    f"{offset}-{offset + length - 1} of {file_size}: {last_error} "
                    f"(POST {self._error_origin(upload_url)}){full_hint(answered)}",
                    http_status=answered,
                )
            offset += length

        entries = self.list_dir(repo_id, parent_dir)
        landed = next((e for e in entries if e.get("name") == filename), None)
        got = landed.get("size") if landed else None
        if isinstance(got, int) and got > file_size:
            raise UploadCorruptedError(
                f"Chunked upload of {filename} to {parent_dir} finished but the server holds {got} bytes instead of "
                f"{file_size} (a chunk was stored one byte too long); the upload must start again under a new name."
            )
        if got != file_size:
            raise SeafileAPIError(
                f"Chunked upload of {filename} to {parent_dir} finished but the server holds "
                f"{got} bytes instead of {file_size}; the server may not support Content-Range."
            )

    def _chunk_verdict(
        self, repo_id: str, parent_dir: str, filename: str, offset: int, length: int, total: int,
        offset_refused: bool = False, observed_bytes_per_second: "float | None" = None,
    ) -> str:
        """After a chunk failed or went unanswered: ``stored``, ``absent``, ``corrupt`` or ``unknown`` (RESUME.md D1 step 2).

        The answers are measured (CE 13.0.29): in the middle of an upload the count advances by exactly the chunk
        when it was stored; after the **last** chunk it is 0 and the file is already listed at the total, or the
        total while the server assembles and the name is not yet listed.  A probe that cannot answer after one
        retry is ``unknown`` -- not "short" -- and the caller does not resend.  ``corrupt`` is a count above what was
        sent (the server stored a chunk one byte too long); so is a count that is neither the chunk's offset nor its end
        after the server refused the offset (*offset_refused*): the bytes it holds are not the ones sent, and waiting
        does not change that.
        """
        end = offset + length
        last = end >= total
        # After the last chunk the server assembles the file.  How long that takes depends on its disk (measured only on a fast
        # local one: 1.5 to 2.3 s per GiB), so no rate is guessed: while the server says it holds **exactly the total** and the
        # name is not listed yet, it is still putting the file together and the wait goes on, up to ASSEMBLY_WAIT_SECONDS.  When it
        # holds **nothing** and the name is not listed there is nothing to wait for, so a few rounds settle it (a failed 50 GiB
        # upload is not left waiting for minutes).  The verdict is ``unknown`` either way, never a guess that makes the caller resend.
        limit = 6
        idle = 0
        tries = 0
        while tries < limit:
            held = self.uploaded_bytes(repo_id, parent_dir, filename)
            if held is None:
                held = self.uploaded_bytes(repo_id, parent_dir, filename)      # one retry
                if held is None:
                    return "unknown"
            if last and held in (0, total):
                # 0 is also what a completed upload answers: only the listing tells the two apart
                listed = next((e for e in self.list_dir(repo_id, parent_dir)
                               if isinstance(e, dict) and e.get("name") == filename), None)
                if listed is not None and listed.get("size") == total:
                    return "stored"
                size = listed.get("size") if listed is not None else None
                if isinstance(size, int) and not isinstance(size, bool) and size > total:
                    return "corrupt"          # the last chunk was stored one byte too long
                if held == total:
                    limit = max(limit, int(min(assembly_wait_seconds(total, observed_bytes_per_second), self.assembly_wait_cap or float("inf")) / 5))   # all of it is there, being put together
                else:
                    idle += 1
                    if idle >= 4:
                        return "unknown"          # it holds nothing and lists nothing: more waiting changes nothing
            if (not last and held > end) or (last and held > total):
                return "corrupt"          # more than was sent: the server stored a chunk one byte too long
            if held == offset:
                return "absent"
            if not last and held == end:
                return "stored"
            if offset_refused and not last and held != offset and held != end:
                return "corrupt"          # the server refused our offset and holds neither it nor the chunk's end
            still.pause(min(0.5 * (tries + 1), 5.0), "asking the server what it holds of the upload")        # in flight or assembling: wait and ask again
            tries += 1
        return "unknown"

    def download_file_to(
        self,
        repo_id: str,
        file_path: str,
        dest: Any,
        progress_callback: Any = None,
        max_bytes: int | None = None,
        resume_from: int = 0,
        hasher: Any = None,
    ) -> bool:
        """Stream a remote file to *dest* without holding it in memory.

        Returns False when the object does not exist.  ``get_file_bytes`` stays
        for small payloads (packfiles, refs); this is the path for LFS objects,
        where the whole point is that they may not fit in RAM.  Without
        ``stream=True`` `requests` reads the entire body into memory before the
        first chunk is written, which is the bug this exists to avoid.

        A body shorter than the declared ``Content-Length`` is a failure, not a
        small file, and raises rather than returning True -- a truncated object
        written into the LFS store is indistinguishable from a complete one
        afterwards.  Any other mid-stream failure leaves a partial file at
        *dest*: the method does not unlink it, because *dest* may be a
        caller-managed path.  Callers must therefore treat *dest* as untrusted
        after an exception -- every current caller stages into a temp/scratch
        location and verifies the byte count before use.

        ``max_bytes`` is for a caller that already knows how big the object must
        be (a restore from a manifest): the stream is cut off the moment it goes
        past that, so a hostile manifest that declares a small size for a huge
        object cannot fill the disk before the size is compared.

        ``resume_from`` continues a partial *dest* of exactly that many bytes
        (RESUME.md D2): a ``Range: bytes=N-`` request whose answer must be ``206``
        with a ``Content-Range`` of ``N-<size-1>/<size>``.  A server that ignores
        the header (``200``) or answers another range makes the download start
        again from byte 0, never a guess.  The partial is proved only by the
        caller's own hash at the end.  No ``Range`` is sent for 0, and none when
        the partial is already as large as the declared object (``max_bytes``):
        that answers ``416`` for a complete object, which would throw the file
        away, so the call returns at once and the caller's hash decides.  The
        declared size bounds the whole object, as ``resume_from + transferred``.

        ``hasher`` (anything with ``update(bytes)``) is fed every byte as it arrives, so a caller that wants only the
        digest can pass ``os.devnull`` as *dest* and need no scratch space.  It sees the whole body or nothing it can
        trust: with ``resume_from`` it would miss the partial's bytes, so that combination is refused.
        """
        if hasher is not None and resume_from:
            raise ValueError("hasher cannot be combined with resume_from: it would not see the bytes already held")
        clean_path = "/" + file_path.strip("/")
        dest_path = Path(dest)
        resume = max(0, int(resume_from or 0))
        if resume:
            try:
                held = dest_path.stat().st_size
            except OSError:
                held = -1
            if held != resume or (max_bytes is not None and resume > max_bytes):
                resume = 0   # the partial is not what the caller says: start again, never guess
            elif max_bytes is not None and resume == max_bytes:
                return True  # complete already: the caller's hash decides, no request
        url = f"{self.server_url}/api2/repos/{repo_id}/file/?p={quote(clean_path, safe='/')}"
        resp = self.session.get(url, timeout=self.timeout)
        if resp.status_code == 404:
            return False
        if resp.status_code != 200:
            if self._file_is_under_a_missing_folder(repo_id, clean_path, resp):
                return False
            raise self._download_link_error(clean_path, resp)

        dl_url = self._adjust_url(resp.text.strip().strip('"'))
        headers = dict(_IDENTITY_ENCODING)
        if resume:
            headers["Range"] = f"bytes={resume}-"
        file_resp = self._xfer("get", dl_url, timeout=self.timeout, stream=True, headers=headers)
        try:
            if file_resp.status_code == 404:
                return False
            append = False
            expected_total = 0
            if resume and file_resp.status_code == 206:
                said_range = str(file_resp.headers.get("Content-Range", "")).strip()
                match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", said_range, re.IGNORECASE)   # RFC 9110: the unit is case-insensitive
                body_says = file_resp.headers.get("Content-Length")
                if match and int(match.group(1)) == resume and int(match.group(2)) == int(match.group(3)) - 1 >= resume and (
                    body_says is None or str(body_says).strip() == str(int(match.group(3)) - resume)
                ):
                    append = True
                    expected_total = int(match.group(3))
                else:
                    file_resp.close()   # another range than the one asked for: never appended
                    return self.download_file_to(repo_id, file_path, dest, progress_callback, max_bytes, 0, hasher=hasher)
            elif resume and file_resp.status_code == 416:
                file_resp.close()
                return self.download_file_to(repo_id, file_path, dest, progress_callback, max_bytes, 0, hasher=hasher)
            elif file_resp.status_code != 200:
                said = self._said(self._body_sample(file_resp), *link_secrets(dl_url))
                raise SeafileAPIError(
                    f"Failed to download {clean_path}: HTTP {file_resp.status_code} "
                    f"(GET {self._error_origin(dl_url)})" + (f" {said}" if said else ""),
                    http_status=file_resp.status_code,
                )

            self._refuse_encoded_body(file_resp, clean_path, dl_url)
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            total_size = expected_total
            if not append and "Content-Length" in file_resp.headers:
                try:
                    total_size = int(file_resp.headers["Content-Length"])
                except Exception:
                    total_size = 0
            if max_bytes is not None and total_size > max_bytes:
                raise WrongSizeError(
                    f"{clean_path} is {total_size} bytes on the server, more than the "
                    f"{max_bytes} expected; not downloading it"
                )
            transferred = resume if append else 0
            if append:
                try:
                    unchanged = dest_path.stat().st_size == resume   # the partial moved under us while the request ran
                except OSError:
                    unchanged = False
                if not unchanged:
                    file_resp.close()
                    return self.download_file_to(repo_id, file_path, dest, progress_callback, max_bytes, 0, hasher=hasher)
            # The declared size bounds the stream; when the caller gave none, the server's own total does.
            cap = max_bytes if max_bytes is not None else (expected_total if append else None)
            with open(dest_path, "ab" if append else "wb") as fh:
                for chunk in self._stream_chunks(file_resp, dl_url, 1024 * 1024):
                    if chunk:
                        if cap is not None and transferred + len(chunk) > cap:
                            raise WrongSizeError(
                                f"{clean_path} is larger than the {cap} bytes expected; "
                                "download stopped"
                            )
                        fh.write(chunk)
                        if hasher is not None:
                            hasher.update(chunk)
                        transferred += len(chunk)
                        if progress_callback:
                            try:
                                progress_callback(transferred, total_size or transferred)
                            except Exception:
                                pass
            # A short body is a *failed* download, not a small one.  The server
            # declares the length up front, so a stream that ends early is a
            # truncated transfer -- a dropped connection, a proxy that cut the
            # response -- and returning True would hand the caller a partial
            # object with nothing to notice it by.  The LFS path is why this
            # matters: a truncated object is written straight into the store.
            # Checked only when the server declared a length (a chunked response
            # has none, and there is then nothing to compare against).
            if total_size and transferred != total_size:
                raise WrongSizeError(
                    f"Truncated download of {clean_path}: got {transferred} of "
                    f"{total_size} bytes"
                )
            return True
        finally:
            file_resp.close()


# -- state files: "listed" decides, not a download ------------------------------------
#
# Functions rather than methods so that any object with ``list_dir`` and
# ``get_file_text``/``get_file_bytes`` -- the tests' fakes included -- answers the same.


def is_group_owner(owner: str) -> bool:
    """True for the owner a Seafile Professional group (department) library reports.

    Such a library has no owning account: its owner reads as ``<id>@seafile_group``
    (reviewers report ``$group:...`` as well; both are taken, and the container
    measurement is ROADMAP B13).  Asking for "the owner" there names nobody.
    """
    return owner.endswith("@seafile_group") or owner.startswith("$group")


def owner_advice(risk: str) -> str:
    """What to do about *risk*."""
    if "owned by a group" in risk:
        return ("a library owned by a group has no owner account, so nothing can be deleted from it safely; "
                "move the repository to a library of your own")
    return "run it as the library's owner"


def is_listed_file(client: SeafileClient, repo_id: str, file_path: str) -> bool:
    """True when *file_path*'s folder lists it as a file (a missing folder lists as empty).

    The listing is asked twice before giving up, and one that fails both times
    raises: "could not tell" is the caller's to decide, never "not there".
    """
    parent, _, leaf = ("/" + file_path.strip("/")).rpartition("/")
    try:
        entries = client.list_dir(repo_id, parent or "/")
    except Exception:
        entries = client.list_dir(repo_id, parent or "/")
    return any(
        isinstance(entry, dict) and entry.get("name") == leaf and entry.get("type") == "file"
        for entry in entries
    )


def _unreadable(file_path: str, got: object) -> ListedButUnreadableError:
    how = "the download answered not found" if got is None else "an empty body"
    return ListedButUnreadableError(f"{file_path} is listed but its content could not be read ({how})")


def read_listed_text(client: SeafileClient, repo_id: str, file_path: str) -> str | None:
    """A state file's text, stripped; ``None`` only when its folder does not list it.

    The tool's state files (refs, ``HEAD``, lock tickets, the payload markers) are
    never empty.  A download that comes back absent or empty while the folder still
    lists the file -- the file host answering 404 for one file after the API gave a
    link, or an empty body -- raises :class:`ListedButUnreadableError`: reading it as
    "not there" overwrote a branch (review 4f1cdd4) and erased the payload's
    history-rewrite fence (review 06cc623).
    """
    text = client.get_file_text(repo_id, file_path)
    if text:
        return text
    if is_listed_file(client, repo_id, file_path):
        raise _unreadable(file_path, text)
    return None


def read_listed_bytes(
    client: SeafileClient, repo_id: str, file_path: str, max_bytes: int | None = None
) -> bytes | None:
    """:func:`read_listed_text` for a file read as bytes (the payload's mark list)."""
    data = client.get_file_bytes(repo_id, file_path, max_bytes=max_bytes)
    if data and data.strip():
        return data
    if is_listed_file(client, repo_id, file_path):
        raise _unreadable(file_path, data)
    return None
