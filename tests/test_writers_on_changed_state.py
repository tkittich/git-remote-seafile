"""Every writer of the repository log, asked to write on a log that changed in one way since it looked (class S; design review of ``relies_on``, 2026-12-26).

``test_commit_writers`` says in words what each writer asks again.  Here it is run: a scenario (an existing test) brings the writer to its ``repolog.commit``, and its ``change`` is called on the real
state altered in one way at a time.  The row names every alteration it refuses; it must accept the others, and an entry it makes must keep what the other writer added."""

from __future__ import annotations

import contextlib
import inspect
import io
import os
import pathlib
import sys
import unittest
from collections.abc import Callable, Iterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import test_commit_writers  # noqa: E402
from test_round3_format import REPO, _Log  # noqa: E402

from git_remote_seafile import cli, repolog  # noqa: E402

State = repolog.State
PACK = repolog.Pack("pack-" + "9" * 40 + "-99-abcdef01.pack", 9, "9" * 64)
INDEX = repolog.Listed("index-99-aaaaaaaa", "e" * 64)
RETIRED = repolog.Retired("removed-99-aaaaaaaa", "e" * 64, "removed", 1)
NEW_REF, LOST = "refs/heads/zz-new", "f" * 64


def alterations(s: State) -> "Iterator[tuple[str, State]]":
    """What another command, or a restore, can have done to *s*.  Those that need something *s* does not hold are left out."""
    for pack in s.packs:
        yield "pack gone", replace(s, packs=tuple(p for p in s.packs if p is not pack))
    for index in s.indexes:
        yield "index gone", replace(s, indexes=tuple(i for i in s.indexes if i is not index))
    for old in s.retired:
        yield "retired gone", replace(s, retired=tuple(r for r in s.retired if r is not old))
        yield "retired restarted", replace(s, retired=tuple(replace(r, since=r.since + 1) if r is old else r for r in s.retired))
    for name in s.refs:
        yield "ref gone", replace(s, refs={k: v for k, v in s.refs.items() if k != name})
        yield "ref moved", replace(s, refs={**s.refs, name: "d" * len(s.refs[name])})
        if name not in s.broken:
            yield "ref now broken", replace(s, broken=tuple(sorted({*s.broken, name})))
    if s.seen:
        yield "seen gone", replace(s, seen=None)
    if s.broken:
        yield "broken cleared", replace(s, broken=())
    yield "seen changed", replace(s, seen=repolog.Listed("seen-99-aaaaaaaa", "e" * 64))
    yield "pack added", replace(s, packs=s.packs + (PACK,))
    yield "index added", replace(s, indexes=s.indexes + (INDEX,))
    yield "retired added", replace(s, retired=s.retired + (RETIRED,))
    yield "ref added", replace(s, refs={**s.refs, NEW_REF: "d" * 40})
    yield "lost added", replace(s, lost=tuple(sorted({*s.lost, LOST})))
    yield "floor raised", replace(s, floor=10**6)


def kept(what: str, new: State) -> bool:
    """Whether the thing the other writer added is still in the entry this one makes."""
    return {"pack added": PACK in new.packs, "index added": INDEX in new.indexes, "retired added": RETIRED.name in {r.name for r in new.retired},
            "ref added": NEW_REF in new.refs, "lost added": LOST in new.lost}.get(what, True)


#: What a state may hold nothing of: a row says which of these its scenario cannot show, so that what is not asked is written down.
NEEDS_SOMETHING = {"pack gone", "index gone", "retired gone", "retired restarted", "ref gone", "ref moved", "ref now broken", "seen gone", "broken cleared"}
#: Only the ref it names matters to these; every other writer gives the same answer whichever pack, list or ref it is.
ONE_REF = {"cli.py:_cmd_set_head/change", "push2.py:push/_Entry"}

