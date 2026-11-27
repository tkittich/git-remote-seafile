#!/usr/bin/env python3
"""Time what a Seafile server does after the last chunk of a chunked upload (PLAN_0.12 Part B, round 9 P7).

``client._chunk_verdict`` waits for the server to assemble the file after a last chunk that failed or went unanswered, and sizes that
wait by the upload's total with an **assumed** assembly rate.  This measures the real one: it uploads random files of the given sizes
in the client's own chunks and prints, per size, the time of each chunk's POST.  The last POST's reply comes after the server has
assembled and committed the file, so its latency against the others is the assembly time.

Needs a Seafile server (the CI container's throwaway account) and ``--scratch`` with room for the largest file, which is removed
after each upload together with the library.  Standard library plus ``requests`` and this package.
"""

from __future__ import annotations

import argparse
import os
import statistics
import sys
import time
import uuid

import requests

os.environ.setdefault("SEAFILE_FORCE_FILE_HOST", "1")

GIB = 1024 ** 3


def _random_file(path: str, size: int) -> None:
    with open(path, "wb") as handle:
        left = size
        while left:
            block = min(left, 8 * 1024 * 1024)
            handle.write(os.urandom(block))
            left -= block


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--server", required=True, help="e.g. http://127.0.0.1:8081")
    ap.add_argument("--scratch", required=True, help="a folder with room for the largest file")
    ap.add_argument("--sizes-gib", default="1.5,3", help="comma separated; each at least 1 (smaller is not chunked)")
    ap.add_argument("--user", default="ci@grs.invalid")
    ap.add_argument("--password", default="grs-ci-admin")
    args = ap.parse_args(argv)
    server = args.server.rstrip("/")

    from git_remote_seafile.client import UPLOAD_CHUNK_BYTES, SeafileClient

    token = requests.post(f"{server}/api2/auth-token/", data={"username": args.user, "password": args.password}, timeout=60).json()["token"]
    auth = {"Authorization": f"Token {token}"}
    repo = requests.post(f"{server}/api2/repos/", data={"name": f"grs-probe-assembly-{uuid.uuid4().hex[:8]}"}, headers=auth,
                         timeout=60).json()["repo_id"]
    client = SeafileClient(server_url=server, token=token)
    posts: "list[tuple[float, float]]" = []
    real_post = requests.Session.post

    def timed(self, url, *a, **kw):                                 # type: ignore[no-untyped-def]
        started = time.monotonic()
        try:
            return real_post(self, url, *a, **kw)
        finally:
            if "upload" in str(url) and "upload-link" not in str(url):
                posts.append((started, time.monotonic() - started))

    requests.Session.post = timed                                    # type: ignore[method-assign]
    print(f"chunk size {UPLOAD_CHUNK_BYTES // (1024 * 1024)} MiB")
    try:
        for text in args.sizes_gib.split(","):
            size = int(float(text) * GIB)
            path = os.path.join(args.scratch, f"probe-{uuid.uuid4().hex[:8]}.bin")
            try:
                t0 = time.monotonic()
                _random_file(path, size)
                made = time.monotonic() - t0
                posts.clear()
                t0 = time.monotonic()
                with open(path, "rb") as handle:
                    client.upload_file(repo, "/", os.path.basename(path), handle)
                total = time.monotonic() - t0
                listed = [e for e in client.list_dir(repo, "/") if isinstance(e, dict) and e.get("name") == os.path.basename(path)]
                lat = [d for _, d in posts]
                if not lat:
                    print(f"{text} GiB: no upload POSTs seen")
                    continue
                last, rest = lat[-1], lat[:-1]
                print(f"{text} GiB ({size} bytes): made in {made:.0f} s; uploaded in {total:.1f} s as {len(lat)} POSTs; "
                      f"median other POST {statistics.median(rest) if rest else 0:.2f} s, max other {max(rest) if rest else 0:.2f} s, "
                      f"LAST POST {last:.2f} s ({last / (size / GIB):.2f} s per GiB); listed size "
                      f"{listed[0].get('size') if listed else None}")
                print("   POST seconds: " + ", ".join(f"{d:.1f}" for d in lat))
            finally:
                try:
                    os.remove(path)
                except OSError:
                    pass
    finally:
        requests.Session.post = real_post                            # type: ignore[method-assign]
        requests.delete(f"{server}/api2/repos/{repo}/", headers=auth, timeout=120)
    return 0


if __name__ == "__main__":
    sys.exit(main())
