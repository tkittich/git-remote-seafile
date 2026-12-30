"""e2e_harness.py - offline end-to-end harness for git-remote-seafile.

Everything here runs on 127.0.0.1 with no network, no Seafile server and no
real credentials.  It provides three things:

  SeafileStub      An in-memory stand-in for the Seafile Web API v2.1, served on
                   an ephemeral port.  Implements only the endpoints the helper
                   actually calls, backed by a dict.  Supports fault injection
                   (``stub.faults``) so tests can exercise the failure paths a
                   healthy server will never produce on demand.

  make_helper_env  Builds an environment in which a *real* ``git`` binary can
                   drive the *real* helper against the stub: a ``git-remote-seafile``
                   shim on PATH plus SEAFILE_SERVER/SEAFILE_TOKEN pointing at the
                   stub.

  run_git          Runs a git command with that environment.

Why this exists: the unit suite mocks at the HTTP boundary, so it cannot catch
bugs that only appear when real git speaks the remote-helper protocol to the real
helper code over a real socket.  This harness closes that gap.
"""

from __future__ import annotations

import hashlib
import io
import http.client
import json
import zipfile
import os
import re
import subprocess
import site
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse, parse_qs, unquote
from git_remote_seafile import numbering

REPO_ID = "testlib-id"
REPO_NAME = "testlib"


def _norm(p: str) -> str:
    return "/" + p.strip("/")


def _parse_multipart(body: bytes, boundary: bytes):
    """Minimal multipart/form-data parser.

    Returns (fields, filename, filedata).  Byte-exact: we slice the CRLF that
    precedes the boundary rather than rstrip()ing, so a binary payload ending in
    a '-' or newline byte is not corrupted.
    """
    fields: dict[str, str] = {}
    filename = None
    filedata = None
    for chunk in body.split(b"--" + boundary):
        chunk = chunk.lstrip(b"\r\n")
        if chunk.rstrip(b"\r\n") in (b"", b"--"):
            continue
        if b"\r\n\r\n" not in chunk:
            continue
        head, data = chunk.split(b"\r\n\r\n", 1)
        if data.endswith(b"\r\n"):
            data = data[:-2]
        m_file = re.search(rb'filename="([^"]*)"', head)
        m_name = re.search(rb'name="([^"]*)"', head)
        if m_file:
            filename = m_file.group(1).decode("utf-8", "replace")
            filedata = data
        elif m_name:
            fields[m_name.group(1).decode("utf-8", "replace")] = data.decode("utf-8", "replace")
    return fields, filename, filedata


