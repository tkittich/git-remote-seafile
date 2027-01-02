"""R2, the error boundary, from the command line: every command, with the connection lost at each of its requests in turn, ends with 0 (it did not need that request) or 3 ("run it
again"), prints one JSON document when asked, and never a traceback."""
from __future__ import annotations

import json
import os
import pathlib
import sys
import unittest
from unittest import mock

import requests

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402


class _Cut:
    """The connection is lost from request number *at* on."""

    def __init__(self, at: "int | None") -> None:
        self.at, self.sent = at, 0

    def __enter__(self) -> "_Cut":
        real = requests.adapters.HTTPAdapter.send
        cut = self

        def send(adapter, request, **kwargs):
            cut.sent += 1
            if cut.at is not None and cut.sent > cut.at:
                raise requests.ConnectionError("the connection was lost", request=request)
            return real(adapter, request, **kwargs)

        self._patches = [mock.patch.object(requests.adapters.HTTPAdapter, "send", send), mock.patch("time.sleep")]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc: object) -> None:
        for p in self._patches:
            p.stop()


class LostConnection(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        self.write("docs/a.txt", b"alpha")
        self.write("docs/b.txt", b"bravo")
        self.ok("put", "docs")

    def sweep(self, *argv: str, before=lambda: None) -> None:
        wrong: "list[str]" = []
        before()
        with _Cut(None) as whole:
            code, _out, err = self.sf(*argv, "--json")
        self.assertNotEqual(code, 2, f"{argv}: the command line itself is refused, so nothing would be swept ({err})")
        self.assertGreater(whole.sent, 0, f"{argv}: no request was made, so no fault can be injected")
        for at in range(min(whole.sent, 60)):
            before()
            with _Cut(at):
                try:
                    code, out, err = self.sf(*argv, "--json")
                except Exception as exc:                        # noqa: BLE001 - a traceback is the finding
                    wrong.append(f"request {at + 1}: {type(exc).__name__} came out: {str(exc)[:80]}")
                    continue
            if code not in (0, 3):
                wrong.append(f"request {at + 1}: exit {code}: {(err or out).strip()[-110:]}")
            else:
                try:
                    document = json.loads(out)
                except ValueError:
                    wrong.append(f"request {at + 1}: exit {code}, no JSON document")
                    continue
                if document.get("ok") is not (code == 0):
                    wrong.append(f"request {at + 1}: exit {code}, ok {document.get('ok')}")
        self.assertEqual(wrong, [], f"{' '.join(argv)} ({whole.sent} requests): " + "; ".join(wrong[:8]))

    def test_put(self):
        n = [0]

        def changed():
            n[0] += 1
            self.write("docs/c.txt", f"charlie {n[0]}".encode())
        self.sweep("put", "docs", before=changed)

    def test_ls(self):
        self.sweep("ls")

    def test_get(self):
        def gone():
            for f in (self.home / "docs").glob("*"):
                f.unlink()
            self.store.cache.clear()
        self.sweep("get", "docs", before=gone)

    def test_status(self):
        self.sweep("status")

    def test_status_verify(self):
        self.sweep("status", "--verify")

    def test_config(self):
        self.sweep("config", "wait", "3d", before=lambda: self.__setattr__("_t", self.stub_tick()))

    def stub_tick(self) -> None:
        self.stub.clock += 2

    def test_delete(self):
        def there():
            self.stub.clock += 2
            self.sf("undo", "docs/a.txt")
        self.sweep("delete", "docs/a.txt", "--yes", before=there)

    def test_undo(self):
        def deleted():
            self.stub.clock += 2
            self.sf("delete", "docs/b.txt", "--yes")
        self.sweep("undo", "docs/b.txt", before=deleted)

    def test_upgrade(self):
        self.sweep("upgrade")

    def test_a_file_on_this_machine_that_cannot_be_read_is_a_refusal_not_a_traceback(self):
        self.write("docs/locked.txt", b"held by another program")
        real = pathlib.Path.open
        builtin = open
        real_os_open = os.open

        def held(path, *a, **k):
            if str(path).endswith("locked.txt"):
                raise PermissionError(13, "The process cannot access the file because it is being used by another process", str(path))
            return builtin(path, *a, **k)

        def held_os_open(path, *a, **k):
            if str(path).endswith("locked.txt"):
                raise PermissionError(13, "The process cannot access the file because it is being used by another process", str(path))
            return real_os_open(path, *a, **k)

        with mock.patch("builtins.open", held), \
                mock.patch.object(os, "open", held_os_open), \
                mock.patch.object(pathlib.Path, "open", lambda p, *a, **k: held(p) if str(p).endswith("locked.txt") else real(p, *a, **k)):
            code, out, _err = self.sf("put", "docs", "--json")
        document = json.loads(out)
        self.assertEqual((code, document["ok"]), (1, False), out)
        self.assertIn("locked.txt", out)


if __name__ == "__main__":
    unittest.main()
