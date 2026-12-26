"""The log of repository format 2 (``repolog``), against a server that misbehaves as Seafile can."""

from __future__ import annotations

import hashlib
import json
import pathlib
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import SeafileStub  # noqa: E402

from git_remote_seafile import lists2, repolog  # noqa: E402
from git_remote_seafile.client import SeafileAPIError, SeafileClient  # noqa: E402

REPO = "/repo"
A, B, C = "a" * 40, "b" * 40, "c" * 40


def with_ref(name: str, sha: str):
    def change(state):
        state = state or repolog.State()
        state.refs[name] = sha
        return state
    return change


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.stub = SeafileStub().start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.stub.stop()

    def setUp(self) -> None:
        self.stub.reset()
        self.client = SeafileClient(server_url=self.stub.base_url, token="t")
        self.rid = self.client.get_repo_id("testlib")
        self.files = self.stub.files.setdefault(self.rid, {})

    def head(self):
        return repolog.read_head(self.client, self.rid, REPO)

    def commit(self, name: str, sha: str):
        return repolog.commit(self.client, self.rid, REPO, with_ref(name, sha), started_from=None)

    def path(self, seq: int) -> str:
        return repolog.entry_path(REPO, seq)

    def log_names(self) -> list[str]:
        return sorted(p for p in self.files if p.startswith(f"{REPO}/log/"))


class ReadAndWriteTests(Base):
    def test_a_repository_with_no_log_has_no_head(self):
        self.assertIsNone(self.head())

    def test_what_is_written_is_what_is_read(self):
        state = repolog.State(
            refs={"refs/heads/main": A, "refs/tags/v1": B}, head="refs/heads/main",
            packs=(repolog.Pack("pack-" + A + ".pack", 12, "d" * 64),),
        )
        won = repolog.append(self.client, self.rid, REPO, None, state)
        self.assertEqual(self.head(), won)
        self.assertEqual((won.seq, won.top, won.state), (0, 0, state))

    def test_every_field_of_the_design_survives_a_round_trip(self):
        state = repolog.State(
            refs={"refs/heads/main": A, "refs/heads/side": B}, head="refs/heads/main", object_format="sha1",
            packs=(repolog.Pack("pack-" + A + "-3-ab12.pack", 7, "d" * 64),),
            indexes=(repolog.Listed("index-3-ab12cd34", "e" * 64),),
            retired=(repolog.Retired("retired-4-cd340000", "f" * 64, "removed", 4), repolog.Retired("retired-5-ef560000", "1" * 64, "damaged", 5)),
            floor=2, lost=("2" * 64,), broken=("refs/heads/side",), seen=repolog.Listed("seen-3-ab12cd34", "3" * 64), taken_in=("refs.pre2-1a2b",),
        )
        won = repolog.append(self.client, self.rid, REPO, None, state)
        self.assertEqual(self.head().state, state)
        self.assertEqual(won.state, state)

    def test_each_commit_is_a_new_file_and_nothing_is_replaced(self):
        self.commit("refs/heads/main", A)
        first = dict(self.files)
        self.commit("refs/heads/main", B)
        self.assertEqual(self.log_names(), [self.path(0), self.path(1)])
        self.assertEqual(self.files[self.path(0)], first[self.path(0)])
        self.assertEqual(self.head().state.refs, {"refs/heads/main": B})

    def test_the_log_goes_on_into_the_next_folder(self):
        with patch.object(repolog, "SHARD_SIZE", 3):
            for i in range(8):
                self.commit(f"refs/heads/b{i}", A)
            self.assertEqual(self.head().seq, 7)
            self.assertEqual(len(self.head().state.refs), 8)
        self.assertIn(f"{REPO}/log/2/0000000007", self.files)

    def test_a_folder_made_and_not_yet_written_into_is_passed_over(self):
        with patch.object(repolog, "SHARD_SIZE", 3):
            for i in range(3):
                self.commit(f"refs/heads/b{i}", A)
            self.client.mkdir_p(self.rid, f"{REPO}/log/1")
            self.assertEqual(self.head().seq, 2)


