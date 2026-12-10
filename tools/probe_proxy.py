#!/usr/bin/env python3
"""Measure how a caching proxy in front of Seafile treats directory listings (PROTOCOL.md F16, round 9 questions).

The questions the protocol model left open, each answered by a request and not by an argument:

* **M1 same folder:** after a write, does a listing of the *same* URL still show the old folder (a cached answer)?
* **M2 other folder:** after a write to ``pins/``, does a cached listing of ``blobs/<xx>/`` stay stale (so a ``put --pin`` cannot
  rely on its pin write to freshen the listing it decides from)?
* **M3 nonce:** does an extra ``&_=<nonce>`` query parameter defeat a URL-keyed cache (Seafile ignores unknown parameters)?
* **M4 ``oid=``:** ``dir/?p=..&oid=<id>`` answers ``"uptodate"`` when the folder still has that id; can a cache answer it from *before*
  the folder changed?
* **M5 ``oid`` header:** does a plain listing carry the folder's own id in an ``oid`` response header (so a reader can compare it with
  the id it was given)?  And is a listing's id the id its parent's entry gave?

It needs a Seafile server on ``--direct`` and a proxy on ``--proxy`` that forwards to it.  ``tools/probe_proxy_compose.yml`` and ``tools/probe_proxy_nginx.conf``
(run ``docker compose -f tools/probe_proxy_compose.yml up -d`` from ``tools/``: a throwaway CE container on :8081, an nginx on :8088 that caches
listings for 60 s whatever the server says, and a second one on :8089 whose cache key ignores the nonce) are the setup of the round 9 measurement.  The account is the CI container's throwaway one.  Standard library plus ``requests``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from typing import Any

import requests

os.environ.setdefault("SEAFILE_FORCE_FILE_HOST", "1")          # the container's links name port 80: use the address we were given


def _entries(resp: requests.Response) -> "list[dict]":
    try:
        data = resp.json()
    except ValueError:
        return []
    return data if isinstance(data, list) else []


def listing(base: str, token: str, repo: str, path: str, extra: str = "") -> "dict":
    resp = requests.get(f"{base}/api2/repos/{repo}/dir/?p={path}{extra}", headers={"Authorization": f"Token {token}"}, timeout=60)
    body = resp.text.strip()
    return {
        "status": resp.status_code,
        "x_cache": resp.headers.get("X-Cache", "-"),
        "oid_header": resp.headers.get("oid"),
        "headers": sorted(resp.headers),
        "names": sorted(str(e.get("name")) for e in _entries(resp)),
        "ids": {str(e.get("name")): e.get("id") for e in _entries(resp)},
        "body": body[:80] if not _entries(resp) else "",
    }


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--direct", required=True, help="the server itself, e.g. http://127.0.0.1:8081")
    ap.add_argument("--proxy", required=True, help="the caching proxy in front of it, e.g. http://127.0.0.1:8088")
    ap.add_argument("--blind-proxy", default=None, help="a second proxy whose cache key ignores the nonce (M6)")
    ap.add_argument("--user", default="ci@grs.invalid")
    ap.add_argument("--password", default="grs-ci-admin")
    ap.add_argument("--json", action="store_true", help="print the raw measurements as one JSON document")
    args = ap.parse_args(argv)
    direct, proxy = args.direct.rstrip("/"), args.proxy.rstrip("/")

    from git_remote_seafile.client import SeafileClient

    token = requests.post(f"{direct}/api2/auth-token/", data={"username": args.user, "password": args.password},
                          timeout=60).json()["token"]
    created = requests.post(f"{direct}/api2/repos/", data={"name": f"grs-probe-proxy-{uuid.uuid4().hex[:8]}"},
                            headers={"Authorization": f"Token {token}"}, timeout=60)
    repo = created.json()["repo_id"]
    info = requests.get(f"{direct}/api2/server-info/", timeout=30).json()
    via_proxy = SeafileClient(server_url=proxy, token=token)           # every write goes through the proxy, as a client behind one would
    out: "dict[str, Any]" = {"server": info.get("version"), "edition": info.get("features")}

    # M1: the same URL after a write
    via_proxy.mkdir_p(repo, "/a")
    via_proxy.upload_file(repo, "/a", "first", b"1", replace=True)
    before = listing(proxy, token, repo, "/a")
    via_proxy.upload_file(repo, "/a", "second", b"2", replace=True)
    again = listing(proxy, token, repo, "/a")
    truth = listing(direct, token, repo, "/a")
    out["M1"] = {"first_listing": before["names"], "same_url_after_write": again["names"], "x_cache": again["x_cache"], "truth": truth["names"],
                 "stale": again["names"] != truth["names"]}

    # M2: a write to pins/ and a cached listing of blobs/<xx>/
    via_proxy.mkdir_p(repo, "/blobs/ab")
    via_proxy.mkdir_p(repo, "/pins/keep")
    via_proxy.upload_file(repo, "/blobs/ab", "X", b"x", replace=True)
    warmed = listing(proxy, token, repo, "/blobs/ab")
    via_proxy.upload_file(repo, "/pins/keep", "r1.refs", b"sha256:ab\n", replace=True)
    after_pin = listing(proxy, token, repo, "/blobs/ab")
    requests.delete(f"{direct}/api2/repos/{repo}/file/?p=/blobs/ab/X", headers={"Authorization": f"Token {token}"}, timeout=60)
    still = listing(proxy, token, repo, "/blobs/ab")
    out["M2"] = {"warmed": warmed["names"], "after_a_pin_write": after_pin["names"], "x_cache_after_pin": after_pin["x_cache"],
                 "after_the_object_was_removed": still["names"], "x_cache_after_removal": still["x_cache"],
                 "truth": listing(direct, token, repo, "/blobs/ab")["names"]}

    # M3: a nonce
    nonce = f"&_={uuid.uuid4().hex}"
    fresh = listing(proxy, token, repo, "/blobs/ab", nonce)
    out["M3"] = {"with_a_nonce": fresh["names"], "x_cache": fresh["x_cache"], "fresh": fresh["names"] == out["M2"]["truth"]}

    # M4: oid=
    parent = listing(direct, token, repo, "/")
    pins_id = parent["ids"].get("pins")
    first = listing(proxy, token, repo, "/pins", f"&oid={pins_id}")
    via_proxy.upload_file(repo, "/pins/keep", "r2.refs", b"sha256:cd\n", replace=True)          # the folder changes
    second = listing(proxy, token, repo, "/pins", f"&oid={pins_id}")              # the same URL: asks "has it changed?"
    nonced = listing(proxy, token, repo, "/pins", f"&oid={pins_id}&_={uuid.uuid4().hex}")
    out["M4"] = {"id_given": pins_id, "first_answer": first["body"] or first["names"], "first_x_cache": first["x_cache"],
                 "after_the_folder_changed": second["body"] or second["names"], "second_x_cache": second["x_cache"],
                 "same_with_a_nonce": nonced["body"] or nonced["names"], "nonce_x_cache": nonced["x_cache"],
                 "cache_said_unchanged_after_a_change": (second["body"] or "").strip('"') == "uptodate"}

    # M5: the oid response header
    plain = listing(direct, token, repo, "/pins")
    deeper = listing(direct, token, repo, "/pins/keep")
    now_parent = listing(direct, token, repo, "/")
    now_pins = listing(direct, token, repo, "/pins")
    out["M5"] = {"plain_listing_headers": plain["headers"], "oid_header_on_pins": plain["oid_header"],
                 "oid_header_on_pins_keep": deeper["oid_header"], "parent_entry_id_of_pins": now_parent["ids"].get("pins"),
                 "header_equals_parent_entry": plain["oid_header"] == now_parent["ids"].get("pins") if plain["oid_header"] else None,
                 "pins_keep_entry_id_in_pins": now_pins["ids"].get("keep"),
                 "header_of_keep_equals_entry": deeper["oid_header"] == now_pins["ids"].get("keep") if deeper["oid_header"] else None}

    if args.blind_proxy:
        # M6: a cache that ignores the nonce hands back a stale child; the child's ``oid`` header names the old folder, so
        # comparing it with the id the (fresh) parent entry gave catches it
        blind = args.blind_proxy.rstrip("/")
        via_proxy.mkdir_p(repo, "/q/sub")
        via_proxy.upload_file(repo, "/q/sub", "one", b"1", replace=True)
        warmed = listing(blind, token, repo, "/q/sub", f"&_={uuid.uuid4().hex}")
        via_proxy.upload_file(repo, "/q/sub", "two", b"2", replace=True)
        stale = listing(blind, token, repo, "/q/sub", f"&_={uuid.uuid4().hex}")                  # a new nonce, the same cache entry
        fresh_parent = listing(direct, token, repo, "/q")                                         # the parent, read where the nonce works
        entry_id = fresh_parent["ids"].get("sub")
        out["M6"] = {"warmed": warmed["names"], "child_after_a_write_with_a_new_nonce": stale["names"], "x_cache": stale["x_cache"],
                     "child_oid_header": stale["oid_header"], "id_the_fresh_parent_gave": entry_id,
                     "the_header_comparison_catches_it": stale["oid_header"] != entry_id}

    requests.delete(f"{direct}/api2/repos/{repo}/", headers={"Authorization": f"Token {token}"}, timeout=60)      # our own library
    if args.json:
        print(json.dumps(out, indent=2, sort_keys=True))
    else:
        for key, value in out.items():
            print(f"{key}: {json.dumps(value, sort_keys=True)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
