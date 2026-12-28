"""Round 25, DeepSeek, Cut 2 item 6: the soak that must pass before the first real freeing run.

    python tools/soak.py [days]

Two machines, two accounts, one store; the commands go through `overlay_cli.run` (the real command
paths), the freeing runs through `Housekeeper.free()`, one a day (what `sfblob free` calls until nothing
is due).  Unless `SOAK_CLEAN` is set, the first four days have none and the server refuses the deletes
of the next eight, so runs that finish with leftovers are in it.  The stub's clock is moved a day at a time, so 22 simulated days take seconds.

After **every** step (not only every day) it asserts:
  A1 every object a valid layer names is present under its own name, or (a tombstone: allowed only
     while a delete record hides it, and counted as a rescue) as `<sha>.gc-<run>`;
  A2 every tombstone is accounted for: its object is named by a valid layer (a live object was
     quarantined: a reader must rescue it) or by a live delete record past its free-after, or by
     nothing (a candidate);
  A3 nothing is freed inside a wait: while a delete record's free-after is in the future, every object
     it hides still exists (own name or tombstone);
  A4 no tombstone was deleted while its delete record's free-after is in the future (the same as A3,
     measured from the file names instead of the records);
  A5 the view is readable end to end: `get / -o DIR` restores every path and the bytes match the
     layer's hash;
  A6 `status --verify` exits 0;
  A7 the code's own free dates (`Store.fates`) agree with the re-derivation of A1 to A3 (an object the record bodies keep is an object `fates` keeps).
  (A4 is A3 measured from the file names; it is not a separate check.)  The real-clock variant (a 2-hour wait) refuses most of this soak's undos as too late: it proves the freeing path and the
  late-undo refusal, not the undo (round 27, DeepSeek 6.3); the undo is pinned by `tests/test_overlay_cli_delete.py`.
"""

from __future__ import annotations

import hashlib
import io
import os
import pathlib
import random
import re
import sys
import time

import requests

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_overlay_hk import _WithAStore  # noqa: E402

from git_remote_seafile.blob import overlay_cli, overlay_gc, overlay_hk, recover  # noqa: E402
from git_remote_seafile.client import SeafileAPIError  # noqa: E402

ADDRESS = "seafile://lib/store"
DAY = 86400
CLEAN = bool(os.environ.get("SOAK_CLEAN"))                    # a freeing run every day and no refused delete: no tombstone may be left (the evidence for removing adoption, the duplicate rule and the sweep)
BATCH = int(os.environ.get("SOAK_BATCH") or 0)                   # a per-run limit of objects for the whole soak (the shipped default is none): the leftover-and-batch paths run every day
BURST = int(os.environ.get("SOAK_BURST") or 0)                 # N files put on day 8 and all deleted on day 9: one run has N objects due at once (no delete limit: round 27)
KILL = bool(os.environ.get("SOAK_KILL"))                      # a housekeeper run is killed at a random request in three of five runs (round 26: the evidence for demoting the orphan sweep)
DAYS = int(os.environ.get("SOAK_DAYS") or (sys.argv[1] if len(sys.argv) > 1 and sys.argv[1].isdigit() else 32))     # the tests cap it (tests/test_soak.py)
TOMB = re.compile(r"^([0-9a-f]{64})(?: \((\d+)\))?\.gc-([0-9a-f]+)$")


class _Killed(BaseException):
    """A process that died: nothing after the request runs, no ``except Exception`` sees it."""


