#!/usr/bin/env python3
"""Measurement: does a server clock step make listed times go backwards? (PROTOCOL.md F25; BLOB_FOR_A_PERSON.md draft 11, `drift`).

A throwaway CE container (tools/probe_proxy_compose.yml) whose ``seaf-server`` runs with ``tools/probe_clock_step_shim.c`` preloaded (no libfaketime in the
image; gcc is there): the shim adds the integer in ``/tmp/ft_offset`` to ``time()``, ``gettimeofday()`` and ``clock_gettime(CLOCK_REALTIME)`` at every call.
Setup (once): copy the shim into the container, ``gcc -shared -fPIC -o /tmp/shim.so /tmp/shim.c -ldl``, ``echo 0 > /tmp/ft_offset``, kill the container's
``seafile-monitor.sh`` and ``seaf-server`` and start ``seaf-server`` again with the same arguments and environment plus ``LD_PRELOAD=/tmp/shim.so``.
Then this script uploads in four phases (offset 0, -10, 0, +5 seconds) and prints each file's listed ``mtime`` against the response's ``Date`` (nginx, not
stepped) and the client clock.  The container name below is the throwaway's; set DOCKER to the docker CLI if it is not on PATH.
"""
import json, os, subprocess, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("OVERLAY_DIRECT", "http://127.0.0.1:8081")
os.environ["OVERLAY_PROXY"] = ""
import probe_overlay_facts as of

DOCKER = os.environ.get("DOCKER", "docker")


def set_offset(sec):
    subprocess.run([DOCKER, "exec", "grs-measure-r9-seafile-1", "sh", "-c", f"echo {sec} > /tmp/ft_offset"], check=True)


c = of.C(of.DIRECT)
repo = of.new_repo(c, "step")
c.mkdir(repo, "/s")
rows = []
for phase, off in (("A", 0), ("B", -10), ("C", 0), ("D", 5)):
    set_offset(off)
    time.sleep(0.5)
    for i in range(4):
        r, t0, t1 = of.C.upload(c, repo, "/s", f"{phase}{i}", b"x")
        from email.utils import parsedate_to_datetime
        date = parsedate_to_datetime(r.headers["Date"]).timestamp()
        lr, ents = c.ls(repo, "/s", nonce=True)
        mt = next(e["mtime"] for e in ents if e["name"] == f"{phase}{i}")
        rows.append((phase, off, i, int(t1), int(date), mt, mt - int(date), mt - int(t1)))
        time.sleep(1.1)
set_offset(0)
print("phase offset i client_after nginx_Date listed_mtime  mtime-Date  mtime-client")
for r in rows:
    print(*r)
mts = [r[5] for r in rows]
print("listed times in commit order:", mts)
print("decreases in commit order:", sum(1 for a, b in zip(mts, mts[1:]) if b < a), "of", len(mts) - 1)
# the listing as a person sees it: sort by mtime
ents = c.ls(repo, "/s", nonce=True)[1]
print("listing order by mtime:", [e["name"] for e in sorted(ents, key=lambda e: e["mtime"])])
