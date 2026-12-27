"""Take the per-account request limit off a **throwaway** Seafile test container, so the probes run at the speed of the disk, not of the limit.

Seahub (the Seafile web server) allows an account 3,000 requests a minute across all endpoints (``REST_FRAMEWORK`` ``DEFAULT_THROTTLE_RATES`` in its ``settings.py``) and answers 429 above that; a
probe that polls and writes at the same time reaches it, and every 429 stalls a thread up to 10 seconds (2026-12-02: a race probe took 25 minutes a round).  This appends a ``REST_FRAMEWORK``
override to the container's ``seahub_settings.py`` and starts seahub again.  **Only for the CI compose containers** (``grs-realserver-seafile-1``): the real server keeps its limit, and the limit
is something to test the client against (``tests/test_refs_throttle.py``), not to remove from a real library.  It also raises seahub's web worker processes (the image ships 5).  Usage: ``python tools/ci_unthrottle.py [container]``."""
import os
import shutil
import subprocess
import sys
import time

CONTAINER = sys.argv[1] if len(sys.argv) > 1 else "grs-realserver-seafile-1"
DOCKER = shutil.which("docker") or os.path.expandvars(r"%LOCALAPPDATA%\Programs\DockerDesktop\resources\bin\docker.exe")
SETTINGS = "/shared/seafile/conf/seahub_settings.py"
GUNICORN = "/shared/seafile/conf/gunicorn.conf.py"
WORKERS = 10
OVERRIDE = ("\n# throwaway test container only: no per-account request limit (the default is 3000/minute)\n"
            "REST_FRAMEWORK = {'DEFAULT_THROTTLE_RATES': {'ping': '1000000/minute', 'anon': '1000000/minute', 'user': '1000000/minute', 'share_link_zip_task': '1000000/minute'}}\n")


def run(*cmd: str) -> str:
    return subprocess.run([DOCKER, "exec", CONTAINER, "sh", "-c", " ".join(cmd)], capture_output=True, text=True, timeout=300).stdout


def seahub(verb: str) -> str:
    """Its output goes to a file: seahub 14 stays a child of the script and keeps its output open, so a pipe never ends."""
    return run(f"cd /opt/seafile/seafile-server-latest && ./seahub.sh {verb} > /tmp/seahub-{verb}.txt 2>&1 < /dev/null; tail -2 /tmp/seahub-{verb}.txt").strip()


if not CONTAINER.startswith("grs-realserver"):
    sys.exit("refusing: this is for the CI compose containers (grs-realserver-*), not a real server")
if "THROTTLE_RATES" in run("cat", SETTINGS):
    print("the setting is there already; restarting seahub, in case an earlier run stopped before that")
else:
    subprocess.run([DOCKER, "exec", "-i", CONTAINER, "sh", "-c", f"cat >> {SETTINGS}"], input=OVERRIDE, text=True, check=True, timeout=60)
run(f"sed -i 's/^workers = .*/workers = {WORKERS}/' {GUNICORN}")
print(seahub("restart"))      # (on this image a separate stop then start left it down: restart is what works)
for attempt in range(40):
    time.sleep(5)
    if "pong" in run("curl -s -m 5 http://127.0.0.1/api2/ping/"):
        print("seahub is back, without the request limit")
        sys.exit(0)
    if attempt == 12:
        print(seahub("start"))
sys.exit("seahub did not come back: docker exec ... ./seahub.sh start")
