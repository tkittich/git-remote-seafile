"""Does a re-uploaded copy of the same bytes carry the same file id as the original, and does a rename keep it?  (the duplicate rule of slice 3c compares ids; round 23 drill)
Run against the CI container only (``tools/realserver_ci.py``)."""
import os
import pathlib
import sys
import time

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))
sys.path.insert(0, str(_HERE))

import realserver_ci as ci  # noqa: E402
import requests  # noqa: E402

from git_remote_seafile.client import SeafileClient  # noqa: E402

os.environ.setdefault("NO_PROXY", "127.0.0.1")
session = requests.Session()
session.trust_env = False
token = ci.auth_token(session)
rid = ci.create_library(session, token, f"grs-ids-{int(time.time())}")
client = SeafileClient(server_url=ci._server(), token=token)
client.mkdir_p(rid, "/t")
client.upload_file(rid, "/t", "x", b"same-bytes", replace=False)
a = {e["name"]: e for e in client.list_dir_checked(rid, "/t", fresh=True)}
client.rename_entry_result(rid, "/t/x", "x.gc-aaaa")
time.sleep(1)
client.upload_file(rid, "/t", "x", b"same-bytes", replace=False)
b = {e["name"]: e for e in client.list_dir_checked(rid, "/t", fresh=True)}
print("first upload :", {k: (v.get("id"), v.get("size"), v.get("mtime")) for k, v in a.items()})
print("after rename and a second upload:", {k: (v.get("id"), v.get("size"), v.get("mtime")) for k, v in b.items()})
ids = [v.get("id") for v in b.values()]
print("same id:", len(set(ids)) == 1, "| entry keys:", sorted(next(iter(b.values())).keys()))
requests.delete(f"{ci._server()}/api2/repos/{rid}/", headers={"Authorization": f"Token {token}"}, timeout=30)
