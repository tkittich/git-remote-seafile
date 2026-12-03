"""The real constants, the real clock (round 26): a delete on a **real server** with the store's shortest wait (2 hours), the real drift (1 hour), and housekeeping `auto`; about three hours.

By default it runs against a throwaway CI container (CE or Pro, see ``tools/realserver_ci.py``: the container's real clock is as real as any, and nothing of yours is touched).  ``GRS_AUTO_REAL=<library
name>`` uses the desktop client's login and one fresh ``grs-realclock-*`` folder of that library instead, and sets the library's history to full (``-1``) for the run, putting the old value back at the end
(also when it fails): only when the question is about that server.  What it checks, in time order:

  1. put two files, ``delete`` one: its undo works at once (``undo``, then ``delete`` again would restart the wait, so the check is ``ls --deleted``);
  2. one hour in (inside the wait): a plain ``status`` runs the housekeeper, and the object is still in ``blobs/`` (nothing is freed early: EARLY);
  3. after ``free-after`` plus the drift: the next daily run (a plain ``status`` runs it once a day; here it is made by hand, three hours after the last): the object is gone from ``blobs/``, no tombstone is left, the other file is
     untouched, ``restore_from_trash`` brings the exact bytes back, and ``undo`` of the deleted file is refused (the window is over).

Run it in the background and read its log: ``python tools/probe_realclock.py > realclock.log 2>&1``."""
import hashlib
import io
import os
import pathlib
import sys
import tempfile
import time

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))
sys.path.insert(0, str(_HERE))

import realserver_ci as ci  # noqa: E402
import requests  # noqa: E402

from git_remote_seafile.blob import cache as cache_mod  # noqa: E402
from git_remote_seafile.blob import overlay as ov  # noqa: E402
from git_remote_seafile.blob import overlay_cli, recover, store  # noqa: E402
from git_remote_seafile.blob import overlay_hk as hk  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

os.environ.setdefault("NO_PROXY", "127.0.0.1")
REAL = os.environ.get("GRS_AUTO_REAL")
session = requests.Session()
session.trust_env = False
if REAL:
    client = SeafileClient()
    rid = next(x["id"] for x in client._json_or_none("/api2/repos/") or [] if x.get("name") == REAL)
    print(time.strftime("%H:%M:%S"), "server:", client.server_url, (client._json_or_none("/api2/server-info/") or {}).get("version"), "| library", REAL, flush=True)
else:
    token = ci.auth_token(session)
    rid = ci.create_library(session, token, f"grs-realclock-{int(time.time())}")
    client = SeafileClient(server_url=ci._server(), token=token)
    print(time.strftime("%H:%M:%S"), "server:", ci.describe_server(session.get(f"{ci._server()}/api2/server-info/", timeout=10).json()), flush=True)
old_history = client.get_history_limit(rid) if REAL else None
work = pathlib.Path(tempfile.mkdtemp(prefix="grs-realclock-"))
ROOT = f"/grs-realclock-{int(time.time())}"
bad = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global bad
    print(f"{time.strftime('%H:%M:%S')}  {'ok  ' if ok else 'FAIL'} {label}{(' (' + str(detail) + ')') if detail else ''}", flush=True)
    bad += 0 if ok else 1


def open_store(_a: str) -> store.Store:
    return store.Store(client, rid, ROOT, cache_mod.Cache(work / "cache"))


home = work / "home"
home.mkdir()
m = overlay_cli.Machine(home=str(home), config_dir=work / "cfg", cwd=lambda: str(home), env={}, label="realclock", open_store=open_store)


def sf(*argv: str) -> "tuple[int, str, str]":
    out, err = io.StringIO(), io.StringIO()
    code = overlay_cli.run(list(argv), m, out, err)
    return code, out.getvalue(), err.getvalue()


def blobs() -> "list[str]":
    out: "list[str]" = []
    for d in client.list_dir_checked(rid, f"{ROOT}/blobs", fresh=True) or []:
        if d.get("type") == "dir":
            out += [f"{d['name']}/{e.get('name')}" for e in (client.list_dir_checked(rid, f"{ROOT}/blobs/{d['name']}", fresh=True) or [])]
    return sorted(out)


