"""Random writers and random server faults against the real log code, with the invariants the design depends on.

The design's models search every interleaving of a small abstract protocol.  This drives the code itself: several writers at once, each adding
refs, with the server dropping, damaging or half-answering writes at random.  A seed makes a trial repeatable; more of them:
``GRS_RANDOM_SEEDS=60 python -m unittest tests.test_log_random``.

What must hold however it goes:
* the log can always be read (it fails closed, so a gap or a bad parent would show here);
* a writer that was told it won has its ref in the final state, and no two writers won one number;
* a ref in the final state is one somebody tried to add (nothing out of thin air);
* the numbers are contiguous.
"""

from __future__ import annotations

import os
import pathlib
import random
import sys
import threading
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import SeafileStub  # noqa: E402

from git_remote_seafile import repolog  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

REPO = "/rand"
WRITERS, COMMITS = 4, 5
SEEDS = int(os.environ.get("GRS_RANDOM_SEEDS", "6"))
FAULTS = ("upload_lost_answer", "drop_upload", "corrupt_upload")


class RandomLogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()

    def trial(self, seed: int) -> None:
        rng = random.Random(seed)
        self.stub.reset()
        rid = SeafileClient(server_url=self.stub.base_url, token="t").get_repo_id("testlib")
        lock = threading.Lock()         # a real server commits uploads one at a time; the stub's check-then-store does not
        outcomes: list[tuple[str, str, "int | None"]] = []          # (ref, "won" | "unknown" | "failed", number)
        attempted: set[str] = set()
        plans = [[(rng.random() < 0.3, rng.choice(FAULTS)) for _ in range(COMMITS)] for _ in range(WRITERS)]

        def writer(index: int) -> None:
            client = SeafileClient(server_url=self.stub.base_url, token="t")
            upload = client.upload_file

            def serial(*args, **kwargs):
                with lock:
                    return upload(*args, **kwargs)

            client.upload_file = serial
            for step, (faulty, fault) in enumerate(plans[index]):
                ref = f"refs/heads/w{index}-{step}"
                with lock:
                    attempted.add(ref)
                if faulty:
                    self.stub.faults[fault] = "/log/"

                def change(state, ref=ref):
                    state = state or repolog.State()
                    state.refs[ref] = "a" * 40
                    return state

                try:
                    won = repolog.commit(client, rid, REPO, change, started_from=None)
                    result = ("won", won.seq)
                except repolog.OutcomeUnknown:
                    result = ("unknown", None)
                except repolog.LogDamaged as exc:
                    result = ("stopped", None)
                    if "unreadable final log" not in str(exc):
                        outcomes.append((f"{ref}!{exc}", "error", None))
                except repolog.LogError as exc:
                    result = ("failed", None)
                    outcomes.append((f"{ref}!{exc}", "error", None))
                with lock:
                    outcomes.append((ref, *result))

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(WRITERS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(120)
        self.assertFalse(any(t.is_alive() for t in threads), f"seed {seed}: a writer hung")
        self.stub.faults.clear()

        client = SeafileClient(server_url=self.stub.base_url, token="t")
        head = repolog.read_head(client, rid, REPO)           # fails closed on a gap or a wrong parent
        self.assertIsNotNone(head, f"seed {seed}: no log")
        assert head is not None
        errors = [o for o in outcomes if o[1] == "error"]
        self.assertEqual(errors, [], f"seed {seed}: a writer met a log error")
        if any(kind == "stopped" for _ref, kind, _num in outcomes):
            self.assertLess(head.seq, head.top, "a tail refusal needs a real damaged slot")
            self.assertEqual(head.top, max(int(p.rsplit("/", 1)[1]) for p in self.stub.files[rid]
                                           if p.startswith(f"{REPO}/log/") and p.rsplit("/", 1)[1].isdigit()))
        final = set(head.state.refs)
        won = [(ref, number) for ref, kind, number in outcomes if kind == "won"]
        for ref, number in won:
            self.assertIn(ref, final, f"seed {seed}: {ref} won entry {number} and is not in the final state")
        numbers = [number for _ref, number in won]
        self.assertEqual(len(numbers), len(set(numbers)), f"seed {seed}: two writers won one number")
        self.assertLessEqual(final, attempted, f"seed {seed}: a ref nobody added")
        listed = {int(p.rsplit("/", 1)[1]) for p in self.stub.files[rid] if p.startswith(f"{REPO}/log/") and p.rsplit("/", 1)[1].isdigit()}
        self.assertEqual(sorted(listed), list(range(head.top + 1)), f"seed {seed}: the numbers are not contiguous")

    def test_random_writers_with_random_server_faults(self):
        for seed in range(1, SEEDS + 1):
            with self.subTest(seed=seed):
                self.trial(seed)


if __name__ == "__main__":
    unittest.main()