class TwoWritersTests(Base):
    def test_the_second_writer_of_one_number_is_told_it_lost(self):
        self.commit("refs/heads/main", A)
        old = self.head()
        self.assertIsNotNone(repolog.append(self.client, self.rid, REPO, old, with_ref("refs/heads/x", B)(None)))
        self.assertIsNone(repolog.append(self.client, self.rid, REPO, old, with_ref("refs/heads/y", C)(None)))
        self.assertEqual(self.head().state.refs, {"refs/heads/x": B})
        self.assertIn(f"{self.path(1)} (1)", self.files, "the loser's file is a numbered copy that nobody reads")

    def test_a_loser_builds_again_on_the_winners_state(self):
        self.commit("refs/heads/main", A)
        seen = []

        def change(state):
            seen.append(dict(state.refs))
            if len(seen) == 1:
                self.commit("refs/heads/other", B)          # another writer, between our read and our write
            state.refs["refs/heads/mine"] = C
            return state

        repolog.commit(self.client, self.rid, REPO, change, started_from=None)
        self.assertEqual(len(seen), 2)
        self.assertEqual(self.head().state.refs, {"refs/heads/main": A, "refs/heads/other": B, "refs/heads/mine": C})

    def test_a_change_may_refuse_the_state_it_finds(self):
        self.commit("refs/heads/main", A)

        def change(state):
            raise ValueError("fetch first")

        with self.assertRaisesRegex(ValueError, "fetch first"):
            repolog.commit(self.client, self.rid, REPO, change, started_from=None)
        self.assertEqual(self.head().seq, 0)

    def test_it_gives_up_when_it_never_gets_a_number(self):
        self.commit("refs/heads/main", A)

        def change(state):
            self.commit("refs/heads/other", B)
            return state

        with self.assertRaisesRegex(repolog.LogError, "other writers took"):
            repolog.commit(self.client, self.rid, REPO, change, tries=3, started_from=None)

    def test_writers_at_once_each_get_their_change_in_once(self):
        self.commit("refs/heads/main", A)
        errors: list[BaseException] = []
        # A real server commits uploads one at a time; the stub's check-then-store does not, and two
        # uploads of one name at the same instant would both get it.
        one_commit_at_a_time = threading.Lock()

        def one(i: int) -> None:
            client = SeafileClient(server_url=self.stub.base_url, token="t")
            upload = client.upload_file

            def committed(*args, **kwargs):
                with one_commit_at_a_time:
                    return upload(*args, **kwargs)

            client.upload_file = committed
            try:
                repolog.commit(client, self.rid, REPO, with_ref(f"refs/heads/w{i}", B), started_from=None)
            except BaseException as exc:          # shown by the assertion below
                errors.append(exc)

        threads = [threading.Thread(target=one, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(self.head().state.refs), sorted(["refs/heads/main", *(f"refs/heads/w{i}" for i in range(6))]))
        self.assertEqual(self.head().seq, 6)


class UnreliableServerTests(Base):
    def test_a_lost_reply_after_the_write_landed_is_a_win(self):
        self.commit("refs/heads/main", A)
        self.stub.faults["upload_lost_answer"] = "/log/"
        self.assertEqual(self.commit("refs/heads/main", B).seq, 1)

    def test_a_write_reported_done_and_not_stored_is_unknown_never_ok(self):
        self.commit("refs/heads/main", A)
        self.stub.faults["drop_upload"] = "/log/"
        with self.assertRaisesRegex(repolog.OutcomeUnknown, "may or may not have been made"):
            self.commit("refs/heads/main", B)
        self.assertEqual(self.head().state.refs["refs/heads/main"], A)

    def test_a_failed_read_back_is_unknown(self):
        self.commit("refs/heads/main", A)
        real = self.client.get_file_bytes

        def fail_on_new(rid, path, max_bytes=None):
            if path.endswith("0000000001"):
                raise SeafileAPIError("the link broke")
            return real(rid, path, max_bytes=max_bytes)

        with patch.object(self.client, "get_file_bytes", fail_on_new):
            with self.assertRaisesRegex(repolog.OutcomeUnknown, "could not be read back"):
                self.commit("refs/heads/main", B)
        self.assertEqual(self.head().state.refs["refs/heads/main"], B, "it had landed: the next look sees which")

    def test_a_damaged_write_stops_the_retry_at_the_same_number(self):
        self.commit("refs/heads/main", A)
        self.stub.faults["corrupt_upload"] = "/log/"
        with self.assertRaisesRegex(repolog.LogDamaged, "unreadable final log"):
            self.commit("refs/heads/main", B)
        self.assertEqual(self.log_names(), [self.path(0), self.path(1)])
        self.assertEqual(self.head().state.refs["refs/heads/main"], A)

    def test_a_creation_whose_first_write_was_damaged_is_not_extended(self):
        self.stub.faults["corrupt_upload"] = "/log/"
        with self.assertRaisesRegex(repolog.LogDamaged, "unreadable final log"):
            self.commit("refs/heads/main", A)
        self.assertEqual(self.log_names(), [self.path(0)])

    def test_a_log_of_nothing_but_damaged_entries_is_empty_only_while_it_is_short(self):
        for seq in range(repolog.VOID_ONLY_MAX):
            self.files[self.path(seq)] = b"damaged"
        head = self.head()
        self.assertEqual((head.seq, head.top, head.state.refs), (-1, repolog.VOID_ONLY_MAX - 1, {}))
        self.files[self.path(repolog.VOID_ONLY_MAX)] = b"damaged"
        with self.assertRaisesRegex(repolog.LogDamaged, "can be read, and"):
            self.head()

    def test_a_damaged_newest_entry_leaves_the_one_before_it_current(self):
        self.commit("refs/heads/main", A)
        self.commit("refs/heads/main", B)
        self.files[self.path(1)] = self.files[self.path(1)][:20]
        head = self.head()
        self.assertEqual((head.seq, head.top, head.state.refs["refs/heads/main"]), (0, 1, A))

    def test_a_read_shorter_than_the_listing_is_an_error_not_an_older_state(self):
        self.commit("refs/heads/main", A)
        self.commit("refs/heads/main", B)
        real = self.client.get_file_bytes

        def short(rid, path, max_bytes=None):
            data = real(rid, path, max_bytes=max_bytes)
            return data[:10] if path.endswith("0000000001") else data

        with patch.object(self.client, "get_file_bytes", short):
            with self.assertRaisesRegex(SeafileAPIError, "listed at"):
                self.head()


class OneBadDownloadTests(Base):
    """An entry is damaged only when two reads of it give the same damaged bytes (round 7, W81): one bad download must not drop a change or wedge the log."""

    def flip_once(self, seq: int, client=None):
        client = client or self.client
        real = client.get_file_bytes
        state = {"done": False}

        def once(rid, path, **kw):
            data = real(rid, path, **kw)
            if not state["done"] and path == self.path(seq) and data:
                state["done"] = True
                return data[:10] + bytes([data[10] ^ 1]) + data[11:]          # the same length, one bit
            return data

        return patch.object(client, "get_file_bytes", once)

    def test_a_writer_whose_read_of_the_head_was_damaged_once_keeps_the_change_in_it(self):
        self.commit("refs/heads/main", A)
        self.commit("refs/heads/feature", B)
        with self.flip_once(1):
            self.commit("refs/heads/other", C)
        self.assertEqual(sorted(self.head().state.refs), ["refs/heads/feature", "refs/heads/main", "refs/heads/other"])

    def test_a_reader_with_one_damaged_download_does_not_go_back_to_the_older_state(self):
        self.commit("refs/heads/main", A)
        self.commit("refs/heads/main", B)
        with self.flip_once(1):
            self.assertEqual(self.head().state.refs["refs/heads/main"], B)

    def test_two_damaged_reads_that_differ_stop_and_void_nothing(self):
        self.commit("refs/heads/main", A)
        self.commit("refs/heads/main", B)
        real = self.client.get_file_bytes
        bit = [0]

        def always_differently(rid, path, **kw):
            data = real(rid, path, **kw)
            if path == self.path(1):
                bit[0] += 1
                return data[:10] + bytes([data[10] ^ bit[0]]) + data[11:]
            return data

        with patch.object(self.client, "get_file_bytes", always_differently):
            with self.assertRaisesRegex(SeafileAPIError, "two downloads"):
                self.head()

    def test_a_read_back_damaged_once_is_still_our_own_entry(self):
        self.commit("refs/heads/main", A)
        with self.flip_once(1):
            won = self.commit("refs/heads/main", B)
        self.assertEqual(won.seq, 1)
        self.assertEqual(self.log_names(), [self.path(0), self.path(1)], "the change was not written a second time")

    def test_an_entry_too_large_once_inflated_is_a_newer_one_and_never_passed_over(self):
        import gzip
        self.commit("refs/heads/main", A)
        self.files[self.path(1)] = gzip.compress(b"x" * (repolog.MAX_ENTRY_BYTES + 10))
        with self.assertRaisesRegex(repolog.NewerFormat, "larger than"):
            self.head()


class OurOwnEntryReadBackTests(Base):
    def test_two_read_backs_that_differ_are_an_unknown_outcome_not_a_lost_race(self):
        self.commit("refs/heads/main", A)
        real = self.client.get_file_bytes
        bit = [0]

        def differently(rid, path, **kw):
            data = real(rid, path, **kw)
            if path == self.path(1) and data:
                bit[0] += 1
                return data[:10] + bytes([data[10] ^ bit[0]]) + data[11:]
            return data

        with patch.object(self.client, "get_file_bytes", differently):
            with self.assertRaises(repolog.OutcomeUnknown):
                self.commit("refs/heads/main", B)


class WriterRecordTests(Base):
    """Each entry says which version on which machine wrote it, so that a later upgrade can name who has to move (the format freezes at release)."""

    def test_each_write_records_its_own_writer_not_the_one_before(self):
        with patch.object(repolog, "writer_name", lambda: "1.0 on a"):
            self.commit("refs/heads/main", A)
        with patch.object(repolog, "writer_name", lambda: "1.1 on b"):
            self.commit("refs/heads/main", B)
        self.assertEqual(self.head().state.by, "1.1 on b")
        self.assertEqual(repolog.recent_writers(self.client, self.rid, REPO), ["1.1 on b", "1.0 on a"])

    def test_a_record_of_another_shape_is_ignored_not_damage(self):
        with patch.object(repolog, "writer_name", lambda: {"odd": 1}):
            self.commit("refs/heads/main", A)
        self.assertEqual(self.head().state.by, "")


class TheGatesForEveryWriter(Base):
    """Round 12, P1-14 (M6, M7 survived): the gates are for the writers that are not ``push2``, which carries its own copies of them."""

    def test_a_ref_inside_another_is_refused_by_the_commit_itself(self):
        from dataclasses import replace
        self.commit("refs/heads/a", A)
        with self.assertRaisesRegex(repolog.LogError, "would sit inside another branch or tag"):          # a writer that builds a new state, as every writer but the tests' own helper does
            repolog.commit(self.client, self.rid, REPO, lambda state: replace(state, refs={**state.refs, "refs/heads/a/b": A}), started_from=None)
        self.assertEqual(self.head().seq, 0, "nothing was written")

    def test_two_names_that_differ_only_in_case_are_refused_by_the_push_decision(self):
        from git_remote_seafile import push2
        self.assertEqual(push2._clashing_ref("refs/heads/UPPER", {"refs/heads/upper": A}), "refs/heads/upper")
        self.assertEqual(push2._clashing_ref("refs/heads/Dir/x", {"refs/heads/dir": A}), "refs/heads/dir")
        self.assertIsNone(push2._clashing_ref("refs/heads/other", {"refs/heads/upper": A}))


class DamagedLogTests(Base):
    def fill(self, n: int) -> None:
        for i in range(n):
            self.commit(f"refs/heads/b{i}", A)

    def test_a_missing_number_stops_the_reader_and_names_it(self):
        self.fill(4)
        del self.files[self.path(2)]
        with self.assertRaisesRegex(repolog.LogDamaged, "log entry 2 is missing.*restore it from the library.s trash"):
            self.head()

    def test_a_missing_folder_stops_the_reader(self):
        with patch.object(repolog, "SHARD_SIZE", 2):
            self.fill(6)
            for seq in (2, 3):
                del self.files[self.path(seq)]
            self.stub.dirs.get(self.rid, set()).discard(f"{REPO}/log/1")
            with self.assertRaisesRegex(repolog.LogDamaged, "log folder 1 is missing"):
                self.head()

    def test_an_entry_that_does_not_follow_the_one_before_stops_the_reader(self):
        self.fill(3)
        other = repolog.encode(1, "0" * 64, repolog.State(), "n")
        self.files[self.path(1)] = other
        with self.assertRaisesRegex(repolog.LogDamaged, "does not follow"):
            self.head()

    def test_an_entry_stored_under_the_wrong_number_is_refused(self):
        self.fill(2)
        self.files[self.path(1)] = self.files[self.path(0)]
        with self.assertRaisesRegex(repolog.LogDamaged, "says it is entry 0"):
            self.head()

    def written_by_hand(self, **changes) -> None:
        """Entry 0 with fields of our choosing and a checksum that holds."""
        body = json.loads(repolog.encode(0, "", repolog.State(), "n").split(b"\n")[0])
        body.update(changes)
        line = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
        self.client.upload_file(self.rid, f"{REPO}/log/0", "0000000000",
                                line + b"\n" + hashlib.sha256(line).hexdigest().encode() + b"\n", replace=False)

    def test_an_entry_of_a_newer_format_says_to_upgrade(self):
        self.written_by_hand(format=3)
        with self.assertRaisesRegex(repolog.NewerFormat, "upgrade git-remote-seafile"):
            self.head()

    def test_an_entry_the_server_stored_one_byte_long_is_written_and_read(self):
        """W368: one push in a few thousand left an entry no client could read, and the repository with it."""
        self.stub.faults["store_long_for"] = "/log/"
        self.written_by_hand_long()
        self.assertEqual(self.head().seq, 1)

    def written_by_hand_long(self):          # two entries, each stored long
        repolog.commit(self.client, self.rid, REPO, lambda s: repolog.State(refs={"refs/heads/main": "a" * 40}), started_from=None)
        repolog.commit(self.client, self.rid, REPO, lambda s: s, started_from=None)
        self.assertTrue(all(v.endswith(b"\r") for k, v in self.stub.files[self.rid].items() if "/log/" in k), "the fault is there")

    def test_a_list_file_stored_one_byte_long_is_sent_again(self):
        """W368."""
        self.stub.faults["store_plus_one"] = True
        name, digest = lists2.write_list(self.client, self.rid, REPO, "retired", 1, ["a"])
        self.assertEqual(lists2.read_list(self.client, self.rid, REPO, name, digest), ["a"])

    def test_the_same_upload_is_not_framed_at_the_same_length_every_time_and_never_at_a_bad_one(self):
        """W368: a retry of the same size hit the same split again, three times of three."""
        import io
        from git_remote_seafile.client import StreamingMultipartFile
        lengths = set()
        for size in range(3000, 3600, 3):
            framed = StreamingMultipartFile({"parent_dir": "/x", "replace": "0"}, "file", "n", io.BytesIO(), size)
            self.assertNotIn(len(framed) % 512, (2, len(framed.boundary) + 7))
        for _ in range(40):
            lengths.add(len(StreamingMultipartFile({"parent_dir": "/x", "replace": "0"}, "file", "n", io.BytesIO(), 3000)))
        self.assertGreater(len(lengths), 4)

    def test_a_field_name_with_control_characters_is_shown_escaped(self):
        """W360: a name from the server went to the terminal as it was."""
        self.written_by_hand(**{"\x1b]0;x\x07": 1})
        with self.assertRaises(repolog.NewerFormat) as seen:
            self.head()
        self.assertIn("\\x1b]0;x\\x07", str(seen.exception))
        self.assertNotIn("\x1b", str(seen.exception))

    def test_an_entry_with_a_field_this_version_does_not_know_says_to_upgrade(self):
        self.written_by_hand(shallow=[])
        with self.assertRaisesRegex(repolog.NewerFormat, "fields this version does not know"):
            self.head()

    def test_a_whole_entry_with_a_value_no_writer_produces_is_refused(self):
        for what, change in {
            "a ref": dict(refs={"refs/heads/../../x": A}),
            "a retired list's kind": dict(retired=[{"name": "r", "sha256": "f" * 64, "kind": "soon", "since": 0}]),
            "a floor": dict(floor=-3),
            "a missing field": dict(lost=None),
        }.items():
            with self.subTest(what):
                self.files.clear()
                self.stub.dirs.get(self.rid, set()).clear()
                self.written_by_hand(**change)
                with self.assertRaisesRegex(repolog.LogDamaged, "cannot be understood"):
                    self.head()

    def test_a_value_no_writer_may_produce_in_any_field_is_never_sent(self):
        bad = {
            "a pack of a hand-made name": dict(packs=(repolog.Pack("../x.pack", 1, "d" * 64),)),
            "a negative pack size": dict(packs=(repolog.Pack("pack-" + A + ".pack", -1, "d" * 64),)),
            "an index that climbs out of its folder": dict(indexes=(repolog.Listed("../index", "e" * 64),)),
            "an index with a short hash": dict(indexes=(repolog.Listed("index-1", "e" * 10),)),
            "a retired list of an unknown kind": dict(retired=(repolog.Retired("r-1", "f" * 64, "later", 1),)),
            "a retired list that was added before the log began": dict(retired=(repolog.Retired("r-1", "f" * 64, "removed", -1),)),
            "a floor that is not a number": dict(floor=True),
            "a lost hash that is a ref": dict(lost=("refs/heads/main",)),
            "a broken ref that is a path": dict(broken=("../../x",)),
            "a seen list with a short hash": dict(seen=repolog.Listed("seen-1-ab12cd34", "e" * 10)),
            "a taken-in name with a slash": dict(taken_in=("a/b",)),
        }
        for what, fields in bad.items():
            with self.subTest(what), self.assertRaises(ValueError):
                repolog.append(self.client, self.rid, REPO, None, repolog.State(**fields))
        self.assertEqual(self.log_names(), [])

    def test_a_state_no_writer_may_produce_is_never_sent(self):
        with self.assertRaises(ValueError):
            repolog.append(self.client, self.rid, REPO, None, repolog.State(refs={"refs/heads/main": "not a commit"}))
        self.assertEqual(self.log_names(), [])


class VersionTests(Base):
    """An entry says the oldest reader and writer it allows, so a later 0.12.x can add a field without locking 0.12.0 out of reading (review: Opus)."""

    def put_entry(self, seq: int, parent: str, **changes):
        body = json.loads(repolog.encode(seq, parent, repolog.State(refs={"refs/heads/main": A}), "00" * 16).split(b"\n")[0])
        for key, value in changes.items():
            if value is None:
                body.pop(key, None)
            else:
                body[key] = value
        raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("ascii")
        self.files[self.path(seq)] = raw + b"\n" + hashlib.sha256(raw).hexdigest().encode("ascii") + b"\n"

    def test_a_new_entry_says_what_it_needs(self):
        self.commit("refs/heads/main", A)
        body = json.loads(self.files[self.path(0)].split(b"\n")[0])
        self.assertEqual((body["read"], body["write"]), (repolog.READ_SUPPORTED, repolog.WRITE_SUPPORTED))

    def test_an_entry_that_needs_a_newer_reader_is_refused_with_a_way_out(self):
        self.put_entry(0, "", read=2, write=2, newfield=1)
        with self.assertRaisesRegex(repolog.NewerFormat, "needs a newer git-remote-seafile to be read"):
            self.head()

    def test_an_entry_a_newer_writer_added_a_field_to_is_read_but_not_written(self):
        self.put_entry(0, "", read=1, write=2, newfield=1)
        self.assertEqual(self.head().state.refs, {"refs/heads/main": A})
        with self.assertRaisesRegex(repolog.NewerFormat, "asks writers for version 2"):
            self.commit("refs/heads/other", B)
        self.assertEqual(self.log_names(), [self.path(0)], "nothing was written")

    def test_a_newer_writers_retired_field_of_any_shape_is_read_not_damaged(self):
        """A reader shipped with 0.12.0 cannot be patched: what only writers act on, in a shape it does not know, is a newer repository (round 10, R10-5)."""
        for shape in (None, ["index-0-abcd1234"], "gone", 7, [None]):
            with self.subTest(retired=shape):
                self.files.clear()
                self.put_entry(0, "", read=1, write=2, retired=shape)
                self.assertEqual(self.head().state.refs, {"refs/heads/main": A})
                with self.assertRaises(repolog.NewerFormat):
                    self.commit("refs/heads/other", B)

    def test_the_same_shape_in_an_entry_this_version_could_have_written_is_damage(self):
        self.put_entry(0, "", retired=None)
        with self.assertRaises(repolog.LogDamaged):
            self.head()

    def test_a_field_nobody_declared_is_still_refused(self):
        self.put_entry(0, "", newfield=1)
        with self.assertRaisesRegex(repolog.NewerFormat, "fields this version does not know"):
            self.head()

    def test_an_entry_from_before_the_versions_counts_as_one(self):
        self.put_entry(0, "", read=None, write=None)
        self.assertEqual(self.head().state.write, 1)


class RollbackTests(Base):
    def test_a_head_that_moved_on_is_fine(self):
        first = self.commit("refs/heads/main", A)
        for seen in (first, self.commit("refs/heads/main", B)):
            repolog.check_not_rolled_back(self.client, self.rid, REPO, self.head(), (seen.seq, seen.digest))

    def refused(self, seen) -> None:
        with self.assertRaisesRegex(repolog.LogRolledBack, "put back to an earlier state"):
            repolog.check_not_rolled_back(self.client, self.rid, REPO, self.head(), (seen.seq, seen.digest))

    def test_a_log_that_lost_its_newest_entries_is_refused(self):
        self.commit("refs/heads/main", A)
        seen = self.commit("refs/heads/main", B)
        del self.files[self.path(1)]
        self.refused(seen)

    def damage(self, *numbers) -> None:
        for number in numbers:
            self.files[self.path(number)] = self.files[self.path(number)][:-1]

    def test_a_damaged_end_is_damage_and_accepting_is_not_advised(self):
        """Accepting refuses a damaged end, so the refusal must not send anybody there (walk-through of 2026-12-25, finding 9)."""
        for sha in (A, B):
            seen = self.commit("refs/heads/main", sha)
        self.damage(1)
        for entry, words in (((seen.seq, seen.digest), "has seen entry 1, which is not readable now"), ((7, "a" * 64), "the log ends before it")):
            with self.subTest(entry=entry), self.assertRaises(repolog.LogDamaged) as refused:
                repolog.check_not_rolled_back(self.client, self.rid, REPO, self.head(), entry, clone="/here")
            self.assertIn(words, str(refused.exception))
            self.assertNotIn("--accept-rollback", str(refused.exception))

    def test_a_seen_entry_that_was_damaged_later_is_proved_by_the_one_that_follows_it(self):
        self.commit("refs/heads/main", A)
        seen = self.commit("refs/heads/main", B)
        for sha in (C, A, B):
            self.commit("refs/heads/main", sha)
        self.damage(1)
        repolog.check_not_rolled_back(self.client, self.rid, REPO, self.head(), (seen.seq, seen.digest))
        with self.assertRaisesRegex(repolog.LogRolledBack, "put back to an earlier state and written on again"):
            repolog.check_not_rolled_back(self.client, self.rid, REPO, self.head(), (seen.seq, "a" * 64))
        self.damage(2)
        with self.assertRaisesRegex(repolog.LogRolledBack, "log entries 1 and 2 cannot be read") as refused:
            repolog.check_not_rolled_back(self.client, self.rid, REPO, self.head(), (seen.seq, seen.digest), clone="/here")
        self.assertNotIn("put back", str(refused.exception))

    def test_a_command_that_saw_the_log_go_back_is_told_to_run_again(self):
        """Only a clone remembers: a run of ``gc`` or a push whose own look went stale has nothing to accept (finding 6)."""
        self.commit("refs/heads/main", A)
        seen = self.commit("refs/heads/main", B)
        del self.files[self.path(1)]
        with self.assertRaises(repolog.LogRolledBack) as refused:
            repolog.check_not_rolled_back(self.client, self.rid, REPO, self.head(), (seen.seq, seen.digest))
        self.assertIn("run the command again: it starts from the repository as it is now", str(refused.exception))
        self.assertNotIn("--accept-rollback", str(refused.exception))
        with self.assertRaises(repolog.LogRolledBack) as refused:
            repolog.check_not_rolled_back(self.client, self.rid, REPO, self.head(), (seen.seq, seen.digest), clone="/the/vault")
        self.assertIn("--accept-rollback` in this clone's folder, /the/vault", str(refused.exception))

    def test_a_log_restored_and_written_on_again_is_refused(self):
        self.commit("refs/heads/main", A)
        seen = self.commit("refs/heads/main", B)
        del self.files[self.path(1)]
        self.commit("refs/heads/main", C)           # number 1 again, with other bytes
        self.refused(seen)
        self.commit("refs/heads/more", C)
        self.refused(seen)

    def test_a_log_that_is_gone_is_refused(self):
        seen = self.commit("refs/heads/main", A)
        self.files.clear()
        self.stub.dirs.get(self.rid, set()).clear()
        self.refused(seen)


if __name__ == "__main__":
    unittest.main()
