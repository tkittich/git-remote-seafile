"""Review r47: is "the unnumbered name goes to exactly one upload, and its bytes never change" true?  Against a **throwaway** container (CE or Pro).

    python tools/probe_write_once.py [TRIALS]      # TRIALS per writer count (2, 4, 8), default 1000; then 100 through a proxy that retries every upload

Each trial: N writers upload different bytes to one new name with ``replace=0`` at the same moment.  Counted: replies that named the unnumbered file (0, 1 or more), whether the bytes then read at the
name are those of a writer told that name, whether every writer's bytes are still somewhere, and at the end whether any unnumbered file changed since it was first read.  Never point it at a real server."""
import collections
import os
import pathlib
import sys
import threading
import time

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))
sys.path.insert(0, str(_HERE))

import probe_retry_proxy as proxy  # noqa: E402
import realserver_ci as ci  # noqa: E402
import requests  # noqa: E402

from git_remote_seafile.client import SeafileClient  # noqa: E402

os.environ.setdefault("NO_PROXY", "127.0.0.1,127.0.0.2")
srv = ci._server()
assert srv.startswith("http://127.0.0."), srv
admin = requests.Session()
admin.trust_env = False
token = ci.auth_token(admin)
rid = ci.create_library(admin, token, f"grs-once-{int(time.time())}")
client = SeafileClient(server_url=srv, token=token)
TRIALS = int(sys.argv[1]) if sys.argv[1:] else 1000
FOLDER = "/once"


def link() -> str:
    r = admin.get(f"{srv}/api2/repos/{rid}/upload-link/", params={"p": FOLDER}, headers=ci._headers(token), timeout=60)
    return r.json()


def upload(session: requests.Session, url: str, name: str, body: bytes) -> "str | None":
    r = session.post(url + "?ret-json=1", data={"parent_dir": FOLDER, "replace": "0"}, files={"file": (name, body)}, timeout=120)
    try:
        return r.json()[0]["name"] if r.status_code == 200 else None
    except (ValueError, KeyError, IndexError):
        return None


def read(name: str) -> "bytes | None":
    return client.get_file_bytes(rid, f"{FOLDER}/{name}")


def round_of(label: str, writers: int, trials: int, via: "str | None" = None) -> "dict[str, bytes]":
    sessions = [requests.Session() for _ in range(writers)]
    for s in sessions:
        s.trust_env = False
    links = [link() for _ in range(writers)]
    if via:
        links = [via + url[url.index("/seafhttp/"):] for url in links]
    seen: "dict[str, bytes]" = {}
    tally: "collections.Counter[str]" = collections.Counter()
    for n in range(trials):
        name = f"{label}-{writers}-{n:05d}"
        bodies = [f"{name} writer {i} {os.urandom(8).hex()}".encode() for i in range(writers)]
        told: "list[str | None]" = [None] * writers
        gate = threading.Barrier(writers)

        def one(i: int) -> None:
            gate.wait()
            told[i] = upload(sessions[i], links[i], name, bodies[i])

        threads = [threading.Thread(target=one, args=(i,)) for i in range(writers)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        held = read(name)
        winners = [i for i, said in enumerate(told) if said == name]
        tally[f"replies naming the plain name: {len(winners)}"] += 1
        tally["a reply missing or failed"] += sum(said is None for said in told)
        if held is None:
            tally["BAD nothing at the plain name"] += 1
            continue
        seen[name] = held
        if held not in bodies:
            tally["BAD the plain name holds nobody's bytes"] += 1
        if winners and not via and held not in [bodies[i] for i in winners]:
            tally["BAD a writer told the plain name does not hold it"] += 1
        if not via and n % 20 == 0:
            others = {read(said) for said in told if said and said != name}
            if not set(bodies) <= others | {held}:
                tally["BAD some writer's bytes are gone (sampled)"] += 1
    print(f"{label}, {writers} writers, {trials} trials: " + "; ".join(f"{k} = {v}" for k, v in sorted(tally.items())), flush=True)
    return seen


try:
    print("server:", ci.describe_server(admin.get(f"{srv}/api2/server-info/", timeout=10).json()))
    client.mkdir_p(rid, FOLDER)
    seen: "dict[str, bytes]" = {}
    for writers in (2, 4, 8):
        seen.update(round_of("direct", writers, TRIALS))
    proxy.UP = srv
    proxy.MODE["m"] = "retry"
    server = proxy.S(("127.0.0.1", 0), proxy.H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    seen.update(round_of("retrying-proxy", 2, 100, via=f"http://127.0.0.1:{server.server_address[1]}"))
    server.shutdown()
    changed = sum(read(name) != body for name, body in list(seen.items())[::7])
    print(f"stability: {changed} of {len(seen) // 7 + 1} re-read plain names differ from their first read")
finally:
    ci.delete_library(admin, token, rid)
    print("scratch library deleted")
