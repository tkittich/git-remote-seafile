"""A random fault simulator for the overlay store: two machines put, delete and free on the test stub while requests misbehave; after every step nothing a reading needs may be gone.

**How far it is a net:** with round 36's two repair fixes removed, ``--faults cut`` finds the loss within a few seeds (2026-12-04).  With either fix of round 35 removed, 80 seeds found no loss (2026-12-03):
for the housekeeper's proof a clean run says little (stale answers steered to witnessed states did not change that, 2026-12-04).

    python tools/simulate.py [--seeds N] [--first S] [--steps K] [--faults late,lost,drop,stale,kill,cut,interleave]

Everything is drawn from the seed, so a failing seed replays.  Faults sit between the client and the stub (``HTTPAdapter.send``):

* ``late``  a write times out for its caller and lands some requests later (round 35, L1: "sent" is not "landed")
* ``lost``  a write lands and its answer does not arrive
* ``drop``  a request never reaches the server
* ``stale`` for a stretch of requests, listings are answered from an earlier state while file bodies are live (PROTOCOL I9; round 35, L2)
* ``cut``   a file download arrives short (round 36, L2); ``status --repair`` is one of the commands
* ``kill``  the process dies at a request: nothing after it runs
* ``interleave``  the other machine runs a whole command in the middle of this one

The check, made with faults off: every object a stored layer still needs (in the view, or inside an undo window) is listed, under its own name or quarantined, and no layer that was ever listed is gone."""
from __future__ import annotations

import argparse
import dataclasses
import pathlib
import random
import sys
import time
import unittest

import requests

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_overlay_hk import _WithAStore  # type: ignore[import-not-found]  # noqa: E402

from git_remote_seafile.blob import cache as cache_mod  # noqa: E402
from git_remote_seafile.blob import cli_status  # noqa: E402
from git_remote_seafile.blob import overlay as ov  # noqa: E402
from git_remote_seafile.blob import overlay_hk as hk  # noqa: E402
from git_remote_seafile.blob import overlay_ops  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402
from git_remote_seafile.blob import store as store_mod  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

FAULTS = ("late", "lost", "drop", "stale", "kill", "cut", "interleave")
RATE = {"late": 0.01, "lost": 0.01, "drop": 0.003, "stale": 0.003, "kill": 0.002, "cut": 0.02, "interleave": 0.01}
#: aimed: the moments a proof turns on.  A rename of an object (quarantine), a write under ``gc/runs`` (a witness)
AIMED = {("late", "rename"): 0.15, ("interleave", "witness"): 0.35, ("interleave", "rename"): 0.05, ("stale", "witness"): 0.25}
BODIES = [bytes([65 + i]) * (40 + i) for i in range(5)]        # few contents, so a put often finds what a delete just made due
PATHS = [f"docs/{c}.bin" for c in "abcdef"]


class Killed(BaseException):
    """A process that died: no ``except Exception`` sees it."""


def _head(request) -> bytes:
    """The start of a write's URL and body, to see what it writes."""
    body = request.body if isinstance(request.body, (bytes, str)) else b""
    return request.path_url.encode() + (body.encode() if isinstance(body, str) else body)[:600]


class _Quiet:
    def line(self, *_a: object) -> None:
        pass

    note = line


