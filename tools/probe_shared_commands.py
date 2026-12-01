"""The commands as two accounts of one library (CE and Pro; round 24, B10): the owner puts, the library is shared read-write to a second account that runs ``init``, ``put`` and ``get``;
then the share becomes read-only.  ``python tools/probe_shared_commands.py group`` shares to a **group** the second account belongs to instead of to the account itself.  Run against the CI
container only (``tools/realserver_ci.py``).  Prints what each command said."""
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
GROUP = len(sys.argv) > 1 and sys.argv[1] == "group"
group_id = None
if GROUP:
    g = s.post(f"{srv}/api/v2.1/groups/", headers=H(admin), data={"name": f"grs-team-{int(time.time())}"}, timeout=30)
    group_id = g.json().get("id")
    print("  create group:", g.status_code, "id", group_id)
    mem = s.post(f"{srv}/api/v2.1/groups/{group_id}/members/", headers=H(admin), data={"email": bob_id}, timeout=30)
    print("  add the second account to the group:", mem.status_code, mem.text[:120])
    sh = s.put(f"{srv}/api2/repos/{rid}/dir/shared_items/", params={"p": "/"}, headers=H(admin), data={"share_type": "group", "group_id": group_id, "permission": "rw"}, timeout=30)
    print("  share the library to the group (rw):", sh.status_code, sh.text[:160])
    basic = s.get(f"{srv}/api2/repos/{rid}/", headers=H(bob), timeout=30)
    detail = s.get(f"{srv}/api/v2.1/repos/{rid}/", headers=H(bob), timeout=30)
    print("  the member sees /api2/repos/<id>/:", basic.status_code, {k: basic.json().get(k) for k in ("type", "owner", "permission")} if basic.status_code == 200 else basic.text[:100])
    print("  the member sees the v2.1 detail:", detail.status_code, {k: detail.json().get(k) for k in ("owner_email", "permission", "is_admin")} if detail.status_code == 200 else detail.text[:100])
    rows = [r for r in (s.get(f"{srv}/api2/repos/", headers=H(bob), timeout=30).json() or []) if r.get("id") == rid]
    print("  the member's repo list row:", {k: rows[0].get(k) for k in ("type", "owner", "permission")} if rows else None)
else:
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
if GROUP:
    ro = s.post(f"{srv}/api2/repos/{rid}/dir/shared_items/", params={"p": "/", "share_type": "group", "group_id": group_id}, headers=H(admin), data={"permission": "r"}, timeout=30)
else:
    ro = s.post(f"{srv}/api2/repos/{rid}/dir/shared_items/", params={"p": "/", "share_type": "user", "username": bob_id}, headers=H(admin), data={"permission": "r"}, timeout=30)
print("  set read-only:", ro.status_code)
time.sleep(2)
(bhome / "docs" / "b.txt").write_bytes(b"bob's second file")
say("bob put after the share became read-only", sf(bobm, "put", "docs/b.txt"))
say("bob ls (reading still works)", sf(bobm, "ls"))
requests.delete(f"{srv}/api2/repos/{rid}/", headers=H(admin), timeout=30)
print("scratch library deleted")
