"""AA27 (fable H2.5): a dropped connection is a ``SeafileAPIError``, so every handler sees it.

The helper's ``except SeafileAPIError`` blocks (``cmd_list``'s retry, the ref-write cleanup, the
pack download) missed the raw ``requests`` exception a refused or reset connection raised.  The
session wraps it once; the error stays a ``requests.RequestException`` too.
"""

from __future__ import annotations

import os
import socket
import threading
import unittest
from unittest.mock import patch

import requests

from git_remote_seafile.client import SeafileAPIError, SeafileClient, SeafileConnectionError


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class TestAConnectionFailureIsAnApiError(unittest.TestCase):
    def setUp(self):
        patcher = patch("urllib3.util.retry.time.sleep")  # the retry backoff, not under test
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = SeafileClient(server_url=f"http://127.0.0.1:{_closed_port()}", token="secret-token")
        self.addCleanup(self.client.close)

    def test_a_refused_connection_is_a_seafile_api_error_and_a_request_exception(self):
        with self.assertRaises(SeafileAPIError) as cm:
            self.client.list_dir("rid", "/repo/refs/heads")
        self.assertIsInstance(cm.exception, SeafileConnectionError)
        self.assertIsInstance(cm.exception, requests.RequestException)

    def test_the_message_names_the_call_and_never_the_token(self):
        with self.assertRaises(SeafileAPIError) as cm:
            self.client.session.get(f"{self.client.server_url}/api2/ping/?token=link-token", timeout=2)
        text = str(cm.exception)
        self.assertIn("during GET /api2/ping/", text)
        self.assertNotIn("link-token", text)
        self.assertNotIn("secret-token", text)


class TestOnlyAReadIsSentAgain(unittest.TestCase):
    """fable2-B2, C2: a request that may have reached the server is not re-sent unless it only reads."""

    def setUp(self):
        patcher = patch("urllib3.util.retry.time.sleep")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.hits: list[str] = []
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(16)
        self.addCleanup(listener.close)
        threading.Thread(target=self._serve, args=(listener,), daemon=True).start()
        self.client = SeafileClient(server_url=f"http://127.0.0.1:{listener.getsockname()[1]}", token="t")
        self.addCleanup(self.client.close)

    def _serve(self, listener):
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(2)
                try:
                    head = conn.recv(4096)
                except OSError:
                    continue
                self.hits.append(head.split(b" ", 1)[0].decode())   # read the request, answer nothing

    def test_a_delete_the_server_never_answered_is_sent_once(self):
        with self.assertRaises(SeafileAPIError):
            self.client.session.delete(f"{self.client.server_url}/api2/x/", timeout=2)
        self.assertEqual(self.hits, ["DELETE"])

    def test_a_post_the_server_never_answered_is_sent_once(self):
        with self.assertRaises(SeafileAPIError):
            self.client.session.post(f"{self.client.server_url}/api2/x/", timeout=2)
        self.assertEqual(self.hits, ["POST"])

    def test_a_get_the_server_never_answered_is_sent_again(self):
        with self.assertRaises(SeafileAPIError):
            self.client.session.get(f"{self.client.server_url}/api2/x/", timeout=2)
        self.assertGreater(len(self.hits), 1, self.hits)

    def test_an_ssl_error_is_not_retried_for_any_method(self):
        # "other" errors (an SSL failure after the send) were retried for every method.
        retry = self.client.session.get_adapter("https://x/").max_retries
        self.assertEqual(retry.other, 0)


class TestTheCauseIsKept(unittest.TestCase):
    def test_a_refused_connection_names_why(self):
        with patch("urllib3.util.retry.time.sleep"):
            client = SeafileClient(server_url=f"http://127.0.0.1:{_closed_port()}", token="t")
            self.addCleanup(client.close)
            with self.assertRaises(SeafileAPIError) as cm:
                client.session.get(f"{client.server_url}/api2/ping/?token=link-token", timeout=2)
        self.assertRegex(str(cm.exception), r"Caused by \w+Error")
        self.assertNotIn("link-token", str(cm.exception))