def _file_parts(body: bytes, boundary: bytes) -> "list[tuple[str, bytes]]":
    """Every ``file`` part of a multipart body, in order, byte exact."""
    out: "list[tuple[str, bytes]]" = []
    for chunk in body.split(b"--" + boundary):
        chunk = chunk.lstrip(b"\r\n")
        if b"\r\n\r\n" not in chunk:
            continue
        head, data = chunk.split(b"\r\n\r\n", 1)
        m = re.search(rb'filename="([^"]*)"', head)
        if m:
            out.append((m.group(1).decode("utf-8", "replace"), data[:-2] if data.endswith(b"\r\n") else data))
    return out


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True          # headers and body are two writes: on Linux the second waited for an acknowledgement, 89 ms a request instead of 2 (a CI leg took 2 hours)

    # -- plumbing ---------------------------------------------------------
    def log_message(self, *args):  # silence request logging
        pass

    @property
    def stub(self) -> "SeafileStub":
        return self.server.stub  # type: ignore[attr-defined]

    def date_time_string(self, timestamp=None):
        """The ``Date`` header; the ``date_skew`` fault (seconds) moves the server's clock (PLAN_0.12 C1, PROTOCOL.md F14)."""
        skew = self.stub.faults.get("date_skew", 0) if hasattr(self, "stub") else 0
        now = self.stub.now() if hasattr(self, "stub") else time.time()                    # the server's clock (``stub.clock``), not this machine's (round 18, S2)
        return super().date_time_string((timestamp if timestamp is not None else now) + skew)

    def _run_hooks(self, method: str, path: "str | None" = None) -> None:
        """Run the request hooks of ``stub.pause`` / ``stub.on_request`` for this request, before it is handled.

        ``method`` ``"UPLOAD"`` is run with the stored path of an upload once its multipart body is read (the URL of an upload names only the link, so a hold on
        "the layer upload" cannot match before): ``stub.pause("UPLOAD", "layers/0/")``.  The requesting actor (header ``X-GRS-Actor``) is visible to ``actor=``.
        """
        _REQUEST.actor = self.headers.get("X-GRS-Actor")
        self.stub.log.append((method, path if path is not None else self.path))
        for hook_method, pred, fn in list(self.stub.request_hooks):
            if hook_method == method and pred(path if path is not None else self.path):
                fn()

    def _rename_ok(self, rid, landed: str):
        """The answer to a rename that worked: what the real server does, ``301`` with body ``"success"`` and a ``Location``
        that names the server's choice of landing (measured on CE and Pro 13.0.29, PROTOCOL.md F6), or with ``rename_200_url``
        the old stub's ``200`` and a download URL, which no 13.0 server answers (it is what the client saw when it followed
        the ``301``)."""
        if not self.stub.faults.get("rename_200_url"):
            body = b'"success"'
            self.send_response(301)
            # seahub's own form: ``?p=//name`` for a file at the root (measured on CE and Pro 13.0.29, review R8)
            where = "/" + landed if landed.count("/") == 1 else landed
            self.send_header("Location", f"http://127.0.0.1:{self.stub.port}/api2/repos/{rid}/file/?p={quote(where, safe='/')}")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return None
        return self._send(200, self._landing_reply(landed))

    def _swept(self) -> bool:
        """The failure sweep (``failure_sweep.py``): request number ``sweep_at`` of the measured run fails ("error"), answers success with a sign-in page and does nothing ("lie"), or
        drops the connection ("drop"), or **applies a write and loses the answer** ("late": the connection is closed with no reply; a read is not counted, it changes nothing), or
        fails **however often it is asked again** while every other request is answered ("stuck": the client asks a failed read again, so a read that fails once is never seen by a command),
        or answers **one read with "not found"** for what is there ("gone": a proxy or a lagging server; a command must not take that for absent)."""
        stub = self.stub
        if stub.beside_runs:          # what another command does in the middle of the measured one is neither counted nor failed
            return False
        with stub.dir_lock:
            stub.requests += 1
            if stub.requests == stub.sweep_at:
                stub.stuck_on = (self.command, self.path)
            hit = stub.requests == stub.sweep_at or stub.sweep_mode == "stuck" and 0 < stub.sweep_at < stub.requests and stub.stuck_on == (self.command, self.path)
            beside = stub.beside if stub.requests == stub.beside_at else None
        stub.trace.append(f"{self.command} {self.path.split('&_=')[0]}")
        if beside is not None:
            stub.beside_runs = True
            try:
                beside()
            finally:
                stub.beside_runs = False
            return False
        if not hit:
            return False
        if stub.sweep_mode == "late":
            if self.command == "GET":
                return False
            stub.swept = f"{self.command} {self.path.split('?')[0]} (applied, answer lost)"
            self._late = True          # the request is handled as always; ``send_response`` below drops the reply
            return False
        if stub.sweep_mode == "gone" and self.command != "GET":
            return False
        stub.swept = f"{self.command} {self.path.split('?')[0]}"
        if stub.sweep_mode == "gone":
            self._send(404, b'{"error_msg": "injected: not found"}')
        elif stub.sweep_mode in ("error", "stuck"):
            self._send(500, b"injected failure")
        elif stub.sweep_mode == "lie":
            self._send(200, b"<html>please sign in</html>", "text/html")
        else:
            self.close_connection = True
            self.connection.close()
        return True

    def send_response(self, code: int, message: "str | None" = None) -> None:
        if getattr(self, "_late", False):          # the failure sweep's "late" mode: the write was applied, the answer never leaves
            self.wfile = io.BytesIO()
            self.close_connection = True
            return None
        return super().send_response(code, message)

    def _send(self, code: int, body: bytes = b"", ctype: str = "application/json", headers: "dict[str, str] | None" = None):
        self.send_response(code)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj).encode("utf-8"))

    def _query_p(self) -> str:
        return parse_qs(urlparse(self.path).query).get("p", ["/"])[0]

    def _rid(self):
        # Parse first: a client with proxy env vars set sends an absolute-form
        # request target ("http://host/api2/...") rather than an origin-form one
        # ("/api2/..."), and a leading-scheme regex match would return None.
        m = re.match(r"/api2/repos/([^/]+)/", urlparse(self.path).path)
        return m.group(1) if m else None

    def _read_body(self) -> bytes:
        n = int(self.headers.get("Content-Length", 0) or 0)
        return self.rfile.read(n) if n else b""

    def _drain(self) -> None:
        """Consume any request body.

        With HTTP/1.1 keep-alive the client reuses the socket, so an unread body
        is parsed as the next request line.  Every handler must drain.
        """
        self._read_body()

    # -- endpoints --------------------------------------------------------
    def _landing_reply(self, landed: str) -> bytes:
        """What the real server answers to a rename: a download URL whose last segment, percent-encoded, is
        the name the bytes landed under (measured on CE 13.0.29, RESUME.md section 1)."""
        leaf = landed.rpartition("/")[2]
        return json.dumps(f"http://127.0.0.1:{self.stub.port}/seafhttp/files/uuid/{quote(leaf, safe='')}").encode("utf-8")

    def do_GET(self):
        """A read a ``lagging_replica`` picks (a directory listing, a file read or a download) is answered from that replica's snapshot: ids, listings, times, sizes and bodies all
        from the snapshot, consistent with each other (PROTOCOL F16: a lagging replica passes the ``oid`` chain; only a witness in the same listing catches it).  Hooks (a
        ``pause``) run **before** the replica is picked, so a lag installed while a request is held applies to it (round 21, Gemini S3)."""
        stub = self.stub
        self._drain()
        if self._swept():
            return
        for pred, fn in list(getattr(stub, "get_hooks", [])):
            if pred(self.path):
                fn()
        self._run_hooks("GET")
        path = urlparse(self.path).path
        if stub.lag and ((path.startswith("/api2/repos/") and (path.endswith("/dir/") or path.endswith("/file/"))) or path.startswith("/raw/")):
            p = _norm(self._query_p())
            actor = self.headers.get("X-GRS-Actor")
            for snap, pred in list(stub.lag):
                if pred(p, actor):
                    stub._tl.view = snap                              # this request's thread alone reads the snapshot
                    try:
                        return self._do_get(drained=True)
                    finally:
                        stub._tl.view = None
        return self._do_get(drained=True)

    def _do_get(self, drained: bool = False):
        if not drained:
            self._drain()
        if urlparse(self.path).path.endswith("/history-limit/"):
            return self._json({"keep_days": self.stub.faults.get("keep_days", -1)})          # the library's history length (F23, F34): -1 is full history
        if urlparse(self.path).path.startswith("/api/v2.1/repos/") and urlparse(self.path).path.endswith("/trash/"):
            if self.stub.faults.get("trash") == "unanswered":
                return self._json({"error": "no trash"}, 404)                                       # round 26: a library whose trash does not answer cannot be the safety net
            return self._json({"data": self.stub.faults.get("trash_items", []), "more": False})      # the library's trash (a real server answers: probe_trash.py)
        if urlparse(self.path).path.startswith("/api/v2.1/repos/") and urlparse(self.path).path.endswith("/history/"):
            return self._json({"data": self.stub.faults.get("history", []), "more": False})  # the library's commit history (a real server answers; round 25: no answer blocks freeing)
        path = urlparse(self.path).path
        f = self.stub.faults

        if f.get("throttle", 0) > 0 and "/dir/" not in path:
            # The per-user request rate of a real server (ROADMAP AA23): this many GETs that are not
            # directory listings are answered 429 with a Retry-After of 0 (a real one is 1-10 s), then it stops.
            f["throttle"] -= 1
            self.send_response(429)
            self.send_header("Retry-After", "0")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if path == "/api2/repos/":
            if f.get("repos"):
                return self._send(f["repos"], b"injected failure")
            return self._json([{"id": REPO_ID, "name": REPO_NAME}])

        if path == "/api2/account/info/":
            if f.get("quota"):          # (usage, total) in bytes: the account's quota, as the real server reports it
                usage, total = f["quota"]
                return self._json({"email": "e2e@example.com", "usage": usage, "total": total})
            return self._json({"email": "e2e@example.com"})

        if path == "/api2/server-info/":
            # The edition decides whether folder permissions exist (ROADMAP B2).
            pro = bool(f.get("pro_server") or os.environ.get("GRS_STUB_PRO"))
            return self._json({"version": "13.0.29",
                               "features": ["seafile-basic"] + (["seafile-pro"] if pro else [])})

        if re.fullmatch(r"/api2/repos/[^/]+/", path):
            # Library info: who owns it (``owner`` fault: another account does).  The
            # real server answers its owner ``"self"``, not the email (Pro 13.0.29).
            # ``head_commit_id``: the library as it stands now, remembered so that a conditional
            # update can be judged against it.
            with self.stub.dir_lock:
                head = f"{len(self.stub.heads) + 1:040x}"
                self.stub.heads[head] = dict(self.stub.files.get(self._rid(), {}))
            return self._json({"id": self._rid(), "name": REPO_NAME,
                               "owner": f.get("owner") or "self", "head_commit_id": head})

        if path.startswith("/api2/repos/") and path.endswith("/dir/"):
            with self.stub.dir_lock:
                self.stub.dir_calls += 1
                this_call = self.stub.dir_calls
            # Exactly one listing fails: the n-th since the last reset (``dir_fail_nth``),
            # with ``dir_fail_status`` (500 by default).  A server that is mostly healthy
            # is what turned one 502 into a switched-off refusal (ROADMAP Z3, Z38).
            if f.get("dir_fail_nth") == this_call:
                return self._send(f.get("dir_fail_status", 500), b"injected failure")
            if f.get("dir"):
                return self._send(f["dir"], b"injected failure")
            rid, p = self._rid(), self._query_p()
            # Simulate a transient 404 on a scoped subset of listings (e.g. the
            # refs namespace) while the rest of the repo stays readable.  This
            # is how a healthy-looking server can make a populated repo look
            # empty.
            if f.get("dir_404") and f["dir_404"] in p:
                return self._send(404, b"[]")
            if p != "/" and not self.stub.has_under(rid, p):
                return self._send(404, b"[]")
            query = parse_qs(urlparse(self.path).query)
            if query.get("recursive") == ["1"]:
                # ``?recursive=1&t=f``: every file under the folder, each with its ``parent_dir`` (modelled from
                # SEAFILE_SERVER.md; PLAN_0.12 C0 measures the real shape).
                return self._json(self.stub.list_recursive(rid, p, files_only=query.get("t") == ["f"]))
            if f.get("listing_ids") and query.get("oid") and query["oid"][0] == self.stub.dir_id(rid, p):
                body = json.dumps("uptodate").encode("utf-8")
                self.send_response(200)
                self.send_header("oid", query["oid"][0])
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return None
            listed = self.stub.list_dir(rid, p)
            oid = self.stub.dir_id(rid, p) if f.get("listing_ids") else None          # the folder's own id, as Seafile sends it
            mode = f.get("listing_cache")
            if mode:
                # A cache in front that answers from before a write (PROTOCOL.md F16, measured in section 10): 1 keys on the whole URL,
                # so a ``&_=<nonce>`` defeats it; 2 keys on the folder and ``oid`` only, so it ignores the nonce.
                key = (rid, self.path) if mode == 1 else (rid, p, tuple(query.get("oid", ())))
                if key in self.stub.listing_cache:
                    listed, oid = self.stub.listing_cache[key]
                else:
                    self.stub.listing_cache[key] = (listed, oid)
            if f.get("oid_drop_nth") == this_call:
                oid = None                                      # the n-th listing comes without its ``oid`` header (a proxy that strips it): the client must refuse to decide from it
            return self._send(200, json.dumps(listed).encode("utf-8"), headers={"oid": oid} if oid else None)

        if path.startswith("/api2/repos/") and path.endswith("/file/"):
            if f.get("file"):
                return self._send(f["file"], b"injected failure")
            rid, p = self._rid(), _norm(self._query_p())
            if f.get("file_404_on") and f["file_404_on"] in p:
                return self._send(404, b"null")
            if f.get("file_500_on") and f["file_500_on"] in p:
                return self._send(500, b"injected failure")
            if f.get("pro_missing_parent") or os.environ.get("GRS_STUB_PRO"):
                # Seafile Professional 13.0.29 (measured, issue 6): a file read whose parent
                # folder is missing is a permission failure, not a 404 -- 403 when one level
                # is missing, a 500 page when two or more are.  The directory listing still
                # answers 404 for the missing folder (the branch above).  GRS_STUB_PRO=1 turns
                # this on for every stub in the run, so the whole suite can be swept against
                # Pro's answers: `GRS_STUB_PRO=1 python tools/run_tests_parallel.py` passed
                # whole on 2026-11-06 (every flow -- push, clone, lock, gc, LFS, repair,
                # snapshot, payload -- reads only through the two calls the fix covers).
                parent = p.rpartition("/")[0] or "/"
                if parent != "/" and not self.stub.has_under(rid, parent):
                    grand = parent.rpartition("/")[0] or "/"
                    if grand != "/" and not self.stub.has_under(rid, grand):
                        return self._send(500, b"<html>Page unavailable</html>")
                    return self._send(403, b'{"error_msg":"You do not have permission to access this file."}')
            if p not in self.stub.files.get(rid, {}):
                return self._send(404, b"null")
            # ASCII, like a real download link (token + percent-encoded name): the
            # client reads the body as a bare quoted string, not as JSON.
            link = f"http://127.0.0.1:{self.stub.port}/raw/{rid}?p={quote(p, safe='/')}"
            return self._send(200, json.dumps(link).encode("utf-8"))

        if path.startswith("/api/v2.1/repos/") and path.endswith("/zip-task/"):
            return self._zip_task()
        if path == "/api/v2.1/query-zip-progress/":
            return self._zip_progress()
        if path.startswith("/seafhttp/zip/"):
            return self._zip_download(path.rpartition("/")[2])

        if path.startswith("/api2/repos/") and path.endswith("/upload-link/"):
            if f.get("upload_link"):
                return self._send(f["upload_link"], b"injected failure")
            rid = self._rid()
            self.stub.link_serial += 1
            link = f"http://127.0.0.1:{self.stub.port}/upload/{rid}?t={self.stub.link_serial}"
            return self._send(200, json.dumps(link).encode("utf-8"))

        if path.startswith("/api/v2.1/repos/") and path.endswith("/file-uploaded-bytes/"):
            # Measured on CE 13.0.29: the bytes held while an upload is in progress, and 0 once it is
            # complete -- the same answer as for a name that never existed (RESUME.md section 1).
            if f.get("uploaded_bytes"):
                return self._send(f["uploaded_bytes"], b"injected failure")
            rid = path.split("/")[4]
            q = parse_qs(urlparse(self.path).query)
            target = _norm((q.get("parent_dir") or ["/"])[0] + "/" + (q.get("file_name") or [""])[0])
            held = len(self.stub.partial.get((rid, target), b""))
            return self._send(200, json.dumps({"uploadedBytes": held}).encode("utf-8"))
        if path.startswith("/api2/repos/") and path.endswith("/update-link/"):
            if f.get("upload_link"):
                return self._send(f["upload_link"], b"injected failure")
            self.stub.link_serial += 1
            link = f"http://127.0.0.1:{self.stub.port}/update/{self._rid()}?t={self.stub.link_serial}"
            return self._send(200, json.dumps(link).encode("utf-8"))

        if path.startswith("/raw/"):
            rid, p = path.split("/")[2], _norm(self._query_p())
            self.stub.raw_hits.append(p)
            if f.get("raw"):
                return self._send(f["raw"], b"injected failure")
            if f.get("file_404_on") and f["file_404_on"] in p:
                return self._send(404, b"injected failure")
            # The file host alone: the API has just given a link for the file (it exists,
            # and the listing names it), and then the link answers 404 -- one file whose
            # blocks the file server cannot find.  `file_404_on` fails the API as well,
            # which reads as a genuinely missing file and could not show this.
            if f.get("raw_404_on") and p.endswith(f["raw_404_on"]):
                return self._send(404, b"injected failure")
            if f.get("raw_empty_on") and p.endswith(f["raw_empty_on"]):
                return self._send(200, b"", "application/octet-stream")
            if f.get("file_500_on") and f["file_500_on"] in p:
                return self._send(500, b"injected failure")
            # Fail only the pack download, so the ref listing still succeeds.
            # This isolates the fetch stage: git has been told which objects to
            # expect, and then the transfer of those objects fails.
            if f.get("raw_pack") and ("/objects/pack/" in p or "/objects/pack2/" in p):
                return self._send(f["raw_pack"], b"injected failure")
            return self._send(200, self.stub.files.get(rid, {}).get(p, b""), "application/octet-stream")

        return self._send(404, b"{}")

    # -- zip tasks (PROTOCOL F30, F32): a task fails whole when any name is missing, names are read as folders when single --------------------
    def _zip_task(self):
        """``GET /api/v2.1/repos/<id>/zip-task/?parent_dir=&dirents=a&dirents=b``: a token, or the failures a real server gives (F30, F32).  Faults: ``zip_task`` (a status to answer),
        ``zip_max_names`` (more names answer 414), ``zip_max_url`` (a longer request target answers 414), ``zip_max_bytes`` (a bigger archive fails the task, ``max_download_dir_size``),
        ``zip_drop`` (a member name is left out of the archive), ``zip_extra`` (a member named by an extra path), ``zip_poll_stall`` (polls that answer 0 before it is done),
        ``zip_download`` (a status for the download), ``zip_gone`` (the token is unknown to the download)."""
        stub, f = self.stub, self.stub.faults
        stub.zip_tasks_asked = getattr(stub, "zip_tasks_asked", 0) + 1
        if f.get("zip_task"):
            return self._send(f["zip_task"], b"injected failure")
        if len(self.path) > f.get("zip_max_url", 8000):
            return self._send(414, b"URI Too Long")
        rid = self.path.split("/")[4]
        q = parse_qs(urlparse(self.path).query)
        parent = _norm((q.get("parent_dir") or ["/"])[0])
        names = q.get("dirents", [])
        if len(names) > f.get("zip_max_names", 108):
            return self._send(414, b"URI Too Long")
        if len(names) == 1:
            return self._json({"error": "folder not found"}, 404)                    # a single name is read as a folder (F32)
        files = stub.files.get(rid, {})
        have = [n for n in names if parent.rstrip("/") + "/" + n in files]
        if not have:
            return self._json({"error": "not found"}, 404)
        if len(have) != len(names):
            return self._json({"error": "internal"}, 500)                           # a missing name fails the whole task (F30)
        body = io.BytesIO()
        with zipfile.ZipFile(body, "w", zipfile.ZIP_STORED) as zf:
            leaf = parent.rstrip("/").rpartition("/")[2] or "root"
            for n in names:
                if f.get("zip_drop") and n == f["zip_drop"]:
                    continue
                zf.writestr(f"{leaf}/{n}", files[parent.rstrip("/") + "/" + n])
            if f.get("zip_extra"):
                zf.writestr(f["zip_extra"], b"x")
        data = body.getvalue()
        failed = len(data) > f.get("zip_max_bytes", 1 << 40)
        stub.zip_serial = getattr(stub, "zip_serial", 0) + 1
        token = f"zip{stub.zip_serial}"
        stub.zips = getattr(stub, "zips", {})
        stub.zips[token] = {"data": data, "failed": failed, "polls": 0}
        return self._json({"zip_token": token})

    def _zip_progress(self):
        stub, f = self.stub, self.stub.faults
        token = parse_qs(urlparse(self.path).query).get("token", [""])[0]
        task = getattr(stub, "zips", {}).get(token)
        if task is None or f.get("zip_no_progress"):
            return self._json({"error_msg": "progress not found."}, 404)          # a real server may say this of every task and still serve the archive
        task["polls"] += 1
        if task["failed"]:
            return self._json({"zipped": 0, "total": 0, "failed": True, "failed_reason": "size too large"})
        if task["polls"] <= f.get("zip_poll_stall", 0):
            return self._json({"zipped": 0, "total": 1, "failed": False, "failed_reason": ""})
        return self._json({"zipped": 1, "total": 1, "failed": False, "failed_reason": ""})

    def _zip_download(self, token: str):
        stub, f = self.stub, self.stub.faults
        if f.get("zip_download"):
            return self._send(f["zip_download"], b"injected failure")
        task = getattr(stub, "zips", {}).get(token)
        if task is None or f.get("zip_gone"):
            return self._send(404, b"gone")
        if task.get("failed"):
            return self._send(500, b"size too large")          # PROTOCOL F32
        return self._send(200, task["data"], "application/zip")

    # -- batched upload and move (PROTOCOL F9, F36) -----------------------------------------------------------------------------------------
    def _upload_many(self, rid: str, parent: str, parts: "list[tuple[str, bytes]]"):
        """Several ``file`` parts, ``replace=0``: a taken name is numbered.  Faults: ``batch_upload`` (a status), ``batch_upload_after`` (store that many parts, then 500),
        ``batch_upload_corrupt`` (that part name is stored with other bytes of the same length)."""
        stub, f = self.stub, self.stub.faults
        stub.batch_posts = getattr(stub, "batch_posts", 0) + 1
        if f.get("batch_post_max_bytes") and sum(len(data) for _, data in parts) > f["batch_post_max_bytes"]:
            return self._send(413, b"request entity too large")
        if f.get("batch_upload"):
            return self._send(f["batch_upload"], b"injected failure")
        if stub.explicit_dirs and parent != "/" and not stub.has_under(rid, parent) and parent not in stub.dirs.get(rid, set()):
            return self._send(400, b'{"error": "Parent dir doesn\'t exist."}')
        files = stub.files.setdefault(rid, {})
        for i, (name, data) in enumerate(parts):
            if f.get("batch_upload_after") is not None and i >= f["batch_upload_after"]:
                return self._send(500, b"injected failure")
            target = parent.rstrip("/") + "/" + name
            if target in files:
                target = _numbered(target, files)
            files[target] = bytes(len(data)) if f.get("batch_upload_corrupt") == name else data
            if stub.clock is not None:
                stub.birth[(rid, target)] = stub.stamp_for(target)
            stub.touch(rid, target)
        return self._send(200, b'"ok"')

    def _batch_move(self, req: dict):
        """``sync-batch-move-item``: names of one folder into another; taken names are numbered.  Faults: ``batch_move_lost`` (200, nothing moves), ``batch_move`` (a status)."""
        stub, f = self.stub, self.stub.faults
        if f.get("batch_move"):
            return self._send(f["batch_move"], b"injected failure")
        rid = req["src_repo_id"]
        files = stub.files.setdefault(rid, {})
        src, dst = _norm(req["src_parent_dir"]).rstrip("/"), _norm(req["dst_parent_dir"]).rstrip("/")
        if not f.get("batch_move_lost"):
            for name in req["src_dirents"]:
                key = src + "/" + name
                if key not in files:
                    stub.move_folder(rid, key, dst + "/" + name)          # a folder moves as a file does (PROTOCOL F39, measured on CE 13.0.29)
                    continue
                target = dst + "/" + name
                if target in files:
                    target = _numbered(target, files)
                files[target] = files.pop(key)
                stub.move_stamp(rid, key, target)
                stub.touch(rid, key, target)
        return self._send(200, b'{"success":true}')

    def _write_fault(self) -> bool:
        """``fail_write_n``: answer the n-th write (POST or DELETE) with a 500, once.

        Counts every mutation a run makes, in the order it makes them, so a test can fail each one in
        turn (``tests/test_fault_injection.py``).
        """
        with self.stub.dir_lock:
            self.stub.write_calls += 1
            wanted = self.stub.faults.get("fail_write_n")
            hit = bool(wanted) and self.stub.write_calls == wanted
        if hit:
            self._send(500, b"injected write failure")
        return hit

    def _captured(self, method: str, body: bytes) -> bool:
        """``stub.capture``: remember this request; True when it is **held back** (answered with a failure, not applied)."""
        for held in list(self.stub.captures):
            if held.request is None and held.method == method and held.contains in unquote(self.path) + body.decode("latin-1"):
                held.request = (method, self.path, {k: v for k, v in self.headers.items()}, body)
                if held.answer is not None:
                    self._send(held.answer, b"injected: the proxy gave up; the request is still on its way")
                    return True
        return False

    def do_POST(self):
        body = self._read_body()
        if self._swept():
            return
        if self._captured("POST", body):
            return
        self._run_hooks("POST")
        if self._write_fault():
            return
        path = urlparse(self.path).path
        if path.startswith("/api2/repos/") and path.endswith("/dir/"):
            form = parse_qs(body.decode("utf-8", "replace"))
            if form.get("operation") == ["rename"]:
                # Rename a folder (PROTOCOL F38, measured on CE 13.0.29): its files move under the new name; a taken name is numbered, with 200.
                rid, p = self._rid(), _norm(self._query_p())
                files = self.stub.files.setdefault(rid, {})
                new = _norm(p.rsplit("/", 1)[0] + "/" + form.get("newname", [""])[0])
                if not self.stub.move_folder(rid, p, new):
                    return self._send(404, b'{"error":"not found"}')
                return self._send(200, b'"success"')
            if form.get("operation") == ["mkdir"]:
                rid, p = self._rid(), _norm(self._query_p())
                if self.stub.faults.get("mkdir_duplicate") == p.rsplit("/", 1)[-1]:
                    # Seafile's mkdir is create-or-duplicate (measured on CE
                    # 13.0.28): a name another client just took answers success
                    # and creates a copy beside it, numbered before the last
                    # extension (".git-lock.d" -> ".git-lock (1).d", Pro 13.0.29).
                    # The plain handler stores nothing (the stub has no directory
                    # entries), so the copy is modelled as one file under it --
                    # which makes it a copy that holds something, left in place.
                    self.stub.files.setdefault(rid, {})[f"{_numbered(p, ())}/dup"] = b""
                    self.stub.touch(rid, p)
                elif p in self.stub.files.get(rid, {}):
                    self.stub.dirs.setdefault(rid, set()).add(self.stub.numbered(rid, p))
                elif self.stub.explicit_dirs:
                    self.stub.dirs.setdefault(rid, set()).add(p)
                    self.stub.touch(rid, p, p + "/x")                          # a folder made is a write under its parent, and the folder itself has a new id
            return self._send(200, b"{}")

        if path.startswith("/api2/repos/") and path.endswith("/file/"):
            form = parse_qs(body.decode("utf-8", "replace"))
            if form.get("operation") == ["rename"]:
                rid, p = self._rid(), _norm(self._query_p())
                files = self.stub.files.setdefault(rid, {})
                new = _norm(p.rsplit("/", 1)[0] + "/" + form.get("newname", [""])[0])
                lost = self.stub.faults.get("rename_lost")
                if lost and lost in p and p in files:
                    self.stub.faults.pop("rename_lost")                   # answered with the success shape and moved nothing (F6: the answer is made before the rename)
                    return self._rename_ok(rid, new)
                if p not in files:
                    twin = self.stub.recent_rename.get((rid, p)) if self.stub.faults.get("rename_both_win") else None
                    if twin is not None:
                        # Two simultaneous renames of one source to two names both answer 200 and both names exist
                        # (7 of 10 trials on CE 13.0.29; PROTOCOL.md F4): the second one finds the bytes the first moved.
                        landed_twin = _numbered(new, files) if new in files else new       # a taken target is numbered, never overwritten (F3, round 22, Gemini S3)
                        files[landed_twin] = twin
                        new = landed_twin
                        for table, stamps in ((self.stub.birth, self.stub.recent_stamp), (self.stub.mtimes, self.stub.recent_mstamp)):
                            if stamps.get((rid, p)) is not None:
                                table[(rid, new)] = stamps[(rid, p)]            # a rename keeps the file's listed time (F15): the twin's too
                        self.stub.touch(rid, p, new)
                        return self._rename_ok(rid, new)
                    # The real server answers 520 for a rename of a missing source (PROTOCOL.md F6).
                    return self._send(404 if self.stub.faults.get("rename_missing_404") else 520, b'{"error":"not found"}')
                # Where the bytes land, and the name the answer gives.  A taken target is the ordinary collision of F3: it lands numbered and the answer says so.  The fault
                # ``rename_lands_copy`` is the race after the answer: whether or not the name was taken a moment ago, the bytes land numbered and the answer names the asked name.
                landed = _numbered(new, files) if new in files else new
                answer = landed
                copy = self.stub.faults.get("rename_lands_copy")
                if copy and copy in p:
                    self.stub.faults.pop("rename_lands_copy")
                    landed, answer = _numbered(new, files), new
                self.stub.recent_stamp[(rid, p)] = self.stub.birth.get((rid, p))
                self.stub.recent_mstamp[(rid, p)] = self.stub.mtimes.get((rid, p))
                files[landed] = files.pop(p)
                self.stub.touch(rid, p, landed)
                self.stub.move_stamp(rid, p, landed)
                self.stub.recent_rename[(rid, p)] = files[landed]
                if self.stub.faults.get("rename_answer_lost") and self.stub.faults["rename_answer_lost"] in p:
                    self.stub.faults.pop("rename_answer_lost")            # moved, and the answer never came (whether or not the name was taken)
                    return self._send(500, b"injected: reply lost")
                return self._rename_ok(rid, answer)
        if path == "/api/v2.1/repos/sync-batch-move-item/":
            return self._batch_move(json.loads(body.decode("utf-8") or "{}"))

        if path == "/api/v2.1/repos/sync-batch-copy-item/":
            req = json.loads(body.decode("utf-8") or "{}")
            rid = req["src_repo_id"]
            files = self.stub.files.setdefault(rid, {})
            src_parent = _norm(req["src_parent_dir"]).rstrip("/")
            dst_parent = _norm(req["dst_parent_dir"]).rstrip("/")
            for name in req["src_dirents"]:
                src = src_parent + "/" + name
                for key in [k for k in files if k == src or k.startswith(src + "/")]:
                    target = dst_parent + "/" + name + key[len(src):]
                    if self.stub.faults.get("copy_duplicate") and target in files:
                        # Seafile numbers a copy onto a taken name the way it numbers a rename
                        # ("<name> (1)", before the last extension); the stub's default is to
                        # overwrite, which is more lenient (ROADMAP Z33).  Opt in with the fault.
                        target = _numbered(target, files)
                    files[target] = files[key]
                    self.stub.copy_stamp(rid, key, target)
                    self.stub.touch(rid, target)
                made = self.stub.dirs.setdefault(rid, set())          # and the folders in it that hold nothing (server_contract)
                made.update([dst_parent + "/" + name + d[len(src):] for d in made if d == src or d.startswith(src + "/")])
            return self._send(200, b'{"success":true}')

        if path.startswith(("/upload/", "/update/")):
            # The server's upload endpoint answers 400 to a body whose length is 2 more than a multiple of 4096
            # (measured on CE 13.0): the stub does too, so a client that can send such a length fails its tests.
            if len(body) % 4096 == 2:
                return self._send(400, b'{"error": "Bad request. "}')
            # ``expire_link_after``: a link answers this many chunk POSTs and then ``403 Access token not found``,
            # as the server's absolute token lifetime does (SEAFILE_SERVER.md); a new link starts afresh.
            token = parse_qs(urlparse(self.path).query).get("t", ["0"])[0]
            used = self.stub.link_uses[token] = self.stub.link_uses.get(token, 0) + 1
            if self.stub.faults.get("expire_link_after") and used > self.stub.faults["expire_link_after"]:
                if self.stub.faults.get("expire_link_drop"):
                    # A large body sent to an expired link is not read and the request hangs (measured on CE 13.0);
                    # here the connection is simply dropped, which a client sees as a failed request, not a 403.
                    self.close_connection = True
                    return None
                return self._send(403, b'{"error": "Access token not found"}')
            if self.stub.faults.get("upload"):
                return self._send(self.stub.faults["upload"], b"injected failure")
            if len(body) > self.stub.faults.get("max_upload", len(body)):
                # A proxy's client_max_body_size: nginx answers 413 to a body over it.
                return self._send(413, b"Request Entity Too Large")
            rid = path.split("/")[2]
            ctype = self.headers.get("Content-Type", "")
            m = re.search(r"boundary=([^\s;]+)", ctype)
            if not m:
                return self._send(400, b'{"error":"no boundary"}')
            fields, filename, filedata = _parse_multipart(body, m.group(1).encode())
            many = _file_parts(body, m.group(1).encode())
            if len(many) > 1:
                return self._upload_many(rid, _norm(fields.get("parent_dir", "/")), many)
            updating = path.startswith("/update/")
            parent = fields.get("parent_dir", "/")
            if updating:
                parent, _, filename = _norm(fields.get("target_file", "")).rpartition("/")
            if filename is None or filedata is None:
                return self._send(400, b'{"error":"no file part"}')
            if self.stub.faults.get("server_names"):
                # The real server stores names NFC-normalised and turns a
                # double quote into %22 (measured on CE 13.0.28).
                import unicodedata
                parent = unicodedata.normalize("NFC", parent)
                filename = unicodedata.normalize("NFC", filename).replace('"', "%22")
            target = _norm(parent + "/" + filename)
            self._run_hooks("UPLOAD", target)
            original_size = len(filedata)
            if (self.stub.faults.get("strict_parent") and _norm(parent) != "/"
                    and not self.stub.has_under(rid, parent)):
                # The real server refuses an upload into a folder that does not exist (PROTOCOL.md; D18 row 5).
                return self._send(400, b'{"error": "Parent dir doesn\'t exist."}')
            if self.stub.faults.get("upload_fail_path") and self.stub.faults["upload_fail_path"] in target:
                return self._send(500, b"injected failure")
            rng = re.match(r"bytes (\d+)-(\d+)/(\d+)", self.headers.get("Content-Range", ""))
            if rng and not self.stub.faults.get("ignore_range"):
                # Resumable upload: chunks accumulate under the name and the
                # file appears when the last one lands, as Seafile's fileserver
                # does.  ``ignore_range`` models a proxy that drops the header,
                # in which case every chunk simply replaces the file.
                start, end, total = (int(g) for g in rng.groups())
                buf = self.stub.partial.setdefault((rid, target), bytearray())
                if self.stub.faults.get("chunk_400_at") == start:
                    del self.stub.faults["chunk_400_at"]
                    return self._send(400, b'{"error": "Bad request.\n"}')          # refused, nothing stored (the body-length case)
                if start != len(buf):
                    return self._send(400, b'{"error":"unexpected offset"}')
                buf.extend(filedata)
                if self.stub.faults.get("chunk_plus_one_at") == start:
                    del self.stub.faults["chunk_plus_one_at"]
                    buf.extend(b"\r")          # the server's parser stored this chunk one byte too long (measured on CE 13.0)
                # ``lost_reply_start``: the chunk that starts here is stored and its reply is lost (a proxy
                # timeout), once -- the case a resend answers ``400`` for (measured on CE 13.0.29).
                lose = self.stub.faults.get("lost_reply_start") == start
                if lose:
                    del self.stub.faults["lost_reply_start"]
                if end + 1 < total:
                    return self._send(500, b"injected: reply lost") if lose else self._send(200, b'{"success": true}')
                whole = bytes(self.stub.partial.pop((rid, target)))
                stored_size = len(whole)                                    # what the reply names: the size the server stored (a cut a proxy makes after the reply is not in it; round 22, Gemini S5)
                if self.stub.faults.get("drop_upload") and self.stub.faults["drop_upload"] in target:
                    self.stub.faults.pop("drop_upload")
                else:
                    if self.stub.faults.get("corrupt_upload") and self.stub.faults["corrupt_upload"] in target:
                        self.stub.faults.pop("corrupt_upload")
                        whole = whole[: max(1, len(whole) // 2)]
                    self.stub.files.setdefault(rid, {})[target] = whole
                    self.stub.touch(rid, target)
                    if self.stub.clock is not None:
                        self.stub.birth[(rid, target)] = self.stub.stamp_for(target)
                if lose:
                    return self._send(500, b"injected: reply lost")
                body = '[{"id":"uploaded","name":"%s","size":%d}]' % (filename, stored_size)
                return self._send(200, body.encode())
            asked = target                           # the name the client asked for: a fault armed on it still matches when the server stores a numbered copy
            if (fields.get("replace") == "0"
                    and target in self.stub.files.get(rid, {})):
                # ``replace=0`` onto a taken name: the server keeps the old file and stores this one as ``<stem> (1).<ext>``
                # (the number goes before the last dot; measured on CE 13.0.29), answering with that name.
                target = _numbered(target, self.stub.files.get(rid, {}))          # the server numbers again while the numbered name is taken too (F19, F28): both copies are kept
                filename = target.rpartition("/")[2]
            if (self.stub.faults.get("store_long_for") or "\x00") in target:
                filedata = filedata + b"\r"          # every upload to a matching name is stored one byte long, every attempt
            if self.stub.faults.pop("store_plus_one", None):
                filedata = filedata + b"\r"          # the server's parser stored one byte too many (measured on CE 13.0)
            original_size = len(filedata)        # what the reply names: the size the server **stored** (the client checks it); a cut a proxy makes after the reply (``corrupt_upload``) is not in it
            if self.stub.faults.pop("upload_400_once", None):
                return self._send(400, b'{"error": "Bad request.\\n"}')
            if updating:
                # ``update-api?head=H`` as measured on CE 13.0.29 (C and Go file servers) and Pro: the
                # file is replaced only if it holds what it held at H (or has been deleted since);
                # otherwise theirs stays and ours becomes a conflict copy, answered 200 all the same.
                then = self.stub.heads.get(parse_qs(urlparse(self.path).query).get("head", [""])[0])
                if then is None:
                    return self._send(500, b'{"error": "Failed to get head commit."}')
                if target not in then:
                    return self._send(441, b'{"error": "File does not exist."}')
                files = self.stub.files.setdefault(rid, {})
                folder_now = self.stub.has_under(rid, target) and target not in files
                if folder_now or files.get(target, then[target]) != then[target]:
                    files[f"{target} (SFConflict e2e@example.com 2026-12-08-00-00-{len(files):02d})"] = filedata
                    return self._send(200, b'"e14654ea2bd7646d541370d2f47ee8afd1165762"')
            else:
                target = self.stub.place(rid, target, replace=fields.get("replace") == "1")
                filename = target.rpartition("/")[2]
            dropped = self.stub.faults.get("drop_upload") and (self.stub.faults["drop_upload"] in target or self.stub.faults["drop_upload"] in asked)
            if dropped:
                self.stub.faults.pop("drop_upload")                  # reported ok, stored nothing: a lost write (round 16: the models' ``lost``)
            else:
                if self.stub.faults.get("corrupt_upload") and (self.stub.faults["corrupt_upload"] in target or self.stub.faults["corrupt_upload"] in asked):
                    self.stub.faults.pop("corrupt_upload")
                    filedata = filedata[: max(1, len(filedata) // 2)]  # a body cut by a proxy after the server's reply: listed at the wrong size, answered at the right one
                self.stub.files.setdefault(rid, {})[target] = filedata
                self.stub.touch(rid, target)
                if self.stub.clock is not None:
                    self.stub.birth[(rid, target)] = self.stub.stamp_for(target)
            if self.stub.faults.get("upload_lost_answer") and self.stub.faults["upload_lost_answer"] in target:
                # The write landed and the answer did not (a proxy timeout): outcome unknown.
                return self._send(500, b"injected failure after the write")
            marker = self.stub.conflict_copy_for
            if marker and marker in target:
                # What simultaneous writers leave on a real server (measured, CE 13.0.28): the
                # path holds one value and "<name> (SFConflict <user> <date>).<last ext>" the
                # other (ROADMAP Z33, X7).  Every upload to a matching path leaves one.
                folder, _, leaf = target.rpartition("/")
                stem, dot, ext = leaf.rpartition(".")
                tag = f" (SFConflict e2e@example.com 2026-11-09-12-00-{len(self.stub.conflict_copies):02d})"
                copy = f"{folder}/{stem}{tag}.{ext}" if dot and stem else f"{target}{tag}"
                self.stub.files[rid][copy] = filedata
                self.stub.conflict_copies.append(copy)
            if self.stub.faults.pop("reply_without_name", None) and "ret-json=1" in self.path:
                return self._send(200, b'[{"id": "0000", "size": 1}]')          # a broken proxy or server: a size, no name
            if "ret-json=1" not in self.path:
                return self._send(200, b'"e14654ea2bd7646d541370d2f47ee8afd1165762"')          # a bare file id, as the server answers
            return self._send(200, ('[{"id":"uploaded","name":"%s","size":%d}]' % (filename, original_size)).encode())

        return self._send(404, b"{}")

    def do_PUT(self):
        """The one PUT the client makes: the library's history length (``doctor --set-history``), which the GET then answers.  Only with the ``history_settable`` fault: without it
        the answer is the 501 of a server that refuses, which the tests of that refusal were written against."""
        body = self._read_body()
        if self._swept():
            return
        if self._captured("PUT", body):
            return
        self._run_hooks("PUT")
        if self._write_fault():
            return
        if not (self.stub.faults.get("history_settable") and urlparse(self.path).path.endswith("/history-limit/")):
            return self.send_error(501, "Unsupported method ('PUT')")
        self.stub.faults["keep_days"] = int(parse_qs(body.decode("utf-8", "replace"))["keep_days"][0])
        self._json({"keep_days": self.stub.faults["keep_days"]})

    def do_DELETE(self):
        body = self._read_body()
        if self._swept():
            return
        if self._captured("DELETE", body):
            return
        self._run_hooks("DELETE")
        if self._write_fault():
            return
        if urlparse(self.path).path == "/api/v2.1/repos/batch-delete-item/":
            req = json.loads(body.decode("utf-8") or "{}")
            rid = req["repo_id"]
            files = self.stub.files.get(rid, {})
            parent = _norm(req["parent_dir"]).rstrip("/")
            self.stub.batch_deletes = getattr(self.stub, "batch_deletes", 0) + 1
            for name in req["dirents"]:
                p = parent + "/" + name
                if p in files:                                                  # a name that is not there is ignored, and the answer is still 200 (measured)
                    if self.stub.faults.get("delete_keeps_copy") and self.stub.faults["delete_keeps_copy"] in p:
                        self.stub.faults.pop("delete_keeps_copy")
                        continue
                    del files[p]
                    self.stub.touch(rid, p)
                    self.stub.birth.pop((rid, p), None)
                    self.stub.mtimes.pop((rid, p), None)
            return self._send(200, b'{"success":true}')
        rid, p = self._rid(), _norm(self._query_p())
        is_dir_endpoint = urlparse(self.path).path.endswith("/dir/")
        files = self.stub.files.get(rid, {})
        if is_dir_endpoint:
            # Real Seafile 404s a *file* deletion via /dir/; keep that
            # distinction so a swap of delete_entry's endpoint order would
            # not silently pass.
            made = self.stub.dirs.get(rid, set())
            if any(k.startswith(p + "/") for k in files) or p in made:
                self._drop_tree(rid, p, files, made)
                return self._send(200, b'{"success":true}')
            return self._send(404, b"{}")
        if p in files:
            if self.stub.faults.get("delete_keeps_copy") and self.stub.faults["delete_keeps_copy"] in p:
                self.stub.faults.pop("delete_keeps_copy")                    # answered 200 and deleted nothing (round 18: "deletes every copy" has a red test)
                return self._send(200, b'{"success":true}')
            del files[p]
            self.stub.touch(rid, p)
            self.stub.birth.pop((rid, p), None)                              # a name that is gone keeps no listed time (F15): a later upload is stamped when it lands
            self.stub.mtimes.pop((rid, p), None)
            return self._send(200, b'{"success":true}')
        made = self.stub.dirs.get(rid, set())
        is_folder = p in made or any(d.startswith(p + "/") for d in made) or any(k.startswith(p + "/") for k in files)
        if is_folder and self.stub.faults.get("delete_dir_404"):
            return self._send(404, b"{}")                                       # the lenient default is the measured one; this opts into the refusal (round 21, Gemini S6)
        if is_folder:
            # ``DELETE`` through ``/file/`` of a folder removes the tree and the folders the stub keeps, and answers 200 (measured on CE 13.0.29, PROTOCOL.md F5).
            self._drop_tree(rid, p, files, made)
            return self._send(200, b'{"success":true}')
        if not self.stub.faults.get("delete_missing_404"):
            return self._send(200, b'{"success":true}')          # a missing name answers 200 too (PROTOCOL.md F5)
        return self._send(404, b"{}")


_REQUEST = threading.local()          # the request being handled in this thread: ``actor``


def _drop_tree(self, rid: str, p: str, files: "dict[str, bytes]", made: "set[str]") -> None:
    """Remove a folder and everything under it: its files with their listed times, the folders the stub keeps, and note the write (a folder's id changes on every write, F7)."""
    gone = [k for k in files if k.startswith(p + "/")]
    for k in gone:
        del files[k]
        self.stub.birth.pop((rid, k), None)
        self.stub.mtimes.pop((rid, k), None)
    made.difference_update({d for d in made if d == p or d.startswith(p + "/")})
    self.stub.touch(rid, p, *gone)


_Handler._drop_tree = _drop_tree  # type: ignore[attr-defined]


class Captured:
    """A request the server keeps (``SeafileStub.capture``) and can apply later or again with ``deliver``."""

    def __init__(self, stub: "SeafileStub", method: str, contains: str, answer: "int | None") -> None:
        self.stub, self.method, self.contains, self.answer = stub, method, contains, answer
        self.request: "tuple[str, str, dict, bytes] | None" = None

    def deliver(self) -> int:
        """The request lands now: the late apply of a held one, or the duplicate of one already applied."""
        assert self.request is not None, "no request matched"
        method, path, headers, body = self.request
        connection = http.client.HTTPConnection("127.0.0.1", self.stub.port, timeout=30)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            response.read()
            return response.status
        finally:
            connection.close()


class Pause:
    """A request held between two steps: ``reached`` is set when the request arrives, ``release()`` lets it go.

    Made by ``SeafileStub.pause``; the point of the harness (PLAN_0.12 C1): stop one client's request, run another writer, then
    release, so an interleaving is a test and not luck.
    """

    def __init__(self, timeout: float = 30.0) -> None:
        self.reached = threading.Event()
        self._go = threading.Event()
        self._timeout = timeout

    def __call__(self) -> None:
        self.reached.set()
        self._go.wait(self._timeout)

    def release(self) -> None:
        self._go.set()


def _numbered(path: str, taken: "Any", n: int = 1) -> str:
    """The name a taken *path* is stored under: the number goes **before the last dot** of the leaf, and again while that name is taken too (PROTOCOL F2, F19, F28):
    ``a.txt`` -> ``a (1).txt``, ``.seafile-store`` -> `` (1).seafile-store``, ``a`` -> ``a (1)``.  One rule for a rename, a copy, an upload and a mkdir (round 21, Gemini S7)."""
    parent, slash, leaf = path.rpartition("/")
    while True:
        cand = f"{parent}{slash}{numbering.numbered(leaf, n)}"            # the one definition the client and the writer use (round 22, D120)
        if cand not in taken:
            return cand
        n += 1


def _viewed(name: str):
    """A table of the library that a lagging replica's request sees *its own* copy of: the request's thread reads the snapshot, every other thread the live table (round 19,
    Opus O5 and Gemini: swapping the shared attribute lost another thread's write after a 200 answer)."""
    def get(self):
        view = getattr(self._tl, "view", None)
        return view[name] if view is not None and name in view else self.__dict__["_real_" + name]

    def put(self, value):
        self.__dict__["_real_" + name] = value

    return property(get, put)


class _Server(ThreadingHTTPServer):
    def handle_error(self, request, client_address):          # a connection the sweep dropped on purpose is not news
        if not issubclass(sys.exc_info()[0] or Exception, ConnectionError):
            super().handle_error(request, client_address)


class SeafileStub:
    """In-memory Seafile Web API v2.1 stand-in."""

    files = _viewed("files")
    mtimes = _viewed("mtimes")
    birth = _viewed("birth")
    dirs = _viewed("dirs")
    touched = _viewed("touched")
    clock = _viewed("clock")

    def __init__(self):
        self._tl = threading.local()
        self.files: dict[str, dict[str, bytes]] = {}
        #: ``(repo, folder) -> serial`` of the last write under it, **including one that was undone**: a folder's id changes on every write (PROTOCOL F7), so a root taken before a
        #: rename and one taken after its reverse differ (round 20, GLM run F: the content-only id came back to its old value and let a stale root pass on the stub).
        self.touched: dict = {}
        self.serial = 0
        self.state_lock = threading.RLock()                      # ``touch`` and ``snapshot`` (the handler threads write, a test snapshots)
        #: The listed times of the file a rename moved last (``rename_both_win``: the twin keeps them, F15).
        self.recent_stamp: dict = {}
        self.recent_mstamp: dict = {}
        self.faults: dict[str, int] = {}
        self.requests, self.sweep_at, self.sweep_mode, self.swept = 0, 0, "error", ""          # the failure sweep
        self.stuck_on = ("", "")
        #: Listings a caching proxy would hold (``listing_cache`` fault); cleared by ``reset``.
        self.listing_cache: dict = {}
        #: Stored modification times a test sets (``(repo_id, path) -> seconds``); a file without one lists the current time.
        self.mtimes: dict = {}
        #: The first time a file was listed: its modification time when a test set none (the real server keeps the upload time, F15).
        self.birth: dict = {}
        #: A settable clock (an int, seconds): with it every listed time comes from it and an upload is stamped **when it lands** (PROTOCOL F15), plus the one-off
        #: ``stamp_skew`` fault (a server clock that stepped back, F25).  ``None``: the wall clock, a time stamped at the first listing (the old behaviour).
        self.clock: "int | None" = None
        #: Every request handled, in order: ``(method, path)``; an upload is logged a second time as ``("UPLOAD", stored path)`` once its body is read (round 17: the replay
        #: asserts the order of the writer's requests).
        self.log: "list[tuple[str, str]]" = []
        self.heads: dict[str, dict[str, bytes]] = {}      # head commit id -> the library's files then
        #: Directory listings answered since the last reset (``dir_fail_nth`` counts them).
        self.dir_calls = 0
        #: Upload links issued, and chunk POSTs seen per link (``expire_link_after``).
        self.link_serial = 0
        self.link_uses: dict[str, int] = {}
        #: Writes (POST, DELETE) seen since the last reset (``fail_write_n`` counts them).
        self.write_calls = 0
        self.dir_lock = threading.Lock()
        #: Lagging replicas: ``(snapshot, predicate(path, actor))``; a listing the predicate picks is served from the snapshot (``lagging_replica``).
        self.lag: "list[tuple[dict, Any]]" = []
        self.lag_lock = threading.RLock()
        #: A substring of an uploaded path that makes the upload leave a ``(SFConflict ...)``
        #: copy beside it, and the copies left (ROADMAP Z33, X7).
        self.conflict_copy_for = ""
        self.conflict_copies: list[str] = []
        self.raw_hits: list[str] = []
        #: Model the folders a mkdir makes (the default stub has none: a folder exists while
        #: something is under it).  With it an empty folder stays, lists as empty and can be
        #: deleted -- what Seafile does, and what a failed nested push leaves (ROADMAP AA10).
        self.explicit_dirs = False
        self.dirs: dict[str, set[str]] = {}
        #: ``two_writer_sweep.py``: before request number ``beside_at`` of the measured command is handled, ``beside()`` runs another whole command.  ``trace`` lists the counted requests.
        self.beside_at = 0
        self.beside: Any = None
        self.beside_runs = False
        self.trace: list[str] = []
        self.get_hooks: list[tuple[Any, Any]] = []
        self.captures: "list[Captured]" = []
        #: ``(method, predicate on the request path, function)`` run before a request is handled (``pause``, ``on_request``).
        self.request_hooks: list[tuple[str, Any, Any]] = []
        #: ``(repo, path)`` -> the bytes of the last file renamed away from it (``rename_both_win``).
        self.recent_rename: dict[tuple[str, str], bytes] = {}
        self.partial: dict[tuple[str, str], bytearray] = {}
        self.port = 0
        self._httpd = None
        self._thread = None

    def snapshot(self) -> "dict[str, Any]":
        """A consistent copy of the library as it is now (files, times, births): what a lagging replica holds."""
        import copy
        with self.state_lock:
            return {"files": copy.deepcopy(self.files), "mtimes": copy.deepcopy(self.mtimes), "birth": copy.deepcopy(self.birth), "dirs": copy.deepcopy(self.dirs),
                    "touched": copy.deepcopy(self.touched), "clock": self.clock}

    def lagging_replica(self, snapshot: "dict[str, Any]", predicate: "Any" = lambda path, actor: True) -> None:
        """From now on every directory listing whose ``predicate(path, actor)`` is true is answered from ``snapshot`` (a replica that has not seen the later writes).
        The snapshot is consistent, so ids and listings agree and the ``oid`` chain passes: only a witness in the same root listing catches it (F16, I9)."""
        self.lag.append((snapshot, predicate))

    # -- lifecycle --------------------------------------------------------
    def start(self) -> "SeafileStub":
        self._httpd = _Server(("127.0.0.1", 0), _Handler)
        self._httpd.stub = self  # type: ignore[attr-defined]
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def reset(self) -> None:
        self.lag.clear()
        self.files.clear()
        self.faults.clear()
        self.requests, self.sweep_at, self.swept = 0, 0, ""
        self.beside_at, self.beside, self.beside_runs = 0, None, False
        self.trace.clear()
        self.listing_cache.clear()
        self.mtimes.clear()
        self.heads.clear()
        self.birth.clear()
        self.clock = None
        self.log.clear()
        self.dir_calls = 0
        self.link_serial = 0
        self.link_uses.clear()
        self.conflict_copy_for = ""
        self.conflict_copies = []
        self.raw_hits.clear()
        self.get_hooks.clear()
        self.request_hooks.clear()
        self.captures.clear()
        self.recent_rename.clear()
        self.partial.clear()
        self.explicit_dirs = False
        self.dirs.clear()
        self.touched.clear()
        self.serial = 0
        self.write_calls = 0
        self.recent_stamp.clear()
        self.recent_mstamp.clear()

    # -- interleavings ----------------------------------------------------
    def capture(self, method: str, contains: str, *, answer: "int | None" = None) -> "Captured":
        """Keep the next request of *method* whose path or body contains *contains*.  With *answer* the client gets that status and nothing happens until ``deliver()`` (a late apply
        after the client was answered); without, it is applied now and ``deliver()`` applies it again (duplicate delivery)."""
        held = Captured(self, method, contains, answer)
        self.captures.append(held)
        return held

    def pause(self, method: str, contains: str, *, once: bool = True, actor: "str | None" = None) -> Pause:
        """Hold the next request of *method* whose path contains *contains* (and, with *actor*, that a client with that ``X-GRS-Actor`` header makes); run something
        else; ``release()`` it.  ``method="UPLOAD"`` matches the stored path of an upload (``layers/0/0000000001-<id>``)."""
        hold = Pause()
        fired = threading.Event()

        def hook() -> None:
            if actor is not None and getattr(_REQUEST, "actor", None) != actor:
                return
            if once and fired.is_set():
                return
            fired.set()
            hold()

        self.request_hooks.append((method, lambda path: contains in path, hook))
        return hold

    def on_request(self, method: str, contains: str, fn: Any) -> None:
        """Run *fn* once, in the server's thread, before the next matching request is handled."""
        done = threading.Event()

        def hook() -> None:
            if not done.is_set():
                done.set()
                fn()

        self.request_hooks.append((method, lambda path: contains in path, hook))

    # -- store helpers ----------------------------------------------------
    def touch(self, rid: str, *paths: str) -> None:
        """Note a write at each of *paths*: every folder above it gets a new serial (so its id changes)."""
        with self.state_lock:
            self.serial += 1
            for path in paths:
                parts = _norm(path).strip("/").split("/")
                for k in range(1, len(parts)):
                    self.touched[(rid, "/" + "/".join(parts[:k]))] = self.serial
            self.touched[(rid, "/")] = self.serial

    def dir_id(self, repo_id: str, path: str) -> str:
        """A directory id that changes only when something under it changes (PROTOCOL.md F7), from the files' content ids."""
        prefix = _norm(path).rstrip("/") + "/"
        if not any(key.startswith(prefix) for key in [*self.files.get(repo_id, {}), *self.dirs.get(repo_id, ())]):
            return "0" * 40          # measured: tests/server_contract.py
        stamp = self.touched.get((repo_id, _norm(path).rstrip("/") or "/"), 0)
        if self.clock is not None:
            rows = sorted((k[len(prefix):], stamp, self.file_id(v), self.birth.setdefault((repo_id, k), self.clock), self.mtimes.get((repo_id, k))) for k, v in list(self.files.get(repo_id, {}).items())
                          if k.startswith(prefix))            # a file seeded straight into ``files`` is stamped the first time anything looks, so listing it does not change its folder's id (round 19, Opus O6)
        else:
            rows = sorted((k[len(prefix):], stamp, self.file_id(v)) for k, v in list(self.files.get(repo_id, {}).items()) if k.startswith(prefix))
        subs = sorted(d for d in self.dirs.get(repo_id, set()) if d.startswith(prefix))   # an empty folder has an id of its own: its write serial, and the folders under it
        return hashlib.sha1(repr((stamp, rows, subs)).encode("utf-8")).hexdigest()

    @staticmethod
    def file_id(data: bytes) -> str:
        """A file id that is a content id (PROTOCOL.md F8): equal bytes, equal id (the real one is Seafile's own hash)."""
        return hashlib.sha1(data).hexdigest() if data else "0" * 40

    def now(self) -> int:
        return int(time.time()) if self.clock is None else self.clock

    def move_stamp(self, rid: str, old: str, new: str) -> None:
        """A rename keeps the file's listed time (PROTOCOL F15, F20): its stamp moves with it."""
        for table in (self.birth, self.mtimes):
            if (rid, old) in table:
                table[(rid, new)] = table.pop((rid, old))
        if self.clock is not None and (rid, new) not in self.birth:
            self.birth[(rid, new)] = self.clock

    def copy_stamp(self, rid: str, old: str, new: str) -> None:
        for table in (self.birth, self.mtimes):
            if (rid, old) in table:
                table[(rid, new)] = table[(rid, old)]

    def stamp_for(self, target: str) -> int:
        """The time an upload to ``target`` is stamped with: the clock, moved by the ``stamp_skew`` fault: an int is one-shot (the next upload), a ``(substring, delta)``
        pair applies to every upload whose stored path contains the substring (a node whose clock stepped: F25, F29)."""
        skew = self.faults.get("stamp_skew", 0)
        if isinstance(skew, (tuple, list)):
            return self.now() + (skew[1] if skew[0] in target else 0)
        return self.now() + self.faults.pop("stamp_skew", 0)

    def list_recursive(self, repo_id: str, path: str, *, files_only: bool) -> list[dict]:
        prefix = _norm(path).rstrip("/") + "/"
        now_ts = self.now()
        out = []
        for key, data in sorted(self.files.get(repo_id, {}).items()):
            if key.startswith(prefix):
                parent, _, leaf = key.rpartition("/")
                out.append({"type": "file", "name": leaf, "parent_dir": parent + "/", "mtime": self._mtime(repo_id, key, now_ts, stamp=False), "size": len(data),
                            "id": self.file_id(data)})
        return out

    def has_under(self, repo_id: str, path: str) -> bool:
        prefix = _norm(path).rstrip("/") + "/"
        return (any(k.startswith(prefix) for k in self.files.get(repo_id, {}))
                or any(d == prefix[:-1] or d.startswith(prefix) for d in self.dirs.get(repo_id, ())))

    def move_folder(self, rid: str, old: str, new: str) -> bool:
        """Move or rename a folder with what is in it, onto a numbered name when *new* is taken; ``False`` when there is no such folder."""
        if not self.has_under(rid, old):
            return False
        files, made = self.files.setdefault(rid, {}), self.dirs.setdefault(rid, set())
        if new in files or self.has_under(rid, new):
            new = self.numbered(rid, new)
        for key in [k for k in files if k.startswith(old + "/")]:
            files[new + key[len(old):]] = files.pop(key)
            self.move_stamp(rid, key, new + key[len(old):])
            self.touch(rid, key, new + key[len(old):])
        for d in [d for d in made if d == old or d.startswith(old + "/")]:
            made.discard(d)
            made.add(new + d[len(old):])
        self.touch(rid, old, new)
        return True

    def numbered(self, repo_id: str, path: str) -> str:
        """The first free ``stem (N).ext`` beside *path*, as the server numbers a taken name."""
        parent, _, leaf = path.rpartition("/")
        stem, dot, ext = leaf.rpartition(".")
        if not (dot and stem):
            stem, dot, ext = leaf, "", ""
        n = 1
        while True:
            candidate = f"{parent}/{stem} ({n}){dot}{ext}"
            if candidate not in self.files.get(repo_id, {}) and not self.has_under(repo_id, candidate):
                return candidate
            n += 1

    def place(self, repo_id: str, target: str, *, replace: bool) -> str:
        """Where an upload lands (measured, CE and Pro 13.0.29): ``replace=1`` takes the name even from a
        **folder**, which goes with everything in it (haiwen/seafile#3130); ``replace=0`` never destroys
        anything and numbers a taken name."""
        files = self.files.setdefault(repo_id, {})
        if replace:
            for key in [k for k in files if k.startswith(target + "/")]:
                del files[key]
            made = self.dirs.get(repo_id, set())
            made.difference_update({d for d in made if d == target or d.startswith(target + "/")})
            return target
        return self.numbered(repo_id, target) if target in files or self.has_under(repo_id, target) else target

    def list_dir(self, repo_id: str, path: str) -> list[dict]:
        prefix = _norm(path).rstrip("/") + "/"
        out, seen = [], set()
        now_ts = self.now()
        for key in list(self.files.get(repo_id, {})):
            if not key.startswith(prefix):
                continue
            rest = key[len(prefix):]
            if "/" in rest:
                d = rest.split("/")[0]
                if d not in seen:
                    seen.add(d)
                    entry = {"type": "dir", "name": d, "mtime": now_ts,
                             "id": self.dir_id(repo_id, prefix + d) if self.faults.get("listing_ids")
                             else self._content_dir_id(repo_id, prefix + d + "/")}
                    out.append(entry)
            else:
                file_bytes = self.files.get(repo_id, {}).get(key, b"")
                entry = {"type": "file", "name": rest, "mtime": self._mtime(repo_id, key, now_ts, stamp=True), "size": len(file_bytes),
                         "id": self.file_id(file_bytes) if self.faults.get("listing_ids") else hashlib.sha1(file_bytes).hexdigest()}
                out.append(entry)
        for d in sorted(self.dirs.get(repo_id, ())):
            if d.startswith(prefix):
                name = d[len(prefix):].split("/")[0]
                if name and name not in seen:
                    seen.add(name)
                    # an explicit empty folder has an id too: without it ``listing_ids`` gave a false NotFresh (round 19)
                    entry = {"type": "dir", "name": name, "mtime": now_ts,
                             "id": self.dir_id(repo_id, prefix + name) if self.faults.get("listing_ids")
                             else self._content_dir_id(repo_id, prefix + name + "/")}
                    out.append(entry)
        return out

    def _content_dir_id(self, repo_id: str, prefix: str) -> str:
        """The default: a hash of everything under the folder, as measured on CE and Pro (tests/server_contract.py).

        ``listing_ids`` selects the blob store's stricter model, where every write changes the id.
        """
        if not any(key.startswith(prefix) for key in [*self.files.get(repo_id, {}), *self.dirs.get(repo_id, ())]):
            return "0" * 40
        digest = hashlib.sha1()
        for key in sorted(self.files.get(repo_id, {})):
            if key.startswith(prefix):
                digest.update(key[len(prefix):].encode("utf-8") + b"\0" + self.files[repo_id][key] + b"\1")
        for d in sorted(self.dirs.get(repo_id, ())):
            if d.startswith(prefix):
                digest.update(d[len(prefix):].encode("utf-8") + b"\2")
        return digest.hexdigest()

    def _mtime(self, repo_id: str, key: str, now_ts: int, *, stamp: bool) -> int:
        """A file's listed time: the one a test set (a stored 0 is a time, not 'none'), else the first time it was listed."""
        stored = self.mtimes.get((repo_id, key))
        if stored is not None:
            return stored
        return self.birth.setdefault((repo_id, key), now_ts) if stamp else self.birth.get((repo_id, key), now_ts)

    def packs(self, repo_path: str, repo_id: str = REPO_ID) -> list[str]:
        d = _norm(repo_path + "/objects/pack")
        return sorted(n.rsplit("/", 1)[-1] for n in self.files.get(repo_id, {}) if n.startswith(d + "/"))


def _sh_quote(s: str) -> str:
    return '"' + s.replace("\\", "/") + '"'


def make_helper_env(bin_dir: Path, stub_url: str, repo_root: Path) -> dict:
    """Create a PATH shim that runs the real helper, and return an env dict.

    The shim is a POSIX shell script (Git for Windows executes these through its
    bundled sh).  It launches the same interpreter running the tests, with the
    repository root injected on sys.path, so no install step is required.
    """
    bin_dir.mkdir(parents=True, exist_ok=True)
    launcher = bin_dir / "_grs_launcher.py"
    launcher.write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(repo_root)!r})\n"
        "from git_remote_seafile.cli import main\n"
        "sys.exit(main())\n",
        encoding="utf-8",
    )
    shim = bin_dir / "git-remote-seafile"
    shim.write_text(
        "#!/bin/sh\n" f"exec {_sh_quote(sys.executable)} {_sh_quote(str(launcher))} \"$@\"\n",
        encoding="utf-8",
    )
    try:
        os.chmod(shim, 0o755)
    except OSError:
        pass

    env = dict(os.environ)
    # The host may export http_proxy/https_proxy (this machine does).  If the
    # helper's HTTP client honours them, it will send every request to the
    # corporate proxy and the loopback stub never sees it.  Tests are offline,
    # so drop them outright rather than relying on no_proxy matching rules.
    for var in list(env):
        if var.lower() in ("http_proxy", "https_proxy", "all_proxy", "ftp_proxy"):
            env.pop(var, None)
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    env["SEAFILE_SERVER"] = stub_url
    env["SEAFILE_TOKEN"] = "e2e-token"
    # The helper keeps notes in the home folder (when it last gave a tip): not the developer's.
    home = bin_dir.parent / "home"
    home.mkdir(exist_ok=True)
    env["HOME"] = env["USERPROFILE"] = str(home)
    env.setdefault("PYTHONUSERBASE", site.getuserbase())
    # One in-process server, no concurrent writers: the settlement re-scan has
    # nothing to settle and would add a second to each of the ~600 pushes.  It
    # is exercised for real in tests/test_lock.py and, with the default, by
    # TestDefaultSettlementWindow.
    env["SEAFILE_TEST_LOCK_SETTLE"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    # git's own tidying after a fetch goes on in the background (not on Windows) and changes the repository under the next command of a test, or under its removal.
    env.update({"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "maintenance.autoDetach", "GIT_CONFIG_VALUE_0": "false", "GIT_CONFIG_KEY_1": "gc.autoDetach", "GIT_CONFIG_VALUE_1": "false"})
    env["GCM_INTERACTIVE"] = "never"          # a credential helper of this machine opens no window: nobody would answer it
    env["PYTHONIOENCODING"] = "utf-8"
    return env


#: Ceiling for one git/helper invocation.  Every e2e command talks to a local
#: stub server, so anything approaching this is a wedge (a hung helper, a
#: protocol deadlock), not slowness -- and under the parallel runner a wedged
#: worker would otherwise hold its slot forever.  Generous, because CI runners
#: can be slow; the point is bounding the infinite, not timing the fast.
_SUBPROCESS_TIMEOUT = 120


def _text_of(output) -> str:
    """TimeoutExpired's captured output may be bytes or str depending on where it stopped."""
    if isinstance(output, bytes):
        return output.decode("utf-8", errors="replace")
    return output or ""


def _run_with_timeout(argv: list[str], cwd, env, check, label: str) -> subprocess.CompletedProcess:
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_SUBPROCESS_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise AssertionError(
            f"{label} hung past {_SUBPROCESS_TIMEOUT}s and was killed -- a "
            f"wedged helper or a protocol deadlock, not a slow server.\n"
            f"--- partial stdout ---\n{_text_of(exc.stdout)}\n"
            f"--- partial stderr ---\n{_text_of(exc.stderr)}"
        ) from exc
    if check and proc.returncode != 0:
        raise AssertionError(
            f"{label} {' '.join(map(str, argv[1:]))} failed (rc={proc.returncode})\n"
            f"--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}"
        )
    return proc


def run_git(args, cwd, env, check: bool = True) -> subprocess.CompletedProcess:
    """Run a git command, capturing output as text."""
    return _run_with_timeout(["git"] + list(args), cwd, env, check, label="git")


def run_helper(args, cwd, env, check: bool = True) -> subprocess.CompletedProcess:
    """Run the helper's own CLI (``git-remote-seafile <args>``).

    The PATH shim is a POSIX shell script, which is awkward to exec directly on
    Windows; invoking the launcher with the same interpreter is equivalent and
    portable.
    """
    bin_dir = Path(env["PATH"].split(os.pathsep)[0])
    launcher = bin_dir / "_grs_launcher.py"
    return _run_with_timeout(
        [sys.executable, str(launcher), *list(args)],
        cwd, env, check, label="git-remote-seafile",
    )


def init_repo(path: Path, env: dict) -> Path:
    """Create an empty repo with a deterministic identity."""
    path.mkdir(parents=True, exist_ok=True)
    run_git(["init", "-q", "-b", "main", "."], path, env)
    run_git(["config", "user.email", "e2e@example.com"], path, env)
    run_git(["config", "user.name", "E2E Tester"], path, env)
    run_git(["config", "core.autocrlf", "false"], path, env)
    # The stub is one in-process server with no concurrent writers, so the
    # settlement re-scan (RemoteLock.acquire) has nothing to settle: it would
    # only add a second to each of the ~25 pushes here.  It is exercised for
    # real in tests/test_lock.py, and once end-to-end in
    # TestDefaultSettlementWindow in tests/test_e2e.py.
    return path


def commit_file(repo: Path, name: str, content: str, message: str, env: dict) -> None:
    (repo / name).write_text(content, encoding="utf-8")
    run_git(["add", "--", name], repo, env)
    # Pass the identity explicitly instead of relying on ambient config.  A
    # clone does not inherit the local user.name/user.email that init_repo()
    # sets, and CI runners have no global identity -- GitHub's macOS images do,
    # which is why this failed only on Linux and Windows.
    run_git(
        [
            "-c", "user.email=e2e@example.com",
            "-c", "user.name=E2E Tester",
            "commit", "-q", "-m", message,
        ],
        repo,
        env,
    )


__all__ = [
    "SeafileStub",
    "make_helper_env",
    "run_git",
    "run_helper",
    "init_repo",
    "commit_file",
    "REPO_ID",
    "REPO_NAME",
]