try:
    if REAL:
        client.set_history_limit(rid, -1)
    else:
        client.set_history_limit(rid, -1)                                        # a container's library: full history too (the guard needs it)
    st0 = open_store("")
    st0.check_root(create=True)
    st0.lock()                                   # as ``init`` leaves a store it makes (round 34)
    check("init", sf("init", f"seafile://{rid}{ROOT}")[0] == 0)
    check("housekeeping auto", sf("config", "housekeeping", "auto")[0] == 0)
    check("wait 2h", sf("config", "wait", "2h")[0] == 0)
    a, b = home / "a.txt", home / "b.txt"
    a.write_bytes(os.urandom(4096))
    b.write_bytes(os.urandom(4096))
    sha_a = hashlib.sha256(a.read_bytes()).hexdigest()
    check("put both", sf("put", "a.txt", "b.txt")[0] == 0)
    check("delete a.txt", sf("delete", "a.txt", "--yes")[0] == 0)
    st = overlay_cli.OverlayWriter(open_store(""), "check", now=time.time).read_store()
    rec = st.deletes[0]
    free_after = rec.mtime + rec.obj["wait"]
    t_free = free_after + ov.DRIFT
    print(f"{time.strftime('%H:%M:%S')}  the delete was listed at server time {rec.mtime}; free-after {free_after}; bytes may go from {t_free} (+{t_free - client.get_server_time():.0f} s)", flush=True)
    check("the deleted file is listed as undoable", "a.txt" in sf("ls", "--deleted")[1])

    def sleep_until(server_ts: float) -> None:
        while client.get_server_time() < server_ts:
            time.sleep(min(60, max(1, server_ts - client.get_server_time())))
            client._json_or_none("/api2/ping/")                                  # keep the Date offset fresh

    sleep_until(rec.mtime + 3600)
    code, out, err = sf("status")
    check("inside the wait, a plain status runs and frees nothing", code == 0 and sha_a in "".join(blobs()), (out + err).strip()[-120:])
    sleep_until(t_free + 120)
    code, out, err = sf("status")
    print(f"{time.strftime('%H:%M:%S')}  status after the wait: exit {code}; {(out + err).strip()[-200:]}", flush=True)
    # The housekeeper runs at most once a day: the delete's own run (at its end, nothing due yet) was three hours ago, so a plain status does not run it again (the first probe of this kind,
    # 2026-12-02, expected otherwise and failed on that).  The next daily run is what frees the object; it is made here by hand, as the next day's `put`, `delete` or `status` would.
    check("a plain status three hours after the last run does not run the housekeeper again (the daily gate)", sha_a in "".join(blobs()))
    rep = hk.Housekeeper(open_store(""), "realclock", local_now=time.time).report()
    print(f"{time.strftime('%H:%M:%S')}  the next daily run: decided={rep.decided} tombstoned={len(rep.tombstoned)} deleted={len(rep.deleted)} freed={rep.freed_bytes} refused={rep.refused!r} notes={rep.notes}", flush=True)
    names = blobs()
    check("after free-after plus the drift, the object is gone from blobs/ (the walk-away case)", not any(sha_a in n for n in names), names)
    check("no tombstone is left", not any(".gc-" in n for n in names), names)
    check("the other file is untouched", any(hashlib.sha256(b.read_bytes()).hexdigest() in n for n in names))
    ok = recover.restore_from_trash(open_store(""), sha_a)
    body = client.get_file_bytes(rid, f"{ROOT}/blobs/{sha_a[:2]}/{sha_a}") or b""
    check("the server's trash brings the exact bytes back", bool(ok) and hashlib.sha256(body).hexdigest() == sha_a)
    code, out, err = sf("undo", "a.txt")
    check("undo of the deleted file is refused (the window is over)", "too long ago" in (out + err) or code != 0 or "Skipped" in (out + err), (out + err).strip()[-120:])
finally:
    if REAL:
        try:
            client.delete_entry(rid, ROOT)
        finally:
            client.set_history_limit(rid, old_history if old_history is not None else 0)
    else:
        requests.delete(f"{ci._server()}/api2/repos/{rid}/", headers=ci._headers(token), timeout=30)
    print(f"{time.strftime('%H:%M:%S')}  {'history restored to ' + str(old_history) + '; scratch folder' if REAL else 'scratch library'} deleted;", "ALL OK" if not bad else f"{bad} FAILED", flush=True)
sys.exit(1 if bad else 0)
