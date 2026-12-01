"""What Seafile says to an account a library is shared with (CE; round 24, B10): the owner, the permission, the type, through the library's own sharing.  Run against the CI container only
(``tools/realserver_ci.py``).  It shares one scratch library to a second account (read-write) and to a group the second account is in, and prints what that account sees."""
import json
import os
import pathlib
import sys
import time

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))
sys.path.insert(0, str(_HERE))

import realserver_ci as ci  # noqa: E402
import requests  # noqa: E402

os.environ.setdefault("NO_PROXY", "127.0.0.1")
s = requests.Session()
s.trust_env = False
admin = ci.auth_token(s)
bob_id, bob = ci.create_second_user(s, admin)
H = ci._headers
srv = ci._server()
print("server:", ci.describe_server(s.get(f"{srv}/api2/server-info/", timeout=10).json()))
rid = ci.create_library(s, admin, f"grs-share-{int(time.time())}")


def show(label, resp):
    try:
        body = resp.json()
    except ValueError:
        body = resp.text[:120]
    print(f"  {label}: HTTP {resp.status_code} {json.dumps(body)[:400]}")


print("library:", rid)
print("-- the owner's view")
show("GET /api2/repos/<id>/", s.get(f"{srv}/api2/repos/{rid}/", headers=H(admin), timeout=30))
show("GET /api/v2.1/repos/<id>/", s.get(f"{srv}/api/v2.1/repos/{rid}/", headers=H(admin), timeout=30))
print("-- before sharing: the second account")
show("GET /api2/repos/<id>/", s.get(f"{srv}/api2/repos/{rid}/", headers=H(bob), timeout=30))
print("-- share to the second account (read-write)")
show("PUT shared_items", s.put(f"{srv}/api2/repos/{rid}/dir/shared_items/", params={"p": "/"}, headers=H(admin), data={"share_type": "user", "username": bob_id, "permission": "rw"}, timeout=30))
show("GET /api2/repos/<id>/ as the second account", s.get(f"{srv}/api2/repos/{rid}/", headers=H(bob), timeout=30))
show("GET /api/v2.1/repos/<id>/ as the second account", s.get(f"{srv}/api/v2.1/repos/{rid}/", headers=H(bob), timeout=30))
show("GET /api2/account/info/ as the second account", s.get(f"{srv}/api2/account/info/", headers=H(bob), timeout=30))
resp = s.get(f"{srv}/api2/repos/", headers=H(bob), timeout=30)
rows = [r for r in (resp.json() if resp.status_code == 200 else []) if r.get("id") == rid]
print("  the second account's repo list row:", json.dumps({k: rows[0].get(k) for k in ("type", "owner", "permission", "name")}) if rows else resp.text[:120])
print("-- what the owner sees of the share (who it is shared with)")
show("GET shared_items as the owner", s.get(f"{srv}/api2/repos/{rid}/dir/shared_items/", params={"p": "/", "share_type": "user"}, headers=H(admin), timeout=30))
show("GET shared_items as the second account", s.get(f"{srv}/api2/repos/{rid}/dir/shared_items/", params={"p": "/", "share_type": "user"}, headers=H(bob), timeout=30))
print("-- can the second account write a file?")
up = s.get(f"{srv}/api2/repos/{rid}/upload-link/", params={"p": "/"}, headers=H(bob), timeout=30)
print("  upload-link as the second account: HTTP", up.status_code)
print("-- what the library client says to each account (hidden_history_risk) and who wrote a file")
from git_remote_seafile.client import SeafileClient  # noqa: E402

owner_client = SeafileClient(server_url=srv, token=admin)
bob_client = SeafileClient(server_url=srv, token=bob)
owner_client.mkdir_p(rid, "/t")
owner_client.upload_file(rid, "/t", "f.txt", b"written by the owner", replace=False)
bob_client.upload_file(rid, "/t", "g.txt", b"written by the second account", replace=False)
print("  owner  hidden_history_risk:", owner_client.hidden_history_risk(rid, "objects"))
print("  shared hidden_history_risk:", bob_client.hidden_history_risk(rid, "objects"))
for e in bob_client.list_dir_checked(rid, "/t", fresh=True) or []:
    print("  entry", e.get("name"), "modifier_email:", e.get("modifier_email"), "| modifier_name:", e.get("modifier_name"), "| permission:", e.get("permission"))
print("-- a group")
g = s.post(f"{srv}/api/v2.1/groups/", headers=H(admin), data={"name": f"grs-grp-{int(time.time())}"}, timeout=30)
print("  create group: HTTP", g.status_code, g.text[:160])
requests.delete(f"{srv}/api2/repos/{rid}/", headers=H(admin), timeout=30)
print("scratch library deleted")
