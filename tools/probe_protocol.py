"""probe_protocol.py - measure the server facts the blob store protocol rests on (PLAN_0.12 C0, PROTOCOL.md F1 to F14).

    python tools/probe_protocol.py --server http://127.0.0.1:18801            # a throwaway container
    python tools/probe_protocol.py --server http://127.0.0.1:18802 --json out.json --only F3 F4

It logs in as the container's admin (``GRS_CI_ADMIN_EMAIL`` / ``GRS_CI_ADMIN_PASSWORD``, the defaults of
``tools/realserver_ci.py``), creates a scratch library ``grs-probe-<hex>``, runs each probe in a folder of its own and deletes the
library at the end.  Nothing outside that library is touched.  **Run it only against a throwaway container**: the probes race
renames and deletes on purpose.

Every probe reports what it saw, not what it expected: a fact PROTOCOL.md states and the run contradicts is a finding.  The output is
a table and, with ``--json``, a document a CI leg can keep and compare, so a server upgrade that changes a fact turns a leg red
(the point of C0: Pro and a proxy have never been measured for most of these).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import email.utils
import json
import os
import sys
import time
import uuid
from typing import Any
from urllib.parse import urlparse

import requests


class Server:
    def __init__(self, base: str, email_: str, password: str) -> None:
        self.base = base.rstrip("/")
        self.http = requests.Session()
        self.http.trust_env = False
        response = self.http.post(f"{self.base}/api2/auth-token/", data={"username": email_, "password": password}, timeout=30)
        response.raise_for_status()
        self.headers = {"Authorization": f"Token {response.json()['token']}"}
        info = self.http.get(f"{self.base}/api2/server-info/", timeout=30).json()
        self.version = info.get("version", "?")
        self.edition = "pro" if "seafile-pro" in info.get("features", []) else "ce"
        self.rid = ""

    # -- raw calls -------------------------------------------------------------------------------------------
    def call(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        kwargs.setdefault("timeout", 60)
        return self.http.request(method, f"{self.base}{path}", headers=self.headers, **kwargs)

    def make_library(self) -> None:
        response = self.call("POST", "/api2/repos/", data={"name": f"grs-probe-{uuid.uuid4().hex[:8]}"})
        response.raise_for_status()
        self.rid = response.json()["repo_id"]

    def drop_library(self) -> None:
        if self.rid:
            self.call("DELETE", f"/api2/repos/{self.rid}/")

    def mkdir(self, path: str) -> None:
        self.call("POST", f"/api2/repos/{self.rid}/dir/", params={"p": path}, data={"operation": "mkdir"})

    def upload(self, parent: str, name: str, data: bytes, *, replace: str = "1") -> requests.Response:
        link = self.call("GET", f"/api2/repos/{self.rid}/upload-link/", params={"p": parent}).text.strip().strip('"')
        url = urlparse(link)
        # the link names the server's configured address; the container is reached on its own port
        link = f"{self.base}{url.path}?ret-json=1"
        return self.http.post(link, files={"file": (name, data)}, data={"parent_dir": parent, "replace": replace}, timeout=60)

    def listing(self, path: str, **params: Any) -> list[dict[str, Any]]:
        response = self.call("GET", f"/api2/repos/{self.rid}/dir/", params={"p": path, **params})
        return response.json() if response.status_code == 200 and isinstance(response.json(), list) else []

    def names(self, path: str) -> list[str]:
        return sorted(str(e.get("name")) for e in self.listing(path))

    def rename(self, path: str, new: str) -> requests.Response:
        return self.call("POST", f"/api2/repos/{self.rid}/file/", params={"p": path},
                         data={"operation": "rename", "newname": new}, allow_redirects=False)

    def delete(self, path: str) -> requests.Response:
        return self.call("DELETE", f"/api2/repos/{self.rid}/file/", params={"p": path})


Fact = dict[str, Any]


def fact(fid: str, what: str, result: Any, detail: str = "") -> Fact:
    return {"id": fid, "what": what, "result": result, "detail": detail}


def _folder(server: Server, tag: str) -> str:
    path = f"/{tag}-{uuid.uuid4().hex[:6]}"
    server.mkdir(path)
    return path


# -- the probes -------------------------------------------------------------------------------------------------


def probe_f1(server: Server) -> Fact:
    """A listing shows a file the same client wrote a moment before."""
    folder, misses, trials = _folder(server, "f1"), 0, 40
    for n in range(trials):
        server.upload(folder, f"f{n}.bin", os.urandom(64))
        if f"f{n}.bin" not in server.names(folder):
            misses += 1
    return fact("F1", "listing after write (read-your-writes)", {"trials": trials, "misses": misses})


def probe_f2(server: Server) -> Fact:
    """replace=0 onto a taken name: where does it land, and what does the reply say?"""
    folder = _folder(server, "f2")
    out = {}
    for name in ("a.txt", ".hidden"):
        server.upload(folder, name, b"first")
        reply = server.upload(folder, name, b"second", replace="0")
        out[name] = {"status": reply.status_code, "reply": reply.text[:200], "names": server.names(folder)}
    return fact("F2", "replace=0 onto a taken name", out)


def _race(server: Server, folder: str, calls: list[Any]) -> list[requests.Response]:
    with concurrent.futures.ThreadPoolExecutor(len(calls)) as pool:
        futures = [pool.submit(call) for call in calls]
        return [f.result() for f in futures]


def probe_f3(server: Server, trials: int = 10) -> Fact:
    """A rename-back racing a commit onto the same name."""
    results: list[dict[str, Any]] = []
    for _ in range(trials):
        folder = _folder(server, "f3")
        data = os.urandom(512)
        server.upload(folder, "tomb.gc-1", data)
        server.upload(folder, "temp.part-1", data)
        calls = [lambda f=folder: server.rename(f"{f}/tomb.gc-1", "obj"), lambda f=folder: server.rename(f"{f}/temp.part-1", "obj")]
        replies = _race(server, folder, calls)
        names = server.names(folder)
        results.append({"statuses": [r.status_code for r in replies], "names": names,
                        "copies": [x for x in names if x != "obj"]})
    copies = sum(1 for r in results if r["copies"])
    return fact("F3", "rename-back against a commit onto one name",
                {"trials": trials, "left_a_copy": copies, "both_200": sum(1 for r in results if r["statuses"] == [200, 200] or all(s in (200, 301) for s in r["statuses"]))},
                json.dumps(results[:3]))


def probe_f4(server: Server, trials: int = 10) -> Fact:
    """Two simultaneous renames of one source to two names."""
    results: list[dict[str, Any]] = []
    for _ in range(trials):
        folder = _folder(server, "f4")
        server.upload(folder, "src", os.urandom(256))
        replies = _race(server, folder, [lambda f=folder: server.rename(f"{f}/src", "one"),
                                         lambda f=folder: server.rename(f"{f}/src", "two")])
        results.append({"statuses": sorted(r.status_code for r in replies), "names": server.names(folder)})
    both = sum(1 for r in results if len(r["names"]) == 2)
    return fact("F4", "two simultaneous renames of one source", {"trials": trials, "both_names_exist": both,
                "status_sets": sorted({tuple(r["statuses"]) for r in results})}, json.dumps(results[:3]))


def probe_f5(server: Server) -> Fact:
    """DELETE of a missing name; DELETE of a folder through /file/."""
    folder = _folder(server, "f5")
    missing = server.delete(f"{folder}/nope")
    server.mkdir(f"{folder}/sub")
    server.upload(f"{folder}/sub", "x", b"x")
    tree = server.delete(f"{folder}/sub")
    return fact("F5", "delete of a missing name and of a folder through /file/",
                {"missing": missing.status_code, "folder_via_file": tree.status_code, "folder_gone": "sub" not in server.names(folder)})


def probe_f6(server: Server) -> Fact:
    """A rename of a missing source; a successful rename (not followed)."""
    folder = _folder(server, "f6")
    missing = server.rename(f"{folder}/nope", "x")
    server.upload(folder, "a", b"a")
    done = server.rename(f"{folder}/a", "b")
    return fact("F6", "rename of a missing source; a successful rename", {
        "missing": missing.status_code, "ok": done.status_code, "ok_body": done.text[:80],
        "location": done.headers.get("Location", ""), "location_host_is_request_host": urlparse(done.headers.get("Location", "")).netloc
        == urlparse(server.base).netloc})


def probe_f7(server: Server) -> Fact:
    """A directory id: changes with content under it, not with a write elsewhere; oid= answers "uptodate"."""
    root = _folder(server, "f7")
    server.mkdir(f"{root}/pins")
    server.mkdir(f"{root}/pins/p")
    server.mkdir(f"{root}/blobs")
    server.upload(f"{root}/pins/p", "1.refs", b"one")

    def pid() -> str:
        return next((e.get("id", "") for e in server.listing(root) if e.get("name") == "pins"), "")

    base = pid()
    server.upload(f"{root}/blobs", "x", b"elsewhere")
    after_elsewhere = pid()
    server.upload(f"{root}/pins/p", "2.refs", b"two")
    after_write = pid()
    server.delete(f"{root}/pins/p/2.refs")
    after_delete = pid()
    response = server.call("GET", f"/api2/repos/{server.rid}/dir/", params={"p": f"{root}/pins", "oid": after_delete})
    return fact("F7", "directory id as a change detector", {
        "unchanged_by_a_write_elsewhere": base == after_elsewhere, "changed_by_a_pin_write": base != after_write,
        "back_after_removal": base == after_delete, "oid_status": response.status_code, "oid_body": response.text[:40],
        "oid_header": response.headers.get("oid", "")})


def probe_f8(server: Server) -> Fact:
    """A file id is a content id."""
    folder = _folder(server, "f8")
    server.mkdir(f"{folder}/a")
    server.mkdir(f"{folder}/b")
    server.upload(f"{folder}/a", "x", b"same bytes")
    server.upload(f"{folder}/b", "y", b"same bytes")
    server.upload(f"{folder}/b", "z", b"same bytez")
    ids = {e["name"]: e.get("id") for e in server.listing(f"{folder}/a") + server.listing(f"{folder}/b") if e.get("type") == "file"}
    server.rename(f"{folder}/a/x", "x2")
    renamed = next((e.get("id") for e in server.listing(f"{folder}/a") if e["name"] == "x2"), None)
    return fact("F8", "file id as a content id", {"equal_bytes_equal_id": ids.get("x") == ids.get("y"),
                "other_bytes_other_id": ids.get("x") != ids.get("z"), "stable_across_rename": renamed == ids.get("x")})


def probe_f9(server: Server, count: int = 50) -> Fact:
    """A batch move against single renames."""
    src, dst_batch, dst_single = _folder(server, "f9src"), _folder(server, "f9b"), _folder(server, "f9s")
    names = [f"o{n:03d}" for n in range(count)]
    for name in names:
        server.upload(src, name, os.urandom(32))
    started = time.monotonic()
    response = server.call("POST", "/api/v2.1/repos/sync-batch-move-item/", json={
        "src_repo_id": server.rid, "src_parent_dir": src, "dst_repo_id": server.rid, "dst_parent_dir": dst_batch, "src_dirents": names})
    batch_seconds = time.monotonic() - started
    moved = len(server.names(dst_batch))
    for name in names:
        server.upload(dst_single, f"in-{name}", os.urandom(32))
    started = time.monotonic()
    for name in names:
        server.rename(f"{dst_single}/in-{name}", f"out-{name}")
    single_seconds = time.monotonic() - started
    return fact("F9", "batch move against single renames", {"count": count, "batch_status": response.status_code, "batch_moved": moved,
                "batch_seconds": round(batch_seconds, 3), "single_renames_seconds": round(single_seconds, 3)})


def probe_f7_aba(server: Server) -> Fact:
    """The directory id after a write that is undone, with seconds between the steps (an ABA)."""
    root = _folder(server, "f7b")
    server.mkdir(f"{root}/pins")
    server.mkdir(f"{root}/pins/p")
    server.upload(f"{root}/pins/p", "1.refs", b"one")

    def pid() -> str:
        return next((e.get("id", "") for e in server.listing(root) if e.get("name") == "pins"), "")

    base = pid()
    time.sleep(1.5)
    server.upload(f"{root}/pins/p", "2.refs", b"two")
    added = pid()
    time.sleep(1.5)
    server.delete(f"{root}/pins/p/2.refs")
    time.sleep(1.5)
    return fact("F7b", "directory id after a write that is undone, 1.5 s between steps", {
        "changed_by_the_write": base != added, "back_to_the_first_value": pid() == base})


def probe_f9b(server: Server) -> Fact:
    """A batch move across two source folders, and of a missing source: what does the status prove?"""
    src, dst = _folder(server, "f9m"), _folder(server, "f9d")
    server.mkdir(f"{src}/aa")
    server.mkdir(f"{src}/bb")
    server.upload(f"{src}/aa", "x", b"x")
    server.upload(f"{src}/bb", "y", b"y")

    def move(parent: str, names: list[str]) -> requests.Response:
        return server.call("POST", "/api/v2.1/repos/sync-batch-move-item/", json={
            "src_repo_id": server.rid, "src_parent_dir": parent, "dst_repo_id": server.rid, "dst_parent_dir": dst, "src_dirents": names})

    two = move(src, ["aa/x", "bb/y"])
    missing = move(src, ["nope"])
    return fact("F9b", "a batch move across two source folders, and of a missing source", {
        "two_folders_status": two.status_code, "two_folders_moved": sorted(server.names(dst)),
        "source_still_holds": [sorted(server.names(f"{src}/aa")), sorted(server.names(f"{src}/bb"))],
        "missing_source_status": missing.status_code, "missing_source_body": missing.text[:60]})


def probe_f9c(server: Server, trials: int = 10) -> Fact:
    """Two concurrent batch moves of one source into two folders."""
    both = 0
    for _ in range(trials):
        src, d1, d2 = _folder(server, "f9c"), _folder(server, "f9c1"), _folder(server, "f9c2")
        server.upload(src, "obj", os.urandom(128))

        def move(dst: str, parent: str = src) -> requests.Response:
            return server.call("POST", "/api/v2.1/repos/sync-batch-move-item/", json={
                "src_repo_id": server.rid, "src_parent_dir": parent, "dst_repo_id": server.rid, "dst_parent_dir": dst,
                "src_dirents": ["obj"]})

        _race(server, src, [lambda d=d1: move(d), lambda d=d2: move(d)])
        if "obj" in server.names(d1) and "obj" in server.names(d2):
            both += 1
    return fact("F9c", "two concurrent batch moves of one source", {"trials": trials, "both_copies_exist": both})


def probe_mtime(server: Server) -> Fact:
    """Do a rename and a batch move keep a file's listed mtime?"""
    src, dst = _folder(server, "mt"), _folder(server, "mtd")
    server.upload(src, "a", b"a")
    server.upload(src, "b", b"b")

    def mtime(folder: str, name: str) -> Any:
        return next((e.get("mtime") for e in server.listing(folder) if e.get("name") == name), None)

    before_a, before_b = mtime(src, "a"), mtime(src, "b")
    time.sleep(2.2)
    server.rename(f"{src}/a", "a2")
    server.call("POST", "/api/v2.1/repos/sync-batch-move-item/", json={
        "src_repo_id": server.rid, "src_parent_dir": src, "dst_repo_id": server.rid, "dst_parent_dir": dst, "src_dirents": ["b"]})
    return fact("F-mtime", "rename and batch move keep the listed mtime", {
        "rename_keeps": mtime(src, "a2") == before_a, "move_keeps": mtime(dst, "b") == before_b})