class World(_WithAStore):
    seed = 0
    steps = 30
    enabled: "frozenset[str]" = frozenset(FAULTS)

    def runTest(self) -> None:                                  # run through ``run_seed``
        rng = self.rng = random.Random(self.seed)
        self.log: "list[str]" = []
        self.stub.clock = 1000
        other = store_mod.Store(SeafileClient(server_url=self.stub.base_url, token="t"), self.rid, self.store.root, cache_mod.Cache(self.work / "cache-b"))
        self.machines = {"A": self.store, "B": other}
        self.stub._httpd.handle_error = lambda *_a: None         # a request cut by a simulated death is not news
        self.writer.write_record("setting", {"v": 1, "kind": "setting", "seq": 1, "nonce": "b" * 16, "name": "housekeeping", "value": "auto", "machine": "A"})
        self.late: "list[list]" = []
        self.old: "list[dict]" = []
        self.stale_for = 0
        self.depth = 0
        self.active = False
        self.after_witness = False
        self.witnessed: "list[dict]" = []                           # states right after a witness was written: the stale answers a proof has to survive
        self.layers: "set[str]" = set()
        real_send = requests.adapters.HTTPAdapter.send

        def send(adapter, request, **kwargs):
            if not self.active:
                return real_send(adapter, request, **kwargs)
            self.land(real_send, due_only=True)
            write = request.method in ("POST", "PUT", "DELETE")
            if write and hasattr(request.body, "read"):              # read now: a late request lands after its caller closed the file
                request.body = request.body.read()
            url = request.path_url
            moment = "rename" if write and "/blobs/" in url.replace("%2F", "/") and "/file/" in url else "witness" if write and b"settle-" in _head(request) else ""
            if self.depth == 0 and self.hit("interleave", moment):
                self.depth += 1
                try:
                    self.command(rng.choice("AB"), inside=True)
                finally:
                    self.depth -= 1
                    self.active = True
            if self.hit("kill"):
                self.log.append(f"    killed at {request.method} {request.path_url[:70]}")
                raise Killed()
            if self.hit("drop"):
                raise requests.ConnectionError("simulated: never sent")
            if write and self.hit("late", moment):
                self.log.append(f"    late: {request.method} {request.path_url[:90]}")
                self.late.append([rng.randint(1, 40), adapter, request, kwargs])
                raise requests.ReadTimeout("simulated: still working on it")
            after = self.after_witness
            self.after_witness = moment == "witness" or (after and write)
            if self.stale_for == 0 and self.old and not write and self.hit("stale", "witness" if after else ""):
                self.stale_for = rng.randint(2, 20)
                snap = self.witnessed[-1] if self.witnessed and rng.random() < 0.6 else rng.choice(self.old[-8:])
                files = f"{self.store.root}/"
                self.stub.lagging_replica(snap, lambda p, actor, files=files: not p.startswith(f"{files}pending/"))
                self.log.append("    stale listings begin")
            if self.stale_for:
                self.stale_for -= 1
                if self.stale_for == 0:
                    self.stub.lag.clear()
            response = real_send(adapter, request, **kwargs)
            if not write and "/api" not in request.path_url and self.hit("cut"):
                body = response.content
                response._content, response._content_consumed = body[:len(body) // 2], True
            if write:
                self.old.append(self.stub.snapshot())
                if moment == "witness":
                    self.witnessed.append(self.old[-1])
                if self.hit("lost"):
                    raise requests.ReadTimeout("simulated: the answer was lost")
            return response

        self.addCleanup(setattr, requests.adapters.HTTPAdapter, "send", real_send)
        requests.adapters.HTTPAdapter.send = send                # type: ignore[method-assign,assignment]
        real_sleep, time.sleep = time.sleep, lambda _s: None
        self.addCleanup(setattr, time, "sleep", real_sleep)
        self.lost: "list[str]" = []
        first = self.work / "first.bin"
        first.write_bytes(BODIES[0])
        self.writer.put([op.FileSpec(PATHS[0], first, 1)])             # an overlay store to start from
        for step in range(self.steps):
            self.stub.clock += rng.choice((1, 5, 60, ov.DRIFT, 3 * ov.DRIFT))
            self.command(rng.choice("AB"))
            self.active = False
            if rng.random() < 0.3 or step == self.steps - 1:
                self.land(real_send, due_only=False)
            self.check(f"after step {step}")
            if self.lost:
                break

    def hit(self, name: str, moment: str = "") -> bool:
        return name in self.enabled and self.rng.random() < AIMED.get((name, moment), RATE[name])

    def land(self, real_send, *, due_only: bool) -> None:
        for item in list(self.late):
            item[0] -= 1
            if not due_only or item[0] <= 0:
                self.late.remove(item)
                _wait, adapter, request, kwargs = item
                lag, self.stub.lag = self.stub.lag, type(self.stub.lag)()          # a write acts on the live state
                try:
                    real_send(adapter, request, **kwargs)
                finally:
                    self.stub.lag = lag
                self.log.append(f"    landed late: {request.path_url[:90]}")

    def command(self, who: str, inside: bool = False) -> None:
        rng = self.rng
        writer = op.OverlayWriter(self.machines[who], who, ttl=100, now=self.now)
        kind = rng.choice(("put", "put", "delete", "delete", "undo", "free", "free", "free", "repair"))
        if kind == "free" and not inside and rng.random() < 0.7:
            self.stub.clock += 4 * ov.DRIFT + 100                 # past the wait: something is due
        self.log.append(f"{'  inside: ' if inside else ''}{who} {kind} at {self.stub.clock}")
        was, self.active = self.active, True
        try:
            if kind == "put":
                specs = []
                for path in rng.sample(PATHS, rng.randint(1, 3)):
                    src = self.work / f"{who}-{rng.randrange(10**9)}.bin"
                    src.write_bytes(rng.choice(BODIES))
                    specs.append(op.FileSpec(path, src, 1))
                result = writer.put(specs)
                self.log.append(f"    {result.outcome}")
            elif kind == "delete":
                view = writer.read_store().view_entries()
                if view:
                    overlay_ops.delete(writer, paths=["docs"] if rng.random() < 0.4 else [rng.choice(sorted(view))], layers=[], machine=who, wait=100)    # all of it, often: then objects fall due
            elif kind == "undo":
                st = writer.read_store()
                live = [d for d in st.deletes if d.obj["path"] is not None]
                if live:
                    overlay_ops.undo(writer, [(rng.choice(live), "all")], machine=who, now=float(self.stub.clock))
            elif kind == "repair":
                st = writer.read_store()
                invalid = [{"path": pth, "size": size, "ours": True} for pth, size, _t in st.invalid_files]
                n = cli_status._repair(None, _Quiet(), {"invalid": invalid, "_writer": writer, "_store": self.machines[who]}, True) if invalid else 0      # type: ignore[arg-type]
                self.log.append(f"    {len(invalid)} unreadable, {n} deleted")
            else:
                report = hk.Housekeeper(self.machines[who], who, local_now=self.now, writer=writer).report()
                self.log.append(f"    tombstoned {len(report.tombstoned)}, deleted {len(report.deleted)}, due {len(report.due)}; {report.refused[:90]} {report.blocked_why[:90] if report.blocked else ''}")
        except Killed:
            if inside:
                self.log.append("    (that machine died)")
        except Exception as exc:                                  # noqa: BLE001 - a command may fail under faults; what it may not do is lose
            self.log.append(f"    failed: {type(exc).__name__}: {str(exc)[:100]}")
        finally:
            self.active = was

    def check(self, when: str) -> None:
        active, self.active = self.active, False
        lag, self.stub.lag = self.stub.lag, type(self.stub.lag)()
        try:
            st = op.OverlayWriter(self.store, "check", now=self.now).read_store()
            keep, _ = dataclasses.replace(st, pending=[]).keep_set(int(self.stub.clock))      # what stored layers need; a pending file may name what never arrived
            names = {k.rsplit("/", 1)[1] for k in self.files() if f"{self.store.root}/blobs/" in k}
            gone = sorted(h for h in keep if h not in names and not any(n.startswith(f"{h}.gc-") for n in names))
            layers = {k for k in self.files() if f"{self.store.root}/layers/" in k}
            gone += sorted(k.rsplit("/", 1)[1] for k in self.layers - layers)         # nothing here removes a layer
            self.layers |= layers
            if gone:
                self.lost = gone
                self.log.append(f"LOSS {when}: {[g[:12] for g in gone]}")
        finally:
            self.stub.lag = lag
            self.active = active


def run_seed(seed: int, steps: int = 30, faults: "frozenset[str]" = frozenset(FAULTS)) -> "World":
    world = World()
    world.seed, world.steps, world.enabled = seed, steps, faults
    result = unittest.TestResult()
    unittest.TestSuite([world]).run(result)                     # a suite, so that the class starts its stub
    if result.errors:
        raise RuntimeError(f"seed {seed}: the simulator itself failed:\n{result.errors[0][1]}")
    return world


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seeds", type=int, default=200)
    parser.add_argument("--first", type=int, default=0)
    parser.add_argument("--steps", type=int, default=30)
    parser.add_argument("--faults", default=",".join(FAULTS))
    args = parser.parse_args(argv)
    faults = frozenset(f for f in args.faults.split(",") if f)
    bad = []
    for seed in range(args.first, args.first + args.seeds):
        began = time.monotonic()
        world = run_seed(seed, args.steps, faults)
        if time.monotonic() - began > 10:
            print(f"seed {seed}: {time.monotonic() - began:.0f}s", flush=True)
        if world.lost:
            bad.append(seed)
            print(f"seed {seed}: LOSS\n  " + "\n  ".join(world.log[-40:]), flush=True)
            if len(bad) >= 3:
                break
    print(f"{args.seeds} seeds from {args.first}, faults {sorted(faults)}: {'no loss' if not bad else f'LOSS in seeds {bad}'}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
