"""Every request of a housekeeping run fails in turn, in four ways: what a reading needs is still there afterwards (FIX_DESIGN_R34.md section 3: nothing is deleted on missing evidence)."""
from __future__ import annotations

import pathlib
import sys
import unittest
from unittest import mock

import requests

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_hk import _WithAStore  # noqa: E402

from git_remote_seafile.blob import overlay as ov  # noqa: E402
from git_remote_seafile.blob import overlay_hk as hk  # noqa: E402
from git_remote_seafile.blob import overlay_ops  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402


def _answer(request, status: int, body: bytes) -> "requests.Response":
    resp = requests.Response()
    resp.status_code, resp.request, resp.url = status, request, request.url
    resp._content = body
    resp.headers["Content-Length"] = str(len(body))
    return resp


FAULTS = {"404": (404, b'{"error_msg": "not found"}'), "500": (500, b"<html>oops</html>"), "cut": (200, b'[{"na'), "empty list": (200, b"[]")}


class ARunWithOneRequestFailing(_WithAStore):
    def setUp(self) -> None:
        super().setUp()
        specs = []
        for name in ("back", "gone"):
            src = self.work / f"{name}.bin"
            src.write_bytes(name.encode() * 30)
            specs.append(op.FileSpec(f"docs/{name}.bin", src, 1))
        self.assertTrue(self.writer.put(specs).stored)
        self.delete("docs/gone.bin")
        # ``back`` is deleted and undone: only the undo record keeps it, so a read that loses that one file would free it (round 34, Gemini D1)
        self.delete("docs/back.bin", wait=3 * ov.DRIFT, nonce="e" * 16)                   # an undo needs a wait longer than the drift
        st = self.writer.read_store()
        hidden = next(d for d in st.deletes if d.obj["path"] == "docs/back.bin")
        overlay_ops.undo(self.writer, [(hidden, "all")], machine="m1")
        self.stub.clock += 4 * ov.DRIFT + 10                                          # past both waits
        st = self.writer.read_store()
        self.needed = self.writer.read_store().view_entries()["docs/back.bin"][0]
        self.snapshot = self.stub.snapshot()

    def run_failing(self, at: int, fault: str) -> None:
        """One run in which request number *at*, and every later request for the same thing, gets *fault*: a file or folder that stays broken, not one hiccup (a retry hides a hiccup)."""
        real = requests.adapters.HTTPAdapter.send
        sent = [0]
        broken: "list[str]" = []

        def what(url: str) -> str:
            return url.split("&_=")[0].split("?_=")[0]


        def send(adapter, request, **kwargs):
            sent[0] += 1
            if sent[0] == at:
                broken.append(what(request.url))
            if broken and what(request.url) == broken[0]:
                return _answer(request, *FAULTS[fault])
            return real(adapter, request, **kwargs)

        run = hk.Housekeeper(self.store, "m1", local_now=self.now, writer=op.OverlayWriter(self.store, "m1", now=self.now))
        with mock.patch.object(requests.adapters.HTTPAdapter, "send", send), mock.patch("time.sleep"):
            try:
                run.free()
            except Exception:                       # noqa: BLE001 - a run that dies is allowed; what it may not do is lose
                pass

    def present(self, digest: str) -> bool:
        return any(k.rsplit("/", 1)[1].split(".gc-")[0] == digest for k in self.files() if "/blobs/" in k)

    def test_what_a_reading_needs_survives_every_one(self):
        before = {k: v for k, v in self.stub.files[self.rid].items()}
        count = [0]
        real = requests.adapters.HTTPAdapter.send

        def counting(adapter, request, **kwargs):
            count[0] += 1
            return real(adapter, request, **kwargs)

        with mock.patch.object(requests.adapters.HTTPAdapter, "send", counting):
            control = hk.Housekeeper(self.store, "m1", local_now=self.now, writer=op.OverlayWriter(self.store, "m1", now=self.now)).free()
        self.assertEqual(len(control.deleted), 1, (control.refused, control.notes))
        self.assertGreater(count[0], 15)
        lost: "list[str]" = []
        freed = 0
        for at in range(1, count[0] + 1):
            for fault in FAULTS:
                self.stub.files[self.rid].clear()
                self.stub.files[self.rid].update(before)
                self.run_failing(at, fault)
                freed += not self.present(control.deleted[0].split(".gc-")[0])
                if not self.present(self.needed):
                    lost.append(f"request {at} / {fault}")
        self.assertGreater(freed, 0, "no run got as far as a delete: nothing was tried")
        self.assertEqual(lost, [], f"of {count[0]} requests: {lost[:8]}")


if __name__ == "__main__":
    unittest.main()