def probe_listing_cost(server: Server, count: int = 200) -> Fact:
    """The recursive listing of files, against one folder listing: shape and cost."""
    root = _folder(server, "lc")
    server.mkdir(f"{root}/pins")
    server.mkdir(f"{root}/pins/p")
    for n in range(count):
        server.upload(f"{root}/pins/p", f"{n:04d}.refs", os.urandom(16))
    started = time.monotonic()
    recursive = server.call("GET", f"/api2/repos/{server.rid}/dir/", params={"p": f"{root}/pins", "recursive": "1", "t": "f"})
    recursive_seconds = time.monotonic() - started
    started = time.monotonic()
    plain = server.listing(f"{root}/pins/p")
    plain_seconds = time.monotonic() - started
    body = recursive.json() if recursive.status_code == 200 else []
    keys = sorted(body[0].keys()) if body and isinstance(body[0], dict) else []
    return fact("F-list", "recursive listing of files, shape and cost", {
        "files": count, "recursive_status": recursive.status_code, "recursive_entries": len(body), "recursive_keys": keys,
        "recursive_seconds": round(recursive_seconds, 3), "one_folder_listing_entries": len(plain), "one_folder_listing_seconds": round(plain_seconds, 3)})


def probe_f14(server: Server) -> Fact:
    """The Date header: resolution and agreement with this machine's clock."""
    stamps = []
    for _ in range(3):
        header = server.http.get(f"{server.base}/api2/ping/", timeout=30).headers.get("Date", "")
        stamps.append((email.utils.parsedate_to_datetime(header).timestamp() if header else 0.0, time.time()))
    return fact("F14", "the Date header", {"seconds_from_local_clock": [round(a - b, 2) for a, b in stamps],
                "whole_seconds": all(a == int(a) for a, _ in stamps)})