#: ``file:function/change`` -> (the scenario, the alterations it refuses, the alterations its state cannot show).  A push that rests on a ref that goes away (``_tips_still_reachable``) has its own
#: test in ``test_release_review_0_12`` (``NoPackPushRace``).
WRITERS: "dict[str, tuple[str, set[str], set[str]]]" = {
    "cli.py:_cmd_set_head/change": ("test_writers_on_changed_state.SetHead.test_it_points_at_the_branch",
        {"ref gone"},
        {"broken cleared", "index gone", "pack gone", "retired gone", "retired restarted", "seen gone"}),
    "gc2.py:forget/start": ("test_two_writers.ACleanupBesideAnotherCommand.test_a_gc_deletes_what_is_old_enough",
        set(),
        {"broken cleared"}),
    "gc2.py:forget/drop": ("test_two_writers.ACleanupBesideAnotherCommand.test_a_gc_deletes_what_is_old_enough",
        {"retired restarted"},
        {"broken cleared"}),
    "gc2.py:sweep/<lambda>": ("test_gc2.ForgetIsNotGuessing.test_the_sweep_never_deletes_the_list_the_head_names_as_what_the_last_cleanup_saw",
        set(),
        {"broken cleared", "index gone"}),
    "gc2.py:merge_small/change": ("test_restore_between.AnEntryNamesOnlyListsThatAreThere.test_a_merge_of_small_packs",
        {"floor raised", "pack gone"},
        {"broken cleared", "index gone", "retired gone", "retired restarted", "seen gone"}),
    "gc2.py:full/change": ("test_gc2.FullTests.test_when_every_object_is_reached_nothing_changes",
        {"floor raised", "pack added", "pack gone", "ref added", "ref gone", "ref moved", "ref now broken"},
        {"broken cleared", "index gone", "retired gone", "retired restarted", "seen gone"}),
    "payload2.py:list_replacements/change": ("test_restore_between.AListedLargeFileIsStillThere.test_one_that_is_there_is_listed",
        {"floor raised"},
        {"broken cleared", "index gone", "retired gone", "retired restarted", "seen gone"}),
    "payload_gc_run.py:payload_gc/change": ("test_snapshot_payload.PayloadHistoryReadTests.test_a_retention_run_that_cannot_hold_the_history_is_refused_before_the_fetch",
        {"index added", "index gone", "lost added", "ref added", "ref gone", "ref moved", "seen changed"},
        {"broken cleared", "retired gone", "retired restarted", "seen gone"}),
    "push2.py:push/_Entry": ("test_two_writers.AForcedPushReplacesWhatGitListed.test_the_other_branches_of_a_forced_push_still_land_and_with_atomic_none_does",
        {"floor raised", "ref gone", "ref moved"},
        {"broken cleared", "index gone", "retired gone", "retired restarted", "seen gone"}),
    "remote2.py:accept_rollback/restart": ("test_rollback_memory.Acceptance.test_every_eligible_kind_waits_a_month_and_damage_is_held",
        {"everything"},
        {"broken cleared", "index gone", "seen gone"}),
    "repair2.py:_look_and_repair/clear": ("test_repair2.Repair2Tests.test_a_ref_someone_pushed_while_repair_looked_stays_recorded_as_broken",
        {"pack gone"},
        {"index gone", "ref now broken", "seen gone"}),
    "repair2.py:_look_and_repair/change": ("test_repair2.Repair2Tests.test_a_lost_answer_to_the_move_is_settled_by_the_listing",
        {"floor raised", "pack gone"},
        {"broken cleared", "index gone", "seen gone"}),
    "repair2.py:_rebuild_indexes/change": ("test_repair2.Repair2Tests.test_a_large_file_the_rebuilt_index_lists_is_no_longer_recorded_as_lost",
        {"floor raised", "index gone"},
        {"broken cleared", "seen gone"}),
    "repair2.py:_set_aside_retired/change": ("test_repair2.Repair2Tests.test_a_retired_list_that_is_gone_stops_gc_until_repair_sets_it_aside",
        {"retired gone"},
        {"broken cleared", "index gone", "seen gone"}),
    "repair2.py:_set_aside_seen/change": ("test_two_writers.ACleanupBesideAnotherCommand.test_repair_records_no_damage_for_a_list_dropped_just_before_its_entry",
        {"seen changed", "seen gone"},
        {"broken cleared"}),
    "upgrade2.py:_take_in/change": ("test_release_review_0_12.TakeInPayloadTests.test_the_large_files_an_older_snapshot_client_wrote_are_copied_under_new_names_and_no_longer_lost",
        {"floor raised", "index gone", "pack gone"},
        {"broken cleared", "seen gone"}),
}


