#!/usr/bin/env python3
"""Measurement M12 of round 15 (PROTOCOL.md F28): a write whose answer is lost, behind a proxy that retries.

A throwaway server (CE :8081 by default, ``OVERLAY_DIRECT``).  A small proxy in this script forwards every request; for an upload (POST under /seafhttp/upload-api/)
it can **forward it, discard the answer and forward the same request again** (what nginx's ``proxy_next_upstream`` does when the answer is lost), or **forward it,
discard the answer and drop the connection** (the client retries by itself).  What is in the folder afterwards: names, sizes, listed times, and what the second
answer said.  This is the lost write the models call ``lost`` (a write reported failed that landed) and the duplicate a layer or a pending file can have.
"""
import http.server
import json
import os
import socketserver
import sys
import threading
import time
import uuid

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import probe_overlay_facts as of

UP = of.DIRECT
MODE = {"m": "retry"}          # retry | drop | pass
SEEN = []


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _fwd(self, body):
        h = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "connection")}
        return requests.request(self.command, UP + self.path, headers=h, data=body, timeout=120, allow_redirects=False)

    def handle_any(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        is_upload = self.command == "POST" and "/seafhttp/upload-api/" in self.path
        r = self._fwd(body)
        if is_upload and MODE["m"] in ("retry", "drop"):
            SEEN.append(("first", r.status_code, r.text[:80]))
            if MODE["m"] == "drop":
                self.close_connection = True
                self.connection.close()
                return
            r = self._fwd(body)                                  # the proxy's retry: the first answer never reached it
            SEEN.append(("retry", r.status_code, r.text[:80]))
        self.send_response(r.status_code)
        for k, v in r.headers.items():
            if k.lower() not in ("transfer-encoding", "content-length", "connection", "content-encoding"):
                self.send_header(k, v)
        data = r.content
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PUT = do_DELETE = handle_any


class S(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def listing(c, repo, p):
    return sorted((e["name"], e["size"], e["mtime"]) for e in c.ls(repo, p, nonce=True)[1])


def main():
    srv = S(("127.0.0.1", 0), H)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    via = of.C(f"http://127.0.0.1:{port}")
    direct = of.C(UP)
    out = {}
    for label, mode, replace in (("proxy retries, replace=0", "retry", 0), ("proxy retries, replace=1", "retry", 1),
                                 ("answer dropped, client retries, replace=0", "drop", 0), ("answer dropped, client retries, replace=1", "drop", 1)):
        MODE["m"] = mode
        SEEN.clear()
        repo = of.new_repo(direct, "retry")
        direct.mkdir(repo, "/s")
        body = b"first-bytes"
        t0 = time.time()
        try:
            r, _, _ = of.C.upload(via, repo, "/s", "obj", body, replace=replace)
            first = [r.status_code, r.text[:80]]
        except Exception as e:                                   # the dropped answer: a connection error
            first = ["error", type(e).__name__]
        after_first = listing(direct, repo, "/s")
        second = None
        if mode == "drop":
            time.sleep(1.2)
            MODE["m"] = "pass"
            r, _, _ = of.C.upload(via, repo, "/s", "obj", body, replace=replace)       # the client's own retry
            second = [r.status_code, r.text[:80]]
        out[label] = {"client_saw": first, "proxy_saw": list(SEEN), "listing_after_first_attempt": after_first, "client_retry": second,
                      "listing_final": listing(direct, repo, "/s"), "t0": int(t0)}
        print(label, json.dumps(out[label]), flush=True)
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