PROBES = {"F1": probe_f1, "F2": probe_f2, "F3": probe_f3, "F4": probe_f4, "F5": probe_f5, "F6": probe_f6, "F7": probe_f7, "F8": probe_f8,
          "F7b": probe_f7_aba, "F9": probe_f9, "F9b": probe_f9b, "F9c": probe_f9c, "F-mtime": probe_mtime,
          "F-list": probe_listing_cost, "F14": probe_f14}


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--server", default=os.environ.get("GRS_CI_SEAFILE_SERVER", "http://127.0.0.1"))
    parser.add_argument("--json", metavar="FILE", help="also write the facts as JSON")
    parser.add_argument("--only", nargs="*", metavar="ID", help=f"run only these ({', '.join(PROBES)})")
    args = parser.parse_args(argv)
    server = Server(args.server, os.environ.get("GRS_CI_ADMIN_EMAIL", "ci@grs.invalid"),
                    os.environ.get("GRS_CI_ADMIN_PASSWORD", "grs-ci-admin"))
    server.make_library()
    facts: list[Fact] = []
    try:
        for fid, probe in PROBES.items():
            if args.only and fid not in args.only:
                continue
            try:
                facts.append(probe(server))
            except Exception as exc:          # a probe that fails is a fact too: report it, go on
                facts.append(fact(fid, probe.__doc__ or fid, "PROBE FAILED", f"{type(exc).__name__}: {exc}"))
    finally:
        server.drop_library()
    document = {"server": args.server, "edition": server.edition, "version": server.version,
                "measured": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "facts": facts}
    for f in facts:
        sys.stdout.write(f"{f['id']:7} {f['what']}\n        {json.dumps(f['result'])}\n")
    sys.stdout.write(f"({server.edition} {server.version})\n")
    if args.json:
        with open(args.json, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(document, handle, indent=2, sort_keys=True)
            handle.write("\n")
    return 1 if any(f["result"] == "PROBE FAILED" for f in facts) else 0


if __name__ == "__main__":
    sys.exit(main())
