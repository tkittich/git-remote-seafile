"""The commands as two accounts of one library (CE and Pro; round 24, B10): the owner puts, the library is shared read-write to a second account that runs ``init``, ``put`` and ``get``;
then the share becomes read-only.  Run against the CI container only (``tools/realserver_ci.py``).  Prints what each command said."""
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

from git_remote_seafile.blob import overlay_cli, store  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

os.environ.setdefault("NO_PROXY", "127.0.0.1")
s = requests.Session()
s.trust_env = False
admin = ci.auth_token(s)
bob_id, bob = ci.create_second_user(s, admin)
H, srv = ci._headers, ci._server()
rid = ci.create_library(s, admin, f"grs-shared-cmds-{int(time.time())}")
print("server:", ci.describe_server(s.get(f"{srv}/api2/server-info/", timeout=10).json()))


def machine(token, label):
    home = pathlib.Path(os.path.realpath(tempfile.mkdtemp(prefix=f"grs-{label}-home-")))
    cfg = pathlib.Path(tempfile.mkdtemp(prefix=f"grs-{label}-cfg-"))
    client = SeafileClient(server_url=srv, token=token)
    st = store.Store(client, rid, "/shared", None)
    m = overlay_cli.Machine(home=str(home), config_dir=cfg, cwd=lambda: str(home), env={}, label=label, open_store=lambda address: st, now=time.time, confirm=lambda q: True)
    return m, home


def sf(m, *argv):
    out, err = io.StringIO(), io.StringIO()
    code = overlay_cli.run(list(argv), m, out, err)
    return code, out.getvalue().strip(), err.getvalue().strip()


def say(label, res):
    code, out, err = res
    print(f"  {label}: exit {code}")
    for line in (out + "\n" + err).strip().splitlines():
        print("     ", line[:230])


alice, ahome = machine(admin, "alice")
(ahome / "docs").mkdir()
(ahome / "docs" / "a.txt").write_bytes(b"alice's version")
say("alice init", sf(alice, "init", "seafile://lib/shared"))
say("alice put", sf(alice, "put", "docs/a.txt"))
s.put(f"{srv}/api2/repos/{rid}/dir/shared_items/", params={"p": "/"}, headers=H(admin), data={"share_type": "user", "username": bob_id, "permission": "rw"}, timeout=30)
time.sleep(2)
bobm, bhome = machine(bob, "bob")
say("alice status (the library is shared now)", sf(alice, "status"))
say("bob init", sf(bobm, "init", "seafile://lib/shared"))
(bhome / "docs").mkdir()
(bhome / "docs" / "a.txt").write_bytes(b"bob's version")
say("bob put docs/a.txt (replaces alice's)", sf(bobm, "put", "docs/a.txt"))
(ahome / "docs" / "a.txt").unlink()
say("alice get docs/a.txt", sf(alice, "get", "docs/a.txt"))
print("  alice's file now says:", (ahome / "docs" / "a.txt").read_bytes() if (ahome / "docs" / "a.txt").exists() else None)
print("  set read-only:", s.post(f"{srv}/api2/repos/{rid}/dir/shared_items/", params={"p": "/", "share_type": "user", "username": bob_id}, headers=H(admin), data={"permission": "r"}, timeout=30).status_code)
time.sleep(2)
(bhome / "docs" / "b.txt").write_bytes(b"bob's second file")
say("bob put after the share became read-only", sf(bobm, "put", "docs/b.txt"))
say("bob ls (reading still works)", sf(bobm, "ls"))
requests.delete(f"{srv}/api2/repos/{rid}/", headers=H(admin), timeout=30)
print("scratch library deleted")
