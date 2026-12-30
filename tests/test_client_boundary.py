"""R2, the error boundary (RESTRUCTURE_0.12.md): whatever the network or the server does, a ``SeafileClient`` call returns or raises the client's own errors.

Every public method is in the table (a new one fails ``test_every_public_method_is_in_the_table``), and every one meets every fault through the real ``requests`` sessions: only the
transport adapter is replaced."""
from __future__ import annotations

import io
import inspect
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests
from requests.adapters import BaseAdapter

from git_remote_seafile import client as C

SERVER = "http://seafile.invalid"
OURS = (C.SeafileAPIError, C.SeafileAuthError, C.UploadSourceChangedError, C.TransferAborted)


class _Raw(io.BytesIO):
    """A body for a ``Response``; with *broken* it dies part way, as a cut connection does."""

    def __init__(self, body: bytes, broken: bool) -> None:
        super().__init__(body)
        self.broken = broken

    def stream(self, amt=65536, decode_content=None):
        if self.broken:
            from urllib3.exceptions import ProtocolError
            raise ProtocolError("Connection broken: connection reset")
        while chunk := self.read(amt):
            yield chunk

    def release_conn(self) -> None:
        pass


def _answer(status: int, body: bytes, broken: bool = False):
    def send(request, **_kwargs):
        resp = requests.Response()
        resp.status_code, resp.request, resp.url = status, request, request.url
        resp.raw = _Raw(body, broken)
        resp.headers["Content-Length"] = str(len(body))
        if status == 429:
            resp.headers["Retry-After"] = "0"
        if not _kwargs.get("stream"):
            _ = resp.content                                   # read now, as requests does: a cut body raises here
        return resp
    return send


def _raise(exc_type):
    def send(request, **_kwargs):
        raise exc_type(f"no answer from {request.url}", request=request)
    return send


FAULTS = {
    "connection refused": _raise(requests.ConnectionError),
    "timeout": _raise(requests.ReadTimeout),
    "a broken redirect loop": _raise(requests.TooManyRedirects),
    "429": _answer(429, b'{"detail": "throttled"}'),
    "500 html": _answer(500, b"<html>oops</html>"),
    "200 not json": _answer(200, b"<html>a proxy's page</html>"),
    "200 wrong shape": _answer(200, b"[1, 2]"),
    "200 a link elsewhere": _answer(200, b'"http://seafile.invalid/seafhttp/x/abc"'),
    "cut body": _answer(200, b'{"a": "' + b"x" * 200, broken=True),
}

NOT_REACHED = object()


def _after_a_link(then):
    """A call of two requests (ask for a link, use it) meets the fault on the second."""
    def make():
        seen: "list[int]" = []
        first = _answer(200, b'"http://seafile.invalid/seafhttp/files/x/f"')

        def send(request, **kwargs):
            seen.append(1)
            return (first if len(seen) == 1 else then)(request, **kwargs)
        send.reached = lambda: len(seen) > 1
        return send
    return make


def faults(names=None):
    """``(name, a fresh transport)`` for each fault, at the first request and again at the second."""
    for name, send in FAULTS.items():
        if names is None or name in names:
            yield name, send
            yield f"{name}, after a link", _after_a_link(send)()


REPO = "11111111-1111-1111-1111-111111111111"

