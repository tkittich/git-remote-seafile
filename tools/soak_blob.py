"""soak_blob.py - several sfblob processes on one store, with random kills and injected faults, then an oracle (PLAN_0.12 D2).

    python tools/soak_blob.py --seconds 120 --workers 4 --seed 1          # against the in-process stub
    python tools/soak_blob.py --server http://127.0.0.1:18801 --library <name> --seconds 3600   # a throwaway container

Each worker is a loop that runs the real command line (``python -m git_remote_seafile.blob.cli``) as a subprocess: ``put`` (bare, with
``--pin``, ``-r``), ``pin``, ``get``, ``cat``, ``get --from``, ``verify`` (also ``--deep``), ``gc``, ``cache --clear``.  A random
fraction of the subprocesses is killed (SIGKILL) at a random moment, so an outcome is "unknown", and against the stub the controller
sets one-shot faults (a body stored one byte long, a refused upload).  Without ``--gc-actor`` nothing is unpinned, so the oracle is simple.

With ``--gc-actor`` (round 9) a thread plays the part of ``gc`` as PROTOCOL.md section 4 and 9 specify it, **on the real server, beside the
workers**: run file first, witness, pins read through the freshness chain, unpinned objects renamed to tombstones, the re-read and
rename-back (``recover``), the done file (or a death before it, ``--die``), and in a later cycle the delete of a finished run's tombstones
that no pin names, a grace after its done file, and the adoption of a dead run's.  Workers also ``unpin``.  ``--proxy`` sends the workers'
commands through a caching proxy (``tools/probe_proxy_compose.yml``: :8088 keys on the URL, :8089 ignores the nonce) while the actor and the
oracle go straight to the server.  The oracle then also requires: **every object a pin that still exists names is in the store after
``gc --recover``, unless the ``put --pin`` that made it was killed or failed.**  This is the loss the model says the rules prevent.

After the workers stop, the oracle checks what must be true however the run went:
  1. ``verify --deep`` is clean: every object in the store hashes to its name and is listed at its size;
  2. every ``put`` that exited 0 left its object in the store (and every ``put --pin`` that exited 0 left its pin);
  3. ``gc`` names no pinned object as missing except one whose ``put --pin`` was killed or failed (a pin may name what was
     never uploaded: the unfinished batch of PROTOCOL.md);
  4. a fresh cache gets back byte-identical copies of a sample of the objects;
  5. every file in every worker's cache hashes to its name;
  6. no traceback on any worker's standard error.
The seed fixes the corpus and the schedule; kill times are random, so a failure is replayed approximately (the ledger says what ran).
Exit status 1 when the oracle finds anything.  It is the test that finds what a review cannot, and costs only machine time.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT))

EDGE_SIZES = [0, 1, 2, 4095, 4096, 4098, 24578, 100_000]


def corpus(folder: Path, rng: random.Random, files: int = 40) -> "list[Path]":
    """Files of mixed sizes, 30 % of them sharing content with another (the same object under two names)."""
    folder.mkdir(parents=True, exist_ok=True)
    pool = [rng.randbytes(rng.choice(EDGE_SIZES + [rng.randint(0, 3 * 1024 * 1024) // 8])) for _ in range(12)]
    made = []
    for n in range(files):
        data = rng.choice(pool) if rng.random() < 0.3 else rng.randbytes(rng.choice(EDGE_SIZES + [rng.randint(0, 600_000)]))
        path = folder / f"f{n:03d}.bin"
        path.write_bytes(data)
        made.append(path)
    return made


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Soak:
    def __init__(self, args: argparse.Namespace, work: Path, server: str, store_url: str) -> None:
        self.args, self.work, self.server, self.store = args, work, server, store_url
        self.rng = random.Random(args.seed)
        self.files = corpus(work / "corpus", self.rng)
        self.lock = threading.Lock()
        self.ledger = (work / "ledger.jsonl").open("a", encoding="utf-8")
        self.stderr_seen: "list[str]" = []
        self.failures: "list[str]" = []          # the first commands that failed for a reason other than a kill, for the summary
        self.put_ok: "dict[str, str]" = {}          # sha256 -> path, for a put that exited 0
        self.pin_ok: "set[str]" = set()          # shas whose put --pin exited 0
        self.maybe_missing: "set[str]" = set()          # shas of a put --pin that was killed or failed
        self.deadline = time.monotonic() + args.seconds
        self.gc_log: "list[str]" = []          # what the gc actor did, for the summary
        self.gc_deleted: "set[str]" = set()          # shas the gc actor deleted (a finished run's tombstone that no pin named)
        self.person_broken: "set[str]" = set()          # shas the person deleted or renamed away (excused by the oracle)
        self.person_log: "list[str]" = []
        self.person_counts = {"deleted": 0, "copied": 0, "renamed": 0}
        self.gc_counts = {"paused": 0, "cycles": 0, "tombstoned": 0, "recovered": 0, "deleted": 0, "adopted": 0, "died": 0, "not_fresh": 0}

    def env(self, worker: int, direct: bool = False) -> "dict[str, str]":
        env = dict(os.environ)
        env.update({"SEAFILE_TOKEN": os.environ.get("SEAFILE_TOKEN", "t"), "SEAFILE_SERVER": self.server if direct else (self.args.proxy or self.server),
                    "SFBLOB_CACHE": str(self.work / f"cache{worker}"), "SFBLOB_STORE": self.store if direct or not self.args.proxy else self.store.replace(self.server, self.args.proxy.rstrip("/"), 1), "SFBLOB_LOG": "off",
                    "PYTHONPATH": str(ROOT), "SEAFILE_FORCE_FILE_HOST": "1"})          # a container on a port other than 80
        env.pop("HTTP_PROXY", None)
        env.pop("HTTPS_PROXY", None)
        return env

    def run(self, worker: int, argv: "list[str]", rng: random.Random, kill: bool, direct: bool = False) -> "tuple[int | None, str, str]":
        env = self.env(worker, direct)
        by_request = kill and self.args.kill_requests and rng.random() < 0.6          # most kills land at a chosen request, not a timer
        if by_request:
            env["SOAK_KILL_AT"] = str(rng.randint(1, 40))
            env["SOAK_KILL_WHEN"] = rng.choice(["before", "after"])
        proc = subprocess.Popen([sys.executable, str(ROOT / "tools" / "soak_child.py"), *argv], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=self.work)
        killed = False
        if by_request:
            raw_out, raw_err = proc.communicate(timeout=300)
            killed = proc.returncode == 137
        elif kill:
            try:
                raw_out, raw_err = proc.communicate(timeout=rng.uniform(0.1, 1.5))
            except subprocess.TimeoutExpired:
                proc.kill()
                killed = True
                raw_out, raw_err = proc.communicate()
        else:
            raw_out, raw_err = proc.communicate(timeout=300)
        out, err = raw_out.decode("utf-8", "replace"), raw_err.decode("utf-8", "replace")          # `cat` writes bytes
        with self.lock:
            self.ledger.write(json.dumps({"t": round(time.time(), 2), "worker": worker, "argv": argv, "rc": None if killed else proc.returncode,
                                          "killed": killed}) + "\n")
            self.ledger.flush()
            os.fsync(self.ledger.fileno())
            if not killed and proc.returncode == 1 and argv[0] == "put" and not self.put_ok and len(self.failures) < 6:
                self.failures.append(f"exit 1 (nothing has succeeded yet): {' '.join(argv)[:100]} -> {err.strip()[-250:]}")
            if not killed and proc.returncode not in (0, 1) and len(self.failures) < 6:
                self.failures.append(f"exit {proc.returncode}: {' '.join(argv)[:100]} -> {err.strip()[-250:]}")
            if "Traceback" in err:
                self.stderr_seen.append(f"worker {worker} {argv}: {err[-400:]}")
        return (None if killed else proc.returncode), out, err

    def worker(self, number: int) -> None:
        rng = random.Random(self.args.seed * 1000 + number)
        known: "list[str]" = []
        while time.monotonic() < self.deadline:
            kill = rng.random() < self.args.kill
            ops = ["put", "put", "pin_put", "tree", "get", "cat", "from", "verify", "deep", "gc", "clear", "pinls"]
            if self.args.gc_actor:
                ops += ["unpin", "pin_put", "pin_put"]          # pins come and go while the gc actor runs
            op = rng.choice(ops)
            path = rng.choice(self.files)
            digest = sha(path)
            if op == "put":
                rc, _, _ = self.run(number, ["put", str(path)], rng, kill)
                if rc == 0:
                    with self.lock:
                        self.put_ok[digest] = str(path)
                    known.append(digest)
            elif op == "pin_put":
                name = f"pin{number}-{rng.randint(0, 5)}"
                rc, _, _ = self.run(number, ["put", "--pin", name, str(path)], rng, kill)
                with self.lock:
                    if rc == 0:
                        self.put_ok[digest] = str(path)
                        self.pin_ok.add(digest)
                        known.append(digest)
                    else:
                        self.maybe_missing.add(digest)
            elif op == "tree":
                folder = self.work / f"tree{number}"
                folder.mkdir(exist_ok=True)
                chosen = rng.sample(self.files, 6)
                for stale in folder.glob("*"):
                    stale.unlink()
                for item in chosen:
                    (folder / item.name).write_bytes(item.read_bytes())
                rc, _, _ = self.run(number, ["put", "-r", str(folder), "--record", str(self.work / f"rec{number}.txt"), "--jobs", "2"], rng, kill)
                if rc == 0:
                    with self.lock:
                        for item in chosen:
                            self.put_ok[sha(item)] = str(item)
            elif op == "get" and known:
                self.run(number, ["get", "-o", str(self.work / f"got{number}-{rng.randint(0, 99999)}.bin"), "sha256:" + rng.choice(known)], rng, kill)
            elif op == "cat" and known:
                self.run(number, ["cat", "sha256:" + rng.choice(known)], rng, kill)
            elif op == "from" and (self.work / f"rec{number}.txt").exists():
                out = self.work / f"restored{number}-{rng.randint(0, 99999)}"
                self.run(number, ["get", "--from", str(self.work / f"rec{number}.txt"), "--to", str(out)], rng, kill)
            elif op == "verify":
                self.run(number, ["verify"], rng, kill)
            elif op == "deep":
                self.run(number, ["verify", "--deep", "--subset", f"{rng.randint(1, 4)}/4"], rng, kill)
            elif op == "gc":
                self.run(number, ["gc"], rng, kill)
            elif op == "clear":
                self.run(number, ["cache", "--clear"], rng, kill)
            elif op == "pinls":
                self.run(number, ["pin", "ls"], rng, kill)
            elif op == "unpin":
                self.run(number, ["unpin", f"pin{number}-{rng.randint(0, 5)}"], rng, kill)

    # -- the gc actor: PROTOCOL.md sections 4 and 9, on the real server, beside the workers ---------------------------------

    def open_store(self):
        os.environ.setdefault("SEAFILE_TOKEN", "t")          # the stub accepts any token; a container's was set by the login
        os.environ.update({"SEAFILE_SERVER": self.server, "SEAFILE_FORCE_FILE_HOST": "1"})          # straight to the server, not the proxy
        from git_remote_seafile.blob import cli
        return cli.open_store(self.store, str(self.work / "cache-gc"))

    def _fanouts(self, store) -> "list[str]":
        blobs = store._listing(f"{store.root}/blobs", fresh=True)
        return [str(e["name"]) for e in (blobs.entries if blobs else ()) if e.get("type") == "dir" and len(str(e.get("name"))) == 2]

    def _objects(self, store) -> "dict[str, str]":
        """sha -> the fan-out folder holding it, from fresh listings."""
        found: "dict[str, str]" = {}
        for fan in self._fanouts(store):
            folder = f"{store.root}/blobs/{fan}"
            listing = store._listing(folder, fresh=True)
            for item in (listing.entries if listing else ()):
                name = str(item.get("name"))
                if len(name) == 64 and item.get("type") != "dir":
                    found[name] = folder
        return found

    def _tombstones(self, store) -> "list[tuple[str, str]]":
        """(path, name) of every ``<sha>.gc-<run>`` file in the store."""
        found: "list[tuple[str, str]]" = []
        for fan in self._fanouts(store):
            folder = f"{store.root}/blobs/{fan}"
            listing = store._listing(folder, fresh=True)
            for item in (listing.entries if listing else ()):
                name = str(item.get("name"))
                if ".gc-" in name and item.get("type") != "dir":
                    found.append((folder, name))
        return found

    def gc_cycle(self, store, rng: random.Random) -> None:
        from git_remote_seafile.blob import freshness, pins, recover, runs
        run = runs.new_run_name()
        self.gc_counts["cycles"] += 1
        witness = freshness.write_witness(store, run)
        pinned = {r.hex for wanted in pins.read_all_verified(store, witness).values() for r in wanted}
        objects = self._objects(store)
        due = sorted(h for h in objects if h not in pinned)
        rng.shuffle(due)
        due = due[: self.args.gc_batch]
        runs.start(store, run, due)
        for sha_hex in due:
            store.client.rename_entry_result(store.repo_id, f"{objects[sha_hex]}/{sha_hex}", f"{sha_hex}.gc-{run}")
            self.gc_counts["tombstoned"] += 1
        # step 2: read the pins again behind a fresh witness and rename back what is pinned
        if rng.random() < self.args.pause:
            self.gc_counts["paused"] += 1
            time.sleep(self.args.grace_seconds + rng.uniform(1, 4))          # suspended past the grace: others delete meanwhile
        report = recover.recover(store, freshness.write_witness(store, run))
        self.gc_counts["recovered"] += len(report.renamed_back)
        if rng.random() < self.args.die:
            self.gc_counts["died"] += 1
            return                                   # the run dies before its done file
        runs.finish(store, run)
        # a later phase of the same actor: delete what a finished run quarantined a grace ago and nothing pins; adopt a dead run's
        witness = freshness.write_witness(store, run)
        pinned = {r.hex for wanted in pins.read_all_verified(store, witness).values() for r in wanted}
        deletable, adoptable = runs.deletable(store, run, self.args.grace_seconds), runs.adoptable(store, run, 0)
        for folder, name in self._tombstones(store):
            match = recover.TOMBSTONE.match(name)                   # ``<sha> (n).gc-<run>`` too: the object is the sha, never ``<sha> (n)`` (round 19, DeepSeek)
            if match is None:
                continue
            shaname, other = match.group(1), match.group(3)
            if shaname in pinned:
                continue                             # recover renames it back; nothing deletes a pinned object's tombstone
            if other in deletable:
                if store.client.delete_file_checked(store.repo_id, f"{folder}/{name}"):
                    self.gc_counts["deleted"] += 1
                    with self.lock:
                        self.gc_deleted.add(shaname)
            elif other in adoptable:
                store.client.rename_entry_result(store.repo_id, f"{folder}/{name}", f"{shaname}.gc-{run}")
                self.gc_counts["adopted"] += 1

    def gc_actor(self, index: int = 0) -> None:
        from git_remote_seafile.blob import freshness
        from git_remote_seafile.blob.store import StoreError
        rng = random.Random(self.args.seed + 7 + 101 * index)
        store = self.open_store()
        while time.monotonic() < self.deadline:
            time.sleep(rng.uniform(0.3, 1.5))
            try:
                self.gc_cycle(store, rng)
            except freshness.NotFresh as exc:
                self.gc_counts["not_fresh"] += 1
                if len(self.gc_log) < 4:
                    self.gc_log.append(f"not fresh: {str(exc)[:200]}")
            except StoreError as exc:
                if len(self.gc_log) < 8:
                    self.gc_log.append(f"store error: {str(exc)[:200]}")
            except Exception as exc:                  # noqa: BLE001 - a crash of the actor is a finding
                with self.lock:
                    self.failures.append(f"gc actor crashed: {type(exc).__name__}: {str(exc)[:200]}")
                return

    def person(self) -> None:
        """A person in the web interface: deletes an object, makes a (N) copy of one, renames one away; records what it broke."""
        from git_remote_seafile.blob.store import StoreError
        rng = random.Random(self.args.seed + 555)
        store = self.open_store()
        while time.monotonic() < self.deadline:
            time.sleep(rng.uniform(2, 6))
            try:
                objects = {h: f for h, f in self._objects(store).items()}
                if not objects:
                    continue
                digest = rng.choice(sorted(objects))
                path, action = f"{objects[digest]}/{digest}", rng.choice(["delete", "copy", "rename"])
                if action == "copy":
                    store.client.copy_entries(store.repo_id, objects[digest], [digest], objects[digest])          # Seafile names it "<sha> (1)"
                    self.person_counts["copied"] += 1
                    continue
                with self.lock:
                    self.person_broken.add(digest)
                if action == "delete":
                    store.client.delete_file_checked(store.repo_id, path)
                    self.person_counts["deleted"] += 1
                else:
                    store.client.rename_entry_result(store.repo_id, path, f"{digest}.renamed-by-person")
                    self.person_counts["renamed"] += 1
            except StoreError as exc:
                if len(self.person_log) < 4:
                    self.person_log.append(f"store error: {str(exc)[:200]}")
            except Exception as exc:                  # noqa: BLE001
                with self.lock:
                    self.failures.append(f"person crashed: {type(exc).__name__}: {str(exc)[:200]}")
                return

    def gc_oracle(self, quiet: random.Random) -> "list[str]":
        """After everything stopped: recover, then every object a pin that still exists names must be in the store."""
        from git_remote_seafile.blob import pins
        bad: "list[str]" = []
        rc, _, err = self.run(0, ["gc", "--recover"], quiet, False, direct=True)
        if rc not in (0, 1):
            bad.append(f"gc --recover failed (exit {rc}): {err[-300:]}")
        store = self.open_store()
        for name, wanted in sorted(pins.read_all(store).items()):
            for ref in wanted:
                rc, _, _ = self.run(0, ["exists", f"sha256:{ref.hex}"], quiet, False, direct=True)
                if rc != 0 and ref.hex not in self.maybe_missing and ref.hex not in self.person_broken:
                    bad.append(f"LOSS: pin {name} names sha256:{ref.hex}, a put --pin of it exited 0, and the object is gone"
                               + (" (the gc actor deleted its tombstone)" if ref.hex in self.gc_deleted else ""))
        return bad

    def oracle(self) -> "list[str]":
        bad: "list[str]" = []
        quiet = random.Random(0)
        if not self.put_ok and not self.pin_ok:
            bad.append("VACUOUS: no put exited 0 in the whole run, so nothing was tested (see FAILED COMMAND lines)")
        rc, out, err = self.run(0, ["verify", "--deep"], quiet, False, direct=True)
        if rc != 0 and not self.person_broken:          # the person's debris is a finding of its own, reported below
            bad.append(f"verify --deep is not clean (exit {rc}): {err[-300:]}")
        elif rc != 0:
            self.person_log.append(f"verify --deep after the person (exit {rc}): {(err or out).strip()[-200:]}")
        if self.args.gc_actor:
            bad.extend(self.gc_oracle(quiet))
        absent = []
        for digest in ([] if self.args.gc_actor else self.put_ok):          # with the gc actor an unpinned object may be collected
            rc, _, _ = self.run(0, ["exists", f"sha256:{digest}"], quiet, False, direct=True)
            if rc != 0:
                absent.append(digest)
        if absent:
            bad.append(f"{len(absent)} object(s) of a put that exited 0 are not in the store, first sha256:{absent[0]}")
        rc, out, err = self.run(0, ["gc", "--json"], quiet, False, direct=True)
        try:
            missing = set(json.loads(out).get("missing_list", []))
        except ValueError:
            missing = set()
            bad.append(f"gc --json did not answer JSON: {out[:200]!r} {err[-200:]}")
        unexplained = {m for m in missing if m.split(":")[1] not in self.maybe_missing and m.split(":")[1] not in self.person_broken}
        if unexplained:
            bad.append(f"gc names {len(unexplained)} pinned object(s) as missing that no killed or failed put --pin explains, first {sorted(unexplained)[0]}")
        for digest in self.pin_ok:
            if f"sha256:{digest}" in missing and digest not in self.person_broken:
                bad.append(f"a put --pin that exited 0 left its object missing: sha256:{digest}")
        sample = [] if self.args.gc_actor else self.rng.sample(sorted(self.put_ok), min(15, len(self.put_ok)))          # gc may have collected an unpinned object
        for digest in sample:
            target = self.work / f"oracle-{digest[:12]}.bin"
            env_cache = self.work / "oracle-cache"
            proc = subprocess.run([sys.executable, "-m", "git_remote_seafile.blob.cli", "get", "-o", str(target), f"sha256:{digest}"],
                                  env={**self.env(0), "SFBLOB_CACHE": str(env_cache)}, capture_output=True, text=True, cwd=self.work, timeout=300)
            if proc.returncode != 0 or not target.exists() or hashlib.sha256(target.read_bytes()).hexdigest() != digest:
                bad.append(f"a fresh get of sha256:{digest} did not give back the bytes ({proc.returncode}): {proc.stderr[-200:]}")
        for cache in sorted(self.work.glob("cache*")):
            for item in cache.glob("??/*"):
                if len(item.name) == 64 and hashlib.sha256(item.read_bytes()).hexdigest() != item.name:
                    bad.append(f"cache file {item} does not hash to its name")
        bad.extend(self.stderr_seen[:5])
        return bad


def _container_login(server: str, args: argparse.Namespace):
    """Against a throwaway container: log in as its admin, make a scratch library when none is named, and return the cleanup."""
    import requests
    http = requests.Session()
    http.trust_env = False
    reply = http.post(f"{server}/api2/auth-token/", data={"username": os.environ.get("GRS_CI_ADMIN_EMAIL", "ci@grs.invalid"),
                                                           "password": os.environ.get("GRS_CI_ADMIN_PASSWORD", "grs-ci-admin")}, timeout=30)
    reply.raise_for_status()
    token = reply.json()["token"]
    os.environ["SEAFILE_TOKEN"] = token
    if args.library:
        return None
    args.library = f"grs-soak-{os.urandom(3).hex()}"
    made = http.post(f"{server}/api2/repos/", headers={"Authorization": f"Token {token}"}, data={"name": args.library}, timeout=30)
    made.raise_for_status()
    rid = made.json()["repo_id"]

    def drop() -> None:
        http.delete(f"{server}/api2/repos/{rid}/", headers={"Authorization": f"Token {token}"}, timeout=30)

    return drop


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--seconds", type=float, default=60.0)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--kill", type=float, default=0.15, help="the fraction of commands killed at a random moment")
    parser.add_argument("--server", help="a throwaway container's address (default: the in-process stub)")
    parser.add_argument("--library", default=None, help="the library name (a container: default a scratch library made and deleted here)")
    parser.add_argument("--gc-actor", action="store_true", help="run a gc as the protocol specifies it beside the workers, and check for loss")
    parser.add_argument("--proxy", default=None, help="send the workers' commands through this caching proxy (the actor and the oracle go direct)")
    parser.add_argument("--grace-seconds", type=int, default=20, help="the gc actor's grace between a done file and a delete (use more than the proxy's cache time)")
    parser.add_argument("--die", type=float, default=0.3, help="the chance that a gc actor cycle dies before its done file")
    parser.add_argument("--gc-actors", type=int, default=1, help="gc actors running at once (two or more: run overlap)")
    parser.add_argument("--pause", type=float, default=0.0, help="the chance that a gc cycle is suspended past the grace after its tombstones")
    parser.add_argument("--person", action="store_true", help="a thread that deletes, copies and renames objects through the raw API")
    parser.add_argument("--kill-requests", action="store_true", help="kill most commands at a chosen HTTP request (before or after it) instead of a timer")
    parser.add_argument("--gc-batch", type=int, default=4, help="objects the gc actor tombstones per cycle")
    args = parser.parse_args(argv)
    stub = None
    with tempfile.TemporaryDirectory(prefix="soak-blob-", ignore_cleanup_errors=True) as tmp:
        scratch = None
        if args.server:
            server = args.server.rstrip("/")
            scratch = _container_login(server, args)
        else:
            from e2e_harness import SeafileStub  # type: ignore[import-not-found]
            stub = SeafileStub().start()
            server = stub.base_url
        store_url = f"seafile://{server}/{args.library or 'testlib'}/soak-{args.seed}"
        soak = Soak(args, Path(tmp), server, store_url)
        threads = [threading.Thread(target=soak.worker, args=(n + 1,)) for n in range(args.workers)]
        stop = threading.Event()

        def faults() -> None:
            rng = random.Random(args.seed + 99)
            while not stop.is_set() and stub is not None:
                time.sleep(rng.uniform(3, 9))
                stub.faults[rng.choice(["store_plus_one", "upload_400_once"])] = 1

        injector = threading.Thread(target=faults, daemon=True)
        injector.start()
        if args.gc_actor:
            if stub is not None:
                stub.faults["listing_ids"] = 1          # the oid header and the entries' ids, as Seafile sends them
            threads += [threading.Thread(target=soak.gc_actor, args=(n,)) for n in range(args.gc_actors)]
        if args.person:
            threads.append(threading.Thread(target=soak.person))
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        stop.set()
        if stub is not None:
            stub.faults.clear()
        problems = soak.oracle()
        soak.ledger.close()
        ops = sum(1 for _ in (Path(tmp) / "ledger.jsonl").open(encoding="utf-8"))
        sys.stdout.write(f"soak: {ops} commands by {args.workers} workers in {args.seconds:.0f} s (seed {args.seed}); "
                         f"{len(soak.put_ok)} object(s) put and confirmed, {len(soak.pin_ok)} pinned\n")
        if args.gc_actor:
            sys.stdout.write("gc actor: " + ", ".join(f"{k} {v}" for k, v in soak.gc_counts.items()) + "\n")
            if args.person:
                sys.stdout.write("person: " + ", ".join(f"{k} {v}" for k, v in soak.person_counts.items()) + chr(10))
            for line in soak.person_log:
                sys.stdout.write(f"person note: {line}" + chr(10))
            for line in soak.gc_log:
                sys.stdout.write(f"gc actor note: {line}\n")
        if stub is not None:
            stub.stop()
        if scratch is not None:
            scratch()
        for failure in soak.failures:
            sys.stdout.write(f"FAILED COMMAND: {failure}\n")
        for problem in problems:
            sys.stdout.write(f"ORACLE: {problem}\n")
        sys.stdout.write("soak: oracle clean\n" if not problems else f"soak: {len(problems)} problem(s)\n")
        return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