class TestABodyCutMidStreamIsAnApiError(unittest.TestCase):
    """fable2-C1: the body of a streamed read is read after ``Session.request`` returned, so a
    connection cut then raised a bare ``ChunkedEncodingError`` past every ``except SeafileAPIError``."""

    def setUp(self):
        patcher = patch("urllib3.util.retry.time.sleep")
        patcher.start()
        self.addCleanup(patcher.stop)
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(16)
        self.addCleanup(listener.close)
        self.port = listener.getsockname()[1]
        threading.Thread(target=self._serve, args=(listener,), daemon=True).start()
        self.client = SeafileClient(server_url=f"http://127.0.0.1:{self.port}", token="t")
        self.addCleanup(self.client.close)

    def _serve(self, listener):
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(2)
                try:
                    head = conn.recv(4096)
                except OSError:
                    continue
                if b"/api2/repos/" in head.split(b"\r\n", 1)[0]:
                    body = f'"http://127.0.0.1:{self.port}/seafhttp/dl?t=link-token"'.encode()
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
                else:   # promises 100 bytes, sends 10, hangs up
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n0123456789")

    def test_get_file_bytes_with_a_cap_raises_a_seafile_api_error(self):
        with self.assertRaises(SeafileAPIError) as cm:
            self.client.get_file_bytes("rid", "/repo/refs/heads/main", max_bytes=1000)
        self.assertIsInstance(cm.exception, SeafileConnectionError)
        self.assertNotIn("link-token", str(cm.exception))

    def test_a_streamed_download_raises_a_seafile_api_error(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(SeafileAPIError) as cm:
            self.client.download_file_to("rid", "/repo/x", f"{tmp}/x")
        self.assertNotIn("link-token", str(cm.exception))
        self.assertIsInstance(cm.exception, SeafileConnectionError)

    def test_a_dropped_transfer_header_is_a_connection_error_with_no_stray_text(self):
        """gemini-4-hydrogen-G0.2: ``_xfer`` raised the base class, and its scrub left ``link>``."""
        from unittest.mock import patch
        import requests
        from git_remote_seafile.client import _scrub_transfer_error

        ex = requests.ConnectionError("Max retries exceeded with url: /seafhttp/dl?t=link-token (Caused by X)")
        self.assertEqual(
            _scrub_transfer_error(ex, "http://h/seafhttp/dl?t=link-token"),
            "Max retries exceeded with url: <transfer link> (Caused by X)")
        with patch.object(self.client._file_session, "get", side_effect=ex),                 patch.object(self.client.session, "get", side_effect=ex):
            with self.assertRaises(SeafileConnectionError) as cm:
                self.client._xfer("get", "http://127.0.0.1:1/seafhttp/dl?t=link-token")
        self.assertNotIn("link-token", str(cm.exception))

    def test_the_password_of_a_proxy_is_not_printed(self):
        """W753: a password with a character that is not percent-encoded made ``requests`` print the whole address."""
        from unittest.mock import patch
        for sign in "/#?\\@ %":
            for sent in (lambda: self.client.session.get("http://server.invalid:1/api2/ping/", timeout=2), lambda: self.client._xfer("get", "http://server.invalid:1/seafhttp/dl?t=link-token")):
                address = f"http://bob:s3cr{sign}etPW@127.0.0.1:1"
                with self.subTest(sign), patch.dict(os.environ, {"HTTP_PROXY": address, "http_proxy": address, "NO_PROXY": "", "no_proxy": ""}), self.assertRaises(SeafileConnectionError if sign in "@ %" else SeafileAPIError) as cm:
                    sent()
                self.assertNotIn("etPW", str(cm.exception))
                self.assertNotIn("s3cr", str(cm.exception))
                if sign in "/#?\\":
                    self.assertIn("percent-encoded", str(cm.exception))

    def test_an_address_that_could_not_be_understood_is_not_printed(self):
        """W753: without its host it has no ``@``, and without its scheme no ``://``.  The server's own address and other text stay."""
        from git_remote_seafile.client import _scrub_transfer_error
        for said in ("Failed to parse: //bob:s3cr/etPW@127.0.0.1:9", "Failed to parse: http://bob:s3cr/etPW", "Unable to determine SOCKS version from bob:s3cretPW@h", "Invalid http://bob:s3cr/etPW@h", "Failed to parse: https://server.example.evil:etPW/"):
            with self.subTest(said):
                text = _scrub_transfer_error(ValueError(said), "https://server.example/api2/ping/")
                self.assertNotIn("etPW", text)
                self.assertIn("HTTPS_PROXY", text)
        for said in ("Failed to parse: https://server.example", "see https://help.example/page, or mail admin@example.com"):
            self.assertEqual(_scrub_transfer_error(ValueError(said), "https://server.example/api2/ping/"), said)

    def test_no_form_of_a_transfer_link_is_printed(self):
        """W753: only the path and the query exactly as sent were taken out of a server's page, and such a page can show the path decoded, cut after the token, or the token alone."""
        from git_remote_seafile.client import _refuse_write, _scrub_transfer_error, WriteRefused
        from git_remote_seafile.client_base import link_secrets
        token = "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0"
        for link in (f"http://h/seafhttp/files/{token}/my%20file%20%281%29.txt", f"http://h/seafhttp/upload-api/{token}", f"http://h/dl?t={token}&op=x"):
            for text in (f"error for /seafhttp/files/{token}/my file (1).txt", f"no {token}", f"/seafhttp/files/{token}/", link):
                with self.subTest(link=link, text=text):
                    self.assertNotIn(token, self.client._said(text, *link_secrets(link)))
                    self.assertNotIn(token, _scrub_transfer_error(OSError(text), link))
            self.assertNotIn("aaaabbbbcccc", self.client._said("no /f/aaaabbbbcccc/a b", *link_secrets("http://h/f/aaaabbbbcccc/a%20b")))          # a short one, decoded
            refusing = type("Session", (), {"writes_refused": True})()
            with self.assertRaises(WriteRefused) as cm:
                _refuse_write(refusing, "post", link)
            self.assertNotIn(token, str(cm.exception))
        with self.assertRaisesRegex(WriteRefused, "/api2/repos/"):
            _refuse_write(refusing, "post", "http://h/api2/repos/")


class TestACompressedTransferBodyIsRefusedByName(unittest.TestCase):
    """fable-C1 (AA42): Content-Length is the encoded size; the byte count is decoded."""

    def setUp(self):
        import gzip
        self.asked: list[str] = []
        self.body = gzip.compress(b"A" * 5000)
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(16)
        self.addCleanup(listener.close)
        self.port = listener.getsockname()[1]
        threading.Thread(target=self._serve, args=(listener,), daemon=True).start()
        self.client = SeafileClient(server_url=f"http://127.0.0.1:{self.port}", token="t")
        self.addCleanup(self.client.close)

    def _serve(self, listener):
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(2)
                try:
                    head = conn.recv(4096)
                except OSError:
                    continue
                first = head.split(b"\r\n", 1)[0]
                if b"/api2/repos/" in first:
                    link = f'"http://127.0.0.1:{self.port}/seafhttp/dl?t=link-token"'.encode()
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(link) + link)
                else:
                    for line in head.split(b"\r\n"):
                        if line.lower().startswith(b"accept-encoding"):
                            self.asked.append(line.decode().split(":", 1)[1].strip())
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\nContent-Length: %d\r\n\r\n"
                        % len(self.body) + self.body)

    def test_a_download_asks_for_identity_and_a_gzipped_answer_is_refused_by_name(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(SeafileAPIError) as cm:
            self.client.download_file_to("rid", "/r/objects/pack/pack-x.pack", f"{tmp}/x")
        self.assertEqual(self.asked, ["identity"])
        self.assertIn("Content-Encoding: gzip", str(cm.exception))
        self.assertNotIn("Truncated", str(cm.exception))
        self.assertNotIn("link-token", str(cm.exception))

    def test_a_capped_read_refuses_it_too(self):
        with self.assertRaises(SeafileAPIError) as cm:
            self.client.get_file_bytes("rid", "/r/refs/heads/main", max_bytes=1000)
        self.assertIn("Content-Encoding: gzip", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