#: method -> the arguments to call it with.  ``None``: it makes no request.
CALLS = {
    "close": None, "refuse_writes": None, "force_file_host": None, "wait_out_throttles": None, "server_time_measured": None, "evict_known_dir": None,
    "get_server_time": lambda c: c.get_server_time(),
    "hidden_history_risk": lambda c: c.hidden_history_risk(REPO, "history"),
    "get_repo_id": lambda c: c.get_repo_id("lib"),
    "list_dir": lambda c: c.list_dir(REPO, "/a"),
    "list_dir_checked": lambda c: c.list_dir_checked(REPO, "/a"),
    "list_dir_listing": lambda c: c.list_dir_listing(REPO, "/a"),
    "dir_exists": lambda c: c.dir_exists(REPO, "/a"),
    "mkdir_many": lambda c: c.mkdir_many(REPO, "/a", ["b", "c"]),
    "mkdir_p": lambda c: c.mkdir_p(REPO, "/a/b"),
    "rename_dir": lambda c: c.rename_dir(REPO, "/a/b", "c"),
    "get_file_text": lambda c: c.get_file_text(REPO, "/a/f"),
    "get_file_bytes": lambda c: c.get_file_bytes(REPO, "/a/f", max_bytes=1000),
    "upload_file": lambda c: c.upload_file(REPO, "/a", "f", b"data", replace=False),
    "download_file_to": lambda c: c.download_file_to(REPO, "/a/f", Path(tempfile.mkdtemp()) / "out"),
    "rename_entry": lambda c: c.rename_entry(REPO, "/a/f", "g"),
    "rename_entry_result": lambda c: c.rename_entry_result(REPO, "/a/f", "g"),
    "uploaded_bytes": lambda c: c.uploaded_bytes(REPO, "/a", "f"),
    "copy_entries": lambda c: c.copy_entries(REPO, "/a", ["f"], "/b"),
    "upload_parts": lambda c: c.upload_parts(REPO, "/a", [("f", b"data")]),
    "move_entries": lambda c: c.move_entries(REPO, "/a", ["f"], "/b"),
    "delete_entry": lambda c: c.delete_entry(REPO, "/a/f"),
    "delete_empty_folder": lambda c: c.delete_empty_folder(REPO, "/a/d"),
    "remove_leftover": lambda c: c.remove_leftover(REPO, "/a/f"),
    "delete_file_checked": lambda c: c.delete_file_checked(REPO, "/a/f"),
    "batch_delete_files": lambda c: c.batch_delete_files(REPO, "/a", ["f", "g"]),
    "zip_task": lambda c: c.zip_task(REPO, "/a", ["f"]),
    "zip_progress": lambda c: c.zip_progress("tok"),
    "zip_download": lambda c: c.zip_download("tok", io.BytesIO(), 1000),
    "refuse_folder": lambda c: c.refuse_folder(REPO, "/a/f"),
    "head_commit_id": lambda c: c.head_commit_id(REPO),
    "update_file": lambda c: c.update_file(REPO, "/a/f", b"data", head="0" * 40, read_timeout=20),
    "create_library": lambda c: c.create_library("n"),
    "get_history_limit": lambda c: c.get_history_limit(REPO),
    "set_history_limit": lambda c: c.set_history_limit(REPO, 7),
}


class _Transport(BaseAdapter):
    def __init__(self, send) -> None:
        super().__init__()
        self._send = send

    def send(self, request, **kwargs):
        return self._send(request, **kwargs)

    def close(self) -> None:
        pass


def client_that(send) -> C.SeafileClient:
    client = C.SeafileClient(server_url=SERVER, token="t")
    for session in (client.session, client._file_session):
        session.adapters.clear()
        session.mount("http://", _Transport(send))
        session.trust_env = False
    return client


class TheBoundary(unittest.TestCase):
    def test_every_public_method_is_in_the_table(self):
        public = {n for n, v in inspect.getmembers(C.SeafileClient) if not n.startswith("_") and (callable(v) or isinstance(v, property))}
        self.assertEqual(public - set(CALLS), set(), "a new client method: add it to CALLS")
        self.assertEqual(set(CALLS) - public, set())

    def test_no_fault_comes_out_as_a_foreign_error(self):
        leaks: "list[str]" = []
        with mock.patch("time.sleep"):
            for method, call in CALLS.items():
                if call is None:
                    continue
                for fault, send in faults():
                    try:
                        call(client_that(send))
                    except OURS:
                        pass
                    except Exception as exc:                    # noqa: BLE001 - the finding is which type
                        leaks.append(f"{method} / {fault}: {type(exc).__name__}: {str(exc)[:80]}")
        self.assertEqual(leaks, [], "\n".join(leaks))

    def test_a_broken_connection_is_never_another_kind_of_error(self):
        """Exit 3 ("run it again") hangs on the type: a call that raises for a dropped connection raises ``SeafileConnectionError``.  (A call may also answer "unknown" and not raise.)"""
        wrong: "list[str]" = []
        with mock.patch("time.sleep"):
            for method, call in CALLS.items():
                if call is None:
                    continue
                for fault, send in faults(("connection refused", "timeout", "cut body")):
                    try:
                        call(client_that(send))
                    except (C.SeafileConnectionError, C.TransferAborted):
                        pass
                    except Exception as exc:                    # noqa: BLE001
                        if not getattr(send, "reached", lambda: True)():
                            continue                            # one request only: the "link" was its answer, the fault never came
                        wrong.append(f"{method} / {fault}: {type(exc).__name__}: {str(exc)[:90]}")
        self.assertEqual(wrong, [], "; ".join(wrong))

    def test_a_client_told_to_send_nothing_that_writes_sends_nothing(self):
        for method, call in CALLS.items():
            if call is None:
                continue
            sent: "list[str]" = []

            def send(request, sent=sent, **kwargs):
                sent.append(f"{request.method} {request.url}")
                return _answer(200, b'"http://seafile.invalid/seafhttp/x/abc"')(request, **kwargs)

            client = client_that(send)
            client.refuse_writes(True)
            with mock.patch("time.sleep"):
                try:
                    call(client)
                except OURS:
                    pass
            wrote = [x for x in sent if x.split()[0] not in ("GET", "HEAD", "OPTIONS") and "/zip-task/" not in x]
            self.assertEqual(wrote, [], method)


if __name__ == "__main__":
    unittest.main()