def outcomes(writer: str, scenario: str) -> "tuple[dict[str, set[str]], unittest.TestResult]":
    """``{alteration: what the writer did with it}`` ("ok", "refused: <why>", "dropped it") at its first commit in *scenario*, and how the scenario itself ended."""
    seen: "dict[str, set[str]]" = {}
    real = repolog.commit

    def commit(client: Any, repo_id: str, path: str, change: "Callable[..., State]", **kw: Any) -> Any:
        frame = inspect.stack()[1]
        if not seen and f"{os.path.basename(frame.filename)}:{frame.function}/{getattr(change, '__name__', type(change).__name__)}" == writer:
            head = repolog.read_head(client, repo_id, path)
            assert head is not None
            two = sum(1 for p in inspect.signature(change).parameters.values() if p.default is p.empty) >= 2
            for what, state in alterations(head.state):
                try:
                    with contextlib.redirect_stderr(io.StringIO()):
                        new = change(state, head.top + 1) if two else change(state)
                    seen.setdefault(what, set()).add("ok" if kept(what, new) else "dropped it")
                except Exception as exc:          # noqa: BLE001 - every refusal is an answer here, and the table says which are right
                    seen.setdefault(what, set()).add(f"refused: {type(exc).__name__}: {str(exc)[:80]}")
        return real(client, repo_id, path, change, **kw)

    result = unittest.TestResult()
    with patch.object(repolog, "commit", commit):
        unittest.defaultTestLoader.loadTestsFromName(scenario).run(result)
    return seen, result


class _OnAChangedState(unittest.TestCase):
    maxDiff = None

    def check(self, file: str) -> None:
        for writer, (scenario, refuses, lacks) in WRITERS.items():
            if not writer.startswith(file + ":"):
                continue
            with self.subTest(writer=writer):
                seen, result = outcomes(writer, scenario)
                self.assertEqual([text for _test, text in (*result.errors, *result.failures)], [], "the scenario itself")
                self.assertTrue(seen, "the scenario does not reach this writer")
                self.assertEqual({w for w, did in seen.items() if "dropped it" in did}, set(), f"what another writer added is lost: {seen}")
                self.assertEqual(NEEDS_SOMETHING - set(seen), lacks, "what this scenario cannot show")
                if writer not in ONE_REF:
                    self.assertEqual({w for w, did in seen.items() if len({d.startswith("refused") for d in did}) > 1}, set(), f"it looks at some of them only: {seen}")
                refused = {w for w, did in seen.items() if any(d.startswith("refused") for d in did)}
                self.assertEqual(refused, set(seen) if refuses == {"everything"} else refuses, seen)


class SetHead(_Log):
    """The one writer no other test reaches in this process."""

    def test_it_points_at_the_branch(self):
        repolog.commit(self.client, self.rid, REPO, lambda state: repolog.State(refs={"refs/heads/main": "a" * 40, "refs/heads/other": "a" * 40}), started_from=None)
        helper = SimpleNamespace(client=self.client, repo_id=self.rid, repo_path=REPO)
        with patch.object(cli, "_in_format_2", return_value=helper), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli._cmd_set_head(["seafile://testlib/x", "other"]), 0)
        head = repolog.read_head(self.client, self.rid, REPO)
        assert head is not None
        self.assertEqual(head.state.head, "refs/heads/other")


class EveryWriterHasARow(unittest.TestCase):
    def test_the_rows_are_the_writers(self):
        """The first entry of a log has nothing it can have changed from."""
        writers = {f"{file.rsplit('/', 1)[-1]}:{function}" for file, function in test_commit_writers.WRITERS} - {"upgrade2.py:upgrade"}
        self.assertEqual({row.split("/")[0] for row in WRITERS}, writers)


class CleanupWriters(_OnAChangedState):
    def test_each_refuses_what_its_row_says(self):
        self.check("gc2.py")


class LargeFileCleanupWriter(_OnAChangedState):
    def test_it_refuses_what_its_row_says(self):
        self.check("payload_gc_run.py")


class RepairWriters(_OnAChangedState):
    def test_each_refuses_what_its_row_says(self):
        self.check("repair2.py")


class OtherWriters(_OnAChangedState):
    def test_each_refuses_what_its_row_says(self):
        for file in ("cli.py", "payload2.py", "push2.py", "remote2.py", "upgrade2.py"):
            self.check(file)


if __name__ == "__main__":
    unittest.main()