class Soak(_WithAStore):
    def setUp(self) -> None:
        super().setUp()
        if BATCH:
            self.addCleanup(setattr, overlay_gc, "BATCH_OBJECTS", overlay_gc.BATCH_OBJECTS)
            overlay_gc.BATCH_OBJECTS = BATCH
        self.store_b = self.make()
        self.home_a = pathlib.Path(os.path.realpath(self.work / "home-a"))
        self.home_b = pathlib.Path(os.path.realpath(self.work / "home-b"))
        for h in (self.home_a, self.home_b):
            h.mkdir()
        self.m_a = self.machine(self.home_a, "A", self.store)
        self.m_b = self.machine(self.home_b, "B", self.store_b)
        self.failures: "list[str]" = []
        self.freed = 0
        self.ever: "set[str]" = set()                                   # every object ever seen in the store
        self.tombs_seen: "set[str]" = set()                             # every tombstone name ever seen
        self.day = 0
        self.kills = 0
        self.longest = 70                                                # the most requests an unkilled run made so far: kills are drawn up to it, so some land after the first rename
        self.rng = random.Random(7)
        self.active = False
        self.count = 0
        self.kill_at: "int | None" = None
        if KILL:
            real_request = requests.Session.request

            def request(sess, *a, **k):
                if self.active:
                    self.count += 1
                    if self.kill_at == self.count:
                        self.kill_at = None
                        raise _Killed()
                return real_request(sess, *a, **k)

            real_report = overlay_hk.Housekeeper.free

            def report(hk_):
                self.active, self.count = True, 0
                self.kill_at = self.rng.randint(1, self.longest) if (self.rng.random() < 0.6 and self.day < DAYS - 6) else None      # the last six days are clean: the leftovers must be gone by then
                try:
                    out = real_report(hk_)
                    if self.kill_at is None:
                        self.longest = max(self.longest, self.count)
                    return out
                finally:
                    self.active = False

            requests.Session.request = request                            # type: ignore[method-assign,assignment]
            overlay_hk.Housekeeper.free = report                        # type: ignore[method-assign]
            self.addCleanup(setattr, requests.Session, "request", real_request)
            self.addCleanup(setattr, overlay_hk.Housekeeper, "free", real_report)

    def machine(self, home, label, store) -> overlay_cli.Machine:
        return overlay_cli.Machine(home=str(home), config_dir=self.work / ("cfg-" + label), cwd=lambda: str(home), env={}, label=label,
                                   open_store=lambda address, s=store: s, now=self.now)

    # -- driving ----------------------------------------------------------------------------------------------------
    def sf(self, m, *argv):
        out, err = io.StringIO(), io.StringIO()
        try:
            code = overlay_cli.run(list(argv), m, out, err)
        except _Killed:                                                  # the housekeeper at the end of a put or a delete died: the command's own work was done before it
            self.kills += 1
            code = 137
        return code, out.getvalue(), err.getvalue()

    def blobs(self) -> "dict[str, bytes]":
        root = self.store.root + "/blobs/"
        return {k[len(root):]: v for k, v in self.stub.files.get(self.rid, {}).items() if k.startswith(root) and "/" in k[len(root):]}

    def named(self) -> "dict[str, list[str]]":
        """sha -> the names it is present under (its own, or a tombstone)."""
        out: "dict[str, list[str]]" = {}
        for rel in self.blobs():
            leaf = rel.split("/", 1)[1]
            m = TOMB.match(leaf)
            out.setdefault(m.group(1) if m else leaf, []).append(leaf)
        return out

    # -- the assertions ---------------------------------------------------------------------------------------------
    def must_exist(self, state, now: int) -> "dict[str, str]":
        """**The rule re-derived from the record bodies, without `Store.fates`**: an object must exist when some
        naming of it still keeps it.  A naming is a layer entry (hidden by a live delete record: kept until
        max(record's listed time, layer's listed time) + the record's wait + drift, by the earliest such record), a layer removed by
        ``delete --at`` (kept the same way), or a live pending file (kept until its expires + drift)."""
        from git_remote_seafile.blob import overlay as ov
        from git_remote_seafile.blob import settings as st_settings
        undos = state._undos_by_record()
        keep: "dict[str, str]" = {}
        for layer in state.valid_layers():
            for path, h in ov.files_of(layer).items():
                recs = [d for d in state.deletes if d.obj["path"] is not None and d.key > layer.key
                        and (path == d.obj["path"] or path.startswith(d.obj["path"] + "/"))
                        and not state._cancelled(undos, d, path)]
                if not recs:
                    keep[h] = f"named by layer {layer.id[:8]}:{path}"
                    continue
                dates = [max(d.mtime, layer.mtime) + int(d.obj["wait"]) + st_settings.DRIFT for d in recs]
                # the earliest: past it no undo brings these bytes back, and a later delete of the same path is of what was put since (from day 34 a path is deleted twice)
                if min(dates) > now:
                    keep[h] = f"named by layer {layer.id[:8]}:{path}, hidden by a record whose bytes may go at {min(dates)}"
        for p in state.pending:
            if p.mtime + int(p.obj["ttl"]) + st_settings.DRIFT > now:
                for h in p.obj["objects"]:
                    keep[h] = f"named by pending file {p.path}"
        return keep

    def check(self, when: str) -> "list[str]":
        from git_remote_seafile.blob import overlay_put
        state = overlay_put.OverlayWriter(self.store, "check", ttl=100, now=self.now).read_store()
        present = self.named()                     # sha -> every name it is present under
        self.ever.update(present)
        self.tombs_seen.update(n for names in present.values() for n in names if TOMB.match(n))
        fates = state.fates()                      # the code's own table, for comparison
        now = self.now()
        problems = []

        # A1/A3: an object the record bodies still keep is present, under its own name or as a tombstone
        for h, why in self.must_exist(state, now).items():
            if h not in present:
                problems.append(f"A1/A3 {h[:12]} is gone but {why}")
        # A2: a tombstone while the object is still kept is a quarantine inside a wait (a reader must rescue it)
        for h, names in present.items():
            if any(TOMB.match(n) for n in names) and fates.get(h, 0) > now:
                problems.append(f"A2 {h[:12]} is kept until {fates[h] - now:.0f}s from now and is quarantined ({names})")
        # the two tables must agree: an object the bodies keep is an object fates keeps
        for h in self.must_exist(state, now):
            if fates.get(h, 0) <= now:
                problems.append(f"A7 the bodies keep {h[:12]} but Store.fates says it may go")
        # A8: after a run whose deletes the server took, no tombstone belongs to a run that has a done file (a finished run leaves nothing: ONE)
        if not BATCH and when == "after the run" and (CLEAN or self.day >= 12):          # (with a per-run limit a finished run may leave leftovers by design: the next run adopts them)
            runs_dir = self.store.root + "/gc/runs/"
            done = {k[len(runs_dir):].split(".")[0] for k in self.stub.files.get(self.rid, {}) if k.startswith(runs_dir) and k.endswith(".done")}
            for h, names in present.items():
                for n in names:
                    m = TOMB.match(n)
                    if m and recover.run_of(m.group(3)) in done:
                        problems.append(f"A8 {h[:12]} is still a tombstone ({n}) of run {recover.run_of(m.group(3))}, which finished")
        # A5: the view restores end to end
        dest = self.work / f"restore-{self.day}-{abs(hash(when)) % 1000}"
        code, out, err = self.sf(self.m_a, "get", "/", "-o", str(dest), "--overwrite")
        if code != 0:
            problems.append(f"A5 get / -> exit {code}: {(out + err).strip().splitlines()[-1:]}")
        else:
            for path, (h, *_rest) in state.view_entries().items():
                f = dest / path
                if not f.exists():
                    problems.append(f"A5 {path} was not restored")
                elif hashlib.sha256(f.read_bytes()).hexdigest() != h:
                    problems.append(f"A5 {path} restored with the wrong bytes")
        # A6
        code, out, err = self.sf(self.m_a, "status", "--verify")
        if code != 0:
            problems.append(f"A6 status --verify -> exit {code}: {(out + err).strip().splitlines()[-2:]}")

        if problems:
            self.failures.extend(f"day {self.day} {when}: {p}" for p in problems[:6])
        return problems

    @staticmethod
    def refuse(*_a: object, **_k: object) -> None:
        raise SeafileAPIError("HTTP 403")

    # -- one day ----------------------------------------------------------------------------------------------------
    def step(self, text: str, m, *argv) -> None:
        code, out, err = self.sf(m, *argv)
        print(f"  d{self.day:02d} {m.label} {' '.join(argv):34s} exit {code}  {out.strip().splitlines()[0][:70] if out.strip() else ''}")
        self.check(text)

    def test_soak(self):
        days = DAYS
        self.sf(self.m_a, "init", ADDRESS)
        self.sf(self.m_b, "init", ADDRESS)
        t0 = time.time()
        self.sf(self.m_a, "config", "wait", "2d")                      # a short wait, so the soak frees bytes: with the default 7 days nothing was ever due
        for d in range(days):
            self.day = d
            # two machines, a few operations a day; only paths that exist are named
            made = getattr(self, "made", set())
            if BURST and d == 8:
                for i in range(BURST):
                    p = self.home_a / f"burst/b{i}.txt"
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(f"burst {i} ".encode() * (i + 3))
                self.step("burst put", self.m_a, "put", "burst")
            if BURST and d == 9:
                self.step("burst delete", self.m_a, "delete", "burst", "--yes")
            a_rel, b_rel = f"docs/a{d % 5}.txt", f"docs/b{d % 5}.txt"
            (self.home_a / a_rel).parent.mkdir(parents=True, exist_ok=True)
            (self.home_b / b_rel).parent.mkdir(parents=True, exist_ok=True)
            (self.home_a / a_rel).write_bytes(f"a day {d} ".encode() * (d + 1))
            (self.home_b / b_rel).write_bytes(f"b day {d} ".encode() * (d + 1))
            self.step("put", self.m_a, "put", a_rel)
            self.step("put", self.m_b, "put", b_rel)
            if d % 3 == 0:                                               # a file nobody puts again: its bytes are freed once its delete is past the wait
                (self.home_a / f"tmp/t{d}.txt").parent.mkdir(parents=True, exist_ok=True)
                (self.home_a / f"tmp/t{d}.txt").write_bytes(f"once {d} ".encode() * 50)
                self.step("put", self.m_a, "put", f"tmp/t{d}.txt")
            elif d % 3 == 1:
                self.step("delete", self.m_a, "delete", f"tmp/t{d - 1}.txt", "--yes")
            made.update({a_rel, b_rel})
            old = sorted(made)[d % len(sorted(made))]
            if d % 3 == 1:
                self.step("delete", self.m_a, "delete", old, "--yes")
                self.deleted = old
            if d % 4 == 2 and getattr(self, "deleted", None):
                self.step("undo", self.m_b, "undo", self.deleted)
                self.deleted = None
            if d % 5 == 3 and old:
                (self.home_b / old).unlink(missing_ok=True)
                self.step("get", self.m_b, "get", old)
            if d < 4 and not CLEAN:                                      # days on which nobody runs ``sfblob free``
                self.check("without a run")
                self.stub.clock += DAY
                continue
            refused = d < 12 and not CLEAN
            hk = overlay_hk.Housekeeper(self.store, "hk", local_now=self.now)
            if refused:
                self.store.client.batch_delete_files = self.refuse       # type: ignore[method-assign]
            try:
                rep = hk.free()
            except _Killed:
                self.kills += 1
                print(f"  d{d:02d} -- the explicit housekeeper run was killed at request {self.count}")
                self.check("after a killed run")
                self.stub.clock += DAY
                continue
            finally:
                self.store.client.__dict__.pop("batch_delete_files", None)
            self.freed += rep.freed_bytes
            print(f"  d{d:02d} -- {'refused' if refused else '':7s} run {rep.run or '(none)':8s} decided={rep.decided} due={len(rep.due)} "
                  f"tombstoned={len(rep.tombstoned)} deleted={len(rep.deleted)} rescued={len(rep.rescued)} "
                  f"adopted={len(rep.adopted)} dup={len(rep.duplicates_deleted)} orphans={len(rep.orphans_adopted)} "
                  f"freed={rep.freed_bytes}B refused={rep.refused[:60]!r}")
            self.check("after the run")
            self.stub.clock += DAY

        print(f"\n{len(self.failures)} failures over {days} simulated days in {time.time() - t0:.1f}s")
        for f in self.failures[:40]:
            print("  " + f)
        print(f"\nrequests: {len(self.stub.raw_hits)}; files left: {len(self.blobs())}")
        left = sorted(n for names in self.named().values() for n in names if TOMB.match(n))
        print(f"tombstones left at the end: {len(left)}; bytes freed: {self.freed}")
        print(f"objects ever stored: {len(self.ever)}; still stored: {len(self.named())}; gone from the store by the end: {len(self.ever) - len(self.named())}; tombstones ever seen between steps: {len(self.tombs_seen)}")
        if KILL:
            print(f"housekeeper runs killed: {self.kills}")
            if left:
                self.failures.append(f"kill soak: {len(left)} tombstone(s) left after six clean days: {left[:3]}")
            if self.kills == 0:
                self.failures.append("kill soak: nothing was killed, so it proves nothing")
        if CLEAN and not KILL and self.tombs_seen:
            self.failures.append(f"clean soak: {len(self.tombs_seen)} tombstone(s) were visible between two steps: {sorted(self.tombs_seen)[:3]}")
        if CLEAN and len(self.ever) == len(self.named()):
            self.failures.append("clean soak: nothing was freed, so the soak proves nothing")
        self.assertEqual(self.failures, [])


if __name__ == "__main__":
    import unittest
    unittest.main(argv=[sys.argv[0], "Soak.test_soak", "-v"])
